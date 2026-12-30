"""Per-interval and cumulative profit from positive net closes in the selected scope."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from itertools import accumulate, pairwise

import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st

from scripts import results_charts as plots
from scripts.results_accounting import DAY


def profit_charts(
    days: list[int],
    gains: list[Fraction],
    peak: Fraction,
    money: bool,
    key: str,
    signals: Sequence[go.Scatter] = (),
    *,
    step_ms: int = DAY,
    initial: Fraction = Fraction(),
) -> None:
    """Keep true zeroes and preserve cumulative gains before a selected window."""
    for suffix in ("cumulative", "daily"):
        figure = profit_figure(days, gains, peak, money, suffix, step_ms, initial, signals=signals)
        if figure is None:
            return
        plots.numeric_chart(figure, f"{key}_{suffix}", figure.layout.title.text)


def profit_figure(
    days: Sequence[int],
    gains: Sequence[Fraction],
    peak: Fraction,
    money: bool,
    suffix: str,
    step_ms: int,
    initial: Fraction,
    *,
    signals: Sequence[go.Scatter] = (),
    bounds: tuple[int, int] | None = None,
) -> go.Figure | None:
    if len(days) != len(gains) or initial < 0 or any(value < 0 for value in gains):
        raise ValueError("Некорректный ряд прибыли")
    if not days:
        return None
    if any(day % step_ms for day in days) or any(a >= b for a, b in pairwise(days)):
        raise ValueError("Нарушен календарь прибыли UTC")
    if not money and peak <= 0:
        st.caption("При нулевом пике spent прибыль доступна только в USDT.")
        return None

    scale = Fraction(1) if money else Fraction(100) / peak
    daily = [gain * scale for gain in gains]
    starts = [datetime.fromtimestamp(day // 1000, UTC) for day in days]
    width = timedelta(milliseconds=step_ms)
    ends = [day + width for day in starts]
    if bounds is not None:
        starts[0] = datetime.fromtimestamp(bounds[0] / 1000, UTC)
        ends[-1] = datetime.fromtimestamp(bounds[1] / 1000, UTC)
    closes = [end - timedelta(milliseconds=1) for end in ends]
    segments = [day - i * step_ms for i, day in enumerate(days)]
    minute = step_ms < DAY
    unit = "USDT" if money else "% от пика spent за период"
    cumulative_title = "Накопленная прибыль (RP)"
    period = {DAY: "день", 60000: "минуту"}.get(step_ms, f"{step_ms // 60000} мин")
    daily_title = f"Прибыль за {period} (RP)"
    running = suffix == "cumulative"
    title = cumulative_title if running else daily_title
    fig = plots.figure(height=315, title=title, y_title=unit)
    if running:
        plots.add_series(
            fig,
            [starts[0], *closes],
            list(accumulate(daily, initial=initial * scale)),
            name=title,
            color="#17875d",
            segments=[segments[0], *segments],
            labels=["Начало окна" if minute or bounds else "Начало периода"]
            + ["Конец интервала"] * len(days),
            showlegend=False,
        )
    else:
        spans = [b - a for a, b in zip(starts, ends, strict=True)]
        plots.add_series(
            fig,
            [day + span / 2 for day, span in zip(starts, spans, strict=True)],
            daily,
            name=title,
            color="#17875d",
            kind="bar",
            segments=segments,
            showlegend=False,
        )
        fig.data[0].width = (
            step_ms
            if all(s == width for s in spans)
            else [int(span.total_seconds() * 1000) for span in spans]
        )
    if bounds or minute:
        plots.minute_axis(fig, *(bounds or (days[0], days[-1] + step_ms)))
    else:
        fig.update_xaxes(range=[starts[0], ends[-1]], hoverformat="%d.%m.%Y UTC")
    fig.add_traces(list(signals))
    return fig
