"""Reproduce calendar revisions without touching datasets, prior editions or the network."""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

import pytest

from scripts import mr_inputs
from scripts import review_delistings as audit
from scripts.delist_calendar import END, MINUTE, START, Row


def xt_fact() -> Row:
    return dict(
        issuer="XT",
        notice="spot removal",
        url="https://xtsupport.zendesk.com/hc/en-us/articles/123",
        stop_utc="2026-11-04 10:00",
        displayed="2026-10-28 12:35",
        symbols=["X/USDT"],
    )


def test_later_stop_honors_publication_uncertainty_and_preserves_base() -> None:
    key = "xt:X/USDT"
    roster: dict[str, Row] = {key: dict(venue="xt", last_ms=END, sha256="2" * 64, in_plan=False)}
    rows = audit._xt(xt_fact(), "1" * 64, roster)
    row = rows[0]
    assert row["published_ms"] is None
    assert row["block_ms"] == audit._ms("2026-10-29 00:36") < END < row["stop_ms"]
    assert row["notice_upper_bound_ms"] + MINUTE == row["block_ms"]
    base = dict(
        coverage={
            "xt": dict(
                events=0,
                admitted_events=0,
                admitted_markets=0,
                notices=0,
                unknown_publication=0,
                early_without_matching_notice=[],
            )
        },
        events=[],
    )
    updated = audit._merge(base, rows, roster)
    assert not base["events"] and updated["events"] == rows
    assert updated["coverage"]["xt"]["admitted_events"] == 0
    with pytest.raises(ValueError, match="overlapping"):
        audit._merge(updated, rows, roster)


@pytest.mark.parametrize(
    "change",
    [
        dict(displayed="2026-10-31 15:30"),
        dict(url="https://xtsupport.zendesk.com.fake/a"),
        dict(symbols=["X/USD"]),
        dict(stop_utc="2026-10-31 02:00"),
        dict(notice="temporary suspension"),
    ],
)
def test_unreviewed_stops_rejected(change: Row) -> None:
    roster: dict[str, Row] = {"xt:X/USDT": dict(venue="xt", last_ms=END, sha256="2" * 64)}
    with pytest.raises(ValueError):
        audit._xt(xt_fact() | change, "1" * 64, roster)


def test_unknown_stop_no_backdating_or_early_reopening(tmp_path: Path) -> None:
    key, target = "gate:X/USDT", "gate:Y/USDT"
    roster: dict[str, Row] = {
        key: dict(in_plan=True),
        target: dict(in_plan=True, first_ms=audit._ms("2026-09-23 13:00")),
    }
    fact = dict(
        issuer="Gate",
        market=key,
        to=target,
        ticker_only=True,
        ratio="1:1",
        source="https://www.gate.com/announcements/article/1",
        published_utc="2026-09-16 15:43",
        spot_stop_utc=None,
        spot_stop_note="Already suspended",
        completion_notice="https://www.gate.com/announcements/article/2",
        completion_publication_utc="2026-09-22 01:32",
        reopen_utc="2026-09-23 13:00",
    )

    def compile_one(data: Row) -> Row:
        return audit._gate(data, "1" * 64, roster, tmp_path, {}, dict(events=[]))

    row = compile_one(fact)
    assert row["stop_ms"] is None and row["actionable_stop_ms"] == audit._ms("2026-09-16 15:44")
    with pytest.raises(ValueError, match="conversion"):
        compile_one(fact | dict(ratio="1:100"))
    roster[target]["first_ms"] -= MINUTE
    with pytest.raises(ValueError, match="overlapping"):
        compile_one(fact)


def test_hash_binding_and_immutable_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mr_inputs, "SHARED_INPUTS", tmp_path)
    digest = hashlib.sha256(b"{}\n").hexdigest()
    evidence = tmp_path / (digest + ".txt")
    evidence.write_bytes(b"edited")
    with pytest.raises(ValueError, match="changed"):
        audit._verified(tmp_path, digest)
    folder = tmp_path / "new"
    hashes = {"audit.json": digest}
    with pytest.raises(ValueError, match="unreviewed"):
        audit.verify_outputs(folder, {"audit.json": dict(fake=True)}, hashes, publish=True)
    assert not folder.exists()
    audit.verify_outputs(folder, {"audit.json": {}}, hashes, publish=True)
    assert (folder / "audit.json").is_symlink()
    assert (folder / "audit.json").read_bytes() == b"{}\n"
    old = tmp_path / "audit.json"
    old.write_bytes(b"previous")
    with pytest.raises(ValueError, match="already present"):
        audit.verify_outputs(tmp_path, {"audit.json": {}}, hashes, publish=True)
    assert old.read_bytes() == b"previous"


def test_candle_audit_distinguishes_window_from_archive_end(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    records = []
    for k, times in {"X": [START, END - 2 * MINUTE, END], "Y": [START], "Z": [END]}.items():
        path = tmp_path / f"{k}.bin"
        path.write_bytes(b"".join(struct.pack("<q4f", t, 1, 1, 1, 1) for t in times))
        records.append(dict(id="xt:" + k + "/USDT", file=path.name, quote="USDT"))
    archive = tmp_path / "manifest"
    archive.write_text("".join(json.dumps(r) + "\n" for r in records))
    calendar = dict(archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(), events=[])
    report = audit.audit_coverage(tmp_path, archive, calendar)
    assert report["xt"] == dict(
        in_window=2, gap_24h=1, gap_7d=1, early_without_notice=["xt:Y/USDT"]
    )
    assert not calendar["events"]
