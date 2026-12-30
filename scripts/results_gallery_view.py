"""Browse prepared historical cards. A page read never starts a replay."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Any

import pandas as pd  # type: ignore[import-untyped]
import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st
import streamlit.components.v1 as components

from scripts import results_charts as plots
from scripts import results_rp_cards as rp_cards
from scripts.realized_metrics import monthly_realized_pnl, realized_amounts
from scripts.results_accounting import DAY, calendar_months
from scripts.results_gallery import (
    BUY_GRACE_INFO,
    DRAWDOWN_FILE,
    Gallery,
    decode_curve,
    decode_money_curve,
    lesser,
    ratio,
)
from scripts.results_viewer_units import choose_units

Row = dict[str, Any]
MINUTE = 60_000
MinuteSource = tuple[Path, str, str, str]
ORDERS = {"ohlc": "O → H → L → C", "olhc": "O → L → H → C"}
HOMEPAGE_PERIODS = {
    "2024-11-01 — 2026-10-31": "Последние 2 года · ноябрь 2024 — октябрь 2026",
    "2025-11-01 — 2026-10-31": "Последний год · ноябрь 2025 — октябрь 2026",
}
TOP100_PERIODS = {
    "2024-12-01 — 2026-11-30": "2 года · декабрь 2024 — ноябрь 2026",
    "2025-12-01 — 2026-11-30": "1 год · декабрь 2025 — ноябрь 2026",
    "2018-01-01 — 2026-12-16": "Вся история · 01.01.2018 — 16.12.2026 (неполный декабрь)",
}


def available_periods(stored: list[str]) -> dict[str, str]:
    current = {key: label for key, label in TOP100_PERIODS.items() if key in stored}
    if not current:
        return HOMEPAGE_PERIODS
    return {
        **current,
        **{key: key for key in HOMEPAGE_PERIODS if key in stored},
    }


# The immutable gallery index uses "rp" for monthly realized PnL, not the RP amount.
COLUMNS = {
    "id": "Конфигурация",
    "rp": "Среднемесячный реализованный PnL / пик spent, %",
    "worst": "Худший среднемесячный реализованный PnL, %",
    "drawdown": "Максимальная просадка / пик spent, %",
    "holding": "Среднее удержание, суток",
    "order": "Порядок цен",
    "pnl": "Общий PnL / пик spent, %",
    "venue_tp": "Биржевые TP по месяцам",
    "global_tp": "Глобальные TP по месяцам",
    "pairs": "Пар",
    "study": "Прогон",
    "scenario": "Сценарий",
    "period": "Период UTC",
}
gallery_table = components.declare_component(
    "results_gallery_table", path=str(Path(__file__).with_name("results_gallery_table"))
)
HOLDING_NOTE = (
    "Удержание — среднее время от BUY до SELL или конца периода с весом по сумме покупки. "
    "≈ означает расчёт по минутным остаткам с погрешностью до 3 секунд. "
    "Прочерк означает отсутствие данных или неопределённое значение."
)


def holding_label(stats: Row) -> str:
    value = stats.get("holding_days")
    if value is None:
        return "—"
    prefix = "≈ " if stats.get("holding_method") == "minute_bound_3s" else ""
    return prefix + f"{Fraction(value):.2f}".replace(".", ",") + " сут."


SERIES = {
    "rp": "Реализованный PnL",
    "equity_change": "Общий PnL",
    "spent": "spent на конец месяца",
    "peak_spent": "Пик spent за месяц",
}
BALANCE_CHARTS = {
    "spent": "spent · стоимость открытых покупок",
    "quote_total": "quote_total · всего в валюте котировки",
    "quote_free": "quote_free · свободно в валюте котировки",
    "quote_used": "quote_used · зарезервировано под BUY",
    "base_cost_total": "base_cost_total · стоимость открытых монет по цене рынка",
    "base_cost_used": "base_cost_used · стоимость монет в резерве под SELL",
    "base_cost_free_max": "base_cost_free · максимальная стоимость свободных монет за месяц",
}
RULES = {
    "step_pct": "Шаг BUY",
    "tp_pct": "TP монеты",
    "exchange_tp_pct": "Биржевой TP",
    "global_tp_pct": "Глобальный TP",
    "buy_floor_pct": "Глубина BUY",
}


@st.cache_resource(max_entries=2, show_spinner=False)
def load_gallery(path: str, edition: bytes) -> Gallery:
    """Cache the comparisons and holding times for this specific edition."""
    return Gallery(Path(path))


def number(value: Any, units: str = "pct", places: int = 2) -> str:
    if value is None:
        return "—"
    x = Fraction(value)
    if units == "usdt":
        digits = f"{x:,.4f}" if not x or abs(x) >= Fraction(1, 10000) else f"{x:.4g}"
        if "e" not in digits:
            digits = digits.rstrip("0").rstrip(".")
        return digits.replace(",", " ").replace(".", ",") + " USDT"
    return f"{x:.{places}f}%".replace(".", ",")


def display_curve(g: Gallery, db: Any, frame: int | None, units: str) -> list[Row]:
    if frame is None:
        return []
    raw = g.blob(db, frame)
    if units == "pct":
        return decode_curve(raw)
    return [
        {k: Fraction(v) if k != "ms" and v is not None else v for k, v in row.items()}
        for row in decode_money_curve(raw)
    ]


def spark(values: list[int]) -> Row:
    return {"values": values, "turns": plots.extrema(values)}


def hourly_links(g: Gallery, db: Any, units: str) -> None:
    links = []
    for record in db.execute(
        "select cid,uid,price_order,card from cases where study like 'results-viewer-ssh/%' "
        "and period=? order by cid,price_order",
        ("2025-11-01 — 2026-10-31",),
    ):
        if g.blob(db, record["card"]).get("native") in ("leader", "s08"):
            links.append(
                f"[{record['cid']} · {record['price_order'].upper()}]"
                f"(?record={record['uid']}&units={units})"
            )
    if links:
        st.markdown("**Часовые балансы за ноябрь 2025 — октябрь 2026**　" + "　·　".join(links))


def _study_label(study: str) -> str:
    # Published card IDs depend on the original study title.
    if study.startswith("Распределение капитала · 7 бирж · "):
        return "По тикеру · " + study
    return study or "Все"


def _configuration_label(study: str, cid: str) -> str:
    if study.startswith("P12 · листинги USDT за ") and cid.endswith(("-L07", "-L30", "-L90")):
        return f"{cid} · листинги за {int(cid[-2:])} суток"
    if study.startswith("P12 · рейтинг за 90 суток · "):
        metric = {
            "protected90": "волатильность",
            "abn10": "ABN с шагом 10%",
            "abn_eqb": "ABN с шагом по числу пар",
        }.get(cid.rsplit("-", 1)[-1])
        if metric:
            return f"{cid} · {metric} за 90 суток"
    # The two reused controls encode the funding policy in their packet IDs.
    if study.startswith("По проекту · Распределение капитала · 7 бирж · ") and cid.endswith(
        ("-demand", "-equal")
    ):
        return cid.rsplit("-", 1)[0]
    return cid


def _show_all_matches() -> None:
    st.session_state.update(
        gallery_window="",
        gallery_study="",
        gallery_price_order="",
        gallery_has_signals=False,
        gallery_has_spent=False,
    )


def index_page(g: Gallery, db: Any) -> None:
    st.title("GRID — результаты бэктестов")
    search = st.text_input(
        "Поиск по названию конфигурации",
        type="search",
        placeholder="Введите часть названия или код, например F01",
        key="gallery_search",
        live=True,
        bind="query-params",
    ).strip()
    window_col, study_col, order_col, units_col = st.columns([2.2, 2, 1.2, 1.1])
    study = study_col.selectbox(
        "Прогон",
        ["", *g.options(db, "study")],
        format_func=_study_label,
        key="gallery_study",
    )
    periods = {**available_periods(g.options(db, "period")), "": "Все периоды"}
    period = window_col.selectbox(
        "Период UTC",
        list(periods),
        format_func=periods.__getitem__,
        key="gallery_window",
    )
    order = order_col.selectbox(
        "Порядок цен",
        ["", *g.options(db, "price_order")],
        format_func=lambda s: ORDERS.get(s, s) if s else "Все",
        key="gallery_price_order",
    )
    with units_col:
        units = choose_units()
    left, right, middle, special = st.columns([1, 1, 2, 2], vertical_alignment="bottom")
    with_events = False
    if period == next(iter(HOMEPAGE_PERIODS)):
        with_events = middle.checkbox("Только со spent по исполнениям", key="gallery_has_spent")
        for (name,) in db.execute(
            "select study from sources where info like ? order by study", (BUY_GRACE_INFO + "%",)
        ):
            if (not study or study == name) and special.button(
                "Сравнение TP 5% и 6% за два года", key=f"compare_{name}"
            ):
                st.query_params["comparison"] = name
                st.rerun()
    hourly_links(g, db, units)
    size = left.selectbox("Строк на странице", (50, 100, 250), key="gallery_size")
    has_tp = middle.checkbox("Только с помесячными сигналами TP", key="gallery_has_signals")
    filters = dict(
        study=study,
        period=period,
        price_order=order,
        has_signals="yes" if has_tp else "",
        has_spent_events="yes" if with_events else "",
    )
    sort, descending = st.session_state.get("gallery_sort_order", ("worst", True))
    selection = (
        g.directory.name,
        search,
        study,
        period,
        order,
        has_tp,
        with_events,
        sort,
        descending,
        size,
        units,
    )
    if st.session_state.get("gallery_filters") != selection:
        st.session_state["gallery_filters"] = selection
        st.session_state["gallery_pageno"] = 1
    n = st.session_state.get("gallery_pageno", 1)
    total, page = g.page(
        db, search, filters, sort, (n - 1) * size, size, descending=descending, units=units
    )
    if not total:
        if search:
            matches, _ = g.page(db, search, {}, "id", limit=1)
            if matches:
                st.info("Фильтры скрывают найденные конфигурации.")
                st.button("Показать все совпадения", on_click=_show_all_matches)
            else:
                st.info("В опубликованных результатах нет конфигураций с таким названием.")
        elif has_tp:
            st.info(
                "Для этой выборки нет записей с помесячным журналом TP. "
                "Снимите фильтр «Только с помесячными сигналами TP»."
            )
        else:
            st.info("По выбранным условиям результатов нет.")
        return
    right.number_input(
        "Страница", min_value=1, max_value=(total + size - 1) // size, step=1, key="gallery_pageno"
    )
    matched, best = g.summary(db, search, filters, units)
    for col, (label, value) in zip(
        st.columns(3),
        (
            ("Результатов", f"{total:,}".replace(",", " ")),
            ("Сравнений OHLC и OLHC", f"{matched:,}".replace(",", " ")),
            ("Максимум по худшему реализованному PnL", number(best, units, 3)),
        ),
        strict=True,
    ):
        col.metric(label, value, border=True)
    display = []
    for r in page:
        signal = g.blob(db, r["tp"]) if r["tp"] is not None else None
        comparison = g.comparisons[r["uid"]]
        worst = comparison.value("worst", units)
        dd = comparison.value("drawdown", units)
        display.append(
            dict(
                uid=r["uid"],
                id=_configuration_label(r["study"], r["cid"]),
                rp=r["rp_usdt"] if units == "usdt" else r["rp"],
                worst=float(worst) if worst is not None else None,
                drawdown=float(dd) if dd is not None else None,
                holding=float(comparison.holding_days)
                if comparison.holding_days is not None
                else None,
                sampled=comparison.sampled,
                pnl=r["pnl_usdt"] if units == "usdt" else r["pnl"],
                months=signal["months"] if signal else None,
                venue_tp=spark([sum(v) for v in zip(*signal["venues"].values(), strict=True)])
                if signal
                else None,
                global_tp=spark(signal["global_tp"]) if signal else None,
                study=_study_label(r["study"]),
                scenario=r["scenario"],
                period=r["period"],
                order=ORDERS.get(r["price_order"], r["price_order"]),
                pairs=r["pairs"],
            )
        )
    st.caption(
        "Среднемесячный реализованный PnL — сумма прибылей и убытков закрытых позиций "
        "после комиссий, делённая на число месяцев. Худший — меньшее из двух значений "
        "по порядкам цен. Общий PnL учитывает и открытые позиции. Каждая конфигурация в своём "
        "прогоне и сценарии учитывается один раз, даже при фильтре по порядку цен. "
        "Клик по строке открывает карточку в новой вкладке. "
        "Заголовок сортирует всю выборку, TP — по сумме."
    )
    st.caption(HOLDING_NOTE)
    if any(row["tp"] is None for row in page):
        st.caption(
            "В колонках TP прочерк означает, что в архиве нет помесячного журнала сигналов. "
            "Ноль означает, что журнал есть и за период сигналов не было."
        )
    view = hashlib.sha256(
        repr((selection, n, st.session_state.get("gallery_visit", 0))).encode()
    ).hexdigest()
    columns = (
        COLUMNS
        if units == "pct"
        else {
            **COLUMNS,
            "rp": "Среднемесячный реализованный PnL, USDT",
            "worst": "Худший среднемесячный реализованный PnL, USDT",
            "pnl": "Общий PnL, USDT",
            "drawdown": "Максимальная просадка, USDT",
        }
    )
    event = gallery_table(
        columns=[dict(key=k, label=v) for k, v in columns.items()],
        units=units,
        high=plots.HIGH,
        low=plots.LOW,
        rows=display,
        sort=sort,
        descending=descending,
        view=view,
        key="gallery_table",
        default=None,
    )
    if (
        isinstance(event, dict)
        and event.get("view") == view
        and event.get("nonce")
        and event["nonce"] != st.session_state.get("gallery_last_click")
    ):
        st.session_state["gallery_last_click"] = event["nonce"]
        field = event.get("field")
        if event.get("action") == "sort" and field in COLUMNS:
            numeric = field in {"rp", "worst", "drawdown", "pnl", "venue_tp", "global_tp", "pairs"}
            st.session_state["gallery_sort_order"] = (
                field,
                not descending if field == sort else numeric,
            )
            st.rerun()
    st.caption(f"Строки {(n - 1) * size + 1}–{min(n * size, total)} из {total:,}".replace(",", " "))


def chart(
    points: list[Row],
    metrics: dict[str, str],
    title: str,
    axis: str,
    *,
    bars_only: bool = False,
    observed_dates: bool = False,
    scale_key: str | None = None,
    minute: bool = False,
) -> None:
    keys = {k: v for k, v in metrics.items() if any(p.get(k) is not None for p in points)}
    if not keys:
        return
    dates = [pd.Timestamp(p["ms"], unit="ms", tz="UTC") for p in points]
    segments = [0]
    for before, after in pairwise(dates):
        elapsed = 12 * (after.year - before.year) + after.month - before.month
        segments.append(segments[-1] + int(not observed_dates and elapsed > 1))
    st.subheader(title)
    known = [(i, p[k]) for i, p in enumerate(points) for k in keys if p.get(k) is not None]
    sparse = len(keys) == 1 and (len(known) == 1 or len(known) < len(points))
    plot = plots.figure(
        height=200 if len(known) == 1 else 342,
        x_title="Дата наблюдения UTC" if observed_dates else "Месяц UTC",
        y_title=axis,
    )
    if not observed_dates:
        plot.update_xaxes(tickformat="%Y-%m", tickangle=-35, tickformatstops=None)
    if minute:
        start, end = points[0]["ms"], points[-1]["ms"] + MINUTE
        plots.minute_axis(plot, start, end)
        if bars_only:
            dates = [t + pd.Timedelta(seconds=30) for t in dates]
    if len(known) == 1:
        index, amount = known[0]
        stamp = dates[index].strftime("%Y-%m-%d %H:%M" if observed_dates else "%Y-%m")
        value = f"{float(amount):,.15g}".replace(",", " ").replace(".", ",")
        st.markdown(f"**{value} {axis}**　·　{stamp} UTC　·　Единственное сохранённое значение")
    # Keep the entire archive window even if only one observed balance remains.
    if sparse and dates[0] < dates[-1]:
        padding = (dates[-1] - dates[0]) / 40
        plot.update_xaxes(range=[dates[0] - padding, dates[-1] + padding])
    date_format = "%Y-%m-%d %H:%M:%S.%f" if observed_dates else "%Y-%m"
    if minute:
        date_format = "%Y-%m-%d %H:%M UTC"
    labels = [d.strftime(date_format) for d in dates]
    for key, label in keys.items():
        values = [point.get(key) for point in points]
        plots.add_series(
            plot,
            dates,
            values,
            name=label,
            color="#18796f" if len(keys) == 1 else None,
            kind="points" if sparse else "bar" if bars_only else "line",
            segments=segments,
            labels=labels,
            showlegend=len(keys) > 1,
        )
    if sparse:
        plot.data[0].marker.size = 16 if len(known) == 1 else 10
    plots.numeric_chart(
        plot, scale_key or f"archive_{next(iter(metrics))}", title, min(float(v) for _, v in known)
    )


def observation_changes(points: list[Row]) -> list[Row]:
    """Difference of successive recorded changes in NAV on the same fixed base."""
    result = []
    previous = None
    for point in points:
        value = point.get("equity_change")
        if previous is not None and value is not None:
            result.append(dict(ms=point["ms"], change=value - previous))
        previous = value
    return result


def balance_charts(
    points: list[Row],
    card: Row,
    peak: Any,
    *,
    observed_dates: bool = False,
    units: str = "pct",
    anchor: str = "balances",
) -> None:
    """Keep missing months as gaps and distinguish a zero balance from missing evidence."""
    missing = []
    for key, title in BALANCE_CHARTS.items():
        if key == "quote_total":
            st.subheader("Балансы", anchor=anchor)
        labels = {key: title.split(" · ", 1)[0]}
        if key == "spent":
            labels = {k: SERIES[k] for k in ("spent", "peak_spent")}
            if not any(p.get("spent") is not None for p in points):
                title = "spent · максимум за месяц"
        months = [p for p in points if any(p.get(k) is not None for k in labels)]
        if not months:
            missing.append(
                "base_cost_free (максимум за месяц)" if key == "base_cost_free_max" else key
            )
            continue
        axis = card.get("balance_axis", "% от пика spent периода")
        if key.startswith("quote_"):
            axis = card.get("quote_axis", axis)
        chart(
            points,
            labels,
            title,
            "USDT" if units == "usdt" else axis,
            bars_only=key == "base_cost_free_max",
            observed_dates=observed_dates,
        )
        if len(months) < len(points):
            if observed_dates:
                st.caption(f"Сохранены значения для {len(months)} из {len(points)} дат наблюдения.")
            else:
                note = f"Сохранены значения за {len(months)} из {len(points)} месяцев."
                if key == "base_cost_used":
                    note += (
                        " В остальные месяцы архив не содержит разбивки монет на свободные "
                        "и зарезервированные под принятые SELL. Пропуски оставлены пустыми."
                    )
                st.caption(note)
        if key == "base_cost_free_max" and all(p[key] == 0 for p in months):
            st.caption(
                "Максимум за каждый месяц с наблюдениями равен "
                + ("0 USDT." if units == "usdt" else "0%.")
            )
    if missing:
        if units == "pct" and peak is not None and not Fraction(peak) and "quote_axis" not in card:
            st.caption(
                "Пик spent для выбранного периода равен нулю. Проценты от него не определены."
            )
        else:
            st.caption(
                "В архиве выбранного прогона и области нет значений для " + ", ".join(missing) + "."
            )


def minute_phase(ms: int, order: str) -> str:
    minute, offset = divmod(ms, 60_000)
    if offset not in (0, 1000, 2000, 3000) or order not in ORDERS:
        raise ValueError("Неверная фаза наблюдения")
    utc = datetime.fromtimestamp(minute * 60, UTC)
    return f"{utc:%Y-%m-%d %H:%M} · {order[offset // 1000].upper()}"


def spent_event_chart(doc: Row, scope: str, units: str, peak: Any) -> None:
    """Read exact changes of deployed principal, including distinct phases of one minute."""
    from scripts.portfolio_funding_tapes import PACKED_UNIT, load_scopes
    from scripts.tp_adaptive_panel import VENUES

    stamp, values, exceptions = load_scopes(doc)[(*VENUES, "total").index(scope)]
    if not len(stamp) or (units == "pct" and not Fraction(peak)):
        return
    base = doc["edges"][0]
    times = pd.to_datetime(base + stamp.astype("int64") * 1000, unit="ms", utc=True)
    days = times.normalize().unique().strftime("%Y-%m-%d").tolist()
    months = list(dict.fromkeys(day[:7] for day in days))
    st.subheader("spent · изменения при исполнении ордеров", anchor="spent-events")
    left, right = st.columns(2)
    month = left.selectbox("Месяц изменений spent (UTC)", months)
    day = right.selectbox(
        "День изменений spent (UTC)", ["Весь месяц", *[d for d in days if d.startswith(month)]]
    )
    start = pd.Timestamp(month if day == "Весь месяц" else day, tz="UTC")
    end = start + (pd.offsets.MonthBegin() if day == "Весь месяц" else pd.Timedelta(days=1))
    factor = Fraction(1, PACKED_UNIT)
    if units == "pct":
        factor *= 100 / Fraction(peak)
    lo, hi = int(times.searchsorted(start)), int(times.searchsorted(end))
    exact, labels = [], []
    for i in range(lo, hi):
        low, high = values[i]
        exact.append(exceptions.get(i, int(low) + (int(high) << 64)) * factor)
        labels.append(minute_phase(base + int(stamp[i]) * 1000, doc["order"]))
    st.caption(
        f"Изменений spent за окно · {len(exact):,}. Показаны все изменения без сглаживания. "
        "Внутри минуты сохранены отдельные фазы исполнения O, H, L и C. "
        "Остаток между исполнениями не меняется."
    )
    axis = "USDT" if units == "usdt" else "% от пика spent периода"
    plot = plots.figure(height=342, x_title="Минута UTC", y_title=axis)
    plots.add_series(
        plot,
        times[lo:hi].tolist(),
        exact,
        name="spent",
        color="#18796f",
        kind="line" if len(exact) > 1 else "points",
        labels=labels,
        showlegend=False,
    )
    plots.numeric_chart(plot, "spent_events", "Изменения spent", float(min(exact)))


def spent_observations(
    points: list[Row],
    observations: Row,
    order: str,
    axis: str,
    bounds: tuple[int, int] | None = None,
) -> None:
    times = dict(observations.get("peaks", []))
    peaks = []
    for p in points:
        at = times.get(p["ms"])
        if at and p.get("peak_spent") is not None:
            peaks.append(
                dict(
                    minute=pd.Timestamp(at // 60000 * 60000, unit="ms", tz="UTC"),
                    utc=minute_phase(at, order),
                    value=float(p["peak_spent"]),
                )
            )
    if not peaks:
        return
    st.subheader("Моменты пиков spent")
    st.caption(
        "Каждая точка показывает первое достижение пика месяца с точностью до минуты и фазы. "
        "При переносе пика с прошлого месяца указано начало месяца."
    )
    plot = plots.figure(height=240, x_title="Минута UTC", y_title=axis)
    plots.add_series(
        plot,
        [p["minute"] for p in peaks],
        [p["value"] for p in peaks],
        name="Пик spent",
        kind="points",
        color=plots.HIGH,
        labels=[p["utc"] for p in peaks],
        showlegend=False,
    )
    if bounds:
        plots.minute_axis(plot, *bounds)
    plots.numeric_chart(plot, "spent_peaks", "Моменты пиков spent", min(p["value"] for p in peaks))


def activity_chart(scopes: dict[str, Row], selection: str) -> None:
    rows = []
    for venue, data in scopes.items():
        if venue == "total" or selection not in ("total", venue):
            continue
        for month, buy, sell in data.get("observations", {}).get("trade_days", []):
            for day in range((buy | sell).bit_length()):
                bit = 1 << day
                if not ((buy | sell) & bit):
                    continue
                date = datetime.fromtimestamp(month // 1000 + day * 86400, UTC)
                rows.append(
                    dict(
                        day=date,
                        venue=venue.upper(),
                        fills="BUY + SELL" if buy & sell & bit else "BUY" if buy & bit else "SELL",
                    )
                )
    if not rows:
        return
    st.subheader("Дни исполнения BUY и SELL")
    st.caption(
        "Каждая отметка — день хотя бы с одним исполнением. "
        "Архив различает сторону сделки. Пустая дата может быть вне истории биржи."
    )
    daily = plots.figure(height=300 if selection == "total" else 180, x_title="День UTC")
    daily.update_layout(hovermode="closest")
    daily.update_yaxes(type="category", categoryorder="category descending", fixedrange=True)
    for label, color in (("BUY", "#18796f"), ("SELL", "#dd7430"), ("BUY + SELL", "#5379c5")):
        observations = [r for r in rows if r["fills"] == label]
        if not observations:
            continue
        daily.add_scatter(
            x=[r["day"] for r in observations],
            y=[r["venue"] for r in observations],
            name=label,
            mode="markers",
            marker=dict(symbol="line-ns", size=16, color=color, line=dict(width=2, color=color)),
            hovertemplate="%{x|%Y-%m-%d} UTC<br>%{y} · %{fullData.name}<extra></extra>",
        )
    plots.draw_chart(daily, key="gallery_fills")


def tp_events(signal: Row, scopes: dict[str, Row], order: str) -> list[Row]:
    """Bind every exit start to its monthly counter. Seconds encode the OHLC phase."""
    events: list[Row] = []
    counts = {"total": signal["global_tp"], **signal["venues"]}
    starts = signal.get("starts_utc")
    episodes = all("exit_episodes" in scopes.get(v, {}) for v in counts)
    if order not in ORDERS or (not episodes and starts is None):
        return events
    months = [datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m") for ms in signal["months"]]
    for venue, expected in counts.items():
        observed: Counter[str] = Counter()
        records = (
            scopes[venue]["exit_episodes"]
            if episodes
            else [{"start_ms": t, "scope": venue} for t in signal["starts_utc"][venue]]
        )
        if starts is not None and [e["start_ms"] for e in records] != starts[venue]:
            raise ValueError("Журнал выходов отличается от времён сигналов TP")
        for event in records:
            start = event["start_ms"]
            minute, offset = divmod(start, 60_000)
            if offset not in (0, 1000, 2000, 3000) or event["scope"] != venue:
                raise ValueError("Неверная биржа или фаза сигнала TP")
            utc = datetime.fromtimestamp(minute * 60, UTC)
            observed[utc.strftime("%Y-%m")] += 1
            events.append(
                dict(
                    minute=utc,
                    time_utc=utc.strftime("%Y-%m-%d %H:%M"),
                    scope="Портфель" if venue == "total" else venue.upper(),
                    phase=order[offset // 1000].upper(),
                    positions=event.get("original"),
                    last_sell=(
                        minute_phase(event["last_fill_ms"], order)
                        if (event.get("last_fill_ms") or 0) > 0
                        else "—"
                    ),
                    pending=event.get("remaining"),
                )
            )
        if observed != Counter(dict(zip(months, expected, strict=True))):
            raise ValueError("Время сигналов TP расходится с помесячными итогами")
    return events


def _tp_bucket(event: Row, minute: bool) -> int:
    step = MINUTE if minute else DAY
    ms = int(event["minute"].timestamp()) * 1000
    return ms - ms % step


def daily_tp_points(
    events: list[Row], dates: list[int], scope: str, *, minute: bool = False
) -> list[Row]:
    """Use the actual UTC scope calendar, with a separate bin for portfolio signals."""
    global_counts: Counter[int] = Counter()
    venue_counts: Counter[int] = Counter()
    for event in events:
        day = _tp_bucket(event, minute)
        if event["scope"] == "Портфель":
            global_counts[day] += 1
        elif scope == "total" or event["scope"] == scope.upper():
            venue_counts[day] += 1
    return [dict(ms=t, global_tp=global_counts[t], venue_tp=venue_counts[t]) for t in dates]


def daily_tp_charts(
    events: list[Row], dates: list[int], scope: str, *, minute: bool = False
) -> None:
    points = daily_tp_points(events, dates, scope, minute=minute)
    name = "все биржи" if scope == "total" else scope.upper()
    total = sum(p["global_tp"] for p in points)
    venues = sum(p["venue_tp"] for p in points)
    resolution = "по минутам" if minute else "по дням"
    selected = "выбранное окно" if minute else "показанные дни"
    st.subheader(f"Сигналы TP {resolution} UTC")
    st.caption(
        f"Глобальных сигналов за {selected} · {total}. Биржевых ({name}) · {venues}. "
        "Каждый сигнал учитывается один раз в момент начала выхода. "
        "Замена заявки и последующие SELL счётчики не увеличивают."
    )
    for key, label in (("global_tp", "Глобальный TP"), ("venue_tp", f"Биржевой TP · {name}")):
        chart(
            points,
            {key: label},
            f"{label} {resolution}",
            "Сигналов",
            bars_only=True,
            observed_dates=True,
            scale_key=f"daily_{key}",
            minute=minute,
        )


def daily_venue_signals(
    events: list[Row], dates: list[int], venues: list[str], *, minute: bool = False
) -> None:
    """Keep a separate series per exchange, including intervals with no TP."""
    counts: Counter[tuple[str, int]] = Counter()
    for event in events:
        if event["scope"] == "Портфель":
            continue
        counts[event["scope"], _tp_bucket(event, minute)] += 1
    points = [{"ms": t, **{v: counts[v.upper(), t] for v in venues}} for t in dates]
    chart(
        points,
        {v: v.upper() for v in venues},
        "Биржевые TP по минутам и биржам" if minute else "Биржевые TP по дням и биржам",
        "Сигналов",
        observed_dates=True,
        scale_key="daily_venue_breakdown",
        minute=minute,
    )


def signal_charts(
    signal: Row | None, scopes: dict[str, Row] | None = None, order: str = ""
) -> None:
    if signal is None:
        st.caption(
            "В архиве нет помесячного журнала биржевых и глобальных TP. "
            "По количеству исполненных SELL нельзя определить число сигналов."
        )
        return
    points = [
        dict(
            ms=m,
            global_tp=signal["global_tp"][i],
            **{v: seq[i] for v, seq in signal["venues"].items()},
        )
        for i, m in enumerate(signal["months"])
    ]
    chart(points, {"global_tp": "Портфель"}, "Сигналы глобального TP", "Сигналов", bars_only=True)
    chart(
        points,
        {v: v.upper() for v in signal["venues"]},
        "Сигналы биржевого TP",
        "Сигналов",
        scale_key="monthly_venue_tp",
    )
    if scopes is not None:
        signal_timeline(signal, tp_events(signal, scopes, order), order)


def signal_timeline(
    signal: Row, events: list[Row], order: str, bounds: tuple[int, int] | None = None
) -> None:
    if not events:
        st.caption("Для TP сохранены помесячные счётчики. Отдельных событий для показа нет.")
        return
    st.subheader("Моменты срабатывания TP", anchor="tp-events")
    # Separate signals within a candle by phase. Filtering the timeline must
    # leave the full-period counters intact.
    days = sorted({event["time_utc"][:10] for event in events})
    if len(days) > 1:
        day = st.selectbox("День сигналов TP (UTC)", ["Весь период", *days])
        if day != "Весь период":
            bounds = None
            events = [e for e in events if e["time_utc"].startswith(day)]
    st.caption(
        f"Сигналов на графике · {len(events)}. Каждая отметка — начало выхода. "
        "Шаг времени — 1 минута UTC. "
        "O, H, L и C обозначают точки моделирования внутри минуты. "
        "Выделите период мышью или приблизьте колёсиком. Двойной щелчок сбрасывает масштаб."
    )
    times = [e["minute"] for e in events]
    margin = pd.Timedelta(minutes=1)
    domain = [min(times) - margin, max(times) + margin]
    scopes = ["Портфель", *sorted(v.upper() for v in signal["venues"])]
    lane = {name: i for i, name in enumerate(scopes)}
    timeline = plots.figure(height=360, x_title="Минута UTC")
    timeline.update_layout(hovermode="closest", legend_title_text="Точка")
    if bounds:
        plots.minute_axis(timeline, *bounds)
    else:
        timeline.update_xaxes(range=domain)
    timeline.update_yaxes(
        tickmode="array",
        tickvals=list(lane.values()),
        ticktext=scopes,
        range=[len(scopes) - 0.5, -0.5],
        fixedrange=True,
    )
    # Offset phases within the venue row, keeping the real UTC minute on X.
    for index, phase in enumerate(order.upper()):
        starts = [e for e in events if e["phase"] == phase]
        if not starts:
            continue
        timeline.add_trace(
            go.Scattergl(
                x=[e["minute"] for e in starts],
                y=[lane[e["scope"]] + (index - 1.5) * 0.20 for e in starts],
                name=phase,
                mode="markers",
                marker=dict(size=5),
                customdata=[
                    [
                        e["scope"],
                        e["positions"] if e["positions"] is not None else "—",
                        e["last_sell"],
                        e["pending"] if e["pending"] is not None else "—",
                    ]
                    for e in starts
                ],
                hovertemplate=(
                    "%{x|%Y-%m-%d %H:%M} UTC · %{fullData.name}<br>%{customdata[0]}"
                    "<br>Позиций · %{customdata[1]}<br>Последний SELL · %{customdata[2]}"
                    "<br>Осталось на конец · %{customdata[3]}<extra></extra>"
                ),
            )
        )
    plots.draw_chart(timeline, key="gallery_tp_events")


def rules(card: Row) -> None:
    p = card["parameters"]
    with st.expander("Стратегия и правила"):
        r = p.get("portfolio_selection_v1") or {}
        mr = p.get("mr_v1") or {}
        review = mr.get(
            "review_minutes", 1440 if mr.get("venue_half") else p.get("selection_review_minutes")
        )
        review_time = "В 00:00 UTC" if review == 1440 else "Каждый час"
        open_close_only = mr.get("open_close_only")
        sell_oc = open_close_only or mr.get("sell_open_close_only")
        score = mr.get("score", r.get("score", ""))
        abn = score in ("abn10", "abn_eqb")
        weight = r.get("weight", "")
        adaptive = {"raw": "E × P", "sqrt": "√(E × P)"}.get(weight)
        # The stored config includes the original fixed percentages even
        # where MR replaces them with per-cycle or per-venue calculations.
        overrides = {}
        if adaptive:
            overrides["step_pct"] = f"Шаг BUY 1–10% · вес {adaptive}"
        spacing = mr.get("spacing", "fixed")
        if mr.get("listings") and spacing != "eqb30":
            spacing = "wide"
        depth = r.get("research_depth_v1")
        if depth:
            # The depth build freezes the BUY interval, even though the
            # template still contains the control's narrow spacing and 60%.
            spacing = "fixed"
            cap, listing_weight = depth["cap"], depth["listing_weight"]
            limits = f"{cap}%" if listing_weight < 0 else f"10–{cap}%"
            overrides["buy_floor_pct"] = f"Глубина BUY {limits}"
        elif "grid_depth_pct" in p and "buy_floor_pct" not in p:
            overrides["buy_floor_pct"] = f"Глубина BUY {float(Fraction(p['grid_depth_pct'])):g}%"
        listing_max = None
        comparison = mr.get("listing_study_v1")
        split = (comparison or {}).get("split_v1")
        if comparison:
            from scripts.mr_listing_study import policy_steps

            listing_steps = policy_steps(comparison)
            limit = listing_steps[-1]
            spacing = "fixed" if limit == 3 else "percentile"
            source = "USDT" if comparison["source"] == "usdt" else "всем котировкам"
            overrides["step_pct"] = (
                "Шаг BUY 3%"
                if limit == 3
                else f"Шаг BUY {listing_steps.start}–{limit}% по листингам · {source}"
            )
            score += {
                "base": "",
                "sqrt_usdt": " × √U",
                "sqrt_eqb": " × √Q",
                "usdt": " × U",
                "eqb": " × Q",
            }[comparison["rating"]]
        elif spacing == "ranked":
            overrides["step_pct"] = f"Шаг BUY 3–{mr['max_step_pct']}% по рейтингу и числу листингов"
        elif spacing.startswith(("single", "ramp")):
            from scripts.mr_windows import BROADER_STEPS

            steps = BROADER_STEPS[spacing]
            if spacing.startswith("single"):
                overrides["step_pct"] = f"Шаг BUY {steps[0]}% при одной паре, иначе 3%"
            else:
                ladder = " → ".join(f"{step}%" for step in steps)
                overrides["step_pct"] = f"Шаг BUY по числу пар от одной и выше · {ladder}"
        elif spacing in ("narrow7", "medium", "narrow9", "narrow10"):
            from scripts.mr_windows import STEPS

            listing_max = max(STEPS[spacing])
            overrides["step_pct"] = f"Шаг BUY 3–{listing_max}% по числу пар"
        elif spacing != "fixed":
            overrides["step_pct"] = (
                "Шаг BUY "
                + {
                    "eqb30": "10–30% по числу пар",
                    "wide": "10–50% по числу пар",
                    "narrow": "4% при одной паре, иначе 3%",
                    "narrow5": "5% при одной паре, 4% при двух, далее 3%",
                    "narrow6": "6% при одной паре, 5% при двух, 4% при трёх, далее 3%",
                    "wick": "4% при частых проколах, иначе 3%",
                    "narrow_wick": "4% при одной паре или частых проколах, иначе 3%",
                    "medium_wick": "8% при частых проколах, иначе 3–8% по числу пар",
                }[spacing]
            )
        if floor := mr.get("density_floor_pct"):
            overrides["step_pct"] += f", при частых проколах за сутки минимум {floor}%"
        if split:
            overrides["tp_pct"] = "Шаг SELL 3–9% по листингам"
        elif mr.get("local_tp", "fixed") != "fixed":
            formula = {
                "half": "A × (1 + s/2)",
                "step": "A × (1 + s)",
                "double": "A × (1 + 2s)",
                "recover": "A / (1 − s)",
            }[mr["local_tp"]]
            overrides["tp_pct"] = f"TP монеты = {formula}"
        if mr.get("venue_mean"):
            overrides["exchange_tp_pct"] = "Биржевой TP по среднему шагу работающих сеток"
        parts = []
        for key, label in RULES.items():
            if key in overrides:
                parts.append(overrides[key])
            elif key == "tp_pct" and mr.get("lift_open_grid"):
                parts.append(f"Базовый TP монеты {float(Fraction(p[key])):g}%")
            elif p.get(key) is not None:
                parts.append(f"{label} {float(Fraction(p[key])):g}%")
        if parts:
            st.write(" · ".join(parts))
        if depth:
            if listing_weight < 0:
                st.write("Шаг и глубина BUY одинаковы для всех допущенных пар.")
            else:
                influence = (
                    "Чем выше место в отобранном топе, тем глубже сетка."
                    if listing_weight == 0
                    else "Чем больше листингов, тем глубже сетка."
                    if listing_weight == 100
                    else "Чем выше место в топе и больше листингов, тем глубже сетка."
                )
                st.write(
                    f"{influence} Вес листингов {listing_weight}%, места в топе "
                    f"{100 - listing_weight}%. Глубину определяем при построении сетки "
                    "с градацией 10 п. п. Шаг BUY остаётся 3%."
                )
                if listing_weight:
                    st.write(
                        "Для глубины учитываем от 1 до 7 рынков актива к USDT с наблюдениями "
                        f"за предыдущие {p.get('listing_days_v1', 30)} суток."
                    )
        if spacing in ("wide", "eqb30") or score == "abn_eqb":
            subject = "шаг BUY" if spacing in ("wide", "eqb30") else "шаг оценки ABN"
            maximum = 30 if spacing == "eqb30" else 50
            pairs = (
                "пар актива к USDT"
                if ("listing_days_v1" in p or p.get("usdt_listings_v1"))
                and not p.get("all_quote_listings_v1")
                else "пар актива"
            )
            st.write(
                f"P — число {pairs} на всех биржах с наблюдениями "
                f"за предыдущие {p.get('listing_days_v1', 30)} суток. "
                f"При P = 1 {subject} равен {maximum}%. "
                "Каждая следующая пара снижает его на 5 п. п. "
                f"При P ≥ {5 if maximum == 30 else 9} шаг равен 10%."
            )
        if comparison:
            if spacing == "percentile":
                st.write(
                    "U — число рынков актива к USDT, Q — по всем котировкам с учётом обеих "
                    "сторон пары за последние 30 суток. Торгуем только к USDT."
                )
                basis = "U" if comparison["source"] == "usdt" else "Q"
                if relative := comparison.get("top_rank_v1"):
                    from scripts.mr_listing_study import TOP_EXPONENT

                    kind = relative["curve"]
                    if kind == "log":
                        formula = "50 − 47 × ln(Q / Qmin) / ln(Qmax / Qmin)."
                    else:
                        if kind in TOP_EXPONENT:
                            power = TOP_EXPONENT[kind]
                            term = "x" if power == 1 else f"x^{power}"
                            rule = f"3 + 47 × {term}"
                        else:
                            rule = {
                                "rank3clip4": "max(4, 3 + 47 × x^3)",
                                "rank3min4": "4 + 46 × x^3",
                                "rank4min4": "4 + 46 × x^4",
                                "rank34min4": "4 + 23 × x^3 × (1 + x)",
                                "density4": "1 / ((1 − x) / 4 + x / 50)",
                            }[kind]
                        formula = (
                            f"{rule}. Среди активов с другим числом листингов "
                            "x — доля тех, у кого листингов больше."
                        )
                    st.write(
                        f"Шаг BUY в процентах = {formula} "
                        "Каждый час сравниваем число листингов внутри топа после резервирования "
                        "мест для бирж. При одинаковом числе листингов шаг BUY одинаковый. "
                        "Округляем до целого, половину вверх. "
                        "При минимальном Q в топе шаг BUY всегда 50%, в том числе при Q = 1 "
                        "или если все Q равны. Шаг SELL рассчитываем отдельно. "
                        "Применяем при создании и подтягивании пустой сетки. "
                        "В открытой позиции шаг сохраняется до её закрытия."
                    )
                elif curve := comparison.get("path_power_v1"):
                    st.write(
                        f"Шаг BUY в процентах = 3 + округление({curve['max_pct'] - 3} / "
                        f"Q^{curve['exponent']}). Половину округляем вверх. "
                        "При одном листинге действует максимальный шаг."
                    )
                else:
                    st.write(
                        f"Шаг BUY зависит от места актива по {basis} до отбора топа. "
                        "При одинаковом числе листингов шаг одинаковый. "
                        + (
                            f"Новый листинг сужает шаг максимум на {listing_steps.step} п. п."
                            if comparison["smooth"]
                            else "Скорость сужения шага не ограничена."
                        )
                    )
                if listing_steps.step > 1:
                    st.write(
                        "Доступные шаги BUY — " + ", ".join(f"{x}%" for x in listing_steps) + "."
                    )
            else:
                st.write("В контроле шаг BUY и рейтинг не зависят от числа листингов.")
        elif p.get("all_quote_listings_v1"):
            st.write(
                "Для шага BUY считаем рынки актива с любой котировкой за последние 30 суток. "
                "Учитываем обе стороны пары. Торгуем только к USDT."
            )
        elif "listing_days_v1" in p and not depth:
            st.write(
                "Для шага BUY учитываем пары к USDT хотя бы с одной закрытой минутной свечой "
                f"за предыдущие {p['listing_days_v1']} суток. "
                "При остановке торгов сразу исключаем пару из подсчёта."
            )
        elif spacing in ("narrow", "narrow5", "narrow6") or spacing.startswith(("single", "ramp")):
            st.write("Считаем пары актива на всех биржах с наблюдениями за предыдущие 30 суток.")
        if spacing.startswith("ramp"):
            st.write("Каждая дополнительная пара снижает шаг на 5 п. п. до минимума 3%.")
        if listing_max or spacing == "medium_wick":
            st.write(
                f"При одной паре за предыдущие 30 суток шаг равен {listing_max or 8}%. "
                "Каждая следующая пара снижает его на 1 п. п. до 3%."
            )
        if spacing != "fixed" and not (comparison or {}).get("top_rank_v1"):
            st.write("Шаг BUY определяем при построении сетки и сохраняем до конца цикла пары.")
        if spacing == "ranked":
            if mr.get("venue_half"):
                st.write("Для шага BUY берём место пары в отобранной половине своей биржи.")
            st.write(
                "Вес места в топе и числа листингов одинаков. Чем ниже место и меньше рынков "
                "к USDT, тем шире шаг. Округляем один раз до целого процента."
            )
        if mr.get("wick_signal") in ("down", "either", "up"):
            direction = {"down": "вниз", "up": "вверх", "either": "вниз или вверх"}[
                mr["wick_signal"]
            ]
            st.write(
                f"{review_time} проверяем проколы {direction} за {mr.get('wick_days', 30)} суток. "
                "Считаем минутные выходы дальше 3% от открытия с возвратом к границе "
                "или за неё на закрытии. В одном направлении нужно минимум два возврата "
                "и больше половины всех выходов."
            )
            if mr.get("wick_rank"):
                ranking = "ABN" if abn else "protected"
                st.write(f"При частых проколах делим оценку {ranking} пополам.")
                if mr.get("rank_guard") in ("upper", "either"):
                    side = "верхних" if mr["rank_guard"] == "upper" else "верхних или 5 нижних"
                    st.write(
                        f"Тот же штраф действует при 5 {side} тенях за 60 суток. "
                        "Тень длиннее 10% от края тела, тело до 1% от открытия. "
                        "При совпадении сигналов штраф применяется один раз."
                    )
                if mr.get("rank_guard") == "decline":
                    st.write(
                        "Если за 7 суток последнее закрытие 15 минут ниже первого, "
                        "умножаем балл на 1 − DD30. DD30 выражена долей."
                    )
        if not abn and "sigma_days" in mr:
            st.write(
                f"Для волатильности берём {mr['sigma_days']} суток. "
                "Тренд считаем за 7 суток, просадку за 30."
            )
        if split:
            st.write(
                "Чем больше листингов, тем уже шаг BUY и шире шаг SELL. "
                "После первого BUY оба шага сохраняются до закрытия позиции. "
                "Первый SELL ставим на один шаг "
                "выше средней цены покупки, остальные — на шаг выше предыдущего. "
                "Цены округляем вверх до допустимого тика."
            )
            st.write(
                "После каждого BUY пересчитываем всю сетку SELL на имеющиеся монеты. "
                "Если объёма для отдельной заявки не хватает, объединяем уровни. "
                "После продажи части позиции остальные заявки сохраняются."
            )
            av = split["av_tenths"]
            if av == -1:
                st.write("Каждый BUY имеет минимальный допустимый размер по своей цене.")
            else:
                change = (
                    "Целевая сумма каждого BUY равна сумме первого минимального BUY."
                    if av == 0
                    else f"При av = 0,{av} сумма следующего BUY растёт на av × шаг BUY. "
                    f"Например, при шаге 10% рост составляет {av}% за уровень."
                )
                st.write(f"{change} Количество округляем вверх с учётом шага и минимума биржи.")
        elif "tp_pct" in overrides:
            st.write(
                "A — средняя цена покупки продаваемой позиции, s — шаг сетки в долях единицы. "
                "Цену общего SELL по паре округляем вверх до допустимого тика."
            )
        if mr.get("lower_entry"):
            st.write(
                "Первый LIMIT BUY ставим на один шаг ниже опорной цены. "
                "Для исполнения цена должна опуститься строго ниже лимита."
            )
            if mr.get("cap_reentry"):
                st.write(
                    "После полного SELL по биржевому или глобальному TP начальная опорная цена "
                    "новой сетки ограничена ценой продажи. Дальнейший подъём требует подтверждения."
                )
        elif mr:
            st.write("При первом входе модель сразу учитывает покупку минимального лота.")
        if open_close_only:
            st.write(
                "Пересечение лимита BUY или SELL проверяем только на Open и Close минуты. "
                "High и Low участвуют в оценке Equity. На этих точках ордера не исполняются."
            )
        elif mr.get("buy_open_close_only") or sell_oc:
            side = "SELL" if sell_oc else "BUY"
            st.write(
                f"{side} исполняем только на Open и Close минуты. "
                "High и Low участвуют в оценке Equity."
            )
            if mr.get("wick_minimum"):
                st.write(
                    "На нижней тени свечи допускаем один минимальный BUY на пару."
                    if sell_oc
                    else "На верхней тени свечи допускаем один минимальный SELL или меньший "
                    "остаток заявки, включая биржевой и глобальный TP."
                )
        elif mr.get("wick_minimum"):
            st.write(
                "На нижней тени свечи исполняем один минимальный BUY на пару, "
                "на верхней — один минимальный SELL или меньший остаток заявки. "
                "Ограничение действует и при биржевом и глобальном TP. "
                "Если цена открытия или закрытия пересекла лимит, ограничение не действует."
            )
        if mr and not mr.get("wick_minimum"):
            st.write(
                "В симуляции каждую действующую заявку BUY и SELL исполняем полностью "
                "при строгом пересечении лимита в разрешённой точке свечи."
                if mr.get("buy_open_close_only") or sell_oc
                else "В симуляции при строгом пересечении лимита исполняем весь объём заявки, "
                "включая SELL на верхней тени и все пересечённые уровни BUY на нижней."
            )
        if mr.get("carry_gaps"):
            st.write(
                "При пропуске свечи сохраняем последнюю цену. "
                "Исполнение ордера возможно только при новом наблюдении."
            )
        if trail := mr.get("trail_minutes"):
            gap = (
                "Пропуск минуты не сбрасывает отсчёт."
                if mr.get("carry_gaps")
                else "Пропуск минуты сбрасывает отсчёт."
            )
            st.write(
                "До первой покупки поднимаем сетку, если расчётный первый BUY остаётся выше "
                f"действующего {trail} мин. подряд. {gap} "
                "Если средств на новую сетку не хватает, прежние заявки остаются."
            )
            if mr.get("trail_minimum"):
                st.write("Для подъёма пустой сетки берём минимум цены за время подтверждения.")
            if mr.get("lift_open_grid"):
                sell_rule = (
                    "Цены оставшихся локальных SELL повышаем пропорционально опорной цене. "
                    if split
                    else "Цену локального SELL повышаем в той же пропорции, что и опорную цену. "
                )
                st.write(
                    f"После покупки также ждём {trail} мин. и берём минимум цены за это время. "
                    "При подъёме опорной цены переставляем только оставшиеся BUY. "
                    f"{sell_rule}"
                    "Биржевой и глобальный TP работают по прежним правилам."
                )
                if lifts := p.get("grid_uplifts_v1"):
                    st.write(
                        f"Подъёмов сетки во всём портфеле — {lifts['raised']}, "
                        f"из них с локальным SELL — {lifts['raised_with_sell']}."
                    )
        if adaptive:
            st.write(
                "E — число бирж, P — число пар актива. Вес определяет лимит стоимости сетки. "
                "При открытии выбираем наименьший целый шаг, при котором вся сетка укладывается "
                "в лимит. Шаг сохраняется до конца цикла."
            )
        if p.get("measure_venue_funding_v1"):
            st.write(
                "Стартовый баланс не задан. Для каждой биржи после прогона считаем, сколько "
                "средств требовалось для всех BUY и комиссий с учётом реализованного PnL. "
                "Общая потребность равна сумме отдельных пиков. Переводов между биржами нет. "
                "В рейтинге разделяем подтверждённые проекты с одинаковыми тикерами."
            )
            st.write(
                "Потребность за выбранный период · "
                + " · ".join(
                    f"{venue.upper()} {number(Fraction(value), 'usdt')}"
                    for venue, value in p["required_by_venue"].items()
                )
            )
        elif "venue_funding_v1" in p:
            st.write(
                "В рейтинге различаем проекты по подтверждённым данным на дату расчёта. "
                "В остальных случаях используем тикер."
                if p.get("project_grouping")
                else "В рейтинге считаем одинаковые тикеры одним активом."
            )
            if comparison:
                st.write(
                    "У всех вариантов одного периода одинаковое распределение капитала "
                    "контрольной P12. Спрос заново не рассчитывали."
                )
            elif (
                depth
                or mr.get("spacing") in ("eqb30", "eqb50")
                or p.get("id", "").endswith("-depth-research")
            ):
                st.write(
                    "Начальные суммы на биржах взяты из контрольной конфигурации S00 "
                    "для того же периода и порядка цен. Спрос заново не рассчитывали."
                )
            else:
                st.write(
                    "Половину капитала распределяем поровну, вторую половину — по потребности "
                    "каждой биржи за предыдущие 30 дней. "
                    "Берём большее значение из двух порядков цен. "
                    "При нулевом спросе на всех биржах делим весь капитал поровну."
                    if p["funding_policy"] == "По спросу"
                    else "Начальный капитал распределяем поровну между семью биржами."
                )
            st.write(
                "Средства между биржами не переводим. Для новой сетки на бирже должно "
                "хватать средств на все BUY и их комиссии."
            )
        if variant := p.get("market_rules_policy"):
            st.write(
                "Датированные правила применяем с момента вступления в силу, "
                "разрозненные снимки — с момента наблюдения. До первого подтверждения "
                "действуют исходные допущения."
            )
            st.write(
                {
                    "B1": "B1. Если минимум заявки до обмена токена неизвестен, "
                    "используем исходное значение.",
                    "B2": "B2. Если минимум заявки до обмена токена неизвестен, "
                    "пропускаем новые BUY в старом номинале. Открытые позиции сохраняем.",
                }[variant]
            )
        if p.get("xt_assumed_v1"):
            st.write(
                "Допущение для 443 дополнительных пар XT. На всём периоде используем снимок "
                "от 25 декабря 2026 года. Отдельный минимум количества не указан. "
                "Количество округляем вверх от минимальной суммы до шага биржи."
            )
        if mode := p.get("delisting_mode"):
            st.write(
                {
                    "stop_only": "Торгуем по обычным правилам до остановки торгов по паре.",
                    "block_all": "С объявления о делистинге отменяем BUY и запрещаем покупки.",
                    "block_entries": "С объявления о делистинге запрещаем новые входы по паре. "
                    "Для открытой позиции сохраняем докупки до закрытия или остановки торгов.",
                }[mode]
            )
            if p.get("delisting_exit_v1"):
                st.write(
                    "С объявления сразу выставляем LIMIT SELL на весь доступный объём. "
                    "Пересматриваем цену каждую минуту. Выход по делистингу не считается TP."
                )
            st.write("При остановке торгов отменяем заявки. Непроданный остаток остаётся в spent.")
        if r:
            if abn:
                step = "10%" if score == "abn10" else "10–50% по P на начало суток"
                score = "ABN 10%" if score == "abn10" else "ABN по P"
                st.write(
                    "Оценку ABN обновляем в 00:00 UTC по минутным свечам O → H → L → C "
                    f"за предыдущие 90 полных суток. Шаг измерения на всё окно — {step}. "
                    "Пропуски не заполняем. Нулевая оценка участвует в отборе."
                )
            if mr.get("venue_half"):
                st.write(
                    f"{review_time} на каждой бирже отдельно выбираем лучшие 50% допустимых пар "
                    f"по оценке {score}. Число мест округляем вверх. "
                    "Один актив можно держать на нескольких биржах."
                )
            else:
                if (
                    (spacing in ("wide", "eqb30") or mr.get("sigma_days"))
                    and weight == "fixed"
                    and not depth
                    and not comparison
                ):
                    st.write(
                        f"Топ-{r['top_k']} для открытия BUY. Оценка {score}. "
                        "Шаг BUY меняется по числу пар. Вес fixed означает, что для бюджета "
                        "сетки нет дополнительного множителя E × P."
                    )
                else:
                    st.write(f"Топ-{r['top_k']} для открытия BUY. Оценка {score}, вес {weight}.")
            if split and split["venue_seats"] > 1:
                st.write(
                    f"Резервируем до {split['venue_seats']} мест для каждой биржи. "
                    "Остальные места распределяем по общему рейтингу."
                )
            elif r.get("one_per_venue"):
                st.write(
                    "Резервируем по месту для лучшего подходящего актива каждой биржи. "
                    "Остальные места распределяем по общему рейтингу."
                )
            elif not mr.get("venue_half") and p.get("reprice_sell_on_new_minute_v1"):
                st.write("Распределяем все места по общему рейтингу без резерва для бирж.")
            policy = p.get("rank_exit_v1") or {}
            grace = policy.get("resting_buy", "cancel")
            if p.get("first_buy_only_v1"):
                st.write("Первый BUY требует допуска по рейтингу.")
            elif grace == "ranked":
                st.write(
                    "При вытеснении из топа уже принятая докупка может исполниться ещё в течение "
                    "часа. При отсутствии оценки её снимаем сразу. Новые BUY ждут возврата в топ."
                )
            elif grace == "ranked_or_missing":
                st.write(
                    "После выхода из топа или потери оценки уже принятая докупка может "
                    "исполниться ещё в течение часа. Новые BUY ждут возврата в топ."
                )
            else:
                st.write("При выходе из топа докупку снимаем сразу. Новые BUY ждут возврата в топ.")
            if reduction := policy.get("lower_tp_points"):
                st.write(f"При вытеснении из рейтинга TP позиции снижается на {reduction} п. п.")
        if p.get("selection_bar_minutes") and not abn:
            st.write(f"Интервал свечей для рейтинга — {p['selection_bar_minutes']} мин.")
        if review and not mr.get("venue_half"):
            st.write(f"Интервал пересмотра рейтинга — {review} мин.")
        if p.get("grid_buy_policy_v2") == "skip":
            if p.get("prepost_full_grid_v1"):
                st.write(
                    "Сетку BUY выставляем заранее. При пересечении нескольких уровней "
                    "за одну минуту могут исполниться несколько заявок."
                )
            elif p.get("delay_buy_1m_v1") and not p.get("first_buy_only_v1"):
                st.write(
                    "В этом архивном расчёте после BUY следующую заявку выставляли "
                    "со следующей минуты. Уже пройденные уровни пропускаем."
                )
            elif not p.get("first_buy_only_v1"):
                st.write(
                    "Новый LIMIT BUY может исполниться при следующем строгом пересечении "
                    "после выставления. Уже пройденные уровни пропускаем."
                )
            if not abn:
                st.write(
                    "Для рейтинга берём закрытые непустые интервалы. Пропуски не заполняем."
                    if p.get("observed_bars_v1")
                    else "Для рейтинга берём только полностью покрытые интервалы."
                )
            if not p.get("release_closed_pairs_on_venue_tp_v1"):
                st.write(
                    "Пока биржевой TP ожидает последнюю продажу, новые BUY на этой бирже "
                    "заблокированы."
                )
                if not p.get("reprice_sell_on_scope_tp_v1"):
                    st.write("При переходе к глобальному выходу цена такого SELL сохраняется.")
        if p.get("release_closed_pairs_on_venue_tp_v1"):
            st.write("После биржевого TP пустые и уже закрытые пары могут снова выставить BUY.")
        if p.get("release_closed_pairs_on_global_tp_v1"):
            st.write(
                "Во время глобального выхода закрытые пары могут возобновить покупки по "
                "правилам модели."
            )
        if mr.get("venue_mean"):
            st.write(
                "Для биржевого TP берём среднее арифметическое шагов работающих сеток биржи. "
                "Учитываем и сетки с выставленными BUY без позиции. Вес всех сеток одинаков."
            )
        if mr.get("tp_close_only"):
            st.write("Биржевой и глобальный TP проверяем только на закрытии минуты (Close).")
        elif confirm := mr.get("confirm_minutes"):
            condition = (
                "Пропуск свечи не прерывает отсчёт. Если условие нарушено, начинаем заново."
                if mr.get("carry_gaps")
                else "На каждой ценовой точке нужна свежая цена хотя бы одной активной позиции "
                "соответствующей биржи или портфеля. При пропуске или нарушении условий "
                "начинаем отсчёт заново."
            )
            st.write(
                f"Биржевой и глобальный TP требуют непрерывного подтверждения {confirm} мин. "
                f"Порог фиксируем в начале отсчёта. {condition}"
            )
        elif mr and p.get("equity_tp_v1"):
            st.write("Биржевой и глобальный TP проверяем на каждой точке свечи без задержки.")
        if p.get("equity_tp_v1"):
            st.write(
                "Для биржевого и глобального TP измеряем рост Equity от "
                "предыдущей точки отсчёта. Первая точка — начальный капитал. "
                "Биржевой сигнал обновляет точку своей биржи, глобальный — портфеля "
                "и каждой биржи. Суммы в ожидающих SELL влияют на Equity до исполнения."
            )
        elif p.get("independent_minute_tp_cycles_v1"):
            st.write(
                "Новый цикл TP начинается сразу после сигнала. До исполнения SELL стоимость "
                "покупок остаётся в spent. Следующий биржевой TP пропускает эти позиции. "
                "В глобальный TP входят и позиции, ожидающие продажи по биржевому TP. "
                "Остатки прежнего глобального выхода в новую цель не входят."
            )
        if p.get("global_exit_net_check_v1"):
            st.write(
                "Дополнительное условие глобального TP. Суммарная оценка продаж по свежим "
                "ценам должна покрывать стоимость покупок этой группы и обе комиссии. "
                "Прошлая прибыль не учитывается. Пока условие не выполнено, продолжают "
                "действовать обычные BUY, индивидуальные и биржевые TP. Фактический результат "
                "зависит от цен исполнения SELL."
            )
        if p.get("hourly_pending_sell_reprice_v1"):
            st.write(
                "Остаточные SELL при общем выходе переоцениваются раз в час по "
                "следующей наблюдаемой цене."
            )
        if interval := p.get("pending_sell_reprice_minutes_v1"):
            st.write(
                f"После общего TP проверяем оставшийся SELL через каждые {interval} мин. "
                "При появлении цены сначала проверяем исполнение действующего лимита. "
                "При изменении допустимой цены перевыставляем оставшуюся заявку."
            )
        if p.get("reprice_sell_on_new_minute_v1"):
            if p.get("tp_freshness_v1") in ("last_known", "last_known_capped"):
                st.write(
                    "Для биржевого и глобального TP используем текущую цену. Если её нет, "
                    "для оценки и постановки LIMIT SELL берём последнюю известную цену "
                    "того же актива в том же номинале. Во время остановки торгов заявки "
                    "не выставляем. Без нового наблюдения цены SELL не исполняется."
                )
                if p.get("tp_freshness_v1") == "last_known_capped":
                    st.write(
                        "В обоих TP исключаем только нереализованную прибыль непродаваемых "
                        "остатков после комиссий. Убыток учитываем. Количество, себестоимость "
                        "и spent сохраняются до фактической продажи."
                    )
            elif p.get("tp_freshness_v1") == "portfolio":
                st.write(
                    "Биржевой TP требует текущих цен всех позиций нового выхода. "
                    "При проверке глобального TP у позиции без текущей цены ожидаемая "
                    "выручка равна нулю. Для постановки её SELL ждём новую цену."
                )
            st.write(
                "При TP отменяем BUY на соответствующей бирже или во всём портфеле. "
                "LIMIT SELL учитывает шаг цены и минимальную сумму. Глобальный TP имеет "
                "приоритет. Пока позиция ждёт продажи, покупать эту пару нельзя."
            )
            next_point = "на следующем Open или Close" if sell_oc else "со следующей ценовой точки"
            st.write(
                "На первой доступной цене каждой новой минуты UTC сначала проверяем действующий "
                "SELL. Если он остался открытым, заменяем его только при изменении допустимой "
                f"цены. Новый ордер может исполниться {next_point}, когда цена строго выше лимита."
            )
        if p.get("reprice_on_each_observation_v1"):
            st.write(
                "На каждой новой цене сначала проверяем действующий SELL. Если цена строго выше "
                "лимита, он исполняется. Если заявка осталась и допустимая цена изменилась, "
                "выставляем новый LIMIT по текущей цене с учётом правил пары. "
                "Первое возможное исполнение — на следующей наблюдаемой цене."
            )
        if p.get("keep_accepted_sell_on_scope_tp_v1"):
            st.write(
                "На биржевом и глобальном TP отменяем BUY. Действующий SELL остаётся "
                "на прежней цене. Если заявки нет, выставляем LIMIT по свежей цене."
            )
        if p.get("review_pending_sell_once_after_hour_v1"):
            st.write(
                "Через час после биржевого или глобального TP один раз проверяем оставшийся SELL "
                "на первой свежей цене. Сначала проверяем исполнение старого ордера. "
                "Если допустимая цена изменилась, заменяем SELL. Новый глобальный сигнал "
                "начинает отсчёт заново."
            )
        if p.get("review_pending_sell_once_after_day_v1"):
            st.write(
                "Через сутки после сигнала TP проверяем оставшийся SELL один раз на первой "
                "свежей цене пары. Сначала проверяем исполнение прежнего лимита. Если он "
                "остался открытым и новая допустимая цена отличается, перевыставляем SELL. "
                "Новый глобальный сигнал запускает отсчёт суток заново."
            )
        if cap := p.get("holding_tp_cap_v1"):
            st.write(
                f"После {cap['days']} суток от первой покупки открытой позиции снижаем "
                f"индивидуальный TP до {cap['tp_half'] / 2:g}% выше средней цены покупки. "
                "Докупки сохраняют возраст позиции."
            )
        if p.get("first_buy_only_v1"):
            st.write(
                "Один минимальный BUY до полного SELL по TP. Пока позиция открыта, "
                "нижние уровни сетки BUY не выставляются и средства под них не резервируются. "
                "После продажи снова разрешён вход по рейтингу."
            )
        elif age := p.get("addition_age_v1"):
            pending = (
                "Открытый BUY отменяется."
                if age["resting_buy"] == "cancel"
                else "Действующий BUY может исполниться один раз, пока пара допущена к покупкам."
            )
            st.write(
                f"Через {age['days']} суток от первой покупки прекращаем выставлять докупки. "
                f"{pending} После полного закрытия позиции отсчёт начинается со следующей покупки."
            )
        if limit := p.get("max_additions_v1"):
            st.write(
                f"После первого входа допускаются ещё {limit} исполненных докупки по сетке BUY. "
                "После полного закрытия по TP счёт начинается заново."
            )
        if p.get("reprice_sell_on_scope_tp_v1"):
            st.write(
                "При переходе от биржевого к глобальному выходу SELL перевыставляется "
                "по наблюдаемой цене."
            )
        if wicks := p.get("mr_wicks_v1"):
            local = Fraction(wicks.get("local_profit", wicks["local_pnl"]))
            gain = Fraction(wicks.get("wick_profit", wicks["wick_pnl"]))
            share = number(100 * gain / local) if local else "—"
            st.write(
                f"По всему портфелю на проколах исполнено {wicks['wick_sells']} "
                f"из {wicks['local_sells']} локальных SELL. Их прибыль после обеих комиссий "
                f"составила {number(gain, 'usdt')} ({share} прибыли локальных SELL)."
            )
            if mr.get("wick_minimum") and not sell_oc:
                st.write(
                    "Каждое частичное исполнение учитываем отдельно. "
                    "Себестоимость списываем начиная с первых покупок (FIFO). "
                    "С учётом убыточных исполнений результат на верхней тени для локальных "
                    f"SELL составил {number(Fraction(wicks['wick_pnl']), 'usdt')}."
                )
            st.caption(
                "Прокол учитываем, когда High выше лимита, а открытие и закрытие минуты "
                "не выше лимита. Свеча не показывает объём, доступный для исполнения."
            )
        if card.get("notes"):
            st.write(card["notes"])
        if p:
            if mr:
                st.caption(
                    "В исходных параметрах ниже сохранены и базовые значения. "
                    + (
                        "Для глубины и шага BUY действуют описанные выше правила research_depth_v1."
                        if depth
                        else "Приоритет имеют правила mr_v1, описанные выше."
                    )
                )
            st.json({k: v for k, v in p.items() if k != "delay_buy_1m_v1"}, expanded=False)


def nav(*, has_events: bool = False, has_markets: bool = False) -> None:
    links = [
        "[Результаты](#outcomes)",
        "[Динамика](#dynamics)",
        "[Балансы](#balances)",
        "[Биржи и TP](#execution)",
    ]
    if has_markets:
        links.insert(1, "[Рынки](#markets)")
    if has_events:
        links.insert(3 if has_markets else 2, "[TP по минутам](#tp-events)")
    links.append("[Стратегия и правила](#strategy)")
    st.markdown("　·　".join(links))


def order_summary(
    totals: dict[str, Row],
    units: str,
    scope: str,
    *,
    annual_control: bool = False,
    funding: Row | None = None,
    months: int | None = None,
) -> None:
    title = "Портфель" if scope == "total" else scope.upper()
    st.subheader(f"{title} · сравнение порядков цен", anchor="outcomes")
    money = units == "usdt"
    rows = {
        "Сравнение": [
            "Среднемесячный реализованный PnL"
            if money
            else "Среднемесячный реализованный PnL / пик spent",
            "Максимальная просадка",
            "Среднее удержание",
            "Общий PnL",
            "Покупки BUY",
            "Продажи SELL",
            "Открыто на конец",
        ]
    }
    if funding is not None:
        capital = Fraction(
            funding["initial_capital"] if scope == "total" else funding["venue_funding_v1"][scope]
        )
        months = funding["funding_months"]
        st.markdown(
            f"Распределение «{funding['funding_policy']}» · "
            f"Начальный капитал **{number(capital, 'usdt')}** · {months} мес."
        )
        if previous := funding.get("previous_funding"):
            current = funding["venue_funding_v1"]
            venues = sorted(current) if scope == "total" else [scope]
            st.caption(
                "Начальные суммы в USDT по тикеру → по проекту · "
                + " · ".join(f"{v.upper()} {previous[v]} → {current[v]}" for v in venues)
            )
        rows["Сравнение"].insert(0, "Среднемесячный реализованный PnL / начальный капитал")
        if funding.get("tp_basis"):
            rows["Сравнение"].insert(0, "Среднемесячный прирост Equity / начальный капитал")
    monthly: dict[str, Fraction | None] = {}
    for order, stats in totals.items():
        average = monthly_realized_pnl(stats, months)
        if money:
            monthly[order] = average
        elif average is not None and stats.get("spent_max") is not None:
            monthly[order] = ratio(average, stats["spent_max"])
        else:
            # Some older summaries retain only the monthly percentage.
            saved = stats.get("monthly_rp_pct")
            monthly[order] = Fraction(saved) if saved is not None else None
        values = [number(monthly[order], units, 3)]
        for key in ("max_drawdown", "total_pnl"):
            amount = stats.get(key)
            values.append(number(amount if money else ratio(amount, stats.get("spent_max")), units))
        values.insert(2, holding_label(stats))
        for key in ("buy_count", "sell_count", "open_positions"):
            values.append(
                f"{stats[key]:,}".replace(",", " ") if stats.get(key) is not None else "—"
            )
        if funding is not None:
            # Each wallet stays allocated during gaps in this venue's calendar.
            rate = ratio(average, capital)
            values.insert(0, number(rate, "pct", 3))
            if funding.get("tp_basis"):
                change = stats.get("total_pnl")
                growth = (
                    Fraction(change) / funding["funding_months"] if change is not None else None
                )
                values.insert(0, number(ratio(growth, capital), "pct", 3))
        rows[ORDERS.get(order, order)] = values
    if annual_control:
        for _ in range(3):
            st.markdown(f"**{rows['Сравнение'].pop(0)}**")
            for col, key in zip(st.columns(len(totals)), totals, strict=True):
                name = ORDERS[key]
                col.metric(name.replace(" ", ""), rows[name].pop(0))
    st.dataframe(rows, hide_index=True, width="stretch", height="content")

    result = lesser(monthly.get("ohlc"), monthly.get("olhc"))
    if result is not None:
        basis = " / пик spent" if not money else ""
        st.markdown(
            f"Худший среднемесячный реализованный PnL{basis} **{number(result, units, 3)}**"
        )
    caption = (
        "Строки с начальным капиталом используют стартовую сумму. "
        "Остальные проценты — от пика spent. "
        if funding is not None
        else "Проценты в сводке рассчитаны от пика spent выбранной области за весь период. "
    )
    st.caption(
        "Среднемесячный реализованный PnL — сумма прибылей и убытков закрытых позиций "
        "после комиссий, делённая на число месяцев периода, включая месяцы без сделок. "
        "Общий PnL — изменение Equity с учётом открытых позиций. "
        f"{caption}Просадка — наибольшее падение Equity от предыдущего максимума."
    )
    st.caption(HOLDING_NOTE)


def period_metrics(s: Row, units: str) -> None:
    money = units == "usdt"
    hi = s.get("spent_max")
    amounts = realized_amounts(s)
    net, profit, loss, drawdown, holding, count = st.columns(6)
    for col, label, key in (
        (net, "Реализованный PnL", "realized_pnl"),
        (profit, "RP", "realized_profit"),
        (loss, "RL", "realized_loss"),
    ):
        value = amounts[key]
        col.metric(
            f"{label}, USDT" if money else f"{label} / пик spent",
            number(value if money else ratio(value, hi), units),
        )
    drawdown.metric(
        "Максимальная просадка, USDT" if money else "Максимальная просадка / пик spent",
        number(s.get("max_drawdown") if money else ratio(s.get("max_drawdown"), hi), units),
    )
    trades = (s["buy_count"] + s["sell_count"]) if "buy_count" in s and "sell_count" in s else None
    holding.metric("Среднее удержание", holding_label(s))
    count.metric(
        "Сделок BUY и SELL", f"{trades:,}".replace(",", " ") if trades is not None else "—"
    )
    st.caption(
        "RP (Realised Profit) — сумма прибыльных закрытий. "
        "RL (Realised Loss) — сумма убытков по модулю. "
        "Реализованный PnL = RP − RL. Все три показателя учитывают комиссии BUY и SELL."
    )


def venue_table(venues: dict[str, Row], units: str, activity: Row | None = None) -> None:
    if not venues:
        return
    rows = []
    for venue, s in sorted(venues.items()):
        realized_pnl = realized_amounts(s)["realized_pnl"]
        value = realized_pnl if units == "usdt" else ratio(realized_pnl, s.get("spent_max"))
        item = {
            "Биржа": venue.upper(),
            "BUY": s.get("buy_count"),
            "SELL": s.get("sell_count"),
            "Открыто на конец": s.get("open_positions"),
            "Среднее удержание": holding_label(s),
            "Реализованный PnL, USDT"
            if units == "usdt"
            else "Реализованный PnL / пик spent биржи, %": float(value)
            if value is not None
            else None,
        }
        if activity and venue in activity:
            info = activity[venue]
            item["Дни со сделкой / с данными"] = f"{info['active_days']} / {info['available_days']}"
            if "sell_days" in info:
                item["Дни с SELL / с данными"] = f"{info['sell_days']} / {info['available_days']}"
            item["Месяцы со сделкой / с данными"] = f"{info['months']} / {info['available_months']}"
            if info.get("holding") is not None:
                item["Среднее удержание"] = holding_label({"holding_days": info["holding"]})
        rows.append(item)
    st.dataframe(rows, hide_index=True, width="stretch", height="content")
    st.caption("BUY и SELL — исполнения за период. Сигналы TP учитываются отдельно.")
    if activity:
        st.caption("День или месяц активен при хотя бы одном BUY или SELL на бирже.")


def venue_activity(g: Gallery, db: Any, record: Row) -> Row | None:
    source = db.execute("select info from sources where study=?", (record["study"],)).fetchone()
    if source and source[0] and source[0].startswith(BUY_GRACE_INFO):
        view = g.blob(db, int(source[0].removeprefix(BUY_GRACE_INFO)))
        for case in view["cases"]:
            values = case["orders"].get(record["price_order"])
            if values and values["record"] == record["uid"]:
                return dict(values["venues"])
    return None


def sell_wait_minutes(wait: Row) -> Fraction | None:
    cost = Fraction(wait["filled_cost"]) + Fraction(wait["open_cost"])
    time = Fraction(wait["filled_cost_ms"]) + Fraction(wait["open_cost_ms"])
    return time / cost / 60_000 if cost else None


def execution_detail(group: Row, scope: str, units: str) -> None:
    money = units == "usdt"
    if wait := group.get("sell_wait"):
        from scripts.tp_minute_report import wait_metrics

        timing = wait_metrics(wait)
        st.markdown("**Ожидание SELL после общего TP**")
        delay, all_positions, tail, count = st.columns(4)
        delay.metric(
            "Среднее до исполнения, мин",
            (
                f"{float(timing['filled_minutes']):,.1f}"
                if timing["filled_minutes"] is not None
                else "—"
            ),
        )
        average = sell_wait_minutes(wait)
        all_positions.metric(
            "С учётом незакрытых, мин", f"{float(average):,.1f}" if average is not None else "—"
        )
        tail.metric(
            "В ожидании на конец, USDT" if money else "В ожидании на конец, % суммы",
            number(wait["open_cost"] if money else timing["open_pct"], units),
        )
        count.metric("Перевыставлений SELL при пересмотре", f"{wait['periodic_replacements']:,}")
        st.caption(
            "Время взвешено по стоимости покупок. Считаем от первого сигнала выхода до продажи, "
            "для незакрытых позиций — до конца периода."
        )
    if "exit_episodes" in group:
        from scripts.tp_fast_metrics import episode_stats

        ep = episode_stats(group["exit_episodes"])
        label = "глобального" if scope == "total" else "биржевого"
        st.markdown(f"**До последнего SELL после {label} TP**")
        done, median, longest, pending = st.columns(4)
        done.metric("Завершённых выходов", ep["completed"])
        median.metric(
            "Медиана, мин",
            f"{float(Fraction(ep['median_minutes'])):g}"
            if ep["median_minutes"] is not None
            else "—",
        )
        longest.metric("Максимум, мин", ep["max_minutes"] if ep["max_minutes"] is not None else "—")
        pending.metric("Ещё шли в конце периода", ep["unfinished"])
        st.caption(
            f"В ту же минуту завершилось {ep['same_minute']}. "
            f"На конец периода продажи ожидали {ep['open_positions']} позиций."
        )
        if group["exit_episodes"]:
            with st.expander("Выходы по отдельным сигналам"):
                rows = []
                for e in group["exit_episodes"]:
                    start, last = e["start_ms"], e["last_fill_ms"]
                    closed = e["original"] > 0 and e["remaining"] == 0
                    rows.append(
                        {
                            "Сигнал UTC": pd.Timestamp(start, unit="ms", tz="UTC").floor("min"),
                            "Исходных позиций": e["original"],
                            "Осталось позиций": e["remaining"],
                            "Минута последнего SELL UTC": pd.Timestamp(
                                last, unit="ms", tz="UTC"
                            ).floor("min")
                            if closed
                            else None,
                            "Минут до завершения": last // 60000 - start // 60000
                            if closed
                            else None,
                        }
                    )
                st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def control_source(db: Any, record: Row, card: Row, scope: str) -> Any:
    """Use the same verified hourly source for the rates and the charts."""
    from scripts import s08_comparison as control
    from scripts.results_accounting import Publication

    cid, order = record["cid"], record["price_order"]
    if cid != control.CONTROL or record["scenario"] != f"matrix/overall/{order}":
        return None
    root = control.public_root()
    if not (root / "current.json").is_file():
        return None
    path, _ = control.card_path(root)
    pub = Publication(path)
    meta = pub.manifest
    source = db.execute("select sha from sources where study=?", (record["study"],)).fetchone()
    if (
        not source
        or not source[0]
        or meta.get("parent_publication_sha256") != source[0]
        or meta.get("leader_id") != cid
        or meta.get("source_count") != record["pairs"]
        or not pub.has_bars("shortlist", "overall", order, cid)
    ):
        return None
    summary = pub.row("shortlist", "overall", order, scope, cid)
    if not card.get("trade_hash") or summary["trade_hash"] != card["trade_hash"]:
        raise ValueError("Часовой график и исходная матрица содержат разные сделки.")
    return pub


def control_hours(db: Any, record: Row, card: Row, scope: str, units: str, pub: Any = None) -> bool:
    from scripts import results_accounting_view as av

    if pub is None:
        pub = control_source(db, record, card, scope)
    if pub is None:
        return False
    cid, order = record["cid"], record["price_order"]
    summary = pub.row("shortlist", "overall", order, scope, cid)
    av.financial_charts(pub, "shortlist", "overall", order, scope, cid, summary, units)
    return True


def complete_monthly_balances(
    points: list[Row], bars: list[Any], units: str, peak: Fraction
) -> None:
    """Close reserves before the following month's first allocation review."""
    from scripts import results_accounting_view as av
    from scripts.results_accounting import METRICS

    scale = Fraction(100) / peak if units == "pct" else Fraction(1)
    months = {}
    for row in points:
        date = datetime.fromtimestamp(row["ms"] / 1000, UTC)
        months[date.year, date.month] = row
    for metric, field, edge in (
        ("quote_total", "quote_total", 4),
        ("quote_used", "quote_used", 4),
        ("quote_free", "quote_free", 4),
        ("base_cost_used", "base_cost_used", 4),
        ("base_cost_free", "base_cost_free_max", 2),
    ):
        i = METRICS.index(metric)
        for bucket in av._monthly_bars([(stamp, *values[i]) for stamp, values in bars]):
            d = datetime.fromtimestamp(bucket[0] / 1000, UTC)
            point = months.get((d.year, d.month))
            if point is not None and (
                point.get(field) is None or field in ("quote_total", "quote_used", "quote_free")
            ):
                value = Fraction(bucket[edge]) * scale
                point[field] = float(value) if units == "pct" else value


