"""The full identity run can borrow only the project's four immutable packets."""

from pathlib import Path
from typing import Any

import pytest

from scripts import delist_storage as storage
from scripts import funding_identity_reuse as reuse
from scripts import research_sweep as run
from scripts import run_asset_identity as pilot_run
from scripts import run_venue_funding as funding

Row = dict[str, Any]


@pytest.fixture
def pilot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "pilot"
    for k in (*reuse.EVIDENCE, "comparison.json"):
        run.write_json(p / k, {})
    (p / "grid_backtest").write_bytes(b"fixture")
    digest = run.sha256(p / "grid_backtest")
    run.write_json(
        p / "study.json",
        dict(registry_sha256=run.sha256(p / "registry.json"), binary_sha256=digest),
    )
    run.write_json(p / "status.json", dict(status="COMPLETE", verified=32, total=32))
    index = {}
    for n in reuse.PACKETS:
        folder = p / "runs" / n
        engine = folder / "engine"
        engine.mkdir(parents=True)
        for filename in (*storage.FINANCIAL, *storage.CHECKPOINTS):
            (engine / filename).write_bytes((n + filename).encode())
        hashes = {k: run.sha256(engine / k) for k in storage.FINANCIAL}
        summary = dict(
            portfolio_phases_v1=dict(file="series.bin", sha256=hashes["series.bin"]),
            binary_configurations=dict(
                file="configurations.bin", sha256=hashes["configurations.bin"]
            ),
        )
        run.write_json(engine / "summary.json", summary)
        run.write_json(
            folder / "verified.json",
            dict(summary_sha256=run.sha256(engine / "summary.json"), hashes=hashes),
        )
        storage.pack_packet(folder, hashes)

        period = n.removesuffix("-project")
        b = dict(
            labels=pilot_run.LABELS, configurations=[dict(id="full-" + k) for k in pilot_run.LABELS]
        )
        index[period + "-observed-r60-1"] = b
        wallets = {
            k: dict(config_id="full-" + k, demand={"a": "2"}, equal={"a": "1"})
            for k in pilot_run.LABELS
        }
        run.write_json(p / f"allocations/{period[:2]}-project.json", wallets)
        plan = pilot_run.funded(
            dict(b, selection_features={"path": "old", "sha256": "fixed"}), wallets
        )
        for k in ("plan.json", "engine/plan.json"):
            run.write_json(folder / k, plan)
        rows = []
        for c in plan["configurations"]:
            _, label, kind = c["id"].split("-")
            rows.append(
                dict(
                    config_id=c["id"],
                    label=label,
                    arm="project",
                    policy=kind,
                    packet=n,
                    period=period,
                    build_sha256=digest,
                    series_sha256=hashes["series.bin"],
                    funding=c["venue_funding_v1"],
                )
            )
        run.write_json(p / f"checks/{n}.json", dict(rows=rows))

    monkeypatch.setattr(funding, "inventory", lambda: index)
    monkeypatch.setattr(
        funding,
        "plan_for",
        lambda d, src, b, *_: dict(
            labels=b["labels"], configurations=b["configurations"], selection_features=src[2]
        ),
    )
    monkeypatch.setattr(
        funding,
        "receipt",
        lambda folder, *_: ({}, run.read_json(folder / "verified.json")["hashes"]),
    )
    monkeypatch.setattr(reuse, "SEAL", reuse._seal(p, p))
    monkeypatch.setattr(reuse, "COMPARISON", run.sha256(p / "comparison.json"))
    return p


def test_detached_reuse_and_unchanged_wallets(pilot: Path, tmp_path: Path) -> None:
    root = tmp_path / "new"
    receipt = reuse.stage(root, pilot)
    assert receipt == reuse.stage(root, pilot)
    for n in reuse.PACKETS:
        dst = root / "runs" / n
        for k in reuse.TAPES:
            assert (dst / k).samefile(pilot / "runs" / n / k)
        for k in reuse.META:
            assert not (dst / k).samefile(pilot / "runs" / n / k)
        assert not list((dst / "packed").glob("checkpoint*"))
    pilot.rename(tmp_path / "old")
    digest = receipt["binary_sha256"]
    src: tuple[Row, Row, Row] = ({}, {}, dict(path="new", sha256="fixed"))
    wallets = {m: run.read_json(root / f"reuse/allocations/{m}-project.json") for m in (12, 24)}
    rows, hashes = reuse.reuse_rows(root, receipt, src, digest, wallets)
    assert len(rows) == 16 and list(hashes) == list(reuse.PACKETS)
    assert all(r["policy"] == "B1" and r["arm"] == "project" for r in rows)
    assert {r["funding_policy"] for r in rows} == set(funding.POLICIES.values())
    with pytest.raises(ValueError, match="replay inputs"):
        reuse.reuse_rows(root, receipt, ({}, {}, dict(sha256="changed")), digest)
    wallets[12]["P12"]["demand"]["a"] = "3"
    with pytest.raises(ValueError, match="calibration"):
        reuse.reuse_rows(root, receipt, src, digest, wallets)
    (root / "reuse/checks/12-ohlc-project.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="pilot files changed"):
        reuse.reuse_rows(root, receipt, src, digest)


@pytest.mark.parametrize(
    "name",
    [
        "registry.json",
        "checks/12-ohlc-project.json",
        "allocations/24-project.json",
        "runs/24-olhc-project/packed/series.bin.zst",
    ],
)
def test_failed_pin_prevents_import(pilot: Path, tmp_path: Path, name: str) -> None:
    target = tmp_path / "new"
    (pilot / name).write_bytes(b"changed")
    with pytest.raises(ValueError, match="different identity pilot"):
        reuse.stage(target, pilot)
    assert not target.exists()


def test_no_symlink_even_with_matching_bytes(pilot: Path, tmp_path: Path) -> None:
    k = pilot / "runs/24-ohlc-project/packed/series.bin.zst"
    k.rename(tmp_path / "copy")
    k.symlink_to(tmp_path / "copy")
    with pytest.raises(ValueError, match="linked"):
        reuse.stage(tmp_path / "new", pilot)
