"""Rebuild the two fixed-SELL batches from a compact synthetic archive."""

from pathlib import Path
from unittest.mock import patch

import pytest
import streamlit as st

from scripts import mr_buy_only as study
from scripts import mr_inputs, mr_rank, mr_study
from scripts import research_sweep as run
from scripts import results_gallery_view as view
from scripts.equity_variants import PERIODS
from scripts.leader_execution_audit import _MR_DEFAULTS, _check_mr
from scripts.mr_inputs import write
from scripts.mr_study import Row
from scripts.results_gallery import counterpart, uid

from .test_mr_defense import template


def _inputs(source: Path, matrix: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (source / "tools").mkdir(parents=True)
    tool = source / "tools/verify_packets.py"
    tool.write_bytes(b"# synthetic ledger")
    write(source / "calendar.json", {"events": []})
    calendar = run.sha256(source / "calendar.json")
    shared = source.parent / "shared"
    shared.mkdir()
    monkeypatch.setattr(mr_inputs, "SHARED_INPUTS", shared)
    candles = source.parent / "candles"
    candles.mkdir()
    monkeypatch.setattr(mr_inputs, "DATASETS", candles)
    raw = candles / "pair.bin"
    raw.write_bytes(b"synthetic candles")
    write(
        source / "study.json",
        dict(ledger_sha256=run.sha256(tool), calendar_sha256=calendar, records={"annual": 15}),
    )
    cases = []
    for period in PERIODS:
        for direction in ("either", "up"):
            table = shared / direction
            table.write_text(direction)
            base = template()
            base.update(
                equity_tp_v1=True,
                tp_freshness_v1="last_known_capped",
                step_pct="3",
                grid_depth_pct="60",
            )
            base["mr_v1"].update(
                lower_entry=True,
                trail_minimum=True,
                trail_minutes=5,
                confirm_minutes=15,
                wick_minimum=True,
                carry_gaps=True,
            )
            configs = mr_rank.variants(base, direction)
            packet = f"{period}-{direction}"
            path = source / "runs" / packet / "plan.json"
            path.parent.mkdir(parents=True)
            write(
                path,
                dict(
                    configurations=configs,
                    market_rules_v1={"sha256": calendar, "events": []},
                    minute_balances_v1=True,
                    sources=[dict(path=str(raw), sha256=run.sha256(raw))],
                    windows_features_v1=dict(path=str(table), sha256=run.sha256(table)),
                    output_dir=str(source / "old-engine"),
                    runtime_limits={},
                    resume=True,
                ),
            )
            for i in range(9, 13) if direction == "up" else [*range(1, 9), *range(13, 25)]:
                profile = i if i <= 12 else 1 if i in (13, 14, 17, 18, 19, 20) else 2
                cfg = next(c for c in configs if c["id"].startswith(f"P12-R{profile:02d}-"))
                policy = dict(cfg["mr_v1"], local_tp="fixed")
                if i >= 17:
                    policy.update(spacing="ranked", max_step_pct=[4, 5, 7, 10][(i - 17) % 4])
                target = {13: 4, 15: 4, 14: 6, 16: 6}.get(i, 8)
                scope = "none" if i <= 4 or 13 <= i <= 16 else "selected_portfolio"
                cases.append(
                    dict(
                        study_id=f"F{i:02d}",
                        batch=1 if i <= 12 else 2,
                        scenario=period,
                        base_config_id=cfg["id"],
                        source_plan={"packet": packet, "sha256": run.sha256(path)},
                        buy_step_rank_scope="selected_pairs_within_venue" if i >= 21 else scope,
                        proposed_config=dict(
                            cfg, id=f"F{i:02d}", mr_v1=policy, tp_pct=f"{target}.0"
                        ),
                    )
                )
    write(
        matrix,
        dict(
            scenarios=cases,
            batches=[[f"F{i:02d}" for i in range(n, n + 12)] for n in (1, 13)],
            source_results_sha256="reference",
        ),
    )
    monkeypatch.setattr(study, "MATRIX_SHA", run.sha256(matrix))
    monkeypatch.setattr(study, "SOURCE_SHA", run.sha256(source / "study.json"))
    monkeypatch.setattr(study, "snapshot_study", lambda *_: None)


@pytest.mark.parametrize("batch", [1, 2])
@pytest.mark.parametrize("lift", [False, True])
def test_buy_only_compact_source_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: int, lift: bool
) -> None:
    source, matrix, root = tmp_path / "source", tmp_path / "matrix.json", tmp_path / "study"
    _inputs(source, matrix, monkeypatch)
    study.prepare(root, tmp_path / "binary", source, matrix, batch, lift_open_grid=lift)
    assert run.sha256(matrix) == study.MATRIX_SHA
    source.rename(tmp_path / "offline")
    matrix.rename(tmp_path / "offline-matrix")
    meta = run.read_json(root / "adaptive.json")
    assert ("lift_open_grid" in meta) is lift
    assert meta["matrix_sha256"] == run.sha256(root / "matrix.json")
    plans = mr_study.plans_for(root)
    proposal = study.load_matrix(root, meta)
    assert proposal == run.read_json(root / "matrix.json")
    expected = {
        (c["scenario"], c["study_id"]): c["proposed_config"]
        for c in proposal["scenarios"]
        if c["batch"] == batch
    }
    assert len(expected) == 48 and len(plans) == 8
    assert sum(p["threads"] for p in plans.values()) == 32
    if batch == 2:
        for order in ("ohlc", "olhc"):
            packets = [
                plans[f"{months}-{order}-{group}"]
                for months in (12, 24)
                for group in ("top", "half")
            ]
            slots = [2, 5, 3, 6] if lift else [2, 6, 2, 6]
            assert [p["threads"] for p in packets] == slots
            assert [p["audit_threads"] for p in packets] == slots
    for name, plan in plans.items():
        assert not plan["resume"] and plan["minute_balances_v1"]
        assert plan["checkpoint_seconds"] == 300
        assert plan["threads"] <= len(plan["configurations"])
        assert Path(plan["windows_features_v1"]["path"]).name == (
            "up" if name.endswith("-up") else "either"
        )
        rows: list[Row] = []
        for cfg in plan["configurations"]:
            pinned = expected.pop((name[:7], cfg["id"].removesuffix("-lift")))
            assert pinned["mr_v1"]["wick_minimum"] is True
            assert "wick_minimum" not in cfg["mr_v1"]
            assert dict(cfg, mr_v1=dict(cfg["mr_v1"], wick_minimum=True)) == pinned
            assert cfg["id"].endswith("-lift") is lift
            assert ("lift_open_grid" in cfg["mr_v1"]) is lift
            frame = dict(
                mr_v1=_MR_DEFAULTS | cfg["mr_v1"],
                equity_tp_v1=True,
                portfolio_selection=dict(funding_order="score_cost_sha256"),
            )
            _check_mr(cfg, frame, plan)
            if lift:
                for flag in (1, False):
                    tampered = dict(cfg, mr_v1=dict(cfg["mr_v1"], lift_open_grid=flag))
                    with pytest.raises(ValueError, match="invalid MR open grid lift"):
                        _check_mr(tampered, frame, plan)
                del frame["mr_v1"]["lift_open_grid"]
                with pytest.raises(ValueError, match="inconsistent mr_v1"):
                    _check_mr(cfg, frame, plan)
            rows.append(
                dict(
                    config_id=cfg["id"],
                    label=cfg["id"],
                    period=name[:7],
                    packet=name,
                    funding=cfg["venue_funding_v1"],
                    mr_v1=cfg["mr_v1"],
                    listing_days_v1=30,
                    wicks=dict(wick_reversals=1, wick_buys=1),
                    buy_count=2,
                    cycle_step_counts={"3": 2},
                    cycle_level_counts={"3": 12},
                )
            )
        if lift:
            for row in rows:
                row["grid_uplifts_v1"] = dict(raised=7, raised_with_sell=3, first_buy_within_5m=1)
        study.check_packet(root, name, rows, plan, meta)
        if lift:
            rows[0]["grid_uplifts_v1"]["raised_with_sell"] = 8
            with pytest.raises(ValueError, match="count of grid lifts"):
                study.check_packet(root, name, rows, plan, meta)
            rows[0]["grid_uplifts_v1"]["raised_with_sell"] = 3
        rows[0]["cycle_step_counts"] = {"51": 1}
        with pytest.raises(ValueError, match="inconsistent BUY-only result"):
            study.check_packet(root, name, rows, plan, meta)
        plan["configurations"][0]["mr_v1"]["local_tp"] = "step"
        with pytest.raises(ValueError, match="changed BUY-only experiment"):
            study.check_packet(root, name, rows, plan, meta)
    assert not expected
    write(root / "matrix.json", {})
    with pytest.raises(ValueError, match="checksum mismatch"):
        mr_study.plans_for(root)


