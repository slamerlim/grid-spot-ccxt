"""A confirmed same-venue rename moves ownership without synthetic trades."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts import asset_candles, asset_minutes, market_overview
from scripts import research_sweep as run
from tests.research.test_delist_execution import calendar
from tests.research.test_independent_minute_tp import MIN, independent
from tests.research.test_leader_prepost import _result
from tests.research.test_market_rule_execution import check_restart
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_single_daily import single_plan
from tests.research.test_sweep_daily import _bars
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_mr_ranked_funding import _funded
from tests.research.test_sweep_mr_windows import _windows
from tests.research.test_sweep_portfolio_selection import feature_file, observation
from tests.research.test_tp_fast_replay import engine as engine
from tests.research.test_tp_fast_replay import recover

Row = dict[str, Any]


def rename(a: Row, b: Row | None = None) -> Row:
    event = dict(
        id=a["id"],
        sha256=a["sha256"],
        to="gate:B/USDT",
        to_sha256=b["sha256"] if b else "",
        published_ms=START + MIN,
        stop_ms=START + 2 * MIN,
        resume_ms=START + 3 * MIN if b else 0,
        evidence_sha256="e" * 64,
    )
    return dict(calendar_sha256="c" * 64, events=[event])


@pytest.mark.parametrize(("target", "scope", "blocks"), [("2", "global", 3), ("15", "venue", 4)])
def test_pending_tp_keeps_owner_across_rename(
    engine: Path, tmp_path: Path, target: str, scope: str, blocks: int
) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 103, 999], [0, 1, 2])
    b = source(tmp_path / "in", "gate", "B", [105, 106], [4, 5])
    plan = dict(
        independent(tmp_path, [a, b], target),
        renames_v1=rename(a, b),
        delistings_v1=calendar(a, block=2, stop=2),
    )
    full = tmp_path / "full"
    summary = run.engine_run(engine, plan, full)["summary"]
    frame = summary["configurations"][0]
    assert summary["renames_v1"]["count"] == 1
    events = frame["renames_v1"]
    assert events == [e for e in _bars(full) if e["kind"] == "rename_v1"]
    days = [r for r in _bars(full) if r["kind"] == "balance_day_v1"]
    assert days
    for day in days:
        assert day["free_balance_v1"][1] == [
            [START + 2 * MIN, "103/1"],
            [START + 4 * MIN, "-103/1"],
        ]
    # The old high never triggers an exit. No price or fill can be borrowed
    # between announced resumption and the first observed target quote.
    assert [(e["action"], e["timestamp_ms"]) for e in events] == [
        ("halt", START + 2 * MIN),
        ("transfer", START + 4 * MIN),
    ]
    for event in events:
        assert event["source_id"] == a["id"] and event["target_id"] == b["id"]
        assert (F(event["quantity"]), F(event["spent"]), event["entry_ms"]) == (F(1), F(100), START)
    buy, sell, *_ = trades(full)
    assert buy["source_id"] == a["id"] and sell["source_id"] == b["id"]
    assert (sell["side"], sell["exit_scope"], F(sell["price"])) == ("SELL", scope, F(105))
    assert sell["timestamp_ms"] == START + 5 * MIN
    assert F(frame["balances"]["total"]["rp_total"]) == 5 - F(205, 500)
    assert frame["total"]["longest_hold_ms"] == 5 * MIN
    assert frame["aggregate_cycles"]["tp_exit_episodes_v1"][0]["remaining"] == 0
    recover(engine, tmp_path, plan, frame, blocks)
    assert _bars(tmp_path / "resumed") == _bars(full)


@pytest.mark.parametrize("present", [True, False])
def test_missing_market_or_unconfirmed_reopening_keeps_locked_cost(
    engine: Path, tmp_path: Path, present: bool
) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 97, 999, 500], [0, 1, 2, 5])
    b = source(tmp_path / "in", "gate", "B", [500, 600], [3, 4]) if present else None
    cal = rename(a, b)
    cal["events"][0]["resume_ms"] = 0
    plan = dict(
        independent(tmp_path, [a, b] if b else [a]),
        renames_v1=cal,
        delistings_v1=calendar(a, block=2, stop=2, resume=5),
    )
    full = tmp_path / "full"
    frame = run.engine_run(engine, plan, full)["summary"]["configurations"][0]
    assert [e["action"] for e in frame["renames_v1"]] == ["halt"]
    assert [t["side"] for t in trades(full)] == ["BUY"]
    assert F(frame["total"]["fees"]) == F("0.2")
    assert F(frame["total"]["spent"]) == 100
    assert F(frame["total"]["total_pnl"]) == F("-3.2")
    balance = frame["balances"]["total"]
    assert F(balance["base_cost_free"]) == 97
    assert F(balance["base_cost_used"]) == F(balance["quote_used"]) == 0
    recover(engine, tmp_path, plan, frame, 3)


def test_new_lot_and_tick_preserve_fee_and_fractional_inventory(
    engine: Path, tmp_path: Path
) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 96, 999], [0, 1, 2])
    a["rules"].update(amount_tick="0.1", min_amount="1.5")
    b = source(tmp_path / "in", "gate", "B", [100, 109, 112, 114], [3, 4, 5, 6])
    b["rules"].update(price_tick="5")
    markets = [a, b]
    features = feature_file(
        tmp_path / "features.bin", markets, {m["id"]: [observation(0.5)] for m in markets}
    )
    terms = [
        dict(
            id=m["id"],
            sha256=m["sha256"],
            at_ms=START,
            rules=m["rules"],
            block_buy=False,
            cancel=False,
        )
        for m in markets
    ]
    plan = dict(
        single_plan(tmp_path, a, features),
        sources=markets,
        schema="grid-research-sweep-plan-v2",
        market_rules_v1=dict(sha256="d" * 64, events=terms, policy="B1"),
        renames_v1=rename(a, b),
        delistings_v1=calendar(a, block=2, stop=2),
        result_output="framed_msgpack_v1",
    )
    plan["configurations"][0].update(
        prepost_full_grid_v1=True, exchange_tp_pct="15", global_tp_pct="15"
    )

    full = tmp_path / "full"
    frame = _result(engine, plan, full)
    buy, sale = trades(full)
    assert (F(buy["quantity"]), F(buy["price"])) == (F("1.5"), F(100))
    assert sale["source_id"] == b["id"] and sale["timestamp_ms"] == START + 5 * MIN
    assert (F(sale["quantity"]), F(sale["price"])) == (F(1), F(110))
    assert F(frame["total"]["spent"]) == 50
    assert F(frame["total"]["fees"]) == F(260, 500)
    assert F(frame["total"]["total_pnl"]) == 10 + 7 - F(260, 500)
    balance = frame["balances"]["total"]
    assert F(balance["rp_total"]) == 10 - F(210, 500)
    assert F(balance["base_cost_free"]) == 57 and F(balance["quote_used"]) == 0
    check_restart(engine, tmp_path, plan, frame, 6)


@pytest.mark.parametrize(
    "problem",
    [
        "duplicate",
        "same",
        "venue",
        "id",
        "to_sha256",
        "evidence_sha256",
        "notice",
        "early",
        "ratio",
    ],
)
def test_refuse_ambiguous_or_unbound_rename(engine: Path, tmp_path: Path, problem: str) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 103])
    b = source(tmp_path / "in", "gate", "B", [105, 106], [3, 4])
    cal = rename(a, b)
    event = cal["events"][0]
    if problem == "duplicate":
        cal["events"].append(event)
    elif problem == "same":
        event["to"] = a["id"]
    elif problem == "venue":
        event["to"] = "htx:B/USDT"
    elif problem == "notice":
        event["published_ms"] = event["stop_ms"]
    elif problem == "early":
        event["resume_ms"] += MIN
    else:
        event[problem] = "unbound"
    plan = dict(
        independent(tmp_path, [a, b]),
        renames_v1=cal,
        delistings_v1=calendar(a, block=2, stop=2),
    )
    run_failure(engine, plan, tmp_path / "full")


@pytest.mark.parametrize(("sell", "step"), [(True, MIN), (False, 60 * MIN)])
def test_rename_uses_held_step_and_moves_minute_chart_without_a_fill(
    engine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sell: bool, step: int
) -> None:
    # Simulate a missing old candle at both the stop and the transfer. Later
    # old-ticker quotes belong to a different token and must not value this lot.
    a = source(tmp_path / "in", "gate", "A", [100, 95, 999, 980], [0, 1, 5, 6])
    b = source(tmp_path / "in", "gate", "B", [95, 112 if sell else 98], [3, 4])
    markets = [a, b]
    plan = _funded(tmp_path, markets, {"A": [0.5], "B": [0.2]}, False)
    plan.update(
        renames_v1=rename(a, b),
        delistings_v1=calendar(a, block=2, stop=2, resume=5),
        delisting_exit_v1=True,
        selection_features=feature_file(
            tmp_path / "alt.bin",
            markets,
            {a["id"]: [observation(0.5)], b["id"]: [observation(0.2)]},
            resets=[dict(id=a["id"], sha256=a["sha256"], at_ms=START + 5 * MIN)],
        ),
    )
    _windows(tmp_path, plan, {}, bytes(2 * 24 * 16))
    full = tmp_path / "full"
    frame = _result(engine, plan, full)
    orders = trades(full)
    assert len(orders) == (2 if sell else 1)
    assert F(orders[0]["price"]) == 96 and orders[0]["source_id"] == a["id"]
    if sell:
        assert F(orders[1]["price"]) == F("99.84") and orders[1]["source_id"] == b["id"]
    assert F(frame["balances"]["total"]["quote_used"]) == 0
    assert F(frame["balances"]["total"]["base_cost_free"]) == 0
    assert F(frame["balances"]["total"]["base_cost_used"]) == (0 if sell else 98)
    check_restart(engine, tmp_path, plan, frame, 3)

    events = asset_minutes.MarketEvents(plan, "demo")
    for e in _bars(full):
        events.add(e)
    cid = plan["configurations"][0]["id"]
    assert events.counts[cid] == [1, int(sell)]
    end = START + 7 * MIN
    doc: Row = dict(start=START, end=end, sources={}, reopens={a["id"]: [START + 5 * MIN]})
    monkeypatch.setattr(asset_candles, "_ROOTS", (tmp_path / "in",))
    for m in markets:
        path = Path(m["path"])
        path = path.rename(path.parent / f"gate_USDT_{m['symbol'].split('/')[0]}.bin")
        doc["sources"][m["id"]] = asset_candles.links(
            dict(m, path=str(path), bytes=path.stat().st_size)
        )
    sid = tmp_path, "test", cid, "24-ohlc"
    monkeypatch.setattr(asset_minutes, "_lookup", lambda _: (tmp_path, doc))
    monkeypatch.setattr(
        asset_minutes,
        "_records",
        lambda _path, _doc, key, name: map(msgpack.unpackb, events.streams[key, name]),
    )
    old = asset_minutes.history_window(sid, a["id"], START, end, step, stops=(START + 2 * MIN,))
    new = asset_minutes.history_window(sid, b["id"], START, end, step, stops=())
    assert old["fill_count"] == 1 and old["points"][-1][1:] == (0, 0, 0, 0)
    assert max(v for _, v in old["total_pnl"]) == 0
    assert new["fill_count"] == int(sell)
    assert new["points"][1] == (START + 3 * MIN, 1, 96, 0, 0)
    assert new["total_pnl"][-1][1] == F(frame["total"]["total_pnl"])
    result = market_overview._summary(new, doc["sources"][b["id"]], [], end)
    assert result and result["total_pnl"] == F(frame["total"]["total_pnl"])
    assert result["buy_count"] == 0 and result["sell_count"] == int(sell)
    paused = asset_minutes.history_window(
        sid, a["id"], START + 2 * MIN, START + 4 * MIN, step, stops=(START + 2 * MIN,)
    )
    assert paused["total_pnl"][:2] == [(START + 2 * MIN, F("-1.192")), (START + 3 * MIN, 0)]


def test_transferred_position_cannot_claim_unrelated_ticker_on_another_venue(
    engine: Path, tmp_path: Path
) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 95, 999, 101], [0, 1, 2, 60])
    b = source(tmp_path / "in", "gate", "B", [95, 97, 99, 112], [3, 4, 60, 61])
    other = source(tmp_path / "in", "htx", "B", [100, 95, 95, 95, 98], [0, 1, 3, 5, 60])
    markets = [a, b, other]
    plan = _funded(tmp_path, markets, {"A": [0.8, 0.5], "B": [0.5, 0.2]}, False)
    plan.update(
        renames_v1=rename(a, b),
        delistings_v1=calendar(a, block=2, stop=2),
        delisting_exit_v1=True,
        selection_features=feature_file(
            tmp_path / "alt.bin",
            markets,
            {m["id"]: [observation(v)] * 2 for m, v in zip(markets, (0.8, 0.2, 0.9), strict=True)},
        ),
    )
    _windows(tmp_path, plan, {}, bytes(3 * 24 * 16))
    full = tmp_path / "full"
    frame = _result(engine, plan, full)
    assert [(t["side"], t["source_id"]) for t in trades(full)] == [
        ("BUY", a["id"]),
        ("BUY", other["id"]),
        ("SELL", b["id"]),
    ]
    assert F(frame["total"]["spent"]) == 96
    # Restore with both B symbols held and continue through a ranking review.
    check_restart(engine, tmp_path, plan, frame, 4)


def test_small_step_residue_alone_moves_to_new_symbol(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 115, 999])
    a["rules"].update(amount_tick="0.1", min_amount="1.5")
    b = source(tmp_path / "in", "gate", "B", [95, 112], [3, 4])
    markets = [a, b]
    features = feature_file(
        tmp_path / "features.bin",
        markets,
        {a["id"]: [observation(0.5)], b["id"]: [observation(0.0)]},
    )
    terms = [
        dict(
            id=m["id"],
            sha256=m["sha256"],
            at_ms=START,
            rules=m["rules"],
            block_buy=False,
            cancel=False,
        )
        for m in markets
    ]
    terms.append(
        dict(
            terms[0],
            at_ms=START + MIN,
            rules=dict(a["rules"], min_amount="1", amount_tick="1"),
            cancel=True,
        )
    )
    plan = dict(
        single_plan(tmp_path, a, features),
        sources=markets,
        schema="grid-research-sweep-plan-v2",
        market_rules_v1=dict(sha256="d" * 64, events=terms, policy="B1"),
        renames_v1=rename(a, b),
        delistings_v1=calendar(a, block=2, stop=2),
        result_output="framed_msgpack_v1",
    )
    plan["configurations"][0].update(
        prepost_full_grid_v1=True, exchange_tp_pct="15", global_tp_pct="15"
    )
    full = tmp_path / "full"
    frame = _result(engine, plan, full)
    for event in frame["renames_v1"]:
        assert F(event["quantity"]) == F("0.5") and F(event["spent"]) == 50
        assert event["entry_ms"] == START
    assert len(frame["renames_v1"]) == 2
    assert all(t["source_id"] == a["id"] for t in trades(full))
    assert F(frame["balances"]["total"]["base_cost_free"]) == 56
    assert F(frame["total"]["spent"]) == 50
    check_restart(engine, tmp_path, plan, frame, 4)


def test_preperiod_rename_no_position_and_no_synthetic_trade(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "gate", "A", [99, 999], [0, 4])
    b = source(tmp_path / "in", "gate", "B", [100, 100], [3, 4])
    plan = dict(
        independent(tmp_path, [a, b]),
        start_ms=START + 3 * MIN,
        renames_v1=rename(a, b),
        delistings_v1=calendar(a, block=2, stop=2),
    )
    full = tmp_path / "full"
    frame = run.engine_run(engine, plan, full)["summary"]["configurations"][0]
    assert frame["renames_v1"] == []
    assert [(t["side"], t["source_id"]) for t in trades(full)] == [("BUY", b["id"])]
