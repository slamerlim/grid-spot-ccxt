"""Shared Plotly presentation of stored GRID observations, preserving data gaps."""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from typing import Any

import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

METRIC_WIDTH = 0.5
ZOOM_HINT = (
    "Приближайте колёсиком или выделите период мышью. Шкала Y подстроится под видимые данные. "
    "Для сдвига выберите «Pan» на панели Plotly. Двойной щелчок сбрасывает масштаб."
)
auto_scale = st.components.v2.component(
    "grid_chart_scale",
    js=Path(__file__).with_name("results_chart_scale.js").read_text(encoding="utf-8"),
)
HIGH = "#ED870E"
LOW = "#9755DD"
LEGEND = (
    ":orange[▲ Максимум]   ·   :violet[▼ Минимум]   ·   Малые метки выделяют локальные развороты. "
    "Линии соединяют сохранённые значения. Между ними показатель мог меняться."
)
_CONFIG = {
    "scrollZoom": True,
    "doubleClick": "reset",
    "displaylogo": False,
    "modeBarButtonsToRemove": ["select2d", "lasso2d"],
}


def minute_axis(chart: go.Figure, lo_ms: int, hi_ms: int) -> None:
    """Retain Plotly's horizontal zoom only within the same UTC window."""
    chart.update_xaxes(
        range=[datetime.fromtimestamp(t / 1000, UTC) for t in (lo_ms, hi_ms)],
        hoverformat="%d.%m.%Y %H:%M UTC",
        uirevision=f"minute-{lo_ms}-{hi_ms}",
    )


def figure(
    *, height: int = 320, x_title: str = "Время UTC", y_title: str = "", title: str | None = None
) -> go.Figure:
    fig = go.Figure()
    fig.update_layout(
        height=height,
        title=title,
        margin=dict(l=12, r=15, t=48 if title else 26, b=12),
        dragmode="zoom",
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, groupclick="togglegroup"),
        xaxis=dict(
            type="date",
            title=x_title,
            automargin=True,
            hoverformat="%d.%m.%Y %H:%M",
            tickformatstops=[
                dict(dtickrange=[None, 60000], value="%H:%M:%S<br>%d.%m.%Y"),
                dict(dtickrange=[60000, 86400000], value="%H:%M<br>%d.%m.%Y"),
                dict(dtickrange=[86400000, None], value="%d.%m.%Y"),
            ],
        ),
        yaxis=dict(title=y_title, automargin=True),
        meta=dict(scale="linear"),
    )
    return fig


def draw_chart(
    chart: go.Figure, *, container: DeltaGenerator | None = None, key: str | None = None
) -> None:
    prepare_chart(chart)
    (container or st).plotly_chart(chart, width="stretch", config=_CONFIG, key=key)


def prepare_chart(chart: go.Figure) -> None:
    # Reserve space for two-line UTC dates and small prices. Auto margins
    # otherwise move the time axis when the tick format changes during zoom.
    if chart.layout.xaxis.type == "date":
        price = (chart.layout.meta or {}).get("panel") == "asset_price"
        chart.update_layout(
            margin_l=124 if price else 96, margin_r=46, margin_b=86, xaxis_automargin=False
        )
        if not chart.layout.yaxis.fixedrange:
            chart.update_yaxes(automargin=False, title_standoff=8)
    # Venue lanes and TP overlays stay independent of the metric axis.
    if not chart.layout.yaxis.fixedrange:
        chart.update_layout(yaxis_fixedrange=True, meta=dict(chart.layout.meta or {}, fitY=True))
    if any(trace.yaxis == "y2" for trace in chart.data) and not (
        "yaxis2" in chart.layout and chart.layout.yaxis2.visible
    ):
        chart.update_layout(
            yaxis2=dict(overlaying="y", range=[0, 1], visible=False, fixedrange=True)
        )
        if chart.layout.title.text and any(t.showlegend for t in chart.data):
            # Keep the TP legend below the title without shrinking the plot.
            chart.update_layout(title_y=0.99, title_yanchor="top", margin_t=76, height=350)


def _values(chart: go.Figure) -> Iterator[float]:
    for trace in chart.data:
        if trace.yaxis == "y2":
            continue
        if trace.type == "candlestick":
            yield from (v for v in trace.low if v is not None)
            yield from (v for v in trace.high if v is not None)
        elif trace.y is not None:
            yield from (float(v) for v in trace.y if v is not None and math.isfinite(float(v)))


def series_minimum(chart: go.Figure) -> float:
    """Use only displayed metric values, excluding the independent TP axis."""
    return min(_values(chart), default=0.0)


def _symlog(value: float) -> float:
    return math.copysign(math.log1p(abs(value)), value)


