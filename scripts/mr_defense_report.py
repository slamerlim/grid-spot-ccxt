"""Select two distinct MR controls using only the verified primary experiment."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction as F
from itertools import pairwise
from math import sqrt
from pathlib import Path
from statistics import variance
from typing import Any

from scripts import research_sweep as run
from scripts.mr_isolation_report import PERIODS, Cases, Row, daily_risk, fmt
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_daily import SCHEMA, checked_profit
from scripts.results_viewer_jobs import DetailCatalog

VENUES = ("bingx", "bitfinex", "gate", "htx", "kucoin", "okx", "xt")
SCREENS = (
    "Equity ≥ 10% и торговля в каждом доступном месяце на каждой бирже",
    "Equity ≥ 10% и сделки на всех семи биржах за период",
    "торговля в каждом доступном месяце на каждой бирже без порога доходности",
)
# All objectives are minimized. Variance and standard deviation give identical ranks.
OBJECTIVES = ("buy", "sell", "hold", "dd", "variance", "tail", "negative")


def _daily(cat: DetailCatalog, binding: Row, row: Row, window: list[int]) -> Row:
    scope = binding["scopes"]["total"]
    start, end = window
    key = binding["uid"] + "/total"
    capital = F(row["initial_capital"])
    require(
        [scope["start_ms"], scope["end_ms"]] == window
        and capital == F(scope["capital"]) == 10000
        and (end - start) == DAY * row["days"]
        and start % DAY == 0,
        "unexpected MR window or funding",
    )
    (profit,) = cat.rows("profit", key)
    rp = checked_profit(
        profit,
        binding["source"],
        binding["trade_hash"],
        start // DAY,
        end // DAY,
        row["realized_profit"],
    )
    closes: list[F] = []
    cumulative = [F()]
    endpoints = [F()]
    equity_end = [capital]
    for block in cat.rows("days", key):
        for stamp, values in block["data"]:
            require(stamp == start + DAY * len(closes), "gap in daily MR history")
            closes.append(capital + F(values[METRICS.index("equity")][3]))
            # The original binary field "rp" stores signed realized PnL.
            cumulative.append(F(values[METRICS.index("rp")][3]))
            if datetime.fromtimestamp((stamp + DAY) // 1000, UTC).day == 1:
                endpoints.append(cumulative[-1])
                equity_end.append(closes[-1])
    pnl = [b - a for a, b in pairwise(cumulative)]
    monthly = [100 * (b - a) / capital for a, b in pairwise(endpoints)]
    require(
        len(pnl) == row["days"] == len(rp)
        and len(monthly) == row["months"] == int(row["period"][:2])
        and endpoints[-1] == cumulative[-1] == F(scope["rp"]) == F(row["realized_pnl"])
        and all(x <= y for x, y in zip(pnl, rp, strict=True))
        and sum(rp) - cumulative[-1] == F(row["realized_loss"])
        and sum(x < 0 for x in pnl) == row["negative_realized_pnl_days"]
        and min(pnl) == F(row["worst_realized_pnl_day"])
        and closes[-1] == F(row["ending_equity"])
        and (closes[-1] - capital) * 100 == capital * len(monthly) * F(row["monthly_equity_pct"]),
        "daily MR balances do not reconcile",
    )
    count = (len(pnl) + 19) // 20
    return dict(
        monthly_equity=[100 * (b - a) / capital for a, b in pairwise(equity_end)],
        monthly_pnl=monthly,
        dd=F(daily_risk(capital, closes)["dd"]),
        variance=variance(monthly),
        tail=-sum(min(x, F()) for x in sorted(pnl)[:count]) / count,
        negative=F(row["negative_realized_pnl_days"] * 100, len(pnl)),
        rp_flat=rp.count(F()),
    )


def _read(root: Path, count: int) -> tuple[str, Row, Cases]:
    status = run.read_json(root / "status.json")
    require(
        status["status"] == "COMPLETE"
        and run.read_json(root / "publication/status.json")["status"] == "PUBLISHED",
        "unfinished MR study or publication",
    )
    digest = status["results_sha256"]
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    rows = json.loads(verified(root / "results.json", digest).read_bytes())
    configs = {c["id"]: c for c in study["catalogue"]}
    expected = {(cid, p) for cid in configs for p in PERIODS}
    require(
        len(configs) == len(study["catalogue"]) == count
        and status["completed"] == status["total"] == len(rows) == len(expected)
        and {(r["config_id"], r["period"]) for r in rows} == expected,
        "incomplete MR comparison",
    )
    by_packet = {(r["config_id"], r["packet"]): r for r in rows}
    cases: Cases = {}
    for path in (root / "publication/packs" / digest).glob("*/*/manifest.json"):
        folder = path.parent
        packet = folder.parent.name
        spec = run.read_json(verified(path, folder.name))
        require(
            spec["identity"]["study"] == digest
            and spec["identity"]["packet"] == packet
            and spec["schema"] == SCHEMA
            and spec["metrics"] == list(METRICS),
            "wrong daily publication",
        )
        for name in ("details.sqlite", "details.bin"):
            verified(folder / name, spec["files"][name])
        with closing(DetailCatalog(folder)) as cat:
            require(
                cat.metadata("complete") and cat.metadata("identity") == spec["identity"],
                "incomplete daily packet",
            )
            for (uid,) in cat.connection.execute("SELECT scope FROM records WHERE kind='binding'"):
                (binding,) = cat.rows("binding", uid)
                cid = binding["scenario"].split(" · ")[0]
                r = by_packet[cid, packet]
                period = r["period"]
                require(
                    binding["source"] == digest
                    and binding["uid"] == uid
                    and (cid, period) not in cases
                    and r["mr_v1"] == configs[cid]["mr_v1"]
                    and r["order"].lower() == period[3:],
                    "wrong MR daily binding",
                )
                window = study["windows"]["annual" if period.startswith("12") else "continuous"]
                cases[cid, period] = r | _daily(cat, binding, r, window)
    require(cases.keys() == expected, "missing daily MR records")
    return digest, study, cases


def _score(cid: str, cases: Cases) -> Row:
    rows = [cases[cid, p] for p in PERIODS]
    buy: list[F] = []
    sell: list[F] = []
    for r in rows:
        venues = r["venues"]
        require(
            set(venues) == set(VENUES)
            and all(
                0 <= v["active_months"] <= v["available_months"] <= r["months"]
                and v["available_months"] > 0
                for v in venues.values()
            )
            and r["full_coverage"]
            == all(v["active_months"] == v["available_months"] for v in venues.values())
            and all(
                sum(v[k] for v in venues.values()) == r[k] for k in ("buy_count", "sell_count")
            ),
            "inconsistent venue activity",
        )
        w = r["wicks"]
        profit = F(w["local_profit"])
        wick = F(w["wick_profit"])
        require(0 <= wick <= profit and 0 <= w["wick_buys"] <= r["buy_count"], "invalid wick data")
        if r["buy_count"]:
            buy.append(F(100 * w["wick_buys"], r["buy_count"]))
        if profit:
            sell.append(100 * wick / profit)
    growth = min(F(r["monthly_equity_pct"]) for r in rows)
    full = all(r["full_coverage"] for r in rows)
    seven = all(v["active_months"] > 0 for r in rows for v in r["venues"].values())
    return dict(
        cid=cid,
        growth=growth,
        screens=(growth >= 10 and full, growth >= 10 and seven, full),
        pnl=min(F(r["realized_pnl"]) / (100 * r["months"]) for r in rows),
        rp=min(F(r["realized_profit"]) / (100 * r["months"]) for r in rows),
        buy=max(buy) if len(buy) == len(rows) else None,
        sell=max(sell) if len(sell) == len(rows) else None,
        hold=max(F(r["holding_days"]) for r in rows),
        **{k: max(r[k] for r in rows) for k in ("dd", "variance", "tail", "negative")},
    )


def _best(group: list[Row], *, shortest: bool) -> Row:
    front = [
        a
        for a in group
        if not any(
            all(b[k] <= a[k] for k in OBJECTIVES) and any(b[k] < a[k] for k in OBJECTIVES)
            for b in group
        )
    ]

    def order(r: Row) -> tuple[Any, ...]:
        ranks = [sum(b[k] < r[k] for b in front) for k in ("buy", "sell")]
        defense = (max(ranks), sum(ranks))
        priority = (r["hold"], *defense) if shortest else defense
        return (
            *priority,
            r["dd"],
            r["variance"],
            r["tail"],
            r["negative"],
            r["hold"],
            r["cid"],
        )

    return min(front, key=order)


def _select(scores: list[Row]) -> tuple[str, str]:
    remaining = [r for r in scores if r["buy"] is not None and r["sell"] is not None]
    selected: list[str] = []
    for stage in range(2):
        for index in range(len(SCREENS)):
            group = [r for r in remaining if r["screens"][index]]
            if group:
                break
        require(bool(group), "fewer than two eligible MR finalists")
        best = _best(group, shortest=stage == 1)
        selected.append(best["cid"])
        remaining.remove(best)
    return selected[0], selected[1]


def _primary(root: Path) -> tuple[str, Row, Cases, list[Row], tuple[str, str]]:
    digest, study, cases = _read(root, 16)
    scores = [_score(cid, cases) for cid in sorted({c for c, _ in cases})]
    return digest, study, cases, scores, _select(scores)


def select_finalists(root: Path) -> tuple[str, str]:
    """Defense first, then minimum holding among the remaining eligible candidates."""
    return _primary(root)[-1]


def _summary(cases: Cases, scores: list[Row], finalists: tuple[str, str]) -> list[str]:
    lines = [
        "# Проверка защиты от проколов",
        "",
        f"Для проверки защиты выбран **{finalists[0]}**. "
        f"Для проверки срока удержания выбран **{finalists[1]}**.",
        "",
        "D01–D03 повторяют контрольные варианты. P7, P30 и P90 задают окно волатильности "
        "protected в сутках. ABN10 считает пересечения уровней за 90 суток. Число после w "
        "задаёт окно наблюдения за проколами. top означает общий топ-220, half — верхнюю "
        "половину пар каждой биржи. С пометкой day рейтинг обновляется раз в сутки, "
        "в остальных случаях каждый час. Шаг сетки и локальный TP меняются от 3 до 4%, "
        "а у s5 — от 3 до 5%.",
        "",
        "## Условия отбора",
        "",
    ]
    for i, screen in enumerate(SCREENS):
        names = [r["cid"] for r in scores if r["screens"][i]]
        lines.append(
            f"{i + 1}. {screen}. Прошли {len(names)} из {len(scores)}. "
            + (", ".join(names) if names else "Нет подходящих вариантов.")
        )
    lines += [
        "",
        "Условия проверены отдельно и могут пересекаться. Для каждого выбора берём "
        "первую непустую группу с обеими долями проколов. Исключаем вариант, если другой "
        "вариант группы лучше по одному из показателей и не хуже по всем остальным. "
        "Сравниваем две доли проколов, срок удержания, просадку, "
        "разброс месячного PnL, средний убыток худших дней и долю убыточных дней.",
        "",
        "Для защиты выбираем лучшее из худших мест по двум долям проколов, затем лучшее "
        "среднее место. Убираем победителя и повторяем отбор с приоритетом минимального "
        "удержания. При равенстве учитываем места по защите, просадку, разброс PnL, "
        "худшие дни, долю убыточных дней, удержание и идентификатор.",
        "",
        "## Худшие показатели по четырём сценариям",
        "",
        "Старт 1 ноября 2024 или 2025 года, конец 31 октября 2026 года включительно. "
        "Каждый период рассчитан в OHLC и OLHC. Для каждого столбца худший "
        "сценарий свой. Equity, реализованный PnL и RP приведены в среднем за месяц в % "
        "от 10 000 USDT. RP суммирует только прибыльные закрытия после комиссий, "
        "реализованный PnL включает убытки. Equity учитывает открытые позиции.",
        "",
        "BUY на нижней тени показаны в % от числа BUY. Для верхних теней показана доля "
        "в RP локальных SELL. Тени служат индикатором зависимости от проколов. "
        "Свечи не доказывают доступность ликвидности. Результаты основаны на допущениях B1.",
        "",
        "Удержание взвешено по стоимости покупок до продажи либо конца периода. "
        "Просадка Equity рассчитана от пика дневных закрытий UTC со стартовым балансом. "
        "σ — выборочное стандартное отклонение месячных PnL в п. п. от стартового бюджета. "
        "ES5 — средний убыток за худшие 5% дней в USDT. Число дней округлено вверх. "
        "Прибыльные дни дают нулевой убыток.",
        "",
        "| Вариант | Equity % | PnL % | RP % | BUY на тенях % | RP на тенях % | Дни удержания | "
        "Просадка % | σ | ES5 | Дней с PnL < 0, % |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in scores:
        cells = [
            fmt(r[k]) if r[k] is not None else "—"
            for k in ("growth", "pnl", "rp", "buy", "sell", "hold", "dd")
        ]
        cells += [
            f"{sqrt(r['variance']):.2f}".replace(".", ","),
            fmt(r["tail"]),
            fmt(r["negative"]),
        ]
        lines.append(f"| {r['cid']} | " + " | ".join(cells) + " |")
    omitted = [r["cid"] for r in scores if r["buy"] is None or r["sell"] is None]
    if omitted:
        lines += [
            "",
            "Из отбора исключены "
            + ", ".join(omitted)
            + ". Хотя бы в одном сценарии нет покупок или положительного RP локальных SELL.",
        ]
    return lines


def _activity(cases: Cases) -> list[str]:
    lines = [
        "",
        "## Реализованный результат и активность по биржам",
        "",
        "В ячейках бирж указаны числа BUY и SELL через косую черту, в скобках — "
        "месяцы со сделками из доступных. В дни без роста RP ни одна позиция "
        "не закрывалась с прибылью. Пересекающиеся окна не суммируются.",
        "",
        "| Вариант | Период | Дней с PnL < 0 | Дней без роста RP | " + " | ".join(VENUES) + " |",
        "|---|---|" + "---:|" * (2 + len(VENUES)),
    ]
    for (cid, period), r in sorted(cases.items()):
        counts = [
            f"{v['buy_count']}/{v['sell_count']} ({v['active_months']}/{v['available_months']})"
            for v in (r["venues"][ex] for ex in VENUES)
        ]
        lines.append(
            f"| {cid} | {period} | {r['negative_realized_pnl_days']} | {r['rp_flat']} | "
            + " | ".join(counts)
            + " |"
        )
    return lines


def _stress(
    study: Row, cases: Cases, finalists: tuple[str, str], other: Row, tests: Cases
) -> list[str]:
    for key in ("windows", "capital", "calendar_sha256", "records", "policy"):
        require(study[key] == other[key], "different stress study inputs")
    base = {c["id"]: c for c in study["catalogue"]}
    variants = {c["id"]: c for c in other["catalogue"]}
    lines = [
        "",
        "## Чувствительность к исполнению на тенях",
        "",
        "В каждой паре сравниваем одинаковый период и порядок цен. Только указанная сторона "
        "исполняется по Open и Close. Δ равна результату проверки за вычетом исходного "
        "результата. Все изменения доходности и просадки указаны в процентных пунктах.",
        "",
        "| Вариант | Сторона | Период | Equity % | Δ Equity | Δ PnL | Δ RP | "
        "Δ просадки | Δ удержания, дни |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for cid in finalists:
        for side in ("buy", "sell"):
            name = f"{cid}-{side}-oc"
            policy = base[cid]["mr_v1"] | {side + "_open_close_only": True}
            require(
                variants.get(name) == dict(base[cid], id=name, mr_v1=policy),
                "unmatched MR stress configuration",
            )
            for p in PERIODS:
                a, b = cases[cid, p], tests[name, p]
                require(
                    a["funding"] == b["funding"]
                    and all(
                        a["venues"][v]["available_months"] == b["venues"][v]["available_months"]
                        for v in VENUES
                    ),
                    "unmatched MR stress funding or coverage",
                )
                change = [
                    F(b[k]) - F(a[k])
                    for k in (
                        "monthly_equity_pct",
                        "realized_pnl",
                        "realized_profit",
                        "dd",
                        "holding_days",
                    )
                ]
                for i in (1, 2):
                    change[i] /= 100 * a["months"]
                lines.append(
                    f"| {cid} | {side.upper()} | {p} | {fmt(F(b['monthly_equity_pct']))} | "
                    + " | ".join(fmt(x, True) for x in change)
                    + " |"
                )
    return lines


def write_report(root: Path, stress: Path | None = None) -> None:
    digest, study, cases, scores, finalists = _primary(root)
    lines = _summary(cases, scores, finalists)
    target = root
    if stress is not None:
        digest, other, tests = _read(stress, 4)
        lines += _stress(study, cases, finalists, other, tests)
        cases.update(tests)
        target = stress
    lines += _activity(cases)
    path = target / "defense-report.md"
    temp = path.with_suffix(".md.tmp")
    temp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temp.replace(path)
    run.write_json(target / "defense-report.json", dict(results_sha256=digest, finalists=finalists))
