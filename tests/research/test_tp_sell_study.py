from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from scripts.run_tp_adaptive import config
from scripts.run_tp_sell_study import coordinates, select_next, trial
from scripts.tp_adaptive_panel import DAY_MS
from scripts.tp_adaptive_report import pair_score
from scripts.tp_sell_roster import MAIN, POLICIES
from scripts.tp_sell_study_report import money_paths, references, robust_set, walk_forward

Row = dict[str, Any]


def observed() -> tuple[Row, Row, list[str]]:
    bases, series, first = {}, {}, []
    for ref, depth, coin, venue in MAIN:
        for k in (ref, 8, 9):
            cfg = config((k, depth, coin, venue))
            key = "seats|" + cfg["id"]
            bases[key] = dict(group="main", config=cfg)
            if k == ref:
                first.append(key)
            for j, policy in enumerate(POLICIES):
                paths = {}
                for order, delta in (("ohlc", 1), ("olhc", -1)):
                    paths[order] = [
                        dict(
                            month=f"{2024 + (10 + i) // 12}-{(10 + i) % 12 + 1:02d}",
                            rp=str((k + delta) * (coin + j) * (1 if i % 3 else -1) + i),
                            opening="0",
                            peak=str(1000 + i + venue),
                            purchases=["20"] * 7,
                            cost_ms=[str(DAY_MS * (7 + a) * (k + j + delta)) for a in range(7)],
                            buys=[1] * 7,
                            sells=[0] * 7,
                            records=[1] * 7,
                        )
                        for i in range(24)
                    ]
                series[trial(key, policy)] = paths
    return bases, series, first


def test_sequential_uses_only_the_observed_year_and_whole_triads() -> None:
    bases, full, first = observed()
    labels, x = coordinates(bases)
    assert len(labels) == len(set(labels)) == len(np.unique(x, axis=0)) == 27
    eligible = sorted(set(bases) - set(first))
    prefix = {
        t: {o: ms[:12] for o, ms in d.items()}
        for t, d in full.items()
        if t.rsplit("|", 1)[0] in first
    }
    result = select_next(bases, prefix, eligible, prefix, 1)
    assert len(set(result["new"])) == 2 and set(result["new"]) <= set(eligible)
    assert result == select_next(bases, prefix, eligible, prefix, 1)
    next(iter(prefix.values()))["olhc"][4] = dict(
        next(iter(prefix.values()))["olhc"][4], month="2026-01"
    )
    with pytest.raises((RuntimeError, ValueError), match="first twelve months"):
        select_next(bases, prefix, eligible, prefix, 1)


def test_paired_comparisons_and_pareto_use_both_paths() -> None:
    bases, full, _ = observed()
    refs = references(bases)
    assert set(refs) == set(full)
    for b in bases:
        assert refs[trial(b, "keep")] is None
        assert refs[trial(b, "once60")] == trial(b, "signal")
        assert refs[trial(b, "signal")] == trial(b, "keep")
    s = {k: pair_score(v, 0, 24) for k, v in full.items()}
    v = next(iter(s.values()))
    points = {
        "a": v,
        "copy": dict(v),
        "worse": dict(v, active=v["active"] - 1),
        "different": dict(v, active=v["active"] - 1, rp=str(F(v["rp"]) + 1)),
    }
    assert robust_set(points) == ["a", "copy", "different"]


def test_future_cannot_change_first_fold_choice(tmp_path: Path) -> None:
    _, data, _ = observed()
    first = tmp_path / "run"
    first.mkdir()
    fold = walk_forward(first, data)[0]
    samples = money_paths(data)
    assert len(samples) == 27 and all(
        len(v) == 24 for rows in samples.values() for v in rows.values()
    )
    for p in data.values():
        for path in p.values():
            for m in path[12:]:
                m["rp"], m["peak"] = "-98765", "123456"
    other = tmp_path / "other"
    other.mkdir()
    changed = walk_forward(other, data)[0]
    assert (fold["choice"], fold["training_sha256"]) == (
        changed["choice"],
        changed["training_sha256"],
    )
    assert fold["scores"] != changed["scores"]


def test_wide_archive_sell_policies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from scripts import research_sweep as run
    from tests.research.test_research_sweep_gap_policy import source
    from tests.research.test_sweep_portfolio_selection import feature_file, observation, plan_for

    exe = os.getenv("GRID_WIDE_SWEEP_TEST_BINARY")
    if not exe:
        pytest.skip("requires the production wide-universe research binary")
    markets = [source(tmp_path / "prices", "gate", f"Q{i:03d}", [100, 99, 105]) for i in range(257)]
    features = feature_file(
        tmp_path / "features.bin", markets, {m["id"]: [observation(0.1)] for m in markets}
    )
    monkeypatch.setattr(run, "_ACTIVE_JOB_ROOT", tmp_path)
    variants = {
        "keep": {"keep_accepted_sell_on_scope_tp_v1": True},
        "signal": {"reprice_sell_on_scope_tp_v1": True},
        "once60": {
            "reprice_sell_on_scope_tp_v1": True,
            "review_pending_sell_once_after_hour_v1": True,
        },
    }
    for label, policy in variants.items():
        directory = tmp_path / label
        plan = plan_for(markets, directory, features, top_k=10, score="protected")
        plan["configurations"][0].update(exchange_tp_pct="4", global_tp_pct="2")
        plan.update(
            wide_control_risk_v1=True,
            record_exit_episodes_v1=True,
            record_monthly_holding_v1=True,
            **policy,
        )
        summary = run.engine_run(Path(exe), plan, directory)["summary"]
        assert summary["source_count"] == 257 and summary["processed_records"] == 771
        assert all(summary[flag] is True for flag in policy)
