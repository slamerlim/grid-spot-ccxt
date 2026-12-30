"""Admission must depend on verified notices, never on the timestamp of the final candle."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from scripts.delist_calendar import (
    HOSTS,
    MINUTE,
    MODES,
    START,
    block_minute,
    compile_calendar,
    payload,
)
from scripts.run_delist_study import GROUPS, PERIODS, schedule


def evidence(root: Path) -> tuple[Path, Path, list[dict[str, Any]]]:
    archive = root / "archive.jsonl"
    markets = []
    for venue, host in HOSTS.items():
        directory = root / venue
        (directory / "snapshots").mkdir(parents=True)
        market = dict(
            id=f"{venue}:ASSET/USDT",
            sha256="a" * 64,
            quote="USDT",
            venue=venue,
            last_ms=START,
            in_plan=venue != "xt",
        )
        markets.append(market)
        text = f"notice for {market['id']}".encode()
        digest = hashlib.sha256(text).hexdigest()
        (directory / "snapshots" / (digest + ".html")).write_bytes(text)
        notice = dict(
            id=market["id"],
            url=f"https://{host}/announcement/1",
            evidence_sha256=digest,
            published_ms=None if venue == "htx" else START + 1,
            stop_ms=START + 3 * MINUTE,
            resume_ms=0,
        )
        (directory / "events.json").write_text(json.dumps([] if venue == "okx" else [notice]))
    archive.write_text("".join(json.dumps(m) + "\n" for m in markets))
    return root, archive, [m for m in markets if m["in_plan"]]


def test_offline_admission_and_unknown_publication(tmp_path: Path) -> None:
    root, archive, sources = evidence(tmp_path)
    c = compile_calendar(root, archive, sources)
    assert len(c["events"]) == 6
    assert c["coverage"]["okx"]["early_without_matching_notice"] == ["okx:ASSET/USDT"]
    for mode in MODES:
        table = payload(c, sources, mode)
        assert table["mode"] == mode
        assert len(table["events"]) == 5
        assert all(
            e["block_ms"] == (e["stop_ms"] if e["id"].startswith("htx:") else START + MINUTE)
            for e in table["events"]
        )
    assert block_minute(START, START + MINUTE) == START + MINUTE
    with pytest.raises(ValueError):
        payload(c, sources[:-1], MODES[0])
    with pytest.raises(ValueError):
        block_minute(START + 1, START)


@pytest.mark.parametrize("failure", ["overlap", "hash", "source", "url", "resume"])
def test_invalid_calendar_rejected(tmp_path: Path, failure: str) -> None:
    root, archive, sources = evidence(tmp_path)
    path = root / "gate/events.json"
    rows = json.loads(path.read_bytes())
    if failure == "overlap":
        rows.append(rows[0])
    elif failure == "hash":
        next((path.parent / "snapshots").iterdir()).write_bytes(b"modified")
    elif failure == "source":
        sources[0]["sha256"] = "b" * 64
    elif failure == "url":
        rows[0]["url"] = "https://www.gate.com.example.com/1"
    else:
        rows[0]["resume_ms"] = START
    path.write_text(json.dumps(rows))
    with pytest.raises(ValueError):
        compile_calendar(root, archive, sources)


def test_matched_batches() -> None:
    packets = []
    index = 0
    for group, count in zip(GROUPS, (20, 20, 16, 16), strict=True):
        for i, suffix in enumerate(group):
            labels = [f"label{k + index}" for k in range(i, count, len(group))]
            packets.extend(
                dict(period=per, name=f"{per}-{suffix}", labels=labels) for per in PERIODS
            )
        index += count
    batches = schedule(packets)
    assert [sum(len(p["labels"]) for p, _ in group) for group in batches] == [240, 240, 192, 192]
    packets[0]["labels"] = ["extra"]
    with pytest.raises(ValueError):
        schedule(packets)
