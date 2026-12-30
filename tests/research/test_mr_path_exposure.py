from fractions import Fraction as F
from math import floor

import pytest

from scripts import mr_listing_study as m
from scripts.mr_path_design import step, top_step
from scripts.mr_path_exposure import EntryCohorts, possible_steps


def test_frozen_step_domain_and_single_listing() -> None:
    for policy in m.settings(m.PATH_WAVE).values():
        spec = policy["path_power_v1"]
        cap, exponent = spec["max_pct"], spec["exponent"]
        schedule = [step(cap, exponent, q) for q in range(1, 10001)]
        assert schedule[0] == cap > schedule[1] and schedule[-1] == 3
        assert schedule == sorted(schedule, reverse=True)
        assert set(schedule) == possible_steps(policy)
        assert schedule[:120] == [
            3 + floor(F(cap - 3, q**exponent) + F(1, 2)) for q in range(1, 121)
        ]


def test_existing_profiles_keep_spacing() -> None:
    for wave in m.SPLIT_WAVES:
        for policy in m.settings(wave).values():
            assert possible_steps(policy) == set(m.policy_steps(policy))


def test_top_scale_depends_on_chosen_members() -> None:
    from math import log

    assert top_step("log", 3, 1, 20, 2, 1) == 33
    assert top_step("rank", 3, 1, 20, 2, 1) == 19
    for curve in ("log", "rank"):
        assert top_step(curve, 4, 4, 4, 0, 0) == 50
        assert top_step(curve, 6, 3, 12, 1, 1) == 27
        assert top_step(curve, 3, 3, 12, 0, 2) == 50
        assert top_step(curve, 3, 1, 3, 2, 0) == 3
        with pytest.raises(ValueError):
            top_step(curve, 3, 1, 12, 0, 1)
    for n in range(2, 220):
        for i in range(1, n):
            assert top_step("rank", 2, 1, 3, i, n - i) == floor(50 - F(47 * i, n) + F(1, 2))
    for hi in (3, 12, 20, 50, 408, 500, 10000):
        for q in range(2, hi):
            assert top_step("log", q, 1, hi, 1, 1) == floor(50.5 - 47 * log(q, hi) + 1e-12)


def test_faster_top_scales_keep_the_endpoints_and_order() -> None:
    fast = m.settings(m.FAST_WAVE)
    assert list(fast) == [
        f"P12-T{n + 1:02d}-top-rank{n}-buy3to50-s20-min-sell3to9" for n in range(2, 6)
    ]
    baseline = list(m.settings(m.TOP_WAVE).values())[1]
    for power, policy in enumerate(fast.values(), 2):
        curve = f"rank{power}"
        assert policy == dict(baseline, top_rank_v1={"curve": curve})
        assert top_step(curve, 1, 1, 7, 0, 200) == top_step(curve, 1, 1, 1, 0, 0) == 50
        assert top_step(curve, 7, 1, 7, 200, 0) == 3
        for n in (4, 137, 219, 9999):
            for b in range(1, n):
                expected = 3 + (94 * (n - b) ** power + n**power) // (2 * n**power)
                assert top_step(curve, 2, 1, 3, b, n - b) == expected
    for invalid in ("rank1", "rank0", "rank6", "rank-2"):
        with pytest.raises(ValueError):
            top_step(invalid, 3, 1, 6, 2, 1)


def test_floor_controls_and_exact_rounding_for_all_top220_tie_counts() -> None:
    policies = m.settings(m.FLOOR_WAVE)
    assert [k.split("-")[1] for k in policies] == ["T07", "T08", "T09", "T10", "T11"]
    original = list(m.settings(m.FAST_WAVE).values())[1]
    assert next(iter(policies.values())) == original
    curves = ("rank3", "rank3clip4", "rank3min4", "rank4min4", "rank34min4")
    for (cid, policy), curve in zip(policies.items(), curves, strict=True):
        low = 3 if curve == "rank3" else 4
        assert f"-buy{low}to50-" in cid
        assert policy == dict(original, top_rank_v1=dict(curve=curve))
        assert possible_steps(policy) == set(range(low, 51))
        assert top_step(curve, 8, 8, 8, 0, 0) == 50
        assert top_step(curve, 1, 1, 7, 0, 219) == 50
        assert top_step(curve, 7, 1, 7, 219, 0) == low
    # Compare the Fraction implementation to exact half-up integer ratios.
    for n in range(2, 220):
        for a in range(1, n):
            control = 3 + (94 * a**3 + n**3) // (2 * n**3)
            expected = [
                control,
                max(4, control),
                4 + (92 * a**3 + n**3) // (2 * n**3),
                4 + (92 * a**4 + n**4) // (2 * n**4),
                4 + (46 * a**3 * (a + n) + n**4) // (2 * n**4),
            ]
            assert [top_step(c, 2, 1, 3, n - a, a) for c in curves] == expected


def test_density_changes_only_the_buy_curve_and_rounds_once() -> None:
    (policy,) = m.settings(m.DENSITY_WAVE).values()
    t11 = list(m.settings(m.FLOOR_WAVE).values())[-1]
    assert policy == dict(t11, top_rank_v1={"curve": "density4"})
    assert m.policy_steps(policy) == range(4, 51)
    assert top_step("density4", 7, 7, 7, 0, 0) == 50
    assert top_step("density4", 2, 1, 500, 6, 17) == 13  # exactly 12.5
    for n in range(1, 220):
        previous = 50
        for below in range(n + 1):
            above = n - below
            step = top_step("density4", 2, 1 if below else 2, 500 if above else 2, below, above)
            den = 50 * below + 4 * above
            assert step == (400 * n + den) // (2 * den)
            assert 4 <= step <= previous
            previous = step


def test_entry_step_survives_rename_and_resets_after_close() -> None:
    tracker = EntryCohorts()
    tracker.add(["old", True, "5", "10"], [0] * 11 + [50])
    tracker.transfer(dict(target_id="new", source_id="old", spent="10"))
    tracker.add(["new", False, "6", "-5"], [0, 0, "1", "1"])
    tracker.add(["new", False, "4", "-5"], [0, 0, "1", "1"])
    tracker.add(["new", True, "4", "4"], [0] * 11 + [3])
    stats = dict(realized_pnl="-0.04", realized_profit="0.978", sell_count=2, spent="4")
    report = tracker.finish(stats)
    assert report["changed_step_buys"] == 0
    assert report["by_entry_step"][50] == dict(sells=2, pnl="-1/25", rp="489/500", remaining="0")
    assert report["by_entry_step"][3]["remaining"] == "4"
    with pytest.raises(ValueError, match="accounting mismatch"):
        tracker.finish(dict(stats, realized_pnl="0"))


def test_listing_group_does_not_hide_a_changed_step() -> None:
    tracker = EntryCohorts()
    fill = ["x", True, "4", "4"]
    for step_pct in (33, 19):
        tracker.add(fill, [0] * 11 + [step_pct, "4", 1, [3, 1, 20, 2, 1]])
    assert tracker.changed == 1
    with pytest.raises(ValueError, match="listing count changed"):
        tracker.add(fill, [0] * 11 + [19, "4", 1, [4, 1, 20, 2, 1]])
