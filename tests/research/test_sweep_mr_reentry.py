"""Exercise re-entry with submitted LIMIT prices, not just policy metadata."""

import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts.leader_execution_audit import _check_mr
from scripts.research_sweep_binary import engine_results

from .test_delist_execution import calendar
from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills
from .test_sweep_limit_orders import trades
from .test_sweep_mr_ladder import _plan
from .test_sweep_mr_ranked_funding import _funded
from .test_sweep_mr_windows import WIDE, _windows
from .test_sweep_portfolio_selection import feature_file, observation
from .test_token_unit_execution import event

Row = dict[str, Any]


def _case(
    root: Path,
    prices: list[int],
    minutes: list[int],
    *,
    wick: bool = False,
    change: str = "",
) -> Row:
    market = source(root / "prices", "gate", "A", prices, minutes)
    if wick:
        # Only the High at minute 60 crosses the SELL.
        path = Path(market["path"])
        data = bytearray(path.read_bytes())
        struct.pack_into("<f", data, 24 * minutes.index(60) + 12, 80)
        path.write_bytes(data)
        market["sha256"] = run.sha256(path)
    plan = _plan(
        root,
        [market],
        **dict(WIDE, spacing="narrow"),
        wick_minimum=True,
        wick_days=30,
        sigma_days=7,
        confirm_minutes=15,
        local_tp="step",
        cap_reentry=True,
    )
    plan["configurations"][0].update(
        step_pct="3", venue_funding_v1={"gate": "1600"}, global_tp_pct="1", exchange_tp_pct="5"
    )
    resets = []
    if change == "relist":
        plan["delistings_v1"] = calendar(market, block=61, stop=62, resume=119)
        resets.append(dict(id=market["id"], sha256=market["sha256"], at_ms=START + 119 * MINUTE))
    elif change == "split":
        plan["token_units_v1"] = [event(market, before=60, after=120, old=1, new=2)]
    elif change in ("residue", "recovered"):
        plan["token_units_v1"] = [event(market, before=1, after=60, old=2, new=3)]
        if change == "recovered":
            plan["token_units_v1"].append(event(market, before=119, after=121, old=1, new=2))
    # The pair drops out of the hourly shortlist at 60, while the existing
    # aggregate SELL can still fill. Only a new observation can rearm it.
    active = observation(0.1)
    plan["selection_features"] = feature_file(
        root / "base.bin",
        [market],
        {market["id"]: [active, (0, 0, 0, 0, 0, 0, 0), active]},
        calendar=plan.get("token_units_v1"),
        resets=resets,
    )
    _windows(root, plan, {}, bytes(24 * 16))
    return plan


@pytest.mark.parametrize("formula", ["step", "recover"])
def test_aggregate_limit_is_not_the_crossing_price(
    engine: Path, tmp_path: Path, formula: str
) -> None:
    plan = _case(tmp_path, [100, 39, 67, 67, 80, 80, 60], [0, 1, 2, 17, 60, 120, 121])
    cfg = plan["configurations"][0]
    expected = {}
    configs = []
    for spacing, step in (("narrow", 4), ("narrow5", 5), ("narrow6", 6)):
        for cap in (False, True):
            policy = dict(cfg["mr_v1"], spacing=spacing, local_tp=formula)
            if not cap:
                del policy["cap_reentry"]
            key = spacing + ("-cap" if cap else "")
            configs.append(dict(cfg, id=key, mr_v1=policy))
            expected[key] = (67 if cap else 80) * F(100 - step, 100)
    plan.update(configurations=configs, threads=3)
    for optimized in (True, False):
        folder = tmp_path / ("shared" if optimized else "direct")
        plan.update(output_dir=str(folder / "engine"), selection_optimizations=optimized)
        summary = run.engine_run(engine, plan, folder)["summary"]
        rows = engine_results(folder / "engine", summary)
        log = trades(folder)
        for config, row in zip(configs, rows, strict=True):
            (exit_,) = row["aggregate_cycles"]["tp_exit_episodes_v1"]
            assert exit_["scope"] == "total" and exit_["start_ms"] == START + 17 * MINUTE
            sale, first, *_ = [
                t
                for t in log
                if t["config_id"] == config["id"] and t["timestamp_ms"] >= START + 2 * MINUTE
            ]
            assert sale["side"] == "SELL" and F(sale["price"]) == 67
            assert first["side"] == "BUY" and first["timestamp_ms"] == START + 121 * MINUTE
            assert F(first["price"]) == expected[config["id"]]


