"""Browse prepared historical cards. A page read never starts a replay."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import altair as alt
import pandas as pd  # type: ignore[import-untyped]
import streamlit as st
import streamlit.components.v1 as components

from scripts import results_charts as plots
from scripts.results_gallery import (
    BUY_GRACE_INFO,
    Gallery,
    decode_curve,
    decode_money_curve,
    lesser,
    pct,
    ratio,
)
from scripts.results_viewer_units import choose_units

Row = dict[str, Any]
ORDERS = {"ohlc": "O → H → L → C", "olhc": "O → L → H → C"}
HOMEPAGE_PERIODS = {
    "2024-11-01 — 2026-10-31": "Последние 2 года · ноябрь 2024 — октябрь 2026",
    "2025-11-01 — 2026-10-31": "Последний год · ноябрь 2025 — октябрь 2026",
}
COLUMNS = {
    "id": "Конфигурация",
    "rp": "Средний месячный RP / пик spent, %",
    "worst": "Худший средний RP, %",
    "drawdown": "Максимальная просадка / пик spent, %",
    "holding": "Среднее удержание, суток",
    "order": "Порядок цен",
    "pnl": "PnL / пик spent, %",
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
    "rp": "Результат всех закрытий (RP)",
    "equity_change": "Изменение Equity",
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


def index_page(g: Gallery, db: Any) -> None:
    st.title("GRID — результаты бэктестов")
    for key, value in st.session_state.pop("gallery_return", {}).items():
        if key not in st.session_state:
            st.session_state[key] = value
    cols = st.columns([2.2, 1.6, 2, 1.2, 1.1])
    search = cols[1].text_input("Поиск по конфигурации", key="gallery_search")
    study = cols[2].selectbox(
        "Прогон",
        ["", *g.options(db, "study")],
        format_func=lambda s: s or "Все",
        key="gallery_study",
    )
    period = cols[0].selectbox(
        "Период UTC",
        list(HOMEPAGE_PERIODS),
        format_func=HOMEPAGE_PERIODS.__getitem__,
        key="gallery_window",
    )
    order = cols[3].selectbox(
        "Порядок цен",
        ["", *g.options(db, "price_order")],
        format_func=lambda s: ORDERS.get(s, s) if s else "Все",
        key="gallery_price_order",
    )
    with cols[4]:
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
        if has_tp:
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
            ("Максимум по худшему RP", number(best, units, 3)),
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
                id=r["cid"],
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
                study=r["study"],
                scenario=r["scenario"],
                period=r["period"],
                order=ORDERS.get(r["price_order"], r["price_order"]),
                pairs=r["pairs"],
            )
        )
    st.caption(
        "Худший RP — меньший из двух средних за месяц. Каждая конфигурация в своём "
        "прогоне и сценарии учитывается один раз, даже при фильтре по порядку цен. "
        "Клик по строке открывает карточку. Заголовок сортирует всю выборку, TP — по сумме."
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
            "rp": "Средний месячный RP, USDT",
            "worst": "Худший средний RP, USDT",
            "pnl": "Чистый PnL, USDT",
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
        if event.get("action") == "open" and any(r["uid"] == event.get("uid") for r in page):
            st.session_state["gallery_return"] = {
                key: st.session_state[key]
                for key in (
                    "gallery_search",
                    "gallery_study",
                    "gallery_window",
                    "gallery_price_order",
                    "gallery_size",
                    "gallery_has_signals",
                    "gallery_has_spent",
                    "gallery_pageno",
                )
                if key in st.session_state
            }
            st.query_params["record"] = event["uid"]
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
) -> None:
    keys = {k: v for k, v in metrics.items() if any(p.get(k) is not None for p in points)}
    if not keys:
        return
    data = []
    segment = 0
    previous = None
    for m in points:
        date = pd.Timestamp(m["ms"], unit="ms", tz="UTC")
        month = date.year * 12 + date.month
        if not observed_dates and previous is not None and month > previous + 1:
            segment += 1
        previous = month
        for k, label in keys.items():
            data.append(dict(month=date, value=m.get(k), series=label, segment=segment))
    st.subheader(title)
    known = [p for p in data if p["value"] is not None]
    sparse = len(keys) == 1 and (len(known) == 1 or len(known) < len(data))
    scale = alt.Scale(type="utc", padding=16)
    if sparse and data[0]["month"] < data[-1]["month"]:
        scale.domain = [data[0]["month"], data[-1]["month"]]
    if len(known) == 1:
        point = known[0]
        stamp = point["month"].strftime("%Y-%m-%d %H:%M" if observed_dates else "%Y-%m")
        value = f"{float(point['value']):,.15g}".replace(",", " ").replace(".", ",")
        st.markdown(f"**{value} {axis}**　·　{stamp} UTC　·　Единственное сохранённое значение")
    base = alt.Chart(pd.DataFrame(known if sparse else data))
    if sparse:
        # A line with a single vertex has no stroke. Show actual observations
        # over the entire calendar, including the gaps.
        graph = base.mark_point(
            filled=True, size=350 if len(known) == 1 else 112, opacity=1, clip=True
        )
    elif bars_only:
        graph = base.mark_bar(clip=True)
    else:
        graph = base.mark_line(point=True, invalid="break-paths-show-domains", clip=True)
    graph = graph.encode(
        x=alt.X(
            "month:T",
            title="Дата наблюдения UTC" if observed_dates else "Месяц UTC",
            scale=scale,
            axis=plots.TIME_AXIS if observed_dates else plots.MONTH_AXIS,
        ),
        y=alt.Y("value:Q", title=axis, scale=alt.Scale(padding=14)),
        detail="segment:N",
        color=(
            alt.Color("series:N", title=None, legend=alt.Legend(orient="bottom"))
            if len(keys) > 1
            else alt.value("#18796f")
        ),
        tooltip=[
            alt.Tooltip("utcyearmonthdate(month):T", title="Дата UTC", format="%Y-%m-%d"),
            alt.Tooltip("series:N", title="Показатель"),
            alt.Tooltip("value:Q", title=axis, format=",.15~g"),
        ],
    )
    plot = plots.interactive(
        graph,
        "month",
        "value",
        series="series",
        zoom=True,
        date_format="%Y-%m-%d %H:%M:%S.%f" if observed_dates else "%Y-%m",
    )
    st.altair_chart(plot.properties(height=180 if len(known) == 1 else 342), width="stretch")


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
    rows = []
    exact = []
    for i in range(int(times.searchsorted(start)), int(times.searchsorted(end))):
        low, high = values[i]
        amount = exceptions.get(i, int(low) + (int(high) << 64)) * factor
        exact.append(amount)
        rows.append(
            dict(
                at=times[i],
                utc=minute_phase(base + int(stamp[i]) * 1000, doc["order"]),
                value=float(amount),
            )
        )
    st.caption(
        f"Изменений spent за окно · {len(rows):,}. Показаны все изменения без сглаживания. "
        "Внутри минуты сохранены отдельные фазы исполнения O, H, L и C. "
        "Остаток между исполнениями не меняется."
    )
    axis = "USDT" if units == "usdt" else "% от пика spent периода"
    data = alt.Chart(pd.DataFrame(rows))
    graph = (
        data.mark_line(clip=True) if len(rows) > 1 else data.mark_point(size=220, filled=True)
    ).encode(
        x=alt.X(
            "at:T",
            title="Минута UTC",
            scale=alt.Scale(type="utc", padding=14),
            axis=plots.TIME_AXIS,
        ),
        y=alt.Y("value:Q", title=axis, scale=alt.Scale(padding=14)),
        color=alt.value("#18796f"),
        tooltip=[
            alt.Tooltip("utc:N", title="UTC · фаза"),
            alt.Tooltip("value:Q", title=axis, format=",.15~g"),
        ],
    )
    plot = plots.interactive(graph, "at", "value", zoom=True, exact=exact, interval_ms=60000)
    st.altair_chart(plot.properties(height=342), width="stretch")


def spent_observations(points: list[Row], observations: Row, order: str, axis: str) -> None:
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
    plot = (
        alt.Chart(pd.DataFrame(peaks))
        .mark_point(size=130, filled=True, color=plots.HIGH, opacity=1, clip=True)
        .encode(
            x=alt.X(
                "minute:T",
                title="Минута UTC",
                scale=alt.Scale(type="utc", padding=14),
                axis=plots.TIME_AXIS,
            ),
            y=alt.Y("value:Q", title=axis, scale=alt.Scale(padding=14)),
            tooltip=[
                alt.Tooltip("utc:N", title="UTC · фаза"),
                alt.Tooltip("value:Q", title=axis, format=",.15~g"),
            ],
        )
    )
    st.altair_chart(
        plots.interactive(plot, "minute", "value", zoom=True).properties(height=240),
        width="stretch",
    )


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
                        utc=date.strftime("%Y-%m-%d"),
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
    daily = (
        alt.Chart(pd.DataFrame(rows))
        .mark_tick(orient="vertical", thickness=2, size=18, clip=True)
        .encode(
            x=alt.X(
                "day:T",
                title="День UTC",
                scale=alt.Scale(type="utc", padding=10),
                axis=alt.Axis(format="%d.%m.%Y", labelOverlap="greedy"),
            ),
            y=alt.Y("venue:N", title=None),
            color=alt.Color(
                "fills:N",
                title=None,
                scale=alt.Scale(
                    domain=["BUY", "SELL", "BUY + SELL"], range=["#18796f", "#dd7430", "#5379c5"]
                ),
            ),
            tooltip=[
                alt.Tooltip("utc:N", title="День UTC"),
                alt.Tooltip("venue:N", title="Биржа"),
                alt.Tooltip("fills:N", title="Исполнения"),
            ],
        )
        .properties(height=218 if selection == "total" else 84)
        .interactive(bind_y=False)
    )
    st.altair_chart(daily, width="stretch")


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


def daily_tp_points(events: list[Row], dates: list[int], scope: str) -> list[Row]:
    """Use the actual UTC scope calendar, with a separate bin for portfolio signals."""
    global_counts: Counter[int] = Counter()
    venue_counts: Counter[int] = Counter()
    for event in events:
        t = event["minute"]
        day = int(datetime(t.year, t.month, t.day, tzinfo=UTC).timestamp()) * 1000
        if event["scope"] == "Портфель":
            global_counts[day] += 1
        elif scope == "total" or event["scope"] == scope.upper():
            venue_counts[day] += 1
    return [dict(ms=t, global_tp=global_counts[t], venue_tp=venue_counts[t]) for t in dates]


def daily_tp_charts(events: list[Row], dates: list[int], scope: str) -> None:
    points = daily_tp_points(events, dates, scope)
    name = "все биржи" if scope == "total" else scope.upper()
    total = sum(p["global_tp"] for p in points)
    venues = sum(p["venue_tp"] for p in points)
    st.subheader("Сигналы TP по дням UTC")
    st.caption(
        f"Глобальных сигналов за показанные дни · {total}. Биржевых ({name}) · {venues}. "
        "Каждый сигнал учитывается один раз в момент начала выхода. "
        "Замена заявки и последующие SELL счётчики не увеличивают."
    )
    for key, label in (("global_tp", "Глобальный TP"), ("venue_tp", f"Биржевой TP · {name}")):
        chart(
            points,
            {key: label},
            label + " по дням",
            "Сигналов",
            bars_only=True,
            observed_dates=True,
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
    chart(points, {v: v.upper() for v in signal["venues"]}, "Сигналы биржевого TP", "Сигналов")
    if scopes is not None:
        signal_timeline(signal, tp_events(signal, scopes, order), order)


def signal_timeline(signal: Row, events: list[Row], order: str) -> None:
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
            events = [e for e in events if e["time_utc"].startswith(day)]
    st.caption(
        f"Сигналов на графике · {len(events)}. Каждая отметка — начало выхода. "
        "Шаг времени — 1 минута UTC. "
        "O, H, L и C обозначают точки моделирования внутри минуты. "
        "Приближайте колёсиком для просмотра отдельных сигналов."
    )
    times = [e["minute"] for e in events]
    margin = pd.Timedelta(minutes=1)
    domain = [min(times) - margin, max(times) + margin]
    timeline = (
        alt.Chart(pd.DataFrame(events))
        .mark_tick(orient="vertical", thickness=4, size=7, clip=True)
        .encode(
            x=alt.X(
                "minute:T",
                title="Минута UTC",
                scale=alt.Scale(type="utc", domain=domain, padding=10),
                axis=plots.TIME_AXIS,
            ),
            y=alt.Y(
                "scope:N",
                title=None,
                scale=alt.Scale(domain=["Портфель", *sorted(v.upper() for v in signal["venues"])]),
            ),
            yOffset=alt.YOffset("phase:N", scale=alt.Scale(domain=list(order.upper()))),
            color=alt.Color("phase:N", title="Точка", scale=alt.Scale(domain=list(order.upper()))),
            tooltip=[
                alt.Tooltip("time_utc:N", title="Минута UTC"),
                alt.Tooltip("scope:N", title="Область"),
                alt.Tooltip("phase:N", title="Точка"),
                alt.Tooltip("positions:Q", title="Позиций"),
                alt.Tooltip("last_sell:N", title="Последний SELL · UTC · фаза"),
                alt.Tooltip("pending:Q", title="Осталось на конец"),
            ],
        )
        .properties(height=320)
        .interactive(bind_y=False)
    )
    st.altair_chart(timeline, width="stretch")


def rules(card: Row) -> None:
    p = card["parameters"]
    with st.expander("Стратегия и правила"):
        parts = [
            f"{v} {float(Fraction(p[k])):g}%" for k, v in RULES.items() if p.get(k) is not None
        ]
        if parts:
            st.write(" · ".join(parts))
        if r := p.get("portfolio_selection_v1"):
            st.write(f"Топ-{r['top_k']} для открытия BUY. Оценка {r['score']}, вес {r['weight']}.")
            if r.get("one_per_venue"):
                st.write(
                    "Резервируем по месту для лучшего подходящего актива каждой биржи. "
                    "Остальные места распределяем по общему рейтингу."
                )
            elif p.get("reprice_sell_on_new_minute_v1"):
                st.write("Распределяем все места по общему рейтингу без резерва для бирж.")
            policy = p.get("rank_exit_v1") or {}
            grace = policy.get("resting_buy", "cancel")
            if grace == "ranked":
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
        if p.get("selection_bar_minutes"):
            st.write(f"Интервал свечей для рейтинга — {p['selection_bar_minutes']} мин.")
        if p.get("selection_review_minutes"):
            st.write(f"Интервал пересмотра рейтинга — {p['selection_review_minutes']} мин.")
        if p.get("grid_buy_policy_v2") == "skip":
            st.write(
                "После исполнения BUY новую докупку можно выставить со следующей минуты. "
                "Уже пройденные уровни пропускаем."
            )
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
        if p.get("independent_minute_tp_cycles_v1"):
            st.write(
                "Новый цикл TP начинается сразу после сигнала. До исполнения SELL стоимость "
                "покупок остаётся в spent. Следующий биржевой TP пропускает эти позиции. "
                "В глобальный TP входят и позиции, ожидающие продажи по биржевому TP. "
                "Остатки прежнего глобального выхода в новую цель не входят."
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
            st.write(
                "При TP отменяем BUY на соответствующей бирже или во всём портфеле и ставим "
                "LIMIT SELL по текущей цене с учётом шага и минимальной суммы. Глобальный TP имеет "
                "приоритет. Пока позиция ждёт продажи, покупать эту пару нельзя."
            )
            st.write(
                "На первой доступной цене каждой новой минуты UTC сначала проверяем действующий "
                "SELL. Если он остался открытым, заменяем его только при изменении допустимой "
                "цены. Новый ордер может исполниться со следующей ценовой точки, когда цена "
                "строго выше лимита."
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
        if age := p.get("addition_age_v1"):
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
                f"После первой покупки допускается ещё {limit} исполненных докупки. "
                "После полного закрытия по TP счёт начинается заново."
            )
        if p.get("reprice_sell_on_scope_tp_v1"):
            st.write(
                "При переходе от биржевого к глобальному выходу SELL перевыставляется "
                "по наблюдаемой цене."
            )
        if card.get("notes"):
            st.write(card["notes"])
        if p:
            st.json(p, expanded=False)


def nav(*, has_events: bool = False) -> None:
    links = [
        "[Результаты](#outcomes)",
        "[Динамика](#dynamics)",
        "[Балансы](#balances)",
        "[Биржи и TP](#execution)",
    ]
    if has_events:
        links.insert(2, "[TP по минутам](#tp-events)")
    links.append("[Стратегия и правила](#strategy)")
    st.markdown("　·　".join(links))


def order_summary(
    totals: dict[str, Row], units: str, scope: str, *, annual_control: bool = False
) -> None:
    title = "Портфель" if scope == "total" else scope.upper()
    st.subheader(f"{title} · сравнение порядков цен", anchor="outcomes")
    money = units == "usdt"
    rows = {
        "Сравнение": [
            "Средний RP за месяц",
            "Максимальная просадка",
            "Среднее удержание",
            "Чистый PnL",
            "Покупки BUY",
            "Продажи SELL",
            "Открыто на конец",
        ]
    }
    for order, stats in totals.items():
        values = [number(stats.get(f"monthly_rp_{units}"), units, 2 if annual_control else 3)]
        for key in ("max_drawdown", "total_pnl"):
            amount = stats.get(key)
            values.append(number(amount if money else ratio(amount, stats.get("spent_max")), units))
        values.insert(2, holding_label(stats))
        for key in ("buy_count", "sell_count", "open_positions"):
            values.append(
                f"{stats[key]:,}".replace(",", " ") if stats.get(key) is not None else "—"
            )
        rows[ORDERS.get(order, order)] = values
    if annual_control:
        for _ in range(3):
            st.markdown(f"**{rows['Сравнение'].pop(0)}**")
            for col, key in zip(st.columns(len(totals)), totals, strict=True):
                name = ORDERS[key]
                col.metric(name.replace(" ", ""), rows[name].pop(0))
    st.dataframe(rows, hide_index=True, width="stretch", height="content")

    def worst(field: str) -> Fraction | None:
        a = totals.get("ohlc", {}).get(field)
        b = totals.get("olhc", {}).get(field)
        return lesser(
            Fraction(a) if a is not None else None, Fraction(b) if b is not None else None
        )

    result = worst(f"monthly_rp_{units}")
    if result is not None:
        st.markdown(f"Худший средний RP за месяц **{number(result, units, 3)}**")
    st.caption(
        "Средний RP — чистый результат закрытий после комиссий, делённый на число месяцев. "
        "Проценты в сводке рассчитаны от пика spent выбранной области за весь период. "
        "Просадка — наибольшее падение Equity от предыдущего максимума."
    )
    st.caption(HOLDING_NOTE)


def venue_table(venues: dict[str, Row], units: str, activity: Row | None = None) -> None:
    if not venues:
        return
    rows = []
    for venue, s in sorted(venues.items()):
        rp = s.get("rp")
        value = (
            Fraction(rp) if units == "usdt" and rp is not None else ratio(rp, s.get("spent_max"))
        )
        item = {
            "Биржа": venue.upper(),
            "BUY": s.get("buy_count"),
            "SELL": s.get("sell_count"),
            "Открыто на конец": s.get("open_positions"),
            "Среднее удержание": holding_label(s),
            "RP, USDT" if units == "usdt" else "RP / пик spent биржи, %": float(value)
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


def control_hours(db: Any, record: Row, card: Row, scope: str, units: str) -> bool:
    """Show the verified hourly supplement on the original matrix card as well."""
    from scripts import results_accounting_view as av
    from scripts import s08_comparison as control
    from scripts.results_accounting import Publication

    cid, order = record["cid"], record["price_order"]
    if cid != control.CONTROL or record["scenario"] != f"matrix/overall/{order}":
        return False
    root = control.public_root()
    if not (root / "current.json").is_file():
        return False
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
        return False
    summary = pub.row("shortlist", "overall", order, scope, cid)
    if not card.get("trade_hash") or summary["trade_hash"] != card["trade_hash"]:
        raise ValueError("Часовой график и исходная матрица содержат разные сделки.")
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


def daily_charts(
    found: tuple[Row, list[Any]] | None, record: Row, units: str, points: list[Row]
) -> bool:
    from scripts import results_accounting_view as av
    from scripts.results_accounting import DAY

    if found is None:
        return False
    meta, bars = found
    peak = Fraction(meta["spent_max"])
    if not bars or (units == "pct" and not peak):
        return False
    lo, hi = meta["start_ms"], meta["end_ms"]
    section = st.container()
    section.subheader("Дневные балансы и результаты")
    section.caption(
        f"{len(bars)} дней UTC · {ORDERS[record['price_order']]} · Сверено с исходным прогоном"
    )
    complete_monthly_balances(points, bars, units, peak)
    if meta.get("daily_funding"):
        section.caption(
            "Для quote_total и quote_free учтён кратковременный резерв BUY перед продажей, "
            "пропущенный в архивной сводке. Сделки, RP и spent совпадают с архивом."
        )
    section.caption(
        "Для месячных балансов взято закрытие последнего дня UTC до первого пересмотра "
        "заявок следующего месяца. Для свободных монет показан максимум."
    )
    av.interval_charts(section, bars, units, peak, lo, hi, DAY, lo, "day", daily_only=True)
    return True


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
    card = g.blob(db, r["card"])
    signal = g.blob(db, r["tp"]) if r["tp"] is not None else None
    if card.get("native") and native:
        doc, sha = db.execute("select doc,sha from sources where study=?", (r["study"],)).fetchone()
        native(card["native"], r["price_order"], doc, sha)
        signal_charts(signal)
        return
    st.subheader(r["cid"], anchor="configuration")
    st.caption(
        " · ".join(
            [
                r["period"] + " UTC",
                *([f"{r['pairs']:,} пар".replace(",", " ")] if r["pairs"] else []),
                r["study"],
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
    nav(has_events=bool(events))
    totals = {}
    if len(peers) > 1 and r["pairs"] is None:
        st.caption(
            "Количество пар в архиве не указано. Можно переключать порядок цен. "
            "В сводку сравнения этот прогон не входит."
        )
    for order, peer in peers.items():
        if r["pairs"] is None and peer["uid"] != token:
            continue
        other = card if peer["uid"] == token else g.blob(db, peer["card"])
        totals[order] = other["scopes"].get(scope, {}).get("stats", {})
    order_summary(totals, units, scope)
    hi = s.get("spent_max")
    a, b, c, d = st.columns(4)
    a.metric(
        "RP, USDT" if money else "RP / пик spent",
        number(s.get("rp") if money else pct(s.get("rp"), hi), units),
    )
    b.metric(
        "Максимальная просадка, USDT" if money else "Максимальная просадка / пик spent",
        number(s.get("max_drawdown") if money else ratio(s.get("max_drawdown"), hi), units),
    )
    trades = (s["buy_count"] + s["sell_count"]) if "buy_count" in s and "sell_count" in s else None
    c.metric("Среднее удержание", holding_label(s))
    d.metric("Сделок BUY и SELL", f"{trades:,}".replace(",", " ") if trades is not None else "—")
    if observations.get("drawdown_ms"):
        st.caption(
            "Максимальная просадка впервые достигнута "
            + minute_phase(observations["drawdown_ms"], selected)
            + " UTC."
        )
    st.subheader("Динамика", anchor="dynamics")
    points = display_curve(g, db, group.get("money_curve" if money else "curve"), units)
    equity_frame = group.get("observed_equity_money" if money else "observed_equity")
    if not points:
        st.caption("Для этой области в архиве нет помесячных наблюдений в выбранных единицах.")
    if points or equity_frame:
        detailed = control_hours(db, r, card, scope, units) or daily_charts(daily, r, units, points)
        if daily and daily[1] and signal and ("starts_utc" in signal or "exit_episodes" in group):
            daily_tp_charts(events, [t for t, _ in daily[1]], scope)
        if detailed:
            st.subheader("Месячные графики исходного прогона")
        elif not equity_frame:
            precision = [f"Финансовые срезы · {len(points)} мес."]
            if events:
                precision.append(f"Сигналы TP · {len(events)} с точностью до минуты")
            if card.get("spent_events"):
                precision.append("spent · каждое изменение")
            elif observations.get("peaks"):
                precision.append("Время пиков spent · минута")
            if any("trade_days" in v.get("observations", {}) for v in card["scopes"].values()):
                precision.append("Исполнения · день")
            st.markdown("　|　".join(precision))
            st.caption("Полный набор балансов сохранён по месяцам. Часовых и минутных срезов нет.")
        if card.get("spent_events"):
            spent_event_chart(g.blob(db, card["spent_events"]), scope, units, hi)
        if events and signal:
            signal_timeline(signal, events, selected)
        if observations:
            spent_observations(
                points, observations, selected, "USDT" if money else "% от пика spent периода"
            )
            activity_chart(card["scopes"], scope)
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
            "Изменение Equity",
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
                anchor="monthly-balances" if detailed else "balances",
            )
    if not points:
        st.subheader("Балансы", anchor="balances")
    st.subheader("Биржи и TP", anchor="execution")
    st.caption(f"Все биржи · {ORDERS.get(selected, selected)}")
    venue_table(
        {k: v["stats"] for k, v in card["scopes"].items() if k != "total"},
        units,
        card.get("activity") or venue_activity(g, db, r),
    )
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
    rp = "Средний RP за месяц, USDT" if money else "Средний месячный RP / пик spent, %"
    delta = "Δ RP в месяц, USDT" if money else "Δ RP, п. п."
    cells = []
    for c in view["cases"]:
        for order, values in c["orders"].items():
            cells.append(
                {
                    "Конфигурация": c["label"],
                    "Порядок цен": ORDERS[order],
                    rp: float(Fraction(values["monthly_rp" if money else "pct"])),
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


def page(pointer: Path, native: Callable[[str, str, str, str], None] | None = None) -> None:
    g = load_gallery(str(pointer), pointer.read_bytes())
    with closing(g.connect()) as db:
        key = st.query_params.get("record")
        if key:
            card_page(g, db, key, native)
        elif study := st.query_params.get("comparison"):
            comparison_page(g, db, study)
        else:
            index_page(g, db)
