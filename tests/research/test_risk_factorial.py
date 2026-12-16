from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts import risk_factorial_design as design
from scripts import risk_factorial_report as report
from scripts.run_global_tp_release import ORDERS
from scripts.run_turnover_days import TRAIN_MONTHS
from scripts.tp_adaptive_model import InsufficientEvidence
from tests.research.test_rank_exit import fixture
from tests.research.test_sweep_portfolio_selection import binary

__all__ = ["binary"]


def test_matrix_and_packets() -> None:
    ids = set()
    for n in range(16):
        batches = design.packets(list(design.BASES[n * 32 : (n + 1) * 32]), {}, n + 1)
        assert len(batches) == 16
        for arm, cases in batches.items():
            for c in cases:
                assert c["id"] not in ids
                ids.add(c["id"])
                assert c["id"].endswith("-r120") == arm.startswith("r120-")
                assert c["addition_age_v1"]["resting_buy"] == "cancel"
                assert c["rank_exit_v1"]["resting_buy"] == "ranked"
                assert Fraction(c["global_tp_pct"]) == 2
    assert len(ids) == 4096


@pytest.mark.parametrize("minutes", [60, 120])
def test_real_engine_admits_full_factorial_modes(
    tmp_path: Path, binary: Path, minutes: int
) -> None:
    plan, _ = fixture(
        tmp_path,
        [0, 60, 120, 180],
        [100, 101, 108, 75],
        ["top", "top", "rank", "rank"],
        1,
        "ranked",
    )
    if minutes == 120:
        plan["rank_review_120m_v1"] = True
    plan.update(selection_review_minutes=minutes, trace=False, balance_statistics="summary")
    # Includes the extremes of every registered coordinate and both TP/cut settings.
    plan["configurations"] = [
        design.configuration(b, v, c, minutes)
        for b in (design.BASES[0], design.BASES[-1], design.CONTROL, (14, 3, 7, 45, 14))
        for v, c, t in design.MODES
        if t == minutes
    ]
    from scripts import research_sweep as runner
    from scripts.research_sweep_binary import engine_results

    output = runner.engine_run(binary, plan, tmp_path / "run")
    eng = Path(output["result_dir"])
    sm = runner.read_json(eng / "summary.json")
    assert [f["id"] for f in engine_results(eng, sm)] == [c["id"] for c in plan["configurations"]]


def test_design_coverage_without_future(monkeypatch: pytest.MonkeyPatch) -> None:
    cid = design.reference_id(design.CONTROL)
    sample = {cid: {o: [{"month": m} for m in TRAIN_MONTHS] for o in ORDERS}}

    def no_model(*args: Any, **kwargs: Any) -> None:
        raise InsufficientEvidence("no calibration data in fixture")

    monkeypatch.setattr(design, "predict", no_model)
    seen: set[design.Base] = set()
    for n in range(1, 17):
        chosen = design.choose(sample, seen, {}, n)
        bases = {tuple(b) for b in chosen["bases"]}
        assert len(bases) == 32 and not (bases & seen)
        seen.update(bases)
    assert seen == set(design.BASES)
    sample[cid]["ohlc"].append({"month": "2025-11"})
    with pytest.raises(ValueError, match="calendar"):
        design.choose(sample, set(), {}, 1)


def test_goal_and_pareto_control() -> None:
    def case(rp: str, days: str, share: str, active: int = 150) -> dict[str, Any]:
        return dict(rp=rp, days=days, day_share=share, active=active, possible=150)

    base = case("8", "100", "0.25")
    options = {
        "base": base,
        "slow": case("9", "105", "0.3"),
        "narrow": case("11", "40", "0.1", 149),
    }
    assert report.recommend(options, "base")["choice"] == "base"
    options["better"] = case("8", "80", "0.25")
    options["tied"] = dict(options["better"])
    answer = report.recommend(options, "base")
    assert answer["choice"] == "better" and set(answer["pareto"]) == {"slow", "better", "tied"}
    options.update(fast=case("10", "76", "0.4"), high=case("15", "77", "0.6"))
    assert report.recommend(options, "base")["choice"] == "fast"


def test_factor_effect_pairs_orders_and_keeps_peak() -> None:
    base = design.CONTROL
    paths = {}
    for v, c, t in design.MODES:
        diff = int(v == 4) * 3 + c * 2 + int(t == 120)
        paths[design.configuration(base, v, c, t)["id"]] = {
            o: [[str(1 + diff), "100"]] * 24 for o in ORDERS
        }
    effects = report.paired_effects(paths)
    for key, expected in (
        ("venue_4_minus_3", 3),
        ("lower_1_minus_0", 2),
        ("review_120_minus_60", 1),
    ):
        row = effects[key]
        assert row["pairs"] == 4 and row["mean_delta_pp"] == dict.fromkeys(ORDERS, expected)
        assert row["paired_improvements_both"] == 4
        assert row["blocks"]["6"]["interval_pp"] == pytest.approx([expected] * 3)
