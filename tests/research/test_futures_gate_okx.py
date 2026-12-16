"""Importer evidence boundaries, without exchange access."""

import gzip
from pathlib import Path
from typing import Any

import pytest

from scripts import futures_gate_okx as importer


class FundingReader:
    def __init__(self, rows: list[dict[str, str]]) -> None:
        self.rows = rows

    def get(self, venue: str, route: str, params: dict[str, Any]) -> Any:
        return self.rows


def test_funding_retains_sub_12_digit_rate_and_real_event_time() -> None:
    reader = FundingReader(
        [
            {"fundingTime": "0", "realizedRate": "0"},
            {"fundingTime": "120000", "realizedRate": "-0.0000102882907218"},
            {"fundingTime": "240000", "realizedRate": "0"},
        ]
    )
    rows, coverage = importer.funding_rows(reader, "okx", "BTC-USDT-SWAP", 60000, 180000)
    assert rows == [(120000, -102882907218)]
    assert coverage["rate_scale"] == 10**16
    assert coverage["coverage_start_ms"] == 60000
    assert coverage["coverage_end_ms"] == 180000


def test_funding_incomplete_history_is_not_zero_cost() -> None:
    reader = FundingReader([{"fundingTime": "120000", "realizedRate": "0.0001"}])
    with pytest.raises(ValueError, match="does not bracket"):
        importer.funding_rows(reader, "okx", "BTC-USDT-SWAP", 60000, 180000)


def test_funding_rejects_unrepresentable_precision() -> None:
    reader = FundingReader(
        [
            {"fundingTime": "0", "realizedRate": "0"},
            {"fundingTime": "120000", "realizedRate": "0.0000000000000000001"},
            {"fundingTime": "240000", "realizedRate": "0"},
        ]
    )
    with pytest.raises(ValueError, match="1e-18"):
        importer.funding_rows(reader, "okx", "BTC-USDT-SWAP", 60000, 180000)


def test_minute_gap_is_not_interpolated(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="minute coverage"):
        importer.bars_file(tmp_path / "trade.bin", [(0, ["1", "2", "1", "2"])], 0, 120000)
    assert not (tmp_path / "trade.bin").exists()


def test_binary_ohlc_order_and_precision_evidence(tmp_path: Path) -> None:
    path = tmp_path / "trade.bin"
    result = importer.bars_file(path, [(0, ["1.1", "1.3", "1", "1.2"])], 0, 60000)
    stamp, o, high, low, close = importer.BAR.unpack(path.read_bytes())
    assert stamp == 0 and low < o < close < high
    assert result["bytes"] == 24 and result["records"] == 1
    assert result["max_absolute_float32_error"] != "0"
    assert importer.sha(path.read_bytes()) == result["sha256"]


def test_private_route_refused_before_network(tmp_path: Path) -> None:
    reader = importer.PublicReader(tmp_path)
    with pytest.raises(ValueError, match="non-public"):
        reader.get("okx", "/api/v5/trade/order", {})
    assert reader.requests == 0


def test_forged_cached_receipt_rejected(tmp_path: Path) -> None:
    (tmp_path / "raw").mkdir()
    url = "https://www.okx.com/api/v5/public/time"
    raw = tmp_path / "raw" / (importer.sha(url.encode()) + ".json")
    raw.write_bytes(b'{"code":"0","data":[]}')
    importer.write_json(
        raw.with_suffix(".receipt.json"),
        {
            "url": url,
            "sha256": "0" * 64,
            "status": 200,
        },
    )
    with pytest.raises(ValueError, match="cache identity"):
        importer.PublicReader(tmp_path, offline=True).get("okx", "/api/v5/public/time", {})


def test_archive_marks_use_native_mark_not_index_or_trade(tmp_path: Path) -> None:
    path = tmp_path / "marks.csv.gz"
    with gzip.open(path, "wt") as stream:
        stream.write("0.1,900,10,800\n20.1,999,12,888\n40.2,777,11,666\n60.3,600,13,500\n")
    rows, evidence = importer.mark_minute_rows(path, 0, 120000)
    assert rows == [(0, ["10", "12", "10", "11"]), (60000, ["13"] * 4)]
    assert evidence["observations"] == 4


def test_archive_missing_mark_minute_refuses_fill_forward(tmp_path: Path) -> None:
    path = tmp_path / "marks.csv.gz"
    with gzip.open(path, "wt") as stream:
        stream.write("0.1,900,10,800\n120.1,999,12,888\n")
    with pytest.raises(ValueError, match="missing native mark minute"):
        importer.mark_minute_rows(path, 0, 180000)


def test_archive_conflicting_timestamp_is_not_reordered(tmp_path: Path) -> None:
    path = tmp_path / "marks.csv.gz"
    with gzip.open(path, "wt") as stream:
        stream.write("0.1,900,10,800\n0.1,999,12,888\n")
    with pytest.raises(ValueError, match="duplicate or reversed"):
        importer.mark_minute_rows(path, 0, 60000)
