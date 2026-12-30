"""Black-box checks for confirmed BUY and local SELL repricing with inventory."""

import json
import struct
from collections.abc import Sequence
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts.research_sweep import sha256
from scripts.research_sweep_matrix import _digest

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart, dated
from .test_research_sweep_gap_policy import START, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills, phases
from .test_sweep_mr_ranked_funding import _funded
from .test_sweep_mr_windows import _windows
from .test_sweep_portfolio_selection import feature_file, observation

Row = dict[str, Any]


def _plan(
    root: Path,
    prices: Sequence[float],
    minutes: list[int],
    *,
    wick: bool = False,
    lower_wick: bool = False,
) -> Row:
    market = source(root / "prices", "gate", "AAA", prices, minutes)
    if wick or lower_wick:
        path = Path(market["path"])
        data = bytearray(path.read_bytes())
        if wick:
            struct.pack_into("<f", data, 24 * minutes.index(2) + 12, 104)
        if lower_wick:
            struct.pack_into("<f", data, 24 * minutes.index(56) + 16, 117)
        path.write_bytes(data)
        market["sha256"] = sha256(path)
    plan = _funded(root, [market], {"AAA": [0.9]}, False)
    plan["configurations"][0]["mr_v1"].update(local_tp="fixed", lift_open_grid=True)
    return plan


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("repeat", [False, True])
def test_lift_uses_confirmed_minimum_and_original_sell(
    engine: Path, tmp_path: Path, order: str, repeat: bool
) -> None:
    # BUY 96 sets SELL 103.68. The confirmed minimum 102 raises it to
    # 105.76, so 104 cannot sell. At 104 the original basis gives 107.83.
    # Chaining the rounded 105.76 instead would charge another tick.
    minutes = [0, 1, 2, 4, 7, 8] + ([13, 14] if repeat else [9])
    prices = [100, 95, 103, 102, 102 if repeat else 103, 104] + ([104, 108] if repeat else [106])
    plan = _plan(tmp_path, prices, minutes)
    plan["intraminute_order_v1"] = order
    row = _result(engine, plan, tmp_path / "full")
    buy, sale = fills(tmp_path / "full")
    assert row["grid_uplifts_v1"]["raised_with_sell"] == 1 + int(repeat)
    assert F(buy["price"]) == 96 and F(sale["price"]) == F("107.83" if repeat else "105.76")
    assert sale["timestamp_ms"] == START + minutes[-1] * MINUTE
    check_restart(engine, tmp_path, plan, row, stop=4 if order == "OHLC" else 6)


@pytest.mark.parametrize(
    ("anchor", "bid", "quantity", "posted"),
    [(100, "92.16", 2, 0), (102, "94", 1, 7)],
)
def test_lift_reprices_and_resizes_the_remaining_buys(
    engine: Path, tmp_path: Path, anchor: int, bid: str, quantity: int, posted: int
) -> None:
    # A 93 quote minimum needs two units at 92.16 but just one at 94.
    # Only the unfilled levels move. The previous purchase remains one at 96.
    plan = _plan(tmp_path, [100, 95, anchor, anchor, 91, 110], [0, 1, 2, 7, 8, 9])
    plan["sources"][0]["rules"]["min_cost"] = "93"
    plan["configurations"][0]["venue_funding_v1"]["gate"] = "5000"
    _result(engine, plan, tmp_path / "full")
    first, second, sale = fills(tmp_path / "full")
    assert (F(first["price"]), F(first["quantity"])) == (F(96), F(1))
    assert (F(second["price"]), F(second["quantity"])) == (F(bid), F(quantity))
    assert F(sale["quantity"]) == 1 + quantity
    audit = phases(tmp_path / "full")[1]["audit"][0]
    assert (audit[6], audit[9]) == (START + posted * MINUTE, 21)


