"""Offline regression tests for the automatic Streamlit handoff."""

from __future__ import annotations

import json
import os
import shutil
import sys
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from scripts import auto_publish_gallery, delist_gallery, results_daily, run_delist_study
from scripts import publish_stability_gallery as publisher
from scripts import research_sweep as run
from scripts.build_results_gallery import finish, import_case
from scripts.delist_storage import FINANCIAL, RESERVE
from scripts.results_gallery import Gallery, Writer, counterpart
from tests.research.test_delist_report import _panel
from tests.research.test_results_gallery import sample


def test_mr_daily_concurrency_tracks_unpacked_size_and_disk_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipts = {f"packet-{n}": "checksum" for n in range(8)}
    meta = dict(receipts=receipts, rows={k: [{"mr_archive_records": 1}] for k in receipts})
    for name in receipts:
        run.write_json(
            tmp_path / "runs" / name / "packed/manifest.json",
            {"files": {k: {"bytes": 480 * 2**20} for k in FINANCIAL}},
        )
    space = Mock()
    monkeypatch.setattr(shutil, "disk_usage", lambda _: space)
    for gib, count in [(0, 1), (2, 2), (8, 8), (30, 8)]:
        space.free = RESERVE + gib * 2**30
        assert delist_gallery._daily_workers(tmp_path, meta) == count


def test_minute_daily_jobs_budget_simultaneous_restores_and_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mib = 2**20
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    work = tmp_path / "charts"
    sizes = {"tiny": 100, "large": 900, "medium": 500}
    for name, size in sizes.items():
        run.write_json(
            tmp_path / "runs" / name / "packed/manifest.json",
            {"files": {k: {"bytes": size * mib // 2} for k in FINANCIAL}},
        )
    # Include 32 MiB per extracted plan, account for chart output sharing the
    # test filesystem, and keep the existing 32 GiB headroom on each volume.
    charts = len(sizes) * 64 * mib
    disk = Mock(free=RESERVE + charts)
    memory = Mock(free=RESERVE + charts + (900 + 500 + 2 * 32) * mib)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: memory if p == scratch else disk)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(32)))
    monkeypatch.setattr(delist_gallery, "available_ram", lambda: RESERVE + 4096 * mib)

    def jobs() -> tuple[int, list[str]]:
        return delist_gallery._minute_jobs(tmp_path, work, list(sizes), scratch)

    assert jobs() == (2, ["large", "medium", "tiny"])
    memory.free += (100 + 32) * mib
    assert jobs()[0] == 3
    monkeypatch.setattr(delist_gallery, "available_ram", lambda: RESERVE + charts + 1500 * mib)
    assert jobs()[0] == 1
    memory.free = RESERVE + charts + 931 * mib
    with pytest.raises(ValueError, match="insufficient memory"):
        jobs()
    disk.free -= 1
    with pytest.raises(ValueError, match="output space"):
        jobs()


def test_minute_daily_cached_pack_still_requires_integrity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "charts"
    run.write_json(
        work / "cached/current.json", dict(schema=results_daily.SCHEMA, packs=["a" * 64])
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda _: Mock(free=0))
    assert delist_gallery._minute_jobs(tmp_path, work, ["cached"], tmp_path) == (1, ["cached"])
    with pytest.raises((ValueError, FileNotFoundError)):
        delist_gallery._build(tmp_path, work, "cached", "study", [], "receipt", tmp_path)


def test_last_quote_requires_matching_plan_frame_and_study() -> None:
    from scripts.leader_execution_audit import check_execution_settings

    plan = dict(single_daily_v1=True, grid_buy_policy_v2="skip", selection_review_minutes=60)
    cfg = dict(
        id="full-P12-g3-last",
        step_pct="5",
        tp_pct="8",
        exchange_tp_pct="5",
        global_tp_pct="3.0",
        grid_depth_pct="60",
        prepost_full_grid_v1=True,
        independent_minute_tp_cycles_v1=True,
        tp_freshness_v1="last_known",
        portfolio_selection_v1={"top_k": 40},
    )
    frame = dict(cfg, **plan)
    frame.update(resting_grid_buys_v1=184, portfolio_selection={"top_k": 40}, global_tp_pct="3/1")
    check_execution_settings(cfg, frame, plan, freshness="last_known")
    with pytest.raises(ValueError, match="unexpected grid"):
        check_execution_settings(cfg, frame, plan)
    for changes in (dict(tp_freshness_v1="portfolio"), dict(global_tp_pct="4/1")):
        with pytest.raises(ValueError, match="unexpected grid"):
            check_execution_settings(cfg, {**frame, **changes}, plan, freshness="last_known")


