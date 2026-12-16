"""Display the archived performance of one configuration from the ranked selection."""

from __future__ import annotations

from fractions import Fraction
from statistics import mean, median
from typing import Any

import altair as alt
import pandas as pd  # type: ignore[import-untyped]
import streamlit as st

from scripts import results_charts as plots
from scripts.results_shortlist_strategy import strategy_rules
from scripts.results_viewer_data import BY_KEY, STATUS

ORDERS = {"olhc": "O→L→H→C", "ohlc": "O→H→L→C"}
LABELS = {
    "order": "Порядок цен",
    "fees_pct": "Комиссии / пик spent, %",
    "closing_spent_pct": "Конечный spent / пик spent, %",
    "realized_gross_pct": "Закрытый PnL до комиссий / пик spent, %",
    "unrealized_gross_pct": "Открытый PnL до комиссий / пик spent, %",
    "mean_pct": "Средний месячный PnL, %",
    "median_pct": "Медианный месячный PnL, %",
    "returns_coverage_pct": "Учтено полных месяцев для PnL, %",
    "sharpe": "Накопленный Sharpe",
    "sortino": "Накопленный Sortino",
}
COEFFICIENT_FIELDS = (
    "sharpe",
    "sharpe_status",
    "sortino",
    "sortino_status",
)
MONTH_FIELDS = (
    "month",
    "order",
    "return_pct",
    "closing_spent_pct",
    "fees_pct",
    "realized_gross_pct",
    *COEFFICIENT_FIELDS,
    "complete_month",
)
TOTAL_FIELDS = (
    "order",
    "return_pct",
    "max_drawdown_pct",
    "closing_spent_pct",
    "fees_pct",
    "realized_gross_pct",
    "unrealized_gross_pct",
    *COEFFICIENT_FIELDS,
    "mean_pct",
    "median_pct",
    "returns_coverage_pct",
)


def _pct(amount: Any, peak: Fraction) -> Fraction | None:
    return Fraction(amount) * 100 / peak if peak and amount is not None else None


def _monthly(row: dict[str, Any], scope: str, period: str = "overall") -> list[dict[str, Any]]:
    result = []
    for order, records in row["monthly"][scope].items():
        for m in records:
            if period != "overall" and m["month"] != period:
                continue
            peak = Fraction(m["peak_spent_usdt"])
            result.append(
                dict(
                    m,
                    order=order,
                    closing_spent_pct=_pct(m.get("closing_spent_usdt"), peak),
                    fees_pct=_pct(m.get("fees_usdt"), peak),
                    realized_gross_pct=_pct(m.get("realized_gross"), peak),
                )
            )
    return sorted(result, key=lambda r: (r["month"], 0 if r["order"] == "olhc" else 1))


def _label(key: str) -> str:
    return LABELS[key] if key in LABELS else BY_KEY[key].label


def _display(rows: list[dict[str, Any]], fields: tuple[str, ...]) -> pd.DataFrame:
    columns: dict[str, list[Any]] = {}
    for k in fields:
        if not any(k in r for r in rows):
            continue
        values = [r.get(k) for r in rows]
        if k == "order":
            columns[_label(k)] = [ORDERS[r[k]] for r in rows]
        elif k.endswith("_status"):
            columns[_label(k)] = [STATUS.get(v, v) if v is not None else None for v in values]
        elif k in ("month", "complete_month"):
            columns[_label(k)] = values
        else:
            columns[_label(k)] = [float(Fraction(v)) if v is not None else None for v in values]
    return pd.DataFrame(columns)


def _totals(row: dict[str, Any], scope: str) -> list[dict[str, Any]]:
    results = []
    for order in ORDERS:
        records = row["monthly"][scope][order]
        full = [m for m in records if m["complete_month"]]
        returns = [Fraction(m["return_pct"]) for m in full if m.get("return_pct") is not None]
        totals = dict(row["overall"][scope][order])
        peak = Fraction(totals["peak_spent"])
        full_count = Fraction(len(full))
        results.append(
            dict(
                totals,
                order=order,
                max_drawdown_pct=_pct(totals.get("max_drawdown"), peak),
                unrealized_gross_pct=_pct(totals.get("unrealized_gross"), peak),
                closing_spent_pct=_pct(totals.get("spent"), peak),
                fees_pct=_pct(totals.get("fees"), peak),
                realized_gross_pct=_pct(totals.get("realized_gross"), peak),
                returns_coverage_pct=_pct(len(returns), full_count),
                mean_pct=mean(returns) if returns else None,
                median_pct=median(returns) if returns else None,
            )
        )
    return results


def comparative_summary(row: dict[str, Any], scope: str, units: str) -> pd.DataFrame:
    fields = TOTAL_FIELDS
    if units == "usdt":
        fields = (
            "order",
            "total_pnl",
            "max_drawdown",
            "spent",
            "fees",
            "realized_gross",
            "unrealized_gross",
            *COEFFICIENT_FIELDS,
            "mean_pct",
            "median_pct",
            "returns_coverage_pct",
        )
    return _display(_totals(row, scope), fields)


def equity_points(
    months: list[dict[str, Any]], total: dict[str, Any]
) -> list[tuple[str, Fraction | None]]:
    if not months:
        return []
    peak = Fraction(total["peak_spent"])
    net = Fraction()
    points = [(f"Старт · {months[0]['month']}", _pct(net, peak))]
    for month in months:
        net += Fraction(month["net_usdt"])
        points.append((month["month"], _pct(net, peak)))
    saved_return = total["return_pct"]
    if net != Fraction(total["total_pnl"]) or points[-1][1] != (
        Fraction(saved_return) if saved_return is not None else None
    ):
        raise ValueError("Конец кривой Equity расходится с опубликованным итогом периода.")
    return points


