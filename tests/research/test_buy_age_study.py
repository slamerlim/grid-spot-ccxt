from collections import Counter
from fractions import Fraction
from typing import Any

import pytest

from scripts.run_tp_buy_age import configuration, leader_cases, leader_configuration, required_cases
from scripts.tp_adaptive_panel import DAY_MS
from scripts.tp_buy_age_report import choose_joint, rank_settings, terms

Row = dict[str, Any]


def population(improvement: bool) -> tuple[Row, Row]:
    required = required_cases()
    history = {}
    for rows in required.values():
        for c in rows:
            k, step, venue, glob, days, resting = terms(c)
            effect = int(improvement) * (
                int(step == 4) + int((venue, glob) == (3, 1)) + int((days, resting) == (30, "keep"))
            )
            history[c["id"]] = {
                o: [
                    dict(
                        month=f"{2024 + (10 + i) // 12}-{(10 + i) % 12 + 1:02d}",
                        rp=str(k + offset + i + effect * 5),
                        peak="100",
                        opening="0",
                        purchases=["20"] * 7,
                        cost_ms=[str(DAY_MS * (j + 7) * (k + offset - effect)) for j in range(7)],
                        buys=[1] * 7,
                        sells=[0] * 7,
                        records=[1] * 7,
                    )
                    for i in range(12)
                ]
                for o, offset in (("ohlc", 0), ("olhc", -1))
            }
    return dict(required=required, seed=20261209), history


def test_design_uses_all_tp_pairs_including_each_control_once() -> None:
    design = required_cases()
    rows = [c for group in design.values() for c in group]
    assert {p: len(g) for p, g in design.items()} == {"grid": 6, "age": 8, "tp": 58}
    assert len(rows) == len({c["id"] for c in rows}) == 72
    for k in (10, 12):
        fixed = [terms(c)[2:4] for c in rows if terms(c)[0:2] == (k, 5) and terms(c)[4] == 0]
        assert sorted(fixed) == [(v, g) for v in range(2, 7) for g in range(1, 7)]
        assert rows.count(configuration(k)) == 1
        assert all(Fraction(c["grid_depth_pct"]) == 50 for c in rows if terms(c)[0] == k)


def test_joint_proposal_uses_the_first_year_only_and_is_reproducible() -> None:
    st, observed = population(True)
    selected = choose_joint(st, observed)
    assert "hierarchical" in selected["method"]
    assert choose_joint(st, observed) == selected
    candidates = selected["configurations"]
    assert Counter(terms(c)[0] for c in candidates) == {10: 2, 12: 2}
    assert len({c["id"] for c in candidates} - observed.keys()) == 4
    for c in candidates:
        _, step, venue, glob, days, _ = terms(c)
        assert sum((step != 5, (venue, glob) != (4, 2), days != 0)) >= 2
    next(iter(observed.values()))["ohlc"][0]["month"] = "2025-11"
    with pytest.raises(ValueError, match="first year"):
        choose_joint(st, observed)


def test_unsupported_interactions_are_skipped() -> None:
    st, history = population(False)
    assert choose_joint(st, history)["configurations"] == []


@pytest.mark.parametrize("positive", [True, False])
def test_leader_design_and_sealed_two_factor_proposals(positive: bool) -> None:
    single = leader_cases()["single"]
    assert len(single) == len({c["id"] for c in single}) == 18
    _, old = population(False)
    axes = ("addition_age_v1", "tp_pct", "max_additions_v1")
    data = {}
    for top in (10, 12):
        base = leader_configuration(top)
        rows = [c for c in single if terms(c)[0] == top]
        assert len(rows) == 9 and rows.count(base) == 1
        assert {c["addition_age_v1"]["days"] for c in rows} == {14, 21, 30, 45, 60}
        assert {c.get("max_additions_v1") for c in rows} == {None, 2, 3}
        assert {int(Fraction(c["tp_pct"])) for c in rows} == ({7, 8, 9} if top == 10 else {5, 6, 7})
        for c in rows:
            assert sum(c.get(f) != base.get(f) for f in axes) == int(c != base)
            delta = 5 if positive and c != base else 0
            data[c["id"]] = {
                o: [dict(m, rp=str(int(m["rp"]) + delta)) for m in months]
                for o, months in old[configuration(top)["id"]].items()
            }
    st = dict(required={"single": single}, max_joint_per_control=1, seed=20261210)
    decision = choose_joint(st, data)
    picks = decision["configurations"]
    assert len(picks) == (2 if positive else 0)
    if picks:
        assert "hierarchical" in decision["method"]
        assert {terms(c)[0] for c in picks} == {10, 12}
        assert all(
            sum(c.get(f) != leader_configuration(terms(c)[0]).get(f) for f in axes) == 2
            for c in picks
        )
        assert not ({c["id"] for c in picks} & data.keys())
    first = data[single[0]["id"]]["olhc"]
    first.append(dict(first[-1], month="2025-11"))
    with pytest.raises(ValueError, match="first year"):
        choose_joint(st, data)


def test_ranking_uses_goal_coverage_and_holding_before_excess_rp() -> None:
    configs = [
        configuration(10),
        configuration(12),
        configuration(10, step=4),
        configuration(10, step=6),
    ]
    ids = [c["id"] for c in configs]
    base = dict(goal=True, active=150, days="2", concentration="20", rp="10")
    values = [
        base,
        dict(base, rp="13", days="3"),
        dict(base, goal=False, active=149, rp="20"),
        dict(base),
    ]
    assert rank_settings(dict(zip(ids, values, strict=True)), {c["id"]: c for c in configs}) == [
        ids[0],
        ids[3],
        ids[1],
        ids[2],
    ]
