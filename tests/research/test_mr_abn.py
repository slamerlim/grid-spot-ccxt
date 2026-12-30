"""Local ABN comparison. No production accounts, wallets or cache reads."""

import hashlib
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import mr_abn_report as report
from scripts import mr_paired as paired
from scripts import mr_windows as windows
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.leader_execution_audit import _check_mr, check_execution_settings
from scripts.mr_study import plans_for
from scripts.research_sweep_binary import engine_results

from .test_mr_windows_report import sample
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import source
from .test_sweep_mr_ladder import _plan
from .test_sweep_mr_windows import WIDE, _windows
from .test_sweep_portfolio_selection import feature_file, observation

Row = dict[str, Any]


def test_abn_preparation_and_controls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def binding(name: str) -> Row:
        path = tmp_path / name
        path.write_bytes(name.encode())
        return dict(path=str(path), sha256=run.sha256(path))

    scores = binding("abn.bin")
    meta: Row = dict(templates={}, windows_features_v1=binding("windows.bin"))
    config = dict(
        id=windows.TEMPLATE,
        mr_v1=dict(wick_rank=True, wick_signal="either", trail_minimum=True),
        venue_funding_v1={"gate": "10000"},
    )
    for period in PERIODS:
        path = tmp_path / f"templates/{period}.json"
        run.write_json(
            path,
            dict(
                configurations=[config],
                abn_features_v1=scores,
                wick_features_v1={},
                runtime_limits={},
            ),
        )
        meta["templates"][period] = run.sha256(path)
    monkeypatch.setattr(windows, "prepare_inputs", lambda root: meta)
    monkeypatch.setattr(paired, "snapshot_study", lambda root, binary: None)
    paired.prepare(tmp_path, tmp_path / "engine", "abn")
    plans = plans_for(tmp_path)
    assert len(plans) == 8 and sum(p["threads"] for p in plans.values()) == 32
    assert all(
        p["abn_features_v1"] == scores
        and p["windows_features_v1"] == meta["windows_features_v1"]
        and "wick_features_v1" not in p
        for p in plans.values()
    )
    assert sum(len(p["configurations"]) for p in plans.values()) == 48
    folder = tmp_path / "paired"
    folder.mkdir()
    (folder / "handoff.json").write_text("{}")
    monkeypatch.setattr(paired, "PAIRED", folder)

    def reference(path: Path, data: Row, stage: str, spacing: str | None = None) -> list[Row]:
        refs: list[Row] = []
        for letter, step in paired.PROFILES.items():
            rank, none = paired.variants(config, letter)[:2]
            if stage == "windows":
                if step != spacing:
                    continue
                chosen = dict(rank, id=windows.config_id(step, 30, 7))
            else:
                assert stage == "paired" and path == folder
                chosen = none
            refs.extend(
                dict(
                    config_id=chosen["id"],
                    funding=chosen["venue_funding_v1"],
                    mr_v1=chosen["mr_v1"],
                    period=p,
                    cycle_step_counts={"4": 1},
                    cycle_level_counts={"4": 22},
                    realized_pnl="2" if stage == "paired" else "1",
                )
                for p in PERIODS
            )
        return refs

    monkeypatch.setattr(paired, "_reference", reference)
    digest = paired.bind_controls(tmp_path, run.read_json(tmp_path / "adaptive.json"))
    controls = run.read_json(tmp_path / "controls.json")
    assert len(controls) == 16
    for key, plan in plans.items():
        rows = [
            dict(controls[key], config_id=c["id"], mr_v1=c["mr_v1"], realized_pnl=str(i + 1))
            for i, c in enumerate(plan["configurations"])
        ]
        paired.check_packet(tmp_path, key, rows, digest, abn=True)
        rows[1]["realized_pnl"] = "3"
        with pytest.raises(ValueError, match="control changed"):
            paired.check_packet(tmp_path, key, rows, digest, abn=True)
    Path(scores["path"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        plans_for(tmp_path)


def test_abn_matched_comparisons() -> None:
    cases = {}
    for key, spacing in paired.PROFILES.items():
        pool = sample(spacing)
        for p in PERIODS:
            old = pool[windows.config_id(spacing, 30, 7), p]
            for i, cfg in enumerate(paired.variants(old, key, abn=True)):
                cases[cfg["id"], p] = dict(old, mr_v1=cfg["mr_v1"], growth=i)
    scores, diff = report.compare(cases)
    assert len(scores) == 12 and len(diff) == 14
    assert diff[0]["growth_delta_pp"] == dict.fromkeys(PERIODS, "-1")
    assert "P12-E-abn10-rank − P12-E-protected-rank" in report.render(scores, diff, cases)
    assert all(
        r["growth_delta_pp"] == dict.fromkeys(PERIODS, "4")
        for r in scores
        if "abn_eqb" in r["config_id"]
    )
    cases.popitem()
    with pytest.raises(ValueError, match="incomplete ABN"):
        report.compare(cases)


def test_abn_mixed_scores_differ_only_in_rank(engine: Path, tmp_path: Path) -> None:
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100]) for i in range(257)]
    plan = _plan(tmp_path, markets, **WIDE)
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 1
    cfg.update(tp_pct="8", exchange_tp_pct="5", global_tp_pct="3")
    # Score 10 wins without a penalty. With its 30d flag it drops below 7.
    # For EQB another listing with no protected trend is still eligible.
    features = {
        m["id"]: [observation(s)] for m, s in zip(markets, [1.0, 0.8] + [0.01] * 255, strict=True)
    }
    features[markets[2]["id"]] = [(1, 1, 100, 1, 0, 0, 0)]
    plan.update(
        configurations=[
            c for profile in paired.PROFILES for c in paired.variants(cfg, profile, abn=True)
        ],
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        threads=3,
        selection_features=feature_file(tmp_path / "past.bin", markets, features),
    )
    bits = {markets[i]["id"]: bytes([flag]) for i, flag in enumerate((4, 1, 4, 1))}
    _windows(tmp_path, plan, bits, bytes(24 * 16 * len(markets)))
    scores = {0: (10, -1), 1: (7, -2), 2: (-2, 22), 3: (-1, 16)}
    path = tmp_path / "scores.bin"
    binding = Path(plan["windows_features_v1"]["path"]).read_bytes()[8:72]
    path.write_bytes(
        b"GRIDABN1"
        + binding
        + b"".join(struct.pack("<dd", *scores.get(i, (-1, -1))) for i in range(len(markets)))
    )
    plan["abn_features_v1"] = dict(
        path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest()
    )
    reports = []
    for optimized in (True, False):
        folder = tmp_path / ("fast" if optimized else "direct")
        plan.update(selection_optimizations=optimized, output_dir=str(folder / "engine"))
        summary = run.engine_run(engine, plan, folder)["summary"]
        rows = list(engine_results(folder / "engine", summary))
        reports.append([r["portfolio_selection"] for r in rows])
        for c, row in zip(plan["configurations"], rows, strict=True):
            check_execution_settings(c, row, plan, freshness="last_known_capped")
            mr = c["mr_v1"]
            (winner,) = row["portfolio_selection"]["end_selected"]
            index = (2 if mr.get("score") == "abn_eqb" else 0) + int(mr["wick_rank"])
            assert winner["source_id"] == markets[index]["id"]
            assert F(winner["cycle_step_pct"]) == (4 if mr["spacing"] == "narrow" else 8)
        abn = plan["configurations"][2]
        for change in (
            dict(wick_days=90),
            dict(sigma_days=30),
            dict(spacing="wide"),
            dict(venue_mean=True),
            dict(local_tp="step"),
        ):
            altered = dict(abn, mr_v1=abn["mr_v1"] | change)
            with pytest.raises(ValueError, match="ranking windows"):
                _check_mr(altered, dict(rows[2], mr_v1=rows[2]["mr_v1"] | change), plan)
    assert reports[0] == reports[1]
