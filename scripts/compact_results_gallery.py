"""Stage and optionally select a verified subset of GRID results. Keep prior data intact."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import tempfile
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from fractions import Fraction
from functools import partial
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import results_daily as daily
from scripts.build_results_gallery import finish
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, METRICS, RP_30D_FIELDS, verified
from scripts.results_gallery import Gallery, Writer, uid
from scripts.results_viewer_jobs import DetailCatalog

Row = dict[str, Any]


def publication_scope(pointer: Path, document: Path) -> Row:
    """Identify one study's viewer files and the exact roster to pass to stage()."""
    gallery = Gallery(pointer)
    doc = str(document.resolve(strict=True))
    with closing(gallery.connect()) as db:
        rows = db.execute(
            "SELECT doc, sha, count(*) FROM sources JOIN cases USING(study) GROUP BY doc, sha"
        ).fetchall()
    matches = [(sha, count) for path, sha, count in rows if path == doc]
    require(len(matches) == 1, "expected one published result document")
    digest, count = matches[0]
    verified(Path(doc), digest)
    require(sum(sha == digest for _, sha, _ in rows) == 1, "shared publication digest")
    base = pointer.parent.parent
    days = base / "daily"
    tokens = daily.editions(days)
    owned = []
    for token in tokens:
        pack = days / token
        parents = run.read_json(verified(pack / "manifest.json", token))["parents"]
        if digest in parents:
            require(set(parents) == {digest} and not pack.is_symlink(), "shared daily packet")
            owned.append(str(pack))
    minutes = base / "minutes" / digest
    require(not minutes.is_symlink(), "symlinked minute packet")
    require(
        daily.editions(days) == tokens
        and run.read_json(pointer)["edition"] == gallery.directory.name,
        "publication changed during inspection",
    )
    return dict(
        document=doc,
        results_sha256=digest,
        cases=count,
        edition=gallery.directory.name,
        daily=owned,
        minutes=str(minutes) if minutes.is_dir() else None,
        retained={p: n for p, _, n in rows if p != doc},
    )


def _copy_frames(old: Gallery, db: sqlite3.Connection, out: Writer, keep: set[int]) -> None:
    """Keep IDs inside nested cards valid. Only physical offsets change."""
    with ExitStack() as stack:
        handles = [stack.enter_context(part.open("rb")) for part in old.parts]
        for key, sha, off, size in db.execute("SELECT * FROM blobs ORDER BY off"):
            if key not in keep:
                continue
            part = bisect_right(old.starts, off) - 1
            require(part >= 0 and size > 0, "invalid retained chart offset")
            handle = handles[part]
            handle.seek(off - old.starts[part])
            frame = handle.read(size)
            require(len(frame) == size, "truncated retained chart")
            out.db.execute("INSERT INTO blobs VALUES(?,?,?,?)", (key, sha, out.out.tell(), size))
            out.out.write(frame)
            keep.remove(key)
        require(not keep, "missing retained chart")


def _catalog(old: Gallery, target: Path, retained: dict[str, int]) -> Gallery:
    stage = target.parent / "pack"
    stage.mkdir()
    frames: set[int] = set()
    counts: Counter[str] = Counter()
    with closing(old.connect()) as db, closing(Writer(stage)) as out:
        for source in db.execute("SELECT * FROM sources ORDER BY rowid"):
            doc = source["doc"]
            if doc not in retained:
                continue
            verified(Path(doc), source["sha"])
            require(not source["info"], "unexpected extra study payload")
            out.db.execute("INSERT INTO sources VALUES(?,?,?,?)", tuple(source))
            for r in db.execute(
                "SELECT * FROM cases WHERE study=? ORDER BY rowid", (source["study"],)
            ):
                require(
                    r["uid"] == uid(r["study"], r["scenario"], r["cid"]) and r["tp"] is not None,
                    "invalid retained record identity or missing TP",
                )
                marks = ",".join("?" for _ in r)
                out.db.execute(f"INSERT INTO cases VALUES({marks})", tuple(r))
                counts[doc] += 1
                frames.update((r["card"], r["tp"]))
                card = old.blob(db, r["card"])
                if card.get("spent_events") is not None:
                    frames.add(card["spent_events"])
                for scope in card["scopes"].values():
                    for k in ("curve", "money_curve", "observed_equity", "observed_equity_money"):
                        if scope.get(k) is not None:
                            frames.add(scope[k])
        require(counts == retained, f"retained study counts differ: {counts}")
        _copy_frames(old, db, out, frames)
    # Recompute sort ranks, re-read every compressed frame and validate all references.
    finish(stage, None, target)
    return Gallery(target / "current.json")


