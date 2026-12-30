"""Execution changes must preserve the five original rankings and four market paths."""

from copy import deepcopy
from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from scripts import run_leader_execution as study
from scripts.stability_leaders import configurations

Row = dict[str, Any]
# Coin TP, venue TP, global TP, BUY depth, rating size, review period, age, TP reduction.
EXPECTED = {
    "A": (7, 5, 2, 50, 16, 120, 30, 0),
    "B": (7, 4, 2, 50, 16, 120, 30, 0),
    "C": (8, 4, 1, 55, 16, 60, 21, 1),
    "D": (8, 5, 2, 60, 20, 15, 0, 0),
    "E": (8, 5, 2, 60, 40, 60, 0, 0),
}


@pytest.fixture
def templates(monkeypatch: pytest.MonkeyPatch) -> dict[str, Row]:
    common = dict(
        delay_buy_1m_v1=True,
        grid_buy_policy_v2="skip",
        single_daily_v1=True,
        release_closed_pairs_on_global_tp_v1=True,
        sources=[dict(id="fixture", venue="gate")],
    )
    plans = {
        "standard": dict(
            common,
            configurations=configurations("standard")[:5],
            selection_review_minutes=60,
            observed_bars_v1=True,
            release_closed_pairs_on_venue_tp_v1=True,
            reprice_sell_on_scope_tp_v1=True,
            review_pending_sell_once_after_hour_v1=True,
        ),
        "complete": dict(
            common,
            configurations=configurations("complete")[:1],
            selection_review_minutes=15,
        ),
    }
    monkeypatch.setattr(study, "template", lambda history, group: plans[group])
    return plans


@pytest.mark.parametrize("base", EXPECTED)
def test_fixed_leader_and_preposted_grid(
    tmp_path: Path, templates: dict[str, Row], base: str
) -> None:
    original = deepcopy(templates)
    reserved = base in "ABC"
    for months, order in product((12, 24), ("ohlc", "olhc")):
        plan = study.variant(tmp_path, base, months, order)
        (cfg,) = plan["configurations"]
        ranking = cfg["portfolio_selection_v1"]
        review = 120 if cfg.get("two_hour_review_v1") else plan["selection_review_minutes"]
        assert F(cfg["step_pct"]) == 5
        assert F(cfg["tp_pct"]) == EXPECTED[base][0]
        assert F(cfg["exchange_tp_pct"]) == EXPECTED[base][1]
        assert F(cfg["global_tp_pct"]) == EXPECTED[base][2]
        assert (
            int(cfg["grid_depth_pct"]),
            ranking["top_k"],
            review,
            cfg.get("addition_age_v1", {}).get("days", 0),
            cfg.get("rank_exit_v1", {}).get("lower_tp_points", 0),
        ) == EXPECTED[base][3:]
        assert (ranking["score"], ranking["weight"]) == ("protected", "fixed")
        assert ranking.get("one_per_venue", False) is reserved
        if reserved:
            assert cfg["addition_age_v1"]["resting_buy"] == "cancel"
            assert cfg["rank_exit_v1"]["resting_buy"] == "ranked"
        else:
            assert "addition_age_v1" not in cfg and "rank_exit_v1" not in cfg
        assert plan.get("observed_bars_v1", False) is reserved
        assert plan["start_ms"] == (1761955200000 if months == 12 else 1730419200000)
        assert plan["end_ms"] == 1793491200000 and plan["intraminute_order_v1"] == order.upper()
        assert "delay_buy_1m_v1" not in plan
        assert plan["grid_buy_policy_v2"] == "skip" and plan["single_daily_v1"]
        assert plan["reprice_sell_on_new_minute_v1"] and plan["reprice_sell_on_scope_tp_v1"]
        assert (
            plan["release_closed_pairs_on_global_tp_v1"]
            and plan["release_closed_pairs_on_venue_tp_v1"]
        )
        assert "review_pending_sell_once_after_hour_v1" not in plan
        assert cfg["prepost_full_grid_v1"] and cfg["independent_minute_tp_cycles_v1"]
        assert cfg["tp_freshness_v1"] == "portfolio" and "empty_reset_control_v1" not in cfg
        assert cfg["id"] == study.LEADERS[base]
    assert templates == original


def test_fresh_only(tmp_path: Path, templates: dict[str, Row]) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"fixture")
    with pytest.raises(ValueError, match="roster"):
        study.design(tmp_path / "out", binary)
    for plan in templates.values():
        plan.update(sources=[dict(id=str(i), venue=i % 7) for i in range(5212)], audit_threads=5)
    manifest, jobs = study.design(tmp_path / "out", binary)
    assert len(jobs) == 12
    assert len({(c["config_id"], c["months"], c["order"]) for c in manifest["cases"]}) == 20
    assert all(c["stage"] == "prepost" for c in manifest["cases"])
    for name, job in jobs.items():
        assert "delay_buy_1m_v1" not in job
        assert len(job["configurations"]) == (3 if name.endswith("ABC") else 1)
        assert not job.get("resume")

    paired, jobs = study.design(tmp_path / "paired", binary, compare_empty=True)
    assert len(paired["cases"]) == 40 and paired["compare_empty"] is True
    for job in jobs.values():
        configs = job["configurations"]
        n = len(configs) // 2
        for new, control in zip(configs[:n], configs[n:], strict=True):
            assert control == dict(new, id=new["id"] + "-empty-reset", empty_reset_control_v1=True)


@pytest.mark.parametrize("change", ["ok", "late", "wrong_reserve", "changed_post", "unfunded"])
def test_independent_prepost_audit(tmp_path: Path, change: str) -> None:
    from scripts.stability_report import _Book

    from .test_stability_report import OHLC, SYMBOL, phase, source

    ledger = _Book(60_000, set(), buy_policy="skip", prepost=True)
    ledger.strategy = dict(
        step_pct="10", tp_pct="5", grid_depth_pct="30", prepost_full_grid_v1=True
    )
    data = {SYMBOL: source(tmp_path)}
    seed = phase(0, 100, (True, 100, 100))
    seed["audit"] = [["seed", "100", "1", "1", 0, 0, -1, "0", "0", 0]]
    ledger.feed(seed, data, OHLC)
    hit = phase(2000, 343, (True, 90, 90), (True, 81, 81), (True, 72, 72))
    hit["audit"] = [
        ["grid", "70", "1", "1", 0, 0, 0, "100", r, n]
        for r, n in (("243", 3), ("153", 2), ("72", 1))
    ]
    if change == "ok":
        ledger.feed(hit, data, OHLC)
        assert ledger.placements == 3 and ledger.spent == 343
        return
    if change == "late":
        hit["audit"][0][6] = 2000
    if change == "wrong_reserve":
        hit["audit"][1][8] = "152"
    if change == "changed_post":
        hit["audit"][1][6:8] = [1000, "120"]
    if change == "unfunded":
        hit["audit"][0][8:] = ["90", 1]
    with pytest.raises(ValueError):
        ledger.feed(hit, data, OHLC)
