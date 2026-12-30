from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts.module1_selection.audit import RECORD
from scripts.research_feature_cache import cache_key, import_features, restore_features
from scripts.research_sweep_matrix import _digest
from scripts.token_units import FEATURE_SCHEMA

Row = dict[str, Any]
PRODUCER = "a" * 64


@pytest.fixture
def plan(tmp_path: Path) -> Row:
    source = tmp_path / "old"
    source.mkdir()
    raw = []
    for i in range(2):
        path = tmp_path / f"bars-{i}.bin"
        path.write_bytes(RECORD.pack(3_600_000, 1, 1, 1, 1))
        raw.append(
            dict(id=str(i), path=str(path), records=1, trade=i == 0, sha256=run.sha256(path))
        )
    spec = dict(
        schema=FEATURE_SCHEMA,
        sources=raw,
        source_manifest_sha256=_digest(raw),
        observed_bars_v1=True,
        bar_minutes=15,
        token_units_v1=[],
        start_ms=3_600_000,
        end_ms=5_400_000,
    )
    plan = dict(spec, output_file=str(source / "features-314.bin"))
    parts = []
    for name in ("features-314.bin", "features-314.bin.part-1"):
        part = source / name
        part.write_bytes(name.encode())
        parts.append(dict(path=str(part), sha256=run.sha256(part), plan_sha256=_digest(spec)))
    run.write_json(source / "plan.json", plan)
    run.write_json(
        source / "receipt.json",
        dict(
            schema="grid-portfolio-selection-feature-receipt-v2",
            parts=parts,
            plan_sha256=_digest(spec),
            source_manifest_sha256=_digest(raw),
            trade_count=1,
            scanned_records=2,
            frame_count=2,
            bytes=sum(Path(row["path"]).stat().st_size for row in parts),
            bar_minutes=15,
        ),
    )
    return plan


def _seed(root: Path) -> Path:
    source = root / "old"
    return import_features(
        root / "cache",
        source,
        PRODUCER,
        plan_sha256=run.sha256(source / "plan.json"),
        receipt_sha256=run.sha256(source / "receipt.json"),
    )


def _hit(root: Path, plan: Row, producer: str = PRODUCER) -> bool:
    new = root / "new"
    return restore_features(
        root / "cache", new, dict(plan, output_file=str(new / "features.bin")), producer
    )


def test_verified_hardlinks_across_runs(tmp_path: Path, plan: Row) -> None:
    source = tmp_path / "old"
    receipt = run.read_json(source / "receipt.json")
    entry = _seed(tmp_path)
    assert entry == tmp_path / "cache" / cache_key(plan, PRODUCER)
    assert _seed(tmp_path) == entry
    new = tmp_path / "new"
    new.mkdir()
    assert _hit(tmp_path, plan)
    assert run.read_json(new / "plan.json") == dict(plan, output_file=str(new / "features.bin"))
    restored = run.read_json(new / "receipt.json")
    for old, alias in zip(receipt["parts"], restored["parts"], strict=True):
        path = Path(alias["path"])
        assert path.parent == new and path.samefile(old["path"])
        assert path.samefile(entry / path.name)
        assert dict(alias, path=old["path"]) == old
    assert run.read_json(source / "receipt.json") == receipt
    assert run.read_json(source / "plan.json") == plan
    with pytest.raises(FileExistsError):
        _hit(tmp_path, plan)


def test_miss_without_output_when_science_changes(tmp_path: Path, plan: Row) -> None:
    _seed(tmp_path)
    assert not _hit(tmp_path, plan, "b" * 64)
    raw = [plan["sources"][0], dict(plan["sources"][1], sha256="b" * 64)]
    for changed in (
        dict(observed_bars_v1=False),
        dict(token_units_v1=[{"id": "new"}]),
        dict(ticker_resets_v1=[{"id": "new"}]),
        dict(start_ms=1_800_000),
        dict(bar_minutes=30),
        dict(sources=raw, source_manifest_sha256=_digest(raw)),
    ):
        assert not _hit(tmp_path, dict(plan, **changed))
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("field", ["plan_sha256", "receipt_sha256"])
def test_pin_mismatch(tmp_path: Path, plan: Row, field: str) -> None:
    old = tmp_path / "old"
    with pytest.raises(ValueError, match="checksum"):
        import_features(
            tmp_path / "cache",
            old,
            PRODUCER,
            plan_sha256=run.sha256(old / "plan.json") if field != "plan_sha256" else "0" * 64,
            receipt_sha256=run.sha256(old / "receipt.json")
            if field != "receipt_sha256"
            else "0" * 64,
        )
    assert not (tmp_path / "cache").exists()


