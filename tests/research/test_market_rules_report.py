"""Daily RP compares consecutive closes, quote reservations use actual highs."""

import hashlib
import json
import sys
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts.market_rules_report import DATES, DELTA_FIELDS, JULY, _case, _compare, report
from scripts.research_sweep_binary import FRAME_HEADER
from scripts.results_accounting import DAY


def test_daily_deltas_spikes_and_drawdown() -> None:
    start = int(datetime(2024, 11, 1, tzinfo=UTC).timestamp()) * 1000
    frames: dict[int, dict[str, Any]] = {}
    date = int(datetime(2025, 1, 4, tzinfo=UTC).timestamp()) * 1000
    for i in range(730):
        at = start + DAY * i
        frames[at] = {
            "rp": [0, 10, 0, "8" if at >= date else "10"],
            "equity": [0, 19, 0, "14" if at >= date else "17"],
            "spent": [0, "20", 0, 0],
            "quote_used": [0, "25" if at == date else "2", 0, 0],
        }
    row = dict(months=24, days=730, spent_peak="20", rp="8", max_drawdown="5", venues={})
    kucoin = {d: F(1, 3) for d in JULY}
    stats = _case(row, frames, kucoin)
    assert stats["quote_used_date"] == DATES[0] and stats["quote_used_peak"] == "25"
    assert stats["daily_close_drawdown"] == "3"
    assert stats["worst_day_rp"] == "-2" and stats["worst_day"] == DATES[0]
    assert stats["rp_pct"] == "5/3"
    assert stats["selected_days"][DATES[0]] == {"rp": "-2", "pct": "-10"}
    assert len(stats["selected_days"]) == 12
    assert stats["july"][JULY[1]] == {"portfolio": "2", "kucoin": "1/3"}
    with pytest.raises(ValueError, match="unmatched totals"):
        _case(dict(row, rp="9"), frames, kucoin)
    with pytest.raises(ValueError, match="missing KuCoin"):
        _case(row, frames, {})


def test_compare_requires_matched_execution_scenario() -> None:
    row = dict(config_id="full-P12", months=24, order="OHLC")
    with pytest.raises(ValueError, match="order"):
        _compare(row, dict(row, order="OLHC"))


def test_matched_report_checks_and_writes_exact_deltas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = dict.fromkeys(DELTA_FIELDS, 0)
    row: dict[str, Any] = dict(
        plan,
        config_id="full-P12",
        mode="block_entries",
        label="P12",
        months=12,
        period="12-ohlc",
        order="OHLC",
        processed_records=500,
        days=365,
        venues={"kucoin": dict(buy_count=1, sell_count=1, active_months=1, available_months=12)},
        buy_count=1,
        sell_count=1,
        spent_peak="10",
    )
    start = int(datetime(2025, 11, 1, tzinfo=UTC).timestamp()) * 1000
    cases = []
    for policy, profit in [("control", 10), ("B1", 11), ("B2", 12)]:
        folder = tmp_path / "runs" / policy / "engine"
        folder.mkdir(parents=True)
        path = folder / "series.bin"
        with path.open("wb") as f:
            for i in range(365):
                encoded = msgpack.packb(
                    dict(
                        kind="balance_day_v1",
                        config_id=row["config_id"],
                        day_ms=start + i * DAY,
                        scope="all",
                        ohlc=[[profit] * 4, [profit] * 4] + [[0] * 4] * 6 + [[10] * 4],
                    )
                )
                f.write(FRAME_HEADER.pack(len(encoded), hashlib.sha256(encoded).digest()))
                f.write(encoded)
        cases.append(
            dict(
                row,
                packet=policy,
                series_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                rp=str(profit),
                policy=policy,
                market_rules={},
            )
        )
    runner = SimpleNamespace(
        PARENT=tmp_path, POLICIES=("B1", "B2"), controls=lambda: {("12-ohlc", "P12"): cases[0]}
    )
    monkeypatch.setitem(sys.modules, "scripts.run_market_rules", runner)
    metadata = tmp_path / "rule-coverage.json"
    metadata.write_text(json.dumps(dict(coverage={}, notices=0)))
    (tmp_path / "calendar.json").write_text(
        json.dumps(dict(coverage_sha256=hashlib.sha256(metadata.read_bytes()).hexdigest()))
    )
    with pytest.raises(ValueError, match="missing or duplicate"):
        report(tmp_path, cases[1:2])
    report(tmp_path, cases[1:])
    last = json.loads((tmp_path / "comparison.json").read_bytes())["cases"][-1]
    assert last["vs_control"]["rp_pct"] == "5/3" and last["vs_b1"]["rp_pct"] == "5/6"
    assert "Пиковый резерв" not in (tmp_path / "report.html").read_text()
    assert "2026-04-11" in (tmp_path / "report.html").read_text()
