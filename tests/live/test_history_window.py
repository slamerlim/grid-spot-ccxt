from __future__ import annotations

import hashlib
import struct
from pathlib import Path
from typing import Any

import pytest

from grid.live.history import HOUR, MAX_TIMESTAMP_MS, HistoryError, prepare_history

MINUTE = 60_000


def bits(price: float) -> int:
    return int(struct.unpack("<I", struct.pack("<f", price))[0])


def source_request(
    path: Path, rows: list[tuple[int, float, float, float, float]], begin: int, end: int
) -> dict[str, Any]:
    data = b"".join(struct.pack("<qffff", *row) for row in rows)
    path.write_bytes(data)
    return {
        "market": "invented:AAA/USDT",
        "source_market": "invented:AAA/USDT",
        "path": str(path),
        "sha256": hashlib.sha256(data).hexdigest(),
        "begin_ms": begin,
        "end_ms": end,
        "observed_ms": end,
    }


@pytest.mark.parametrize(
    ("begin", "end", "expected_hours"),
    [
        (0, HOUR, [1]),
        (HOUR, HOUR + 1, [1]),
        (HOUR + 1, 2 * HOUR - 1, []),
        (HOUR + 1, 2 * HOUR, [2]),
        (HOUR - 1, HOUR, [1]),
        (0, 3 * HOUR, [1, 2, 3]),
        (3 * HOUR, 3 * HOUR + 1, [3]),
        (3 * HOUR + 1, 4 * HOUR, []),
        (1, HOUR - 1, []),
    ],
)
def test_hourly_close_window_keeps_inclusive_available_instants(
    tmp_path: Path, begin: int, end: int, expected_hours: list[int]
) -> None:
    rows = [
        (minute * MINUTE, 1.0, 2.0, 0.5, 1 + index / 10)
        for index, minute in enumerate((0, 59, 60, 119, 120, 179))
    ]
    request = source_request(tmp_path / "history.bin", rows, begin, end)
    result = prepare_history(request)
    assert result["bars"] == [[hour * HOUR, bits(0.9 + 0.2 * hour)] for hour in expected_hours]
    assert result["source"]["sha256"] == request["sha256"]
    assert result["source"]["bytes"] == len(rows) * 24
    assert result["source"]["begin_ms"] == begin
    assert result["source"]["end_ms"] == end


def test_maximum_timestamp_row_is_validated_but_its_future_close_is_excluded(
    tmp_path: Path,
) -> None:
    last_hour = MAX_TIMESTAMP_MS // HOUR * HOUR
    rows = [
        (last_hour - HOUR, 1.0, 2.0, 0.5, 1.0),
        (last_hour - MINUTE, 1.0, 2.0, 0.5, 1.1),
        (MAX_TIMESTAMP_MS, 1.0, 2.0, 0.5, 1.2),
    ]
    request = source_request(tmp_path / "maximum.bin", rows, last_hour, MAX_TIMESTAMP_MS)
    assert prepare_history(request)["bars"] == [[last_hour, bits(1.1)]]


@pytest.mark.parametrize("invalid_first", [True, False])
def test_invalid_ohlc_outside_requested_window_still_refuses_source(
    tmp_path: Path, invalid_first: bool
) -> None:
    rows = [(0, 1.0, 2.0, 0.5, 1.1), (2 * HOUR, 1.0, 2.0, 0.5, 1.2)]
    index = 0 if invalid_first else 1
    rows[index] = (rows[index][0], 1.0, float("nan"), 0.5, 1.1)
    begin, end = (2 * HOUR, 3 * HOUR) if invalid_first else (0, HOUR)
    request = source_request(tmp_path / "invalid.bin", rows, begin, end)
    with pytest.raises(HistoryError, match="rejected records"):
        prepare_history(request)


def test_valid_change_outside_window_still_fails_complete_source_hash(tmp_path: Path) -> None:
    path = tmp_path / "changed.bin"
    rows = [(0, 1.0, 2.0, 0.5, 1.1), (2 * HOUR, 1.0, 2.0, 0.5, 1.2)]
    request = source_request(path, rows, 0, HOUR)
    rows[1] = (2 * HOUR, 1.0, 2.0, 0.5, 1.3)
    path.write_bytes(b"".join(struct.pack("<qffff", *row) for row in rows))
    with pytest.raises(HistoryError, match="SHA256 or source identity mismatch"):
        prepare_history(request)


@pytest.mark.parametrize("offset", [0, 1, 5, 58, 59])
def test_wall_clock_cannot_complete_a_partial_archive_hour(tmp_path: Path, offset: int) -> None:
    rows = [
        (HOUR - MINUTE, 1.0, 2.0, 0.5, 1.0),
        (HOUR + offset * MINUTE, 1.0, 2.0, 0.5, 1.1),
    ]
    request = source_request(tmp_path / "invented_USDT_AAA.bin", rows, 0, 12 * HOUR)
    expected = [[HOUR, bits(1.0)]]
    if offset == 59:
        expected.append([2 * HOUR, bits(1.1)])
    assert prepare_history(request)["bars"] == expected


def test_binary_identity_requires_canonical_market_or_explicit_custom_binding(
    tmp_path: Path,
) -> None:
    rows = [(HOUR - MINUTE, 1.0, 2.0, 0.5, 1.0)]
    for name in ("invented_USDT_OTHER.bin", "other_USDT_AAA.bin", "invented_USDC_AAA.bin"):
        request = source_request(tmp_path / name, rows, 0, HOUR)
        with pytest.raises(HistoryError, match="market"):
            prepare_history(request)
    custom = source_request(tmp_path / "custom.bin", rows, 0, HOUR)
    assert prepare_history(custom)["source"]["market"] == custom["market"]
    with pytest.raises(HistoryError, match="market"):
        prepare_history(dict(custom, market="invented:OTHER/USDT"))
    del custom["source_market"]
    with pytest.raises(HistoryError, match="source_market"):
        prepare_history(custom)
    alias = tmp_path / "invented_USDT_AAA.bin"
    alias.symlink_to(custom["path"])
    with pytest.raises(HistoryError, match="indirect"):
        prepare_history(dict(custom, path=str(alias)))