@pytest.mark.parametrize("budget", ["1600", "1430"])
def test_lift_replaces_remaining_levels_or_preserves_both_sides(
    engine: Path, tmp_path: Path, budget: str
) -> None:
    # The initial ladder costs 1425.12456 including fees. Its replacement
    # needs more than 1430. Both paths must retain exactly 21 unfilled BUYs.
    plan = _plan(tmp_path, [100, 95, 102, 102, 97, 93, 91, 104], [0, 1, 2, 7, 8, 9, 10, 11])
    plan["configurations"][0]["venue_funding_v1"]["gate"] = budget
    row = _result(engine, plan, tmp_path / "full")
    first, second, sale = fills(tmp_path / "full")
    assert F(first["price"]) == 96
    price, minute, posted = (94, 9, 7) if budget == "1600" else (F("92.16"), 10, 0)
    assert F(second["price"]) == price and second["timestamp_ms"] == START + minute * MINUTE
    audit = phases(tmp_path / "full")[1]["audit"][0]
    assert (audit[6], audit[9]) == (START + posted * MINUTE, 21)
    anchor = 102 if budget == "1600" else 100
    reserved = sum((anchor * 100 * F("0.96") ** n) // 1 for n in range(2, 23))
    assert F(audit[8]) == F(reserved, 100)
    # Another BUY replaces the raised SELL with one TP on the new average.
    assert F(sale["quantity"]) == 2
    assert F(sale["price"]) == (F("102.60") if budget == "1600" else F("101.61"))
    check_restart(engine, tmp_path, plan, row, stop=4)


@pytest.mark.parametrize("reason", ["reset", "cross", "insufficient", "disabled"])
def test_preserve_existing_sell(engine: Path, tmp_path: Path, reason: str) -> None:
    # A drop below 100 resets confirmation. At minute 7 a crossing still
    # belongs to the existing order. A rejected uplift keeps that order too.
    minutes = [0, 1, 2, 6, 7, 8]
    prices = [100, 95, 102, 99 if reason == "reset" else 102, 102, 104]
    if reason == "cross":
        del prices[4]
        minutes.pop()
    plan = _plan(tmp_path, prices, minutes)
    cfg = plan["configurations"][0]
    if reason == "insufficient":
        cfg["venue_funding_v1"]["gate"] = "1430"
    elif reason == "disabled":
        del cfg["mr_v1"]["lift_open_grid"]
    _result(engine, plan, tmp_path / "full")
    _, sale = fills(tmp_path / "full")
    assert sale["timestamp_ms"] == START + minutes[-1] * MINUTE and F(sale["price"]) == F("103.68")


def test_full_wick_sale_leaves_no_sell_to_lift(engine: Path, tmp_path: Path) -> None:
    # The High sells both units. A later rise cannot lift or fill that SELL again.
    plan = _plan(tmp_path, [100, 91, 101, 101, 101, 102], [0, 1, 2, 3, 8, 9], wick=True)
    row = _result(engine, plan, tmp_path / "full")
    _, _, sale = fills(tmp_path / "full")
    assert sale["timestamp_ms"] == START + 2 * MINUTE + 1000
    assert F(sale["price"]) == F("101.61") and F(sale["quantity"]) == 2
    assert row["grid_uplifts_v1"]["raised_with_sell"] == 0
    check_restart(engine, tmp_path, plan, row, stop=3)


def test_new_buy_after_full_wick_sale_rearms_lift(engine: Path, tmp_path: Path) -> None:
    # SELL 103.19 closes both units. The next 3% grid buys one at 100.09
    # in the same candle. Five minutes at 105 raise only its own SELL.
    plan = _plan(
        tmp_path,
        [100, 93, 99, 100, 105, 105, 109, 111],
        [0, 1, 2, 3, 4, 9, 10, 11],
        wick=True,
    )
    market = plan["sources"][0]
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin", [market], {market["id"]: [observation(0.9, pairs=2)]}
    )
    _windows(tmp_path, plan, {}, bytes(24 * 16))
    plan["configurations"][0]["venue_funding_v1"]["gate"] = "5000"
    row = _result(engine, plan, tmp_path / "full")
    _, _, sale, entry, final = fills(tmp_path / "full")
    assert F(sale["quantity"]) == 2 and F(sale["price"]) == F("103.19")
    assert entry["timestamp_ms"] == START + 2 * MINUTE + 2000
    assert F(entry["price"]) == F("100.09") and F(entry["quantity"]) == 1
    assert F(final["quantity"]) == 1 and F(final["price"]) == F("110.00")
    assert final["timestamp_ms"] == START + 11 * MINUTE
    check_restart(engine, tmp_path, plan, row, stop=6)


