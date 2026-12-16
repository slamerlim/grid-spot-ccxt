"""Verify R11 against source candles and compare one-book experiments with R10."""

from __future__ import annotations

import tempfile
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_drivers as drivers
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import DAY, verified
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_stability import status
from scripts.stability_leader_report import _line, _num, _rank, _verify_packet
from scripts.stability_metrics import _cover, collect
from scripts.stability_minute import ARMS, BY_ID, GROUPS, R10_SHA, configurations
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]


def _wait_days(data: Row) -> str | None:
    cost = F(data["filled_cost"]) + F(data["open_cost"])
    area = F(data["filled_cost_ms"]) + F(data["open_cost_ms"])
    require(cost >= 0 and area >= 0 and (cost > 0 or area == 0), "invalid TP waiting time")
    return str(area / cost / DAY) if cost else None


def _blocked(frame: Row, row: Row) -> list[tuple[str, str]]:
    """Report only complete, observed, inactive months covered by a single venue exit."""
    if row["venue_release"]:
        return []
    episodes = frame["aggregate_cycles"]["tp_exit_episodes_v1"]
    global_starts = sorted(e["start_ms"] for e in episodes if e["scope"] == "total")
    periods = frame["performance"]["total"]["monthly"]
    coverage = _cover(row["months"])
    locked = []
    for j, v in enumerate(VENUES):
        activity = row["venues"][v]
        ends = []
        for e in episodes:
            if e["scope"] != v or not e["original"]:
                continue
            start = e["start_ms"]
            end = periods[-1]["end_ms"] if e["remaining"] else e["last_fill_ms"]
            end = min(end, next((t for t in global_starts if t > start), end))
            ends.append((start, end))
        for i, month in enumerate(periods):
            if coverage["observed_day_masks"][i][j] and any(
                a < month["start_ms"] and month["end_ms"] <= b for a, b in ends
            ):
                require(not activity["buy_months"][i], "BUY during full venue lock")
                if not activity["sell_months"][i]:
                    locked.append((v, coverage["months"][i]))
    return locked


def _previous(root: Path) -> tuple[list[Row], Row]:
    src = root.parent / "stability-r10"
    receipt = run.read_json(verified(src / "verified/verified.json", R10_SHA))
    ranking = read_binary(src / "verified/ranking.bin", receipt["files"]["ranking.bin"])
    cases = ranking["cases"]
    require(_rank(cases) == ranking["ranking"], "inconsistent R10 ranking")
    lookup = {(c["id"], c["months"], c["order"]): c for c in cases}
    for name, sha in receipt["receipts"].items():
        folder = src / name
        proof = run.read_json(verified(folder / "verified.json", sha))
        summary = run.read_json(verified(folder / "engine/summary.json", proof["summary_sha256"]))
        n, order, _ = name.split("-")
        for f in engine_results(folder / "engine", summary):
            case = lookup[f["id"], int(n), order]
            require("wait" not in case and f["trade_hash"] == case["trade_hash"], "wrong R10 book")
            case["wait"] = f["aggregate_cycles"]["tp_sell_wait_v1"]["total"]
    require(all("wait" in c for c in cases), "incomplete R10 waits")
    return cases, receipt


def contrasts(cases: list[Row], parents: list[Row]) -> list[Row]:
    old = {(x["number"], x["months"], x["order"]): x for x in parents}
    new = {(x["number"], x["months"], x["order"]): x for x in cases}
    result = []
    for a in ARMS:
        pairs = [(old, a.base.number, a.parent, "parent")]
        if 3 <= a.number <= 6:
            pairs.append((new, a.number + 8, f"M{a.number + 8:02d}", "release"))
        if 8 <= a.number <= 10:
            pairs.append((new, 7, "M07", "parameter"))
        for src, num, other, comparison in pairs:
            for n in (12, 24):
                for order in ORDERS:
                    now, before = new[a.number, n, order], src[num, n, order]
                    diff = {
                        k: str(F(now[k]) - F(before[k]))
                        for k in (
                            "rate",
                            "hold",
                            "dd",
                            "rp",
                            "peak",
                            "sell_days_pct",
                            "without_best",
                        )
                    }
                    x, y = _wait_days(now["wait"]), _wait_days(before["wait"])
                    result.append(
                        dict(
                            arm=a.family,
                            reference=other,
                            comparison=comparison,
                            months=n,
                            order=order,
                            active=now["active"] - before["active"],
                            wait_days=str(F(x) - F(y)) if x and y else None,
                            **diff,
                        )
                    )
    return result


