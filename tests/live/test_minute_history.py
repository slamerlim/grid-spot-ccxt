"""Minute snapshots used for ranking only. No adapter or exchange access."""

from __future__ import annotations

import asyncio
import hashlib
import multiprocessing
import struct
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from typing import Any

import pytest

from grid.live import history
from grid.live.history import HistoryError, prepare_histories, prepare_history
from grid.live.minute_history import dataset_path, minute_pages
from grid.live.mr import MINUTE, Minutes
from grid.live.owner import Owner
from grid.live.store import MinuteBlock
from tests.live.test_mr_paper import settings
from tests.native.test_runtime import NOW, market

type Row = dict[str, Any]


def job(asset: str, size: int = 6, **kwargs: Any) -> Row:
    return {
        "market": f"v00:{asset}/USDT",
        "epoch": "current",
        "epoch_start_ms": 0,
        "begin_ms": 0,
        "end_ms": size * MINUTE,
        "observed_ms": size * MINUTE + 1,
        **kwargs,
    }


def archive(root: Path, request: Row, slots: Iterable[int]) -> Path:
    path = dataset_path(request["market"], root)
    path.write_bytes(
        b"".join(struct.pack("<qffff", i * MINUTE, 1.3, 2.15, 0.9, 1.8) for i in slots)
    )
    return path


async def collect(root: Path, *requests: Row, **kwargs: Any) -> list[Row]:
    return [event async for event in minute_pages(list(requests), root=root, **kwargs)]


