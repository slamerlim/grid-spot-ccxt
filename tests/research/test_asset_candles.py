"""Archive reads for one selected pair, including discontinuous extension data."""

from __future__ import annotations

import hashlib
import json
import os
import struct
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts import asset_candles as ac
from scripts.mr_inputs import canonical

Row = dict[str, Any]
M = 60_000


def anomaly_calendar(source: Row, phases: str, index: int = 1, **changes: Any) -> Row:
    data = Path(source["path"]).read_bytes()
    offset = index * 24
    event = dict(
        id=source["id"],
        sha256=source["sha256"],
        index=index,
        at_ms=struct.unpack_from("<q", data, offset)[0],
        previous_bits=struct.unpack_from("<I", data, offset - 4)[0],
        raw=data[offset : offset + 24].hex(),
        phases=phases,
        evidence_sha256="a" * 64,
    )
    body = dict(schema="grid-price-anomalies-v1", events=[event | changes])
    return dict(body, calendar_sha256=hashlib.sha256(canonical(body)).hexdigest())


def segment(folder: Path, minutes: list[int]) -> Row:
    path = folder / "gate_USDT_人生K线.bin"
    data = b"".join(struct.pack("<qffff", t * M, 2, 3, 1, 2.5) for t in minutes)
    path.write_bytes(data)
    return dict(
        path=str(path),
        records=len(minutes),
        first_ms=minutes[0] * M,
        last_ms=minutes[-1] * M,
        sha256=hashlib.sha256(data).hexdigest(),
    )


@pytest.fixture
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Row:
    folders = (tmp_path / "base", tmp_path / "tail")
    for folder in folders:
        folder.mkdir()
    monkeypatch.setattr(ac, "_ROOTS", folders)
    return dict(
        segment(folders[0], [1, 2, 4]),
        id="gate:人生K线/USDT",
        venue="gate",
        symbol="人生K线/USDT",
        bytes=72,
        tail_v1=segment(folders[1], [6, 8]),
    )


def test_window_and_gaps(source: Row) -> None:
    meta = json.loads(json.dumps(ac.links(source)))
    assert len(meta) == 2 and all("path" not in part for part in meta)
    assert ac.candles(meta, 2 * M, 8 * M) == [(t * M, (2, 3, 1, 2.5)) for t in (2, 4, 6)]
    assert ac.candles(meta, 5 * M, 6 * M) == []
    assert ac.candles(meta, 8 * M, 9 * M) == [(8 * M, (2, 3, 1, 2.5))]
    assert ac.candles(meta, 0, M) == []
    with pytest.raises(ValueError):
        ac.candles(meta, 0, 4321 * M)


def test_only_window_plus_timestamp_probes(source: Row, monkeypatch: pytest.MonkeyPatch) -> None:
    source.pop("tail_v1")
    source.update(segment(ac._ROOTS[0], list(range(8192))), bytes=8192 * 24)
    meta = ac.links(source)
    original = os.pread
    reads: list[tuple[int, int]] = []

    def pread(fd: int, length: int, offset: int) -> bytes:
        reads.append((length, offset))
        return original(fd, length, offset)

    monkeypatch.setattr(os, "pread", pread)
    assert len(ac.candles(meta, 3000 * M, 3002 * M)) == 2
    assert [r for r in reads if r[0] != 8] == [(48, 3000 * 24)]
    assert len(reads) < 32


@pytest.mark.parametrize(
    "bad",
    [
        dict(path="/tmp/gate_USDT_人生K线.bin"),
        dict(id="gate:../ABC/USDT", symbol="../ABC/USDT"),
        dict(id="other:ABC/USDT", venue="other", symbol="ABC/USDT"),
        dict(id="gate:ABC/BTC", symbol="ABC/BTC"),
        dict(first_ms=0),
        dict(sha256="bad"),
        dict(bytes=24),
        dict(bytes=48, records=2),
    ],
)
def test_reject_invalid_links(source: Row, bad: Row) -> None:
    with pytest.raises(ValueError):
        ac.links(source | bad)


def test_reject_overlap_and_untrusted_path(source: Row) -> None:
    meta = ac.links(source)
    source["tail_v1"]["first_ms"] = source["last_ms"]
    with pytest.raises(ValueError):
        ac.links(source)
    with pytest.raises(ValueError):
        ac.candles([meta[0] | dict(path="/tmp/unknown.bin")], M, 2 * M)
    with pytest.raises(ValueError):
        ac.candles([meta[0] | dict(id="gate:../../BAD/USDT")], M, 2 * M)