def _packet(folder: Path, out: Path) -> list[Row]:
    n, order, group = folder.name.split("-")
    rows = collect(folder, int(n), order, True, "skip")
    require(
        [r["cids"] for r in rows] == [[c["id"]] for c in configurations(group)],
        "wrong single minute books",
    )
    path = out / (folder.name + ".bin")
    save_binary(path, rows)
    details = _verify_packet(folder, path)
    if group.endswith("hold"):
        summary = run.read_json(folder / "engine/summary.json")
        for frame, row, item in zip(
            engine_results(folder / "engine", summary), rows, details, strict=True
        ):
            require(frame["id"] == row["id"] == item["summary"]["id"], "unexpected TP owner")
            item["summary"]["blocked_months"] = _blocked(frame, row)
    return details


def _drivers(root: Path, out: Path, cases: list[Row], prior: Row) -> None:
    parent = root.parent / "stability-r10/verified/drivers.bin"
    archived = read_binary(parent, prior["files"]["drivers.bin"])["rows"]
    drivers._check(archived, True)
    jobs: list[drivers.Job] = [
        ("r11", root / f"{n}-{o}-{g}", [a.number for a in ARMS if a.group == g], "", "")
        for g in GROUPS
        for n in (12, 24)
        for o in ORDERS
    ]
    rows = sorted(drivers._run(jobs, 8), key=lambda r: (r["arm"], r["months"], r["order"]))
    lookup = {(c["id"], c["months"], c["order"]): c for c in cases}
    for r in rows:
        c = lookup.pop((r["id"], r["months"], r["order"]))
        require(
            c["trade_hash"] == r["trade_hash"]
            and BY_ID[r["id"]].number == r["arm"]
            and all(F(r[k]) == F(c[k]) for k in ("rp", "peak", "peak_sum")),
            "attribution totals or identity differ",
        )
    require(not lookup, "missing driver results")
    drivers._save(out, rows + archived, R10_SHA)


def publish(root: Path, plans: dict[str, Row]) -> None:
    from scripts.stability_minute_stats import analyze

    out = Path(tempfile.mkdtemp(prefix=".analysis-", dir=root))
    status(root, "AUDITING", checked=0, trajectories=56)
    summaries = []
    with ProcessPoolExecutor(max_workers=8) as pool:
        jobs = [pool.submit(_packet, root / name, out) for name in plans]
        for job in jobs:
            summaries.extend(job.result())
            status(root, "AUDITING", checked=len(summaries), trajectories=56)
    cases = [d["summary"] for d in summaries]
    ranking = _rank(cases, minute=True)
    parents, prior = _previous(root)
    matched = contrasts(cases, parents)
    save_binary(out / "checks.bin", summaries)
    save_binary(out / "ranking.bin", dict(cases=cases, ranking=ranking, contrasts=matched))
    status(root, "ATTRIBUTION", verified_rows=len(cases))
    _drivers(root, out, cases, prior)
    status(root, "ANALYSIS", verified_rows=len(cases))
    rows = [
        r
        for name in plans
        for r in read_binary(out / (name + ".bin"), run.sha256(out / (name + ".bin")))
    ]
    index = {(c["id"], c["months"], c["order"]): c for c in cases}
    for r in rows:
        case = index[r["id"], r["months"], r["order"]]
        days = _wait_days(case["wait"])
        r["wait_days"] = float(F(days)) if days is not None else None
    analyze(rows, root, out)
    atomic_text(out / "REPORT.md", report(cases, ranking, matched, rows))
    run.write_json(
        out / "verified.json",
        dict(
            trajectories=len(rows),
            study=run.sha256(root / "study.json"),
            files={f.name: run.sha256(f) for f in out.iterdir() if f.is_file()},
            receipts={k: run.sha256(root / k / "verified.json") for k in plans},
            analysis={p.name: run.sha256(p) for p in Path(__file__).parent.glob("stability_*.py")},
        ),
    )
    out.rename(root / "verified")
    status(
        root,
        "COMPLETE",
        verified_rows=len(rows),
        receipt=run.sha256(root / "verified/verified.json"),
    )


def _table(lines: list[str], *fields: str) -> None:
    lines.extend(["", _line(*fields), "|---|" + "---:|" * (len(fields) - 1)])


