from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts import futures_study

START = 1761955200000
MINUTE = 60_000


@pytest.fixture
def binary() -> Path:
    configured = os.environ.get("GRID_FUTURES_TEST_BINARY")
    if not configured or not Path(configured).is_file():
        pytest.skip("set GRID_FUTURES_TEST_BINARY to the compiled grid_backtest")
    return Path(configured)


def fixture(
    directory: Path,
    trades: list[tuple[float, float, float, float]],
    marks: list[tuple[float, float, float, float]],
    funding: list[tuple[int, int]],
    *,
    multiplier: str = "1",
    rate_scale: int = 10**12,
) -> Path:
    directory.mkdir(parents=True)
    end = START + len(trades) * MINUTE

    def write(name: str, raw: bytes) -> dict[str, Any]:
        (directory / name).write_bytes(raw)
        return {"path": name, "sha256": hashlib.sha256(raw).hexdigest()}

    def bars(name: str, rows: list[tuple[float, float, float, float]]) -> dict[str, Any]:
        return write(
            name,
            b"".join(struct.pack("<qffff", START + i * MINUTE, *row) for i, row in enumerate(rows)),
        )

    manifest = {
        "schema": "grid-futures-dataset-v1",
        "venue": "gate",
        "symbol": "BTC_USDT",
        "base": "BTC",
        "settlement": "USDT",
        "start_ms": START,
        "end_ms": end,
        "instrument_from_ms": START - 100 * 1440 * MINUTE,
        "rules_from_ms": START,
        "rule_basis": "synthetic",
        "trade": bars("trade.bin", trades),
        "mark": bars("mark.bin", marks),
        "funding": {
            **write("funding.bin", b"".join(struct.pack("<qq", *event) for event in funding)),
            "coverage_start_ms": START,
            "coverage_end_ms": end,
            "rate_scale": rate_scale,
        },
        "rules": {
            "tick": ".01",
            "lot": "1",
            "min_lots": "1",
            "min_notional": "0",
            "multiplier": multiplier,
            "taker_fee": ".001",
            "liquidation_fee": ".005",
            "tier_unit": "quote",
            "tiers": [
                {
                    "cap": "50000",
                    "initial_rate": ".1",
                    "maintenance_rate": ".01",
                    "maintenance_deduction": "0",
                    "max_leverage": 10,
                }
            ],
        },
    }
    path = directory / "dataset.json"
    path.write_text(json.dumps(manifest))
    return path


def run(binary: Path, manifest: Path) -> dict[str, Any]:
    child = subprocess.run(
        [str(binary), "futures-replay", str(manifest)], capture_output=True, text=True, check=False
    )
    assert child.returncode == 0, child.stderr
    report: dict[str, Any] = json.loads(child.stdout)
    return report


def row(report: dict[str, Any], **changes: Any) -> dict[str, Any]:
    filters = {
        "side": "long",
        "profile": "full",
        "leverage": 1,
        "exposure": "fixed_notional",
        "trade_path": "OHLC",
        "precedence": "mark_funding_before_trade",
        **changes,
    }
    matches = [r for r in report["scenarios"] if all(r[k] == v for k, v in filters.items())]
    assert len(matches) == 1
    return dict(matches[0])


def test_long_limit_tp_and_funding_exact_oracle(tmp_path: Path, binary: Path) -> None:
    manifest = fixture(
        tmp_path / "long",
        [(100, 100, 100, 100), (100, 100, 89, 89), (90, 95, 90, 95)],
        [(100, 100, 100, 100), (90, 90, 90, 90), (90, 90, 90, 90)],
        [(START + 2 * MINUTE, 10**13)],
        rate_scale=10**16,
    )
    report = run(binary, manifest)
    assert len(report["scenarios"]) == 128
    result = row(report)
    fee_rate = Fraction(".001")
    buy, sale, mark = Fraction(90), Fraction("92.25"), Fraction(90)
    assert (
        result["entry_fills"] == result["tp_fills"] == result["funding_events_with_position"] == 1
    )
    assert Fraction(result["realized_pnl"]) == sale - buy
    assert Fraction(result["funding_cashflow"]) == -mark * fee_rate
    assert Fraction(result["fees"]) == (buy + sale) * fee_rate
    assert Fraction(result["ending_equity"]) == 100 + sale - buy - (buy + sale + mark) * fee_rate
    assert result["position_lots"] == 0