@pytest.mark.parametrize(
    ("change", "quote", "low", "head"),
    [
        ("", 80, 60, "64.32"),
        ("", 60, 55, "57.60"),  # the new quote is already below the old grid
        ("split", 40, 28, "32.16"),  # 67 per old unit = 33.5 per new unit
        ("relist", 80, 60, "76.80"),  # unrelated token, no cap
    ],
)
def test_venue_cap_survives_restart_and_tracks_identity(
    engine: Path, tmp_path: Path, change: str, quote: int, low: int, head: str
) -> None:
    first = 120 if change else 136
    plan = _case(
        tmp_path,
        [100, 39, 67, 67, 80, quote, low],
        [0, 1, 2, 17, 60, first, first + 1],
        change=change,
    )
    plan["configurations"][0].update(exchange_tp_pct="2", global_tp_pct="5")
    row = _result(engine, plan, tmp_path / "full")
    (exit_,) = row["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert exit_["scope"] == "gate" and exit_["last_fill_ms"] == START + 60 * MINUTE
    entry = next(t for t in fills(tmp_path / "full") if t["timestamp_ms"] > exit_["last_fill_ms"])
    assert entry["timestamp_ms"] == START + (first + 1) * MINUTE
    assert entry["side"] == "BUY" and F(entry["price"]) == F(head)
    check_restart(engine, tmp_path, plan, row, 5)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_full_wick_exit_caps_reentry_at_the_executed_limit(
    engine: Path, tmp_path: Path, order: str
) -> None:
    plan = _case(
        tmp_path,
        [100, 39, 67, 67, 67, 75, 80, 60],
        [0, 1, 2, 17, 60, 120, 121, 122],
        wick=True,
    )
    plan["intraminute_order_v1"] = order
    row = _result(engine, plan, tmp_path / "full")
    (exit_,) = row["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert exit_["last_fill_ms"] == START + 60 * MINUTE + order.index("H") * 1000
    later = [t for t in fills(tmp_path / "full") if t["timestamp_ms"] >= START + 60 * MINUTE]
    # The first bid is 96% of the executed 67 LIMIT, despite the later 75 quote.
    assert [(t["side"], F(t["quantity"]), F(t["price"])) for t in later] == [
        ("SELL", F(22), F(67)),
        ("BUY", F(1), F("64.32")),
        ("BUY", F(1), F("61.74")),
    ]
    check_restart(engine, tmp_path, plan, row, 5)


@pytest.mark.parametrize("confirmed", [False, True])
def test_cap_allows_normal_confirmed_uplift(engine: Path, tmp_path: Path, confirmed: bool) -> None:
    plan = _case(
        tmp_path,
        [100, 39, 67, 67, 80, 80] + ([80, 75] if confirmed else [75]),
        [0, 1, 2, 17, 60, 120] + ([125, 126] if confirmed else [124]),
    )
    row = _result(engine, plan, tmp_path / "full")
    assert row["grid_uplifts_v1"]["raised"] == int(confirmed)
    later = [t for t in fills(tmp_path / "full") if t["timestamp_ms"] >= START + 120 * MINUTE]
    assert [F(t["price"]) for t in later] == ([F("76.80")] if confirmed else [])
    check_restart(engine, tmp_path, plan, row, 6)


def test_local_sell_unchanged(engine: Path, tmp_path: Path) -> None:
    plan = _case(tmp_path, [100, 95, 110, 95], [0, 1, 2, 3])
    row = _result(engine, plan, tmp_path / "full")
    assert not row["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [96, F("99.84"), F("95.84")]
    del plan["configurations"][0]["mr_v1"]["cap_reentry"]
    plan["output_dir"] = str(tmp_path / "control/engine")
    _result(engine, plan, tmp_path / "control")
    assert fills(tmp_path / "control") == fills(tmp_path / "full")


def _reselection_plan(root: Path, offsets: list[int], prices: list[int], half: bool = False) -> Row:
    scores = {"AAA": [0.95, 0.01, 0.95], "BBB": [0.2] * 3, "CCC": [0.5] * 3, "DDD": [0.8] * 3}
    markets = [
        source(root / "prices", "gate", k, prices if k == "AAA" else [100] * len(prices), offsets)
        for k in scores
    ]
    plan = _funded(root, markets, scores, half)
    cfg = plan["configurations"][0]
    cfg["venue_funding_v1"]["gate"] = "10000"
    cfg["mr_v1"]["local_tp"] = "fixed"
    return plan


@pytest.mark.parametrize("half", [False, True])
@pytest.mark.parametrize("confirm", [False, True])
def test_local_sell_outside_top_preserves_anchor(
    engine: Path, tmp_path: Path, half: bool, confirm: bool
) -> None:
    # AAA leaves at minute 60, sells at 119 and returns at 120. A new anchor
    # at the crossing quote (120) would buy at 115.20 on minute 121.
    offsets = [0, 1, 60, 119, 120, 121] + ([122, 124, 126, 127] if confirm else [122])
    prices = [100, 95, 95, 120, 120, 114] + ([106, 113, 121, 100] if confirm else [99])
    plan = _reselection_plan(tmp_path, offsets, prices, half)
    row = _result(engine, plan, tmp_path / "full")
    # Before confirmation, floor_tick(103.68 * 0.96). After it, use the
    # observed minimum of 106, including the low before the checkpoint.
    expected = F("101.76") if confirm else F("99.53")
    assert [
        (t["side"], (t["timestamp_ms"] - START) // MINUTE, F(t["price"]))
        for t in fills(tmp_path / "full")
    ] == [("BUY", 1, 96), ("SELL", 119, F("103.68")), ("BUY", offsets[-1], expected)]
    assert row["grid_uplifts_v1"]["raised"] == int(confirm)
    check_restart(engine, tmp_path, plan, row, stop=7 if confirm else 4)


@pytest.mark.parametrize("recover", [False, True])
def test_sell_with_split_residue_preserves_reentry(
    engine: Path, tmp_path: Path, recover: bool
) -> None:
    # A 3-for-2 swap turns one unit into 1.5. Only one can sell at minute 119.
    # A later doubling makes the remaining half sellable without another BUY.
    offsets = [0, 1, 60, 119] + ([121, 122, 123, 124] if recover else [120, 121, 122])
    prices = [100, 95, 64, 100] + ([32, 40, 50, 32] if recover else [125, 95, 65])
    plan = _case(tmp_path, prices, offsets, change="recovered" if recover else "residue")
    cfg = plan["configurations"][0]
    cfg["tp_pct"] = "8"
    cfg["portfolio_selection_v1"]["one_per_venue"] = True
    cfg["mr_v1"]["local_tp"] = "fixed"
    cfg["venue_funding_v1"]["gate"] = "10000"
    row = _result(engine, plan, tmp_path / "full")
    expected = [("BUY", 1, F(96)), ("SELL", 119, F("69.12"))]
    if recover:
        expected.append(("SELL", 122, F("34.56")))
    expected.append(("BUY", offsets[-1], F("33.17" if recover else "66.35")))
    trades = fills(tmp_path / "full")
    assert all(F(t["quantity"]) == 1 for t in trades)
    assert [
        (t["side"], (t["timestamp_ms"] - START) // MINUTE, F(t["price"])) for t in trades
    ] == expected
    check_restart(engine, tmp_path, plan, row, stop=5 if recover else 4)


@pytest.mark.parametrize("after_sell", [False, True])
def test_reselection_uses_confirmed_lift_only_for_reentry(
    engine: Path, tmp_path: Path, after_sell: bool
) -> None:
    # With no prior SELL, the first BUY can follow the new quote of 130.
    # After SELL, only the confirmed low of 114 can replace the 103.68 anchor.
    offsets = [0, 1, 2, 3, 4, 5, 8, 60, 120, 121]
    prices = (
        [100, 95, 120, 120, 114, 118, 121, 121, 130, 108] if after_sell else [100] * 8 + [130, 123]
    )
    plan = _reselection_plan(tmp_path, offsets, prices)
    row = _result(engine, plan, tmp_path / "full")
    assert row["grid_uplifts_v1"]["raised"] == int(after_sell)
    expected = [96, F("103.68"), F("109.44")] if after_sell else [F("124.80")]
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == expected
    check_restart(engine, tmp_path, plan, row, stop=8)


@pytest.mark.parametrize("scope", ["gate", "total"])
def test_scope_reset_preserves_flat_grid_after_local_sell(
    engine: Path, tmp_path: Path, scope: str
) -> None:
    # BBB confirms a scope exit in the same phase as AAA's local SELL.
    # Cancelling AAA's empty grid must not move its anchor up to 120.
    offsets = [0, 1, 2, 16, 17, 18, 19]
    markets = [
        source(tmp_path / "prices", "gate", "AAA", [100, 95, 96, 96, 120, 114, 99], offsets),
        source(tmp_path / "prices", "gate", "BBB", [100, 39] + [69.5] * 5, offsets),
    ]
    plan = _funded(tmp_path, markets, {"AAA": [0.95], "BBB": [0.8]}, False)
    cfg = plan["configurations"][0]
    cfg["venue_funding_v1"]["gate"] = "3200"
    cfg["mr_v1"]["local_tp"] = "fixed"
    if scope == "gate":
        cfg.update(exchange_tp_pct="3", global_tp_pct="5")
    row = _result(engine, plan, tmp_path / "full")
    (exit_,) = row["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert (exit_["scope"], exit_["start_ms"]) == (scope, START + 17 * MINUTE)
    assert [
        (t["side"], t["timestamp_ms"], F(t["price"]))
        for t in fills(tmp_path / "full")
        if t["source_id"] == markets[0]["id"]
    ] == [
        ("BUY", START + MINUTE, 96),
        ("SELL", START + 17 * MINUTE, F("103.68")),
        ("BUY", START + 19 * MINUTE, F("99.53")),
    ]
    check_restart(engine, tmp_path, plan, row, stop=5)


def test_global_reset_preserves_flat_grid_after_venue_sell(engine: Path, tmp_path: Path) -> None:
    # Only the Gate threshold is met at minute 2. OKX lifts the whole
    # portfolio above its threshold two minutes later.
    offsets = [0, 1, 2, 4, 17, 18, 19, 20, 21]
    markets = [
        source(
            tmp_path / "prices", "gate", "AAA", [100, 39, 69.5, 69.5, 69.5, 80, 80, 75, 66], offsets
        ),
        source(tmp_path / "prices", "okx", "BBB", [100, 39, 64] + [66] * 6, offsets),
    ]
    plan = _funded(tmp_path, markets, {"AAA": [0.95], "BBB": [0.8]}, False)
    cfg = plan["configurations"][0]
    cfg["venue_funding_v1"]["okx"] = "1800"
    cfg["mr_v1"]["local_tp"] = "fixed"
    row = _result(engine, plan, tmp_path / "full")
    assert [
        (e["scope"], e["start_ms"]) for e in row["aggregate_cycles"]["tp_exit_episodes_v1"]
    ] == [("gate", START + 17 * MINUTE), ("total", START + 19 * MINUTE)]
    assert [
        (t["side"], t.get("exit_scope"), t["timestamp_ms"], F(t["price"]))
        for t in fills(tmp_path / "full")
        if t["source_id"] == markets[0]["id"] and t["timestamp_ms"] >= START + 17 * MINUTE
    ] == [
        ("SELL", "venue", START + 18 * MINUTE, F("69.50")),
        ("BUY", None, START + 21 * MINUTE, F("66.72")),
    ]
    check_restart(engine, tmp_path, plan, row, stop=6)


def _abn(root: Path, plan: Row, scores: dict[int, tuple[int, int]]) -> None:
    path = root / "scores.bin"
    binding = Path(plan["windows_features_v1"]["path"]).read_bytes()[8:72]
    path.write_bytes(
        b"GRIDABN1"
        + binding
        + b"".join(
            struct.pack("<dd", *scores.get(i, (-1, -1))) for i in range(len(plan["sources"]))
        )
    )
    plan["abn_features_v1"] = dict(path=str(path), sha256=run.sha256(path))


@pytest.mark.parametrize("score", ["abn10", "abn_eqb"])
def test_abn_reentry_uses_last_aggregate_sale(engine: Path, tmp_path: Path, score: str) -> None:
    plan = _case(tmp_path, [100, 39, 67, 67, 80, 80, 60], [0, 1, 2, 17, 60, 120, 121])
    plan["configurations"][0]["mr_v1"]["score"] = score
    _abn(tmp_path, plan, {0: (3, 4)})
    row = _result(engine, plan, tmp_path / "full")
    assert row["aggregate_cycles"]["tp_exit_episodes_v1"][0]["scope"] == "total"
    later = [t for t in fills(tmp_path / "full") if t["timestamp_ms"] >= START + 60 * MINUTE]
    assert [(t["side"], F(t["price"])) for t in later[:2]] == [("SELL", 67), ("BUY", F("64.32"))]
    check_restart(engine, tmp_path, plan, row, 5)


def test_mixed_abn_and_protected_keep_step_tp(engine: Path, tmp_path: Path) -> None:
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100, 95, 110]) for i in range(257)]
    plan = _plan(
        tmp_path,
        markets,
        **dict(WIDE, spacing="narrow"),
        wick_minimum=True,
        wick_days=30,
        sigma_days=7,
        confirm_minutes=15,
        local_tp="step",
        cap_reentry=True,
    )
    cfg = plan["configurations"][0]
    cfg.update(step_pct="3", tp_pct="8", exchange_tp_pct="5", global_tp_pct="3")
    cfg["portfolio_selection_v1"].update(top_k=1, one_per_venue=True)
    # Market 0 leads all four raw scores but loses after its repeated-wick penalty.
    changes: list[Row] = [{}, {"sigma_days": 90}, {"score": "abn10"}, {"score": "abn_eqb"}]
    features = {m["id"]: [observation({0: 1.0, 1: 0.8}.get(i, 0.1))] for i, m in enumerate(markets)}
    plan.update(
        configurations=[
            dict(cfg, id=f"rank{i}", mr_v1=cfg["mr_v1"] | change)
            for i, change in enumerate(changes)
        ],
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        threads=4,
        selection_features=feature_file(tmp_path / "base.bin", markets, features),
    )
    sigmas = b"".join(
        struct.pack("<dd", 0.1, {0: 1.0, 2: 0.8}.get(i, 0.1)) * 24 for i in range(len(markets))
    )
    _windows(tmp_path, plan, {markets[0]["id"]: bytes([4])}, sigmas)
    _abn(tmp_path, plan, {0: (10, 10), 3: (7, -1), 4: (-1, 7)})
    for optimized in (True, False):
        folder = tmp_path / ("shared" if optimized else "direct")
        plan.update(output_dir=str(folder / "engine"), selection_optimizations=optimized)
        summary = run.engine_run(engine, plan, folder)["summary"]
        log = trades(folder)
        rows = engine_results(folder / "engine", summary)
        for i, row in zip(range(1, 5), rows, strict=True):
            assert _check_mr(plan["configurations"][i - 1], row, plan) == row["mr_v1"]
            (winner,) = row["portfolio_selection"]["end_selected"]
            assert winner["source_id"] == markets[i]["id"]
            assert row["mr_v1"]["cap_reentry"] and row["mr_v1"]["local_tp"] == "step"
            assert [F(t["price"]) for t in log if t["config_id"] == row["id"]] == [96, F("99.84")]
    for change in (
        dict(spacing="narrow5"),
        dict(local_tp="recover"),
        dict(wick_days=90),
        dict(sigma_days=90),
    ):
        bad = dict(cfg, mr_v1=cfg["mr_v1"] | dict(score="abn10") | change)
        invalid = dict(plan, configurations=[bad], output_dir=str(tmp_path / "bad/engine"))
        assert "unsupported MR" in run_failure(engine, invalid, tmp_path / "bad")