def daily_data(
    g: Gallery, db: Any, record: Row, card: Row, scope: str
) -> tuple[Row, list[Any]] | None:
    from scripts.results_daily import read_days

    if not card.get("trade_hash"):
        return None
    source = db.execute("select sha from sources where study=?", (record["study"],)).fetchone()
    if not source or not source[0]:
        return None
    return read_days(
        g.directory.parents[1] / "daily",
        record["uid"],
        source[0],
        card["trade_hash"],
        scope,
        card["scopes"][scope]["stats"],
    )


def _chart_controls(section: Any, events: list[Row] | None) -> tuple[frozenset[str], bool, bool]:
    from scripts.results_balance_chart import EDGES

    controls = section.columns([1, 1, 1, 1, 1.4, 1.45])
    edges = frozenset(
        key
        for i, (key, title) in enumerate(EDGES.items())
        if controls[i].checkbox(title, value=True, key=f"daily_edge_{key}")
    )
    venue = controls[4].checkbox(
        "Биржевой TP", value=True, key="daily_venue_tp", disabled=events is None
    )
    portfolio = controls[5].checkbox(
        "Глобальный TP", value=True, key="daily_global_tp", disabled=events is None
    )
    return edges, venue, portfolio


def daily_charts(
    found: tuple[Row, list[Any]] | None,
    record: Row,
    units: str,
    *,
    funded: bool,
    events: list[Row] | None = None,
    scope: str = "total",
) -> bool:
    from scripts import results_accounting_view as av
    from scripts.results_accounting import DAY
    from scripts.results_balance_chart import balance_chart
    from scripts.results_realised_chart import profit_charts
    from scripts.results_tp_overlay import tp_layers

    if found is None:
        return False
    meta, bars = found
    peak = Fraction(meta["spent_max"])
    if not bars:
        st.info("У выбранной биржи нет наблюдений за этот период.")
        return False
    if units == "pct" and not peak:
        st.info("Пик spent равен нулю. Переключитесь на USDT для просмотра дневных балансов.")
        return False
    lo, hi = meta["start_ms"], meta["end_ms"]
    section = st.container()
    section.subheader("Equity и спотовые балансы по дням")
    section.caption(
        f"{len(bars)} дней UTC · {ORDERS[record['price_order']]} · Сверено с исходным прогоном"
    )
    capital = Fraction(meta["capital"])
    label = "Стартовый баланс" if funded else "Расчётное финансирование"
    section.caption(f"Equity = quote_total + base_cost_total. {label} · {number(capital, 'usdt')}.")
    edges, venue, portfolio = _chart_controls(section, events)
    signals = tp_layers(events or [], [t for t, _ in bars], scope, venue=venue, portfolio=portfolio)
    section.caption(
        "За сутки показаны начало → максимум → минимум → конец. "
        "Порядок точек условный. Точное время дневных экстремумов неизвестно. " + plots.ZOOM_HINT
    )
    if events is None:
        section.caption("В архиве нет точного времени сигналов TP.")
    elif signals:
        kinds = " и ".join(
            text
            for enabled, text in (
                (venue, ":green[биржевые TP]"),
                (portfolio, ":red[глобальные TP]"),
            )
            if enabled
        )
        section.caption(
            f"Вертикальные линии отмечают {kinds}. "
            "При приближении до 7 суток видны отдельные минуты срабатывания."
        )
    if edges:
        overview = balance_chart(bars, capital, peak, units, edges=edges, signals=signals)
        plots.numeric_chart(
            overview,
            "daily_overview",
            "Equity и спотовые балансы по дням",
            container=section,
        )
    else:
        section.info(
            "Выберите хотя бы одно значение за день, чтобы показать графики балансов, "
            "реализованного PnL и spent."
        )
    if meta.get("daily_funding"):
        section.caption(
            "Для quote_total и quote_free учтён кратковременный резерв BUY перед продажей, "
            "пропущенный в архивной сводке. Сделки, реализованный PnL и spent совпадают с архивом."
        )

    def show_profit() -> None:
        if meta.get("daily_profit") is None:
            section.caption("Нет проверенной разбивки прибыльных закрытий по дням.")
            return
        profit_charts(
            [t for t, _ in bars], meta["daily_profit"], peak, units == "usdt", "profit", signals
        )

    av.interval_charts(
        section,
        bars,
        units,
        peak,
        lo,
        hi,
        DAY,
        "day",
        daily_only=True,
        free_layers=meta.get("free_layers"),
        edges=edges,
        signals=signals,
        profit_charts=show_profit,
    )
    return True


