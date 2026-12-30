import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from scripts.build_results_gallery import hourly_balances, saved_observations, scope_card
from scripts.results_accounting import HOUR, METRICS
from scripts.results_gallery import Gallery, Writer, decode_curve
from scripts.results_gallery_funded import nav_card
from tests.research.test_results_gallery import sample


def test_scope_preserves_exact_30_day_rate_and_simultaneous_denominators(tmp_path: Path) -> None:
    tables, months, _ = sample()
    row = dict(tables["total"], minutes=61 * 1440, spent_mean="3000/61", spent_median="0")
    row["rp_30d"] = str(F(row["rp"]) * 30 / 61)
    w = Writer(tmp_path)
    old = scope_card(w, row, months["total"], {})["stats"]
    assert "committed_mean" not in old
    row.update(committed_mean="4550/61", committed_median="50", committed_max="150")
    stats = scope_card(w, row, months["total"], {})["stats"]
    w.close()
    assert stats["minutes"] == 61 * 1440
    assert F(stats["rp_30d"]) == F("9.58") * 30 / 61 != F(stats["monthly_rp_usdt"])
    for prefix in ("spent", "committed"):
        for suffix in ("mean", "median", "max"):
            key = f"{prefix}_{suffix}"
            assert stats[key] == row[key]


def test_preexisting_bits_remain_stable() -> None:
    legacy = struct.pack("<qHddd", 1234, 1 << 8 | 1 << 9 | 1 << 10, 45.0, 2.0, 1.0)
    (r,) = decode_curve(legacy)
    assert [r[k] for k in ("base_cost_total", "buys", "sells")] == [45.0, 2.0, 1.0]
    assert r["base_cost_free_max"] is None and r["base_cost_used"] is None


def test_hourly_high_and_month_end_close_are_independent(tmp_path: Path) -> None:
    table: dict[str, Any] = dict(
        capital="200",
        spent_max="100",
        rp="0",
        total_pnl="-0.2",
        spent="100",
        quote_total="99.8",
        quote_free="89.8",
        quote_used="10",
        base_cost_total="100",
        base_cost_used="100",
        base_cost_free="0",
        buy_count=1,
        sell_count=0,
        end_ms=HOUR,
    )
    months = [[60000, HOUR, False, "-0.2", "100", "100", "0.2", "0", None, None, "", "", 1, 0]]
    values = {k: ["0"] * 4 for k in METRICS}
    values.update(
        base_cost_free=["0", "100", "0", "0"],
        base_cost_used=["0", "100", "0", "100"],
        base_cost_total=["0", "100", "0", "100"],
        spent=["0", "100", "0", "100"],
        quote_total=["0", "0", "-100.2", "-100.2"],
        quote_free=["0", "0", "-110.2", "-110.2"],
        quote_used=["0", "10", "0", "10"],
    )
    db = Mock()
    db.rows.return_value = [{"data": [[0, [values[k] for k in METRICS]]]}]
    balances = hourly_balances(db, "total", table, months)
    assert balances[HOUR]["base_cost_free_max"] == 100
    assert balances[HOUR]["base_cost_free"] == 0
    w = Writer(tmp_path)
    curve = scope_card(w, table, months, {}, balances)["curve"]
    without = scope_card(w, table, months, {})["curve"]
    empty = [0, 60000, False, "0", "0", "0", "0", "0", None, None, "", "", 0, 0]
    with_inactive = scope_card(w, table, [empty, *months], {})["curve"]
    w.finish()
    # A temporary gallery pointer is unnecessary for reading the two checked payloads.
    g = Gallery.__new__(Gallery)
    g.parts = [tmp_path / "cards.bin"]
    g.starts = [0]
    g.directory = tmp_path
    with g.connect() as conn:
        (monthly,) = decode_curve(g.blob(conn, curve))
        (summary_only,) = decode_curve(g.blob(conn, without))
        inactive, active = decode_curve(g.blob(conn, with_inactive))
        assert inactive["base_cost_free_max"] == 0 and active["base_cost_free_max"] is None
    for k in ("base_cost_used", "base_cost_total", "spent", "base_cost_free_max"):
        assert monthly[k] == 100
    assert (
        monthly["quote_used"] == 10
        and monthly["quote_free"] == 89.8
        and monthly["quote_total"] == 99.8
    )
    assert summary_only["base_cost_used"] == 100 and summary_only["base_cost_free_max"] is None
    db.rows.return_value = []
    with pytest.raises(ValueError, match="missing or unordered"):
        hourly_balances(db, "total", table, months)


def test_funded_inventory_keeps_its_own_denominator_and_cost_basis(tmp_path: Path) -> None:
    w = Writer(tmp_path)
    observed = [dict(net_nav="300", cash_benchmark="300", timestamp_ms=t) for t in (1, 2)]
    m = [
        dict(
            start_ms=1,
            month_utc="2025-11",
            net_return_pct="0",
            buy_fills=1,
            sell_fills=0,
            closing_cash_usdt="250",
            closing_reserved_usdt="50",
            closing_available_usdt="200",
            closing_inventory_value_usdt="75",
            closing_raw_equity_usdt="325",
            closing_cost_usdt="52",
        )
    ]
    assert nav_card(w, "funded", "f", "sim", "htx", 1, 3, observed, m, {}, {}, 1)
    w.finish()
    g = Gallery.__new__(Gallery)
    g.parts = [tmp_path / "cards.bin"]
    g.starts = [0]
    g.directory = tmp_path
    with g.connect() as db:
        card = g.blob(db, db.execute("SELECT card FROM cases").fetchone()[0])
        (data,) = decode_curve(g.blob(db, card["scopes"]["total"]["curve"]))
    assert card["balance_axis"] == "% от начальной Equity"
    assert F(data["base_cost_total"]) == 25 and data["spent"] is None
    assert data["base_cost_used"] is None and data["base_cost_free_max"] is None


def test_partial_venue_month_keeps_calendar_days_and_real_phase_only() -> None:
    month = 1730419200000
    start = month + 3 * 86400000
    record = dict(
        start_ms=start,
        end_ms=start + 86400000,
        buy_count=2,
        sell_count=1,
        peak_spent_ms=start + 1000,
    )
    days = [8, 8]
    frame = dict(
        total={},
        venues=[dict(venue="xt")],
        performance=dict(total=dict(monthly=[]), venues=[dict(venue="xt", monthly=[record])]),
        aggregate_cycles=dict(monthly_trade_days_v1=[[month, [days]]]),
    )
    events = saved_observations(frame, ["xt"])
    assert events["xt"]["trade_days"] == [[month, 8, 8]]
    assert events["xt"]["peaks"] == [[start, start + 1000]]
    days[0] = 1
    with pytest.raises(ValueError, match="trade days"):
        saved_observations(frame, ["xt"])
    days[0] = 8
    record["peak_spent_ms"] = start + 4000
    with pytest.raises(ValueError, match="peak time"):
        saved_observations(frame, ["xt"])
