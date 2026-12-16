"""Shared presentation for stored GRID observations. Never infer values inside gaps."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import groupby
from typing import Any, cast

import altair as alt
import pandas as pd  # type: ignore[import-untyped]

HIGH = "#ED870E"
LOW = "#9755DD"
MONTH_AXIS = alt.Axis(format="%Y-%m", tickCount="month", labelAngle=-35, labelOverlap="greedy")
TIME_AXIS = alt.Axis(
    labelExpr=(
        "utcFormat(datum.value, span(domain('x')) <= 31 * 86400000 ? '%d.%m %H:%M' : '%d.%m.%Y')"
    ),
    labelAngle=-30,
    labelOverlap="greedy",
)
LEGEND = (
    ":orange[▲ Максимум]   ·   :violet[▼ Минимум]   ·   Малые метки выделяют локальные развороты. "
    "Ступени соединяют сохранённые значения. Между ними показатель мог меняться."
)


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


def interactive(
    chart: alt.Chart,
    x: str,
    y: str,
    *,
    series: str | None = None,
    extras: Sequence[alt.Chart] = (),
    zoom: bool = False,
    date_format: str = "%Y-%m",
    exact: Sequence[Any] | None = None,
    interval_ms: int | None = None,
) -> alt.LayerChart:
    """Use one dataset for the original marks, extrema, nearest observation and guide."""
    frame = chart.data.copy().reset_index(drop=True)
    values = exact if exact is not None else frame[y].tolist()
    frame["turn"] = 0
    groups = frame.groupby(series, sort=False).groups if series else {None: frame.index}
    tips: list[Any] = []
    if series:
        tips.append(alt.Tooltip("stamp:N", title="Период UTC"))
        dates = frame[x]
        frame["stamp"] = (
            dates.dt.strftime(date_format) if pd.api.types.is_datetime64_any_dtype(dates) else dates
        )
    for n, (name, indices) in enumerate(groups.items()):
        samples = [None if pd.isna(values[i]) else values[i] for i in indices]
        segments = frame.loc[indices, "segment"].tolist() if "segment" in frame else None
        marks = extrema(samples, segments)
        frame.loc[indices, "turn"] = marks
        if series:
            # One readout for every line at the selected date, including coincident lines.
            at = {}
            for i, v, flag in zip(indices, samples, marks, strict=True):
                prefix = "▲ " if flag > 0 else "▼ " if flag < 0 else ""
                text = "—" if v is None else f"{float(v):,.15g}"
                at[frame.at[i, x]] = prefix + text.replace(",", " ").replace(".", ",")
            field = f"readout_{n}"
            frame[field] = frame[x].map(at).fillna("—")
            tips.append(alt.Tooltip(f"{field}:N", title=str(name)))
    frame[y] = pd.to_numeric(frame[y].map(lambda v: None if pd.isna(v) else float(v)))
    chart = chart.properties(data=frame)
    encoding = chart.encoding
    line = getattr(chart.mark, "type", chart.mark) == "line"
    multi = bool(series and len(groups) > 1)
    fields = [x, series] if series and multi else [x]
    hover = alt.selection_point(
        name="probe",
        fields=fields,
        nearest=True,
        on="pointermove",
        clear="pointerout",
        empty=False,
        toggle=False,
    )
    if line:
        # Never interpolate a ramp between two discrete balance observations.
        chart.mark.interpolate = "step-after"
        active = "length(data('probe_store')) > 0"
        if multi:
            active += f" && indexof(probe['{series}'], datum['{series}']) >= 0"
        chart = chart.encode(strokeWidth=alt.condition(active, alt.value(5), alt.value(3.5)))
    position = encoding.x
    if encoding.x2 is not alt.Undefined:
        # Use the midpoint of a ranged bar for its marker and cursor.
        position = position.copy()
        position.shorthand = f"{x}:T"
    coords = dict(x=position, y=encoding.y)
    if encoding.xOffset is not alt.Undefined:
        coords["xOffset"] = encoding.xOffset
    base = alt.Chart(frame)
    # Size the markers to the visible interval. Keep all turns at every zoom level.
    area: int | alt.ExprRef = 92
    rim: float | alt.ExprRef = 1.3
    if interval_ms:
        pixels = f"width * {interval_ms} / max(1, span(domain('x')))"
        area = alt.ExprRef(expr=f"clamp(pow({pixels}, 2), 9, 92)")
        rim = alt.ExprRef(expr=f"clamp({pixels} / 8, 0.1, 1.3)")
    turns = base.mark_point(filled=True, stroke="white", strokeWidth=rim, clip=True).encode(
        **coords,
        opacity=alt.condition("datum.turn != 0", alt.value(1), alt.value(0)),
        shape=alt.condition("datum.turn > 0", alt.value("triangle-up"), alt.value("triangle-down")),
        fill=alt.condition("datum.turn > 0", alt.value(HIGH), alt.value(LOW)),
        size=alt.condition("abs(datum.turn) == 2", alt.value(232), alt.value(area)),
    )
    guide = base.mark_rule(color="#8797AA", strokeWidth=1.5, strokeDash=[4, 3], clip=True).encode(
        x=position, opacity=alt.condition(hover, alt.value(1), alt.value(0))
    )
    hit = base.mark_point(size=256, opacity=0, clip=True).encode(
        x=position, tooltip=tips or encoding.tooltip
    )
    if multi:
        hit = hit.encode(y=encoding.y)
    if encoding.xOffset is not alt.Undefined:
        hit = hit.encode(xOffset=encoding.xOffset)
    hit = hit.add_params(hover)
    layers = [chart, *(layer.properties(data=frame) for layer in extras), turns, guide]
    if line:
        dot = base.mark_point(
            size=104, filled=True, stroke="white", strokeWidth=1.6, clip=True
        ).encode(**coords, opacity=alt.condition(hover, alt.value(1), alt.value(0)))
        if encoding.color is not alt.Undefined:
            dot = dot.encode(color=encoding.color)
        layers.append(dot)
    graph = alt.layer(*layers, hit)
    if zoom:
        graph = graph.interactive(bind_y=False, name="time_zoom")
    return cast(alt.LayerChart, graph)
