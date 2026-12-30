"""R10 publication. Reconstruct fills independently before comparing any strategy."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_report as audit
from scripts import stability_tp as tp
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, METRICS
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_stability import status
from scripts.stability_archive import DATES, SOURCE_DAYS, day
from scripts.stability_leaders import ARMS, BY_ID
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]


def _observed() -> dict[str, set[int]]:
    data = read_binary(Path(SOURCE_DAYS["path"]), SOURCE_DAYS["sha256"])
    return {
        v: {
            int(datetime.fromisoformat(m + "-01").replace(tzinfo=UTC).timestamp()) * 1000 + i * DAY
            for m, counts in zip(data["months"], data["records"][v], strict=True)
            for i, n in enumerate(counts)
            if n
        }
        for v in VENUES
    }


def _scenario(row: Row, evidence: Row, exits: Row) -> Row:
    n = row["months"]
    peak, rp = F(row["peak"]), F(row["rp"])
    closes = [F()] + [F(b[1][3]) for _, b in row["daily"]["total"]]
    deltas = [y - x for x, y in zip(closes[:-1], closes[1:], strict=True)]
    require(
        len(deltas) == 365 * (n // 12)
        and sum(deltas) == rp
        and max(deltas) == F(row["best_day_rp"]),
        "daily RP mismatch",
    )
    scale = 100 / peak
    dd = evidence["total"]["underwater"]
    by_metric = {}
    for name in METRICS:
        e = evidence["total"]["extremes"][name]
        jump = max(abs(F(e[k][0])) for k in ("worst", "best"))
        by_metric[name] = dict(jump=str(scale * jump), width=str(scale * F(e["widest"][0])))

    def scope_summary(names: tuple[str, ...]) -> Row:
        scopes = [exits["scopes"][v] for v in names]
        return dict(
            rp=str(sum(F(s["rp"]) for s in scopes)),
            **{
                k: sum(s.get(k, 0) for s in scopes)
                for k in ("signals", "completed", "sells", "empty", "taken_over", "pending")
            },
        )

    best = sorted(deltas, reverse=True)
    total = evidence["total"]
    return dict(
        number=row["number"],
        id=row["id"],
        months=n,
        order=row["order"],
        rp=str(rp),
        peak=str(peak),
        peak_sum=row["peak_sum"],
        rate=str(scale * rp / n),
        without_best=str(scale * (rp - best[0]) / n),
        without_five=str(scale * (rp - sum(best[:5])) / n),
        best_day=day(DATES[n] + deltas.index(best[0]) * DAY),
        worst_day=day(DATES[n] + deltas.index(best[-1]) * DAY),
        best=str(best[0]),
        worst=str(best[-1]),
        hold=row["exact_holding"],
        sell_days_pct=str(
            min(F(100 * x["sell_days"], x["days"]) for x in row["venues"].values() if x["days"])
        ),
        active=row["active"],
        possible=row["available"],
        dd=str(scale * F(row["drawdown"])),
        max_underwater_days=max(
            ((d[3] if d[3] is not None else len(deltas)) - d[1] for d in dd), default=0
        ),
        unrecovered=bool(dd and dd[-1][3] is None),
        width=str(max(F(m["width"]) for m in by_metric.values())),
        jump=str(max(F(m["jump"]) for m in by_metric.values())),
        shocks=by_metric,
        coin=dict(sells=exits["coin_sales"], rp=exits["coin_rp"]),
        venue=scope_summary(tuple(VENUES)),
        global_tp=scope_summary(("total",)),
        fills=total["checks"][0]["confirmed"],
        trade_hash=row["trade_hash"],
    )


def _verify_packet(folder: Path, packed: Path) -> list[Row]:
    rows = read_binary(packed, run.sha256(packed))
    masks = _observed()
    details = [audit._extrema(r, masks) for r in rows]
    # One reader per packet. Each audit book independently reconstructs original lots and TP cycles.
    native = {}
    for r, d in zip(rows, details, strict=True):
        n = r["months"]
        days = {
            DATES[n] + x[1][0][0] * DAY
            for m in d["total"]["extremes"].values()
            for k, x in m.items()
            if k in ("low", "high", "best", "worst", "widest")
        }
        d["total"]["price_days"] = sorted(days)
        b = audit._Book(
            DATES[n] + (n // 12) * 365 * DAY,
            days,
            r["delay"],
            "skip",
            r.get("freshness"),
            r.get("tp_level"),
            r.get("exit_cycle"),
        )
        if "detached" in r:
            b.reported = r["detached"][r["id"]]
        native[r["id"]] = b
    audit._audit_packet((folder / "engine/series.bin", native))
    books = tp._packet(folder / "engine")
    require(set(native) == set(books), "different TP and execution books")
    result = []
    for r, d in zip(rows, details, strict=True):
        b = native[r["id"]]
        audit._reconcile(r, d, [(b, 1)])
        d["total"]["events"] = audit._impact(r, d)
        r["month_names"] = sorted({day(t)[:7] for t, _ in r["daily"]["total"]})
        exits = tp.combine(r, books)
        if b.minute is not None:
            exits["minute_wait"] = b.minute.summary()
        summary = _scenario(r, d, exits)
        if b.independent:
            # Empty start, one aggregate SELL closes the whole position.
            entries = sum(v["sell"] for v in r["venues"].values()) + len(b.open)
            additions = sum(v["buy"] for v in r["venues"].values()) - entries
            require(
                additions >= 0 and not (b.strategy.get("first_buy_only_v1") and additions),
                "unmatched entries and fills",
            )
            summary.update(first_buys=entries, grid_additions=additions, open_at_end=len(b.open))
        if "minute_wait" in exits:
            wait = exits["minute_wait"]["total"]
            require(
                wait["filled_positions"]
                == summary["venue"]["sells"] + summary["global_tp"]["sells"],
                "TP fill count differs from the exit wait ledger",
            )
            summary["wait"] = wait
        require(
            summary["fills"] == sum(v["buy"] + v["sell"] for v in r["venues"].values()),
            "unverified fill count",
        )
        result.append(dict(summary=summary, scopes=d, exits=exits))
    return result


def _rank(
    cases: list[Row],
    *,
    minute: bool = False,
    independent: bool = False,
    top: bool = False,
    families: bool = False,
    rolling: tuple[Any, ...] = (),
) -> list[Row]:
    from scripts import stability_minute as current

    arms: tuple[Any, ...] = current.ARMS if minute else ARMS
    ids: Row = current.BY_ID if minute else BY_ID

    if independent:
        from scripts import stability_independent

        require(minute, "independent TP requires minute replay")
        arms, ids = stability_independent.ARMS, stability_independent.BY_ID
        if rolling:
            arms, ids = rolling, {a.config()["id"]: a for a in rolling}
        elif families:
            from scripts import stability_families

            arms, ids = stability_families.ARMS, stability_families.BY_ID
        elif top:
            from scripts import stability_top_leaders

            arms, ids = stability_top_leaders.ARMS, stability_top_leaders.BY_ID
    require(
        len(cases) == 4 * len(arms)
        and {(c["number"], c["months"], c["order"]) for c in cases}
        == {(a.number, n, o) for a in arms for n in (12, 24) for o in ORDERS},
        "wrong set of trajectories",
    )
    table = []
    for a in arms:
        paths = sorted(
            (c for c in cases if c["number"] == a.number), key=lambda x: (x["months"], x["order"])
        )
        require(
            all(
                ids[x["id"]] == a and x["possible"] == (79 if x["months"] == 12 else 150)
                for x in paths
            ),
            "different market coverage or identity",
        )
        rates = [F(x["rate"]) for x in paths]
        complete = all(x["active"] == x["possible"] for x in paths)
        stress = {k: str(max(F(x[k]) for x in paths)) for k in ("dd", "jump", "width", "hold")}
        if families or rolling:
            stress["day_loss_pct"] = str(
                max(max(F(), -100 * F(x["worst"]) / F(x["peak"])) for x in paths)
            )
        if minute:
            waits = [
                F(x["wait"]["mean_minutes"]) for x in paths if x["wait"]["mean_minutes"] is not None
            ]
            stress["wait_days"] = str(max(waits) / 1440) if waits else ""
        for k in ("sell_days_pct", "without_best", "without_five"):
            stress[k] = str(min(F(x[k]) for x in paths))
        table.append(
            dict(
                number=a.number,
                rates=list(map(str, rates)),
                minimum=str(min(rates)),
                passes=min(rates) >= 10 and complete,
                complete=complete,
                coverage=[x["active"] for x in paths],
                duration=max(x["max_underwater_days"] for x in paths),
                **stress,
            )
        )

    # Keep the income gate exact. Among eligible candidates prefer stability,
    # then shorter holding and wider participation. Do not promote a failure.
    def key(x: Row) -> tuple[Any, ...]:
        stability = (
            F(x["dd"]),
            F(x.get("day_loss_pct", 0)),
            F(x["width"]),
            F(x["jump"]),
            x["duration"],
            -F(x["without_best"]),
            -F(x["without_five"]),
            F(x["hold"]),
            minute and not x["wait_days"],
            F(x["wait_days"]) if x.get("wait_days") else F(),
            -F(x["sell_days_pct"]),
        )
        if minute and not independent and not current.ARMS[x["number"] - 1].release:
            return (2, not x["complete"], -F(x["minimum"]), *stability, x["number"])
        if x["passes"]:
            return (0, *stability, -F(x["minimum"]), x["number"])
        return (1, not x["complete"], -F(x["minimum"]), *stability, x["number"])

    return sorted(table, key=key)


def report(root: Path, out: Path, plans: dict[str, Row]) -> None:
    from scripts.stability_drivers import publish as drivers
    from scripts.stability_leader_archive import compare
    from scripts.stability_leader_stats import analyze

    details = []
    with ProcessPoolExecutor(max_workers=8) as pool:
        jobs = [pool.submit(_verify_packet, root / name, out / (name + ".bin")) for name in plans]
        for job in jobs:
            details.extend(job.result())
            status(root, "AUDITING", checked=len(details), trajectories=60)
    cases = [x["summary"] for x in details]
    ranking = _rank(cases)
    save_binary(out / "checks.bin", details)
    save_binary(out / "ranking.bin", dict(cases=cases, ranking=ranking))
    status(root, "ATTRIBUTION", verified_rows=60)
    drivers(root, out, root.parent / "drivers-r10", workers=6)
    status(root, "ANALYSIS", verified_rows=60)
    rows = [
        r for k in plans for r in read_binary(out / (k + ".bin"), run.sha256(out / (k + ".bin")))
    ]
    compare(rows, root, out)
    analyze(rows, out)
    atomic_text(out / "REPORT.md", _report(cases, ranking, rows))


def _num(x: Any, digits: int = 2) -> str:
    return f"{float(F(x)):,.{digits}f}".replace(",", " ").replace(".", ",")


def _line(*cols: Any) -> str:
    return "| " + " | ".join(map(str, cols)) + " |"


def _report(cases: list[Row], ranking: list[Row], rows: list[Row]) -> str:
    outcome = [r for r in ranking if r["passes"]]
    income = [r for r in ranking if F(r["minimum"]) >= 10]
    active = [r for r in ranking if r["complete"]]
    leader = ranking[0]
    label = f"S{leader['number']:02d}"
    lines = [
        "# R10 · 15 одиночных стратегий",
        "",
        f"Средний RP от 10% в четырёх сценариях получили **{len(income)} из 15**. "
        f"Все доступные бирже-месяцы охватили **{len(active)} из 15**. "
        f"Оба условия выполнили **{len(outcome)} из 15**.",
        "",
        (
            f"Среди выполнивших оба условия первым по устойчивости идёт **{label}**."
            if outcome
            else f"Цель не достигнута. Среди стратегий с полным покрытием наибольший "
            f"минимум четырёх результатов у **{label}**."
            if active
            else "Полного покрытия нет."
        ),
        "",
        "В начале каждого периода позиции пусты. Год начинается 1 ноября 2025, два года — "
        "1 ноября 2024. Последний день обоих периодов — 31 октября 2026 UTC. "
        "Прибыльность = 100 × чистый результат всех закрытий с обеими комиссиями / "
        "число месяцев / максимальный одновременный spent. Пик включает себестоимость открытых "
        "покупок. В знаменатель не добавляются комиссии или резерв заявок. "
        "Остатки в конце остаются открытыми. RP может расти при падении Equity.",
        "",
        "## Четыре сценария",
        "",
        "В каждой паре чисел сначала OHLC, затем OLHC. Покрытие — минимум числа активных "
        "бирже-месяцев для каждого периода. Любой BUY или SELL засчитывает месяц с данными.",
        "",
        _line("№", "12 мес., %", "24 мес., %", "Мин., %", "Охват 12", "Охват 24", "Цель"),
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in ranking:
        rates = list(map(_num, r["rates"]))
        lines.append(
            _line(
                f"S{r['number']:02d}",
                " / ".join(rates[:2]),
                " / ".join(rates[2:]),
                _num(r["minimum"], 3),
                f"{min(r['coverage'][:2])}/79",
                f"{min(r['coverage'][2:])}/150",
                "Да" if r["passes"] else "Нет",
            )
        )
    lines.extend(
        [
            "",
            "## Стабильность и оборот средств",
            "",
            "Показаны худшие значения по четырём сценариям. Без 1 дня и без 5 дней — средний RP "
            "после вычитания крупнейших дневных закрытий при прежнем пике spent. Это проверка "
            "зависимости от удачных дней. Она не моделирует сделки заново.",
            "",
            "Просадка Equity измеряется по последовательным оценкам движка. Скачок — наибольшее "
            "изменение от закрытия дня к закрытию. Размах — наибольшее расстояние между максимумом "
            "и минимумом одного дня среди девяти показателей. Все три "
            "величины приведены к пику spent. "
            "Дни ниже пика измеряются по закрытиям Equity, включая незавершённые периоды снижения.",
            "",
            _line(
                "№",
                "Без 1 дня, %",
                "Без 5 дней, %",
                "Просадка, %",
                "Скачок, %",
                "Размах, %",
                "Дни ниже пика",
                "Удержание, сут.",
                "Дни SELL, %",
            ),
            "|---|" + "---:|" * 8,
        ]
    )
    for r in ranking:
        lines.append(
            _line(
                f"S{r['number']:02d}",
                *(_num(r[k]) for k in ("without_best", "without_five", "dd", "jump", "width")),
                r["duration"],
                _num(r["hold"]),
                _num(r["sell_days_pct"]),
            )
        )
    lines.extend(
        [
            "",
            "Среднее время удержания взвешено по стоимости каждой покупки, "
            "от исполнения BUY до SELL или конца окна. Оставшееся время открытых позиций "
            "неизвестно. Дни SELL — минимальная доля дней с продажами среди семи бирж, "
            "в знаменателе только дни с наблюдениями. Ориентиры — 7 суток и 30%.",
            "",
            "## Параметры",
            "",
            "Все проценты целые. Глобальная цель 2%. Вес фиксированный, размер BUY — минимальный "
            "допустимый лот. Срок ограничивает докупки после первого "
            "исполнения. При выходе из рейтинга "
            "указано снижение TP монеты в процентных пунктах. У S15 требуется "
            "подтверждение выхода. "
            "S14 и S15 наследуют проверку глобального сигнала с нулевой "
            "оценкой отсутствующей котировки "
            "и отдельным учётом остатка при ограничении минимальной суммы "
            "SELL. Продажа требует свежей цены.",
            "",
            _line(
                "№",
                "Шаг, %",
                "TP монеты, %",
                "TP биржи, %",
                "Глубина, %",
                "Топ",
                "Проверка, мин",
                "Докупки, сут.",
                "Снижение, п.п.",
                "Места бирж",
            ),
            "|---|" + "---:|" * 8 + "---|",
        ]
    )
    for a in ARMS:
        lines.append(
            _line(
                f"S{a.number:02d}",
                a.step,
                a.coin,
                a.venue,
                a.depth,
                a.top,
                a.review,
                a.age or "Без срока",
                a.lower,
                "Да" if a.number not in (7, 9) else "Нет",
            )
        )
    lines.extend(
        [
            "",
            "S07 и S08 используют полные 15-минутные интервалы. S09 и S10 используют "
            "фактические наблюдения внутри закрытых непустых интервалов без заполнения разрывов. "
            "У всех четырёх сохранены правила выхода годового лидера. При передаче биржевой заявки "
            "глобальному TP её цена сохраняется. У остальных применяется "
            "обновление на общем сигнале "
            "и однократный пересмотр оставшейся заявки через час. "
            "Для исполнения BUY требуется строгое пересечение выставленного уровня. "
            "Пройденные уровни пропускаются.",
            "",
            "## Покрытие и число сделок",
            "",
            "Отдельно для каждого периода и порядка. В ячейках приведены BUY / SELL. "
            "Дни и месяцы без исходных наблюдений исключены из знаменателя. "
            "Состав входных данных — все 5 212 пар с известными правилами. "
            "Рейтинг определяет допуск к новым BUY.",
            "",
        ]
    )
    for n in (12, 24):
        for order in ORDERS:
            subset = sorted(
                [r for r in rows if r["months"] == n and r["order"] == order],
                key=lambda r: r["number"],
            )
            lines.extend(
                [
                    f"### {n} месяцев · {order.upper()}",
                    "",
                    _line("№", *VENUES, "Нет сделок в месяцах с данными"),
                    "|---|" + "---:|" * 7 + "---|",
                ]
            )
            for r in subset:
                venues = r["venues"]
                missed = [
                    f"{v} × {venues[v]['available'] - venues[v]['active']}"
                    for v in VENUES
                    if venues[v]["available"] != venues[v]["active"]
                ]
                lines.append(
                    _line(
                        r["family"],
                        *(f"{venues[v]['buy']} / {venues[v]['sell']}" for v in VENUES),
                        ", ".join(missed) or "—",
                    )
                )
            lines.append("")
    lines.extend(
        [
            "## Проверка исполнения",
            "",
            f"Подтверждено {sum(x['fills'] for x in cases):,} исполнений по 60 сценариям. "
            "Повторные сценарии используют одну историю. Исполнения проверены по исходным свечам, "
            "лотам, торговым правилам и комиссиям. Дневные остатки, RP, "
            "время удержания и события TP "
            "сверены с итогами движка.",
            "",
            "Историческая модель предполагает полное исполнение LIMIT при строгом пересечении. "
            "Для первого входа принята цена текущего наблюдения с учётом шага биржи. "
            "Минутные свечи не дают положения заявки в очереди и фактической глубины рынка. "
            "Модель использует зафиксированные правила пар. Обе последовательности цен условны, "
            "причины рыночных движений из одних свечей установить нельзя.",
            "",
        ]
    )
    return "\n".join(lines)