def test_distinct_modes_pair_only_with_their_own_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _panel("P12")
    run.write_json(tmp_path / "study.json", {"schema": delist_gallery.SCHEMA})
    for r in rows:
        r.update(config_id="full-P12", packet=r["period"] + "-" + r["mode"], monthly_rp_pct=10)
        run.write_json(tmp_path / "runs" / r["packet"] / "verified.json", {})
    run.write_json(tmp_path / "results.json", rows)
    packets = dict.fromkeys(r["packet"] for r in rows)
    monkeypatch.setattr(delist_gallery, "publication_packets", lambda *_: packets)
    *_, study, cases = delist_gallery.read(tmp_path)
    assert len(cases) == 12
    for case in cases.values():
        key = counterpart(
            dict(
                study=study["gallery_title"],
                cid=case["id"],
                scenario=case["scenario"],
                price_order=case["order"],
            )
        )
        assert key and cases[key]["mode"] == case["mode"]
        assert cases[key]["order"] != case["order"]
        assert cases[key]["months"] == case["months"]
    rows[0]["monthly_rp_pct"] = 11
    run.write_json(tmp_path / "results.json", rows)
    with pytest.raises(ValueError, match="invalid daily ranking"):
        delist_gallery.read(tmp_path)


def test_delist_publishes_at_completion_and_retry_skips_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "delist-study"
    root.mkdir()
    monkeypatch.setattr(run_delist_study, "PARENT", tmp_path / "parent")
    monkeypatch.setattr(sys, "argv", ["study", str(root)])
    replay = Mock(side_effect=lambda p: run.write_json(p / "status.json", {"status": "COMPLETE"}))
    monkeypatch.setattr(run_delist_study, "study", replay)
    publish = Mock(side_effect=[ValueError("inconsistent final report"), "checked"])
    monkeypatch.setattr(auto_publish_gallery, "publish", publish)
    with pytest.raises(ValueError, match="inconsistent final report"):
        run_delist_study.main()
    assert run.read_json(root / "publication/status.json")["status"] == "FAILED"
    assert run.read_json(root / "status.json")["status"] == "COMPLETE"
    run_delist_study.main()
    replay.assert_called_once_with(root)
    assert publish.call_count == 2
    assert run.read_json(root / "publication/status.json")["edition"] == "checked"


def _edition(folder: Path, title: str) -> Path:
    stage = folder / "stage"
    stage.mkdir(parents=True)
    summary, months, binding = sample()
    source = folder / "results.json"
    run.write_json(source, {"study": title})
    with closing(Writer(stage)) as writer:
        writer.source(title, source)
        import_case(writer, title, "s/ohlc", summary, months, binding, {})
    return finish(stage, None, folder)


def test_watcher_repairs_missing_markets_only_for_active_studies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import equity_gallery, market_overview

    root = tmp_path / "active"
    edition = _edition(root, "visible").name
    pointer = root / "current.json"
    digest = run.sha256(root / "results.json")
    for study in (root, tmp_path / "retired"):
        run.write_json(study / "study.json", dict(schema=equity_gallery.MR))
        run.write_json(study / "results.json", dict(study="visible"))
        run.write_json(study / "status.json", dict(status="COMPLETE", results_sha256=digest))
        run.write_json(study / "publication/status.json", dict(status="PUBLISHED", edition=edition))
    publish = Mock(return_value=edition)
    monkeypatch.setattr(auto_publish_gallery, "publish", publish)
    assert auto_publish_gallery.publish_pending(tmp_path, pointer=pointer) == 0
    publish.assert_called_once_with(root, commit=True, pointer=pointer)
    folder = market_overview.directory(root, digest, viewer=tmp_path)
    folder.mkdir(parents=True)
    (folder / market_overview.INDEX).touch()
    assert auto_publish_gallery.publish_pending(tmp_path, pointer=pointer) == 0
    assert publish.call_count == 1


