"""Cross-check each R12 ledger and compare to the same strategy with serialized TP."""

from __future__ import annotations

import tempfile
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_drivers as drivers
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import read_binary, save_binary
from scripts.run_stability import status
from scripts.stability_independent import ARMS, BY_ID, configurations
from scripts.stability_leader_report import _line, _num, _rank, _verify_packet
from scripts.stability_metrics import collect
from scripts.stability_minute_report import _fmt, _table, _wait_days, venue_tables
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]


def packet(
    folder: Path, out: Path, top: bool = False, families: bool = False, rolling: bool = False
) -> list[Row]:
    from scripts import stability_families
    from scripts import stability_top_leaders as leaders

    expected = leaders.configurations if top else configurations
    if families:
        expected = stability_families.configurations
    if rolling:
        from scripts.stability_search import SearchPanel

        expected = SearchPanel(folder.parent).configurations
    n, order, group = folder.name.split("-")
    rows = collect(folder, int(n), order, "skip")
    require(
        [r["cids"] for r in rows] == [[c["id"]] for c in expected(group)],
        "wrong independent TP books",
    )
    path = out / (folder.name + ".bin")
    save_binary(path, rows)
    details = _verify_packet(folder, path)
    for detail in details:
        c, scopes = detail["summary"], detail["exits"]["scopes"]
        for key, owners in (("venue", VENUES), ("global_tp", ("total",))):
            for metric in ("older_sells", "pending_owned", "overlap_signals"):
                c[key][metric] = sum(scopes[v].get(metric, 0) for v in owners)
        require(
            c["global_tp"]["pending_owned"] + c["venue"]["pending_owned"]
            == c["wait"]["open_positions"],
            "unowned or duplicate pending SELL",
        )
    return details


def matched(cases: list[Row], controls: list[Row]) -> list[Row]:
    ref = {(c["number"], c["months"], c["order"]): c for c in controls}
    require(len(ref) == len(controls) == 56, "incomplete R11 controls")
    pairs = []
    for c in sorted(cases, key=lambda c: (c["number"], c["months"], c["order"])):
        k = c["number"], c["months"], c["order"]
        old = ref[k]
        require(
            c["id"] == old["id"] + "-independent" and c["possible"] == old["possible"],
            "wrong reference configuration or calendar",
        )
        effect = {
            key: str(F(c[key]) - F(old[key]))
            for key in ("rate", "peak", "hold", "dd", "rp", "sell_days_pct", "without_best")
        }
        pairs.append(
            dict(
                number=k[0],
                months=k[1],
                order=k[2],
                active=c["active"] - old["active"],
                venue=c["venue"]["signals"] - old["venue"]["signals"],
                global_tp=c["global_tp"]["signals"] - old["global_tp"]["signals"],
                **effect,
            )
        )
    return pairs


