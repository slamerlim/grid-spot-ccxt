"""Frozen TP orders must fill on the first strict crossing of the current legal limit."""

from __future__ import annotations

import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from scripts.stability_minute_audit import MINUTE, MinuteAudit
from scripts.stability_report import SCOPES, _Book, _minutes

OHLC = (0, 1, 2, 3)
OLHC = (0, 2, 1, 3)
GATE = "gate:A/USDT"
XT = "xt:B/USDT"
RULES = dict(price_mode="tick", price_tick="1", min_amount="1", min_cost="1")


def _tape(tmp_path: Path, *records: tuple[int, float, float, float, float]) -> np.memmap[Any, Any]:
    path = tmp_path / "bars.bin"
    path.write_bytes(b"".join(struct.pack("<qffff", *r) for r in records))
    return _minutes(str(path), len(records))


@pytest.mark.parametrize(("order", "when"), [(OHLC, 61000), (OLHC, 62000)])
def test_first_new_minute_not_sixty_seconds(
    tmp_path: Path, order: tuple[int, ...], when: int
) -> None:
    path = _tape(tmp_path, (0, 90, 105, 90, 100), (60000, 90, 95, 82, 88))
    audit = MinuteAudit(True)
    audit.start(GATE, 3000, False)
    audit.check(GATE, path, RULES, order, F(1), F(100), when, F(90))
    x = audit.summary()["gate"]
    assert x["periodic_replacements"] == 1
    assert x["within_1m_pct"] == "100"
    assert F(x["p50_minutes"]) == F(when - 3000, MINUTE)


def test_old_order_first_and_no_interpolated_replacement(tmp_path: Path) -> None:
    path = _tape(tmp_path, (0, 99, 100, 90, 100), (120000, 105, 120, 97, 105))
    audit = MinuteAudit(True)
    audit.start(GATE, 0, True)
    with pytest.raises(ValueError, match="missed minute SELL"):
        audit.check(GATE, path, RULES, OHLC, F(1), F(80), 121000, F(105))
    audit.start(GATE, 3000, True)
    audit.check(GATE, path, RULES, OHLC, F(1), F(80), 120000, F(100))
    x = audit.summary()["gate"]
    assert x["periodic_replacements"] == 0
    assert x["missing_minutes"] == 1
    assert x["within_1m_pct"] == "0"
    assert x["within_1h_pct"] == "100"


def test_first_crossing_equality_tick_and_unchanged_limit(tmp_path: Path) -> None:
    path = _tape(
        tmp_path,
        (0, 100, 100, 90, 99.5),
        (60000, 99.25, 100, 89, 99),
        (120000, 99.5, 100.25, 95, 98),
    )
    for wrong in (61000, 121000):
        audit = MinuteAudit(True)
        audit.start(GATE, 3000, True)
        with pytest.raises(ValueError, match="incorrect minute SELL"):
            audit.check(
                GATE, path, RULES, OHLC, F(1), F(80), wrong, F(99 if wrong == 121000 else 100)
            )
    audit = MinuteAudit(True)
    audit.start(GATE, 3000, True)
    audit.check(GATE, path, RULES, OHLC, F(1), F(80), 121000, F(100))
    x = audit.summary()["total"]
    assert x["periodic_replacements"] == 0 and x["no_cross_minutes"] == 1


def test_takeover_preserves_first_signal_wait_and_checks_earlier_order(tmp_path: Path) -> None:
    path = _tape(tmp_path, (0, 98, 110, 85, 92))
    audit = MinuteAudit(True)
    audit.start(GATE, 0, False)
    audit.start(GATE, 2000, True)
    with pytest.raises(ValueError, match="missed minute SELL"):
        audit.check(GATE, path, RULES, OHLC, F(1), F(100), 3000, F(85))
    audit.start(GATE, 1000, False)
    audit.start(GATE, 2000, True)
    audit.check(GATE, path, RULES, OHLC, F(1), F(100), 3000, F(85))
    x = audit.summary()["gate"]
    assert x["filled_cost_ms"] == "200000"
    assert x["takeovers"] == x["filled_positions"] == 1
    assert x["periodic_replacements"] == 0


