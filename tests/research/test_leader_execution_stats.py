from collections import Counter
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import leader_execution_stats as series
from scripts.research_sweep import sha256
from scripts.run_global_tp_release import read_binary
from scripts.stability_leader_stats import CASES

Row = dict[str, Any]


def _arms() -> list[Row]:
    panel = []
    for i, base in enumerate("ABCDE"):
        for n, order in CASES:
            available = [6] * n
            active = available.copy()
            if base == "E" and order == "olhc":
                active[-1] -= 1
            rp = 9 + i + (order == "olhc") + (n == 24)
            if base == "C" and n == 12 and order == "olhc":
                rp = 8
            panel.append(
                dict(
                    id=base + "-prepost",
                    base=base,
                    stage="prepost",
                    months=n,
                    order=order,
                    monthly_rp=[str(rp + (j % 3) - 1) for j in range(n)],
                    monthly_peak=["100"] * n,
                    monthly_available=available,
                    monthly_active=active,
                    peak="100",
                    rp=str(n * rp),
                    best_day_rp="8",
                    best_day_pct=8.0,
                    sell_pct=30.0,
                    hold_days=6.0,
                    wait_days=None,
                    dd_pct=4.0,
                    shock_pct=9.0,
                    day_loss_pct="2/3",
                    active=sum(active),
                    available=sum(available),
                )
            )
    return panel


def test_selects_only_whole_grid_cases_reaching_both_targets(tmp_path: Path) -> None:
    rows = _arms()
    series.analyze(rows, tmp_path)
    series.analyze(rows[::-1], tmp_path)
    model = read_binary(tmp_path / "model.bin", sha256(tmp_path / "model.bin"))
    ranking = {r["id"]: r for r in model["ranking"]}
    assert set(ranking) == set("ABCDE")
    assert {k for k, r in ranking.items() if r["feasible"]} == {"B", "D"}
    assert not ranking["A"]["rp_pass"] and ranking["E"]["rp_pass"]
    assert F(ranking["C"]["continuous"]) == 12 and F(ranking["C"]["annual"]) == 8
    assert all(r["pareto"] >= 1 for r in ranking.values())
    assert model["bias"]["dsr"]["ohlc"]["raw_trials"] == 5
    assert model["bias"]["pbo"]["splits"] == 70
    assert [f["choice"] for f in model["walk"]] == ["E"] * 4
    assert not model["walk"][-1]["held_scores"]["E"]["covered"]
    assert model["proposal"]["training"] == list("ABCDE")
    proposals = model["proposal"]["next_ten"]
    assert Counter(p["base"] for p in proposals) == dict.fromkeys(series.BASES, 2)
    assert len({tuple(p["settings"].values()) for p in proposals}) == 10
    for p in proposals:
        settings = dict(zip(series.FIELDS, series.BASES[p["base"]], strict=True))
        assert p["field"] in series.FACTORS and type(p["new"]) is int
        assert p["settings"] == {**settings, p["field"]: p["new"]}
        assert p["old"] != p["new"] and "rp" not in p
    assert "Условия выполнили" in (tmp_path / "STATS.md").read_text()


def test_hidden_strategy_cannot_affect_its_own_prediction(tmp_path: Path) -> None:
    rows = _arms()

    def forecast(name: str) -> Row:
        out = tmp_path / name
        series.analyze(rows, out)
        model = read_binary(out / "model.bin", sha256(out / "model.bin"))
        results: list[Row] = model["proposal"]["leave_one_out"]
        assert len(results) == 5
        return next(r for r in results if r["base"] == "D")

    measured = forecast("original")
    for r in rows:
        if r["base"] == "D":
            r.update(monthly_rp=["50"] * r["months"], rp=str(50 * r["months"]), dd_pct=50.0)
    changed = forecast("changed")
    assert changed["median"] == measured["median"] and changed["observed"] != measured["observed"]


def test_reject_mixed_duplicate_or_incomplete_data(tmp_path: Path) -> None:
    rows = _arms()
    with pytest.raises(ValueError, match="duplicate"):
        series.analyze(rows + [rows[0]], tmp_path)
    with pytest.raises(ValueError, match="unexpected"):
        series.analyze([dict(rows[0], stage="other"), *rows[1:]], tmp_path)
    with pytest.raises(ValueError, match="incomplete"):
        series.analyze(rows[1:], tmp_path)
    rows[-1]["monthly_available"][-1] += 1
    rows[-1]["available"] += 1
    with pytest.raises(ValueError, match="inconsistent"):
        series.analyze(rows, tmp_path)
    assert not list(tmp_path.iterdir())
