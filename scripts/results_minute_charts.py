"""Independent Plotly zoom windows backed by the same verified minute tape."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st

from scripts import minute_series
from scripts import results_accounting_view as av
from scripts import results_charts as plots
from scripts.minute_series import MINUTE
from scripts.results_accounting import DAY, METRICS
from scripts.results_balance_chart import balance_chart
from scripts.results_realised_chart import profit_figure
from scripts.results_tp_overlay import tp_layers

Source = tuple[Path, str, str, str]
Row = dict[str, Any]
Daily = tuple[Row, list[Any]]
_zoom = st.components.v2.component(
    "grid_minute_zoom",
    js=Path(__file__).with_suffix(".js").read_text(encoding="utf-8"),
)

_update = st.components.v2.component(
    "grid_window_update",
    js=Path(__file__).with_name("results_window_update.js").read_text(encoding="utf-8"),
)


def visible_window(start: int, end: int, request: Any) -> tuple[int, int, int]:
    """Only aligned minutes inside the current verified scope can be requested."""
    lo, hi = start, end
    if isinstance(request, dict):
        a, b = request.get("lo"), request.get("hi")
        if type(a) is int and type(b) is int and max(start, a) < min(end, b):
            lo = max(start, a - a % MINUTE)
            hi = min(end, b + (-b) % MINUTE)
    for days, minutes in ((3, 1), (14, 5), (45, 15), (120, 60)):
        if hi - lo <= days * DAY:
            return lo, hi, minutes * MINUTE
    return lo, hi, DAY


@st.cache_resource(max_entries=6, show_spinner=False)
def _detail(
    source: Source, scope: str, lo: int, hi: int, capital: str, step: int
) -> Mapping[str, Any]:
    data = minute_series.read_chart_window(*source, scope, lo, hi, Fraction(capital), step)
    return MappingProxyType({k: tuple(v) if isinstance(v, list) else v for k, v in data.items()})


@st.cache_data(max_entries=24, show_spinner=False)
def _counts(source: Source, scope: str, start: int, end: int, capital: str) -> Row:
    return minute_series.read_daily_activity(*source, scope, start, end, Fraction(capital))


def chart_window(
    source: Source, scope: str, daily: Daily, lo: int, hi: int, step: int, *, fills: bool = False
) -> Row:
    """Keep the cumulative baseline and the actual preceding close across UTC boundaries."""
    meta, days = daily
    start, end = meta["start_ms"], meta["end_ms"]
    if not start <= lo < hi <= end or lo % MINUTE or hi % MINUTE:
        raise ValueError("Окно вне периода расчёта")
    first = (lo - days[0][0]) // DAY
    last = (hi - 1 - days[0][0]) // DAY
    gains = meta.get("daily_profit")
    if gains is None or len(gains) != len(days):
        raise ValueError("Нет проверенной разбивки накопленной прибыли")
    previous = Fraction(days[first - 1][1][METRICS.index("rp")][3]) if first else Fraction()
    initial = sum(gains[:first], Fraction())
    capital = meta["capital"]
    if step < DAY:
        data = _detail(source, scope, lo, hi, capital, step)
        # Check every complete day included in the detailed request.
        for i in range(first, last + 1):
            stamp, values = days[i]
            if max(start, stamp) < lo or min(end, stamp + DAY) > hi:
                continue
            left = max(0, (stamp - data["bars"][0][0]) // step)
            right = (min(hi, stamp + DAY) - 1 - data["bars"][0][0]) // step + 1
            if sum(data["profit"][left:right]) != gains[i] or any(
                v[3] != Fraction(d[3])
                for v, d in zip(data["bars"][right - 1][1], values, strict=True)
            ):
                raise ValueError("Минутные результаты расходятся с итогами дня")
        return dict(
            data,
            initial_profit=initial + data["prefix_profit"],
            previous_close=previous if data["previous_close"] is None else data["previous_close"],
        )
    # Reuse the saved daily extrema for complete days. Only the two boundary
    # days can contain observations outside the current viewport.
    result = dict(
        bars=days[first : last + 1],
        profit=gains[first : last + 1],
        previous_close=previous,
        initial_profit=initial,
    )
    if fills:
        for field, counts in _counts(source, scope, start, end, capital).items():
            if len(counts) != len(days):
                raise ValueError("Количество дней с данными об исполнениях не совпадает")
            result[field] = counts[first : last + 1]
    for i in sorted({first, last}):
        stamp = days[i][0]
        a, b = max(stamp, lo), min(stamp + DAY, hi)
        if a == max(stamp, start) and b == min(stamp + DAY, end):
            continue
        partial = _detail(source, scope, a, b, capital, DAY)
        for field in ("bars", "profit", "buys", "sells"):
            if field in result:
                result[field][i - first] = partial[field][0]
        if i == first:
            result["initial_profit"] += partial["prefix_profit"]
            if partial["previous_close"] is not None:
                result["previous_close"] = partial["previous_close"]
    return result


def _utc(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


def zoom_chart(
    key: str,
    source: Source,
    scope: str,
    start: int,
    end: int,
    render: Callable[[int, int, int], go.Figure | None],
    *,
    market: str = "",
) -> None:
    """Only the chart that received the gesture is redrawn."""
    identity = hashlib.sha256(repr((source, scope, key, market)).encode()).hexdigest()
    # Streamlit hashes the figure data into st.plotly_chart's widget ID. Mount
    # it outside the fragment so navigating a time range never replaces the plot.
    mounted = False
    live = st.runtime.exists()

    def refresh() -> go.Figure | None:
        fig = _window_figure(identity, key, start, end, render, market)
        if live:
            payload = None
            if mounted and fig is not None:
                plots.prepare_chart(fig)
                payload = fig.to_json()
            # Keep the same fragment layout on the initial draw and every zoom.
            _update(data=payload, key=f"apply_{identity}", height=0)
        return fig

    chart = st.fragment(refresh)() if live else refresh()
    if chart is not None:
        plots.draw_chart(chart, key=f"plot_{key}")
        mounted = True


def _window_figure(
    identity: str,
    key: str,
    start: int,
    end: int,
    render: Callable[[int, int, int], go.Figure | None],
    market: str,
) -> go.Figure | None:
    state = _zoom(
        data=dict(id=identity, start=start, end=end),
        key=f"minute_zoom_{identity}",
        height=0,
        on_window_change=lambda: None,
    )
    request = state.window
    lo, hi, step = visible_window(start, end, request)
    try:
        chart = render(lo, hi, step)
    except (OSError, ValueError):
        st.error("Не удалось прочитать или сверить данные графика за выбранный интервал.")
        chart = None
    if chart is None:
        if (lo, hi) == (start, end):
            return None
        # Even an empty zoom (e.g. an unlisted asset) needs an axis for reset.
        chart = plots.figure()
        chart.add_scatter(x=[_utc(lo), _utc(hi)], y=[None, None], showlegend=False)
    interval = "сутки" if step == DAY else f"{step // MINUTE} мин"
    if chart.layout.meta.get("monthly"):
        interval = "месяц"
    st.caption(
        f"{_utc(lo):%d.%m.%Y %H:%M} — {_utc(hi - MINUTE):%d.%m.%Y %H:%M} UTC · интервал {interval}"
    )
    plots.minute_axis(chart, lo, hi)
    chart.update_layout(
        meta=dict(chart.layout.meta, minuteZoom=identity, panel=key, lo=lo, hi=hi, step=step)
    )
    chart.update_xaxes(minallowed=_utc(start), maxallowed=_utc(end))
    if chart.layout.meta.get("monthly"):
        chart.update_xaxes(hoverformat="%m.%Y UTC")
    elif step == DAY and not market:
        chart.update_xaxes(hoverformat="%d.%m.%Y UTC")
    if isinstance(request, dict) and isinstance(request.get("hidden"), list):
        for trace in chart.data:
            if trace.name in request["hidden"]:
                trace.visible = "legendonly"
    title = (
        "RP, реализованный PnL и spent"
        if key == "asset_financial"
        else "Equity и спотовые балансы по минутам"
    )
    if not st.runtime.exists():
        return chart
    return plots.scale_picker(
        chart, key, chart.layout.title.text or title, plots.series_minimum(chart)
    )


def _events(events: list[Row], scope: str, lo: int, hi: int) -> list[tuple[int, str]]:
    return [
        (t, e["scope"])
        for e in events
        if lo <= (t := int(e["minute"].timestamp()) * 1000) < hi
        and (scope == "total" or e["scope"] in ("Портфель", scope.upper()))
    ]


def monthly_signals(source: Source, signal: Row, events: list[Row]) -> None:
    """Keep both monthly summaries, drilling down to their verified individual signals."""
    months = signal["months"]
    start, end = months[0], av._bucket_end(months[-1], None)

    def show(key: str, title: str, series: dict[str, list[int]], detail: str) -> None:
        def render(lo: int, hi: int, step: int) -> go.Figure:
            if (lo, hi) != (start, end):
                return _activity(detail, lo, hi, step, "total", events, list(signal["venues"]))
            fig = plots.figure(height=342, title=title, y_title="Сигналов")
            fig.update_layout(meta=dict(fig.layout.meta, monthly=True))
            times = [_utc((a + b) // 2) for a, b in zip(months, [*months[1:], end], strict=True)]
            for name, values in series.items():
                plots.add_series(
                    fig,
                    times,
                    values,
                    name=name,
                    color=None if len(series) > 1 else "#18796f",
                    showlegend=len(series) > 1,
                    kind="bar" if detail == "daily_global_tp" else "line",
                )
            return fig

        zoom_chart(key, source, "total", start, end, render)

    show(
        "archive_global_tp",
        "Сигналы глобального TP",
        {"Глобальный TP": signal["global_tp"]},
        "daily_global_tp",
    )
    show(
        "monthly_venue_tp",
        "Сигналы биржевого TP",
        {v.upper(): values for v, values in signal["venues"].items()},
        "daily_venue_breakdown",
    )


def _activity(
    key: str,
    lo: int,
    hi: int,
    step: int,
    scope: str,
    events: list[Row],
    venues: list[str],
    data: Row | None = None,
) -> go.Figure:
    ticks = range(lo - lo % step, hi, step)
    widths = [min(hi, t + step) - max(t, lo) for t in ticks]
    times = [_utc(max(t, lo) + width // 2) for t, width in zip(ticks, widths, strict=True)]
    breakdown = key == "daily_venue_breakdown"
    series = {}
    if data is not None:
        title = "Исполненные BUY и SELL"
        series = {"BUY": data["buys"], "SELL": data["sells"]}
    else:
        selected = _events(events, "total" if breakdown else scope, lo, hi)
        if breakdown:
            title = "Биржевые TP по биржам"
            counted = Counter((t - t % step, name) for t, name in selected if name != "Портфель")
            series = {v.upper(): [counted[t, v.upper()] for t in ticks] for v in venues}
        else:
            portfolio = key == "daily_global_tp"
            name = "все биржи" if scope == "total" else scope.upper()
            title = "Глобальный TP" if portfolio else f"Биржевой TP · {name}"
            counts = Counter(t - t % step for t, n in selected if (n == "Портфель") == portfolio)
            series = {title: [counts[t] for t in ticks]}
    fig = plots.figure(height=342, title=title, y_title="Исполнений" if data else "Сигналов")
    for label, values in series.items():
        if len(values) != len(times):
            raise ValueError("Неполные счётчики графика")
        plots.add_series(
            fig,
            times,
            values,
            name=label,
            color="#18796f" if len(series) == 1 else None,
            kind="line" if breakdown else "bar",
            showlegend=len(series) > 1,
        )
    if not breakdown:
        # Two grouped bars must fit into the same UTC bucket.
        fig.update_traces(width=[w * 0.8 / len(series) for w in widths], selector=dict(type="bar"))
    return fig


def financial_figure(
    key: str,
    data: Row,
    meta: Row,
    units: str,
    edges: frozenset[str],
    signals: list[go.Scatter],
    lo: int,
    hi: int,
    step: int,
) -> go.Figure | None:
    peak = Fraction(meta["spent_max"])
    bars = data["bars"]
    if key.startswith("profit_"):
        return profit_figure(
            [t for t, _ in bars],
            data["profit"],
            peak,
            units == "usdt",
            key.removeprefix("profit_"),
            step,
            data["initial_profit"],
            signals=signals,
            bounds=(lo, hi),
        )
    overview = key == "daily_overview"
    metric = None if overview else key.removeprefix("daily_")
    change = (
        overview
        and st.radio(
            "Спотовые балансы",
            ("Изменение с начала окна", "Абсолютные балансы"),
            index=1,
            horizontal=True,
            label_visibility="collapsed",
            key="balance_display",
        )
        == "Изменение с начала окна"
    )
    fig = balance_chart(
        bars,
        Fraction(meta["capital"]),
        peak,
        units,
        edges=edges,
        signals=signals,
        step_ms=step,
        bounds=(lo, hi),
        metric=metric,
        changes=change,
        free_layers=meta.get("free_layers"),
    )
    if note := fig.layout.meta.get("freeCaption"):
        st.caption(note)
    if metric:
        fig.update_layout(title=av.MONEY[metric])
    return fig


def panels(
    source: Source,
    daily: Daily,
    scope: str,
    units: str,
    events: list[Row] | None,
    venues: list[str],
    edges: frozenset[str],
    venue: bool,
    portfolio: bool,
) -> None:
    meta, _ = daily
    start, end = meta["start_ms"], meta["end_ms"]

    def render(key: str, lo: int, hi: int, step: int) -> go.Figure | None:
        if key in ("daily_global_tp", "daily_venue_tp", "daily_venue_breakdown"):
            return _activity(key, lo, hi, step, scope, events or [], venues)
        fills = key == "minute_fills"
        data = chart_window(source, scope, daily, lo, hi, step, fills=fills)
        if fills:
            return _activity(key, lo, hi, step, scope, [], venues, data)
        selected = _events(events or [], scope, lo, hi)
        if key == "daily_overview" and events is not None:
            count = sum(name == "Портфель" for _, name in selected)
            st.caption(f"Биржевой TP × {len(selected) - count} · Глобальный TP × {count}")
        signals = tp_layers(
            events or [],
            [t for t, _ in selected],
            scope,
            venue=venue,
            portfolio=portfolio,
            minute=True,
        )
        return financial_figure(key, data, meta, units, edges, signals, lo, hi, step)

    def show(key: str) -> None:
        zoom_chart(key, source, scope, start, end, lambda lo, hi, step: render(key, lo, hi, step))

    if units == "usdt" or Fraction(meta["spent_max"]):
        if edges:
            show("daily_overview")
        else:
            st.info("Выберите хотя бы одно значение интервала для графиков балансов, PnL и spent.")
        for metric in (*av.PRIMARY_CHARTS, *(k for k in av.SPOT_BALANCES if k != "spent")):
            if edges:
                if metric == "quote_total":
                    st.subheader("Балансы", anchor="balances")
                show("daily_" + metric)
            if metric == "rp":
                show("profit_cumulative")
                show("profit_daily")
    show("minute_fills")
    if events is not None:
        st.subheader("Сигналы TP")
        st.caption(
            "Каждый сигнал учитывается один раз в момент начала выхода. "
            "Замена заявки и последующие SELL счётчики не увеличивают."
        )
        for key in ("daily_global_tp", "daily_venue_tp", "daily_venue_breakdown"):
            show(key)
