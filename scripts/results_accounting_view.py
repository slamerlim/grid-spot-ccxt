"""Tables and financial charts for verified research-accounting publications."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from fractions import Fraction
from typing import Any, cast

import altair as alt
import pandas as pd  # type: ignore[import-untyped]
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from scripts import results_viewer_data as data
from scripts.results_accounting import METRICS as BAR_METRICS
from scripts.results_accounting import BarValues
from scripts.results_shortlist_detail import ORDERS

GROUPS = {"all": "Все конфигурации", "matrix": "Вся матрица", "shortlist": "Топ-10"}
PERIODS = {"overall": "Ноябрь 2025 — октябрь 2026", "history": "Вся история"}
UNITS = {"pct": "%", "usdt": "USDT"}
SPOT_BALANCES = {
    "quote_total": "Всего средств в валюте котировки",
    "quote_free": "Свободные средства в валюте котировки",
    "quote_used": "Средства в резерве под активные BUY",
    "base_cost_total": "Рыночная стоимость всех открытых монет",
    "base_cost_free": "Рыночная стоимость свободных монет",
    "base_cost_used": "Рыночная стоимость монет в резерве под SELL",
    "spent": "Закупочная стоимость открытых монет без комиссий",
}
BALANCE_COLUMNS = tuple("base_cost_free_max" if k == "base_cost_free" else k for k in SPOT_BALANCES)
PRIMARY_CHARTS = ("rp", "equity", "spent")
MONEY = {
    "profit_closed": "Сумма прибыльных закрытий (P)",
    "rp": "Результат всех закрытий (RP)",
    "profit_30d": "P за 30 дней",
    "rp_30d": "Средний RP за 30 дней",
    "spent_max": "Пик spent",
    "spent_median": "Медиана spent",
    "spent_mean": "Средний spent",
    "capital": "Расчётная потребность в капитале",
    **{k: f"{k} · {label.lower()}" for k, label in SPOT_BALANCES.items()},
    "equity": "Изменение Equity",
    "total_pnl": "Чистый PnL",
    "max_drawdown": "Максимальная просадка",
    "fees": "Комиссии",
    "realized_gross": "Закрытый PnL до комиссий",
    "unrealized_gross": "Открытый PnL до комиссий",
}
RP_RATES = {
    "rp_30d_pct_max": "RP за 30 дней / пик spent, %",
    "rp_30d_pct_median": "RP за 30 дней / медиана spent, %",
    "rp_30d_pct_mean": "RP за 30 дней / средний spent, %",
}
PROFIT_RATES = {
    "profit_30d_pct_max": "P за 30 дней / пик spent, %",
    "profit_30d_pct_median": "P за 30 дней / медиана spent, %",
    "profit_30d_pct_mean": "P за 30 дней / средний spent, %",
}
PARAMS = ("step_pct", "tp_pct", "exchange_tp_pct", "global_tp_pct", "buy_floor_pct")
BASE_FIELDS = (
    "id",
    *PARAMS,
    "sharpe",
    "sortino",
    "sharpe_status",
    "sortino_status",
    "buy_count",
    "sell_count",
)

COLUMN_HELP = {
    "id": "Идентификатор настроек. Двойной клик открывает карточку этой конфигурации.",
    "rank": (
        "Место по годовому портфелю. Сначала сравнивают число прибыльных месяцев в обоих "
        "порядках цен, затем число месяцев выше +10% в обоих, затем меньший из двух итоговых PnL."
    ),
    "role": "«Контроль» отмечает исходный вариант для сравнения, «Лидер» — первое место рейтинга.",
    "step_pct": "Расстояние между соседними уровнями BUY. Определяет, как часто сетка докупает.",
    "buy_floor_pct": "Глубина от основы сетки, до которой разрешены новые покупки.",
    "tp_pct": "На сколько процентов выше средней цены покупки ставится обычный SELL позиции.",
    "special_tp": (
        "Цель SELL для первой позиции после углублённого входа. Учитывает его особое правило."
    ),
    "exchange_tp_pct": (
        "Порог запуска выхода на одной бирже. Чистый результат её цикла после предполагаемых "
        "комиссий закрытия сравнивается с пиком spent этого цикла."
    ),
    "global_tp_pct": (
        "Базовый порог выхода по всему портфелю относительно пика spent глобального цикла. "
        "При наличии правила снижения действующий порог меняется по расписанию из карточки."
    ),
    "total_pnl": (
        "Сколько заработала или потеряла стратегия с учётом открытых монет и уплаченных комиссий."
    ),
    "equity": (
        "Изменение стоимости портфеля с начала периода. В этой модели совпадает с чистым PnL."
    ),
    "profit_closed": (
        "Сумма положительных результатов закрытий после комиссий покупки и продажи. "
        "Например, закрытия +10 и −4 дают P = 10 и RP = 6."
    ),
    "rp": (
        "Сумма результатов всех закрытых позиций после обеих комиссий, включая убытки. "
        "Разность P и RP показывает потери на убыточных закрытиях."
    ),
    "profit_30d": (
        "P за весь период делится на его фактическую длительность в сутках и умножается на 30. "
        "Показывает средний темп прибыльных закрытий за 30 суток."
    ),
    "profit_30d_pct_max": "P за 30 дней в процентах от максимальной суммы в открытых позициях.",
    "profit_30d_pct_median": (
        "P за 30 дней в процентах от медианного spent на конец минуты. "
        "Как минимум половину минут в позициях было столько средств или меньше."
    ),
    "profit_30d_pct_mean": (
        "P за 30 дней в процентах от среднего spent на конец минуты. "
        "Все минуты выбранного периода, включая нулевые, имеют одинаковый вес."
    ),
    "rp_30d": (
        "Средний темп закрытой прибыли за 30 календарных дней по всему периоду. В режиме % "
        "совпадает с «RP за 30 дней / пик spent». Итоги отдельных месяцев приведены в карточке."
    ),
    "rp_30d_pct_max": (
        "Средний 30-дневный RP в процентах от наибольшей суммы в позициях. Сравнивает темп "
        "закрытой прибыли с пиковым вложением."
    ),
    "rp_30d_pct_median": (
        "Средний 30-дневный RP в процентах от медианного минутного spent. При малом типичном "
        "вложении процент может быть большим."
    ),
    "rp_30d_pct_mean": (
        "Средний 30-дневный RP в процентах от среднего минутного spent. Показывает, сколько "
        "закрытой прибыли приносили обычно занятые средства."
    ),
    "spent_max": (
        "Наибольшая одновременная закупочная стоимость открытых позиций. В USDT показывает "
        "размер вложения на пике, в процентах от себя равна 100% при ненулевом пике."
    ),
    "spent_mean": (
        "Среднее вложение по минутам, включая минуты с нулевой позицией. Показывает обычную "
        "загрузку средств с учётом длительности."
    ),
    "spent_median": (
        "Середина распределения минутных вложений, включая нули. Показывает типичное вложение "
        "даже при редких больших пиках."
    ),
    "spent": (
        "Сколько стоила покупка оставшихся на конец периода монет без комиссий. Сравните с "
        "base_cost_total, чтобы увидеть открытую прибыль или убыток до комиссий."
    ),
    "capital": (
        "Сколько стартовых средств задним числом потребовалось бы для всех покупок и резервов. "
        "Для портфеля суммируются потребности отдельных бирж."
    ),
    "quote_total": (
        "Весь остаток валюты котировки на конец периода с учётом расчётного капитала. Равен "
        "сумме quote_free и quote_used."
    ),
    "quote_free": "Остаток валюты котировки, свободный для новых покупок на конец периода.",
    "quote_used": "Сколько валюты котировки зарезервировано на конец периода под активные BUY.",
    "base_cost_total": (
        "Рыночная стоимость всех открытых монет на конец периода, включая свободные монеты "
        "и монеты в резерве под SELL."
    ),
    "base_cost_free_max": (
        "Наибольшая стоимость монет вне резерва SELL за выбранный период. Она учитывает "
        "состояния внутри часа, в том числе высвобождение монет при замене лимитного SELL."
    ),
    "base_cost_used": (
        "Рыночная стоимость монет в резерве под SELL на конец периода. Показывает, какая часть "
        "позиции уже занята заявками."
    ),
    "fees": (
        "Сумма всех списанных комиссий. Включает комиссии за покупки монет, оставшихся открытыми."
    ),
    "realized_gross": (
        "Результат закрытых позиций до комиссий. Разница с RP показывает комиссии этих позиций."
    ),
    "unrealized_gross": (
        "Прибыль или убыток открытых позиций до комиссий по последней известной цене."
    ),
    "max_drawdown": (
        "Наибольшее падение чистого накопленного PnL от ранее достигнутого максимума. В режиме "
        "% делится на пик spent за весь выбранный период."
    ),
    "buy_count": "Число исполненных покупок. Докупки одной позиции считаются отдельно.",
    "sell_count": (
        "Число исполненных продаж позиций. При общем выходе продажа каждой монеты учитывается "
        "отдельно."
    ),
    "sharpe": (
        "Средний чистый месячный PnL относительно разброса всех месячных PnL. Полные месяцы "
        "UTC, нулевая ставка, годовой пересчёт."
    ),
    "sortino": (
        "Средний чистый месячный PnL относительно отклонений ниже нуля. Полные месяцы UTC, "
        "нулевая цель, годовой пересчёт."
    ),
    "sharpe_status": (
        "Поясняет пустое значение Sharpe, например при недостатке полных месяцев или нулевом "
        "разбросе."
    ),
    "sortino_status": (
        "Поясняет пустое значение Sortino, например при недостатке полных месяцев или "
        "отсутствии отрицательных месячных PnL."
    ),
    "positive_months_pct": (
        "Доля общих полных месяцев UTC, в которых чистый PnL положителен сразу при обоих "
        "порядках цен. Показывает регулярность прибыли."
    ),
    "hit_months_pct": (
        "Доля общих полных месяцев UTC, когда чистый PnL строго выше 10% месячного пика spent в "
        "обоих порядках цен. Измеряет попадания в цель."
    ),
    **{
        key + "_" + order: f"{explanation} Порядок цен {label}."
        for order, label in ORDERS.items()
        for key, explanation in (
            ("return", "Чистый PnL за выбранный период в процентах от пика spent этого периода."),
            (
                "median",
                "Типичный месяц. Медиана чистых месячных PnL в процентах от пика spent "
                "соответствующего месяца. Учитываются полные месяцы с ненулевым пиком.",
            ),
            ("sharpe", "Sharpe этого сценария. При его выборе совпадает с колонкой Sharpe."),
            ("sortino", "Sortino этого сценария. При его выборе совпадает с колонкой Sortino."),
        )
    },
}
DAY_MS = 86_400_000


def profit_columns(units: str) -> list[str]:
    columns = ["profit_closed", "rp"]
    if units == "usdt":
        columns.append("profit_30d")
    return [*columns, *PROFIT_RATES]


def fields(units: str) -> dict[str, data.Column]:
    suffix = "USDT" if units == "usdt" else "% от пика spent"
    titles = dict(MONEY, equity="Чистый PnL (изменение Equity)")
    for key in SPOT_BALANCES:
        titles[key] += " на конец периода"
    del titles["base_cost_free"]
    titles["base_cost_free_max"] = "base_cost_free · максимум за период"
    return {
        **{k: data.BY_KEY[k] for k in BASE_FIELDS},
        **{k: data.Column(k, f"{title}, {suffix}") for k, title in titles.items()},
        **{k: data.Column(k, title) for k, title in PROFIT_RATES.items()},
        **{k: data.Column(k, title) for k, title in RP_RATES.items()},
    }


def money(value: Any, peak: Fraction, units: str) -> Fraction | None:
    if value is None or units == "pct" and not peak:
        return None
    amount = Fraction(value)
    return amount if units == "usdt" else amount * 100 / peak


def table_row(
    source: Mapping[str, Any], units: str, free_peak: tuple[int, Fraction] | None = None
) -> data.Row:
    peak = Fraction(source["spent_max"])
    row: data.Row = {"id": source["config_id"]}
    for k in (*PARAMS, "sharpe", "sortino", "buy_count", "sell_count", *PROFIT_RATES, *RP_RATES):
        value = source.get(k)
        row[k] = Fraction(value) if value is not None else None
    for k in ("sharpe_status", "sortino_status"):
        value = source.get(k)
        row[k] = data.STATUS.get(value, value) if value is not None else None
    if row["buy_floor_pct"] is not None:
        row["buy_floor_pct"] = -abs(Fraction(str(row["buy_floor_pct"])))
    for key in MONEY:
        if key != "base_cost_free":
            row[key] = money(source.get(key), peak, units)
    if free_peak is not None:
        row["base_cost_free_max"] = money(free_peak[1], peak, units)
    return row


def spot_balance_table(
    summary: Mapping[str, Any], units: str, free_peak: tuple[int, Fraction] | None
) -> None:
    peak = Fraction(summary["spent_max"])
    suffix = "USDT" if units == "usdt" else "% от пика spent"
    title = "Значение, " + suffix
    rows = []
    for key, label in SPOT_BALANCES.items():
        if key == "base_cost_free":
            value = free_peak[1] if free_peak is not None else None
            observation = "Максимум за период"
        else:
            value = summary.get(key)
            observation = "На конец периода"
        amount = money(value, peak, units)
        rows.append(
            {
                "Показатель": key,
                "Срез": observation,
                title: float(amount) if amount is not None else None,
                "Что учитывается": label,
            }
        )
    st.subheader("Спотовые балансы")
    st.dataframe(
        pd.DataFrame(rows),
        hide_index=True,
        width="stretch",
        column_config={title: st.column_config.NumberColumn(title, format="%.6f")},
    )
    if free_peak is None:
        if summary["end_ms"] > summary["start_ms"]:
            st.caption("Максимум base_cost_free появится после подробного расчёта часовой истории.")
    elif free_peak[1]:
        hour = free_peak[0]
        start = datetime.fromtimestamp(hour / 1000, UTC)
        end = datetime.fromtimestamp((hour + 3_600_000) / 1000, UTC)
        st.caption(
            f"Первый час достижения максимума base_cost_free · {start:%d.%m.%Y %H:%M} — "
            f"{end:%d.%m.%Y %H:%M} UTC."
        )
    if units == "pct" and not peak:
        st.caption("Пик spent равен нулю. Суммы доступны в USDT.")


def month_frame(
    months: Iterable[dict[str, Any]], total: Mapping[str, Any], units: str
) -> pd.DataFrame:
    period_net = Fraction()
    pnl = f"Чистый PnL, {UNITS[units]}"
    rows: list[dict[str, Any]] = []
    for month in months:
        net = Fraction(month["total_pnl"])
        period_net += net
        result = money(net, Fraction(month["peak_spent"]), units)
        rows.append(
            {
                "Месяц UTC": month["month"],
                "Полный месяц": month["complete_month"],
                pnl: None if result is None else float(result),
            }
        )
    if period_net != Fraction(total["total_pnl"]):
        raise ValueError("Сумма месячного PnL не совпала с итогом выбранной конфигурации.")
    return pd.DataFrame(rows)


def monthly_results(
    scenarios: Mapping[str, tuple[Iterable[dict[str, Any]], Mapping[str, Any]]],
    units: str,
) -> DeltaGenerator:
    frames = []
    for order, (months, total) in scenarios.items():
        frame = month_frame(months, total, units)
        if not frame.empty:
            frame["Порядок цен"] = ORDERS[order]
            frames.append(frame)
    if not frames:
        st.info("У выбранной области за этот период нет месячных записей.")
        return st.container()
    frame = pd.concat(frames, ignore_index=True).sort_values(["Месяц UTC", "Порядок цен"])
    suffix = UNITS[units]
    pnl = f"Чистый PnL, {suffix}"
    st.subheader("Месячный чистый PnL")
    bars = (
        alt.Chart(frame)
        .mark_bar()
        .encode(
            x=alt.X("Месяц UTC:O", sort="ascending"),
            xOffset="Порядок цен:N",
            y=alt.Y(f"{pnl}:Q", scale=alt.Scale(zero=True), stack=None),
            color=alt.Color("Порядок цен:N"),
            opacity=alt.condition(alt.datum["Полный месяц"], alt.value(1), alt.value(0.5)),
            tooltip=[
                "Месяц UTC:O",
                "Порядок цен:N",
                alt.Tooltip(f"{pnl}:Q", format=",.4f"),
                "Полный месяц:N",
            ],
        )
    )
    baseline = (
        alt.Chart(pd.DataFrame({"Ноль": [0]}))
        .mark_rule(color="#78828b")
        .encode(y=alt.Y("Ноль:Q", title=pnl))
    )
    pnl_chart = bars + baseline
    if units == "pct":
        target = (
            alt.Chart(pd.DataFrame({"Цель": [10]}))
            .mark_rule(color="#aa6a13", strokeDash=[6, 4])
            .encode(y=alt.Y("Цель:Q", title=pnl), tooltip=alt.value("Цель +10%"))
        )
        pnl_chart += target
    st.altair_chart(pnl_chart.properties(height=250), width="stretch")
    if units == "pct":
        st.caption(
            "Пунктир — цель +10% от пика spent этого месяца. При нулевом пике процент не определён."
        )
    if not frame["Полный месяц"].all():
        st.caption("Светлые столбцы показывают неполные месяцы.")
    return st.container()


def _scale(denominator: Fraction, units: str) -> Fraction:
    if units == "pct" and denominator <= 0:
        raise ValueError("Процент не определён при нулевом пике spent.")
    return 100 / denominator if units == "pct" else Fraction(1)


def _scaled_ohlc(values: Sequence[Any], scale: Fraction) -> tuple[float, float, float, float]:
    opening, high, low, close = map(Fraction, values)
    if not low <= min(opening, close) <= max(opening, close) <= high:
        raise ValueError("В опубликованном интервале нарушен порядок экстремумов.")
    return float(opening * scale), float(high * scale), float(low * scale), float(close * scale)


def _interval(stamp: int, end: int, interval: int) -> dict[str, Any]:
    close = datetime.fromtimestamp(min(stamp + interval, end) / 1000, UTC)
    return {"time": close, "utc": close.strftime("%Y-%m-%d %H:%M")}


def period_chart(
    bars: Sequence[Sequence[Any]],
    metric: str,
    denominator: Fraction,
    units: str,
    start: int,
    end: int,
    interval: int,
) -> alt.Chart | alt.LayerChart:
    scale = _scale(denominator, units)
    if metric == "base_cost_free":
        peaks = []
        for stamp, *values in bars:
            lo = datetime.fromtimestamp(max(stamp, start) / 1000, UTC)
            hi = datetime.fromtimestamp(min(stamp + interval, end) / 1000, UTC)
            peaks.append(
                {
                    "start": lo,
                    "end": hi,
                    "utc": f"{lo:%Y-%m-%d %H:%M} — {hi:%Y-%m-%d %H:%M}",
                    "H": _scaled_ohlc(values, scale)[1],
                }
            )
        bucket = "день" if interval == DAY_MS else "час"
        chart = (
            alt.Chart(pd.DataFrame(peaks))
            .mark_bar(color="#21699b")
            .encode(
                x=alt.X("start:T", title="Интервал (UTC)", scale=alt.Scale(type="utc")),
                x2="end:T",
                y=alt.Y("H:Q", title=UNITS[units], scale=alt.Scale(zero=True)),
                tooltip=[
                    alt.Tooltip("utc:N", title="Интервал UTC"),
                    alt.Tooltip("H:Q", title="Максимум", format=",.6f"),
                ],
            )
            .properties(title=f"base_cost_free · максимум за {bucket}", height=320)
        )
        return cast(alt.Chart, chart)
    records = []
    segment = 0
    last = None
    for stamp, *values in bars:
        opening, high, low, close = _scaled_ohlc(values, scale)
        if last is None or last + interval != stamp:
            segment += 1
            if metric == "rp":
                # The first observed opening anchors the first displayed step.
                first = datetime.fromtimestamp(max(start, stamp) / 1000, UTC)
                records.append({"time": first, "C": opening, "segment": segment})
        records.append(
            {**_interval(stamp, end, interval), "segment": segment, "C": close, "H": high, "L": low}
        )
        last = stamp
    title = metric if metric in SPOT_BALANCES else MONEY[metric]
    name = UNITS[units]
    base = alt.Chart(pd.DataFrame(records)).encode(
        x=alt.X("time:T", title="Конец интервала (UTC)", scale=alt.Scale(type="utc")),
        detail="segment:N",
        tooltip=[
            alt.Tooltip("utc:N", title="Конец интервала UTC"),
            alt.Tooltip("C:Q", title="На конец", format=",.6f"),
            alt.Tooltip("L:Q", title="Минимум", format=",.6f"),
            alt.Tooltip("H:Q", title="Максимум", format=",.6f"),
        ],
    )
    zoom = metric in PRIMARY_CHARTS
    line = base.mark_line(
        interpolate="step-after" if metric == "rp" else "linear",
        point=len(bars) == 1 or segment > 1,
        color="#21699b",
        clip=zoom,
    ).encode(y=alt.Y("C:Q", title=name, scale=alt.Scale(zero=False)), order="time:T")
    if metric == "spent":
        extremes = base.mark_tick(orient="horizontal", size=5, color="#ab560c", clip=zoom).encode(
            y="H:Q"
        )
    else:
        extremes = base.mark_rule(color="#8497ab", opacity=0.55, clip=zoom).encode(
            y="L:Q", y2="H:Q"
        )
    chart = (extremes + line).properties(title=title, height=320)
    if zoom:
        chart = chart.interactive(bind_y=False, name="time_zoom")
    return cast(alt.LayerChart, chart)


def quote_balance_chart(
    bars: Sequence[tuple[int, Sequence[Sequence[Any]]]],
    denominator: Fraction,
    units: str,
    end: int,
    interval: int,
) -> alt.Chart:
    scale = _scale(denominator, units)
    labels = ["Свободно", "Занято", "Всего"]
    records = []
    segment = 0
    last = None
    for stamp, values in bars:
        if last is None or last + interval != stamp:
            segment += 1
        row = _interval(stamp, end, interval)
        row["segment"] = segment
        for label, balance in zip(labels, values, strict=True):
            row[label] = _scaled_ohlc(balance, scale)[3]
        records.append(row)
        last = stamp
    chart = (
        alt.Chart(pd.DataFrame(records))
        .transform_fold(list(labels), as_=["series", "amount"])
        .mark_line(interpolate="linear", point=len(bars) == 1 or segment > 1, clip=True)
        .encode(
            x=alt.X("time:T", title="Конец интервала (UTC)", scale=alt.Scale(type="utc")),
            y=alt.Y(
                "amount:Q",
                title=f"На конец, {UNITS[units]}",
                scale=alt.Scale(zero=False),
            ),
            color=alt.Color(
                "series:N",
                title=None,
                scale=alt.Scale(domain=labels, range=["#21699b", "#b36019", "#7463a2"]),
            ),
            strokeDash=alt.StrokeDash(
                "series:N",
                title=None,
                scale=alt.Scale(domain=labels, range=[[1, 0], [1, 0], [5, 3]]),
            ),
            detail="segment:N",
            order="time:T",
            tooltip=[
                alt.Tooltip("utc:N", title="Конец интервала UTC"),
                *[alt.Tooltip(f"{label}:Q", format=",.6f") for label in labels],
            ],
        )
        .properties(title="Средства в валюте котировки", height=320)
        .interactive(bind_y=False, name="time_zoom")
    )
    return cast(alt.Chart, chart)


def chart_windows(start_ms: int, end_ms: int) -> dict[str, tuple[int, int]]:
    """Hour charts load at most one UTC month. Preserve first/last partial days."""
    windows = {}
    lo = start_ms
    while lo < end_ms:
        start = datetime.fromtimestamp(lo / 1000, UTC)
        next_month = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start.month == 12:
            next_month = next_month.replace(year=start.year + 1, month=1)
        else:
            next_month = next_month.replace(month=start.month + 1)
        hi = min(end_ms, int(next_month.timestamp()) * 1000)
        windows[start.strftime("%Y-%m")] = lo, hi
        lo = hi
    return windows


def dismiss_chart_confirmation() -> None:
    st.session_state.pop("accounting_confirmation", None)


@st.dialog("Рассчитать часовые и дневные графики?", on_dismiss=dismiss_chart_confirmation)
def confirm_charts(pub: Any, period: str, order: str, cid: str) -> None:
    from scripts import results_accounting_jobs

    st.write(
        f"{cid} · {PERIODS[period]} · {ORDERS[order]}. Повторный расчёт использует все "
        "пары конфигурации. Сохранённые графики будут доступны для всех бирж и портфеля."
    )
    yes, no = st.columns(2)
    if yes.button("Да", type="primary", key="accounting_confirm"):
        try:
            results_accounting_jobs.request(pub, period, order, cid)
            dismiss_chart_confirmation()
        except (OSError, ValueError, RuntimeError) as exc:
            st.error(str(exc))
            return
        st.rerun()
    if no.button("Нет", key="accounting_cancel"):
        dismiss_chart_confirmation()
        st.rerun()


@st.fragment(run_every=2)
def chart_progress(pub: Any, group: str, period: str, order: str, cid: str) -> None:
    from scripts import results_accounting_jobs

    if pub.has_bars(group, period, order, cid):
        st.rerun()
    progress = results_accounting_jobs.status(pub, period, order, cid)
    if progress:
        st.write("Задача в очереди" if progress["status"] == "QUEUED" else "Подробный расчёт")
        observed = progress.get("progress", {})
        count, total = observed.get("processed_records"), pub.manifest["historical_records"][period]
        if count is not None and total:
            st.progress(min(1.0, count / total), text=f"{count:,} / {total:,} записей")
        if stamp := observed.get("last_ms"):
            moment = datetime.fromtimestamp(stamp / 1000, UTC)
            st.caption(f"Обработанная дата · {moment:%d.%m.%Y %H:%M} UTC")
        if rate := observed.get("record_rate_per_second"):
            st.caption(f"Скорость · {rate:,.0f} записей/с")
        if progress.get("error"):
            st.error(str(progress["error"]))
    if not progress or progress["status"] not in ("QUEUED", "RUNNING"):
        st.rerun()


@st.cache_data(max_entries=16, show_spinner=False)
def chart_bars(
    _pub: Any,
    digest: str,
    group: str,
    period: str,
    order: str,
    scope: str,
    cid: str,
    frame: str,
    lo: int,
    hi: int,
) -> list[tuple[int, tuple[BarValues, ...]]]:
    # The publication hash binds immutable frames. Keep only small visible windows.
    return list(_pub.metric_bars(group, period, order, scope, cid, BAR_METRICS, frame, lo, hi))


def financial_charts(
    pub: Any,
    group: str,
    period: str,
    order: str,
    scope: str,
    cid: str,
    summary: Mapping[str, Any],
    units: str,
    *,
    primary: DeltaGenerator | None = None,
) -> None:
    if primary is None:
        primary = st.container()
    primary.subheader("Динамика по дням и часам")
    if not pub.has_bars(group, period, order, cid):
        with primary:
            if group == "matrix":
                from scripts import results_accounting_jobs

                job = results_accounting_jobs.status(pub, period, order, cid)
                if job and job["status"] in ("QUEUED", "RUNNING"):
                    chart_progress(pub, group, period, order, cid)
                else:
                    if job and job["status"] != "NOT_STARTED":
                        st.warning(f"Состояние расчёта · {job['status']}. {job.get('error', '')}")
                    selection = (pub.sha256, period, order, cid)
                    if st.button("Рассчитать подробности и графики", key="accounting_request"):
                        st.session_state["accounting_confirmation"] = selection
                    if st.session_state.get("accounting_confirmation") == selection:
                        confirm_charts(pub, period, order, cid)
            else:
                st.error("В проверенной публикации десятки отсутствуют графики.")
        return
    key = f"{group}/{period}/{order}/{scope}/{cid}"
    timeframe = primary.selectbox(
        "Интервал UTC",
        ("day", "hour"),
        format_func={"day": "День", "hour": "Час"}.__getitem__,
        key="accounting_frame",
    )
    lo, hi = (int(t) for t in pub.manifest["window_utc_ms"][period])
    lo, hi = max(lo, int(summary["start_ms"])), min(hi, int(summary["end_ms"]))
    if lo >= hi:
        primary.info("За выбранный период у этой биржи нет наблюдений.")
        return
    if timeframe == "hour":
        windows = chart_windows(lo, hi)
        month = primary.selectbox("Месяц (UTC)", list(windows), key="chart_window_" + key)
        lo, hi = windows[month]
    step_ms = DAY_MS if timeframe == "day" else 3_600_000
    denominator = Fraction(summary["spent_max"])
    if units == "pct" and not denominator:
        primary.info("Пик spent равен нулю. Выберите USDT для просмотра номинальных значений.")
        return
    # The first observed minute may fall inside the first stored UTC bucket.
    bars = chart_bars(
        pub,
        pub.sha256,
        group,
        period,
        order,
        scope,
        cid,
        timeframe,
        lo // step_ms * step_ms,
        hi,
    )
    if not bars:
        primary.info("В этом окне нет наблюдений.")
        return
    series = {
        metric: [(stamp, *values[i]) for stamp, values in bars]
        for i, metric in enumerate(BAR_METRICS)
    }
    primary.caption(
        "Колёсико мыши меняет масштаб по времени. Ступени RP показывают результат закрытий. "
        "Вертикальные отрезки на RP и Equity отмечают минимум и максимум интервала. "
        "Оранжевые отметки на spent показывают пик вложений."
    )
    for metric in PRIMARY_CHARTS:
        chart = period_chart(series[metric], metric, denominator, units, lo, hi, step_ms)
        primary.altair_chart(chart, width="stretch")
    quote_metrics = ("quote_free", "quote_used", "quote_total")
    quote_indices = [BAR_METRICS.index(metric) for metric in quote_metrics]
    quote_bars = [(stamp, tuple(values[i] for i in quote_indices)) for stamp, values in bars]
    primary.altair_chart(
        quote_balance_chart(quote_bars, denominator, units, hi, step_ms), width="stretch"
    )

    st.caption(
        "Столбцы base_cost_free показывают максимум за каждый интервал. "
        "Линии остальных показателей показывают значения на конец интервала, "
        "вертикальные отрезки — минимум и максимум."
    )
    for row in (
        ("quote_total", "quote_free", "quote_used"),
        ("base_cost_total", "base_cost_free", "base_cost_used"),
    ):
        for column, metric in zip(st.columns(3), row, strict=True):
            chart = period_chart(series[metric], metric, denominator, units, lo, hi, step_ms)
            column.altair_chart(chart.properties(height=200), width="stretch")