@pytest.mark.parametrize("scope", ["global", "venue"])
def test_scope_sell_supersedes_raised_local_sell(engine: Path, tmp_path: Path, scope: str) -> None:
    # BBB keeps net Equity above the threshold for 15 minutes. AAA's lifted
    # local SELL would wait for 105.76, while the scope LIMIT can sell at 104.
    offsets = [0, 1, 2, 7, 17, 18]
    markets = [
        source(tmp_path / "prices", "gate", "AAA", [100, 95, 102, 102, 104, 105], offsets),
        source(tmp_path / "prices", "gate", "BBB", [100, 39] + [69.5] * 4, offsets),
    ]
    plan = _funded(tmp_path, markets, {"AAA": [0.95], "BBB": [0.8]}, False)
    cfg = plan["configurations"][0]
    cfg["mr_v1"].update(local_tp="fixed", lift_open_grid=True)
    cfg["venue_funding_v1"]["gate"] = "3200"
    if scope == "venue":
        cfg.update(exchange_tp_pct="3", global_tp_pct="5")
    row = _result(engine, plan, tmp_path / "full")
    (episode,) = row["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert episode["start_ms"] == START + 17 * MINUTE
    _, sale = [t for t in fills(tmp_path / "full") if t["source_id"] == markets[0]["id"]]
    assert (sale["exit_scope"], F(sale["price"]), sale["timestamp_ms"]) == (
        scope,
        F(104),
        START + 18 * MINUTE,
    )
    check_restart(engine, tmp_path, plan, row, stop=5)


@pytest.mark.parametrize("addition", [False, True])
def test_withdrawn_lifted_tail_after_lot_change(
    engine: Path, tmp_path: Path, addition: bool
) -> None:
    # The first 0.01 lot cost 96 per unit before the anchor rose to 102.
    # Repricing the entire ladder at 102 would inflate its original budget.
    # The next minimum rises to 1. Ranking then drops the funded BUY tail.
    prices = [100, 95, 102, 102, 93 if addition else 102, 102, 102, 102, 110]
    plan = _plan(tmp_path, prices, [0, 1, 2, 7, 8, 60, 120, 121, 122])
    market = plan["sources"][0]
    rules = dated(
        tmp_path / "rules",
        prices,
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.01", min_amount="0.01", min_cost="0.1"),
        minute=9,
    )["market_rules_v1"]
    for event in rules["events"]:
        event.update(id=market["id"], sha256=market["sha256"])
    rules["sha256"] = _digest(rules["events"])
    selected = observation(0.3)
    features = feature_file(
        tmp_path / "past.bin",
        [market],
        {market["id"]: [selected, (0, 0, 0, 0, 0, 0, 0), selected]},
    )
    # Bind the invented daily window to both epochs of this market's rules.
    data = Path(features["path"]).read_bytes()
    metadata = json.loads(data[32 : 32 + struct.unpack_from("<I", data, 8)[0]])
    precision = [[e["at_ms"], "tick", "0.01", 0, 0] for e in rules["events"]]
    binding = dict(
        schema="GRIDABN1",
        manifest=metadata["source_manifest_sha256"],
        plan_sha256=features["plan_sha256"],
        features={k: v for k, v in features.items() if k != "path"},
        precision={market["id"]: precision},
    )
    window = tmp_path / "dated.bin"
    window.write_bytes(b"GRIDWIN1" + _digest(binding).encode() + bytes(24 * 17))
    plan.update(
        schema="grid-research-sweep-plan-v2",
        market_rules_v1=rules,
        selection_features=features,
        windows_features_v1=dict(path=str(window), sha256=sha256(window)),
    )
    row = _result(engine, plan, tmp_path / "full")
    assert row["grid_uplifts_v1"]["raised_with_sell"] == 1
    *buys, sale = fills(tmp_path / "full")
    assert [F(t["price"]) for t in buys] == ([96, 94] if addition else [96])
    assert F(sale["quantity"]) == len(buys) * F("0.01")
    assert F(sale["price"]) == F("102.60" if addition else "105.76")
    check_restart(engine, tmp_path, plan, row, stop=6)


def _check_orders(root: Path, first_level: int, sell: F) -> list[F]:
    checkpoint = json.loads((root / "partial/engine/checkpoint.latest.json").read_bytes())
    pair = checkpoint["configurations"][0]["pairs"][0]
    _, *tail = pair["lower_buys_v1"]
    bids = [F(pair["buy"]), *(F(b[1]) for b in tail)]
    assert [pair["level"], *(b[0] for b in tail)] == list(range(first_level, 23))
    assert F(pair["sell"]) == sell and int(pair["accepted_sell_lots"]) == first_level - 1
    assert all(price < sell for price in bids)
    anchor = F(pair["anchor"])
    assert bids == [F((anchor * 100 * F("0.96") ** n) // 1, 100) for n in range(first_level, 23)]
    return bids


def test_lift_after_touch_stays_below_both_sells(engine: Path, tmp_path: Path) -> None:
    # 162 is exactly representable. Touching the accepted SELL cannot fill it.
    plan = _plan(tmp_path, [156.25, 149, 162, 161, 161, 173], [0, 1, 2, 3, 8, 9])
    plan["configurations"][0]["venue_funding_v1"]["gate"] = "10000"
    row = _result(engine, plan, tmp_path / "full")
    buy, sale = fills(tmp_path / "full")
    assert F(buy["price"]) == 150 and F(sale["price"]) == F("166.93")
    assert sale["timestamp_ms"] == START + 9 * MINUTE
    check_restart(engine, tmp_path, plan, row, stop=5)
    bids = _check_orders(tmp_path, 2, F("166.93"))
    assert bids[0] == F("148.37") and max(bids) < 162


def _lifted_plan(
    root: Path, anchor: float, finish: list[float], *, lower_wick: bool = False
) -> Row:
    # Several confirmed rises lift the second BUY well above the cost of the
    # original unit. No quote on the way up reaches the previous SELL.
    prices = [100.0, 95.0]
    minutes = [0, 1]
    for level in (103.5, 107, 110.75, 114.5, 118.5, 122.5, 127, 131.5, anchor):
        prices.extend([level, level])
        minutes.extend([minutes[-1] + 1, minutes[-1] + 6])
    minutes.extend(range(56, 56 + len(finish)))
    plan = _plan(root, prices + finish, minutes, lower_wick=lower_wick)
    plan["configurations"][0]["venue_funding_v1"]["gate"] = "10000"
    return plan


@pytest.mark.parametrize(
    ("anchor", "addition", "head", "ask", "final"),
    [
        # The tick-rounded TP on two lots equals BUY 3 in the first case
        # and falls two ticks below it in the second. Keep every bid,
        # apply the same 8% TP to BUY 3, then return to the basket TP.
        (133.927001953125, "123.42", "118.49", "127.97", "121.65"),
        (134, "123.49", "118.55", "128.04", "121.70"),
    ],
)
def test_new_average_raises_only_sell_above_remaining_buys(
    engine: Path,
    tmp_path: Path,
    anchor: float,
    addition: str,
    head: str,
    ask: str,
    final: str,
) -> None:
    plan = _lifted_plan(tmp_path, anchor, [123, 117, 130])
    row = _result(engine, plan, tmp_path / "full")
    first, second, third, sale = fills(tmp_path / "full")
    assert row["grid_uplifts_v1"]["raised_with_sell"] == 9
    assert [F(t["price"]) for t in (first, second, third)] == [96, F(addition), F(head)]
    assert third["timestamp_ms"] == START + 57 * MINUTE
    assert F(sale["quantity"]) == 3 and F(sale["price"]) == F(final)
    check_restart(engine, tmp_path, plan, row, stop=21)
    assert _check_orders(tmp_path, 3, F(ask))[0] == F(head)


@pytest.mark.parametrize("mark", [117, 123, 126])
def test_crossed_buys_precede_new_sell(engine: Path, tmp_path: Path, mark: int) -> None:
    # A gap and a wick reaching 117 both fill two bids. A Low of 123 fills one.
    two, wick = mark != 123, mark == 126
    plan = _lifted_plan(tmp_path, 134, [mark, 130], lower_wick=wick)
    row = _result(engine, plan, tmp_path / "full")
    _, *adds, sale = fills(tmp_path / "full")
    at = START + 56 * MINUTE + (2000 if wick else 0)
    assert [F(t["price"]) for t in adds] == [F("123.49"), F("118.55")][: 1 + int(two)]
    assert all(t["timestamp_ms"] == at for t in adds)
    assert sale["timestamp_ms"] > at
    assert F(sale["quantity"]) == 2 + int(two)
    assert F(sale["price"]) == F("121.70" if two else "128.04")
    check_restart(engine, tmp_path, plan, row, stop=20)
    _check_orders(tmp_path, 2, F("138.94"))


@pytest.mark.parametrize("paths", [1, 2, 3, 4, 5, 6, 7, 11])
def test_listing_only_rank_and_grid_ignore_shadow_history(
    engine: Path, tmp_path: Path, paths: int
) -> None:
    from scripts.leader_execution_audit import _check_mr

    markets = [
        source(tmp_path / "prices", "gate", asset, [100, 90, 110]) for asset in ("AAA", "ZZZ")
    ]
    plan = _funded(tmp_path, markets, {"AAA": [0.8], "ZZZ": [0.2]}, False)
    cfg = plan["configurations"][0]
    cfg["venue_funding_v1"]["gate"] = "10000"
    cfg["portfolio_selection_v1"]["top_k"] = 1
    cfg["mr_v1"] = dict(
        lower_entry=True,
        trail_minutes=5,
        trail_minimum=True,
        carry_gaps=True,
        sigma_days=90,
        spacing="narrow9",
        local_tp="fixed",
        lift_open_grid=True,
        cap_reentry=True,
        confirm_minutes=15,
    )
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin",
        markets,
        {m["id"]: [observation(s, pairs=paths)] for m, s in zip(markets, [0.8, 0.2], strict=True)},
    )
    # The 7/30 day scores favor AAA. ZZZ wins on 90 days unless a penalty leaks in.
    sigmas = struct.pack("<dd", 0.8, 0.6) * 24 + struct.pack("<dd", 0.2, 0.9) * 24
    digests = []
    for flags in (0, 63):
        _windows(tmp_path, plan, {markets[1]["id"]: bytes([flags]) * 24}, sigmas)
        out = tmp_path / f"run{flags}"
        plan["output_dir"] = str(out / "engine")
        frame = _result(engine, plan, out)
        _check_mr(cfg, frame, plan)
        assert not any(k.startswith("wick") for k in frame["mr_v1"])
        step = max(3, 10 - paths)
        assert set(frame["portfolio_selection"]["cycle_step_counts"]) == {str(step)}
        first = fills(out)[0]
        assert first["source_id"] == "gate:ZZZ/USDT"
        assert F(first["price"]) == 100 - step
        digests.append(frame["trade_hash"])
    assert digests[0] == digests[1]