@st.fragment
def daily_panel(
    daily: tuple[Row, list[Any]],
    record: Row,
    units: str,
    funded: bool,
    events: list[Row] | None,
    scope: str,
) -> None:
    # Checkbox changes only redraw the daily charts, keeping the rest of the card intact.
    daily_charts(daily, record, units, funded=funded, events=events, scope=scope)


def card_sources(
    db: Any, record: Row, months: int
) -> tuple[MinuteSource | None, MinuteSource | None]:
    """Resolve portfolio minutes and original market executions independently."""
    from scripts import market_overview
    from scripts.minute_series import has_minutes, supplemental_digest

    doc, digest = db.execute(
        "select doc,sha from sources where study=?", (record["study"],)
    ).fetchone()
    if not doc or not digest:
        return None, None
    # Run directories are private. The reader opens the published digest only.
    source = Path(doc).parent, digest, record["cid"], f"{months}-{record['price_order']}"
    if has_minutes(*source):
        return source, source
    extra = supplemental_digest(*source)
    minutes = (source[0], extra, source[2], source[3]) if extra else None
    index = market_overview.directory(source[0], digest) / market_overview.INDEX
    return minutes, source if index.is_file() else minutes


@st.cache_data(max_entries=4, show_spinner=False)
def _asset_window(source: MinuteSource, market: str, lo: int, hi: int, step: int) -> Row:
    from scripts.asset_minutes import history_window

    return history_window(source, market, lo, hi, step)


