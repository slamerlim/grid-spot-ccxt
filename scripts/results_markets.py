"""Read a card's market totals and draw just the selected market."""

from __future__ import annotations

from fractions import Fraction as F
from itertools import pairwise
from typing import Any

import pandas as pd  # type: ignore[import-untyped]
import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st

from scripts import results_charts as plots
from scripts.asset_minutes import Position, Source, history_window
from scripts.minute_series import MINUTE
from scripts.results_asset_charts import _utc, add_fills
from scripts.results_minute_charts import Daily, visible_window, zoom_chart

Row = dict[str, Any]
MONEY = {
    "realized_profit": "RP",
    "realized_pnl": "Реализованный PnL",
    "total_pnl": "Общий PnL",
    "spent": "spent",
    "peak": "Пик spent",
}


def table(rows: Row, scope: str, query: str, units: str, peak: F, own: bool) -> pd.DataFrame:
    items = []
    # Native selections use original row indices. Preserve order on a change of units.
    for name, row in sorted(
        rows.items(), key=lambda pair: F(pair[1]["realized_profit"]), reverse=True
    ):
        venue, _, pair = name.partition(":")
        label = f"{venue.upper()} · {pair}"
        if scope != "total" and venue != scope:
            continue
        if query and query.casefold() not in label.casefold():
            continue
        basis = F(row["peak"]) if own else peak
        values: Row = {"market": name, "Биржа · пара": label}
        for key, title in MONEY.items():
            amount = F(row[key])
            if units == "usdt" or key == "peak":
                values[title] = float(amount)
            else:
                values[title] = float(100 * amount / basis) if basis else None
        items.append(dict(values, BUY=row["buy_count"], SELL=row["sell_count"]))
    if not items:
        return pd.DataFrame()
    return pd.DataFrame(items).set_index("market")


def _minute_points(data: Row) -> list[Position]:
    """Sample the ledger at the price chart's four replay phases, keeping every fill."""
    states: list[Position] = data["points"]
    # The ledger starts with the actual opening position, then records every
    # execution and conversion, including multiple changes at the same time.
    points = [states[0]]
    i = 1
    for minute, _ in data["bars"]:
        for phase in range(4):
            stamp = minute + phase * 1000
            while i < len(states) and states[i][0] <= stamp:
                points.append(states[i])
                i += 1
            if points[-1][0] < stamp:
                points.append((stamp, *states[i - 1][1:]))
    points.extend(states[i:])
    return points


def financial(data: Row, market_peak: F, units: str, basis: str, step: int) -> go.Figure:
    money = units == "usdt"
    unit = "USDT" if money else f"% от пика spent {basis}"
    factor = F(1) if money else F(100) / market_peak
    chart = plots.figure(height=365, y_title=unit)
    points = _minute_points(data) if step == MINUTE else data["points"]
    times = [_utc(p[0]) for p in points]
    for column, label, color in (
        (4, "RP", "#17875d"),
        (3, "Реализованный PnL", "#2464CA"),
        (2, "spent", "#8C4BC1"),
    ):
        plots.add_series(
            chart, times, [p[column] * factor for p in points], name=label, color=color, turns=False
        )
    chart.update_traces(line_shape="hv")
    chart.update_layout(margin_t=65)
    return chart