def equity_chart(paths: dict[str, list[tuple[str, Fraction | None]]]) -> alt.LayerChart:
    chart_rows = [
        {"month": month, "order": path_label, "point": index, "equity": value}
        for path_label, points in paths.items()
        for index, (month, value) in enumerate(points)
    ]
    months = list(dict.fromkeys(str(r["month"]) for r in chart_rows))
    # Keep every observation in the chart and tooltip; thin only the axis labels.
    ticks = list(dict.fromkeys([*months[:: max(1, (len(months) + 11) // 12)], *months[-1:]]))
    chart = (
        alt.Chart(pd.DataFrame(chart_rows))
        .mark_line(point=True, invalid="break-paths-show-domains")
        .encode(
            x=alt.X(
                "month:O",
                title="Месяц (UTC)",
                sort=months,
                axis=alt.Axis(values=ticks, labelAngle=-35),
            ),
            y=alt.Y("equity:Q", title="Изменение Equity, %", scale=alt.Scale(padding=14)),
            color=alt.Color("order:N", title="Порядок цен", sort=list(paths)),
            order="point:Q",
            tooltip=[
                alt.Tooltip("month:O", title="Месяц (UTC)"),
                alt.Tooltip("order:N", title="Порядок цен"),
                alt.Tooltip("equity:Q", title="Изменение Equity, %", format=".4f"),
            ],
        )
    )
    return plots.interactive(chart, "month", "equity", series="order").properties(height=300)


def show_equity(row: dict[str, Any], scope: str) -> None:
    st.subheader("Equity")
    paths = {}
    for order, path_label in ORDERS.items():
        try:
            points = equity_points(row["monthly"][scope][order], row["overall"][scope][order])
        except ValueError as error:
            st.error(str(error))
            return
        if points and points[0][1] is not None:
            paths[path_label] = points
        else:
            st.caption(f"{path_label} · нет наблюдений или пик spent за период равен нулю.")
    if not paths:
        return
    st.altair_chart(equity_chart(paths), width="stretch", key="shortlist_equity")
    st.caption(
        "Старт — 0% до первой сделки. Каждая следующая точка показывает накопленный чистый PnL "
        "на последнем наблюдении месяца, включая комиссии и переоценку открытых позиций. "
        "Для каждой линии база постоянна — пик spent за весь выбранный период для этого "
        "портфеля или биржи. Депозит в модели не задан."
    )


def show_detail(
    row: dict[str, Any],
    *,
    control_id: str,
    scope: str = "total",
    period: str = "overall",
    period_label: str | None = None,
    start_label: str | None = None,
    ranking_label: str | None = None,
) -> None:
    st.subheader(f"Конфигурация № {row['rank']}")
    if row["rank"] == 1:
        st.badge("Лидер", color="green")
    if row["id"] == control_id:
        st.badge("Контроль", color="blue")
    st.code(row["id"], language=None, wrap_lines=True)
    with st.expander("Стратегия и правила"):
        for title, description in strategy_rules(row["parameters"]):
            st.markdown(f"**{title}**\n\n{description}")
        st.caption(f"Серия экспериментов · {row['study']}")

    if start_label is None or period_label is None:
        portfolio_months = row["monthly"]["total"]["olhc"]
        start_label = start_label or portfolio_months[0]["month"]
        period_label = period_label or (
            f"{portfolio_months[0]['month']} — {portfolio_months[-1]['month']}"
            if period == "overall"
            else period
        )
    scope_label = "Весь портфель" if scope == "total" else scope.upper()
    st.markdown(f"**{scope_label} · {period_label}**")
    st.caption(
        f"Место конфигурации в рейтинге портфеля за {ranking_label or 'период публикации'}. "
        f"Старт прогона с пустыми позициями · {start_label} UTC."
    )
    months = _monthly(row, scope, period)
    if not months:
        st.info(f"За выбранный период нет наблюдений для «{scope_label}».")
        return
    if period == "overall":
        st.markdown("**Итоги за выбранный период**")
        totals = _totals(row, scope)
        st.dataframe(_display(totals, TOTAL_FIELDS), width="stretch", hide_index=True)
        st.caption(
            "Для итоговых процентов знаменатель — пик вложений (spent) за выбранный период. "
            "Среднее и медиана используют полные месяцы UTC с определённым показателем. "
            "Доля учтённых месяцев рассчитана от всех полных месяцев выбранной области."
        )
        show_equity(row, scope)
    frame = _display(months, MONTH_FIELDS)
    st.markdown("**Результаты по месяцам**" if period == "overall" else "**Результаты за месяц**")
    st.caption(
        "Месячный PnL рассчитан от пика spent того же месяца. При нулевом пике spent процент пуст."
    )
    st.caption("Sharpe и Sortino накоплены по полным месяцам к концу указанного месяца.")
    st.dataframe(frame, hide_index=True, width="stretch", key="shortlist_month_table")
    left, right = st.columns(2)
    for column, field in ((left, "return_pct"), (right, "closing_spent_pct")):
        x, y, series = _label("month"), _label(field), _label("order")
        chart = alt.Chart(frame[[x, y, series]]).encode(
            x=alt.X(f"{x}:O", title="Месяц UTC"),
            y=alt.Y(f"{y}:Q", stack=None, scale=alt.Scale(padding=14)),
            color=alt.Color(f"{series}:N"),
        )
        if months[0]["month"] == months[-1]["month"]:
            chart = chart.mark_bar().encode(xOffset=f"{series}:N")
        else:
            chart = chart.mark_line(point=True, invalid="break-paths-show-domains")
        exact = [Fraction(m[field]) if m.get(field) is not None else None for m in months]
        plot = plots.interactive(chart, x, y, series=series, exact=exact)
        column.altair_chart(plot.properties(height=300), width="stretch")
