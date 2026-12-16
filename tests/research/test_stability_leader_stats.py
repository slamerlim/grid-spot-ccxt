from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import stability_leader_stats as stats
from scripts.research_sweep import sha256
from scripts.run_global_tp_release import read_binary


def panel() -> list[dict[str, Any]]:
    rows = []
    for label, arm in stats.ARMS_BY_NAME.items():
        for n, order in stats.CASES:
            gain = arm.number + (order == "olhc")
            peak = ["100"] * n
            if n == 24 and label == "S15":
                # The last month must not enter the earlier selection.
                peak[-1] = "500"
            available = [6] * (n // 2) + [7] * (n // 2)
            active = available.copy()
            if label in ("S07", "S09", "S15"):
                active[-1] -= 1
            rows.append(
                dict(
                    id=arm.config()["id"],
                    family=label,
                    number=arm.number,
                    months=n,
                    order=order,
                    buy_policy="skip",
                    monthly_rp=[str(gain + i % 3 - 1) for i in range(n)],
                    monthly_peak=peak,
                    monthly_active=active,
                    monthly_available=available,
                    rp=str(gain * n),
                    peak=peak[-1],
                    hold_days=float(arm.number),
                    dd_pct=float(arm.number),
                    shock_pct=2.0 * arm.number,
                    sell_pct=45.0,
                    best_day_pct=1.0,
                    best_day_rp="1",
                    active=sum(active),
                    available=sum(available),
                )
            )
    return rows


def test_r10_folds_use_only_prefix_activity_and_peak(tmp_path: Path) -> None:
    rows = panel()
    stats.analyze(rows, tmp_path)
    path = tmp_path / "model.bin"
    d = read_binary(path, sha256(path))
    scores = {r["id"]: r for r in d["ranking"]}
    assert F(scores["S15"]["worst_rp"]) == 3
    assert F(scores["S10"]["worst_rp"]) == 10 and scores["S10"]["feasible"]
    assert F(scores["S10"]["without_best"]) == F(119, 12)
    all_arms = d["cohorts"]["Все"]
    assert all_arms["leader"] == "S14"
    assert all_arms["bias"]["pbo"]["splits"] == 70
    assert all_arms["bias"]["dsr"]["ohlc"]["raw_trials"] == 15
    assert [fold["choice"] for fold in all_arms["walk"]] == ["S15"] * 4
    first, *_, last = all_arms["walk"]
    assert first["held_scores"]["S15"]["rp"] == "15" and first["fixed_peak_rp"] == "3"
    assert last["held_scores"]["S15"] == {"rp": "3", "covered": False}
    assert len(d["cohorts"]["15 мин"]["bias"]["aliases"]) == 4
    assert any(
        p["field"] == "seats" and p["a"] == "S07" and p["changes"] == ["1"] * 4
        for p in d["contrasts"]
    )
    proposals = d["experiment"]["next_batch"]
    assert 0 < len(proposals) <= 3
    assert len({p["field"] for p in proposals}) == len(proposals)
    for p in proposals:
        assert F(scores[p["parent"]]["coverage"]) == 1
        assert type(p["new"]) is int and p["new"] != p["old"]
    assert "Последовательная проверка" in (tmp_path / "MODEL.md").read_text()
    # The same directory accepts only identical binary and Markdown output.
    stats.analyze(rows[::-1], tmp_path)


def test_r10_flat_duplicate_series_and_no_full_coverage(tmp_path: Path) -> None:
    rows = panel()
    for row in rows:
        n = row["months"]
        row.update(
            monthly_rp=["1"] * n,
            monthly_peak=["100"] * n,
            rp=str(n),
            peak="100",
            active=0,
            monthly_active=[0] * n,
        )
    stats.analyze(rows, tmp_path)
    path = tmp_path / "model.bin"
    d = read_binary(path, sha256(path))
    assert not d["experiment"]["next_batch"]
    for group in d["cohorts"].values():
        assert group["bias"]["unique"] == 1 and group["bias"]["pbo"] is None
        assert group["bias"]["dsr"]["ohlc"]["defined"] == 0
        assert all(fold["choice"] is None for fold in group["walk"])


def test_r10_refuses_missing_duplicates_and_wrong_identity() -> None:
    rows = panel()
    with pytest.raises(ValueError, match="incomplete R10"):
        stats._match(rows[:-1])
    for extra in (rows[1], dict(rows[0], id="wrong"), dict(rows[0], peak="123")):
        with pytest.raises(ValueError, match="R10"):
            stats._match([extra, *rows[1:]])