def test_independent_recipe_survives_removal_of_old_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "recipe"
    matrix = source / "matrix.json"
    _inputs(source, matrix, monkeypatch)
    (source / "study.json").rename(source / "source-study.json")
    (source / "templates").mkdir()
    for path in (source / "runs").glob("*/plan.json"):
        path.rename(source / "templates" / f"{path.parent.name}.json")
        path.parent.rmdir()
    (source / "runs").rmdir()
    root = tmp_path / "current"
    study.prepare(root, tmp_path / "binary", source, matrix, 1, lift_open_grid=True)
    source.rename(tmp_path / "offline")
    plans = mr_study.plans_for(root)
    manifest = run.read_json(root / "input-set.json")
    assert mr_inputs.input_set(root, plans) == manifest
    calendar = root / "calendar.json"
    assert calendar.is_symlink()
    assert calendar.resolve().parent == mr_inputs.SHARED_INPUTS / "calendars-v1"
    assert manifest["calendars"]["market_rules_v1"] == run.sha256(calendar)
    assert len(manifest["tables"]) == 2
    assert manifest["sources"] == 1
    for name, plan in plans.items():
        assert plan["output_dir"] == str(root / "runs" / name / "engine")
    packet = next(iter(plans.values()))
    packet["market_rules_v1"]["events"] = [{"changed": True}]
    with pytest.raises(ValueError, match="events differ"):
        mr_inputs.input_set(root, plans)