def _scope(cat: DetailCatalog, key: str, summary: Row, stats: Row) -> int:
    for k in ("spent_max", "rp", "minutes", *RP_30D_FIELDS):
        if k in ("spent_max", "rp") or (k in summary and k in stats):
            a, b = summary[k], stats[k]
            require(
                a == b or (a is not None and b is not None and Fraction(a) == Fraction(b)),
                f"daily {k} differs from retained card",
            )
    first = int(summary["start_ms"]) // DAY
    end = (summary["end_ms"] + DAY - 1) // DAY if summary["minutes"] else first
    t = first
    peak = rp = Fraction()
    for block in cat.rows("days", key):
        require(bool(block["data"]), "empty daily block")
        for stamp, bars in block["data"]:
            require(stamp == t * DAY and len(bars) == len(METRICS), "daily calendar differs")
            peak = max(peak, Fraction(bars[METRICS.index("spent")][1]))
            t += 1
        rp = Fraction(block["data"][-1][1][METRICS.index("rp")][3])
    require(
        t == end and peak == Fraction(stats["spent_max"]) and rp == Fraction(stats["rp"]),
        "incomplete daily calendar or different RP/spent",
    )
    return t - first


def _check_pack(g: Gallery, folder: Path) -> list[str]:
    """Reject mixed packs, stale bindings and any unreachable day or signal frames."""
    doc = run.read_json(verified(folder / "manifest.json", folder.name))
    for name, sha in doc["files"].items():
        verified(folder / name, sha)
    with closing(DetailCatalog(folder)) as cat, closing(g.connect()) as db:
        require(
            cat.metadata("complete")
            and cat.metadata("identity") == doc["identity"]
            and cat.metadata("committed_bytes") == (folder / "details.bin").stat().st_size
            and cat.connection.execute("PRAGMA quick_check").fetchone() == ("ok",),
            "incomplete daily packet",
        )
        keys = [
            r[0] for r in cat.connection.execute("SELECT scope FROM records WHERE kind='binding'")
        ]
        parents = set()
        expected = set()
        count = 0
        for k in keys:
            row = db.execute(
                "SELECT c.*,s.sha FROM cases c JOIN sources s USING(study) WHERE c.uid=?", (k,)
            ).fetchone()
            require(row is not None, "mixed daily packet has an unselected configuration")
            card = g.blob(db, row["card"])
            (binding,) = cat.rows("binding", k)
            (tp,) = cat.rows("tp", k)
            require(
                binding["uid"] == k
                and binding["scenario"] == row["scenario"]
                and binding["source"] == row["sha"]
                and binding["trade_hash"] == card["trade_hash"]
                and binding["scopes"].keys() == card["scopes"].keys()
                and {a: tp[a] for a in ("months", "global_tp", "venues")} == g.blob(db, row["tp"]),
                "daily binding or TP differs from retained card",
            )
            parents.add(row["sha"])
            expected.update([("binding", k, 0), ("tp", k, 0)])
            for scope, summary in binding["scopes"].items():
                key = k + "/" + scope
                stats = card["scopes"][scope]["stats"]
                n = _scope(cat, key, summary, stats)
                count += n
                first = summary["start_ms"] // DAY
                # A compact catalog must not rely on the separate legacy RP archive.
                if stats.get("profit_closed") is not None:
                    profit = next(cat.rows("profit", key), None)
                    if profit is None:
                        raise ValueError("missing embedded daily profit")
                    daily.checked_profit(
                        profit,
                        row["sha"],
                        card["trade_hash"],
                        first,
                        first + n,
                        stats["profit_closed"],
                    )
                    expected.add(("profit", key, 0))
                if n:
                    blocks = range(
                        first // daily.BLOCK_DAYS, (first + n - 1) // daily.BLOCK_DAYS + 1
                    )
                    expected.update(("days", key, i) for i in blocks)
        require(
            count == doc["records"]
            and parents == set(doc["parents"])
            and expected == set(cat.connection.execute("SELECT kind,scope,ordinal FROM records")),
            "mixed or incomplete daily packet",
        )
        return keys


def _daily(source: Path, target: Path, g: Gallery) -> list[str]:
    target.mkdir()
    with closing(g.connect()) as db:
        parents = {r[0] for r in db.execute("SELECT sha FROM sources")}
        required = {r[0] for r in db.execute("SELECT uid FROM cases")}
    tokens = []
    for token in daily.editions(source):
        folder = source / token
        doc = run.read_json(verified(folder / "manifest.json", token))
        if parents.isdisjoint(doc["parents"]):
            continue
        require(
            parents.issuperset(doc["parents"])
            and doc["schema"] == daily.SCHEMA
            and doc["metrics"] == list(METRICS)
            and doc["identity"]["tp_starts"]
            and set(doc["files"]) == {"details.sqlite", "details.bin"},
            "mixed or invalid daily packet",
        )
        dest = target / token
        dest.mkdir()
        for name in ("manifest.json", *doc["files"]):
            require(not (folder / name).is_symlink(), "symlinked daily file")
            os.link(folder / name, dest / name)
        tokens.append(token)
    require(bool(tokens), "missing daily packets")
    with ProcessPoolExecutor(max_workers=min(4, len(tokens))) as pool:
        for keys in pool.map(partial(_check_pack, g), (target / token for token in tokens)):
            for k in keys:
                require(k in required, "duplicate daily binding")
                required.remove(k)
    require(not required, "missing daily bindings")
    run.write_json(target / "current.json", dict(schema=daily.SCHEMA, packs=tokens))
    return tokens


