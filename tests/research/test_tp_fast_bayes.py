from fractions import Fraction as F
from typing import Any

import pytest

from scripts.tp_fast_bayes import posterior

CAL = [f"{2025 + i // 12}-{i % 12 + 1:02d}" for i in range(24)]


def path(values: list[int]) -> dict[str, Any]:
    return {
        "money": {
            "monthly": [[m, v, 100, 1] for m, v in zip(CAL, values, strict=True)],
            "peak_spent": "100",
            "pct": str(sum(map(F, values)) / 24),
        }
    }


def test_identical_orders_keep_threshold_and_ties() -> None:
    control = path([10] * 24)
    better = path([11] * 24)
    data = {
        "D10/control": {"ohlc": control, "olhc": control},
        "D10/each": {"ohlc": control, "olhc": control},
        "D10/age": {"ohlc": better, "olhc": better},
    }
    for block in (3, 6):
        out = posterior(data, CAL, block, draws=64)
        tie = out["rows"]["D10/each"]
        assert tie["target_draws"] == 64 and tie["improvement_draws"] == 0
        assert tie["rp_interval_pct"] == [10, 10, 10] and tie["delta_interval_pp"] == [0, 0, 0]
        win = out["rows"]["D10/age"]
        assert win["improvement_draws"] == 64 and win["delta_interval_pp"] == pytest.approx(
            [1, 1, 1]
        )


def test_common_weights_match_dirichlet_joint_probability() -> None:
    first = path([40] * 6 + [0] * 18)
    second = path([0] * 6 + [40] * 6 + [0] * 12)
    data = {"A/control": {"ohlc": first, "olhc": first}, "A/each": {"ohlc": first, "olhc": second}}
    run = posterior(data, CAL, 6, draws=8192)
    # Uniform simplex in four dimensions: shrinking one margin leaves volume 0.75^3,
    # shrinking two distinct margins leaves (1-2*0.25)^3.
    assert run["rows"]["A/control"]["target_draws"] / 8192 == pytest.approx(0.75**3, abs=0.014)
    assert run["rows"]["A/each"]["target_draws"] / 8192 == pytest.approx(0.5**3, abs=0.012)
    assert run["rows"]["A/each"]["improvement_draws"] == 0
    with pytest.raises(ValueError):
        posterior(data, list(reversed(CAL)), 6, draws=16)


def test_depth_and_one_review_each_compare_to_the_unchanged_control() -> None:
    data = {
        key: {order: path([percent] * 24) for order in ("ohlc", "olhc")}
        for key, percent in (("signal", 8), ("day", 7), ("depth", 9))
    }
    parents = {"signal": None, "day": "signal", "depth": "signal"}
    rows = posterior(data, CAL, 3, draws=32, references=parents)["rows"]
    assert rows["day"]["improvement_draws"] == 0 and rows["depth"]["improvement_draws"] == 32
    assert rows["depth"]["reference"] == "signal"
    with pytest.raises(ValueError):
        posterior(data, CAL, 3, references={"signal": "absent"})