@pytest.mark.parametrize("already_current", [False, True])
@pytest.mark.parametrize("minute", [False, True])
def test_market_publication_before_activation_and_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, already_current: bool, minute: bool
) -> None:
    from scripts import asset_minutes, equity_gallery, market_overview, minute_series

    catalog = tmp_path / "catalog"
    original = _edition(catalog, "old")
    pointer = catalog / "current.json"
    source = catalog / "results.json"
    digest = run.sha256(source)
    title = "old" if already_current else "new"
    study = dict(schema=equity_gallery.MR, minute_balances_v1=minute, gallery_title=title)
    meta: dict[str, Any] = dict(minute_balances_v1=minute)
    monkeypatch.setattr(publisher, "_read", lambda _: (source, digest, meta, study, {}))
    monkeypatch.setattr(publisher, "_verify_cards", Mock())
    monkeypatch.setattr(delist_gallery, "check_bindings", Mock())
    events: list[str] = []

    def collect(*args: Any) -> list[Path]:
        assert args[-2]["collect_assets"] is True
        events.append("daily")
        return []

    def tables(root: Path, *, viewer: Path) -> None:
        assert root == viewer == tmp_path
        events.append("markets")
        if events.count("markets") == 1:
            raise ValueError("interrupted market handoff")

    monkeypatch.setattr(publisher, "_append", collect)
    monkeypatch.setattr(publisher, "_activate", lambda *args: events.append("activate"))
    monkeypatch.setattr(minute_series, "publish_minutes", lambda *args: events.append("minutes"))
    monkeypatch.setattr(asset_minutes, "publish_assets", lambda *args: events.append("assets"))
    monkeypatch.setattr(market_overview, "publish", tables)
    with pytest.raises(ValueError, match="interrupted market handoff"):
        publisher.publish(tmp_path, commit=True, pointer=pointer)
    assert Gallery(pointer).directory == original
    sequence = ["minutes"] if minute else []
    if not already_current:
        sequence.append("daily")
    if minute:
        sequence.append("assets")
    sequence.append("markets")
    assert events == sequence
    publisher.publish(tmp_path, commit=True, pointer=pointer)
    assert events == sequence * 2 + ([] if already_current else ["activate"])


def test_pointer_commit_rolls_back_and_retry_is_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gallery, daily = tmp_path / "catalog", tmp_path / "daily"
    pointer = gallery / "current.json"
    old = _edition(gallery, "old")
    new = _edition(gallery / "next", "new")
    initial = dict(schema=results_daily.SCHEMA, packs=["a" * 64])
    run.write_json(daily / "current.json", initial)
    stage = gallery / "temp"
    stage.mkdir()
    run.write_json(stage / "manifest.json", {"files": {}})
    pack = stage.with_name(run.sha256(stage / "manifest.json"))
    stage.rename(pack)
    write = run.write_json

    def fail(path: Path, data: Any) -> None:
        if path == pointer and data["edition"] == new.name:
            raise OSError("failed to select catalog")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(run, "write_json", fail)
        with pytest.raises(OSError, match="failed to select"):
            publisher._activate(pointer, old.name, new, [pack])
    assert Gallery(pointer).directory == old
    assert json.loads((daily / "current.json").read_bytes()) == initial
    mask = os.umask(0o077)
    try:
        publisher._activate(pointer, old.name, new, [pack])
    finally:
        os.umask(mask)
    assert Gallery(pointer).directory.name == new.name
    assert results_daily.editions(daily) == [*initial["packs"], pack.name]
    assert all(p.stat().st_mode & 0o004 for p in (pointer, daily / "current.json"))
    with pytest.raises(ValueError, match="changed during staging"):
        publisher._activate(pointer, old.name, new, [pack])
    assert Gallery(pointer).directory.name == new.name


def test_new_mr_run_with_same_title_rekeys_daily_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import equity_gallery
    from scripts.results_gallery import uid

    catalog = tmp_path / "catalog"
    original = _edition(catalog, "shared title")
    source = tmp_path / "results.json"
    run.write_json(source, {"study": "new"})
    digest = run.sha256(source)
    study = dict(schema=equity_gallery.MR, gallery_title="shared title")
    row = dict(id="example", scenario="example/ohlc", uid="old")
    meta = {"rows": {"packet": [row]}}
    monkeypatch.setattr(publisher, "_read", lambda _: (source, digest, meta, study, {"old": row}))

    def check(*args: Any) -> list[Path]:
        title = args[3]
        assert title.startswith("shared title · ")
        assert row["uid"] == uid(title, row["scenario"], row["id"])
        assert args[-2]["rows"]["packet"][0]["uid"] == row["uid"]
        raise RuntimeError("binding checked")

    monkeypatch.setattr(publisher, "_append", check)
    with pytest.raises(RuntimeError, match="binding checked"):
        publisher.publish(tmp_path, commit=True, pointer=catalog / "current.json")
    assert Gallery(catalog / "current.json").directory == original
