import json
from pathlib import Path

import pytest

from scripts import mr_reentry as study
from scripts import mr_reentry_report as report
from scripts import mr_windows as windows
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.leader_execution_audit import _MR_DEFAULTS, _check_mr
from scripts.mr_study import Row, plans_for

from .test_mr_windows_report import sample


def test_archived_matched_reentry(tmp_path: Path) -> None:
    flags = tmp_path / "flags.bin"
    flags.write_bytes(b"test")
    meta = dict(templates={}, windows_features_v1=dict(path=str(flags), sha256=run.sha256(flags)))
    base = dict(
        id=windows.TEMPLATE,
        tp_freshness_v1="last_known_capped",
        equity_tp_v1=True,
        portfolio_selection_v1=dict(score="protected", weight="fixed"),
        mr_v1=dict(
            wick_rank=True,
            wick_signal="either",
            trail_minutes=5,
            trail_minimum=True,
            lower_entry=True,
            carry_gaps=True,
            wick_minimum=True,
            confirm_minutes=15,
        ),
        venue_funding_v1={"gate": "10000"},
    )
    controls = []
    for period in PERIODS:
        path = tmp_path / f"templates/{period}.json"
        run.write_json(
            path,
            dict(configurations=[base], runtime_limits={}, wick_features_v1={}, abn_features_v1={}),
        )
        meta["templates"][period] = run.sha256(path)
        for formula in study.FORMULAS:
            cfg = study.variants(base, formula)[0]
            controls.append(
                dict(
                    period=period,
                    config_id=cfg["id"],
                    mr_v1=cfg["mr_v1"],
                    funding={"gate": "10000"},
                    cycle_step_counts={"4": 1},
                    cycle_level_counts={"4": 22},
                    realized_pnl="9",
                )
            )
    run.write_json(
        tmp_path / "controls.json",
        {f"{r['period']}-{r['mr_v1']['local_tp']}": r for r in controls},
    )
    run.write_json(
        tmp_path / "adaptive.json",
        dict(
            meta,
            schema="grid-mr-reentry-v1",
            stage="reentry",
            controls_sha256=run.sha256(tmp_path / "controls.json"),
        ),
    )
    # An existing experiment must reproduce its historical control exactly.
    run.write_json(tmp_path / "study.json", dict(catalogue=[base]))
    plans = plans_for(tmp_path)
    frozen = json.loads((tmp_path / "adaptive.json").read_bytes())
    assert len(plans) == 8 and sum(p["threads"] for p in plans.values()) == 32
    cases = {}
    for name, plan in plans.items():
        period, formula = name[:7], name[8:]
        ref = next(
            r for r in controls if r["period"] == period and r["mr_v1"]["local_tp"] == formula
        )
        rows: list[Row] = []
        for i, cfg in enumerate(plan["configurations"]):
            policy = cfg["mr_v1"]
            assert policy["spacing"] == study.SPACINGS[i // 2]
            assert policy.get("cap_reentry", False) == bool(i % 2)
            frame = dict(mr_v1=_MR_DEFAULTS | policy, equity_tp_v1=True)
            _check_mr(cfg, frame, plan)
            if i % 2:
                assert policy == dict(rows[-1]["mr_v1"], cap_reentry=True)
                with pytest.raises(ValueError):
                    _check_mr(dict(cfg, mr_v1=dict(policy, cap_reentry=1)), frame, plan)
            row = dict(ref, config_id=cfg["id"], mr_v1=policy, tp_exits={}, tp_wait={})
            rows.append(row)
            case = next(iter(sample(policy["spacing"]).values()))
            cases[cfg["id"], period] = dict(
                case,
                mr_v1=policy,
                growth=12 + i % 2,
                tp_wait=dict(open_cost=str(8 - i % 2), open_cost_ms="0", open_positions=1),
                tp_exits={"global": {"spent": "1"}, "venue": {"spent": "7"}},
            )
        assert len(rows) == 6
        study.check_packet(tmp_path, name, rows, frozen)
        rows[0]["realized_pnl"] = "10"
        with pytest.raises(ValueError, match="control changed"):
            study.check_packet(tmp_path, name, rows, frozen)
    scores, changes = report.compare(cases)
    assert len(scores) == 12 and len(changes) == 24
    assert all(r["growth"] == "1" and r["open_spent"] == "-1" for r in changes)
    assert "P12-C-recover-cap" in report.render(cases, scores, changes)
    cases.popitem()
    with pytest.raises(ValueError, match="incomplete"):
        report.compare(cases)
