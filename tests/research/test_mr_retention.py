"""Synthetic MR fills with two venues, a partial release and censored inventory."""

import hashlib
import shutil
import subprocess
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.research_sweep_binary import FRAME_HEADER
from scripts.results_accounting import DAY

pytest.importorskip("numpy")


def _phase(day: int, *fills: tuple[str, bool, str]) -> bytes:
    raw: bytes = msgpack.packb(
        dict(
            kind="portfolio_phase_v1",
            config_id="P",
            at=day * DAY,
            fills=[[market, buy, "1", value] for market, buy, value in fills],
        )
    )
    return FRAME_HEADER.pack(len(raw), hashlib.sha256(raw).digest()) + raw


def _study(root: Path, **changes: Any) -> list[dict[str, Any]]:
    series = (
        _phase(0, ("xt:X", True, "2"), ("gate:X", True, "94"))
        + _phase(10, ("gate:X", True, "4"))
        + _phase(11, ("gate:X", False, "-95"))
    )
    name = "12-ohlc-test"
    folder = root / "runs" / name
    run.write_json(
        folder / "plan.json", dict(start_ms=0, end_ms=40 * DAY, configurations=[dict(id="P")])
    )
    tape = dict(file="series.bin", bytes=len(series), sha256=hashlib.sha256(series).hexdigest())
    summary = folder / "engine/summary.json"
    config = dict(file="configurations.bin", sha256="c" * 64)
    run.write_json(summary, dict(portfolio_phases_v1=tape, binary_configurations=config))
    (folder / "engine/series.bin").write_bytes(series)
    run.write_json(
        folder / "verified.json",
        dict(plan_sha256=run.sha256(folder / "plan.json"), summary_sha256=run.sha256(summary)),
    )
    row = dict(
        config_id="P",
        period="12-ohlc",
        packet=name,
        series_sha256=tape["sha256"],
        days=40,
        holding_days="12.05",
        buy_count=3,
        sell_count=1,
        spent="5",
    )
    row.update(changes)
    run.write_json(root / "results.json", [row])
    run.write_json(
        root / "status.json",
        dict(
            status="COMPLETE",
            results_sha256=run.sha256(root / "results.json"),
            packet_hashes={name: {f["file"]: f["sha256"] for f in (tape, config)}},
        ),
    )
    return [row]


@pytest.mark.skipif(not shutil.which("zstd"), reason="zstd is needed to read a packed study")
def test_weighted_fifo_including_open_basis_from_packed_series(tmp_path: Path) -> None:
    from scripts.mr_retention import measure

    rows = _study(tmp_path)
    folder = tmp_path / "runs" / rows[0]["packet"]
    series = folder / "engine/series.bin"
    packed = folder / "packed"
    packed.mkdir()
    archive = packed / "series.bin.zst"
    subprocess.run(["zstd", "-q", "--rm", "-o", archive, series], check=True)
    files = {
        "series.bin": dict(sha256=rows[0]["series_sha256"], packed_bytes=archive.stat().st_size),
        "configurations.bin": dict(sha256="c" * 64),
    }
    run.write_json(
        packed / "manifest.json", dict(schema=storage.SCHEMA, packet=folder.name, files=files)
    )
    # 1 USDT held 1 day, 94 held 11 days, 3 held exactly 30 and 2 held 40.
    assert measure(tmp_path, rows) == {("P", "12-ohlc"): {"p95_days": 11.0, "old_usdt": 2.0}}
    assert not series.exists()


@pytest.mark.parametrize(
    "change",
    [dict(spent="6"), dict(buy_count=4), dict(holding_days="12"), dict(series_sha256="x")],
)
def test_mismatched_holdings_are_rejected(tmp_path: Path, change: dict[str, Any]) -> None:
    from scripts.mr_retention import measure

    with pytest.raises(ValueError, match="MR"):
        measure(tmp_path, _study(tmp_path, **change))


def test_corrupted_frame_rejected_even_when_fill_count_is_unchanged(tmp_path: Path) -> None:
    from scripts.mr_retention import measure

    rows = _study(tmp_path)
    series = tmp_path / "runs" / rows[0]["packet"] / "engine/series.bin"
    series.write_bytes(series.read_bytes().replace(b"-95", b"-94"))
    with pytest.raises(ValueError, match="bad series frame"):
        measure(tmp_path, rows)


def test_wrong_archive_reference_and_duplicate_requests_rejected(tmp_path: Path) -> None:
    from scripts.mr_retention import measure

    rows = _study(tmp_path)
    with pytest.raises(ValueError, match="duplicate"):
        measure(tmp_path, rows * 2)
    with pytest.raises(ValueError, match="unverified"):
        measure(tmp_path, [dict(rows[0], series_sha256="other")])
