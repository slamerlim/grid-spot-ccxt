"""Exact UTC closes and venue-level fills from funded replay packets."""

import hashlib
import shutil
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.asset_identity_metrics import daily_metrics
from scripts.research_sweep_binary import FRAME_HEADER
from scripts.results_accounting import DAY

Row = dict[str, Any]
EVENTS = [dict(venue="gate", ticker="ABC", asset_id="ABC:other", at_ms=DAY)]


def close(day: int, spent: int, used: int, rp: str, **kw: Any) -> Row:
    bars = [["0"] * 4 for _ in range(9)]
    bars[1] = [rp] * 4
    bars[4] = [str(used)] * 4
    bars[8] = [str(spent)] * 4
    return dict(
        kind="balance_day_v1",
        config_id="A",
        scope="all",
        scope_index=0,
        day_ms=day * DAY,
        ohlc=bars,
        **kw,
    )


def packet(folder: Path, *, gap: bool = False) -> tuple[list[Row], dict[str, str]]:
    engine = folder / "engine"
    engine.mkdir(parents=True)
    ids = ("gate:ABC/USDT", "htx:ABC/USDT", "okx:ABC/USDT", "gate:XYZ/USDT")
    plan = dict(
        start_ms=DAY,
        end_ms=5 * DAY,
        configurations=[dict(id="A"), dict(id="B")],
        sources=[dict(id=k, symbol=k.split(":")[1]) for k in ids],
    )
    run.write_json(folder / "plan.json", plan)
    first = close(1, 20, 200, "0")
    first["ohlc"][4][1], first["ohlc"][8][1] = "250", "100"
    fills = [
        [ids[i], buy, "1", "1" if buy else "-1"]
        for i, buy in [(0, True), (0, True), (1, True), (1, False), (3, True)]
    ]
    frames = [
        dict(kind="portfolio_phase_v1", config_id="A", fills=fills),
        dict(first, scope_index=1, scope="venue:gate"),
        first,
        dict(kind="portfolio_phase_v1", config_id="B", fills=[fills[0]]),
        close(3 if gap else 2, 80, 40, "-1", repeat_buckets=2),
        close(4, 0, 0, "1/3"),
    ]
    with (engine / "series.bin").open("wb") as stream:
        for e in frames:
            raw = msgpack.packb(e)
            stream.write(FRAME_HEADER.pack(len(raw), hashlib.sha256(raw).digest()))
            stream.write(raw)
    (engine / "configurations.bin").write_bytes(b"unchanged")
    hashes = {k: run.sha256(engine / k) for k in storage.FINANCIAL}
    summary = dict(
        portfolio_phases_v1=dict(
            file="series.bin",
            bytes=(engine / "series.bin").stat().st_size,
            sha256=hashes["series.bin"],
        ),
        binary_configurations=dict(file="configurations.bin", sha256=hashes["configurations.bin"]),
    )
    run.write_json(engine / "summary.json", summary)
    run.write_json(
        folder / "verified.json",
        dict(
            plan_sha256=run.sha256(folder / "plan.json"),
            summary_sha256=run.sha256(engine / "summary.json"),
        ),
    )
    row = dict(
        config_id="A",
        days=4,
        series_sha256=hashes["series.bin"],
        rp="1/3",
        spent_peak="100",
        buy_count=4,
        sell_count=1,
    )
    return [row], hashes


@pytest.mark.parametrize("packed", [False, True])
def test_simultaneous_closes_and_all_matching_markets(
    tmp_path: Path, packed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows, hashes = packet(tmp_path)
    if packed:
        if not shutil.which("zstd"):
            pytest.skip("requires zstd")
        monkeypatch.setattr(storage, "RESERVE", 0)
        storage.pack_packet(tmp_path, hashes)
    metrics = daily_metrics(tmp_path, rows, EVENTS)
    assert set(metrics) == {"A"}
    m = metrics["A"]
    assert m["rp30"] == "5/2"
    assert (m["occupied_peak"], m["occupied_mean"], m["occupied_median"]) == ("220", "115", "120")
    assert m["rp30_peak_pct"] == 2.5
    assert m["rp30_occupied_pct"] == 250 / 220
    assert m["rp30_occupied_mean_pct"] == 250 / 115
    assert m["rp30_occupied_median_pct"] == 250 / 120
    assert m["markets"] == {
        "gate:ABC/USDT": dict(buy=2, sell=0),
        "htx:ABC/USDT": dict(buy=1, sell=1),
        "okx:ABC/USDT": dict(buy=0, sell=0),
    }
    assert (tmp_path / "engine/series.bin").exists() != packed


@pytest.mark.parametrize("error", ["days", "rp", "series_sha256", "sell_count", "gap", "frame"])
def test_reject_inconsistent_packet(tmp_path: Path, error: str) -> None:
    rows, _ = packet(tmp_path, gap=error == "gap")
    if error == "frame":
        with (tmp_path / "engine/series.bin").open("r+b") as file:
            file.seek(-1, 2)
            file.write(b"!")
    elif error != "gap":
        rows[0][error] = 0
    with pytest.raises(ValueError):
        daily_metrics(tmp_path, rows, EVENTS)