@st.fragment
def asset_panel(
    source: MinuteSource, scope: str, lo: int, hi: int, peak: Fraction, units: str
) -> None:
    """Select from the published index. Decode only one requested market and UTC window."""
    from scripts.asset_minutes import markets
    from scripts.results_asset_charts import ASSET_KEYS, asset_chart, asset_header
    from scripts.results_minute_charts import visible_window, zoom_chart

    try:
        options = tuple(
            market
            for market in markets(source, scope)
            if scope == "total" or market.partition(":")[0] == scope
        )
    except (OSError, KeyError, ValueError):
        st.error("Не удалось проверить список пар. Графики портфеля и бирж доступны ниже.")
        return
    if not options:
        return
    selected = st.selectbox(
        "Биржа · пара",
        options,
        index=None,
        format_func=lambda m: " · ".join(m.split(":", 1)).upper(),
        placeholder="Выберите пару, чтобы показать её минутные графики",
        key=f"asset_{source[1]}_{source[2]}_{scope}",
    )
    if selected is None or selected not in options:
        return
    order = source[3].split("-")[-1]
    step = visible_window(lo, hi, None)[2]
    try:
        history = _asset_window(source, selected, lo, hi, step)
    except (OSError, ValueError):
        st.error("Не удалось прочитать или проверить историю пары за выбранный интервал.")
        return
    asset_header(history, selected, order, step)

    def show(key: str) -> None:
        def render(a: int, b: int, interval: int) -> go.Figure | None:
            data = (
                history if (a, b) == (lo, hi) else _asset_window(source, selected, a, b, interval)
            )
            chart = asset_chart(data, selected, order, a, b, scope, peak, units, key, interval)
            if chart is None:
                st.caption("В выбранном интервале нет данных по этой паре.")
            return chart

        zoom_chart(key, source, scope, lo, hi, render, market=selected)

    for key in ASSET_KEYS:
        if not peak and units == "pct" and key in ("asset_spent", "asset_pnl"):
            st.caption("Пик spent равен нулю. Денежные показатели пары доступны в USDT.")
            break
        show(key)


