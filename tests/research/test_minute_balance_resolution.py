"""Exact UTC balance aggregation over independently checked minute frames."""

import hashlib
import subprocess
from fractions import Fraction
from itertools import groupby
from pathlib import Path
from typing import Any

import pytest

from scripts import minute_series as ms
from scripts.minute_series import MINUTE
from scripts.results_accounting import DAY, METRICS

DIGEST = "a" * 64
CAPITAL = Fraction(137, 3)
BEGIN = DAY - 5 * MINUTE
END = DAY + 7 * MINUTE


def _study(tmp_path: Path, defect: str = "") -> tuple[Path, str, str, str, str]:
    """A partial venue day, then two same-day frames with different denominators."""
    root = tmp_path / "study"
    path = ms._folder(root, DIGEST)
    path.mkdir(parents=True)
    tape = bytearray()
    positions: list[list[Any]] = []
    for start, count, twos in ((BEGIN, 5, 4), (DAY, 3, 2), (DAY + 3 * MINUTE, 4, 8)):
        # Wide signed deltas, discontinuous opens, and spikes away from endpoints.
        cols = []
        for k in range(len(METRICS)):
            cols.extend(
                [
                    [(-1) ** k * (2**101 + k), -2, 0, 1, 3],
                    [70, 3, 8, 5, 9],
                    [4, 50, 3, 2, 97],
                    [-4, 2, 0, 3, -1],
                ]
            )
        cols.extend([[2**90 + j for j in range(count)], list(range(count)), [2] * count])
        if start == DAY and defect in ("extrema", "count"):
            cols[1 if defect == "extrema" else -1][1] = -1
        raw = b"".join(
            b"\x10\0" + b"".join(n.to_bytes(16, "little", signed=True) for n in col[:count])
            for col in cols
        )
        frame = subprocess.run(
            ["zstd", "-qc", "--check", f"--stream-size={len(raw)}"],
            input=raw,
            check=True,
            capture_output=True,
        ).stdout
        header = ms.HEADER.pack(
            0x184D2A50,
            ms.HEADER.size - 8,
            b"GMR1",
            0,
            1,
            start,
            count,
            twos,
            3,
            len(raw),
            len(frame),
            hashlib.sha256(frame).digest(),
        )
        positions.append([start, count, len(tape), hashlib.sha256(header).digest()])
        tape.extend(header + frame)
    if defect == "missing":
        positions.pop(1)
    if defect == "duplicate":
        positions.insert(1, positions[0])
    if defect == "damage":
        tape[ms.HEADER.size + 5] ^= 1
    (path / "packet.bin.zst").write_bytes(tape)
    info = dict(scope=1, positions=positions, start_ms=BEGIN, end_ms=END, capital=str(CAPITAL))
    doc = dict(
        format=ms.FORMAT,
        source=DIGEST,
        config=0,
        cid="c",
        period="24-olhc",
        scopes={"gate": info},
        packet="packet",
        bytes=len(tape),
    )
    temp = path / "index"
    digest = ms._index_file(temp, doc)
    temp.rename(path / (digest + ".msgpack.zst"))
    ms._index_file(
        path / "catalog.msgpack.zst",
        dict(format=ms.FORMAT, source=DIGEST, cases={"24-olhc": {"c": digest}}),
    )
    return root, DIGEST, "c", "24-olhc", "gate"


