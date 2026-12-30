"""Offline retention keeps stable record IDs and refuses unsafe shared packets."""

from __future__ import annotations

from contextlib import closing
from fractions import Fraction
from pathlib import Path

import pytest

from scripts import research_sweep as run
from scripts import results_daily as daily
from scripts.build_results_gallery import finish, stage_extension
from scripts.compact_results_gallery import publication_scope, select_preview, stage
from scripts.results_accounting import DAY, METRICS
from scripts.results_gallery import GRAPH_FIELDS, MONEY_FIELDS, Gallery, Writer, encode_curve, uid
from scripts.results_viewer_jobs import DetailCatalog


def _fixture(root: Path, fault: str = "") -> tuple[Path, Path, str, str]:
    catalog = root / "catalog"
    pointer = catalog / "current.json"
    doc = root / "current-research.json"
    stale = root / "obsolete.json"
    doc.write_text("new")
    stale.write_text("old")
    stats = dict(rp="7", spent_max="100", total_pnl="7")
    if fault in {"profit", "missing-profit", "wrong-profit"}:
        stats["profit_closed"] = "9"
    signal = {"months": [0], "global_tp": [0], "venues": {"xt": [1]}}
    for study, file in (("old", stale), ("new", doc)):
        part = root / "stage"
        part.mkdir()
        if pointer.exists():
            stage_extension(Gallery(pointer), part)
        with closing(Writer(part, append=pointer.exists())) as w:
            w.source(study, file)
            curve = w.blob(encode_curve([(0, [1.0] * len(GRAPH_FIELDS))]))
            money = w.money_curve([(0, [Fraction(7)] * len(MONEY_FIELDS))])
            scope = dict(curve=curve, money_curve=money, stats=stats)
            card = dict(scopes={"total": scope}, trade_hash=study)
            w.add(study, "sample/ohlc", "same", "day", "ohlc", 1, card, signal)
        finish(part, None, catalog)

    key = uid("new", "sample/ohlc", "same")
    summary = dict(start_ms=0, end_ms=DAY, minutes=1440, capital="250", **stats)
    digest = run.sha256(doc)
    identity = dict(tp_starts=True)
    days = root / "daily"
    d = days / "stage"
    d.mkdir(parents=True)
    with closing(DetailCatalog(d, create=True)) as cat:
        binding = dict(
            source=digest,
            uid=key,
            trade_hash="old" if fault == "trades" else "new",
            scenario="sample/ohlc",
            scopes={"total": summary},
        )
        cat.put("binding", key, 0, binding)
        cat.put("tp", key, 0, dict(signal, starts_utc={"total": [], "xt": [0]}))
        bars = [["0"] * 4 for _ in METRICS]
        bars[METRICS.index("spent")] = ["0", "100", "0", "0"]
        bars[METRICS.index("rp")] = ["0", "7", "0", "7"]
        cat.put("days", key + "/total", 0, {"data": [[DAY if fault == "gap" else 0, bars]]})
        if fault in {"profit", "wrong-profit"}:
            cat.put(
                "profit",
                key + "/total",
                0,
                dict(
                    source=digest,
                    trade_hash="new",
                    days=[[0, "8" if fault == "wrong-profit" else "9"]],
                ),
            )
        if fault == "mixed":
            cat.put("days", uid("old", "sample/ohlc", "same") + "/total", 0, {"data": []})
        cat.commit(identity, complete=True)
    manifest = dict(
        parents=[digest],
        schema=daily.SCHEMA,
        metrics=METRICS,
        identity=identity,
        records=1,
        files={f: run.sha256(d / f) for f in ("details.bin", "details.sqlite")},
    )
    run.write_json(d / "manifest.json", manifest)
    token = run.sha256(d / "manifest.json")
    d.rename(days / token)
    run.write_json(days / "current.json", dict(schema=daily.SCHEMA, packs=[token]))
    return pointer, doc, key, token


def test_study_scope_separates_published_files_without_changing_them(tmp_path: Path) -> None:
    pointer, doc, _, token = _fixture(tmp_path)
    minutes = tmp_path / "minutes" / run.sha256(doc)
    minutes.mkdir(parents=True)
    before = pointer.read_bytes()
    scope = publication_scope(pointer, doc)
    assert scope["daily"] == [str(tmp_path / "daily" / token)]
    assert scope["minutes"] == str(minutes)
    assert scope["cases"] == 1
    assert scope["retained"] == {str(tmp_path / "obsolete.json"): 1}
    assert pointer.read_bytes() == before and minutes.is_dir()
    minutes.rmdir()
    minutes.symlink_to(tmp_path / "daily", target_is_directory=True)
    with pytest.raises(ValueError, match="symlinked minute"):
        publication_scope(pointer, doc)