@st.fragment
def _markets(source: MinuteSource, scope: str, daily: tuple[Row, list[Any]], units: str) -> None:
    from scripts.market_overview import overview

    st.subheader("Рынки", anchor="markets")
    try:
        rows = overview(source)
        if rows is None:
            meta = daily[0]
            asset_panel(
                source, scope, meta["start_ms"], meta["end_ms"], Fraction(meta["spent_max"]), units
            )
            return
        from scripts.results_markets import panel

        panel(rows, source, scope, daily, units)
    except (ValueError, OSError, KeyError):
        st.error("Не удалось сверить данные рынков. Графики портфеля и бирж доступны ниже.")


@st.fragment
def minute_panel(
    source: MinuteSource,
    daily: tuple[Row, list[Any]],
    record: Row,
    units: str,
    funded: bool,
    events: list[Row] | None,
    scope: str,
    venues: list[str],
    market_source: MinuteSource | None = None,
) -> None:
    from scripts.results_minute_charts import panels

    meta, bars = daily
    start, end = meta["start_ms"], meta["end_ms"]
    peak = Fraction(meta["spent_max"])
    if not bars:
        st.info("У выбранной биржи нет наблюдений за этот период.")
        return
    if not peak and units == "pct":
        st.info("Пик spent равен нулю. Переключитесь на USDT для просмотра балансов.")
    if market_source:
        _markets(market_source, scope, daily, units)
        st.subheader("Динамика", anchor="dynamics")
    else:
        asset_panel(source, scope, start, end, peak, units)
    st.subheader("Equity и спотовые балансы по минутам")
    size = f"{(end - start) // MINUTE:,}".replace(",", " ")
    label = "Стартовый баланс" if funded else "Расчётное финансирование"
    st.caption(
        f"{size} минут UTC · Порядок цен {ORDERS[record['price_order']]} · "
        f"{label} · {number(Fraction(meta['capital']), 'usdt')}."
    )
    edges, venue, portfolio = _chart_controls(st, events)
    st.caption(
        "На каждом графике можно приблизить любой участок прогона до минуты. "
        "В обзоре сохранены начало, максимум, минимум и конец интервала. "
        "Порядок экстремумов балансов внутри интервала условный. " + plots.ZOOM_HINT
    )
    st.caption(
        "Equity = quote_total + base_cost_total. "
        "Накопленная прибыль и реализованный PnL отсчитываются с начала прогона."
    )
    if events is None:
        st.caption("В архиве нет точного времени сигналов TP.")
    panels(source, daily, scope, units, events, venues, edges, venue, portfolio)


