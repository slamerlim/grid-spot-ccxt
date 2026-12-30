"""One unsmoothed Plotly line per metric from the stored UTC OHLC buckets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from fractions import Fraction
from typing import Any

import plotly.graph_objects as go  # type: ignore[import-untyped]

from scripts import results_charts as plots
from scripts.free_balance_layers import free_window
from scripts.results_accounting import DAY, METRICS, BarValues

COLORS = {
    "equity": "#D6A316",
    "quote_total": "#2464CA",
    "quote_free": "#35A9E4",
    "quote_used": "#8C4BC1",
    "base_cost_total": "#279353",
    "base_cost_free": "#13BEB2",
    "base_cost_used": "#E66C21",
}
EDGES = {"open": "Начало", "low": "Минимум", "high": "Максимум", "close": "Конец"}
ALL_EDGES = frozenset(EDGES)
OHLC = ("open", "high", "low", "close")


def _free_traces(
    chart: go.Figure,
    layers: dict[str, Any] | None,
    bars: Sequence[tuple[int, tuple[BarValues, ...]]],
    lo: int,
    hi: int,
    step: int,
    factor: Fraction,
    edges: frozenset[str],
) -> None:
    if not layers:
        chart.layout.meta["freeCaption"] = (
            "В архиве сохранена только общая стоимость свободных монет."
        )
        return
    try:
        series = free_window(layers, bars, lo, hi, step)
    except (ValueError, OSError, TypeError, KeyError, IndexError, ArithmeticError):
        chart.layout.meta["freeCaption"] = (
            "Разбивку проверить не удалось. Показан исходный ряд свободных монет."
        )
        return
    notes = []
    if "close" in edges and layers.get("stopped") is not None:
        notes.append(
            "Остатки на остановленных рынках показаны на конец интервала по последней цене."
        )
    if "high" in edges and layers.get("replacements") is not None:
        notes.append(
            "Точка — наибольшая стоимость временно свободных монет при замене SELL за интервал."
        )
        if layers.get("partial_replacements"):
            notes.append("В архиве подтверждены только замены после докупки.")
    chart.layout.meta["freeCaption"] = " ".join(notes)
    for key, title, color, kind, edge in (
        ("stopped", "Торги остановлены · конец", "#C94C59", "line", "close"),
        ("remaining", "Прочие остатки · конец", "#3858BB", "line", "close"),
        ("dust", "Меньше лота", "#874DB8", "points", "close"),
        ("replacements", "Замена SELL · пик", "#EB8C21", "points", "high"),
    ):
        if edge not in edges or not (points := series.get(key)):
            continue
        y = [amount * factor for _, amount in points]
        plots.add_series(
            chart,
            [datetime.fromtimestamp(t / 1000, UTC) for t, _ in points],
            y,
            name=title,
            kind=kind,
            color=color,
            turns=False,
            labels=[
                datetime.fromtimestamp(t / 1000, UTC).strftime("%d.%m.%Y %H:%M UTC")
                for t, _ in points
            ]
            if kind == "points"
            else None,
        )
        if kind == "points":
            chart.data[-1].marker.size = 5
        if key == "stopped":
            chart.data[-1].line.shape = "hv"
    if len(chart.data) > 1:
        chart.data[0].name = "Всего свободно"
        chart.data[0].showlegend = True
        chart.update_layout(title_y=0.99, title_yanchor="top", margin_t=76, height=350)


def ohlc_lines(
    chart: go.Figure,
    intervals: Sequence[tuple[int, int]],
    series: Mapping[str, Sequence[Sequence[float]]],
    edges: frozenset[str] = ALL_EDGES,
    *,
    balances: Mapping[str, Sequence[Sequence[float]]] | None = None,
) -> None:
    """Unfold each bucket into four display slots. Only the bucket date is observed."""
    selected = [i for i, edge in enumerate(OHLC) if edge in edges]
    x: list[str | None] = []
    gaps = set()
    previous = None
    for n, (start, end) in enumerate(intervals):
        if previous is not None and start != previous:
            if start < previous:
                raise ValueError("Нарушен порядок интервалов на графике балансов")
            gaps.add(n)
            x.append(None)
        # Equal spacing within each bucket. Hiding a point never moves the others.
        for i in selected:
            slot = start + (end - start) * (2 * i + 1) // 8
            x.append(datetime.fromtimestamp(slot / 1000, UTC).isoformat(timespec="milliseconds"))
        previous = end
    overview = len(series) > 1
    for key, bars in series.items():
        y: list[float | None] = []
        text: list[str | None] = []
        if len(bars) != len(intervals):
            raise ValueError(f"Неверное число интервалов для {key}")
        for n, bar in enumerate(bars):
            if n in gaps:
                y.append(None)
                text.append(None)
            for i in selected:
                y.append(bar[i])
                value = f"{bar[i]:.15g}".replace(".", ",")
                label = f"{EDGES[OHLC[i]]} · {value}"
                if balances is not None:
                    amount = f"{balances[key][n][i]:,.15g}".replace(",", " ").replace(".", ",")
                    label += f" · баланс {amount} USDT"
                text.append(label)
        # One WebGL plot for all seven balances. A single SVG path per small
        # panel avoids exhausting the browser's WebGL contexts on long cards.
        add = chart.add_scattergl if overview else chart.add_scatter
        line = dict(color=COLORS.get(key, "#21699b"), width=plots.METRIC_WIDTH, shape="linear")
        if not overview:
            line["simplify"] = False
        isolated = len(selected) == 1 and (len(x) == 1 or bool(gaps))
        add(
            x=x,
            y=y,
            text=text,
            name="Реализованный PnL" if key == "rp" else key,
            showlegend=overview,
            mode="lines+markers" if isolated else "lines",
            connectgaps=False,
            line=line,
            hovertemplate="<b>%{fullData.name}</b> · %{text}<extra></extra>",
        )


def balance_chart(
    bars: Sequence[tuple[int, tuple[BarValues, ...]]],
    capital: Fraction,
    peak: Fraction,
    units: str,
    *,
    edges: frozenset[str] = ALL_EDGES,
    signals: Sequence[go.Scatter] = (),
    metric: str | None = None,
    step_ms: int = DAY,
    bounds: tuple[int, int] | None = None,
    changes: bool = False,
    free_layers: dict[str, Any] | None = None,
) -> go.Figure:
    """Render exact OHLC buckets already measured by the simulator."""
    if not bars or units not in ("pct", "usdt") or (units == "pct" and peak <= 0):
        raise ValueError("Для графика балансов нужны данные и корректная шкала")
    if not edges or not edges <= ALL_EDGES:
        raise ValueError("Выберите значение за интервал")
    label = "% от пика spent за период" if units == "pct" else "USDT"
    if changes:
        label = "Изменение от начала окна · " + label
    factor = Fraction(100) / peak if units == "pct" else Fraction(1)
    chart = plots.figure(height=315 if metric else 600, y_title=label)
    if bounds is not None:
        plots.minute_axis(chart, *bounds)
        if step_ms == DAY:
            chart.update_xaxes(hoverformat="%d.%m.%Y UTC")
    elif step_ms < DAY:
        plots.minute_axis(chart, bars[0][0], bars[-1][0] + step_ms)
    else:
        chart.update_xaxes(
            range=[datetime.fromtimestamp(t / 1000, UTC) for t in (bars[0][0], bars[-1][0] + DAY)],
            hoverformat="%d.%m.%Y UTC",
        )
    keys = [metric] if metric else list(COLORS)
    columns: dict[str, list[list[float]]] = {key: [] for key in keys}
    show_amounts = metric is None and (bounds is not None or changes)
    balances: dict[str, list[list[float]]] = {key: [] for key in keys}
    baseline: dict[str, Fraction] = {}
    intervals = []
    for stamp, values in bars:
        start, end = stamp, stamp + step_ms
        if bounds is not None:
            start, end = max(start, bounds[0]), min(end, bounds[1])
            if end <= start:
                raise ValueError("Интервал балансов вне выбранного окна")
        intervals.append((start, end))
        day = datetime.fromtimestamp(stamp / 1000, UTC)
        data = dict(zip(METRICS, values, strict=True))
        amounts = {key: [Fraction(v) for v in data[key]] for key in keys}
        if metric is None:
            # The combined chart shows absolute Equity. Component extrema
            # may occur at different instants, so reconcile only endpoints.
            amounts["equity"] = [v + capital for v in amounts["equity"]]
            for i in (0, 3):
                if (
                    amounts["equity"][i]
                    != amounts["quote_total"][i] + amounts["base_cost_total"][i]
                    or amounts["quote_total"][i]
                    != amounts["quote_free"][i] + amounts["quote_used"][i]
                    or amounts["base_cost_total"][i]
                    != amounts["base_cost_free"][i] + amounts["base_cost_used"][i]
                ):
                    raise ValueError(f"Не сходятся балансы за {day:%Y-%m-%d} UTC")
        for key, points in amounts.items():
            opening, high, low, close = points
            if not low <= min(opening, close) <= max(opening, close) <= high:
                raise ValueError(f"Неверные экстремумы {key} за {day:%Y-%m-%d} UTC")
            if show_amounts:
                balances[key].append([float(v) for v in points])
            # Always use the actual first open, even if the checkbox is off.
            origin = baseline.setdefault(key, opening) if changes else 0
            columns[key].append([float((v - origin) * factor) for v in points])
    ohlc_lines(
        chart,
        intervals,
        columns,
        edges,
        balances=balances if show_amounts else None,
    )
    if metric == "base_cost_free" and not changes:
        _free_traces(
            chart, free_layers, bars, intervals[0][0], intervals[-1][1], step_ms, factor, edges
        )
    chart.add_traces(list(signals))
    return chart
