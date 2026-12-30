from fractions import Fraction as F
from typing import Any

import numpy as np
import pytest

from scripts import stability_search_stats as search
from scripts.stability_leader_stats import CASES

Row = dict[str, Any]


def _settings(i: int) -> dict[str, int]:
    return dict(
        step=4 + i % 4,
        coin=7 + i % 2,
        venue=3,
        global_tp=2,
        depth=45 + 5 * (i % 4),
        top=16 + i // 2,
        review=60,
        bar=30,
        age=21,
        lower=1,
        cap=0,
        first_only=0,
        group=i % 3,
    )


def _history() -> dict[str, Row]:
    archive: dict[str, Row] = {}
    for i in range(6):
        cases = {}
        for n, order in CASES:
            m = 10 + i + (order == "olhc") + (n == 12)
            available = [6] * n
            active = available.copy()
            if i == 5 and order == "ohlc" and n == 24:
                active[-1] -= 1
            cases[n, order] = dict(
                months=n,
                order=order,
                monthly_rp=[str(m + j % 3 - 1) for j in range(n)],
                monthly_peak=["100"] * n,
                monthly_active=active,
                monthly_available=available,
                peak="100",
                rp=str(n * m),
                sell_pct=40.0,
                best_day_rp="4",
                best_day_pct=4.0,
                hold_days=5.0,
                dd_pct=3.0 + i,
                shock_pct=8.0,
                day_loss_pct="7/2",
                active=sum(active),
                available=sum(available),
                wait_days=None,
            )
        archive[f"H{i}"] = dict(settings=_settings(i), cases=cases)
    return archive


def test_rolling_diagnostics_include_all_measured_trials_and_no_future_selection() -> None:
    history = _history()
    history["H2"]["cases"][24, "olhc"]["day_loss_pct"] = "15/2"
    results = search.diagnostics(history)
    scores = {r["id"]: r for r in results["ranking"]}
    assert F(scores["H0"]["worst_rp"]) == 10 and scores["H0"]["feasible"]
    assert not scores["H5"]["feasible"] and scores["H5"]["rp_pass"]
    assert F(scores["H2"]["day_loss_pct"]) == F(15, 2)
    assert all(r["lower"] <= r["upper"] and r["pareto"] >= 1 for r in scores.values())
    assert scores["H2"]["lower"] == pytest.approx(12)
    assert results["bias"]["pbo"]["splits"] == 70
    assert results["bias"]["dsr"]["ohlc"]["raw_trials"] == 6
    assert [f["choice"] for f in results["walk"]] == ["H5"] * 4
    assert not results["walk"][-1]["held_scores"]["H5"]["covered"]


def test_search_is_deterministic_and_blind_to_pending_outcomes() -> None:
    history = _history()
    candidates: dict[str, Row] = {f"C{i}": dict(settings=_settings(i)) for i in range(6, 32)}
    picked = search.choose(history, candidates, 12)
    assert len(set(picked)) == len(picked) == 12 and set(picked).issubset(candidates)
    candidates["C13"]["cases"] = "unseen"
    assert (
        search.choose(
            dict(reversed(list(history.items()))), dict(reversed(list(candidates.items()))), 12
        )
        == picked
    )
    assert search.choose(history, candidates, 10) == picked[:10]
    with pytest.raises(ValueError, match="repeated"):
        search.choose(history, dict(candidates, H0=candidates["C8"]), 10)
    candidates["C8"]["settings"]["step"] = 5.5
    with pytest.raises(ValueError, match="integer"):
        search.choose(history, candidates, 10)


def test_rolling_requires_all_scenarios_and_same_coverage_baseline() -> None:
    history = _history()
    row = history["H3"]["cases"][24, "ohlc"]
    row["monthly_available"][-1] += 1
    row["available"] += 1
    with pytest.raises(ValueError, match="inconsistent"):
        search.diagnostics(history)
    del history["H3"]["cases"][24, "ohlc"]
    with pytest.raises(ValueError, match="incomplete"):
        search.diagnostics(history)


def test_pareto_gain_only_for_improvements() -> None:
    x = np.array([[8.0, -3.0, -4.0, -30.0, -10.0, 10.0]])
    q = np.repeat(np.vstack([x, x + 1, x - 1])[None, :, :], 64, axis=0)
    improvement = search._benefit(x, q)
    assert np.all(improvement[:, [0, 2]] == 0) and np.all(improvement[:, 1] > 0)


@pytest.mark.parametrize("constant", [False, True])
def test_duplicate_trajectories_do_not_count_as_independent_samples(constant: bool) -> None:
    history = _history()
    same = history["H0"]["cases"]
    if constant:
        for (n, _), row in same.items():
            row.update(monthly_rp=["10"] * n, rp=str(10 * n))
    for item in history.values():
        item["cases"] = same
    candidates = {f"C{i}": {"settings": _settings(i)} for i in range(6, 26)}
    result = search.diagnostics(history)
    assert result["bias"]["unique"] == 1 and result["bias"]["pbo"] is None
    assert result["bias"]["dsr"]["ohlc"]["defined"] == int(not constant)
    assert result["bias"]["dsr"]["ohlc"]["raw_trials"] == len(history)
    assert {r["pareto"] for r in result["ranking"]} == {1}
    assert len(set(search.choose(history, candidates, 12))) == 12
