"""Exact observations and execution-driven state for a single selected spot market."""

from __future__ import annotations

from datetime import UTC, datetime
from fractions import Fraction
from typing import Any

import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st

from scripts import results_charts as plots
from scripts.minute_series import MINUTE

ASSET_KEYS = ("asset_price", "asset_quantity", "asset_spent", "asset_pnl")


def _utc(stamp: int) -> datetime:
    return datetime.fromtimestamp(stamp / 1000, UTC)


def _price(data: dict[str, Any], symbol: str, order: str, lo: int, hi: int) -> go.Figure | None:
    bars, fills = data["bars"], data["fills"]
    if not bars and not fills:
        return None
    title = f"{symbol} · цена и исполнения"
    chart = plots.figure(height=420, title=title, y_title="USDT")
    plots.minute_axis(chart, lo, hi)
    chart.update_layout(hovermode="closest")
    chart.update_xaxes(hoverformat="%d.%m.%Y %H:%M:%S UTC")
    if bars:
        # The four offsets are the replay's phase labels, shared with the fill journal.
        phases = [("ohlc".index(p), p.upper()) for p in order.lower()]
        times: list[datetime | None] = []
        prices: list[float | None] = []
        labels: list[str | None] = []
        previous = prior_group = None
        segment = 0
        slots = data.get("price_slots")
        for n, (stamp, ohlc) in enumerate(bars):
            if slots is None and previous is not None and stamp != previous + MINUTE:
                segment += 1
            # The replay order applies inside a minute only. Over a day the
            # minimum can precede the maximum even in the OHLC replay.
            observations = slots[n] if slots is not None else [(stamp, segment)] * 4
            for offset, (i, label) in sorted(
                enumerate(phases), key=lambda entry: observations[entry[1][0]][0]
            ):
                minute, group = observations[i]
                if previous is not None and group != prior_group:
                    times.append(None)
                    prices.append(None)
                    labels.append(None)
                times.append(_utc(minute + offset * 1000))
                prices.append(ohlc[i])
                labels.append(label)
                previous, prior_group = minute, group
        chart.add_scattergl(
            x=times,
            y=prices,
            text=labels,
            mode="lines+markers" if slots is not None and None in times else "lines",
            marker=dict(size=3, color="#2464CA"),
            name="Цена",
            connectgaps=False,
            line=dict(color="#2464CA", width=plots.METRIC_WIDTH, shape="linear"),
            hovertemplate="%{x|%d.%m.%Y %H:%M} UTC · %{text} · %{y:.15~g} USDT<extra></extra>",
        )
    add_fills(chart, fills, symbol)
    return chart


def add_fills(chart: go.Figure, fills: list[Any], symbol: str, size: int = 10) -> None:
    """Keep execution times and amounts independent of price aggregation."""
    token = symbol.partition("/")[0]
    for side, color, marker in (
        ("BUY", "#17875d", "triangle-up"),
        ("SELL", "#c74343", "triangle-down"),
    ):
        trades = [fill for fill in fills if fill[1] == side]
        if trades:
            add = chart.add_scattergl if len(trades) > 500 else chart.add_scatter
            add(
                x=[_utc(t) for t, *_ in trades],
                y=[float(p) for _, _, p, _ in trades],
                customdata=[[f"{p:.15g}", f"{q:.15g}"] for _, _, p, q in trades],
                name=side,
                mode="markers",
                marker=dict(symbol=marker, size=size, color=color),
                hovertemplate=(
                    "<b>%{fullData.name}</b> · %{x|%d.%m.%Y %H:%M:%S} UTC"
                    "<br>Цена %{customdata[0]} USDT<br>Количество %{customdata[1]} "
                    + token
                    + "<extra></extra>"
                ),
            )


def asset_header(data: dict[str, Any], market: str, order: str, step_ms: int = MINUTE) -> None:
    venue, _, symbol = market.partition(":")
    st.subheader(f"{venue.upper()} · {symbol}")
    if data.get("identity_warning"):
        st.warning(
            "После смены тикера или повторного листинга цена этой пары может относиться "
            "к другому токену. Старый остаток не переоценивается по цене нового проекта."
        )
    st.caption(
        f"Минутных свечей · {data.get('candle_count', len(data['bars']))}. "
        f"Исполнений · {data.get('fill_count', len(data['fills']))}. "
        f"Секунды 00–03 обозначают точки модели {' → '.join(order.upper())} внутри минуты UTC."
    )
    if step_ms > MINUTE:
        st.caption(
            "В обзоре показаны начало, экстремумы и конец интервала по времени наблюдений. "
            "При приближении до минут видны все исполнения."
        )
    if not data["bars"]:
        st.caption("В выбранном окне нет свечей этой пары.")
    if not data["fills"]:
        st.caption("В этом окне нет сделок. Значения могут оставаться неизменными или нулевыми.")
    st.caption(
        "Реализованный PnL включает прибыль и убытки после комиссий. "
        "RP суммирует прибыльные закрытия после комиссий. Обе суммы рассчитаны с начала периода."
    )


def asset_chart(
    data: dict[str, Any],
    market: str,
    order: str,
    lo: int,
    hi: int,
    scope: str,
    peak: Fraction,
    units: str,
    key: str,
    step_ms: int = MINUTE,
) -> go.Figure | None:
    """Build a single market chart so its zoom need not redraw the other three."""
    symbol = market.partition(":")[2]
    if key == "asset_price":
        return _price(data, symbol, order, lo, hi)
    points = data["points"]
    if not points:
        return None
    times = [_utc(row[0]) for row in points]
    money = units == "usdt"
    basis = "портфеля" if scope == "total" else scope.upper()
    unit = "USDT" if money else f"% от пика spent {basis} за период"
    title, axis, lines = {
        "asset_quantity": (
            "Открытая позиция",
            symbol.partition("/")[0],
            ((1, "Количество", "#2464CA"),),
        ),
        "asset_spent": ("spent", unit, ((2, "spent", "#8C4BC1"),)),
        "asset_pnl": (
            "Реализованный PnL и накопленная прибыль",
            unit,
            ((3, "Реализованный PnL", "#2464CA"), (4, "RP", "#17875d")),
        ),
    }[key]
    if key != "asset_quantity" and not money and not peak:
        return None
    factor = Fraction(1) if money or key == "asset_quantity" else Fraction(100) / peak
    chart = plots.figure(height=300, title=title, y_title=axis)
    plots.minute_axis(chart, lo, hi)
    chart.update_xaxes(hoverformat="%d.%m.%Y %H:%M:%S UTC")
    for i, name, color in lines:
        plots.add_series(
            chart,
            times,
            [row[i] * factor for row in points],
            name=name,
            color=color,
            showlegend=len(lines) > 1,
            turns=False,
        )
    chart.update_traces(line_shape="hv")
    return chart


def asset_charts(
    data: dict[str, Any],
    market: str,
    order: str,
    lo: int,
    hi: int,
    scope: str,
    peak: Fraction,
    units: str,
    step_ms: int = MINUTE,
) -> None:
    asset_header(data, market, order, step_ms)
    for key in ASSET_KEYS:
        if key == "asset_quantity" and not data["points"]:
            st.caption("Нет данных о состоянии позиции.")
            break
        if key == "asset_spent" and units == "pct" and not peak:
            st.caption("Пик spent равен нулю. Денежные показатели пары доступны в USDT.")
            break
        chart = asset_chart(data, market, order, lo, hi, scope, peak, units, key, step_ms)
        if chart is not None:
            plots.numeric_chart(chart, key, chart.layout.title.text)