def test_calendar_shared_across_runs_and_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mr_inputs, "SHARED_INPUTS", tmp_path / "shared")
    a, b = (tmp_path / name / "calendar.json" for name in ("a", "b"))
    source = tmp_path / "original"
    run.write_json(source, {"events": ["первый"]})
    a.parent.mkdir()
    b.parent.mkdir()
    mr_inputs.write_calendar_json(a, run.read_json(source))
    mr_inputs.copy_study_input(a, b)
    assert a.samefile(b) and run.sha256(a) == run.sha256(source)
    assert a.stat().st_mode & 0o222 == 0
    first = a.resolve()
    mr_inputs.link_calendar(a, b'{"events":[2]}')
    assert b.resolve() == first and b.read_bytes() == source.read_bytes()
    assert a.resolve() != first
    a.unlink()
    b.unlink()
    assert first.is_file()
    first.chmod(0o600)
    first.write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum mismatch"):
        mr_inputs.copy_study_input(source, b)
    assert not b.exists()


def test_snapshot_shares_market_events_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mr_inputs, "SHARED_INPUTS", tmp_path / "shared")
    snapshot = tmp_path / "snapshot" / "research"
    snapshot.mkdir(parents=True)
    source = tmp_path / "original"
    source.write_bytes(b"{}")
    for name in mr_inputs.EVENT_FILES | {"backtest_controls.json"}:
        dst = snapshot / name
        mr_inputs.copy_study_input(source, dst)
        assert dst.is_symlink() == (name in mr_inputs.EVENT_FILES)
        assert dst.read_bytes() == source.read_bytes()


def test_refuse_other_run_inputs_and_outputs(tmp_path: Path) -> None:
    old, root = tmp_path / "previous", tmp_path / "new"
    old.mkdir()
    root.mkdir()
    foreign = old / "features.bin"
    foreign.write_bytes(b"old")
    raw = root / "pair.bin"
    raw.write_bytes(b"raw")
    (root / "redirect").symlink_to(old, target_is_directory=True)
    source = dict(path=str(raw), sha256=run.sha256(raw))
    plan = dict(sources=[source], output_dir=str(root / "runs/A/engine"))
    for path in (
        foreign,
        root / "redirect" / foreign.name,
        root / ".." / "previous" / foreign.name,
    ):
        ref = dict(path=str(path), sha256=run.sha256(foreign))
        for changes in (
            dict(sources=[ref]),
            dict(sources=[dict(source, tail_v1=ref)]),
            dict(selection_features=dict(parts=[ref])),
            dict(windows_features_v1=ref),
            dict(output_dir=str(path)),
        ):
            with pytest.raises(ValueError, match="foreign study"):
                mr_inputs.input_set(root, {"A": plan | changes})
    other = dict(sources=[dict(source, sha256="0" * 64)], output_dir=str(root / "runs/B/engine"))
    with pytest.raises(ValueError, match="different study roster"):
        mr_inputs.input_set(root, {"A": plan, "B": other})


def test_open_grid_lift_gallery_identity_and_rules() -> None:
    title = study.title(dict(batch=1, lift_open_grid=True))
    assert title != study.title(dict(batch=1))
    assert study.title(dict(batch=1)) == "P12 · шаг BUY и фиксированный TP · серия 1"
    cid = "P12-F01-R01-buy4-sell8-lift"
    scenario = f"{cid} · По спросу/12m/"
    row = dict(study=title, cid=cid, scenario=scenario + "ohlc", price_order="ohlc")
    assert counterpart(row) == uid(title, scenario + "olhc", cid)
    params = dict(
        tp_pct="8",
        mr_v1=dict(lift_open_grid=True, trail_minutes=5, trail_minimum=True),
        grid_uplifts_v1=dict(raised=7, raised_with_sell=3),
    )
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as output,
        patch.object(st, "json"),
    ):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in output.call_args_list)
    assert "Базовый TP монеты 8%" in text and "оставшиеся BUY" in text
    assert "из них с локальным SELL — 3" in text