def stage(pointer: Path, work: Path, retained: dict[str, int]) -> tuple[Path, list[str]]:
    """Build a separate catalog and daily index in a fresh directory on the same filesystem."""
    require(
        bool(retained) and all(Path(p).is_absolute() and n > 0 for p, n in retained.items()),
        "expected absolute publication paths and positive case counts",
    )
    work.mkdir(parents=True, exist_ok=True)
    require(not any(work.iterdir()), "staging directory is not empty")
    old = Gallery(pointer)
    days = pointer.parent.parent / "daily"
    initial = daily.editions(days)
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        folder = Path(tmp)
        g = _catalog(old, folder / "catalog", retained)
        tokens = _daily(days, folder / "daily", g)
        with closing(g.connect()) as db:
            for path, sha in db.execute("SELECT doc, sha FROM sources"):
                verified(Path(path), sha)
        require(
            run.read_json(pointer)["edition"] == old.directory.name
            and daily.editions(days) == initial,
            "active publication changed during compaction",
        )
        for name in ("daily", "catalog"):
            (folder / name).rename(work / name)
        run.write_json(
            work / "previous.json",
            dict(
                edition=old.directory.name, packs=initial, target=g.directory.name, selected=tokens
            ),
        )
    return work / "catalog/current.json", tokens


@contextmanager
def select_preview(pointer: Path, work: Path) -> Iterator[Gallery]:
    """Select a staged subset under both publication locks; restore on failed validation.

    The old daily index is a superset. Install the reduced catalog first so even
    an interruption between the two pointer changes leaves every card readable.
    Rollback uses the opposite order. Cleanup of retired files is a separate step.
    """
    days = pointer.parent.parent / "daily"
    index = days / "current.json"
    previous = run.read_json(work / "previous.json")
    with (
        (pointer.parent / ".extend.lock").open("a") as catalog,
        (days / ".writer").open("a") as data,
    ):
        for handle in (catalog, data):
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        old = Gallery(pointer)
        initial = daily.editions(days)
        preview = Gallery(work / "catalog/current.json")
        tokens = daily.editions(work / "daily")
        require(
            previous
            == dict(
                edition=old.directory.name,
                packs=initial,
                target=preview.directory.name,
                selected=tokens,
            ),
            "active publication changed after staging",
        )
        require(bool(tokens) and set(tokens) <= set(initial), "daily packs are not a subset")
        for token in tokens:
            path = days / token
            doc = run.read_json(verified(path / "manifest.json", token))
            for name, sha in doc["files"].items():
                verified(path / name, sha)
        with closing(preview.connect()) as db:
            for path, sha in db.execute("SELECT doc, sha FROM sources"):
                verified(Path(path), sha)
        target = pointer.parent / preview.directory.name
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=pointer.parent) as tmp:
                staged = Path(tmp) / "edition"
                staged.mkdir()
                for filename in ("manifest.json", *preview.manifest["files"]):
                    os.link(preview.directory / filename, staged / filename)
                staged.chmod(0o755)
                staged.rename(target)
        Gallery(pointer, edition=target.name)
        before = run.read_json(index)
        mode = os.umask(0o022)
        try:
            run.write_json(pointer, {"edition": preview.directory.name})
            run.write_json(index, dict(schema=daily.SCHEMA, packs=tokens))
            selected = Gallery(pointer)
            require(
                selected.manifest == preview.manifest and daily.editions(days) == tokens,
                "incomplete publication switch",
            )
            yield selected
        except BaseException:
            run.write_json(index, before)
            run.write_json(pointer, {"edition": old.directory.name})
            raise
        finally:
            os.umask(mode)


if __name__ == "__main__":
    import argparse
    import json

    from scripts.results_gallery import DEFAULT

    parser = argparse.ArgumentParser(
        description="Inspect a study's publication without changing it"
    )
    parser.add_argument("study", type=Path)
    args = parser.parse_args()
    print(json.dumps(publication_scope(DEFAULT, args.study / "results.json"), indent=2))
