"""The two aggregate TP scopes share marks, but only a new quote can fill a LIMIT."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts.research_sweep_matrix import _digest
from scripts.results_viewer_jobs import _raw_frames
from scripts.run_venue_funding import TP_POLICY

from .test_leader_prepost import _job, _result
from .test_market_rule_execution import check_restart, dated
from .test_research_sweep_gap_policy import START, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills
from .test_sweep_portfolio_selection import feature_file, observation
from .test_token_unit_execution import event

Row = dict[str, Any]


def _scope(plan: Row, venue: bool, level: str = "2") -> None:
    plan["record_tp_signals_v1"] = True
    plan["configurations"][0].update(
        tp_freshness_v1=TP_POLICY,
        exchange_tp_pct=level if venue else "8",
        global_tp_pct="8" if venue else level,
        venue_funding_v1={"gate": "10000"},
    )


def _quotes(root: Path, plan: Row, a: Row, b: Row) -> None:
    plan["sources"] = [a, b]
    plan["selection_features"] = feature_file(
        root / "mix.bin",
        [a, b],
        {k["id"]: [observation(0.3)] for k in (a, b)},
        calendar=plan.get("token_units_v1"),
    )


def _signals(root: Path) -> list[tuple[int, int]]:
    return [
        (q["scope_index"], q["timestamp_ms"] - START)
        for q in _raw_frames(root / "full/engine/series.bin")
        if q["kind"] == "balance_tp_start_v1"
    ]


@pytest.mark.parametrize("venue", [False, True])
@pytest.mark.parametrize(
    "later,sale", [([], []), ([102], [(2, 100)]), ([100, 101], [(3, 100)]), ([98, 99], [(3, 98)])]
)
def test_last_quote_places_but_does_not_fill(
    tmp_path: Path, engine: Path, venue: bool, later: list[int], sale: list[tuple[int, int]]
) -> None:
    plan = _job(tmp_path, [(100,) * 4] + [(106,) * 4] * 3)
    b = source(tmp_path / "data", "gate", "B", [100, *later], [0, *range(2, 2 + len(later))])
    _quotes(tmp_path, plan, plan["sources"][0], b)
    _scope(plan, venue)
    row = _result(engine, plan, tmp_path / "full")
    assert row["tp_freshness_v1"] == TP_POLICY
    assert _signals(tmp_path)[0] == (int(venue), MINUTE)
    assert [
        (t["timestamp_ms"] - START, F(t["price"]))
        for t in fills(tmp_path / "full")
        if t["side"] == "SELL"
    ] == [(m * MINUTE, p) for m, p in sale]
    if not later:
        assert F(row["balances"]["total"]["spent"]) == 200
    check_restart(engine, tmp_path, plan, row, 2)


@pytest.mark.parametrize("venue", [False, True])
def test_missing_quote_uses_rules_at_signal_and_restarts(
    tmp_path: Path, engine: Path, venue: bool
) -> None:
    # B has no price at the signal, but the fresh minimum is already 101.
    # Preserve that limit across recovery and require a real crossing.
    plan = dated(tmp_path, [100, 106, 106], {})
    b = source(tmp_path / "data", "gate", "B", [100, 102], [0, 2])
    _quotes(tmp_path, plan, plan["sources"][0], b)
    rules = plan["market_rules_v1"]
    first = dict(
        id=b["id"], sha256=b["sha256"], at_ms=START, rules=b["rules"], block_buy=False, cancel=False
    )
    rules["events"].extend(
        [first, dict(first, at_ms=START + MINUTE, rules=dict(b["rules"], min_cost="101"))]
    )
    rules["events"].sort(key=lambda e: (e["at_ms"], e["id"]))
    rules["sha256"] = _digest(rules["events"])
    _scope(plan, venue)
    row = _result(engine, plan, tmp_path / "full")
    assert _signals(tmp_path)[0] == (int(venue), MINUTE)
    assert [
        (t["timestamp_ms"] - START, F(t["price"]))
        for t in fills(tmp_path / "full")
        if t["side"] == "SELL"
    ] == [(2 * MINUTE, 101)]
    check_restart(engine, tmp_path, plan, row, 2)


@pytest.mark.parametrize("venue", [False, True])
def test_unsellable_fifo_tail_does_not_fund_tp(tmp_path: Path, engine: Path, venue: bool) -> None:
    # 0.6 at 100 plus 0.6 at 95. Only one whole unit may be offered.
    # At 102 the full basket clears 4% of 117, but its sellable part does not.
    plan = dated(
        tmp_path,
        [100, 94, 102, 104, 104],
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.1", min_amount="0.6"),
        minute=2,
    )
    _scope(plan, venue, "4")
    row = _result(engine, plan, tmp_path / "full")
    assert _signals(tmp_path) == [(int(venue), 3 * MINUTE)]
    assert F(row["balances"]["total"]["spent"]) == 117
    assert [t["side"] for t in fills(tmp_path / "full")] == ["BUY", "BUY"]
    check_restart(engine, tmp_path, plan, row, 3)


@pytest.mark.parametrize("venue", [False, True])
@pytest.mark.parametrize("mark", [300, 194])
def test_conversion_keeps_residue_cost_and_loss(
    tmp_path: Path, engine: Path, venue: bool, mark: int
) -> None:
    # One unit becomes half a lot. Its gain cannot help B, but a loss still counts.
    plan = _job(tmp_path, [(100,) * 4] * 5)
    a = source(tmp_path / "data", "gate", "A", [100, 100, mark, mark], [0, 1, 3, 4])
    b = source(tmp_path / "data", "gate", "B", [100, 100, 100, 100, 106])
    plan["token_units_v1"] = [event(a, old=2)]
    _quotes(tmp_path, plan, a, b)
    _scope(plan, venue)
    row = _result(engine, plan, tmp_path / "full")
    assert _signals(tmp_path) == ([(int(venue), 4 * MINUTE)] if mark == 300 else [])
    assert F(row["balances"]["total"]["spent"]) == 200
    units = row["token_units_v1"][a["id"]]
    assert F(units["residue_spent"]) == 100
    assert F(units["adjustments"][0]["residue"]) == F(1, 2)
    check_restart(engine, tmp_path, plan, row, 4)


@pytest.mark.parametrize("venue", [False, True])
def test_raised_minimum_notional_cannot_supply_profit(
    tmp_path: Path, engine: Path, venue: bool
) -> None:
    plan = dated(tmp_path, [100, 104, 106, 107], dict(min_cost="106"))
    _scope(plan, venue)
    row = _result(engine, plan, tmp_path / "full")
    assert _signals(tmp_path)[0] == (int(venue), 2 * MINUTE)
    assert [F(t["price"]) for t in fills(tmp_path / "full") if t["side"] == "SELL"] == [106]
    check_restart(engine, tmp_path, plan, row, 2)