def test_compact_keeps_exact_graph_frames_uid_and_verified_days(tmp_path: Path) -> None:
    pointer, doc, key, token = _fixture(tmp_path)
    initial = pointer.read_bytes()
    work = tmp_path / "preview"
    scope = publication_scope(pointer, tmp_path / "obsolete.json")
    assert scope["minutes"] is None and scope["daily"] == []
    staged, tokens = stage(pointer, work, scope["retained"])
    assert pointer.read_bytes() == initial and tokens == [token]
    a, b = Gallery(pointer), Gallery(staged)
    assert a.manifest["rows"] == 2 and b.manifest["rows"] == 1
    assert len(a.parts) == 2 and len(b.parts) == 1
    assert b.manifest["frames"] == a.manifest["frames"] - 1
    with closing(a.connect()) as old, closing(b.connect()) as new:
        (item,) = new.execute("SELECT * FROM cases")
        assert item["uid"] == key
        assert (
            old.execute("SELECT card FROM cases WHERE uid=?", (key,)).fetchone()[0] == item["card"]
        )
        card = b.blob(new, item["card"])
        assert card == a.blob(old, item["card"])
        for i, sha in new.execute("SELECT id,sha FROM blobs"):
            assert old.execute("SELECT sha FROM blobs WHERE id=?", (i,)).fetchone()[0] == sha
        found = daily.read_days(
            work / "daily", key, run.sha256(doc), "new", "total", card["scopes"]["total"]["stats"]
        )
        assert found and found[1][0][1][METRICS.index("quote_total")][3] == "250"
    pack = Path("daily") / token / "details.bin"
    assert (work / pack).samefile(tmp_path / pack)

    # The next automatic append must still work with sparse blob IDs.
    extra = tmp_path / "post-compaction"
    extra.mkdir()
    stage_extension(b, extra)
    with closing(Writer(extra, append=True)) as writer:
        writer.source("future", doc)
        writer.add("future", "sample/ohlc", "another", "day", "ohlc", 1, card)
    finish(extra, None, staged.parent)
    updated = Gallery(staged)
    assert updated.manifest["rows"] == 2
    with closing(updated.connect()) as db:
        assert {r[0] for r in db.execute("SELECT uid FROM cases")} == {
            key,
            uid("future", "sample/ohlc", "another"),
        }


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("mixed", "mixed"),
        ("trades", "binding"),
        ("gap", "calendar"),
        ("counts", "counts"),
        ("damage", "checksum"),
        ("missing-profit", "missing embedded daily profit"),
        ("wrong-profit", "Дневная прибыль"),
    ],
)
def test_compact_rejects_conflicting_evidence(tmp_path: Path, fault: str, reason: str) -> None:
    pointer, doc, _, token = _fixture(tmp_path, fault)
    before = pointer.read_bytes()
    work = tmp_path / "preview"
    if fault == "damage":
        with (tmp_path / "daily" / token / "details.bin").open("ab") as f:
            f.write(b"damage")
    with pytest.raises(ValueError, match=reason):
        stage(pointer, work, {str(doc): 2 if fault == "counts" else 1})
    assert pointer.read_bytes() == before and not (work / "catalog/current.json").exists()


def test_select_preview_retains_profit_and_rolls_back_failed_switch(tmp_path: Path) -> None:
    pointer, doc, key, _ = _fixture(tmp_path, "profit")
    before = pointer.read_bytes()
    work = tmp_path / "preview"
    stage(pointer, work, {str(doc): 1})
    with pytest.raises(RuntimeError, match="rollback"), select_preview(pointer, work) as gallery:
        assert gallery.manifest["rows"] == 1
        raise RuntimeError("rollback")
    assert pointer.read_bytes() == before
    with select_preview(pointer, work) as gallery:
        assert gallery.manifest["rows"] == 1
    info = daily.read_days(
        tmp_path / "daily",
        key,
        run.sha256(doc),
        "new",
        "total",
        {"profit_closed": "9", "rp": "7", "spent_max": "100"},
    )
    assert info is not None and info[0]["daily_profit"] == [9]
    with pytest.raises(ValueError, match="after staging"), select_preview(pointer, work):
        pytest.fail("must not overwrite a newer publication")
