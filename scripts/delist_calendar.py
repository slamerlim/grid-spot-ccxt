"""Compile reviewed spot notices against immutable source identities, entirely offline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scripts.research_accounting_output import require
from scripts.research_sweep import sha256
from scripts.research_sweep_matrix import _digest

MINUTE = 60_000
START = 1730419200000
END = 1793491200000
MODES = ("stop_only", "block_all", "block_entries")
HOSTS = {
    "gate": "www.gate.com",
    "bingx": "bingx.com",
    "kucoin": "www.kucoin.com",
    "htx": "www.htx.com",
    "xt": "xtsupport.zendesk.com",
    "okx": "www.okx.com",
    "bitfinex": "www.bitfinex.com",
}
Row = dict[str, Any]


def block_minute(published: int | None, stop: int) -> int:
    """A minute-only timestamp never gives advance knowledge inside that minute."""
    require(type(stop) is int and stop > 0 and stop % MINUTE == 0, "invalid trading stop")
    if published is None:
        return stop
    require(type(published) is int and 0 < published <= stop, "invalid publication")
    return min(stop, (published // MINUTE + 1) * MINUTE)


def compile_calendar(directory: Path, archive: Path, inputs: list[Row]) -> dict[str, Any]:
    """Evidence and archive hashes, not candle gaps, admit an event."""
    with archive.open() as stream:
        raw = [row for row in map(json.loads, stream) if row["quote"] == "USDT"]
    roster = {row["id"]: row for row in raw}
    active = {row["id"]: row["sha256"] for row in inputs}
    require(len(raw) == len(roster) and len(inputs) == len(active), "duplicate archive identity")
    require(
        active == {r["id"]: r["sha256"] for r in raw if r["in_plan"]},
        "source roster or hash changed",
    )
    events: list[Row] = []
    coverage: dict[str, Row] = {}
    for venue, host in HOSTS.items():
        folder = directory / venue
        notices = json.loads((folder / "events.json").read_bytes())
        files = {
            p.stem: p for name in ("snapshots", "evidence") for p in (folder / name).glob("*.*")
        }
        seen = set()
        ids = {r["id"] for r in raw if r["venue"] == venue}
        for row in notices:
            key = row["id"]
            require(key in ids and key.startswith(venue + ":") and key.endswith("/USDT"), key)
            link = urlsplit(row["url"])
            require(
                link.scheme == "https" and link.netloc == host and bool(link.path), "notice URL"
            )
            digest = row["evidence_sha256"]
            if digest not in seen:
                require(
                    digest in files and sha256(files[digest]) == digest, "notice evidence changed"
                )
                seen.add(digest)
            stop, resume = row["stop_ms"], row["resume_ms"]
            block = block_minute(row["published_ms"], stop)
            require(
                type(resume) is int
                and resume % MINUTE == 0
                and (resume == 0 or resume >= stop and resume > block),
                "invalid relisting",
            )
            require(block < END and (not resume or resume > START), "outside research window")
            events.append(dict(row, sha256=roster[key]["sha256"], block_ms=block))
        markets = {r["id"] for r in notices}
        early = {k for k in ids if START <= roster[k]["last_ms"] < END - MINUTE}
        coverage[venue] = dict(
            archive=len(ids),
            in_plan=len(ids & active.keys()),
            notices=len(seen),
            events=len(notices),
            admitted_events=sum(r["id"] in active for r in notices),
            admitted_markets=len(markets & active.keys()),
            early_in_plan=len(early & active.keys()),
            early_without_matching_notice=sorted((early - markets) & active.keys()),
            unknown_publication=sum(r["published_ms"] is None for r in notices),
        )
    events.sort(key=lambda r: (r["block_ms"], r["id"], r["stop_ms"]))
    until: dict[str, int] = {}
    for r in events:
        require(r["block_ms"] >= until.get(r["id"], 0), "overlapping listing windows")
        until[r["id"]] = r["resume_ms"] or END
    return dict(
        schema="delistings_v1",
        archive_sha256=sha256(archive),
        roster_sha256=_digest(active),
        start_ms=START,
        end_ms=END,
        coverage=coverage,
        events=events,
    )


def payload(calendar: Row, sources: list[Row], mode: str) -> Row:
    active = {r["id"]: r["sha256"] for r in sources}
    require(
        mode in MODES
        and len(active) == len(sources)
        and _digest(active) == calendar["roster_sha256"],
        "delisting admission",
    )
    fields = ("id", "sha256", "block_ms", "stop_ms", "resume_ms", "evidence_sha256")
    events = []
    for event in calendar["events"]:
        if event["id"] in active:
            require(active[event["id"]] == event["sha256"], "delisting source mismatch")
            events.append({key: event[key] for key in fields})
    return dict(mode=mode, calendar_sha256=_digest(calendar), events=events)
