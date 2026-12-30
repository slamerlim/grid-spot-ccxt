"""Check the two independent calendars and exact cost of a symbol transfer."""

from collections import Counter, defaultdict
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.delist_audit import RenameAudit, Restrictions, _calendar
from scripts.rename_calendar import bind
from scripts.research_sweep_matrix import _digest

A, B = "gate:A/USDT", "gate:B/USDT"
T = 600_000
Row = dict[str, Any]


def inputs(*, absent: bool = False) -> tuple[Row, Row]:
    sources = [dict(id=A, venue="gate", sha256="a" * 64, first_ms=60_000)]
    if not absent:
        sources.append(dict(id=B, venue="gate", sha256="b" * 64, first_ms=T + 180_000))
    notice = dict(
        id=A,
        sha256="a" * 64,
        block_ms=T - 60_000,
        stop_ms=T,
        resume_ms=T + 240_000,
        evidence_sha256="f" * 64,
    )
    stops = dict(mode="block_all", events=[notice], calendar_sha256="c" * 64)
    row = dict(
        id=A,
        to_id=B,
        ratio="1:1",
        published_ms=T - 120_000,
        actionable_stop_ms=T,
        stop_ms=T,
        reuse_ms=T + 240_000,
        resume_ms=T + 60_000,
        resume_notice_ms=T + 30_000,
        evidence_sha256="d" * 64,
    )
    d, r = bind(sources, stops, dict(ratio="1:1", events=[row]))
    assert d["events"][0]["block_ms"] == T and notice["block_ms"] == T - 60_000
    assert d["events"][0]["resume_ms"] == T + 240_000
    assert r["events"][0]["resume_ms"] == T + 60_000
    assert r["events"][0]["to_sha256"] == ("" if absent else "b" * 64)
    plan = dict(
        start_ms=T - 300_000, end_ms=T + 300_000, sources=sources, delistings_v1=d, renames_v1=r
    )
    summary = dict(
        delistings_v1=dict(
            count=1, mode="block_all", sha256=_digest(d), calendar_sha256=d["calendar_sha256"]
        ),
        renames_v1=dict(count=1, sha256=_digest(r), calendar_sha256=r["calendar_sha256"]),
    )
    return plan, summary


def book_for(plan: Row, summary: Row) -> SimpleNamespace:
    book = SimpleNamespace(
        cid="test",
        qty=defaultdict(int, {A: 11}),
        basis=defaultdict(int, {A: 101}),
        dust={},
        count=Counter(),
        layers=defaultdict(list, {A: [(5, 50), (6, 51)]}),
        prev=T - 120_000,
        meta=SimpleNamespace(start=plan["start_ms"], end=plan["end_ms"], halts={}, sequence=[]),
        audit=Restrictions(_calendar(plan, summary), None),
        terms=None,
    )
    book.advance = lambda t: book.audit.advance(book, t)
    return book


def event(action: str) -> Row:
    return dict(
        kind="rename_v1",
        config_id="test",
        source_id=A,
        target_id=B,
        action=action,
        entry_ms=T - 120_000,
        quantity="11",
        spent="101",
        timestamp_ms=T if action == "halt" else T + 180_000,
    )


@pytest.mark.parametrize("absent", [True, False])
def test_ledger_calendar_and_restrictions(absent: bool) -> None:
    plan, summary = inputs(absent=absent)
    audit = RenameAudit(plan, summary)
    book = book_for(plan, summary)
    halt, transfer = event("halt"), event("transfer")
    audit.feed(book, halt, int)
    assert book.audit.frozen == {A: 101}
    if absent:
        with pytest.raises(ValueError, match="destination"):
            audit.feed(book, transfer, int)
        audit.finish(book, dict(renames_v1=[halt]))
        assert book.qty[A] == 11
    else:
        with pytest.raises(ValueError, match="missing rename transfer"):
            audit.finish(book, dict(renames_v1=[halt]))
        audit.feed(book, transfer, int)
        audit.finish(book, dict(renames_v1=[halt, transfer]))
        assert not book.audit.frozen and not book.layers[A]
        assert book.layers[B] == [(5, 50), (6, 51)] and book.basis[B] == 101 and book.qty[B] == 11
        with pytest.raises(ValueError, match="inventory"):
            audit.feed(book, transfer, int)


def test_ledger_rejects_early_or_altered_transfers() -> None:
    plan, summary = inputs()
    audit = RenameAudit(plan, summary)
    book = book_for(plan, summary)
    audit.feed(book, event("halt"), int)
    for tamper in (
        dict(quantity="12"),
        dict(timestamp_ms=T + 60_000),
        dict(spent="102"),
        dict(entry_ms=T - 60_000),
    ):
        with pytest.raises(ValueError):
            audit.feed(book, {**event("transfer"), **tamper}, int)
    summary["renames_v1"]["count"] = 0
    with pytest.raises(ValueError, match="receipt"):
        RenameAudit(plan, summary)