def test_utc_buckets_match_exact_minutes_at_every_day_divisor(tmp_path: Path) -> None:
    args = _study(tmp_path)
    lo, hi = BEGIN + MINUTE, END - MINUTE
    raw = ms.read_minutes(*args, lo, hi, CAPITAL)
    rows = raw["bars"]
    for minutes in range(1, 1441):
        if 1440 % minutes:
            continue
        step = minutes * MINUTE
        expected = []
        window = ms.read_chart_window(*args, lo, hi, CAPITAL, step)
        for bucket, batch in groupby(rows, key=lambda x: x[0] // step):
            metrics = zip(*(values for _, values in batch), strict=True)
            summary = tuple(
                (v[0][0], max(x[1] for x in v), min(x[2] for x in v), v[-1][3]) for v in metrics
            )
            expected.append((bucket * step, summary))
        assert ms.read_balance_bars(*args, lo, hi, CAPITAL, step) == expected
        assert window["bars"] == expected
        for key in ("profit", "buys", "sells"):
            keyed = zip(rows, raw[key], strict=True)
            assert window[key] == [
                sum(x for _, x in batch)
                for _, batch in groupby(keyed, key=lambda x: x[0][0] // step)
            ]


@pytest.mark.parametrize("start", [BEGIN, BEGIN + MINUTE, DAY, DAY + 3 * MINUTE, END - MINUTE])
def test_window_baselines_use_only_covered_minutes_of_first_day(tmp_path: Path, start: int) -> None:
    args = _study(tmp_path)
    window = ms.read_chart_window(*args, start, END, CAPITAL, MINUTE)
    raw = ms.read_minutes(*args, start, END, CAPITAL)
    assert {k: window[k] for k in raw} == raw
    assert isinstance(window["prefix_profit"], Fraction)
    first = max(BEGIN, start - start % DAY)
    if start == first:
        assert window["prefix_profit"] == 0
        assert window["previous_close"] is None
    else:
        prior = ms.read_minutes(*args, first, start, CAPITAL)
        assert window["prefix_profit"] == sum(prior["profit"])
        assert window["previous_close"] == prior["bars"][-1][1][METRICS.index("rp")][3]


def test_daily_activity_only_counts_whole_covered_days(tmp_path: Path) -> None:
    args = _study(tmp_path)
    counts = ms.read_daily_activity(*args, BEGIN, END, CAPITAL)
    assert counts == {"buys": [10, 9], "sells": [10, 14]}
    assert ms.read_daily_activity(*args, DAY, END, CAPITAL) == {"buys": [9], "sells": [14]}
    for lo, hi in ((BEGIN + MINUTE, END), (BEGIN, END - MINUTE)):
        with pytest.raises(ValueError, match="whole UTC days"):
            ms.read_daily_activity(*args, lo, hi, CAPITAL)


@pytest.mark.parametrize("defect", ["missing", "duplicate", "damage", "count"])
def test_daily_activity_checks_integrity_and_count_sign(tmp_path: Path, defect: str) -> None:
    with pytest.raises(ValueError, match="missing|payload changed|negative realized"):
        ms.read_daily_activity(*_study(tmp_path, defect), BEGIN, END, CAPITAL)


def test_count_only_decode_validates_skipped_column_sizes_and_signed_bytes() -> None:
    frame = b"\0\0" * (len(METRICS) * 4 + 1) + b"\1\0\x7f\xff\0\0"
    assert ms._columns(frame, 2, 2, activity_only=True) == [[127, -1], [0, 0]]
    with pytest.raises(ValueError, match="column width"):
        ms._columns(b"\x00\x02" + frame[2:], 2, 2, activity_only=True)


def test_unrequested_day_is_not_read_but_requested_corruption_fails(tmp_path: Path) -> None:
    args = _study(tmp_path, "damage")
    assert ms.read_balance_bars(*args, DAY, END, CAPITAL, DAY)[0][0] == DAY
    with pytest.raises(ValueError, match="payload changed"):
        ms.read_balance_bars(*args, BEGIN + MINUTE, DAY, CAPITAL, DAY)


@pytest.mark.parametrize("defect", ["missing", "duplicate", "extrema", "count"])
def test_aggregation_does_not_conceal_invalid_minutes(tmp_path: Path, defect: str) -> None:
    with pytest.raises(ValueError, match="missing|invalid minute extrema|negative realized"):
        ms.read_balance_bars(*_study(tmp_path, defect), BEGIN, END, CAPITAL, DAY)


def test_reject_invalid_interval_window_or_capital(tmp_path: Path) -> None:
    args = _study(tmp_path)
    for step in (0, -MINUTE, MINUTE + 1, 7 * MINUTE, 2 * DAY):
        with pytest.raises(ValueError, match="balance interval"):
            ms.read_balance_bars(*args, BEGIN, END, CAPITAL, step)
    for lo, hi in ((BEGIN - MINUTE, END), (BEGIN, END + MINUTE), (BEGIN, BEGIN), (BEGIN + 1, END)):
        with pytest.raises(ValueError, match="range|coverage"):
            ms.read_balance_bars(*args, lo, hi, CAPITAL, DAY)
    with pytest.raises(ValueError, match="capital"):
        ms.read_balance_bars(*args, BEGIN, END, CAPITAL + 1, DAY)