def test_short_limit_tp_and_funding_sign(tmp_path: Path, binary: Path) -> None:
    manifest = fixture(
        tmp_path / "short",
        [(100, 100, 100, 100), (112, 113, 112, 113), (112, 112, 107, 107)],
        [(100, 100, 100, 100), (112, 112, 112, 112), (112, 112, 112, 112)],
        [(START + 2 * MINUTE, 10**9)],
        multiplier=".5",
    )
    result = row(run(binary, manifest), side="short")
    sell, buy = Fraction("111.12"), Fraction("108.34")
    assert (
        result["entry_fills"] == result["tp_fills"] == result["funding_events_with_position"] == 1
    )
    assert Fraction(result["funding_cashflow"]) == Fraction(".056")
    assert Fraction(result["net_pnl"]) == (sell - buy) / 2 + Fraction(".056") - (sell + buy) / 2000


def test_mark_gap_liquidates_even_when_trade_stays_high(tmp_path: Path, binary: Path) -> None:
    manifest = fixture(
        tmp_path / "gap",
        [(100, 100, 100, 100), (100, 100, 89, 89), (89, 89, 89, 89)],
        [(100, 100, 100, 100), (90, 90, 90, 90), (1, 1, 1, 1)],
        [],
        multiplier="4",
    )
    report = run(binary, manifest)
    for precedence in ("mark_funding_before_trade", "trade_before_mark_funding"):
        result = row(report, leverage=5, exposure="fixed_collateral", precedence=precedence)
        assert result["entry_fills"] == result["liquidations"] == 1
        assert result["tp_fills"] == result["position_lots"] == 0
        assert result["liquidation_minute_ms"] == START + 2 * MINUTE
        assert Fraction(result["bankruptcy_deficit"]) > 0
    assert row(report, leverage=5)["entry_fills"] == 0


def test_declared_funding_and_mark_coverage_fail_before_results(
    tmp_path: Path, binary: Path
) -> None:
    manifest = fixture(
        tmp_path / "bad",
        [(100, 100, 100, 100)] * 2,
        [(100, 100, 100, 100)],
        [],
    )
    command = [str(binary), "futures-replay", str(manifest)]
    missing = subprocess.run(command, capture_output=True, text=True, check=False)
    assert missing.returncode == 2 and not missing.stdout
    assert "timestamps differ" in missing.stderr
    payload = json.loads(manifest.read_text())
    payload["funding"]["coverage_end_ms"] -= MINUTE
    manifest.write_text(json.dumps(payload))
    missing = subprocess.run(command, capture_output=True, text=True, check=False)
    assert missing.returncode == 2 and "funding tape does not cover" in missing.stderr


def test_verified_contract_checkpoint_reused_on_study_resume(
    tmp_path: Path, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = fixture(
        tmp_path / "inputs",
        [(100, 100, 100, 100)] * 2,
        [(100, 100, 100, 100)] * 2,
        [],
    )
    monkeypatch.setattr(futures_study, "DEFAULT_HEAVY_LOCK", tmp_path / "study.lock")
    output = tmp_path / "study"
    first = futures_study.run(binary, [manifest], output, resume=False, timeout=10)
    publication = output / "publication.json"
    publication.unlink()
    child = output / "contracts/0000/attempt-000/result.json"
    before = child.stat().st_mtime_ns
    resumed = futures_study.run(binary, [manifest], output, resume=True, timeout=10)
    assert resumed == first
    assert child.stat().st_mtime_ns == before
    assert len((output / "comparison.csv").read_text().splitlines()) == 129
