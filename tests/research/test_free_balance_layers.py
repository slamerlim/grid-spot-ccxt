"""Preserve native balances and distinguish a transient SELL from frozen inventory."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import research_sweep as run
from scripts.free_balance_layers import free_window, read_layers, write_layers
from scripts.research_daily import publish
from scripts.results_accounting import DAY, METRICS, BarValues
from scripts.results_balance_chart import balance_chart
from scripts.results_daily import read_days
from tests.research.test_delist_execution import calendar
from tests.research.test_independent_minute_tp import MIN, independent
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_tp_fast_replay import engine as engine
from tests.research.test_tp_fast_replay import recover

UID = "a" * 32
SHA = "b" * 64


def _bar(high: int, close: int) -> tuple[BarValues, ...]:
    return tuple(
        ("0", str(high), "0", str(close)) if m == "base_cost_free" else ("0", "0", "0", "0")
        for m in METRICS
    )


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_native_replacement_and_stop_survive_restart(
    engine: Path, tmp_path: Path, order: str
) -> None:
    market = source(tmp_path / "in", "gate", "A", [100, 89, 79, 77, 76, 73])
    plan = dict(
        independent(tmp_path, [market]),
        delistings_v1=calendar(market, block=3, stop=4),
        intraminute_order_v1=order,
    )
    job = tmp_path / "full"
    frame = run.engine_run(engine, plan, job)["summary"]["configurations"][0]
    recover(engine, tmp_path, plan, frame, 5)
    raw = job / "engine/series.bin"
    assert (tmp_path / "resumed/engine/series.bin").read_bytes() == raw.read_bytes()
    fills = frame["trade_hash"]
    root = tmp_path / "daily"
    bind = {frame["id"]: dict(uid=UID, source=SHA, trade_hash=fills)}
    publish(root, dict(test=True), [frame], raw, bind, lambda: None)
    for scope in ("total", "gate"):
        stats = dict(spent_max=frame["balances"]["total"]["spent_max"], rp="0")
        entry = read_days(root, UID, SHA, fills, scope, stats)
        assert entry is not None
        meta, bars = entry
        doc = meta["free_layers"]
        data = free_window(doc, bars, START, START + 6 * MIN, DAY)
        # The first BUY is not a replacement. Peak is the larger of two
        # confirmed replacements at market value. Cancellation alone has none.
        assert data["replacements"] == [(START + 2 * MIN, F(237))]
        assert data["stopped"][0][1] == 231
        assert data["remaining"][0][1] == 0
        assert doc["stopped"] == [[START + 4 * MIN, "231"]]
        assert not doc["partial_replacements"]
        # The first minute peak is absent from the daily overview. Verify
        # both a one-minute zoom and a clipped daily boundary retrieve it.
        for step, first in ((MIN, START + MIN), (DAY, START)):
            window = free_window(doc, [(first, _bar(178, 0))], START + MIN, START + 2 * MIN, step)
            assert window["replacements"] == [(START + MIN, F(178))]
            assert window["stopped"][0][1] == 0


def test_archive_joins_scope_fills_and_publication_and_preserves_raw_chart(tmp_path: Path) -> None:
    key = tmp_path, UID, SHA, "hash", "total"
    assert read_layers(*key) is None
    write_layers(
        *key,
        replacements=[(MIN + 1000, F(3, 2)), (2 * MIN + 1000, F(7, 3))],
        stopped=[(0, F(2)), (DAY, F())],
        partial_replacements=True,
    )
    assert read_layers(tmp_path, UID, SHA, "hash", "gate") is None
    with pytest.raises(ValueError, match="wrong free-balance"):
        read_layers(tmp_path, UID, SHA, "changed", "total")
    doc = read_layers(*key)
    assert doc
    bars = [(0, _bar(5, 3)), (DAY, _bar(3, 1))]
    fig = balance_chart(bars, F(), F(10), "pct", metric="base_cost_free", free_layers=doc)
    total, stopped, other, peaks = fig.data
    assert list(total.y) == [0, 50, 0, 30, 0, 30, 0, 10]
    assert list(stopped.y) == [20, 0]
    assert list(other.y) == [10, 10]
    assert list(peaks.y) == [float(F(70, 3))]
    assert "после докупки" in fig.layout.meta["freeCaption"]
    zoom = free_window(doc, [(MIN, _bar(5, 3))], MIN, MIN * 2, MIN)
    assert zoom["replacements"] == [(MIN + 1000, F(3, 2))]
    assert zoom["stopped"][0][1] == 2  # carried from before the view
    close = balance_chart(
        bars,
        F(),
        F(10),
        "usdt",
        metric="base_cost_free",
        free_layers=doc,
        edges=frozenset(["close"]),
    )
    assert len(close.data) == 3
    assert list(close.data[0].y) == [3, 1]
    assert list(close.data[1].y) == [2, 0]


def test_no_invented_reasons_for_missing_or_inconsistent_data(tmp_path: Path) -> None:
    key = tmp_path, UID, SHA, "hash", "total"
    with pytest.raises(ValueError, match="unordered"):
        write_layers(*key, replacements=[(MIN, F(2)), (MIN, F(3))], stopped=None)
    for doc in (None, {"invalid": True}, {"replacements": None, "stopped": [[0, "6"]]}):
        chart = balance_chart(
            [(0, _bar(5, 4))], F(), F(1), "usdt", metric="base_cost_free", free_layers=doc
        )
        assert len(chart.data) == 1
        assert list(chart.data[0].y) == [0, 5, 0, 4]
        assert chart.layout.meta["freeCaption"]
