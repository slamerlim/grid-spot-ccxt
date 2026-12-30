"""R14 family risk, matched controls and proposal isolation."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import stability_family_stats as model
from scripts.research_sweep import sha256
from scripts.research_sweep_statistics import month_end
from scripts.results_accounting import DAY
from scripts.run_global_tp_release import WINDOWS, read_binary
from scripts.stability_families import CONTROLS
from scripts.stability_leader_stats import CASES
from scripts.stability_validation import Paths


def _panel() -> Paths:
    panel: Paths = {}
    for i, (key, (number, cid)) in enumerate(model.ROSTER.items()):
        panel[key] = {}
        for n, order in CASES:
            monthly = [10 + i + j % 3 - 1 + (order == "olhc") for j in range(n)]
            available = [6] * (n // 2) + [7] * (n // 2)
            active = available.copy()
            if key == "Q12" and n == 24:
                active[-1] -= 1
            start, end = WINDOWS["annual" if n == 12 else "continuous"]
            daily: list[list[Any]] = []
            closed = best = 0
            for j, realized in enumerate(monthly):
                # A single large realized loss on day 1. Its recovery in the same
                # month hides it from the month-end statistics and no DD is implied.
                loss = 9 if key == "Q03" and not j and order == "olhc" and n == 12 else 0
                best = max(best, realized + loss)
                stop = month_end(start)
                for at in range(start, stop, DAY):
                    close = closed + (realized if at > start else -loss)
                    daily.append([at, [[], [0, 0, 0, close]]])
                start = stop
                closed += realized
            assert start == end
            panel[key][n, order] = dict(
                id=cid,
                family=key,
                number=number,
                buy_policy="skip",
                months=n,
                order=order,
                active=sum(active),
                available=sum(available),
                monthly_active=active,
                monthly_available=available,
                monthly_rp=list(map(str, monthly)),
                rp=str(sum(monthly)),
                monthly_peak=["100"] * n,
                peak="100",
                hold_days=5.0,
                wait_days=None,
                dd_pct=2.0,
                shock_pct=3.0,
                best_day_pct=float(best),
                best_day_rp=str(best),
                sell_pct=34.0,
                daily={"total": daily},
            )
    return panel


def test_four_scenarios_daily_loss_and_forward_selection(tmp_path: Path) -> None:
    paths = _panel()
    model.analyze_families(paths, tmp_path)
    path = tmp_path / "model.bin"
    data = read_binary(path, sha256(path))
    rows = {r["id"]: r for r in data["ranking"]}
    assert len(rows) == 16
    assert rows["N01"]["feasible"] and F(rows["N01"]["worst_rp"]) == 10
    assert rows["Q12"]["rp_pass"] and not rows["Q12"]["feasible"]
    assert F(rows["Q03"]["day_loss_pct"]) == 9 and rows["Q03"]["dd"] == 2
    assert F(rows["N01"]["day_loss_pct"]) == 0
    # Q03's higher RP does not dominate a strategy with lower realized downside.
    assert rows["Q02"]["pareto"] == rows["Q03"]["pareto"]
    cohort = data["cohorts"]["Все"]
    assert cohort["bias"]["pbo"]["splits"] == 70
    assert cohort["bias"]["dsr"]["ohlc"]["raw_trials"] == 16
    assert [f["choice"] for f in cohort["walk"]] == ["Q12"] * 4
    assert not cohort["walk"][-1]["held_scores"]["Q12"]["covered"]
    assert len(data["contrasts"]) == len(data["experiment"]["effects"]) == 12
    assert data["contrasts"][0]["changes"] == ["4"] * 4
    assert data["experiment"]["next_batch"]
    for p in data["experiment"]["candidates"]:
        assert p["parent"] in CONTROLS
        assert type(p["new"]) is int
        alternative = dict(data["settings"][p["parent"]], **{p["field"]: p["new"]})
        assert alternative not in data["settings"].values()
    report = (tmp_path / "MODEL.md").read_text()
    assert "Убыток RP" in report and "Просадка" in report
    assert "N01 → Q02 | Число докупок · без лимита → 3" in report
    assert "P12 → Q12 | Интервал рейтинга, мин · 60 → 30" in report
    # Numeric model inputs and both artifacts must be deterministic.
    model.analyze_families(dict(reversed(list(paths.items()))), tmp_path)


def test_daily_changes_cross_month_and_reject_anomalies(tmp_path: Path) -> None:
    panel = _panel()
    q = panel["Q02"][12, "ohlc"]
    first_december = q["daily"]["total"][30]
    first_december[1][1][3] -= 17
    assert model._loss(q) == 17
    first_december[0] -= DAY
    with pytest.raises(ValueError, match="UTC calendar"):
        model.analyze_families(panel, tmp_path)
    first_december[0] += DAY
    q["daily"]["total"][-1][1][1][3] += 1
    with pytest.raises(ValueError, match="daily and monthly"):
        model.analyze_families(panel, tmp_path)
    del panel["Q02"][12, "ohlc"]
    with pytest.raises(ValueError, match="scenarios"):
        model.analyze_families(panel, tmp_path)
    assert not list(tmp_path.iterdir())


def test_independent_loss_and_drawdown_are_separate_objectives() -> None:
    baseline = _panel()["N01"]
    # The first two strategies have equal realized income but different risk sources.
    cases = {
        k: {h: dict(row, dd_pct=dd) for h, row in baseline.items()}
        for k, dd in (("small_rp_loss", 5.0), ("small_dd", 2.0), ("dominated", 5.0))
    }
    losses = {k: dict.fromkeys(baseline, F(1 if k == "small_rp_loss" else 2)) for k in cases}
    levels = {r["id"]: r["pareto"] for r in model._rank(cases, losses)}
    assert levels == {"small_rp_loss": 1, "small_dd": 1, "dominated": 2}
