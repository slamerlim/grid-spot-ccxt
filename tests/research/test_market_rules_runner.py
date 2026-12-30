"""Exercise the paired market-rule pilot, without touching the official runs or gallery."""

from __future__ import annotations

import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from scripts import auto_publish_gallery, delist_storage
from scripts import publish_stability_gallery as gallery
from scripts import research_sweep as run
from scripts import run_market_rules as pilot
from scripts.research_sweep_matrix import _digest
from scripts.results_gallery import counterpart
from scripts.run_delist_study import PERIODS
from scripts.stability_metrics import _scientific_hash
from tests.research.test_delist_report import _panel

Row = dict[str, Any]


def _save(path: Path, data: Any) -> str:
    run.write_json(path, data)
    return run.sha256(path)


def _fixture(root: Path, patch: pytest.MonkeyPatch) -> None:
    parent = root.parent / "published"
    patch.setattr(pilot, "PARENT", parent)
    gate = _save(parent / "gate59.json", {})
    patch.setattr(pilot, "STUDY_SHA", _save(parent / "study.json", dict(gate59_sha256=gate)))
    plans = {}
    for period in PERIODS:
        plan = dict(
            single_daily_v1=True,
            sources=[{}] * 5212,
            delistings_v1=dict(mode="block_entries"),
            configurations=[dict(id="full-" + label) for label in ("P10", "P12", "Q10")],
            selection_features=dict(parts=[]),
            runtime_limits={},
            intraminute_order_v1=period[3:].upper(),
            token_units_v1=[dict(id="pair")],
        )
        plans[period] = _save(parent / "runs" / (period + pilot.SUFFIX) / "plan.json", plan)
    patch.setattr(pilot, "PLANS", plans)
    prior = [
        dict(
            r,
            config_id="full-" + label,
            packet=r["period"] + pilot.SUFFIX,
            processed_records=123,
            monthly_rp_pct=12.5,
        )
        for label in pilot.LABELS
        for r in _panel(label)
        if r["mode"] == pilot.MODE
    ]
    patch.setattr(pilot, "PRIOR_SHA", _save(parent / "results.json", prior))
    events = [dict(id="pair", at_ms=60000)]
    inputs = dict(
        sources=_digest(plan["sources"]),
        units=_digest(plan["token_units_v1"]),
        delistings=_digest(plan["delistings_v1"]),
    )
    sha = _save(
        root / "rule-coverage.json",
        dict(schema="market_rules_coverage_v1", events_sha256=_digest(events), inputs=inputs),
    )
    _save(
        root / "calendar.json",
        dict(
            schema="market_rules_v1",
            events=events,
            inputs_sha256=_digest(inputs),
            coverage_sha256=sha,
        ),
    )


def _replay(folder: Path, binary: Path, plans: dict[str, Row], *, readers: int) -> None:
    assert readers == 4 and len(plans) == 8
    assert set(plans) == {f"{period}-{mode}" for period in PERIODS for mode in ("B1", "B2")}
    for name, plan in plans.items():
        destination = folder / name
        engine = destination / "engine"
        assert plan["output_dir"] == str(engine)
        assert plan["schema"] == "grid-research-sweep-plan-v2"
        assert plan["token_units_v1"] == [dict(id="pair")]
        assert [c["id"] for c in plan["configurations"]] == ["full-P12", "full-Q10"]
        assert plan["market_rules_v1"]["policy"] == name[-2:]
        engine.mkdir(parents=True)
        (engine / "series.bin").write_bytes(name.encode())
        (engine / "configurations.bin").write_bytes(b"exact")
        (engine / "checkpoint.latest.json").write_bytes(b"checkpoint")
        _save(engine / "plan.json", plan)
        summary = dict(
            status="COMPLETE_DIAGNOSTIC",
            duration_stopped=False,
            audit=dict(source_sha256_verified=True),
            configuration_count=2,
            market_rules_v1=dict(plan["market_rules_v1"], count=1),
            delistings_v1=plan["delistings_v1"],
            build_sha256=run.sha256(binary),
            plan_sha256=_scientific_hash(plan),
            portfolio_phases_v1=dict(file="series.bin", sha256=run.sha256(engine / "series.bin")),
            binary_configurations=dict(
                file="configurations.bin", sha256=run.sha256(engine / "configurations.bin")
            ),
        )
        _save(
            destination / "verified.json",
            dict(
                summary=summary,
                exit_code=0,
                cancelled=False,
                resource_error=None,
                binary_sha256=summary["build_sha256"],
                plan_sha256=_save(destination / "plan.json", plan),
                summary_sha256=_save(engine / "summary.json", summary),
            ),
        )