def period_months(period: str) -> int | None:
    """The portfolio and all venue cards share the selected calendar."""
    try:
        first, last = map(date.fromisoformat, period.split(" — "))
    except ValueError:
        return None
    return calendar_months(first, last)


def card_page(
    g: Gallery, db: Any, token: str, native: Callable[[str, str, str, str], None] | None
) -> None:
    if st.button("← К сравнению" if st.query_params.get("comparison") else "← Все конфигурации"):
        st.query_params.pop("record", None)
        st.session_state["gallery_visit"] = st.session_state.get("gallery_visit", 0) + 1
        st.rerun()
    record = db.execute("select * from cases where uid=?", (token,)).fetchone()
    if record is None:
        st.error("Карточка отсутствует в опубликованном каталоге.")
        return
    r = dict(record)
    card = g.display_card(db, r)
    signal = g.blob(db, r["tp"]) if r["tp"] is not None else None
    if card.get("native") and native:
        doc, sha = db.execute("select doc,sha from sources where study=?", (r["study"],)).fetchone()
        native(card["native"], r["price_order"], doc, sha)
        signal_charts(signal)
        return
    st.subheader(_configuration_label(r["study"], r["cid"]), anchor="configuration")
    st.caption(
        " · ".join(
            [
                r["period"] + " UTC",
                *([f"{r['pairs']:,} пар".replace(",", " ")] if r["pairs"] else []),
                _study_label(r["study"]),
                r["scenario"],
            ]
        )
    )
    peers = g.matching_orders(db, r)
    scope_col, order_col, units_col = st.columns([2, 2, 1])
    scope = scope_col.selectbox(
        "Результат",
        ["total", *sorted(set(card["scopes"]) - {"total"})],
        format_func=lambda k: "Весь портфель" if k == "total" else k.upper(),
    )
    selected = order_col.selectbox(
        "Порядок цен",
        list(peers),
        index=list(peers).index(r["price_order"]),
        format_func=lambda o: ORDERS.get(o, o),
        key=f"gallery_order_{token}",
    )
    if selected != r["price_order"]:
        st.query_params["record"] = peers[selected]["uid"]
        st.rerun()
    with units_col:
        units = choose_units()
    money = units == "usdt"
    group = card["scopes"][scope]
    s = group["stats"]
    daily = daily_data(g, db, r, card, scope)
    if daily and "signals" in daily[0]:
        observed = daily[0]["signals"]
        if signal is not None and any(
            signal[k] != observed[k] for k in ("months", "global_tp", "venues")
        ):
            raise ValueError("Сигналы TP расходятся с архивом")
        signal = observed
    events = tp_events(signal, card["scopes"], selected) if signal else []
    observations = group.get("observations", {})
    hourly = control_source(db, r, card, scope)
    money_points = display_curve(g, db, group.get("money_curve"), "usdt")
    months = period_months(r["period"])
    if hourly is not None:
        rp_cards.hourly_panel(hourly, "shortlist", "overall", selected, scope, r["cid"])
    else:
        stats = dict(s)
        closes = {}
        if daily:
            meta, bars = daily
            stats.update({k: v for k, v in meta.items() if v is not None})
            if stats.get("committed_max") is None:
                closes = rp_cards.bar_statistics(bars)
        rp_cards.render(
            stats,
            months=months,
            closes=closes,
            monthly=money_points,
        )
    minutes, markets = (
        card_sources(db, r, months) if daily and daily[1] and months else (None, None)
    )
    nav(has_events=bool(events), has_markets=bool(markets))
    totals = {}
    if len(peers) > 1 and r["pairs"] is None:
        st.caption(
            "Количество пар в архиве не указано. Можно переключать порядок цен. "
            "В сводку сравнения этот прогон не входит."
        )
    for order, peer in peers.items():
        if r["pairs"] is None and peer["uid"] != token:
            continue
        other = card if peer["uid"] == token else g.display_card(db, peer)
        totals[order] = other["scopes"].get(scope, {}).get("stats", {})
    params = card["parameters"]
    order_summary(
        totals,
        units,
        scope,
        months=months,
        funding=params if "venue_funding_v1" in params else None,
    )
    hi = s.get("spent_max")
    period_metrics(s, units)
    if observations.get("drawdown_ms"):
        st.caption(
            "Максимальная просадка впервые достигнута "
            + minute_phase(observations["drawdown_ms"], selected)
            + " UTC."
        )
    if not minutes:
        if markets and daily:
            _markets(markets, scope, daily, units)
        st.subheader("Динамика", anchor="dynamics")
    points = money_points if money else display_curve(g, db, group.get("curve"), units)
    equity_frame = group.get("observed_equity_money" if money else "observed_equity")
    daily_signals = bool(
        daily and daily[1] and signal and ("starts_utc" in signal or "exit_episodes" in group)
    )
    if minutes and daily:
        minute_panel(
            minutes,
            daily,
            r,
            units,
            "venue_funding_v1" in params,
            events if daily_signals else None,
            scope,
            list(signal["venues"]) if signal else [],
            market_source=markets,
        )
    elif daily is not None:
        daily_panel(
            daily, r, units, "venue_funding_v1" in params, events if daily_signals else None, scope
        )
        if daily_signals:
            daily_tp_charts(events, [t for t, _ in daily[1]], scope)
    elif hourly is not None:
        control_hours(db, r, card, scope, units, hourly)
    elif not equity_frame and points:
        st.caption("В архиве сохранены только месячные финансовые срезы.")
    if card.get("spent_events"):
        spent_event_chart(g.blob(db, card["spent_events"]), scope, units, hi)
    bounds = (daily[0]["start_ms"], daily[0]["end_ms"]) if minutes and daily else None
    if events and signal:
        signal_timeline(signal, events, selected, bounds)
    if observations:
        spent_observations(
            points, observations, selected, "USDT" if money else "% от пика spent периода", bounds
        )
        if not minutes:
            activity_chart(card["scopes"], scope)
    # Only the older archive lacks daily evidence. Never interpolate its monthly totals.
    if daily is None and (points or equity_frame):
        st.caption(plots.LEGEND)
        st.caption(
            card.get(
                "granularity",
                "Месячные значения на конец месяца UTC. Для spent также показан "
                "внутримесячный пик.",
            )
        )
        chart(
            points,
            {"rp": SERIES["rp"]},
            SERIES["rp"],
            "USDT" if money else "% от пика spent периода",
        )
        equity = display_curve(g, db, equity_frame, units) if equity_frame else points
        chart(
            equity,
            {"equity_change": SERIES["equity_change"]},
            SERIES["equity_change"],
            "USDT" if money else card.get("equity_axis", "% от пика spent периода"),
            observed_dates=bool(equity_frame),
        )
        if points:
            balance_charts(
                points,
                card,
                hi,
                observed_dates=group.get("observed_equity") == group["curve"],
                units=units,
                anchor="monthly-balances" if hourly is not None else "balances",
            )
    elif daily is None and hourly is None:
        st.caption("Для этой области нет финансовых наблюдений в выбранных единицах.")
    st.subheader("Биржи и TP", anchor="execution")
    st.caption(f"Все биржи · {ORDERS.get(selected, selected)}")
    venue_table(
        {k: v["stats"] for k, v in card["scopes"].items() if k != "total"},
        units,
        card.get("activity") or venue_activity(g, db, r),
    )
    if minutes and daily_signals and signal:
        from scripts.results_minute_charts import monthly_signals

        monthly_signals(minutes, signal, events)
    elif daily_signals and daily and signal:
        daily_venue_signals(events, [t for t, _ in daily[1]], list(signal["venues"]))
    else:
        signal_charts(signal)
    if signal and not events and "starts_utc" not in signal and "exit_episodes" not in group:
        st.caption("Для TP сохранены помесячные счётчики. Отдельных событий для показа нет.")
    name = "Портфель" if scope == "total" else scope.upper()
    if group.get("sell_wait") or "exit_episodes" in group:
        st.markdown(f"**Исполнение выходов · {name}**")
    execution_detail(group, scope, units)
    st.subheader("Стратегия", anchor="strategy")
    rules(card)
    st.markdown("[↑ К результатам](#configuration)")