def price_chart(data: Row, market: str, lo: int, hi: int, step: int) -> go.Figure | None:
    bars, fills = data["bars"], data["fills"]
    if not bars and not fills:
        return None
    symbol = market.partition(":")[2]
    chart = plots.figure(height=335, title=f"{symbol} · цена и исполнения", y_title="USDT")
    plots.minute_axis(chart, lo, hi)
    chart.update_layout(
        title_y=0.99,
        title_yanchor="top",
        margin_t=74,
        hovermode="closest",
        hoverdistance=6,
        yaxis_exponentformat="none",
        xaxis_rangeslider_visible=False,
        boxgap=0.2,
        boxgroupgap=0,
    )
    if bars:
        # The first/last UTC bucket may be clipped by a zoom. Use its actual
        # bounds for the candle centre, hover time and visible Y range.
        bounds = [(t, min(hi, t - t % step + step)) for t, _ in bars]
        opening, high, low, close = zip(*(values for _, values in bars), strict=True)
        centers = [(a + b) // 2 for a, b in bounds]
        # Plotly infers width from adjacent centres. For isolated candles one
        # empty slot fixes the spacing without inventing a price in the gap.
        if all(b - a > step for a, b in pairwise(centers)):
            centers.append(centers[-1] + min(step, hi - lo))
            opening, high, low, close = (series + (None,) for series in (opening, high, low, close))
        chart.add_candlestick(
            x=[_utc(t) for t in centers],
            open=opening,
            high=high,
            low=low,
            close=close,
            name="Цена",
            showlegend=True,
            customdata=bounds,
            text=[_utc(a).strftime("%d.%m.%Y %H:%M") for a, _ in bounds],
            hovertemplate=(
                "<b>%{text} UTC · USDT</b>"
                "<br>O · Открытие %{open:.15~g}<br>H · Максимум %{high:.15~g}"
                "<br>L · Минимум %{low:.15~g}<br>C · Закрытие %{close:.15~g}<extra></extra>"
            ),
            increasing=dict(line=dict(color="#17875d", width=1), fillcolor="#17875d"),
            decreasing=dict(line=dict(color="#c74343", width=1), fillcolor="#c74343"),
        )
    add_fills(chart, fills, symbol, size=6)
    return chart


@st.cache_resource(max_entries=5, show_spinner=False)
def _window(source: Source, market: str, a: int, b: int, step: int) -> Row:
    return history_window(source, market, a, b, step)


def _pick_market(frame: pd.DataFrame, key: str) -> str:
    """Use the original row index supplied by Streamlit, including after sorting."""
    result = st.dataframe(
        frame,
        key=key,
        width="stretch",
        height=890,
        row_height=30,
        hide_index=True,
        selection_mode="single-cell",
        selection_default={"selection": {"cells": [(0, "Биржа · пара")]}},
        on_select="rerun",
        column_config={
            "Биржа · пара": st.column_config.TextColumn(pinned=True),
            **{title: st.column_config.NumberColumn(format="%.4f") for title in MONEY.values()},
        },
    )
    cells = result.selection.cells
    # Clearing the cell focus should not switch back to the first market.
    previous_key, market = st.session_state.get("_market_choice", (None, None))
    if cells and 0 <= cells[0][0] < len(frame):
        market = frame.index[cells[0][0]]
    elif previous_key != key or market not in frame.index:
        market = frame.index[0]
    st.session_state["_market_choice"] = (key, market)
    return str(market)


def panel(rows: Row, source: Source, scope: str, daily: Daily, units: str) -> None:
    meta, _ = daily
    start, end = meta["start_ms"], meta["end_ms"]
    peak = F(meta["spent_max"])
    area = "портфеля" if scope == "total" else scope.upper()
    own = False
    search, controls = st.columns([4, 5])
    query = search.text_input(
        "Биржа · пара",
        placeholder="Поиск по бирже или паре",
        key="market_search",
        label_visibility="collapsed",
    ).strip()
    if units == "pct":
        own = (
            controls.radio(
                "Проценты рынка",
                (f"Пик spent {area}", "Пик spent пары"),
                horizontal=True,
                key="market_basis",
                label_visibility="collapsed",
            )
            == "Пик spent пары"
        )
    frame = table(rows, scope, query, units, peak, own)
    if frame.empty:
        st.caption("Нет пар с исполнениями или остатком по выбранным условиям.")
        return
    unit = "%" if units == "pct" else "USDT"
    left, right = st.columns([4, 5])
    with left:
        count = f"{len(frame):,}".replace(",", " ")
        st.caption(
            f"Пар с исполнениями или остатком · {count}　·　{unit}　·　"
            "spent на конец　·　Пик spent в USDT"
        )
        key = f"markets_{source[1]}_{source[2]}_{source[3]}_{scope}_{query}"
        market = _pick_market(frame, key)
    row = rows[market]
    basis = "пары" if own else area
    market_peak = F(row["peak"]) if own else peak

    def show(key: str) -> None:
        def render(lo: int, hi: int, step: int) -> go.Figure | None:
            data = _window(source, market, lo, hi, step)
            if key == "asset_financial":
                return financial(data, market_peak, units, basis, step)
            return price_chart(data, market, lo, hi, step)

        zoom_chart(key, source, scope, start, end, render, market=market)

    with right:
        label = frame.at[market, "Биржа · пара"]
        with st.spinner(f"Загрузка {label}…"):
            data = _window(source, market, start, end, visible_window(start, end, None)[2])
        st.markdown(f"**{label}**　·　BUY {row['buy_count']}　·　SELL {row['sell_count']}")
        if units == "usdt" or market_peak:
            show("asset_financial")
        else:
            st.caption("При нулевом пике spent проценты не определены. Выберите USDT.")
        show("asset_price")
    if data.get("identity_warning"):
        st.warning(
            "После повторного листинга старый остаток не переоценивается по цене нового проекта."
        )