def _fmt(x: Any) -> str:
    return "—" if x is None or x == "" else _num(x)


def report(cases: list[Row], ranking: list[Row], matched: list[Row], rows: list[Row]) -> str:
    eligible = [r for r in ranking if ARMS[r["number"] - 1].release]
    passed = [r for r in eligible if r["passes"]]
    full = sum(r["complete"] for r in ranking)
    income = sum(F(r["minimum"]) >= 10 for r in ranking)
    leader = f"M{ranking[0]['number']:02d}"
    lines = [
        "# R11 · Минутный LIMIT SELL после TP",
        "",
        f"Из 14 одиночных стратегий {income} достигли 10% во всех четырёх сценариях. "
        f"Полное покрытие получили {full}. "
        "Для выбора стратегии рассматриваем только M01–M10. M11–M14 измеряют последствия "
        f"блокировки BUY. Среди M01–M10 оба условия выполнили **{len(passed)} из 10**.",
        "",
        f"Первое место по устойчивости среди прошедших проверку заняла **{leader}**."
        if passed
        else "Цель не достигнута. "
        + (
            f"Лучший контроль с полным покрытием — **{leader}**."
            if any(r["complete"] for r in eligible)
            else "Полного покрытия нет."
        ),
        "",
        "Год начинается 1 ноября 2025, два года — 1 ноября 2024. Оба старта с пустыми позициями. "
        "Последний день — 31 октября 2026 UTC. Сначала показан OHLC, затем OLHC. "
        "Средний RP в процентах равен 100 × чистая прибыль всех закрытий с обеими комиссиями "
        "/ число месяцев / одновременный пик себестоимости открытых покупок. "
        "Резерв BUY и повторная комиссия в знаменатель не входят. Открытые позиции "
        "остаются в портфеле.",
    ]
    _table(lines, "№", "12 мес., %", "24 мес., %", "Минимум, %", "Охват 12", "Охват 24", "Цель")
    for r in ranking:
        rates = list(map(_fmt, r["rates"]))
        lines.append(
            _line(
                f"M{r['number']:02d}",
                " / ".join(rates[:2]),
                " / ".join(rates[2:]),
                _num(r["minimum"], 3),
                f"{min(r['coverage'][:2])}/79",
                f"{min(r['coverage'][2:])}/150",
                "Контроль" if not ARMS[r["number"] - 1].release else "Да" if r["passes"] else "Нет",
            )
        )
    lines.extend(
        [
            "",
            "## Устойчивость и занятость средств",
            "",
            "В каждом столбце показан худший результат из четырёх сценариев. "
            "Без лучшего дня и пяти дней — проверка чувствительности RP с исходным пиком spent. "
            "Просадка Equity, размах внутри дня и скачок между закрытиями приведены к пику spent. "
            "Размах и скачок проверены по девяти метрикам портфеля. Длительность снижения измерена "
            "по закрытиям дней. Удержание отсчитывается от каждого BUY, ожидание SELL — от первого "
            "общего TP. Учитываются себестоимость и незакрытые остатки до конца окна. "
            "Дни SELL — минимальная доля дней с продажами среди дней с данными любой из семи бирж.",
            "",
            "Внутридневной диапазон включает переоценку позиции перед продажей. "
            "Используемая движком просадка рассчитана по состояниям после обработки сделок. "
            "Если цена перескочила LIMIT, временная оценка монет может существенно превышать "
            "выручку по выставленной цене. В RP входит только итог исполнения за вычетом расходов.",
        ]
    )
    _table(
        lines,
        "№",
        "Без дня, %",
        "Без пяти, %",
        "Просадка, %",
        "Размах, %",
        "Скачок, %",
        "Дни ниже пика",
        "Удержание, сут.",
        "Ожидание, сут.",
        "Дни SELL, %",
    )
    for r in ranking:
        lines.append(
            _line(
                f"M{r['number']:02d}",
                *(
                    _fmt(r[k])
                    for k in (
                        "without_best",
                        "without_five",
                        "dd",
                        "width",
                        "jump",
                        "duration",
                        "hold",
                        "wait_days",
                        "sell_days_pct",
                    )
                ),
            )
        )
    lines.extend(
        [
            "",
            "## Правила и параметры",
            "",
            "Глобальный TP 2%. На входе все 5 212 пар с известными правилами. "
            "Рейтинг ограничивает новые BUY. "
            "Количество монет в заявке соответствует минимальному допустимому лоту. "
            "После исполнения следующая докупка возможна с новой минуты. Пройденные уровни "
            "пропускаются. "
            "Возраст ограничивает докупки, снижение TP монеты при выходе из рейтинга задано в "
            "процентных пунктах. "
            "Полные интервалы и наблюдаемые интервалы различаются требованием "
            "заполнения всех минут бара.",
            "",
            "Приоритет у глобального TP. В соответствующей области снимаются BUY, для открытых "
            "позиций "
            "выставляется LIMIT SELL по свежей цене с учётом шага и минимальной "
            "суммы. На первой цене "
            "следующей доступной минуты сначала проверяется старый SELL. Заявка меняется, если "
            "изменилась "
            "допустимая цена. Покупки у пар с ожидающей продажей заблокированы. При глобальном TP "
            "свободные пары возвращаются в рейтинг у всех вариантов. Последняя колонка показывает "
            "допуск свободных пар после биржевого TP.",
        ]
    )
    _table(
        lines,
        "№",
        "База",
        "Шаг, %",
        "TP монеты, %",
        "TP биржи, %",
        "Глубина, %",
        "Топ",
        "Минуты",
        "Докупки, сут.",
        "Снижение, п.п.",
        "Места",
        "Интервалы",
        "Возврат BUY",
    )
    for a in ARMS:
        b = a.base
        lines.append(
            _line(
                a.family,
                a.parent,
                b.step,
                b.coin,
                b.venue,
                b.depth,
                b.top,
                b.review,
                b.age or "—",
                b.lower,
                "Да" if a.config()["portfolio_selection_v1"].get("one_per_venue") else "Нет",
                "Полные" if b.group == "complete" else "Наблюдаемые",
                "Сразу" if a.release else "После выхода",
            )
        )
    lines.extend(
        [
            "",
            "## Парные сравнения",
            "",
            "Показано изменение относительно указанного контроля. Сравнение на том же окне "
            "и порядке цен. Сначала OHLC, затем OLHC. Для M03–M06 разница с M11–M14 изолирует "
            "возврат к BUY. У S07–S10 при переходе к глобальному TP сохранялась прежняя цена. "
            "Сравнение с этими родителями включает и изменение цены при таком переходе. "
            "У S01, S02 и S13 раньше был один пересмотр через час. M08–M10 "
            "отличаются от M07 одним параметром.",
        ]
    )
    _table(
        lines,
        "№",
        "Контроль",
        "Δ RP 12, п.п.",
        "Δ RP 24, п.п.",
        "Δ бирже-месяцев 24",
        "Δ ожидания 24, сут.",
        "Δ удержания 24, сут.",
        "Δ просадки 24, п.п.",
    )
    for a in ARMS:
        subset = [m for m in matched if m["arm"] == a.family]
        for ref in dict.fromkeys(x["reference"] for x in subset):
            pair = [m for m in subset if m["reference"] == ref]

            def delta(k: str, n: int = 24, pair: list[Row] = pair) -> str:
                return " / ".join(_fmt(m[k]) for m in pair if m["months"] == n)

            lines.append(
                _line(
                    a.family,
                    ref,
                    delta("rate", 12),
                    delta("rate"),
                    delta("active"),
                    delta("wait_days"),
                    delta("hold"),
                    delta("dd"),
                )
            )
    lines.extend(
        [
            "",
            "## Скорость LIMIT SELL",
            "",
            "От первого общего TP до исполнения. Медиана, 95-й процентиль и максимум "
            "по исполненным "
            "позициям. "
            "Доли исполнения за указанный срок считаются от всех затронутых позиций, включая "
            "остающиеся "
            "открытыми. Срок последних ограничен концом окна. Переход под глобальный "
            "TP не обнуляет "
            "время. "
            "Минуты ожидания по причинам суммируются по позициям и учитывают только полные минуты. "
            "Минимум означает, что минимальная сумма продажи поднимала LIMIT выше "
            "цены с учётом шага. Две последние колонки показывают фактические покупки на той же "
            "бирже, где после этой точки оставался хотя бы один SELL общего выхода. При переходе "
            "к глобальному выходу покупка учитывается один раз. В R11 до завершения выхода "
            "новый TP того же уровня в этой области ещё заблокирован.",
        ]
    )
    _table(
        lines,
        "№",
        "Мес.",
        "Путь",
        "SELL",
        "Осталось",
        "Перестановки",
        "Медиана, мин",
        "P95, мин",
        "Макс., мин",
        "≤1 мин, %",
        "≤1 ч, %",
        "≤24 ч, %",
        "Среднее закрытых, мин",
        "Среднее всех, мин",
        "Минимум, мин",
        "Пропуск, мин",
        "Нет пересечения, мин",
        "BUY при биржевом выходе",
        "BUY при глобальном выходе",
    )
    for c in sorted(cases, key=lambda c: (c["number"], c["months"], c["order"])):
        w = c["wait"]
        lines.append(
            _line(
                f"M{c['number']:02d}",
                c["months"],
                c["order"].upper(),
                w["filled_positions"],
                w["open_positions"],
                w["periodic_replacements"],
                *(
                    _fmt(w[k])
                    for k in (
                        "p50_minutes",
                        "p95_minutes",
                        "max_minutes",
                        "within_1m_pct",
                        "within_1h_pct",
                        "within_24h_pct",
                        "closed_mean_minutes",
                        "mean_minutes",
                    )
                ),
                w["minimum_minutes"],
                w["missing_minutes"],
                w["no_cross_minutes"],
                w["buys_during_venue_exit"],
                w["buys_during_global_exit"],
            )
        )
    venue_tables(lines, rows)
    lines.extend(
        [
            "",
            "## Полные месяцы блокировки биржи",
            "",
            "У M11–M14 охват измерен по тем же правилам, что у M03–M06. Выделены месяцы с данными "
            "и без единой сделки, когда новые BUY были заблокированы от начала до конца месяца. "
            "Глобальный TP прекращает блокировку биржи. Месяц на двух биржах учтён дважды.",
        ]
    )
    _table(lines, "№", "Мес.", "Путь", "Без сделок", "Из них с блокировкой", "Биржи")
    for c in sorted(cases, key=lambda r: (r["number"], r["months"], r["order"])):
        if "blocked_months" not in c:
            continue
        locks = [venue for venue, _ in c["blocked_months"]]
        lines.append(
            _line(
                f"M{c['number']:02d}",
                c["months"],
                c["order"].upper(),
                c["possible"] - c["active"],
                len(locks),
                ", ".join(f"{v} × {locks.count(v)}" for v in VENUES if v in locks) or "—",
            )
        )
    lines.extend(
        [
            "",
            "## Ограничения",
            "",
            f"Независимо проверено {sum(c['fills'] for c in cases):,} исполнений по 56 сценариям. "
            "Обе последовательности цен условны. Модель предполагает полную продажу при первом "
            "строгом пересечении LIMIT. Равенство цены не даёт исполнения. "
            "Минутные свечи не подтверждают "
            "объём ликвидности, очередь заявок и фактические сроки исполнения. "
            "Сроки в пределах свечи отражают порядок модельных фаз. "
            "Доступные правила пар зафиксированы для всего периода.",
            "",
        ]
    )
    return "\n".join(lines)


