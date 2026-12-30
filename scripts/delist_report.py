"""Matched delisting study. Reporting only, with no replay or publication side effects."""

from __future__ import annotations

import json
from fractions import Fraction as F
from pathlib import Path
from statistics import median
from typing import Any

from scripts.research_sweep_reference import VENUES

Row = dict[str, Any]
PERIODS = ("12-ohlc", "12-olhc", "24-ohlc", "24-olhc")
CONTROL = "stop_only"
MODES = {CONTROL: "Контроль", "block_all": "Без BUY", "block_entries": "Без входов"}
METRICS = ("stuck_spent", "holding_days", "rp_pct", "spent_peak", "max_drawdown", "drawdown_pct")
VENUE_FIELDS = ("buy_count", "sell_count", "active_months", "available_months")


def _case(row: Row) -> Row:
    peak = F(row["spent_peak"])
    markets = row["venues"]
    if (
        row["mode"] not in MODES
        or row["period"] not in PERIODS
        or row["period"] != f"{row['months']}-{row['order'].lower()}"
        or peak <= 0
        or not 0 <= F(row["stuck_spent"]) <= F(row["spent"]) <= peak
        or F(row["holding_days"]) < 0
        or set(markets) != set(VENUES)
        or any(
            not 0 <= v["active_months"] <= v["available_months"] <= row["months"]
            for v in markets.values()
        )
    ):
        raise ValueError(f"invalid delisting result for {row['label']}")
    totals = {k: sum(v[k] for v in markets.values()) for k in VENUE_FIELDS}
    if any(totals[k] != row[k] for k in ("buy_count", "sell_count")):
        raise ValueError("inconsistent venue counts")
    return dict(
        row,
        rp_pct=100 * F(row["rp"]) / row["months"] / peak,
        drawdown_pct=100 * F(row["max_drawdown"]) / peak,
        active_months=totals["active_months"],
        available_months=totals["available_months"],
    )


def _compare(cases: list[Row], controls: list[Row]) -> Row:
    # The difference between two medians can differ from the median paired change.
    medians = {k: median(F(r[k]) for r in cases) for k in METRICS}
    delta = {k: medians[k] - median(F(r[k]) for r in controls) for k in METRICS}
    for r, c in zip(cases, controls, strict=True):
        if r["prior_pct"] != c["prior_pct"] or any(
            r["venues"][v]["available_months"] != c["venues"][v]["available_months"] for v in VENUES
        ):
            raise ValueError("archive or coverage mismatch")
        r["vs_control"] = {k: F(r[k]) - F(c[k]) for k in METRICS}
    return dict(
        medians=medians,
        median_change=delta,
        median_paired_change={k: median(r["vs_control"][k] for r in cases) for k in METRICS},
        lower_stuck=sum(r["vs_control"]["stuck_spent"] < 0 for r in cases),
        passes=delta["stuck_spent"] < 0 and delta["holding_days"] <= 0,
        venues={
            v: {k: sum(r["venues"][v][k] for r in cases) for k in VENUE_FIELDS} for v in VENUES
        },
        tp={
            key: sum(r[key] for r in cases)
            for key in (
                "global_tp_signals",
                "global_tp_completed",
                "venue_tp_signals",
                "venue_tp_completed",
            )
        },
    )


def _num(x: Any) -> str:
    return f"{F(str(x)):.3f}".replace(".", ",")


def _table(lines: list[str], heading: str) -> None:
    lines.extend(("", f"|{heading}|", "|---|" + "---:|" * heading.count("|")))