def test_verified_window_starts_at_epoch_and_resumes_at_next_minute(tmp_path: Path) -> None:
    request = job("A", 1010, epoch_start_ms=MINUTE + 1)
    path = archive(tmp_path, request, range(1011))
    request.update(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    first, last = asyncio.run(collect(tmp_path, request))
    assert first["source_sha256"] == request["sha256"] and first["source_pinned"]
    assert first["epoch"] == "current" and first["type"] == "mr_minutes"
    assert len(first["rows"]) == 1000 and len(last["rows"]) == 8
    assert first["rows"][0][0] == 2 * MINUTE
    assert last["rows"][-1][0] == 1009 * MINUTE
    assert all(isinstance(price, str) for price in first["rows"][0][1:])
    assert struct.pack("<4f", *map(float, first["rows"][0][1:])) == path.read_bytes()[8:24]
    stream = Minutes("current", 30)
    stream.append(first["rows"], first["observed_ms"])
    assert asyncio.run(collect(tmp_path, dict(request, cursor_ms=stream.end))) == [last]
    stream.append(last["rows"], last["observed_ms"])
    assert asyncio.run(collect(tmp_path, dict(request, cursor_ms=stream.end))) == []


@pytest.mark.parametrize("workers", [1, 2])
def test_bad_source_does_not_poison_other_markets(tmp_path: Path, workers: int) -> None:
    good = job("币")
    file = archive(tmp_path, good, range(6))
    assert file.name == "v00_USDT_币.bin"
    wrong = job("B", sha256="0" * 64)
    archive(tmp_path, wrong, range(6))
    malformed = job("C")
    archive(tmp_path, malformed, [*range(7), 6])  # Bad order even outside requested range.
    missing = job("D")
    alias = job("E")
    dataset_path(alias["market"], tmp_path).symlink_to(file)
    failures: dict[str, str] = {}
    children = multiprocessing.active_children()
    (result,) = asyncio.run(
        collect(
            tmp_path,
            wrong,
            missing,
            alias,
            malformed,
            good,
            workers=workers,
            on_unavailable=failures.__setitem__,
        )
    )
    assert multiprocessing.active_children() == children
    assert failures.keys() == {x["market"] for x in (wrong, missing, alias, malformed)}
    assert "SHA256" in failures[wrong["market"]]
    assert result["market"] == good["market"] and not result["source_pinned"]
    assert result["source_sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()


def test_no_synthetic_gaps_or_overwriting_observed_candles(tmp_path: Path) -> None:
    request = job("A")
    archive(tmp_path, request, [0, 1, 4])
    (prefix,) = asyncio.run(collect(tmp_path, request))
    assert len(prefix["rows"]) == 2
    restart = dict(request, cursor_ms=2 * MINUTE)
    assert asyncio.run(collect(tmp_path, restart)) == []
    restart["known_empty"] = [[2 * MINUTE, 4 * MINUTE], [5 * MINUTE, 6 * MINUTE]]
    (tail,) = asyncio.run(collect(tmp_path, restart))
    assert tail["rows"][:2] == [[2 * MINUTE], [3 * MINUTE]]
    assert len(tail["rows"][2]) == 5 and tail["rows"][3] == [5 * MINUTE]
    restart["known_empty"] = [[2 * MINUTE, 5 * MINUTE]]
    assert asyncio.run(collect(tmp_path, restart)) == []


def test_replacement_stops_the_next_page(tmp_path: Path) -> None:
    async def run() -> None:
        request = job("A", 1002)
        path = archive(tmp_path, request, range(1002))
        pages = minute_pages([request], root=tmp_path)
        assert len((await anext(pages))["rows"]) == 1000
        replacement = tmp_path / "new"
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
        assert await anext(pages, None) is None

    asyncio.run(run())


def reply(key: Row, first: int, end: int, priced: Iterable[int] = ()) -> Row:
    return dict(
        key,
        type="mr_minutes",
        observed_ms=end,
        rows=[
            [t, "1.3", "2.15", "0.9", "1.8"] if t // MINUTE in priced else [t]
            for t in range(first, end, MINUTE)
        ],
    )


def test_bulk_gaps_keep_local_overlap_and_do_not_fetch_the_tail(tmp_path: Path) -> None:
    request = job("A", 1003, cursor_ms=MINUTE)
    file = archive(tmp_path, request, range(0, 1001, 2))
    calls = []
    gate = asyncio.Semaphore(1)

    async def read(key: Row, start: int, end: int) -> AsyncIterator[Row]:
        calls.append((key, start, end, gate.locked()))
        yield reply(key, start, end, range(0, 1001, 2))

    mixed, suffix = asyncio.run(
        collect(
            tmp_path,
            request,
            fill_gap=read,
            binary=True,
            gap_page_size=1000,
            verification_slots=gate,
        )
    )
    key = dict(market=request["market"], epoch=request["epoch"])
    assert calls == [(key, MINUTE, 1000 * MINUTE, False)]
    assert mixed["local_ranges"] == [[i, i + 1] for i in range(1, 999, 2)]
    assert mixed["local_source_sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
    assert "source_sha256" not in mixed and not mixed["local_source_pinned"]
    assert mixed["rows"][0] == [MINUTE] and mixed["rows"][-1] == [999 * MINUTE]
    assert (
        struct.pack("<qffff", 2 * MINUTE, *map(float, mixed["rows"][1][1:]))
        == (file.read_bytes()[24:48])
    )
    assert type(suffix["candles"]) is MinuteBlock
    assert suffix["candles"] == file.read_bytes()[-24:]
    assert suffix["begin_ms"] == 1000 * MINUTE and suffix["end_ms"] == 1001 * MINUTE
    assert "rows" not in suffix


def test_binary_local_pages_keep_raw_bytes_and_confirmed_empty_minutes(tmp_path: Path) -> None:
    request = job("A", 1002, known_empty=[[MINUTE, 1001 * MINUTE]])
    path = archive(tmp_path, request, [0, 1001])
    pages = asyncio.run(collect(tmp_path, request, binary=True))
    assert len(pages) == 2
    assert b"".join(p["candles"] for p in pages) == path.read_bytes()
    stream = Minutes("current", 30)
    for page in pages:
        stream.append_block(page["candles"], page["begin_ms"], page["end_ms"], page["observed_ms"])
    assert stream.end == stream.observed_end == request["end_ms"]


def test_bounded_grouping_and_pagewise_resume_after_a_long_gap(tmp_path: Path) -> None:
    request = job("A", 1008)
    archive(tmp_path, request, [0, 2, 4, 1006, 1007])
    calls = []

    async def read(key: Row, start: int, end: int) -> AsyncIterator[Row]:
        calls.append((start // MINUTE, end // MINUTE))
        for at in range(start, end, 1000 * MINUTE):
            yield reply(key, at, min(end, at + 1000 * MINUTE), [2])

    pages = asyncio.run(collect(tmp_path, request, fill_gap=read, gap_page_size=5))
    assert calls == [(1, 4), (5, 1006)]
    assert [len(p["rows"]) for p in pages] == [1, 3, 1, 1000, 1, 2]
    stream = Minutes("current", 30)
    for page in pages:
        stream.append(page["rows"], page["observed_ms"])
    assert stream.end == stream.observed_end == request["end_ms"]


@pytest.mark.parametrize("fault", ["short", "exception", "cursor", "overshoot", "epoch", "market"])
def test_invalid_provider_stops_only_one_market_at_first_unknown_minute(
    tmp_path: Path, fault: str
) -> None:
    request, good = job("A"), job("B")
    archive(tmp_path, request, [0, 2, 4])
    archive(tmp_path, good, range(6))
    errors: dict[str, str] = {}

    async def broken(key: Row, start: int, end: int) -> AsyncIterator[Row]:
        yield reply(key, start, start + MINUTE)
        if fault == "short":
            return
        if fault == "exception":
            raise ValueError("provider error")
        page = reply(key, start + MINUTE, end, [2])
        if fault == "cursor":
            page["rows"][-1][0] -= MINUTE
        elif fault == "overshoot":
            page = reply(key, start + MINUTE, end + MINUTE)
        else:
            page[fault] = "other"
        yield page

    pages = asyncio.run(
        collect(tmp_path, request, good, fill_gap=broken, on_unavailable=errors.__setitem__)
    )
    assert set(errors) == {request["market"]}
    assert [row[0] for p in pages[:-1] for row in p["rows"]] == [0, MINUTE, 2 * MINUTE]
    assert pages[-1]["market"] == good["market"] and len(pages[-1]["rows"]) == 6


def test_stale_archive_skips_verification_only_on_automatic_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = job("A", cursor_ms=4 * MINUTE, sha256="0" * 64)
    archive(tmp_path, request, [0, 3])
    errors: dict[str, str] = {}
    asyncio.run(collect(tmp_path, request, on_unavailable=errors.__setitem__))
    assert "SHA256" in errors[request["market"]]
    monkeypatch.setattr(history, "_batch", None)

    async def read(key: Row, start: int, end: int) -> AsyncIterator[Row]:
        yield reply(key, start, end)

    assert not asyncio.run(
        collect(tmp_path, request, fill_gap=read, on_unavailable=errors.__setitem__)
    )
    assert "before cursor" in errors[request["market"]]


@pytest.mark.parametrize(
    "changes",
    [
        {"epoch": ""},
        {"path": "/tmp/v00_USDT_B.bin", "sha256": "0" * 64},
        {"path": "/tmp/v00_USDT_A.bin"},
        {"market": "v00:../../B/USDT"},
        {"market": "v00:A/ETH"},
        {"cursor_ms": MINUTE, "epoch_start_ms": 2 * MINUTE},
        {"known_empty": [[1, MINUTE]]},
        {"observed_ms": 6 * MINUTE - 1},
        {"begin_ms": 1},
    ],
)
def test_rejects_inconsistent_inputs(tmp_path: Path, changes: Row) -> None:
    with pytest.raises(HistoryError):
        asyncio.run(collect(tmp_path, dict(job("A"), **changes)))


def test_hourly_import_still_requires_pinned_digest(tmp_path: Path) -> None:
    request = job("A")
    path = archive(tmp_path, request, range(6))
    del request["epoch"], request["epoch_start_ms"]
    request.update(path=str(path), sha256=None)
    for mode in ("import_history", "mr_source"):
        request["type"] = mode
        with pytest.raises(HistoryError):
            prepare_history(request)
        with pytest.raises(HistoryError):
            asyncio.run(prepare_histories([request]))


def test_binary_replay_restores_verified_page_without_file(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        request = job("A", NOW // MINUTE)
        path = archive(tmp_path, request, range(NOW // MINUTE))
        owner = Owner(tmp_path / "state", cfg)
        try:
            await owner.call(dict(type="market", market=market(cfg)))
            async for page in minute_pages([request], root=tmp_path):
                await owner.call(page)
            result = await owner.call({"type": "status"})
            assert result["markets"][0]["minute_end"] == NOW
            await owner.close()
            path.rename(tmp_path / "detached")
            owner = Owner(tmp_path / "state", cfg)
            assert (await owner.call({"type": "status"}))["markets"] == result["markets"]
        finally:
            await owner.close()

    asyncio.run(run())
