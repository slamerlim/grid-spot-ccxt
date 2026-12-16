"""Matching, signal counts, and economic ownership of concurrent LIMIT exits."""

import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import stability_independent as current
from scripts import stability_minute as prior
from scripts.research_daily import checked_signals
from scripts.stability_minute_audit import MinuteAudit
from scripts.stability_report import SCOPES, _Book


def test_only_the_tp_restart_differs_across_arms() -> None:
    assert len(current.BY_ID) == len(current.ARMS) == 10
    for old, new in zip(prior.ARMS[:10], current.ARMS, strict=True):
        assert old.family == new.parent and old.release and new.release
        assert new.config() == dict(
            old.config(),
            id=old.config()["id"] + "-independent",
            independent_minute_tp_cycles_v1=True,
        )
    for group in current.GROUPS:
        plan = dict(
            configurations=current.configurations(group),
            selection_review_minutes=60 if group == "standard" else 15,
            observed_bars_v1=group != "complete",
            release_closed_pairs_on_global_tp_v1=True,
            release_closed_pairs_on_venue_tp_v1=True,
            reprice_sell_on_scope_tp_v1=True,
            reprice_sell_on_new_minute_v1=True,
            delay_buy_1m_v1=True,
            grid_buy_policy_v2="skip",
            single_daily_v1=True,
        )
        current.validate_plan(plan, group)
        with pytest.raises(ValueError):
            prior.validate_plan(plan, group)
        with pytest.raises(ValueError):
            current.validate_plan(dict(plan, release_closed_pairs_on_venue_tp_v1=False), group)
        with pytest.raises(ValueError):
            current.validate_plan(dict(plan, configurations=prior.configurations(group)), group)


def test_mixed_completed_open_and_empty_exits_are_three_signals() -> None:
    times = [(1000, "total"), (2000, "total"), (3000, "total")]
    episodes = [
        dict(start_ms=t, scope=s, original=int(i < 2), remaining=int(i == 0))
        for i, (t, s) in enumerate(times)
    ]
    cycles: dict[str, Any] = {
        "global": {"completed_count": 1, "exiting": False},
        "tp_exit_episodes_v1": episodes,
        "independent_minute_tp_cycles_v1": True,
    }
    assert checked_signals(["total"], times, [0, 60000], cycles)["global_tp"] == [3]
    for completed in [0, 2, 3]:
        cycles["global"]["completed_count"] = completed
        with pytest.raises(ValueError):
            checked_signals(["total"], times, [0, 60000], cycles)
    cycles["global"]["completed_count"] = 1
    del cycles["independent_minute_tp_cycles_v1"]
    with pytest.raises(ValueError):
        checked_signals(["total"], times, [0, 60000], cycles)


@pytest.mark.parametrize("scope", ["gate", "total"])
def test_detached_sale_does_not_feed_new_target(tmp_path: Path, scope: str) -> None:
    # Both claims are live at 61 seconds. Only A crosses its own LIMIT at 120.
    rules = dict(price_mode="tick", price_tick="1", amount_tick="1", min_amount="1", min_cost="1")
    sources = {}
    for symbol, prices in [
        ("gate:A", [(100, 110, 100, 105), (105, 105, 103, 105), (108, 108, 108, 108)]),
        ("gate:B", [(100, 100, 100, 100), (100, 108, 99, 105), (104, 104, 104, 104)]),
    ]:
        path = tmp_path / symbol
        path.write_bytes(
            b"".join(struct.pack("<qffff", i * 60000, *p) for i, p in enumerate(prices))
        )
        sources[symbol] = dict(path=str(path), records=3, rules=rules)
    book = _Book(180000, set())
    book.strategy = dict(
        step_pct=5, tp_pct=9, grid_depth_pct=60, exchange_tp_pct=2, global_tp_pct=2
    )
    book.minute = MinuteAudit(True)
    book.independent = True
    phases = (0, 1, 2, 3)
    for i, symbol in enumerate(sources):
        book.feed(
            dict(
                kind="portfolio_phase_v1",
                at=i * 60000,
                fills=[[symbol, True, "100", "100"]],
                audit=[["seed", "100", "1", 1]],
                spent=str(100 * (i + 1)),
            ),
            sources,
            phases,
        )
        book.feed(
            dict(
                kind="balance_tp_start_v1",
                timestamp_ms=i * 60000 + 1000,
                scope_index=SCOPES.index(scope),
            ),
            sources,
            phases,
        )
    assert book.spent == 200 and book.cycles[scope].spent == 0
    kind = "global" if scope == "total" else "venue"
    book.feed(
        dict(
            kind="portfolio_phase_v1",
            at=120000,
            fills=[["gate:A", False, "105", "-100"]],
            audit=[[kind, "108", "1", 1]],
            spent="100",
        ),
        sources,
        phases,
    )
    assert book.spent == 100 and book.cycles[scope].rp == 0
    realized = F("4.59")
    assert book.days["gate", 0].rp == realized
    assert book.cycles["total"].rp == (realized if scope == "gate" else 0)
    book.finish(sources, phases)
    wait = book.minute.summary()["total"]
    assert wait["open_positions"] == wait["filled_positions"] == 1
    assert wait["buys_during_" + kind + "_exit"] == 1


def test_top_annual_leaders_share_four_checked_books_without_a_second_replay() -> None:
    from itertools import product

    from scripts import stability_top_leaders as top

    design = {(20, 15, observed, seats) for observed, seats in product((False, True), repeat=2)}
    for arm in top.ARMS:
        point = (arm.top, arm.review, arm.observed, arm.seats)
        assert point not in design
        design.add(point)
        cfg = arm.config()
        parent = current.ARMS[int(arm.parent[1:]) - 1].config()
        parent["portfolio_selection_v1"]["top_k"] = arm.top
        assert cfg == dict(parent, id=cfg["id"])
        assert cfg["portfolio_selection_v1"].get("one_per_venue", False) is arm.seats
    assert len(top.BY_ID) == len(top.ARMS) == 12
    assert design == set(product((20, 40), (15, 60), (False, True), (False, True)))
    for group in top.GROUPS:
        plan = dict(
            configurations=top.configurations(group),
            selection_review_minutes=int(group[-2:]),
            observed_bars_v1=group.startswith("observed"),
            release_closed_pairs_on_global_tp_v1=True,
            release_closed_pairs_on_venue_tp_v1=True,
            reprice_sell_on_scope_tp_v1=True,
            reprice_sell_on_new_minute_v1=True,
            delay_buy_1m_v1=True,
            grid_buy_policy_v2="skip",
            single_daily_v1=True,
        )
        top.validate_plan(plan, group)
        with pytest.raises(ValueError):
            top.validate_plan(dict(plan, selection_review_minutes=30), group)
        with pytest.raises(ValueError):
            top.validate_plan(dict(plan, observed_bars_v1=not plan["observed_bars_v1"]), group)