@pytest.mark.parametrize("bad", ["size", "order", "path", "hash", "symlink"])
def test_reject_invalid_input_even_with_matching_pins(tmp_path: Path, plan: Row, bad: str) -> None:
    path = tmp_path / "old" / "receipt.json"
    receipt = run.read_json(path)
    part = Path(receipt["parts"][0]["path"])
    if bad == "size":
        receipt["bytes"] += 1
    elif bad == "order":
        receipt["parts"].reverse()
    elif bad == "path":
        receipt["parts"][1] = receipt["parts"][0]
    elif bad == "hash":
        part.write_bytes(b"X" * part.stat().st_size)
    else:
        target = tmp_path / "outside"
        part.rename(target)
        part.symlink_to(target)
    run.write_json(path, receipt)
    with pytest.raises(ValueError):
        _seed(tmp_path)
    assert not (tmp_path / "cache").exists()


@pytest.mark.parametrize("file", ["plan.json", "receipt.json", "features.bin", "raw"])
def test_corruption_never_installs_partial_output(tmp_path: Path, plan: Row, file: str) -> None:
    entry = _seed(tmp_path)
    path = tmp_path / "bars-1.bin" if file == "raw" else entry / file
    path.write_bytes(b"X" * path.stat().st_size)
    with pytest.raises(ValueError):
        _hit(tmp_path, plan)
    assert not (tmp_path / "new").exists()


def test_interrupted_link_keeps_originals_and_retries_cleanly(
    tmp_path: Path, plan: Row, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _seed(tmp_path)
    link = os.link

    def interrupted(src: Path, dst: Path, *, follow_symlinks: bool) -> None:
        if src.name.endswith("part-1"):
            raise OSError("link failed")
        link(src, dst, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", interrupted)
        with pytest.raises(OSError, match="link failed"):
            _hit(tmp_path, plan)
    assert not (tmp_path / "new").exists()
    assert (entry / "features.bin").stat().st_nlink == 2
    assert _hit(tmp_path, plan)


def test_untrusted_cache_alias(tmp_path: Path, plan: Row) -> None:
    entry = _seed(tmp_path)
    moved = tmp_path / "outside"
    entry.rename(moved)
    entry.symlink_to(moved, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe"):
        _hit(tmp_path, plan)
    assert not (tmp_path / "new").exists()


def test_funding_preparation_reuses_one_verified_set(
    plan: Row, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import venue_funding_inputs as funding

    first = tmp_path / "old"
    target = tmp_path / "new"
    key = "observed"
    cache = tmp_path / "cache"
    imported = import_features(
        cache,
        first,
        PRODUCER,
        plan_sha256=run.sha256(first / "plan.json"),
        receipt_sha256=run.sha256(first / "receipt.json"),
    )
    folder = target / "features" / key
    monkeypatch.setattr(funding, "FEATURE_CACHE", cache)
    monkeypatch.setattr(
        funding, "feature_plan", lambda *args: dict(plan, output_file=str(folder / "features.bin"))
    )
    monkeypatch.setattr(
        subprocess, "check_output", lambda *args, **kw: pytest.fail("unnecessary build")
    )
    inputs = dict(sources=[plan["sources"][0]])
    funding._prepare_one(target, key, inputs, PRODUCER)
    assert (folder / "features.bin").samefile(imported / "features.bin")
    (folder / "receipt.json").unlink()
    with pytest.raises(ValueError, match="incomplete selection"):
        funding._prepare_one(target, key, inputs, PRODUCER)
    assert (folder / "features.bin").read_bytes() == (first / "features-314.bin").read_bytes()