def test_stale_identity_and_symlink(source: Row) -> None:
    meta = ac.links(source)
    path = Path(source["tail_v1"]["path"])
    original = path.rename(path.with_suffix(".old"))
    path.write_bytes(original.read_bytes())
    with pytest.raises(ValueError, match="changed"):
        ac.candles(meta, 6 * M, 7 * M)
    # A request entirely before this extension never opens it.
    assert len(ac.candles(meta, M, 2 * M)) == 1
    path.unlink()
    path.symlink_to(original)
    with pytest.raises((ValueError, OSError)):
        ac.links(source)
    with pytest.raises((ValueError, OSError)):
        ac.candles(meta, 6 * M, 7 * M)


def test_corrupt_bar(source: Row) -> None:
    path = Path(source["path"])
    with path.open("r+b") as f:
        f.seek(24)
        f.write(struct.pack("<qffff", 2 * M, 2, 3, 1, float("nan")))
    with pytest.raises(ValueError, match="invalid minute candle"):
        ac.candles(ac.links(source), M, 5 * M)


def test_last_close_strict_boundary_gaps_and_tail(source: Row) -> None:
    for part, minutes in ((source, [1, 2, 4]), (source["tail_v1"], [6, 8])):
        Path(part["path"]).write_bytes(
            b"".join(struct.pack("<qffff", t * M, 2, 10, 1, t + 0.25) for t in minutes)
        )
    meta = ac.links(source)
    assert ac.last_close(meta, 4 * M) == Fraction(9, 4)
    assert ac.last_close(meta, 6 * M) == Fraction(17, 4)
    assert ac.last_close(meta, 8 * M) == Fraction(25, 4)
    assert ac.last_close(meta, 20 * M) == Fraction(33, 4)
    with pytest.raises(ValueError, match="no candle"):
        ac.last_close(meta, M)
    target = Path(source["tail_v1"]["path"])
    target.rename(target.with_suffix(".old"))
    target.write_bytes(bytes(48))
    with pytest.raises(ValueError, match="changed"):
        ac.last_close(meta, 8 * M)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_masked_marks_use_only_prior_phases(order: str) -> None:
    previous = struct.unpack("<I", struct.pack("<f", 2.5))[0]
    for mask in range(1, 16):
        blocked = "".join(phase for i, phase in enumerate("OHLC") if mask & (1 << i))
        prices = (2.0, 9.0, 1.0, 4.0)
        actual = ac.phase_prices(prices, blocked, previous, order)
        last = 2.5
        for phase in order:
            if phase not in blocked:
                last = prices["OHLC".index(phase)]
            assert actual["OHLC".index(phase)] == last


@pytest.mark.parametrize(
    ("order", "phases", "expected"),
    [
        ("OHLC", "H", (2, 2.5, 1, 2.5)),
        ("OHLC", "OHC", (2.5, 2.5, 1, 1)),
        ("OLHC", "HC", (2, 2, 1, 1)),
        ("OHLC", "C", (2, 3, 1, 1)),
        ("OLHC", "C", (2, 3, 1, 3)),
    ],
)
def test_calendar_bound_to_archive_and_order(
    source: Row, order: str, phases: str, expected: tuple[float, ...]
) -> None:
    plan: Row = dict(sources=[source], intraminute_order_v1=order)
    base = ac.plan_links(plan)[source["id"]]
    assert base == ac.links(source)
    plan["price_anomalies_v1"] = anomaly_calendar(source, phases)
    adjusted = json.loads(json.dumps(ac.plan_links(plan)))[source["id"]]
    assert ac.candles(adjusted, 2 * M, 4 * M) == [(2 * M, expected)]
    assert ac.last_close(adjusted, 4 * M) == Fraction(expected[3])
    assert ac.last_close(adjusted, 6 * M) == Fraction(5, 2)
    assert ac.candles(base, 2 * M, 4 * M) == [(2 * M, (2, 3, 1, 2.5))]
    assert adjusted[1] == base[1] and base == ac.links(source)


@pytest.mark.parametrize(
    "changes",
    [
        dict(id="gate:B/USDT"),
        dict(sha256="e" * 64),
        dict(at_ms=4 * M),
        dict(previous_bits=1),
        dict(raw="01" * 24),
    ],
)
def test_reject_candle_corrections_for_another_input(source: Row, changes: Row) -> None:
    calendar = anomaly_calendar(source, "H", **changes)
    with pytest.raises(ValueError):
        ac.plan_links(dict(sources=[source], price_anomalies_v1=calendar))