def comparison_page(g: Gallery, db: Any, study: str) -> None:
    if st.button("К общему каталогу"):
        st.query_params.pop("comparison", None)
        st.rerun()
    row = db.execute(
        "select info from sources where study=? and info like ?", (study, BUY_GRACE_INFO + "%")
    ).fetchone()
    if row is None:
        st.info("Сравнение отсутствует в выбранной публикации.")
        return
    view = g.blob(db, int(row[0].removeprefix(BUY_GRACE_INFO)))
    st.title("Индивидуальный TP и отмена докупки")
    st.caption(
        "Ноябрь 2024 — октябрь 2026 UTC · 5 212 пар · почасовой топ-12 · "
        "шаг BUY 4% · глубина 40% · биржевой TP 4% · глобальный TP 2%"
    )
    money = choose_units() == "usdt"
    pnl_label = "Среднемесячный реализованный PnL, USDT" if money else COLUMNS["rp"]
    delta = "Δ реализованного PnL в месяц, USDT" if money else "Δ реализованного PnL, п. п."
    cells = []
    for c in view["cases"]:
        for order, values in c["orders"].items():
            cells.append(
                {
                    "Конфигурация": c["label"],
                    "Порядок цен": ORDERS[order],
                    pnl_label: float(Fraction(values["monthly_rp" if money else "pct"])),
                    delta: float(Fraction(values["delta_monthly_rp" if money else "delta_pct"])),
                    "Удержание, суток": float(Fraction(values["holding"])),
                    "Δ удержания, суток": float(Fraction(values["delta_holding"])),
                    "Бирже-месяцев со сделкой": f"{values['active']} / {values['possible']}",
                    "Минимальная доля торговых дней, %": float(
                        100 * Fraction(values["min_day_share"])
                    ),
                }
            )
    st.dataframe(cells, hide_index=True, width="stretch")
    st.caption(
        "Разницы рассчитаны к TP 5% с отсрочкой до часа при том же порядке цен. "
        "Удержание учитывает все покупки и открытый остаток."
    )
    st.subheader("Эффект каждого правила")
    changes = []
    for effect in view["contrasts"]:
        for order, values in effect["orders"].items():
            change = Fraction(values["rp"]) / 24 if money else Fraction(values["pct"])
            changes.append(
                {
                    "Изменение": effect["label"],
                    "Порядок цен": ORDERS[order],
                    delta: float(change),
                    "Δ удержания, суток": float(Fraction(values["holding"])),
                }
            )
    st.dataframe(changes, hide_index=True, width="stretch")
    st.subheader("Сделки по биржам")
    cases = {c["id"]: c for c in view["cases"]}
    cid = st.selectbox("Конфигурация", list(cases), format_func=lambda k: cases[k]["label"])
    selected = cases[cid]["orders"]
    trades = []
    for order, values in selected.items():
        for v, market in values["venues"].items():
            trades.append(
                {
                    "Биржа": v.upper(),
                    "Порядок цен": ORDERS[order],
                    "BUY": market["buys"],
                    "SELL": market["sells"],
                    "Дней со сделкой": market["active_days"],
                    "Дней с данными": market["available_days"],
                    "Месяцев со сделкой": market["months"],
                    "Месяцев с данными": market["available_months"],
                    "Удержание, суток": float(Fraction(market["holding"]))
                    if market["holding"] is not None
                    else None,
                }
            )
    st.dataframe(trades, hide_index=True, width="stretch")
    for column, order in zip(st.columns(2), ORDERS, strict=True):
        if column.button("Карточка " + ORDERS[order]):
            st.query_params["record"] = selected[order]["record"]
            st.rerun()


def _catalog_revision(pointer: Path) -> bytes:
    """Invalidate cached cards and ranks when the atomic drawdown file changes."""
    edition = pointer.read_bytes()
    try:
        stamp = (pointer.parent.parent / DRAWDOWN_FILE).stat()
    except FileNotFoundError:
        return edition
    return edition + f":{stamp.st_ino}:{stamp.st_mtime_ns}".encode()


@st.fragment(run_every=20)
def _refresh_catalog(pointer: Path, edition: bytes) -> None:
    """No index or charts are read on idle ticks."""
    if _catalog_revision(pointer) != edition:
        st.rerun()


def page(pointer: Path, native: Callable[[str, str, str, str], None] | None = None) -> None:
    edition = _catalog_revision(pointer)
    g = load_gallery(str(pointer), edition)
    with closing(g.connect()) as db:
        key = st.query_params.get("record")
        if key:
            card_page(g, db, key, native)
        elif study := st.query_params.get("comparison"):
            comparison_page(g, db, study)
        else:
            _refresh_catalog(pointer, edition)
            index_page(g, db)
