"""Historical study design and exact offline C++ checks with invented listings."""

import hashlib
import struct
from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import mr_rank
from scripts.leader_execution_audit import _check_mr

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_mr_defense import template
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import run_failure, source
from .test_stability_ladder import fills
from .test_sweep_mr_ranked_funding import _funded
from .test_sweep_mr_windows import _windows
from .test_sweep_portfolio_selection import feature_file, observation


@pytest.mark.parametrize("signal", ["either", "up"])
@pytest.mark.parametrize("optimized", [True, False])
def test_ranked_steps_freeze_across_reversal(
    tmp_path: Path, engine: Path, signal: str, optimized: bool
) -> None:
    scores = {"AAA": [0.2, 0.9], "BBB": [0.9, 0.2]}
    markets = [
        source(tmp_path / "prices", "gate", k, [100, 100, 100, 49], [0, 1, 60, 61]) for k in scores
    ]
    plan = _funded(tmp_path, markets, scores, half=False)
    cfg = plan["configurations"][0]
    cfg["venue_funding_v1"]["gate"] = "10000"
    cfg["mr_v1"].update(
        wick_days=60, sigma_days=90, spacing="ranked", max_step_pct=50, wick_signal=signal
    )
    plan["selection_optimizations"] = optimized
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin",
        markets,
        {
            m["id"]: [observation(s, pairs=p) for s in a]
            for m, a, p in zip(markets, scores.values(), [1, 5], strict=True)
        },
    )
    sigmas = b"".join(
        b"".join(struct.pack("<dd", s, s) for s in a).ljust(24 * 16, b"\0") for a in scores.values()
    )
    _windows(tmp_path, plan, {}, sigmas)
    if signal == "up":
        run_failure(engine, plan, tmp_path / "wrong")
        windows = plan["windows_features_v1"]
        path = Path(windows["path"])
        data = b"GRIDWINU" + path.read_bytes()[8:]
        path.write_bytes(data)
        windows["sha256"] = hashlib.sha256(data).hexdigest()
    row = _result(engine, plan, tmp_path / "full")
    assert _check_mr(cfg, row, plan) == row["mr_v1"]
    selection = row["portfolio_selection"]
    # BBB initially first on 5 markets (11%), AAA last on 1 (50%).
    assert selection["cycle_step_counts"] == {"11": 1, "50": 1}
    assert {r["source_id"]: F(r["cycle_step_pct"]) for r in selection["end_selected"]} == {
        "gate:AAA/USDT": 50,
        "gate:BBB/USDT": 11,
    }
    assert {
        m["id"]: max(F(t["price"]) for t in fills(tmp_path / "full") if t["source_id"] == m["id"])
        for m in markets
    } == {"gate:AAA/USDT": 50, "gate:BBB/USDT": 89}
    check_restart(engine, tmp_path, plan, row, stop=3)


def test_arms() -> None:
    control = template()
    control["mr_v1"].update(trail_minutes=5, trail_minimum=True)
    cases = [c for signal in mr_rank.GROUPS for c in mr_rank.variants(control, signal)]
    assert len({c["id"] for c in cases}) == 12
    a, b, c, d, *wider = cases
    for left, right in ((a, b), (c, d)):
        assert dict(left["mr_v1"], venue_half=True, review_minutes=60) == right["mr_v1"]
    assert {(c["mr_v1"]["max_step_pct"], c["mr_v1"]["wick_signal"]) for c in wider} == {
        (cap, direction) for cap in mr_rank.CAPS for direction in mr_rank.GROUPS
    }
    for row in cases:
        p = row["mr_v1"]
        assert p["cap_reentry"] and p["trail_minutes"] == 5 and p["trail_minimum"]
        assert not any(k.endswith("open_close_only") and v for k, v in p.items())


def test_ranked_gallery_describes_signal_and_step() -> None:
    from unittest.mock import patch

    from scripts import results_gallery_view as view

    params = dict(
        step_pct="3",
        tp_pct="8",
        mr_v1=dict(
            spacing="ranked",
            max_step_pct=50,
            trail_minutes=5,
            trail_minimum=True,
            wick_rank=True,
            wick_signal="up",
            wick_days=60,
            sigma_days=90,
        ),
    )
    with patch.object(view, "st") as dashboard:
        view.rules({"parameters": params})
    text = " ".join(m.args[0] for m in dashboard.write.call_args_list)
    assert "3–50% по рейтингу" in text and "проколы вверх за 60" in text
    assert "вниз или вверх" not in text
