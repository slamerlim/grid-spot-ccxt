from datetime import UTC, datetime, timedelta
from fractions import Fraction as F
from inspect import unwrap
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
import streamlit as st

from scripts import results_accounting_view as accounts
from scripts import results_gallery_view as view
from scripts import results_minute_charts as zoom
from scripts.results_accounting import DAY, METRICS

M = view.MINUTE
START = 1_730_419_200_000
MID = START + DAY
DAY_TWO = datetime.fromtimestamp(MID // 1000, UTC)
SOURCE = (Path("/sample/study"), "b" * 64, "P12", "12-olhc")


def _values(before: int, after: int) -> tuple[tuple[F, ...], ...]:
    zero = (F(),) * 4
    asset = (F(10),) * 4
    change = (F(before), F(max(before, after) + 1), F(min(before, after)), F(after))
    cash = tuple(F(90) + v for v in change)
    return change, change, cash, cash, zero, asset, zero, asset, asset


def _fixture() -> tuple[tuple[view.Row, list[Any]], view.Row]:
    # Venue enters the universe at 23:59 UTC. Two more minutes the following day.
    meta = dict(
        start_ms=MID - M,
        end_ms=MID + 2 * M,
        capital="100",
        spent_max="50",
        daily_profit=[F(8), F(4)],
    )
    days = [(START, _values(0, 6)), (MID, _values(6, 7))]
    minutes = dict(
        bars=[(MID - M, _values(0, 6)), (MID, _values(6, 3)), (MID + M, _values(3, 7))],
        profit=[F(8), F(0), F(4)],
        buys=[1, 0, 2],
        sells=[2, 1, 1],
    )
    return (meta, days), minutes


@pytest.mark.parametrize("available", [True, False])
def test_minute_source_bound_to_card_and_order(available: bool) -> None:
    db = Mock()
    db.execute.return_value.fetchone.return_value = ("/sample/study/results.json", SOURCE[1])
    with patch("scripts.minute_series.has_minutes", return_value=available) as has:
        row = dict(study="study", cid="P12", price_order="olhc")
        assert view.card_sources(db, row, 12) == ((SOURCE, SOURCE) if available else (None, None))
        has.assert_called_once_with(*SOURCE)


def test_window_clips_to_venue_coverage_and_refuses_data_from_other_runs() -> None:
    daily, data = _fixture()
    data.update(previous_close=None, prefix_profit=F())
    zoom._detail.clear()
    with patch("scripts.minute_series.read_chart_window", return_value=data) as load:
        lo, hi, step = zoom.visible_window(MID - M, MID + 2 * M, {"lo": START, "hi": MID + DAY})
        window = zoom.chart_window(SOURCE, "xt", daily, lo, hi, step)
        load.assert_called_once_with(*SOURCE, "xt", MID - M, MID + 2 * M, F(100), M)
        assert window["initial_profit"] == window["previous_close"] == 0
        assert len(window["bars"]) == 3
        zoom.chart_window(SOURCE, "xt", daily, lo, hi, step)
        assert load.call_count == 1
        with pytest.raises(ValueError, match="вне периода"):
            zoom.chart_window(SOURCE, "xt", daily, lo - M, hi, step)
        data["profit"][2] += F(1, 10**30)
        zoom._detail.clear()
        with pytest.raises(ValueError, match="итогами дня"):
            zoom.chart_window(SOURCE, "xt", daily, lo, hi, step)
        data["profit"][2] = F(4)
        data["bars"][2] = (MID + M, _values(3, 9))
        zoom._detail.clear()
        with pytest.raises(ValueError, match="итогами дня"):
            zoom.chart_window(SOURCE, "xt", daily, lo, hi, step)
    zoom._detail.clear()


def test_minutes_through_full_history_and_clipped_boundaries() -> None:
    end = START + 730 * DAY
    for value in (None, {}, {"hi": True, "lo": 0}, {"lo": end, "hi": end + M}):
        assert zoom.visible_window(START, end, value) == (START, end, DAY)
    for days, step in ((730, DAY), (100, 60 * M), (28, 15 * M), (8, 5 * M), (3, M)):
        assert zoom.visible_window(START, end, {"lo": START + 1, "hi": START + days * DAY - 1}) == (
            START,
            START + days * DAY,
            step,
        )
    daily, data = _fixture()
    selected = {k: v[-1:] for k, v in data.items()}
    selected.update(prefix_profit=F(0), previous_close=F(3))
    with patch.object(zoom, "_detail", return_value=selected):
        part = zoom.chart_window(SOURCE, "xt", daily, MID + M, MID + 2 * M, M)
        assert part["initial_profit"] == 8 and part["previous_close"] == 3
        assert (
            accounts.pnl_changes(
                part["bars"],
                MID - M,
                MID + M,
                MID + 2 * M,
                M,
                metric="rp",
                previous_close=part["previous_close"],
            )[0][-1]
            == 4
        )
        selected["bars"] = [(MID, _values(3, 7))]
        with patch.object(zoom, "_counts", return_value={"buys": [1, 2], "sells": [2, 2]}):
            clipped = zoom.chart_window(SOURCE, "xt", daily, MID + M, MID + 2 * M, DAY, fills=True)
        assert clipped["sells"] == [1] and clipped["initial_profit"] == 8
        assert clipped["previous_close"] == 3
        assert daily[1][1][1] == _values(6, 7)


@pytest.mark.parametrize("zoomed", [False, True])
def test_minute_panel_includes_all_ohlc_and_exact_tp_counts_and_preserves_profit(
    zoomed: bool,
) -> None:
    daily, data = _fixture()
    events = [
        dict(scope="XT", minute=DAY_TWO),
        dict(scope="XT", minute=DAY_TWO),
        dict(scope="GATE", minute=DAY_TWO + timedelta(minutes=1)),
        dict(scope="Портфель", minute=DAY_TWO + timedelta(minutes=1)),
    ]
    if zoomed:
        data = {k: v[1:] for k, v in data.items()}
    data.update(prefix_profit=F(), previous_close=None)
    request = {"lo": MID, "hi": MID + 2 * M, "hidden": ["quote_used"]} if zoomed else None
    zoom._detail.clear()
    with (
        patch.object(zoom, "zoom_chart", unwrap(zoom.zoom_chart)),
        patch.object(zoom, "_zoom", return_value=Mock(window=request)),
        patch("scripts.minute_series.read_chart_window", return_value=data) as load,
        patch.object(st, "radio", return_value="Изменение с начала окна") as display,
        patch.object(st, "plotly_chart") as draw,
        patch("scripts.results_tp_overlay._tp_detail") as js,
    ):
        zoom.panels(
            SOURCE,
            daily,
            "xt",
            "usdt",
            events,
            ["xt", "gate"],
            frozenset(("open", "high", "low", "close")),
            True,
            True,
        )
        load.assert_called_once_with(
            *SOURCE, "xt", MID if zoomed else MID - M, MID + 2 * M, F(100), M
        )
        js.assert_not_called()
        assert [c.args[0] for c in display.call_args_list] == ["Спотовые балансы"]
        charts = {c.kwargs["key"]: c.args[0] for c in draw.call_args_list}
        assert len(charts) == 16
        overview = charts["plot_daily_overview"]
        assert len(overview.data) == 9
        assert overview.data[0].y == (
            (0, 1, -3, -3, -3, 2, -3, 1) if zoomed else (0, 7, 0, 6, 6, 7, 3, 3, 3, 8, 3, 7)
        )
        assert "баланс 107 USDT" in overview.data[0].text[-1]
        if zoomed:
            assert overview.data[3].visible == "legendonly"
        for key, fig in charts.items():
            assert fig.layout.xaxis.range == (
                DAY_TWO if zoomed else DAY_TWO - timedelta(minutes=1),
                DAY_TWO + timedelta(minutes=2),
            )
            assert fig.layout.meta["step"] == M
            if key in {f"plot_daily_{m}" for m in METRICS} | {
                "plot_daily_overview",
                "plot_profit_cumulative",
                "plot_profit_daily",
            }:
                assert [t.x[0] for t in fig.data if t.yaxis == "y2"] == [
                    DAY_TWO,
                    DAY_TWO + timedelta(minutes=1),
                ]
        assert "plot_daily_rp_change" not in charts
        pnl = charts["plot_daily_rp"]
        assert pnl.layout.title.text == "Реализованный PnL"
        assert pnl.layout.yaxis.title.text == "USDT"
        assert pnl.data[0].mode == "lines"
        assert pnl.data[0].y == (
            (6, 7, 3, 3, 3, 8, 3, 7) if zoomed else (0, 7, 0, 6, 6, 7, 3, 3, 3, 8, 3, 7)
        )
        assert charts["plot_profit_cumulative"].data[0].y == (
            (8, 8, 12) if zoomed else (0, 8, 8, 12)
        )
        assert charts["plot_profit_daily"].data[0].y == ((0, 4) if zoomed else (8, 0, 4))
        assert charts["plot_profit_daily"].data[0].width == M
        assert charts["plot_daily_global_tp"].data[0].y[-2:] == (0, 1)
        assert charts["plot_daily_venue_tp"].data[0].y[-2:] == (2, 0)
        assert {t.name: t.y[-2:] for t in charts["plot_minute_fills"].data if t.type == "bar"} == {
            "BUY": (0, 2),
            "SELL": (1, 1),
        }
    zoom._detail.clear()


def test_full_history_uses_daily_overview_and_clips_partial_bars_to_observed_time() -> None:
    start, end = START + M, START + 730 * DAY
    bars = [(START + i * DAY, _values(i, i + 1)) for i in range(730)]
    meta = dict(
        start_ms=start, end_ms=end, capital="100", spent_max="50", daily_profit=[F(1)] * 730
    )
    daily = meta, bars
    with (
        patch.object(zoom, "zoom_chart", unwrap(zoom.zoom_chart)),
        patch.object(zoom, "_zoom", return_value=Mock(window=None)),
        patch.object(zoom, "_detail") as details,
        patch.object(zoom, "_counts", return_value=dict(buys=[2] * 730, sells=[1] * 730)) as counts,
        patch.object(st, "radio", return_value="Абсолютные балансы"),
        patch.object(st, "plotly_chart") as draw,
    ):
        zoom.panels(
            SOURCE, daily, "total", "pct", [], ["xt"], frozenset(("low", "close")), True, True
        )
    details.assert_not_called()
    counts.assert_called_once_with(SOURCE, "total", start, end, "100")
    charts = {c.kwargs["key"]: c.args[0] for c in draw.call_args_list}
    assert len(charts) == 16
    assert len({fig.layout.meta["minuteZoom"] for fig in charts.values()}) == 16
    for fig in charts.values():
        assert fig.layout.xaxis.range == (zoom._utc(start), zoom._utc(end))
        assert fig.layout.meta["step"] == DAY
    assert len(charts["plot_daily_overview"].data[0].y) == 1460
    pnl = charts["plot_daily_rp"]
    assert pnl.layout.yaxis.title.text == "% от пика spent за период"
    assert len(pnl.data[0].y) == 1460
    assert pnl.data[0].y[-2:] == (1458, 1460)
    assert charts["plot_profit_cumulative"].data[0].y[-1] == 1460
    assert charts["plot_profit_daily"].data[0].width[0] == DAY - M
    assert sum(charts["plot_minute_fills"].data[0].y) == 1460


def test_monthly_signals_drill_down_to_distinct_counts_in_a_single_minute() -> None:
    signal = dict(months=[START, START + 30 * DAY], global_tp=[1, 0], venues={"xt": [2, 0]})
    events = [dict(scope=v, minute=DAY_TWO) for v in ("XT", "XT", "Портфель")]
    for request in (None, dict(lo=MID, hi=MID + M)):
        with (
            patch.object(zoom, "zoom_chart", unwrap(zoom.zoom_chart)),
            patch.object(zoom, "_zoom", return_value=Mock(window=request)),
            patch.object(st, "plotly_chart") as draw,
        ):
            zoom.monthly_signals(SOURCE, signal, events)
        figures = [c.args[0] for c in draw.call_args_list]
        assert [fig.data[0].y for fig in figures] == (
            [(1, 0), (2, 0)] if request is None else [(1,), (2,)]
        )
        if request:
            assert all(
                fig.layout.xaxis.range == (DAY_TWO, DAY_TWO + timedelta(minutes=1))
                for fig in figures
            )


def test_checked_supplement_keeps_other_cards_on_their_original_resolution(tmp_path: Path) -> None:
    from scripts import minute_series as ms

    root, original, extra = tmp_path / "study", "a" * 64, "b" * 64
    link = ms._folder(root, original).with_suffix(".supplement.msgpack.zst")
    link.parent.mkdir(parents=True)
    db = Mock()
    db.execute.return_value.fetchone.return_value = (str(root / "results.json"), original)
    row = dict(study="study", cid="item", price_order="ohlc")
    doc = dict(
        format="grid-minute-supplement-v1", source=original, cases={"24-ohlc": {"item": extra}}
    )
    ms._index_file(link, doc)
    with patch.object(ms, "has_minutes", side_effect=lambda _, digest, *__: digest == extra):
        minutes = (root, extra, "item", "24-ohlc")
        assert view.card_sources(db, row, 24) == (minutes, minutes)
        assert view.card_sources(db, row, 12) == (None, None)
        assert view.card_sources(db, dict(row, cid="other"), 24) == (None, None)
        assert view.card_sources(db, dict(row, price_order="olhc"), 24) == (None, None)
        from scripts import market_overview

        markets = market_overview.directory(root, original)
        markets.mkdir(parents=True)
        (markets / market_overview.INDEX).touch()
        assert view.card_sources(db, row, 24) == (minutes, (root, original, "item", "24-ohlc"))
        assert view.card_sources(db, row, 12) == (None, (root, original, "item", "12-ohlc"))
    with pytest.raises(ValueError, match="invalid minute supplement"):
        view.card_sources(db, row, 24)
    link.unlink()
    ms._index_file(link, dict(doc, source=extra))
    with pytest.raises(ValueError, match="unrelated minute supplement"):
        view.card_sources(db, row, 24)