def test_censored_open_floor_and_weighted_time(tmp_path: Path) -> None:
    path = _tape(tmp_path, (0, 95, 100, 90, 98), (60000, 85, 90, 80, 86), (180000, 87, 91, 80, 90))
    audit = MinuteAudit(False)
    audit.start(GATE, 0, True)
    audit.start(XT, 0, False)
    audit.check(GATE, path, RULES, OHLC, F(1), F(80), 1000, F(95))
    with pytest.raises(ValueError, match="unchecked pending"):
        audit.summary()
    audit.check(XT, path, dict(RULES, min_cost="100.25"), OHLC, F(1), F(160), 240000, None)
    stats = audit.summary()
    x = stats["total"]
    assert (x["filled_positions"], x["open_positions"]) == (1, 1)
    assert x["within_24h_pct"] == "50"
    assert x["missing_minutes"] == 1 and x["minimum_minutes"] == 2
    assert x["pending"][0]["reason"] == "minimum"
    assert x["pending"][0]["last_limit"] == "101"
    assert F(x["mean_minutes"]) == F(80 * 1000 + 160 * 240000, 240 * MINUTE)
    assert F(x["closed_mean_minutes"]) == F(1, 60)
    assert stats["xt"]["closed_mean_minutes"] is None
    assert stats["htx"]["mean_minutes"] is None
    reported = dict(total=stats.pop("total"), venues=stats)
    audit.reconcile(reported)
    stats["xt"]["open_cost_ms"] = "0"
    with pytest.raises(ValueError, match="wait mismatch on xt"):
        audit.reconcile(reported)


def test_pending_cannot_skip_an_execution_or_move_during_gap(tmp_path: Path) -> None:
    path = _tape(tmp_path, (0, 100, 100, 100, 100), (120000, 75, 80, 75, 78))
    audit = MinuteAudit(True)
    audit.start(XT, 0, True)
    with pytest.raises(ValueError, match="missed SELL"):
        audit.check(XT, path, RULES, OHLC, F(1), F(100), 180000, None)
    audit.start(XT, 0, True)
    audit.check(XT, path, RULES, OHLC, F(1), F(100), 120000, None)
    x = audit.summary()["xt"]
    assert x["pending"][0]["reason"] == "missing"
    assert x["pending"][0]["last_limit"] == "100"


def test_venue_hold_checked_independently_of_sell(tmp_path: Path) -> None:
    bars = _tape(tmp_path, (0, 100, 120, 95, 110))
    sources = {GATE: dict(path=str(bars.filename), records=1, rules=RULES)}
    book = _Book(MINUTE, set())
    book.minute = MinuteAudit(False)
    book.open[GATE] = F(95), F(1), F(), 0
    book.cycles["gate"].peak = book.cycles["gate"].spent = F(95)
    book.strategy = dict(exchange_tp_pct=2)
    book.feed(
        dict(kind="balance_tp_start_v1", timestamp_ms=1000, scope_index=SCOPES.index("gate")),
        sources,
        OHLC,
    )
    with pytest.raises(ValueError, match="BUY before venue exit"):
        book.feed(
            dict(kind="portfolio_phase_v1", at=2000, fills=[["gate:B/USDT", True, "1", "1"]]),
            sources,
            OHLC,
        )
    book.finish(sources, OHLC)
    assert book.minute.summary()["total"]["pending"][0]["reason"] == "no_cross"


def test_minimum_block_boundary_and_first_crossing(tmp_path: Path) -> None:
    # 4096 opens below the exchange floor. The next bar must still be checked.
    path = _tape(
        tmp_path,
        (0, 125, 128, 90, 125),
        *((j * MINUTE, 80, 100, 78, 81) for j in range(1, 4097)),
        (4097 * MINUTE, 99, 101, 95, 99),
    )
    rules = dict(RULES, min_cost="100")
    audit = MinuteAudit(True)
    audit.start(GATE, 3000, True)
    with pytest.raises(ValueError, match="missed SELL"):
        audit.check(GATE, path, rules, OHLC, F(1), F(100), 4098 * MINUTE, None)
    audit.start(GATE, 3000, True)
    audit.check(GATE, path, rules, OHLC, F(1), F(100), 4097 * MINUTE + 1000, F(100))
    x = audit.summary()["total"]
    assert x["minimum_minutes"] == 4096
    assert x["periodic_replacements"] == 1
    assert x["within_24h_pct"] == "0"


def test_buys_on_free_pairs_counted_once_during_outstanding_exit() -> None:
    audit = MinuteAudit(True)
    audit.observe_buy("gate:B", {GATE}, set())
    audit.observe_buy("gate:C", {GATE}, {GATE})
    audit.observe_buy(XT, set(), {GATE})
    rows = audit.summary()
    for key in ("buys_during_venue_exit", "buys_during_global_exit"):
        assert rows["gate"][key] == rows["total"][key] == 1
        assert rows["xt"][key] == 0
    audit.start(GATE, 0, False)
    with pytest.raises(ValueError, match="awaiting TP SELL"):
        audit.observe_buy(GATE, {GATE}, set())