def venue_tables(lines: list[str], rows: list[Row]) -> None:
    lines += [
        "",
        "## Торговля по биржам",
        "",
        "В ячейках BUY / SELL. Учитываются только исполнения и только месяцы с данными. "
        "Подробнее о сигналах, завершённых выходах и причинах движений — в разделе экстремумов.",
    ]
    for n in (12, 24):
        masks = _cover(n)
        for order in ORDERS:
            lines.extend(["", f"### {n} месяцев · {order.upper()}"])
            _table(lines, "№", *VENUES, "Нет сделок в месяцах с данными")
            for r in sorted(
                (v for v in rows if (v["months"], v["order"]) == (n, order)),
                key=lambda x: x["number"],
            ):
                cells = r["venues"]
                missed = []
                for j, v in enumerate(VENUES):
                    m = cells[v]
                    gaps = [
                        k
                        for k, mask, b, s in zip(
                            masks["months"],
                            masks["observed_day_masks"],
                            m["buy_months"],
                            m["sell_months"],
                            strict=True,
                        )
                        if mask[j] and not (b or s)
                    ]
                    require(len(gaps) == m["available"] - m["active"], "coverage discrepancy")
                    if gaps:
                        missed.append(f"{v} × {len(gaps)}")
                lines.append(
                    _line(
                        r["family"],
                        *(f"{cells[v]['buy']} / {cells[v]['sell']}" for v in VENUES),
                        ", ".join(missed) or "—",
                    )
                )