def _markdown(data: Row) -> str:
    n = len(data["strategies"])
    stage = "Итог" if data["final"] else "Промежуточные результаты"
    lines = [
        "# GRID · Влияние календаря делистингов",
        "",
        f"**{stage}** · Стратегий {n} из 72 · Расчётов {n * 12} из 864.",
        "",
        "Каждый период начинается с пустых позиций 1 ноября 2025 или 2024 года "
        "и заканчивается 31 октября 2026 года включительно, UTC. "
        "OHLC и OLHC задают порядок цен внутри минуты.",
        "",
        "Контроль учитывает только остановку торгов. После объявления режим «Без BUY» "
        "блокирует все покупки, «Без входов» сохраняет докупки открытой позиции. "
        "Принудительных продаж нет. Зависший spent — стоимость оставшихся на конец "
        "периода покупок на остановленных рынках из календаря.",
        "",
        "Режим проходит проверку, если во всех четырёх сценариях медиана зависшего spent "
        "снизилась и медиана удержания не выросла относительно контроля. "
        "Удержание взвешено по стоимости покупок, включая открытые до конца периода.",
    ]
    for mode, verdict in data["verdict"].items():
        passed = sum(r["passes"] for r in data["summary"][mode].values())
        outcome = (
            "проверка продолжается"
            if verdict is None
            else ("критерий выполнен" if verdict else "критерий не выполнен")
        )
        lines.extend(("", f"**{MODES[mode]}** — {passed}/4, {outcome}."))
    lines.extend(
        (
            "",
            "## Медианы по одинаковым стратегиям",
            "",
            "В скобках указано изменение медианы к контролю. Денежные суммы в USDT. "
            "Средний RP в месяц = чистый RP после комиссий / число месяцев / "
            "одновременный пик spent × 100%. Изменения процентов даны в процентных пунктах.",
        )
    )
    _table(
        lines,
        "Сценарий|Режим|Зависший spent|Удержание, сут.|RP, %|Пик spent|"
        "Просадка|Просадка / пик, %|Снизили зависший spent",
    )
    for p in PERIODS:
        for mode, title in MODES.items():
            s = data["summary"][mode][p]
            values = [
                _num(s["medians"][k])
                + (f" ({_num(s['median_change'][k])})" if mode != CONTROL else "")
                for k in METRICS
            ]
            count = f"{s['lower_stuck']}/{n}" if mode != CONTROL else "—"
            lines.append(f"|{p}|{title}|" + "|".join(values) + f"|{count}|")
    if data["july5"]:
        lines.extend(
            (
                "",
                "## P10 · 5 июля 2026 · 24 месяца · OLHC",
                "",
                "RP за сутки. Остатки на 15:18 UTC по тем же 59 парам Gate из архива "
                "и подгруппе из 56 пар с входом после объявления. Подгруппа входит в итог 59.",
            )
        )
        _table(lines, "Режим|RP, USDT|spent 59|spent 56")
        lines.append("|Архив|—|1 020,09142|921,08952|")
        for mode, day in data["july5"].items():
            lines.append(
                f"|{MODES[mode]}|{_num(day['rp'])}|{_num(day['gate59_spent'])}|"
                f"{_num(day['gate56_spent'])}|"
            )
    lines.extend(
        (
            "",
            "## Активность и выходы",
            "",
            "Суммы по стратегиям, каждая симуляция учитывается отдельно. "
            "Охват — число месяцев с BUY или SELL из месяцев с данными по каждой бирже. "
            "TP указаны как число завершённых выходов из числа сигналов.",
        )
    )
    _table(lines, "Период|Режим|Биржевой TP|Глобальный TP|" + "|".join(VENUES))
    for p in PERIODS:
        for mode, title in MODES.items():
            s = data["summary"][mode][p]
            cells = [
                f"{s['tp'][t + '_tp_completed']}/{s['tp'][t + '_tp_signals']}"
                for t in ("venue", "global")
            ]
            cells.extend(
                f"{v['buy_count']}+{v['sell_count']} · {v['active_months']}/{v['available_months']}"
                for v in s["venues"].values()
            )
            lines.append(f"|{p}|{title}|" + "|".join(cells) + "|")
    lines.extend(
        (
            "",
            "В каждой биржевой колонке указаны BUY + SELL и охват.",
            "",
            "## Результат каждой стратегии",
            "",
            "В четырёх колонках RP показаны архив → текущий режим. Порог ≥ 10% "
            "проверяется по всем четырём значениям до округления. "
            "Отдельно отмечены переходы открытого остатка через смену токена. "
            "Эти результаты требуют проверки. Неизвестные делистинги и изменения "
            "рейтинга из-за повторного использования тикера возможны и без отметки.",
        )
    )
    for mode, title in MODES.items():
        scores = data["strategies"]
        passing = sum(x[mode]["goal"] for x in scores.values())
        lines.extend(("", f"### {title} · Порог RP прошли {passing} из {n}"))
        _table(lines, "Код|12 OHLC|12 OLHC|24 OHLC|24 OLHC|Минимум, %|Полный охват|Тикеры")
        for label in sorted(scores, key=lambda k: -scores[k][mode]["minimum_pct"]):
            group = scores[label][mode]
            rp = [f"{_num(c['prior_pct'])} → {_num(c['rp_pct'])}" for c in group["cases"].values()]
            full = "да" if group["coverage"] else "нет"
            flags = ", ".join(group["crossings"]) or "—"
            lines.append(
                f"|{label}|" + "|".join(rp) + f"|{_num(group['minimum_pct'])}|{full}|{flags}|"
            )
    lines.extend(
        (
            "",
            "В comparison.json сохранены точные значения и разницы с контролем для "
            "каждой стратегии. Исследование основано на моделировании сделок по свечам. "
            "Открытые позиции могут содержать убыток, который не входит в RP.",
        )
    )
    return "\n".join(lines) + "\n"


def report(root: Path, rows: list[Row], *, final: bool) -> None:
    """Report complete matched series only. No final verdict before all 864 cases."""
    cases = {(r["label"], r["mode"], r["period"]): _case(r) for r in rows}
    labels = sorted({r["label"] for r in rows})
    if (
        not labels
        or len(cases) != len(rows)
        or len(cases) != 12 * len(labels)
        or len(labels) > 72
        or (final and len(labels) != 72)
    ):
        raise ValueError("incomplete or duplicate delisting panel")
    strategies: Row = {label: {} for label in labels}
    summary: Row = {}
    july5: Row = {}
    verdict: Row = {}
    for mode in MODES:
        summary[mode] = {}
        for period in PERIODS:
            summary[mode][period] = _compare(
                [cases[lbl, mode, period] for lbl in labels],
                [cases[lbl, CONTROL, period] for lbl in labels],
            )
        if mode != CONTROL:
            verdict[mode] = all(s["passes"] for s in summary[mode].values()) if final else None
        for label in labels:
            panel = {p: cases[label, mode, p] for p in PERIODS}
            if label == "P10":
                july5[mode] = panel["24-olhc"]["july5"]
            worst = min(r["rp_pct"] for r in panel.values())
            strategies[label][mode] = dict(
                minimum_pct=worst,
                goal=worst >= 10,
                coverage=all(r["active_months"] == r["available_months"] for r in panel.values()),
                crossings=sorted(
                    {t["source_id"] for r in panel.values() for t in r["ticker_crossings"]}
                ),
                cases=panel,
            )
    data = dict(final=final, verdict=verdict, summary=summary, july5=july5, strategies=strategies)
    outputs = {
        "comparison.json": json.dumps(data, default=str, ensure_ascii=False, allow_nan=False),
        "comparison.md": _markdown(data),
    }
    for name, text in outputs.items():
        temp = root / (name + ".tmp")
        temp.write_text(text, encoding="utf-8")
        temp.replace(root / name)