def _audit(folder: Path) -> list[Row]:
    summary = run.read_json(folder / "engine/summary.json")
    return [
        dict(
            r,
            config_id="full-" + label,
            processed_records=123,
            monthly_rp_pct=10.0,
            build_sha256=summary["build_sha256"],
            series_sha256=summary["portfolio_phases_v1"]["sha256"],
        )
        for label in pilot.LABELS
        for r in _panel(label)
        if r["period"] == folder.name[:-3] and r["mode"] == pilot.MODE
    ]


@pytest.mark.skipif(not shutil.which("zstd"), reason="zstd executable required")
def test_two_policies_compressed_checked_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "rules-fixture"
    _fixture(root, monkeypatch)
    binary = root / "test-binary"
    binary.write_bytes(b"build")
    monkeypatch.setattr(delist_storage, "RESERVE", 0)
    monkeypatch.setattr(sys, "argv", ["study", "--root", str(root), "--binary", str(binary)])
    monkeypatch.setattr(pilot, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setitem(sys.modules, "scripts.market_rules_audit", Mock(verify=_audit))
    monkeypatch.setitem(sys.modules, "scripts.market_rules_report", Mock())
    replay = Mock(side_effect=_replay)
    monkeypatch.setattr(pilot, "replay", replay)
    publish = Mock(side_effect=[OSError("unavailable"), "checked"])
    monkeypatch.setattr(auto_publish_gallery, "publish", publish)
    with pytest.raises(OSError, match="unavailable"):
        pilot.main()
    assert run.read_json(root / "publication/status.json")["status"] == "FAILED"
    pilot.main()
    assert replay.call_count == 1 and publish.call_count == 2
    assert run.read_json(root / "publication/status.json")["status"] == "PUBLISHED"
    for packet in pilot.publication_packets(root):
        directory = root / "runs" / packet
        assert not (directory / "packed/checkpoint.latest.json.zst").exists()
        with delist_storage.packet_files(directory) as data:
            assert (data / "engine/series.bin").read_bytes() == packet.encode()
    *_, study, cases = gallery._read(root)
    assert len(cases) == 16
    for row in cases.values():
        other = counterpart(
            dict(
                study=study["gallery_title"],
                cid=row["id"],
                scenario=row["scenario"],
                price_order=row["order"],
            )
        )
        assert other and cases[other]["policy"] == row["policy"]
        assert cases[other]["months"] == row["months"]
        assert row["prior_pct"] == 12.5
    checks = root / "checks/24-ohlc-B1.json"
    original = json.loads(checks.read_bytes())
    _save(checks, [dict(row, policy="B2") for row in original])
    with pytest.raises(ValueError, match="wrong market rules comparison"):
        gallery._read(root)
    _save(checks, original)
    _save(root / "calendar.json", dict(events=[]))
    with pytest.raises(ValueError, match="invalid market rules study"):
        gallery._read(root)


@pytest.mark.parametrize("key", ["single_daily_v1", "joint_daily_v1", "shared_joint_right_v1"])
def test_refuse_combined_strategies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    root = tmp_path / "rules-fixture"
    _fixture(root, monkeypatch)
    period = "24-ohlc"
    source = pilot.PARENT / "runs" / (period + pilot.SUFFIX) / "plan.json"
    plan = run.read_json(source)
    plan[key] = {
        "single_daily_v1": False,
        "joint_daily_v1": [[0, 1]],
        "shared_joint_right_v1": True,
    }[key]
    monkeypatch.setitem(pilot.PLANS, period, _save(source, plan))
    with pytest.raises(ValueError, match="independent single strategies"):
        pilot.make_plan(root, period, "B1", run.sha256(root / "calendar.json"))
