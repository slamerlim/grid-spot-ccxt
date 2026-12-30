"""Reviewed MR sources use the ordinary archive verifier and public gap checks."""

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from grid.live import __main__ as console
from grid.live import listings
from grid.live.minute_feed import MinuteFeed
from grid.live.mr import MINUTE
from grid.live.store import MINUTE_RECORD, decode, encode
from grid.live.supervisor import PaperSupervisor
from tests.live.test_listing_feed import spot
from tests.live.test_mr_inputs import supervised

type Row = dict[str, Any]
BTC, ETH = "gate:BTC/USDT", "gate:ETH/USDT"
END = 3 * MINUTE


def candles(price: int, minutes: tuple[int, ...] = (0, 1, 2)) -> bytes:
    return b"".join(MINUTE_RECORD.pack(i * MINUTE, *([price] * 4)) for i in minutes)


def setup_sources(root: Path, data: bytes) -> tuple[Row, listings.Catalogue, Path, Path]:
    cfg = supervised()
    account = "test-" + hashlib.sha256(str(root).encode()).hexdigest()[:16]
    cfg["venues"][0].update(id="gate", account=account)
    symbols = {s: spot(s) for s in ("BTC/USDT", "ETH/USDT")}
    cat = listings.shape_catalogue("gate", account, set(), symbols, 4, END)
    (root / "gate_USDT_BTC.bin").write_bytes(candles(1))
    (root / "gate_USDT_ETH.bin").write_bytes(candles(2))
    path = root / "reviewed" / "gate_USDT_BTC.bin"
    path.parent.mkdir()
    path.write_bytes(data)
    pin = dict(path=str(path), sha256=hashlib.sha256(data).hexdigest())
    manifest = root / "sources.bin"
    manifest.write_bytes(encode(dict(schema="grid-minute-sources-v1", markets={BTC: pin})))
    return cfg, cat, path, manifest


def test_cli_pins_only_the_reviewed_market(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, cat, path, manifest = setup_sources(tmp_path, candles(9))
    config = tmp_path / "config.json"
    config.write_text(json.dumps(cfg))
    pages = {}

    async def offline(service: PaperSupervisor, interval: int, cycles: int) -> Row:
        feed = service.minutes
        assert feed is not None
        _, jobs = await feed._install(cat)
        stream: Any = object()
        await feed._warm(jobs, stream)
        assert not feed.failed
        while not feed.events.empty():
            event = feed.events.get_nowait()
            if event["type"] == "mr_minutes":
                pages[event["market"]] = event
        return {}

    monkeypatch.setattr(PaperSupervisor, "run", offline)
    args = [
        "--state",
        str(tmp_path / "state"),
        "--config",
        str(config),
        "supervise",
        "--workspace",
        str(tmp_path / "work"),
        "--minute-sources",
        str(manifest),
    ]
    assert console.main(args) == 1
    assert console.main([*args, "--public-stream", "--minute-root", str(tmp_path)]) == 0
    assert pages[BTC]["candles"] == path.read_bytes() == candles(9)
    assert pages[BTC]["source_pinned"] is True
    assert pages[BTC]["source_sha256"] == hashlib.sha256(candles(9)).hexdigest()
    assert pages[ETH]["candles"] == candles(2) and pages[ETH]["source_pinned"] is False
    assert (tmp_path / "gate_USDT_BTC.bin").read_bytes() == candles(1)


@pytest.mark.parametrize("fault", ["missing", "changed", "symlink"])
def test_rejected_pin_never_falls_back_to_original(tmp_path: Path, fault: str) -> None:
    cfg, cat, path, manifest = setup_sources(tmp_path, candles(9))

    async def run() -> None:
        feed = MinuteFeed(cfg, lambda: END, (), root=tmp_path, sources=manifest)
        _, jobs = await feed._install(cat)
        path.unlink()
        if fault == "changed":
            path.write_bytes(candles(10))
        elif fault == "symlink":
            copy = tmp_path / "copy"
            copy.write_bytes(candles(9))
            path.symlink_to(copy)
        stream: Any = object()
        await feed._warm(jobs, stream)
        assert feed.ends == {BTC: 0, ETH: END}
        assert feed.failed == {(BTC, "minute_source")}
        assert feed.counters["minute_source_errors"] == 1

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["known_empty", "venue", "path", "digest", "schema", "truncated"])
def test_invalid_manifest_stops_before_streaming(tmp_path: Path, fault: str) -> None:
    cfg, _, _, manifest = setup_sources(tmp_path, candles(9))
    raw = decode(manifest.read_bytes())
    pin = raw["markets"][BTC]
    if fault == "known_empty":
        pin.update(known_empty=[[MINUTE, 2 * MINUTE]])
    elif fault == "venue":
        pin["path"] = str(tmp_path / "xt_USDT_BTC.bin")
        raw["markets"] = {"xt:BTC/USDT": pin}
    elif fault == "path":
        pin["path"] = str(tmp_path / "gate_USDT_ETH.bin")
    elif fault == "digest":
        pin["sha256"] = None
    elif fault == "schema":
        raw["schema"] = "other"
    manifest.write_bytes(encode(raw)[:-1] if fault == "truncated" else encode(raw))
    with pytest.raises(ValueError):
        MinuteFeed(cfg, lambda: END, (), root=tmp_path, sources=manifest)


def test_pin_cannot_bypass_exchange_gap_or_prior_quarantine(tmp_path: Path) -> None:
    data = candles(9, (0, 2))
    cfg, cat, _, manifest = setup_sources(tmp_path, data)
    calls = []

    class Stream:
        async def minutes(
            self, sym: str, since: int, *, backfill: bool, until_ms: int
        ) -> list[list[Any]]:
            calls.append((sym, since, until_ms))
            return [[0, *(["9"] * 4)], [MINUTE], [2 * MINUTE, *(["10"] * 4)]]

    async def run() -> None:
        feed = MinuteFeed(cfg, lambda: END, (), root=tmp_path, sources=manifest)
        _, jobs = await feed._install(cat)
        stream: Any = Stream()
        await feed._warm(jobs, stream)
        assert feed.failed == {(BTC, "history_conflict")}
        assert feed.ends == {BTC: MINUTE, ETH: END}
        events = [feed.events.get_nowait() for _ in range(feed.events.qsize())]
        (event,) = [e for e in events if e["type"] == "mr_history_conflict"]
        assert event["local_source_sha256"] == hashlib.sha256(data).hexdigest()
        assert event["local"] != event["exchange"]
        await feed._warm([j for j in jobs if j["market"] == BTC], stream)
        assert calls == [("BTC/USDT", 0, END)] and feed.events.empty()

    asyncio.run(run())