def report(
    cases: list[Row],
    ranking: list[Row],
    effects: list[Row],
    rows: list[Row],
    attribution: list[Row],
) -> str:
    passed = sum(r["passes"] for r in ranking)
    full = sum(r["complete"] for r in ranking)
    leader = f"N{ranking[0]['number']:02d}"
    lines = [
        "# R12 · Независимые циклы TP",
        "",
        f"Порог 10% в четырёх сценариях и полное покрытие выполнили **{passed} из 10**. "
        f"На всех биржах во все доступные месяцы торговали **{full} из 10**.",
        "",
        f"Лидер по устойчивости среди прошедших оба условия — **{leader}**."
        if passed
        else f"Цель не достигнута. Лучший минимум RP при полном покрытии у **{leader}**."
        if full
        else "Ни одна стратегия не обеспечила полное покрытие.",
        "",
        "Чистый RP всех закрытий с обеими комиссиями делим на 12 или 24 и на максимальный "
        "одновременный spent. В знаменатель входят открытые покупки, в том числе с ожидающим SELL. "
        "Проценты даны в порядке OHLC / OLHC. Старт с нуля 1 ноября 2025 или 2024 года, "
        "окончание 31 октября 2026 UTC. Все 5 212 пар с известными правилами входят в расчёт.",
    ]
    _table(lines, "№", "12 мес., %", "24 мес., %", "Минимум, %", "Охват 12", "Охват 24", "Цель")
    for r in ranking:
        rates = list(map(_fmt, r["rates"]))
        lines.append(
            _line(
                f"N{r['number']:02d}",
                " / ".join(rates[:2]),
                " / ".join(rates[2:]),
                _num(r["minimum"], 3),
                f"{min(r['coverage'][:2])}/79",
                f"{min(r['coverage'][2:])}/150",
                "Да" if r["passes"] else "Нет",
            )
        )
    lines += [
        "",
        "## Что изменилось",
        "",
        "На общей точке сначала исполняются ранее выставленные ордера. Приоритет у глобального TP. "
        "При сигнале снимаются BUY и выставляются LIMIT SELL по доступной цене с учётом шага и "
        "минимума биржи. Старая заявка имеет приоритет на первой цене новой минуты. Если она "
        "осталась и допустимая цена изменилась, её заменяем. Для исполнения требуется следующее "
        "строгое пересечение. На пропуске исполнений нет.",
        "",
        "Новый цикл начинается сразу на свободных парах. Пара со старым SELL ждёт продажи. "
        "Её купленные монеты и себестоимость по-прежнему заняты. Её прибыль учитывается в RP "
        "один раз и не запускает следующий TP того же уровня. Глобальный TP может принять "
        "остаток биржевого выхода. Время ожидания отсчитывается от первого сигнала.",
        "",
        "## Параметры",
        "",
        "Глобальный TP 2%. В рейтинге используется фиксированный размер минимального лота. "
        "Лимитные докупки исполняются при строгом пересечении выставленного уровня. "
        "Снижение TP монеты при выходе из рейтинга указано в процентных пунктах.",
    ]
    _table(
        lines,
        "№",
        "Шаг, %",
        "TP монеты, %",
        "TP биржи, %",
        "Глубина, %",
        "Топ",
        "Обновление, мин",
        "Докупки, дней",
        "Снижение",
        "Резерв мест",
        "Интервалы",
    )
    for a in ARMS:
        b = a.base
        lines.append(
            _line(
                a.family,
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
            )
        )
    lines.extend(
        [
            "",
            "## Влияние независимых циклов относительно R11",
            "",
            "Каждый N сравнивается с M того же номера в том же окне и порядке цен. "
            "Рост просадки и времени удержания нежелателен.",
        ]
    )
    _table(
        lines,
        "Пара",
        "Мес.",
        "Цены",
        "Δ RP, п.п.",
        "Δ RP за период",
        "Δ пик spent",
        "Δ просадка, п.п.",
        "Δ удержание, сут.",
        "Δ бирже-месяцы",
        "Δ биржевых TP",
        "Δ глобальных TP",
    )
    for e in effects:
        num = e["number"]
        lines.append(
            _line(
                f"M{num:02d} → N{num:02d}",
                e["months"],
                e["order"].upper(),
                *(_num(e[k], 3) for k in ("rate", "rp", "peak", "dd", "hold")),
                e["active"],
                e["venue"],
                e["global_tp"],
            )
        )
    lines.extend(
        [
            "",
            "## Устойчивость",
            "",
            "Худшие значения по четырём расчётам. Из RP удалён лучший день или пять лучших дней "
            "при прежнем пике spent. Размах и скачок по девяти рядам приведены к пику spent. "
            "Удержание включает открытые покупки до конца окна, взвешенные по стоимости. "
            "Доля дней SELL считается по самой редко продающей бирже среди дней с данными.",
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
        "Ожидание SELL, сут.",
        "Дни SELL, %",
    )
    for r in ranking:
        lines.append(
            _line(
                f"N{r['number']:02d}",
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
            "## Исполнение после TP",
            "",
            "В каждой паре чисел сначала биржа, затем портфель. Повторный TP означает сигнал, "
            "пока есть предыдущий непроданный остаток того же уровня. Поздний SELL исполнен "
            "после следующего сигнала. Доли учитывают ожидающие позиции в знаменателе. "
            "BUY считаются на той же бирже, где после этой точки продолжал ждать другой SELL.",
        ]
    )
    _table(
        lines,
        "№",
        "Мес.",
        "Цены",
        "Сигналы",
        "Повторные TP",
        "Законченные выходы",
        "SELL",
        "Поздние SELL",
        "Остатки",
        "BUY во время выхода",
        "Медиана, мин",
        "≤1 мин, %",
        "≤1 ч, %",
        "Перестановки",
    )
    for c in sorted(cases, key=lambda c: (c["number"], c["months"], c["order"])):
        w = c["wait"]
        lines.append(
            _line(
                f"N{c['number']:02d}",
                c["months"],
                c["order"].upper(),
                *(
                    f"{c['venue'][k]} / {c['global_tp'][k]}"
                    for k in (
                        "signals",
                        "overlap_signals",
                        "completed",
                        "sells",
                        "older_sells",
                        "pending_owned",
                    )
                ),
                f"{w['buys_during_venue_exit']} / {w['buys_during_global_exit']}",
                *(_fmt(w[k]) for k in ("p50_minutes", "within_1m_pct", "within_1h_pct")),
                w["periodic_replacements"],
            )
        )
    venue_tables(lines, rows)
    lines.extend(
        [
            "",
            "## Когда для нового TP не хватает котировок",
            "",
            "Показана первая минута после последней свечи открытой позиции, если она до конца "
            "периода требовалась для проверки TP. Новый сигнал в указанной области с этой даты "
            "невозможен. Это не доказывает, что без пропуска цель была бы достигнута. "
            "Последние две колонки показывают фактическую торговлю после исчезновения цены. "
            "Новый TP того же уровня не требует цены по уже выходящим позициям.",
        ]
    )
    _table(lines, "№", "Мес.", "Цены", "Область", "Пара", "Нет свечей с UTC", "BUY", "SELL")
    for item in sorted(attribution, key=lambda d: (d["arm"], d["months"], d["order"])):
        for scope, gap in sorted(item["terminal_gaps"].items()):
            at = datetime.fromtimestamp(gap["since"] // 1000, UTC)
            lines.append(
                _line(
                    f"N{item['arm']:02d}",
                    item["months"],
                    item["order"].upper(),
                    "Портфель" if scope == "total" else scope,
                    gap["symbol"],
                    at.strftime("%Y-%m-%d %H:%M"),
                    gap["buy"],
                    gap["sell"],
                )
            )
    lines.extend(
        [
            "",
            "## Ограничения",
            "",
            "Минутные свечи не показывают очередь, спред и объём на уровне заявки. Здесь "
            "принято полное исполнение по LIMIT при строгом пересечении без задержки. "
            "Наблюдаемая частота TP зависит от порядка цен и наличия цен всех активных позиций. "
            "RP не отражает переоценку непроданных остатков.",
        ]
    )
    return "\n".join(lines) + "\n"


def publish(
    root: Path,
    plans: dict[str, Row],
    parent: str,
    *,
    top: bool = False,
    families: bool = False,
    iteration: int = 0,
) -> None:
    from scripts import stability_families
    from scripts import stability_top_leaders as leaders
    from scripts.stability_minute_stats import analyze_independent

    arms: tuple[Any, ...] = leaders.ARMS if top else ARMS
    ids: Row = leaders.BY_ID if top else BY_ID
    if families:
        require(not top, "multiple replay rosters")
        arms, ids = stability_families.ARMS, stability_families.BY_ID
    if iteration:
        from scripts.stability_search import SearchPanel

        search = SearchPanel(root)
        arms, ids = search.ARMS, search.BY_ID
        require(not (top or families) and arms[0].iteration == iteration, "wrong rolling iteration")
    count = 4 * len(arms)
    out = Path(tempfile.mkdtemp(prefix=".analysis-", dir=root))
    status(root, "AUDITING", checked=0, trajectories=count)
    details = []
    with ProcessPoolExecutor(max_workers=8) as pool:
        jobs = [
            pool.submit(packet, root / name, out, top, families, bool(iteration)) for name in plans
        ]
        for job in jobs:
            details.extend(job.result())
            status(root, "AUDITING", checked=len(details), trajectories=count)
    cases = [d["summary"] for d in details]
    ranking = _rank(
        cases,
        minute=True,
        independent=True,
        top=top,
        families=families,
        rolling=arms if iteration else (),
    )
    previous_index = 13 if families else 12 if top else 11
    previous_dir = (
        f"stability-i{iteration - 1:02d}"
        if iteration > 1
        else "stability-r14"
        if iteration
        else f"stability-r{previous_index}"
    )
    old = root.parent / previous_dir / "verified"
    proof = run.read_json(verified(old / "verified.json", parent))
    previous = read_binary(old / "ranking.bin", proof["files"]["ranking.bin"])
    effects = [] if top or families or iteration else matched(cases, previous["cases"])
    save_binary(out / "checks.bin", details)
    save_binary(out / "ranking.bin", dict(cases=cases, ranking=ranking, contrasts=effects))
    status(root, "ATTRIBUTION", verified_rows=len(cases))
    tasks: list[drivers.Job] = [
        (
            f"i{iteration:02d}" if iteration else f"r{previous_index + 1}",
            root / name,
            [a.number for a in arms if a.group == name.split("-")[-1]],
            "",
            "",
        )
        for name in plans
    ]
    attribution = drivers._run(tasks, 8)
    lookup = {(c["id"], c["months"], c["order"]): c for c in cases}
    for d in attribution:
        c = lookup.pop((d["id"], d["months"], d["order"]))
        require(
            c["trade_hash"] == d["trade_hash"]
            and ids[d["id"]].number == d["arm"]
            and all(F(c[k]) == F(d[k]) for k in ("rp", "peak", "peak_sum")),
            "unverified driver totals",
        )
    require(not lookup, "missing scenario attribution")
    drivers._save(out, attribution, parent)
    status(root, "ANALYSIS", verified_rows=len(cases))
    rows = [
        r
        for name in plans
        for r in read_binary(out / (name + ".bin"), run.sha256(out / (name + ".bin")))
    ]
    for row in rows:
        w = _wait_days(
            next(
                c["wait"]
                for c in cases
                if c["id"] == row["id"]
                and c["months"] == row["months"]
                and c["order"] == row["order"]
            )
        )
        row["wait_days"] = float(F(w)) if w is not None else None
    if iteration:
        from scripts.stability_search_report import analyze_search

        text = analyze_search(root, out, rows, cases, ranking, parent)
    elif families:
        from scripts.stability_family_report import analyze

        text = analyze(root, out, rows, cases, ranking, parent)
    elif top:
        from scripts.stability_top_stats import analyze_top

        analyze_top(rows, root, out, parent)
        text = leaders.report(cases, ranking, previous, rows)
    else:
        analyze_independent(rows, root, out, parent)
        text = report(cases, ranking, effects, rows, attribution)
    atomic_text(out / "REPORT.md", text)
    run.write_json(
        out / "verified.json",
        dict(
            trajectories=len(rows),
            study=run.sha256(root / "study.json"),
            files={p.name: run.sha256(p) for p in out.iterdir() if p.is_file()},
            receipts={name: run.sha256(root / name / "verified.json") for name in plans},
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
