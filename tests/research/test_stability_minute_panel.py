from fractions import Fraction as F
from itertools import product
from typing import Any

import pytest

from scripts.stability_leader_report import _rank
from scripts.stability_minute import ARMS, BY_ID, GROUPS, configurations, validate_plan
from scripts.stability_minute_report import _wait_days, contrasts


def test_exact_minute_panel_has_four_matched_hold_controls() -> None:
    assert len(ARMS) == len(BY_ID) == 14
    assert [len(configurations(k)) for k in GROUPS] == [6, 2, 2, 2, 2]
    assert [a.parent for a in ARMS[:7]] == ["S01", "S02", "S07", "S08", "S09", "S10", "S13"]
    for a in ARMS:
        cfg = a.config()
        assert cfg["global_tp_pct"] == "2.0"
        assert all(F(val).denominator == 1 for k, val in cfg.items() if k.endswith("_pct"))
    for a, b in zip(ARMS[2:6], ARMS[10:], strict=True):
        assert a.release and not b.release and a.base == b.base
        assert dict(a.config(), id=a.config()["id"] + "-holdvenue") == b.config()
    anchor = ARMS[6].config()
    for a, key in zip(ARMS[7:10], ("exchange_tp_pct", "step_pct", "tp_pct"), strict=True):
        assert {k for k in anchor if anchor[k] != a.config()[k]} == {"id", key}
        assert F(anchor[key]) - F(a.config()[key]) == 1


@pytest.mark.parametrize("group", GROUPS)
def test_reject_wrong_restart_or_mixed_cadences(group: str) -> None:
    plan = dict(
        configurations=configurations(group),
        selection_review_minutes=60 if group == "standard" else 15,
        observed_bars_v1=not group.startswith("complete"),
        release_closed_pairs_on_global_tp_v1=True,
        release_closed_pairs_on_venue_tp_v1=not group.endswith("hold"),
        reprice_sell_on_scope_tp_v1=True,
        reprice_sell_on_new_minute_v1=True,
        grid_buy_policy_v2="skip",
        single_daily_v1=True,
    )
    validate_plan(plan, group)
    # Reading an authenticated archive keeps the original execution semantics.
    validate_plan(dict(plan, delay_buy_1m_v1=True), group)
    change: dict[str, Any]
    for change in (
        {"release_closed_pairs_on_venue_tp_v1": group.endswith("hold")},
        {"reprice_sell_on_new_minute_v1": False},
        {"review_pending_sell_once_after_hour_v1": True},
        {"pending_sell_reprice_minutes_v1": 1},
        {"joint_daily_v1": [[0, 1]]},
        {"configurations": []},
        {"duration_seconds": 600},
    ):
        with pytest.raises(ValueError):
            validate_plan({**plan, **change}, group)


def test_wait_includes_cost_of_censored_positions_without_reset() -> None:
    wait = dict(
        filled_cost=50, open_cost=100, filled_cost_ms=50 * 86400000, open_cost_ms=100 * 4 * 86400000
    )
    assert F(_wait_days(wait) or "0") == 3
    assert _wait_days(dict.fromkeys(wait, 0)) is None


def test_minute_ranking_and_direction_of_contrasts() -> None:
    rows: list[dict[str, Any]] = [
        dict(
            number=a.number,
            id=a.config()["id"],
            months=n,
            order=o,
            rate="10",
            dd="1",
            width="2",
            jump="3",
            hold="4",
            max_underwater_days=7,
            sell_days_pct="30",
            without_best="9",
            without_five="8",
            rp="100",
            peak="40",
            active=79 if n == 12 else 150,
            possible=79 if n == 12 else 150,
            wait=dict(
                mean_minutes=str(16 - a.number),
                filled_cost=1,
                open_cost=0,
                filled_cost_ms=(16 - a.number) * 60000,
                open_cost_ms=0,
            ),
        )
        for a, n, o in product(ARMS, (12, 24), ("ohlc", "olhc"))
    ]
    rows[-1]["rate"] = "9.99999999999999999999999999999"
    rows[-5]["active"] -= 1
    ranking = _rank(rows, minute=True)
    assert sum(r["passes"] for r in ranking) == 12
    assert ranking[0]["number"] == 10
    assert {r["number"] for r in ranking[-4:]} == {11, 12, 13, 14}
    with pytest.raises(ValueError):
        _rank([*rows[:-1], rows[0]], minute=True)
    deltas = contrasts(rows, rows)
    assert len(deltas) == (14 + 4 + 3) * 4
    diff = [r for r in deltas if r["comparison"] == "release"]
    assert len(diff) == 16 and {F(r["wait_days"]) for r in diff} == {F(8, 1440)}
    assert all(r["reference"] == "M07" for r in deltas if r["comparison"] == "parameter")


def test_pending_sale_is_not_a_full_lock_after_global_takeover() -> None:
    from scripts.results_accounting import DAY
    from scripts.stability_archive import DATES
    from scripts.stability_minute_report import _blocked
    from scripts.tp_adaptive_panel import VENUES

    start = DATES[12]
    month = dict(start_ms=start, end_ms=start + 30 * DAY)
    venue = dict(scope="gate", start_ms=start - 1, original=1, remaining=1)
    global_tp = dict(scope="total", start_ms=start + DAY)
    frame: dict[str, Any] = {
        "performance": {"total": {"monthly": [month]}},
        "aggregate_cycles": {"tp_exit_episodes_v1": [venue]},
    }
    row = dict(
        venue_release=False,
        months=12,
        venues={v: dict(buy_months=[0], sell_months=[0]) for v in VENUES},
    )
    assert _blocked(frame, row) == [("gate", "2025-11")]
    assert not _blocked(frame, dict(row, venue_release=True))
    frame["aggregate_cycles"]["tp_exit_episodes_v1"].append(global_tp)
    assert not _blocked(frame, row)
