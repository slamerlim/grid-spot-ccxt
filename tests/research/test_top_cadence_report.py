from fractions import Fraction
from typing import Any

from scripts.run_global_tp_release import ORDERS, WINDOWS
from scripts.run_top_cadence import BASES, SCHEDULES, TOPS, WEIGHTS
from scripts.top_cadence_report import compare, make_report, slice_rp


def test_twelve_month_slice_uses_its_own_peak_and_signed_closures() -> None:
    months = [["first", "9.58", 20, 2], ["second", "-2.10", 10, 1]]
    assert slice_rp(months) == dict(
        months=2, rp="187/25", peak_spent="20", pct="187/10", positive_months=1
    )
    assert slice_rp([["empty", 0, 0, 0]])["pct"] is None


def test_weakest_path_and_only_matched_cadence_comparisons() -> None:
    paths: dict[str, Any] = {}
    for base in BASES:
        keys = [base + "/off"] + [
            f"{base}+ps-k{k}-protected-{weight}/{bar}-{review}"
            for weight in WEIGHTS
            for k in TOPS
            for bar, review in SCHEDULES
        ]
        for key in keys:
            four = {}
            for window in WINDOWS:
                for order in ORDERS:
                    n = 12 if window == "annual" else 24
                    net = 12 if key.endswith("/15-15") else 10
                    rate = "9.9999999999" if n == 24 and order == "olhc" else str(net)
                    months = [[i, rate, 100, 1] for i in range(n)]
                    four[f"{window}/{order}"] = dict(
                        pct=rate,
                        monthly=months,
                        mean_rp=rate,
                        peak_spent="100",
                        positive_rp_months=n,
                    )
            paths[key] = four
    rows = compare(paths)
    assert len(rows) == 170
    fast = rows[BASES[0] + "+ps-k40-protected-fixed/15-15"]
    assert not fast["target"] and Fraction(fast["worst"]) == Fraction("9.9999999999")
    assert fast["delta_pp"]["same_bar_hourly_review"] == ["2", "2", "2", "0"]
    assert fast["delta_pp"]["top40"] == ["0"] * 4
    assert "0 из 170" in make_report(rows, paths)
    assert (
        "same_bar_hourly_review"
        not in rows[BASES[0] + "+ps-k40-protected-fixed/240-240"]["delta_pp"]
    )