def logarithmic(chart: go.Figure, minimum: float) -> go.Figure:
    """Plotly log for positive values. For signed values preserve raw hover values and zero."""
    result = go.Figure(chart)
    if minimum > 0:
        result.update_layout(meta=dict(chart.layout.meta or {}, scale="log"), yaxis_type="log")
        return result
    # Plotly's native log axis omits non-positive points. Use a signed log1p
    # coordinate only on the financial axis. All hover text uses original data.
    for trace in result.data:
        if trace.yaxis != "y2" and trace.y is not None:
            trace.y = [None if y is None else _symlog(float(y)) for y in trace.y]
    for shape in result.layout.shapes:
        if shape.yref in (None, "y"):
            shape.y0, shape.y1 = _symlog(float(shape.y0)), _symlog(float(shape.y1))
    limit = max((abs(v) for v in _values(chart)), default=0.0)
    power = math.ceil(math.log10(limit)) if limit else 0
    positives = [10.0**n for n in range(min(0, power - 2), power + 1)]
    ticks = [-v for v in reversed(positives)] + [0.0, *positives]
    result.update_layout(
        meta=dict(chart.layout.meta or {}, scale="symlog"),
        yaxis=dict(
            type="linear",
            tickmode="array",
            tickvals=[_symlog(v) for v in ticks],
            ticktext=[f"{v:g}" for v in ticks],
        ),
    )
    return result


@st.fragment
def _numeric_panel(chart: go.Figure, key: str, title: str, minimum: float) -> None:
    draw_chart(scale_picker(chart, key, title, minimum), key=f"plot_{key}")


def scale_picker(chart: go.Figure, key: str, title: str, minimum: float) -> go.Figure:
    widget = f"chart_scale_{key}"
    saved = f"_saved_{widget}"
    if widget not in st.session_state:
        st.session_state[widget] = st.session_state.get(saved, "Линейная")
    mode = st.radio(
        f"Шкала Y · {title}",
        ("Линейная", "Логарифмическая"),
        horizontal=True,
        key=widget,
        label_visibility="collapsed",
    )
    st.session_state[saved] = mode
    if mode == "Логарифмическая":
        if minimum <= 0 or (chart.layout.meta or {}).get("minuteZoom"):
            st.caption(
                "Симметричная логарифмическая шкала сохраняет ноль и отрицательные значения."
                if minimum <= 0
                else "Все значения положительные. Шкала логарифмическая."
            )
        chart = logarithmic(chart, minimum)
    return chart


def numeric_chart(
    chart: go.Figure,
    key: str,
    title: str,
    minimum: float | None = None,
    *,
    container: DeltaGenerator | None = None,
) -> None:
    """Redraw just this plot when the scale changes."""
    if not st.runtime.exists():
        draw_chart(chart, container=container, key=f"plot_{key}")
        return
    if minimum is None:
        minimum = series_minimum(chart)
    if container is None:
        _numeric_panel(chart, key, title, minimum)
    else:
        with container:
            _numeric_panel(chart, key, title, minimum)


def extrema(values: Sequence[Any], segments: Sequence[Any] | None = None) -> list[int]:
    """±2 for full-range extremes, ±1 for turns. Use the first point of each plateau."""
    marks = [0] * len(values)
    present = [v for v in values if v is not None]
    if not present:
        return marks
    low, high = min(present), max(present)
    if low == high:
        return marks
    runs = [
        (next(indices), v, group)
        for (group, v), indices in groupby(
            range(len(values)), key=lambda i: (segments[i] if segments else 0, values[i])
        )
    ]
    for i, (start, value, group) in enumerate(runs):
        if value is None:
            continue
        if value in (high, low):
            marks[start] = 2 if value == high else -2
        elif 0 < i < len(runs) - 1:
            _, left, a = runs[i - 1]
            _, right, b = runs[i + 1]
            if a == group == b and left is not None and right is not None:
                if left < value > right:
                    marks[start] = 1
                elif left > value < right:
                    marks[start] = -1
    return marks


def add_series(
    fig: go.Figure,
    x: Sequence[Any],
    y: Sequence[Any],
    *,
    name: str,
    color: str | None = None,
    kind: str = "line",
    segments: Sequence[Any] | None = None,
    exact: Sequence[Any] | None = None,
    labels: Sequence[str] | None = None,
    showlegend: bool = True,
    turns: bool = True,
) -> None:
    """Keep the complete observations, with explicit breaks between calendar segments."""
    values = exact if exact is not None else y
    flags = extrema(values, segments) if turns else [0] * len(y)
    xx: list[Any] = []
    yy: list[float | None] = []
    info: list[str | None] = []
    for i, (stamp, v) in enumerate(zip(x, y, strict=True)):
        if kind == "line" and segments is not None and i and segments[i] != segments[i - 1]:
            xx.append(None)
            yy.append(None)
            info.append(None)
        xx.append(stamp)
        yy.append(None if v is None else float(v))
        label = f"{labels[i]} · " if labels is not None else ""
        sign = "▲ " if flags[i] > 0 else "▼ " if flags[i] < 0 else ""
        text = "—" if v is None else f"{float(values[i]):,.15g}".replace(",", " ").replace(".", ",")
        info.append(label + sign + text)
    data = dict(
        x=xx,
        y=yy,
        name=name,
        legendgroup=name,
        showlegend=showlegend,
        customdata=info,
        hovertemplate="%{fullData.name} · %{customdata}<extra></extra>",
    )
    if kind == "bar":
        fig.add_bar(**data, marker_color=color)
    elif kind == "points":
        fig.add_scatter(**data, mode="markers", marker=dict(color=color, size=9))
    elif kind == "line":
        points = len(y) == 1 or any(v is None for v in yy)
        fig.add_scatter(
            **data,
            mode="lines+markers" if points else "lines",
            marker=dict(size=4),
            line=dict(color=color, width=METRIC_WIDTH, shape="linear", simplify=False),
            connectgaps=False,
        )
    else:
        raise ValueError(f"Unknown chart kind {kind}")
