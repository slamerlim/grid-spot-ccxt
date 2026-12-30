"""Replay the uncapped listing controls on funded LIMIT orders and checkpoints."""

import json
import math
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import mr_listing_study as study
from scripts import research_sweep as runner
from scripts.research_sweep_binary import engine_results

from .test_delist_execution import calendar
from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import fills, phases
from .test_sweep_mr_ranked_funding import _funded
from .test_sweep_mr_windows import _windows
from .test_sweep_portfolio_selection import FEATURE_PLAN, feature_file, observation

Row = dict[str, Any]


def _plan(
    root: Path,
    rating: str,
    topology: str,
    *,
    many: bool = False,
    ceiling: int = 9,
    intraminute: bool = False,
    split_prices: list[int] | None = None,
    delist: bool = False,
    paths: int = 500,
    rotate: bool = False,
    reserve: bool = False,
) -> Row:
    # Each hourly cross-section includes a large tied group. Q and U have
    # intentionally different leaders. The 500th quote must still count.
    names = ["AAA", "BBB", "CCC", "DDD"] + ([f"X{i:03}" for i in range(253)] if many else [])
    # Cross even the 50% BUY, then rebound through the independent SELL.
    prices = split_prices or [100, 49 if ceiling > 9 else 90, 110]
    markets = [source(root / "p", "gate", k, prices) for k in names]
    if reserve:
        names.append("ZZZ")
        markets.append(source(root / "p", "okx", names[-1], prices))
    if split_prices:
        for market in markets:
            market["rules"]["amount_tick"] = "0.01"
    if intraminute:
        candles = [(100, 100, 100, 100), (100, 116, 49, 80), (80, 115, 70, 110)]
        for market in markets:
            path = Path(market["path"])
            path.write_bytes(
                b"".join(
                    struct.pack("<qffff", START + i * 60000, *bar) for i, bar in enumerate(candles)
                )
            )
            market["sha256"] = runner.sha256(path)
    p = _funded(root, markets, {k: [0.1] for k in names}, False)
    cfg = p["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 1
    cfg["venue_funding_v1"]["gate"] = "10000"
    cfg["mr_v1"] = dict(
        lower_entry=True,
        trail_minutes=5,
        trail_minimum=True,
        carry_gaps=True,
        sigma_days=90,
        confirm_minutes=15,
        local_tp="fixed",
        cap_reentry=True,
        spacing="narrow9",
        lift_open_grid=True,
        listing_study_v1=dict(source=topology, rating=rating, smooth=True, ceiling=ceiling),
    )
    policy = dict(
        all_quote_listings_v1=True,
        observed_bars_v1=True,
        delistings_v1=dict(mode="block_all", calendar_sha256="cc" * 32, events=[]),
        observation_delistings_v1=[],
    )
    if delist:
        policy["delistings_v1"] = calendar(markets[0], block=2, stop=5)
    p.update(policy, delisting_exit_v1=True, wide_control_risk_v1=True, block_bytes=256 * 1024)
    q = [1, 2, 7, 500] + [1] * (len(names) - 4)
    if split_prices:
        q[0], q[3] = q[3], q[0]
        q[0] = paths
    if reserve:
        q[-1] = 500
    u = [1, 2, 7, 1] + [1] * (len(names) - 4)
    hours = 2 if rotate else 1
    rows = {m["id"]: [observation(0.1, pairs=n)] * hours for m, n in zip(markets, q, strict=True)}
    path = root / "features.bin"
    desc = p["selection_features"] = feature_file(path, markets, rows)
    raw = path.read_bytes()
    size = struct.unpack_from("<I", raw, 8)[0]
    meta = json.loads(raw[32 : 32 + size])
    meta.update(
        schema="grid-portfolio-selection-cache-v2",
        bar_minutes=60,
        feature_contract=dict(
            bar_minutes=60,
            observations="closed_nonempty_UTC_bars_last_observed_minute_close",
            topology_days=30,
            topology_window="completed_valid_candle_in_(decision-30d,decision]",
            sigma="two_or_more_observed_log_returns_with_both_ends_in_7d_scaled_by_sqrt_elapsed_bars",
            trend="abs_sum_raw_log_returns_over_sum_absolute_raw_log_returns_7d",
            drawdown="observed_closes_in_(decision-30d,decision]",
            anchor="last_observed_close_for_ranking_only",
        ),
    )
    metadata = json.dumps(dict(meta, **policy)).encode()
    path.write_bytes(
        raw[:8] + struct.pack("<I", len(metadata)) + raw[12:32] + metadata + raw[32 + size :]
    )
    desc["sha256"] = runner.sha256(path)
    scores = [1.0, 0.8, 0.4, 0.06] + [0.01] * (len(names) - 4)
    if reserve:
        scores[-1] = 0.001
    # On the second review only BBB loses rank. CCC takes its slot.
    sigmas = [
        struct.pack("<dd", 0.1, 0.01 if rotate and name == "BBB" and h == 1 else v)
        for name, v in zip(names, scores, strict=True)
        for h in range(24)
    ]
    _windows(
        root,
        p,
        {markets[0]["id"]: b"\x3f"},
        b"".join(sigmas),
    )
    path = root / "counts.bin"
    path.write_bytes(
        struct.pack("<8sQQQ32s", b"GRIDPUS1", START, hours, len(names), bytes.fromhex(FEATURE_PLAN))
        + struct.pack(f"<{len(u)}H", *u) * hours
    )
    p["usdt_counts_v1"] = dict(path=str(path), sha256=runner.sha256(path))
    return p


@pytest.mark.parametrize(
    "rating,expected",
    [
        ("base", "AAA"),
        ("sqrt_usdt", "BBB"),
        ("usdt", "CCC"),
        ("sqrt_eqb", "BBB"),
        ("eqb", "DDD"),
    ],
)
def test_rank_source_and_hourly_ties(
    engine: Path, tmp_path: Path, rating: str, expected: str
) -> None:
    p = _plan(tmp_path, rating, "eqb", many=True)
    p.update(start_ms=START, end_ms=START + 180000)
    results = []
    for optimized in (True, False):
        folder = tmp_path / str(optimized)
        p.update(selection_optimizations=optimized, output_dir=str(folder / "engine"))
        row = _result(engine, p, folder)
        selection = row["portfolio_selection"]
        assert [r["source_id"] for r in selection["end_selected"]] == [f"gate:{expected}/USDT"]
        results.append(selection)
    assert results[0] == results[1]


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize(
    "topology,rating,ceiling,step",
    [
        ("usdt", "eqb", 9, 9),
        ("eqb", "eqb", 9, 3),
        ("eqb", "base", 30, 30),
        ("eqb", "sqrt_eqb", 30, 25),
        ("eqb", "eqb", 30, 5),
        ("eqb", "base", 50, 50),
        ("eqb", "sqrt_eqb", 50, 40),
        ("eqb", "eqb", 50, 10),
    ],
)
def test_buy_and_sell_are_separate(
    engine: Path, tmp_path: Path, order: str, topology: str, rating: str, ceiling: int, step: int
) -> None:
    p = _plan(tmp_path, rating, topology, ceiling=ceiling)
    p.update(start_ms=START, end_ms=START + 180000, intraminute_order_v1=order)
    row = _result(engine, p, tmp_path / "full")
    selection = row["portfolio_selection"]
    slots = 51 if ceiling > 9 else 11
    assert len(selection["selected_by_step"]) == len(selection["planned_by_step"]) == slots
    assert selection["selected_by_step"][step] == 1
    assert selection["planned_by_step"][step] >= 1
    assert selection["cycle_step_counts"][str(step)] >= 1
    trades = fills(tmp_path / "full")
    assert F(trades[0]["price"]) == 100 - step
    buys = [t for t in trades if t["side"] == "BUY"]
    cost = sum(F(t["price"]) * F(t["quantity"]) for t in buys)
    quantity = sum(F(t["quantity"]) for t in buys)
    average = cost / quantity
    sell = trades[-1]
    assert F(sell["quantity"]) == quantity
    assert sell["side"] == "SELL" and 0 <= F(sell["price"]) - average * F("1.08") < F(".01")
    check_restart(engine, tmp_path, p, row, stop=2 if ceiling > 9 else 1)


def _split(root: Path, prices: list[int], av: int, width: int = 10, *, delist: bool = False) -> Row:
    p = _plan(root, "base", "eqb", ceiling=50, split_prices=prices, delist=delist)
    p["configurations"][0]["mr_v1"]["listing_study_v1"]["split_v1"] = dict(
        buy_increment=width, venue_seats=1, av_tenths=av
    )
    p.update(start_ms=START, end_ms=START + 60000 * len(prices))
    return p


def test_first_sale_funds_waiting_market_and_keeps_old_buys(engine: Path, tmp_path: Path) -> None:
    p = _split(tmp_path, [100, 80, 94, 94, 32], -1)
    cfg = p["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 2
    cfg["venue_funding_v1"]["gate"] = "520"
    row = _result(engine, p, tmp_path / "full")
    assert row["venue_funding_v1"]["gate"]["refusals"] == 1
    orders = fills(tmp_path / "full")
    assert sum(o["side"] == "SELL" for o in orders) == 1
    assert [F(o["price"]) for o in orders if o["source_id"] == "gate:BBB/USDT"] == [60]
    assert sum(o["side"] == "BUY" and o["source_id"] == "gate:AAA/USDT" for o in orders) == 8
    check_restart(engine, tmp_path, p, row, stop=3)


def test_delisting_replaces_all_offers_with_one_exit(engine: Path, tmp_path: Path) -> None:
    p = _split(tmp_path, [100, 80, 78, 81, 85, 79], -1, delist=True)
    row = _result(engine, p, tmp_path / "full")
    one, two, exit_order = fills(tmp_path / "full")
    assert one["side"] == two["side"] == "BUY"
    assert exit_order["side"] == "SELL" and F(exit_order["quantity"]) == 2
    assert len([x for x in phases(tmp_path / "full") if x["fills"]]) == 2
    assert F(row["total"]["spent"]) == 0
    check_restart(engine, tmp_path, p, row, stop=3)


@pytest.mark.parametrize("av", [-1, 0, 1, 2])
def test_rebuild_after_one_exit_and_new_buy(engine: Path, tmp_path: Path, av: int) -> None:
    p = _split(tmp_path, [100, 80, 94, 71, 99], av)
    row = _result(engine, p, tmp_path / "full")
    orders = fills(tmp_path / "full")
    assert [x["side"] for x in orders] == ["BUY", "BUY", "SELL", "BUY", "SELL", "SELL"]

    def up(x: F) -> F:
        return F(math.ceil(100 * x), 100)

    # av changes only the quote target of BUY. Each SELL is for a whole order.
    growth = F(100 + av, 100)
    second = F(1) if av < 0 else up(90 * growth / 81)
    third = F(1) if av < 0 else up(90 * growth**2 / F("72.90"))
    assert [F(x["quantity"]) for x in orders] == [1, second, second, third, third, 1]
    average = (90 + second * 81) / (1 + second)
    rebuilt = up((average + third * F("72.90")) / (1 + third) * F("1.09"))
    assert [F(x["price"]) for x in orders] == [
        90,
        81,
        up(average * F("1.09")),
        F("72.90"),
        rebuilt,
        up(rebuilt * F("1.09")),
    ]
    cash = sum(
        F(x["price"]) * F(x["quantity"]) * (F("0.998") if x["side"] == "SELL" else F("-1.002"))
        for x in orders
    )
    assert F(row["total"]["total_pnl"]) == cash and F(row["total"]["spent"]) == 0
    check_restart(engine, tmp_path, p, row, stop=3)


@pytest.mark.parametrize("width,step", [(1, 3), (5, 5), (10, 10)])
def test_full_depth_and_multiple_sales_at_one_high(
    engine: Path, tmp_path: Path, width: int, step: int
) -> None:
    p = _split(tmp_path, [100, 39, 2000], -1, width)
    row = _result(engine, p, tmp_path / "full")
    orders = fills(tmp_path / "full")
    buys = [F(x["price"]) for x in orders if x["side"] == "BUY"]
    sells = [F(x["price"]) for x in orders if x["side"] == "SELL"]
    assert buys[0] == 100 - step and buys[-1] >= 40
    assert len(buys) == len(sells) > 1
    for previous, price in zip([sum(buys) / len(buys), *sells[:-1]], sells, strict=True):
        assert 0 <= price - previous * F("1.09") < F("0.01")
    assert F(row["total"]["spent"]) == 0
    check_restart(engine, tmp_path, p, row, stop=2)


@pytest.mark.parametrize("paths", [1, 2, 3, 4, 6, 7, 12, 94, 500])
@pytest.mark.parametrize("cap,power", [(50, 1), (50, 2), (9, 4)])
def test_absolute_path_spacing(
    engine: Path, tmp_path: Path, paths: int, cap: int, power: int
) -> None:
    from scripts.mr_path_design import step

    expected = 3 + math.floor(F(cap - 3, paths**power) + F(1, 2))
    assert expected == step(cap, power, paths)
    p = _plan(
        tmp_path, "base", "eqb", ceiling=50, split_prices=[100, 99 - expected, 120], paths=paths
    )
    c = p["configurations"][0]
    c["mr_v1"]["listing_study_v1"] = dict(
        study.SPLIT_BASE,
        split_v1=dict(buy_increment=1, av_tenths=-1, venue_seats=20),
        path_power_v1=dict(max_pct=cap, exponent=power),
    )
    p.update(start_ms=START, end_ms=START + 180000)
    row = _result(engine, p, tmp_path / "full")
    assert row["portfolio_selection"]["selected_by_step"][expected] == 1
    buy, sell = fills(tmp_path / "full")
    assert F(buy["price"]) == 100 - expected
    if paths == 1 or paths == 500:
        assert F(sell["price"]) == F(buy["price"]) * (F("1.03") if paths == 1 else F("1.09"))
    if paths in (1, 2, 500):
        check_restart(engine, tmp_path, p, row, stop=2)


@pytest.mark.parametrize(
    "spec",
    [
        {"max_pct": 50, "exponent": True},
        {"max_pct": 50.0, "exponent": 1},
        {"max_pct": 51, "exponent": 2},
        {"max_pct": 8, "exponent": 2},
        {"max_pct": 50, "exponent": 0},
        {"max_pct": 50, "exponent": 7},
        {"max_pct": 50},
        {"max_pct": 50, "exponent": 2, "extra": 0},
    ],
)
def test_reject_malformed_power(engine: Path, tmp_path: Path, spec: Row) -> None:
    p = _plan(tmp_path, "base", "eqb", ceiling=50, split_prices=[100, 49, 120])
    policy = next(iter(study.settings(study.PATH_WAVE).values()))
    policy["path_power_v1"] = spec
    with pytest.raises(ValueError, match="invalid path scale"):
        study.policy_steps(policy)
    p["configurations"][0]["mr_v1"]["listing_study_v1"] = policy
    p.update(start_ms=START, end_ms=START + 180000)
    run_failure(engine, p, tmp_path / "bad")


def _use_top(p: Row, curve: str, count: int) -> None:
    cfg = p["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = count
    cfg["mr_v1"]["listing_study_v1"] = next(
        r
        for wave in study.TOP_WAVES
        for r in study.settings(wave).values()
        if r["top_rank_v1"]["curve"] == curve
    )
    p.update(start_ms=START, end_ms=p["sources"][0]["last_ms"] + 60000)


def _first_buys(folder: Path) -> list[tuple[str, F, int, list[int]]]:
    return [
        (fill[0], F(fill[2]), obs[11], obs[14])
        for phase in phases(folder)
        for fill, obs in zip(phase["fills"], phase["audit"], strict=True)
        if fill[1] and obs[13] == 1
    ]


@pytest.mark.parametrize("curve", ["log", "rank"])
@pytest.mark.parametrize(
    "k,q,stats,log,rank",
    [
        (1, 500, [500, 500, 0, 0], 50, 50),
        (2, 2, [2, 2, 0, 0], 50, 50),
        (2, 3, [2, 3, 1, 0], 3, 3),
        (3, 3, [2, 7, 1, 1], 35, 27),
        (4, 3, [1, 7, 2, 1], 23, 19),
        (4, 2, [1, 7, 1, 1], 33, 27),
        (4, 7, [1, 7, 2, 0], 3, 3),
    ],
)
def test_relative_top_pricing_and_restart(
    engine: Path, tmp_path: Path, curve: str, k: int, q: int, stats: list[int], log: int, rank: int
) -> None:
    from scripts.mr_path_design import top_step

    # The first four assets in score order have Q = [q, 2, 7, 1]. An
    # additional 253 assets with one path each must never dilute a top of k.
    expected = log if curve == "log" else rank
    assert top_step(curve, q, stats[0], stats[1], stats[2], stats[3]) == expected
    p = _plan(tmp_path, "base", "eqb", many=True, ceiling=50, split_prices=[100, 49, 120], paths=q)
    _use_top(p, curve, k)
    for fast in (True, False):
        folder = tmp_path / ("full" if fast else "direct")
        p.update(selection_optimizations=fast, output_dir=str(folder / "engine"))
        row = _result(engine, p, folder)
        first = _first_buys(folder)
        assert len(first) == k
        assert ("gate:AAA/USDT", F(100 - expected), expected, [q, *stats]) in first
        if q in (2, 7):
            tied = "BBB" if q == 2 else "CCC"
            assert (f"gate:{tied}/USDT", F(100 - expected), expected, [q, *stats]) in first
        if fast:
            reference = row
            if k == 3:
                check_restart(engine, tmp_path, p, row, stop=2)
        else:
            assert row == reference
            assert first == _first_buys(tmp_path / "full")


@pytest.mark.parametrize(
    "curve,tied,interior,minimum",
    [
        ("rank2", 15, 8, 3),
        ("rank3", 9, 5, 3),
        ("rank4", 6, 4, 3),
        ("rank5", 4, 3, 3),
        ("rank3clip4", 9, 5, 4),
        ("rank3min4", 10, 6, 4),
        ("rank4min4", 7, 5, 4),
        ("rank34min4", 8, 5, 4),
        ("density4", 7, 6, 4),
    ],
)
def test_faster_rank_preserves_ties_endpoints_and_sell(
    engine: Path, tmp_path: Path, curve: str, tied: int, interior: int, minimum: int
) -> None:
    from scripts.mr_path_design import top_step

    # For Q=[2,2,7,1] the first two assets each have one strictly above
    # and one strictly below. All 253 excluded assets must stay out.
    p = _plan(tmp_path, "base", "eqb", many=True, ceiling=50, split_prices=[100, 49, 2000], paths=2)
    _use_top(p, curve, 4)
    assert top_step(curve, 2, 1, 7, 1, 1) == tied
    for fast in (True, False):
        folder = tmp_path / ("full" if fast else "direct")
        p.update(selection_optimizations=fast, output_dir=str(folder / "engine"))
        row = _result(engine, p, folder)
        assert sorted(_first_buys(folder)) == [
            ("gate:AAA/USDT", F(100 - tied), tied, [2, 1, 7, 1, 1]),
            ("gate:BBB/USDT", F(100 - tied), tied, [2, 1, 7, 1, 1]),
            ("gate:CCC/USDT", F(100 - minimum), minimum, [7, 1, 7, 3, 0]),
            ("gate:DDD/USDT", F(50), 50, [1, 1, 7, 0, 3]),
        ]
        if fast:
            reference = row
            check_restart(engine, tmp_path, p, row, stop=2)
        else:
            assert row == reference

    # Moving AAA from Q=2 to Q=3 changes its fraction to 1/3. Cross only
    # its first BUY. The independent SELL target must stay at 5% for Q=3.
    single = tmp_path / "single"
    p = _plan(single, "base", "eqb", ceiling=50, split_prices=[100, 99 - interior, 120], paths=3)
    _use_top(p, curve, 4)
    _result(engine, p, single / "full")
    aaa = "gate:AAA/USDT"
    assert (aaa, F(100 - interior), interior, [3, 1, 7, 2, 1]) in _first_buys(single / "full")
    buy, sell = [o for o in fills(single / "full") if o["source_id"] == aaa]
    assert buy["side"] == "BUY" and sell["side"] == "SELL"
    assert F(sell["price"]) == F(100 - interior) * F("1.05")


@pytest.mark.parametrize("curve,expected", [("log", 42), ("rank", 8), ("rank2", 3)])
def test_relative_step_after_venue_seats_before_funding(
    engine: Path, tmp_path: Path, curve: str, expected: int
) -> None:
    # ZZZ ranks last but wins a reserved seat. Include it once in the top
    # even if its independent wallet cannot afford the entire 3% ladder.
    p = _plan(
        tmp_path,
        "base",
        "eqb",
        many=True,
        ceiling=50,
        split_prices=[100, 49, 120],
        paths=3,
        reserve=True,
    )
    _use_top(p, curve, 21)
    p["configurations"][0]["venue_funding_v1"]["okx"] = "100"
    row = _result(engine, p, tmp_path / "full")
    assert row["venue_funding_v1"]["okx"]["refusals"] >= 1
    first = _first_buys(tmp_path / "full")
    assert not any(source_id.startswith("okx:") for source_id, *_ in first)
    assert ("gate:AAA/USDT", F(100 - expected), expected, [3, 1, 500, 18, 2]) in first


@pytest.mark.parametrize("curve", ["log", "rank"])
def test_rotation_reprices_next_cycle_with_constant_q(
    engine: Path, tmp_path: Path, curve: str
) -> None:
    # AAA stays on three paths. At 01:00 its peer switches from Q=2 to Q=7.
    # The pending SELL retains its original 5% target through this change.
    prices = [100] + [96] * 60 + [120, 48]
    p = _plan(tmp_path, "base", "eqb", ceiling=50, split_prices=prices, paths=3, rotate=True)
    _use_top(p, curve, 2)
    row = _result(engine, p, tmp_path / "full")
    a = "gate:AAA/USDT"
    buys = [r for r in _first_buys(tmp_path / "full") if r[0] == a]
    assert buys == [
        (a, F(97), 3, [3, 2, 3, 1, 0]),
        (a, F("50.92"), 50, [3, 3, 7, 0, 1]),
    ]
    assert [F(o["price"]) for o in fills(tmp_path / "full") if o["source_id"] == a] == [
        97,
        F("101.85"),
        F("50.92"),
    ]
    check_restart(engine, tmp_path, p, row, stop=61)


@pytest.mark.parametrize("confirm", [False, True])
def test_rotated_empty_ladder_refreshes_only_on_confirmed_lift(
    engine: Path, tmp_path: Path, confirm: bool
) -> None:
    # An empty grid may adopt its new 50% step on a confirmed lift. The
    # anchor is the low of the five-minute interval, including pre-restart data.
    prices = [100] * 60 + [220, 200, 220, 220, 220] + ([220] if confirm else []) + [96]
    p = _plan(tmp_path, "base", "eqb", ceiling=50, split_prices=prices, paths=3, rotate=True)
    _use_top(p, "rank", 2)
    row = _result(engine, p, tmp_path / "full")
    a = "gate:AAA/USDT"
    (first,) = [r for r in _first_buys(tmp_path / "full") if r[0] == a]
    if confirm:
        assert first == (a, F(100), 50, [3, 3, 7, 0, 1])
    else:
        assert first == (a, F(97), 3, [3, 2, 3, 1, 0])
    check_restart(engine, tmp_path, p, row, stop=63)


@pytest.mark.parametrize(
    "spec",
    [
        {},
        {"curve": True},
        {"curve": 3},
        {"curve": "linear"},
        {"curve": "rank0"},
        {"curve": "rank6"},
        {"curve": "rank", "extra": 1},
    ],
)
def test_top_rejects_invalid_curve(engine: Path, tmp_path: Path, spec: Row) -> None:
    p = _plan(tmp_path, "base", "eqb", ceiling=50, split_prices=[100, 49, 120])
    _use_top(p, "rank", 2)
    policy = p["configurations"][0]["mr_v1"]["listing_study_v1"]
    policy["top_rank_v1"] = spec
    with pytest.raises(ValueError, match="invalid path scale"):
        study.policy_steps(policy)
    run_failure(engine, p, tmp_path / "bad")


@pytest.mark.parametrize(
    "wave",
    [study.WIDE_WAVE, *study.SPLIT_WAVES, study.PATH_WAVE, study.TOP_WAVE, study.FAST_WAVE],
)
def test_wide_batch_keeps_order_sensitive_trades(engine: Path, tmp_path: Path, wave: int) -> None:
    p = _plan(
        tmp_path,
        "base",
        "eqb",
        intraminute=True,
        split_prices=[100, 49, 110] if wave != study.WIDE_WAVE else None,
    )
    base = p["configurations"][0]
    cases = study.settings(wave)
    configs = [
        dict(base, id=cid, mr_v1=dict(base["mr_v1"], listing_study_v1=policy))
        for cid, policy in cases.items()
    ]
    p.update(configurations=configs, start_ms=START, end_ms=START + 180000, threads=4)
    reference: dict[tuple[str, str], tuple[str, Row, Row]] = {}
    for order in ("OHLC", "OLHC"):
        for fast in (False, True):
            folder = tmp_path / f"{order}-{fast}"
            p.update(
                intraminute_order_v1=order,
                selection_optimizations=fast,
                output_dir=str(folder / "engine"),
            )
            summary = runner.engine_run(engine, p, folder)["summary"]
            rows = engine_results(folder / "engine", summary)
            for row, cid in zip(rows, cases, strict=True):
                assert row["id"] == cid
                totals = study.step_totals(row["portfolio_selection"], cases[cid])
                result = (row["trade_hash"], row["total"], totals)
                if fast:
                    assert reference[order, cid] == result
                else:
                    reference[order, cid] = result
    assert all(reference["OHLC", c][0] != reference["OLHC", c][0] for c in cases)


@pytest.mark.parametrize("fault", ["missing", "digest", "binding", "oversized", "offset", "linked"])
def test_bad_bindings_fail(engine: Path, tmp_path: Path, fault: str) -> None:
    p = _plan(tmp_path, "eqb", "usdt")
    p.update(start_ms=START, end_ms=START + 180000)
    side = p["usdt_counts_v1"]
    path = Path(side["path"])
    if fault == "missing":
        del p["usdt_counts_v1"]
    elif fault == "digest":
        side["sha256"] = "ff" * 32
    elif fault == "linked":
        p["configurations"][0]["mr_v1"]["local_tp"] = "step"
    else:
        data = bytearray(path.read_bytes())
        data[{"binding": 32, "offset": 8, "oversized": 65}[fault]] ^= 1
        path.write_bytes(data)
        side["sha256"] = runner.sha256(path)
    run_failure(engine, p, tmp_path / "bad")


def test_other_quotes_alone_do_not_reactivate_a_usdt_market(engine: Path, tmp_path: Path) -> None:
    p = _plan(tmp_path, "base", "eqb")
    p.update(start_ms=START, end_ms=START + 180000)
    side = p["usdt_counts_v1"]
    path = Path(side["path"])
    data = bytearray(path.read_bytes())
    struct.pack_into("<H", data, 64, 0)
    path.write_bytes(data)
    side["sha256"] = runner.sha256(path)
    selection = _result(engine, p, tmp_path / "full")["portfolio_selection"]
    (chosen,) = selection["end_selected"]
    assert chosen["source_id"] == "gate:BBB/USDT"
    assert selection["selected_by_step"][9] == 1
