import hashlib
import json
import struct
from pathlib import Path
from typing import Any

import pytest

from scripts.results_accounting import DAY, HOUR

pytest.importorskip("numpy")

from scripts import prepare_wick_density as wd  # noqa: E402

T = 10 * DAY
M = 60_000


def _bar(minute: int, *prices: float) -> bytes:
    return struct.pack("<qffff", T + minute * M, *(prices or (100, 111, 89, 100)))


def test_density_uses_completed_minutes_once_even_on_two_wicks() -> None:
    bars = b"".join(_bar(n) for n in range(-29, 1))
    assert wd.density(bars, [], T, T + 2 * HOUR) == bytes([0, 1])
    assert wd.density(_bar(-1440) + bars, [], T, T + HOUR) == bytes([1])
    assert wd.density(_bar(-1441) + bars, [], T, T + HOUR) == bytes([0])


@pytest.mark.parametrize(
    ("ohlc", "expected"),
    [
        ((100, 110, 90, 100), 0),
        ((100, 132, 90, 120), 0),
        ((120, 132, 90, 100), 0),
        ((100, 132.01, 90, 120), 1),
        ((120, 132, 89.99, 100), 1),
    ],
)
def test_strict_body_threshold(ohlc: tuple[float, ...], expected: int) -> None:
    bars = b"".join(_bar(n, *ohlc) for n in range(-30, 0))
    assert wd.density(bars, [], T, T + HOUR) == bytes([expected])


def test_reset_inside_hour_and_at_hour_without_future_leakage() -> None:
    bars = b"".join(_bar(n) for n in range(-30, 61))
    assert wd.density(bars, [T], T, T + 2 * HOUR) == bytes([0, 1])
    assert wd.density(bars, [T + 31 * M], T, T + 3 * HOUR) == bytes([1, 0, 1])
    assert wd.density(bars, [T + 30 * M], T, T + 2 * HOUR) == bytes([1, 1])


@pytest.mark.parametrize(
    "bars",
    [_bar(0) * 2, _bar(1) + _bar(0), _bar(0, 2, 1, 1, 2), _bar(0, 1, float("inf"), 1, 1)],
)
def test_invalid_candles_fail_closed(bars: bytes) -> None:
    with pytest.raises(ValueError, match="invalid source minute"):
        wd.density(bars, [], T, T + HOUR)


def test_verified_projection_and_immutable_revision(tmp_path: Path) -> None:
    raw = b"".join(_bar(n) for n in range(-30, 0))
    ids = ["a:C/USDT", "b:D/USDT", "c:E/USDT", "d:F/USDT"]
    sources: list[dict[str, Any]] = []
    for n, market in enumerate(ids):
        path = tmp_path / f"{n}.bin"
        path.write_bytes(raw)
        sources.append(
            dict(
                id=market,
                path=str(path),
                records=30,
                bytes=len(raw),
                first_ms=T - 30 * M,
                last_ms=T - M,
                sha256=hashlib.sha256(raw).hexdigest(),
            )
        )
    epochs = dict(
        ticker_resets_v1=[dict(id=ids[0], at_ms=T)],
        asset_identity_v1=[dict(venue="b", ticker="D", at_ms=T)],
        token_units_v1=[dict(id=ids[2], at_ms=T + HOUR)],
    )
    meta = dict(
        trade_source_ids=ids,
        sources=[dict(s, trade=True) for s in sources],
        plan_sha256="a" * 64,
        source_manifest_sha256="b" * 64,
        **epochs,
    )
    feature = tmp_path / "features.bin"
    encoded = json.dumps(meta).encode()
    data = struct.pack("<8sI20x", b"GRSFTR01", len(encoded)) + encoded
    feature.write_bytes(data)
    part = dict(path=str(feature), sha256=hashlib.sha256(data).hexdigest(), plan_sha256="a" * 64)
    template = tmp_path / "plan.json"
    template.write_text(
        json.dumps(
            dict(
                start_ms=T,
                end_ms=T + 2 * HOUR,
                sources=sources,
                selection_features=dict(parts=[part]),
                **epochs,
            )
        )
    )
    dest = tmp_path / "v1"
    receipt = wd.prepare(template, dest, 2)
    header = b"GRIDDEN1" + hashlib.sha256(("\n".join(ids) + "\n").encode()).hexdigest().encode()
    expected = header + bytes([0, 0, 0, 0, 1, 0, 1, 1])
    assert (dest / "wick_density.bin").read_bytes() == expected
    assert receipt["sha256"] == hashlib.sha256(expected).hexdigest()
    assert json.loads((dest / "receipt.json").read_bytes()) == receipt
    with pytest.raises(ValueError, match="new input revision"):
        wd.prepare(template, dest, 1)
    with pytest.raises(ValueError, match="different market order"):
        wd._resets(meta, sources[::-1])
    (tmp_path / "0.bin").write_bytes(raw[:-1] + b"\0")
    with pytest.raises(ValueError, match="identity mismatch"):
        wd._read(sources[0], [], T, T + HOUR)


def test_five_small_bodies_in_one_direction_before_hour() -> None:
    upper = (100, 112, 99, 101)
    lower = (100, 100, 89, 100)
    data = b"".join(_bar(t, *upper) for t in range(-8, -4))
    data += b"".join(_bar(t, *lower) for t in (-4, -3))
    data += _bar(-2, 100, 140, 50, 102) + _bar(-1, 100, 110, 90, 100)
    data += _bar(0, *upper) + b"".join(_bar(t, *lower) for t in (60, 61, 62))
    flags = wd.density(data, [], T, T + 3 * HOUR, shadows=True)
    assert [v & 3 for v in flags] == [0, 1, 3]
    assert wd.density(data, [T], T, T + 3 * HOUR, shadows=True)[-1] & 3 == 0


def test_shadow_lookback_and_completed_quarter_direction() -> None:
    start = T + 61 * DAY
    old = b"".join(_bar(i) for i in range(1440, 1445))
    falling = _bar(61 * 1440 - 31, 99, 99, 99, 99) + _bar(61 * 1440 - 1, 89, 89, 89, 89)
    reversal = _bar(61 * 1440, 100, 100, 100, 100)
    assert wd.density(old + falling + reversal, [], start, start + 2 * HOUR, shadows=True) == bytes(
        [7, 0]
    )
    assert wd.density(old + falling, [start - 30 * M], start, start + HOUR, shadows=True) == bytes(
        [0]
    )
    assert wd.density(reversal, [], start, start + HOUR, shadows=True) == bytes([0])
