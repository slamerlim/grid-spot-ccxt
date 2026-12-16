"""Independently reconcile completed venue-seat replays and publish the comparison."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.global_tp_release_report import fmt
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.run_global_tp_release import EXPECTED, ORDERS, read_binary, save_binary
from scripts.run_venue_seats import GROUPS, PARENT, RELEASE, SEATS
from scripts.top_cadence_report import atomic_text, slice_rp

Row = dict[str, Any]
LABELS = {
    "A": "Общий топ-10",
    "B": "Места бирж внутри топ-10",
    "C": "Общий топ-10 и досрочный возврат к BUY",
    "D": "Места бирж и досрочный возврат к BUY",
}
VENUES = dict(
    bingx="BingX", bitfinex="Bitfinex", gate="Gate", htx="HTX", kucoin="KuCoin", okx="OKX", xt="XT"
)


def principal_and_time(metrics: Row, balance: Row) -> tuple[F, F]:
    # At the agreed quote fee of 1/500, 500 * fees is all BUY and SELL turnover.
    # Subtract signed gross realized profit and add remaining cost to recover twice all BUYs.
    principal = (500 * F(metrics["fees"]) - F(metrics["realized_gross"]) + F(metrics["spent"])) / 2
    minutes = F(balance["spent_mean"]) * balance["minutes"]
    require(
        principal >= F(metrics["spent"]) >= 0
        and minutes >= 0
        and bool(principal) == bool(metrics["buy_count"]),
        "invalid principal or occupied time",
    )
    return principal, minutes


def summarize_frame(frame: Row, money: Row, coverage: Row, release: bool) -> Row:
    calendar = coverage["months"]
    total, risk = frame["total"], frame["portfolio_selection"]
    require(
        len(calendar) == len(set(calendar)) == 24 and [m[0] for m in money["monthly"]] == calendar,
        "wrong replay calendar",
    )
    principal, sampled_minutes = principal_and_time(total, frame["balances"]["total"])
    event_minutes = F(risk["inventory_cost_minutes"])
    require(
        principal > 0 and abs(event_minutes - sampled_minutes) <= principal,
        "event and calendar holding times differ by over one minute per invested unit",
    )
    costs = risk["end_positions"]
    require(
        len(costs) == len({p["asset_id"] for p in costs}) == money["open_positions"]
        and sum((F(p["cost"]) for p in costs), F()) == F(total["spent"]),
        "open inventory differs",
    )
    venues: Row = {}
    for vm, bal, perf, cycle in zip(
        frame["venues"],
        frame["balances"]["venues"],
        frame["performance"]["venues"],
        frame["aggregate_cycles"]["venues"],
        strict=True,
    ):
        venue = vm["venue"]
        require(
            venue == bal["venue"] == perf["venue"] == cycle["venue"] and venue not in venues,
            "contradictory venue identity",
        )
        vp, minutes = principal_and_time(vm, bal)
        actual: Row = {}
        for month in perf["monthly"]:
            label = datetime.fromtimestamp(month["start_ms"] // 1000, UTC).strftime("%Y-%m")
            net = F(month["net_profit_closed"]) - F(month["net_loss_closed"])
            require(
                label in calendar
                and label not in actual
                and net
                == F(month["realized_gross"])
                - F(month["fees"])
                + (F(month["spent"]) - F(month["spent_open"])) / 500,
                "venue month or closed RP mismatch",
            )
            actual[label] = [month["buy_count"], month["sell_count"], str(net)]
        months = []
        for label, availability in zip(calendar, coverage["venues"][venue], strict=True):
            buys, sells, net = actual.get(label, (0, 0, "0"))
            raw_records = availability[0]
            require(
                min(buys, sells) >= 0 and (raw_records or buys + sells == 0),
                "trade without a source observation",
            )
            months.append([raw_records, buys, sells, net])
        venue_rp = sum((F(m[3]) for m in months), F())
        require(
            sum(m[1] for m in months) == vm["buy_count"]
            and sum(m[2] for m in months) == vm["sell_count"]
            and venue_rp == F(vm["realized_gross"]) - F(vm["fees"]) + F(vm["spent"]) / 500,
            "venue transactions do not reconcile",
        )
        open_here = [p for p in costs if p["venue"] == venue]
        require(
            len(open_here) == cycle["open_positions"]
            and sum((F(p["cost"]) for p in open_here), F()) == F(vm["spent"]),
            "venue inventory differs",
        )
        if release:
            pending = cycle["pending_venue_positions"]
            require(
                0 <= pending <= len(open_here) - cycle["pending_original_positions"]
                and bool(pending) == cycle["exiting"],
                "venue exit ownership differs",
            )
        venues[venue] = dict(
            months=months,
            active=sum(m[1] + m[2] > 0 for m in months),
            available=sum(m[0] > 0 for m in months),
            buys=vm["buy_count"],
            sells=vm["sell_count"],
            rp=str(venue_rp),
            principal=str(vp),
            principal_minutes=str(minutes),
            days=str(minutes / vp / 1440) if vp else None,
            share=str(100 * minutes / sampled_minutes) if sampled_minutes else None,
            open=len(open_here),
            spent=vm["spent"],
        )
    require(
        set(venues) == set(VENUES)
        and sum(F(v["principal"]) for v in venues.values()) == principal
        and sum(F(v["principal_minutes"]) for v in venues.values()) == sampled_minutes,
        "capital by venue differs",
    )
    total_months = frame["performance"]["total"]["monthly"]
    for i, m in enumerate(total_months):
        require(
            sum(v["months"][i][1] for v in venues.values()) == m["buy_count"]
            and sum(v["months"][i][2] for v in venues.values()) == m["sell_count"]
            and sum(F(v["months"][i][3]) for v in venues.values()) == F(money["monthly"][i][1]),
            "portfolio month disagrees with venues",
        )

    def activity(start: int, end: int) -> Row:
        columns = [[v["months"][i] for v in venues.values()] for i in range(start, end)]
        return dict(
            coverage=sum(bool(x[1] + x[2]) for month in columns for x in month),
            possible=sum(bool(x[0]) for month in columns for x in month),
            all_seven=sum(all(x[1] + x[2] for x in month) for month in columns),
            seven_possible=sum(all(x[0] for x in month) for month in columns),
        )

    annual = {}
    for year, start in (("2024-11", 0), ("2025-11", 12)):
        end = start + 12
        annual[year] = dict(
            **slice_rp(money["monthly"][start:end]),
            **activity(start, end),
            buys=sum(m["buy_count"] for m in total_months[start:end]),
            sells=sum(m["sell_count"] for m in total_months[start:end]),
            spent_open=total_months[start]["spent_open"],
            spent_end=total_months[end - 1]["spent"],
        )
    require(
        F(annual["2024-11"]["spent_end"]) == F(annual["2025-11"]["spent_open"])
        and sum(F(y["rp"]) for y in annual.values()) == F(money["rp"]),
        "calendar split lost inventory or RP",
    )
    last_minute = frame["balances"]["total"]["end_ms"] // 60_000 - 1
    stale = [p for p in costs if p["last_mark_ms"] // 60_000 < last_minute]
    largest = max(venues, key=lambda v: F(venues[v]["share"]))
    return dict(
        money=money,
        venues=venues,
        years=annual,
        **activity(0, 24),
        worst_venue_coverage=str(min(F(v["active"], v["available"]) for v in venues.values())),
        largest=largest,
        largest_share=venues[largest]["share"],
        principal=str(principal),
        event_principal_minutes=str(event_minutes),
        days=str(event_minutes / principal / 1440),
        open=len(costs),
        spent=total["spent"],
        stale=len(stale),
        stale_cost=str(sum((F(p["cost"]) for p in stale), F())),
    )


def compare(cases: Row) -> Row:
    ranking: Row = {}
    for arm in LABELS:
        paths = [cases[arm][o] for o in ORDERS]
        ranking[arm] = dict(
            rp=str(min(F(p["money"]["pct"]) for p in paths)),
            days=str(max(F(p["days"]) for p in paths)),
            coverage=min(p["coverage"] for p in paths),
            worst_venue_coverage=str(min(F(p["worst_venue_coverage"]) for p in paths)),
            largest_share=str(max(F(p["largest_share"]) for p in paths)),
            target=all(F(p["money"]["pct"]) >= 10 for p in paths),
            trading_each_available_month=all(p["coverage"] == p["possible"] for p in paths),
        )

    def objectives(arm: str) -> tuple[F, ...]:
        v = ranking[arm]
        return (
            F(v["rp"]),
            -F(v["days"]),
            F(v["coverage"]),
            F(v["worst_venue_coverage"]),
            -F(v["largest_share"]),
        )

    frontier = []
    for arm in LABELS:
        x = objectives(arm)
        if not any(
            (y := objectives(other)) != x and all(b >= a for a, b in zip(x, y, strict=True))
            for other in LABELS
        ):
            frontier.append(arm)
    return dict(worst_order=ranking, frontier=frontier)


def write_reports(root: Path, cases: Row, coverage: Row, comparison: Row) -> None:
    lines = [
        "# Двухлетнее сравнение распределения десяти мест по биржам",
        "",
        "Ноябрь 2024 — октябрь 2026 UTC, пустой старт, 5 212 спотовых пар семи бирж. "
        "Первое значение соответствует O→H→L→C, второе — O→L→H→C. "
        "Средний месячный RP равен сумме прибыльных и убыточных закрытий после обеих комиссий, "
        "делённой на 24 и на максимальный одновременный spent.",
        "",
        "Шаг сетки 5%, TP позиции 8%, биржи 5%, портфеля 2%, глубина 60%. "
        "Рейтинг обновляется раз в час по ценам непустых получасовых интервалов. "
        "В B и D сначала выбирается одна биржа на актив. Затем лучший оставшийся актив каждой "
        "представленной биржи получает место внутри десятки. Дальше действует общий рейтинг. "
        "Покупки и продажи исполняются по исследовательской модели LIMIT при наличии цены. "
        "Открытые позиции закрываются только по TP.",
        "",
        "| Вариант | Средний RP, % | Средний RP в месяц, USDT | Пик spent | Удержание, дней | "
        "Активные сочетания биржи и месяца из 150 | Месяцы с торговлей на всех семи из 7 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]

    def pair(values: list[Any], financial: bool = False) -> str:
        return " / ".join(fmt(x) if financial else str(x) for x in values)

    for arm, label in LABELS.items():
        v = [cases[arm][o] for o in ORDERS]
        cells = [pair([p["money"][k] for p in v], True) for k in ("pct", "mean_rp", "peak_spent")]
        cells += [
            pair([p["days"] for p in v], True),
            pair([p["coverage"] for p in v]),
            pair([p["all_seven"] for p in v]),
        ]
        lines.append("| " + " | ".join([f"{arm} · {label}", *cells]) + " |")
    lines.extend(
        [
            "",
            "Цель 10% в обоих порядках достигнута у "
            + str(sum(v["target"] for v in comparison["worst_order"].values()))
            + " из 4 вариантов. "
            "Варианты, у которых есть преимущество хотя бы по одному из критериев при попарном "
            "сравнении с остальными, с учётом равных результатов — "
            + ", ".join(comparison["frontier"])
            + ".",
            "",
            "## Как меняются результаты при переключении одного правила",
            "",
            "| Сравнение | Изменение RP, п. п. | Изменение срока, дней | "
            "Изменение числа активных сочетаний биржи и месяца |",
            "|---|---:|---:|---:|",
        ]
    )
    for left, right, what in (
        ("A", "B", "места бирж"),
        ("C", "D", "места при досрочном возврате"),
        ("A", "C", "досрочный возврат"),
        ("B", "D", "досрочный возврат с местами"),
    ):
        p, q = [cases[left][o] for o in ORDERS], [cases[right][o] for o in ORDERS]
        cols = [
            pair(
                [F(b["money"]["pct"]) - F(a["money"]["pct"]) for a, b in zip(p, q, strict=True)],
                True,
            ),
            pair([F(b["days"]) - F(a["days"]) for a, b in zip(p, q, strict=True)], True),
            pair([b["coverage"] - a["coverage"] for a, b in zip(p, q, strict=True)]),
        ]
        lines.append("| " + " | ".join([f"{left} → {right}, {what}", *cols]) + " |")
    lines.extend(
        [
            "",
            "## Занятые средства и открытые позиции",
            "",
            "| Вариант | BUY | SELL | Крупнейшая биржа и доля вложений по времени | "
            "Открыто на конец | Конечный spent | Открытых без цены в последнюю минуту |",
            "|---|---:|---:|---|---:|---:|---:|",
        ]
    )
    for arm in LABELS:
        v = [cases[arm][o] for o in ORDERS]
        cols = [pair([p["money"][k] for p in v]) for k in ("buys", "sells")]
        cols += [
            pair([f"{VENUES[p['largest']]} {fmt(p['largest_share'])}%" for p in v]),
            pair([p["open"] for p in v]),
            pair([p["spent"] for p in v], True),
            pair([p["stale"] for p in v]),
        ]
        lines.append("| " + " | ".join([arm, *cols]) + " |")
    lines.extend(
        [
            "",
            "Среднее удержание взвешено по стоимости каждой покупки. Считается всё календарное "
            "время до продажи или конца исследования, включая пропуски. "
            "Доли бирж рассчитаны по вложенной сумме за каждую минуту.",
            "",
            "## Годы одного непрерывного прогона",
            "",
            "| Начало года | Вариант | Средний месячный RP от пика своего года, % | "
            "RP за год | Пик spent года | BUY | SELL | Активные сочетания / доступные |",
            "|---|---|---:|---:|---:|---:|---:|---|",
        ]
    )
    for year in ("2024-11", "2025-11"):
        for arm in LABELS:
            v = [cases[arm][o]["years"][year] for o in ORDERS]
            cols = [pair([p[k] for p in v], True) for k in ("pct", "rp", "peak_spent")]
            cols += [pair([p[k] for p in v]) for k in ("buys", "sells")]
            lines.append(
                "| "
                + " | ".join(
                    [year, arm, *cols, pair([f"{p['coverage']} из {p['possible']}" for p in v])]
                )
                + " |"
            )
    monthly = [
        "# Сделки по месяцам и биржам",
        "",
        "В ячейках указаны BUY / SELL. Прочерк означает отсутствие исходных цен "
        "на всей бирже в данном месяце. "
        "Нули означают наличие цен и отсутствие исполнений.",
    ]
    for arm in LABELS:
        for order in ORDERS:
            rows = cases[arm][order]["venues"]
            lines.extend(
                [
                    "",
                    f"## {arm} · {order.upper()} по биржам",
                    "",
                    "| Биржа | BUY | SELL | Активные / доступные месяцы | "
                    "Доля вложений по времени, % | Дней на вложенный USDT | Открыто на конец |",
                    "|---|---:|---:|---|---:|---:|---:|",
                ]
            )
            for name, title in VENUES.items():
                m = rows[name]
                days = fmt(m["days"]) if m["days"] else "—"
                lines.append(
                    f"| {title} | {m['buys']} | {m['sells']} | "
                    f"{m['active']} / {m['available']} | {fmt(m['share'])} | "
                    f"{days} | {m['open']} |"
                )
            monthly.extend(
                [
                    "",
                    f"## {arm} · {LABELS[arm]} · {order.upper()}",
                    "",
                    "| Месяц | " + " | ".join(VENUES.values()) + " |",
                    "|---" + "|---:" * 7 + "|",
                ]
            )
            for i, month in enumerate(coverage["months"]):
                cells = [
                    f"{r[1]} / {r[2]}" if r[0] else "—"
                    for r in [rows[v]["months"][i] for v in VENUES]
                ]
                monthly.append("| " + " | ".join([month, *cells]) + " |")
    lines.extend(
        [
            "",
            "[Исполненные покупки и продажи по месяцам](MONTHLY_TRADES.md) · "
            "[Точные результаты](comparison.bin)",
        ]
    )
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    atomic_text(root / "MONTHLY_TRADES.md", "\n".join(monthly) + "\n")


def publish(root: Path) -> None:
    replays = run.read_json(root / "replays.json")
    require(
        replays["status"] == "VERIFIED"
        and set(replays["groups"]) == set(GROUPS)
        and replays["cases"] == 8,
        "incomplete historical matrix",
    )
    study = run.read_json(verified(root / "study.json", replays["study_sha256"]))
    verified(root / "runner.py", study["runner"])
    verified(Path(study["binary"]), study["binary_sha256"])
    for name, digest in study["native"].items():
        verified(root / "native" / name, digest)
    checks = run.read_json(verified(root / "preflight.json", study["preflight"]))
    require(checks["binary_sha256"] == study["binary_sha256"], "unmatched preflight build")
    verified(root / "ctest.log", checks["ctest_sha256"])
    verified(root / "fixtures.log", checks["pytest_sha256"])
    coverage = read_binary(PARENT / "availability.bin", study["coverage"])
    require(
        sum(m[0] for v in coverage["venues"].values() for m in v) == EXPECTED["continuous"]
        and sum(bool(m[0]) for v in coverage["venues"].values() for m in v) == 150
        and sum(all(v[i][0] for v in coverage["venues"].values()) for i in range(24)) == 7,
        "different historical coverage",
    )
    cases: Row = {arm: {} for arm in LABELS}
    for name in GROUPS:
        mode, order = name.split("/")
        stage = root / "runs" / name
        receipt = run.read_json(verified(stage / "verified.json", replays["groups"][name]))
        require(
            receipt["study_sha256"] == replays["study_sha256"] and receipt["scenario"] == name,
            "group identity mismatch",
        )
        ex = receipt["execution"]
        work = Path(ex["result_dir"])
        summary = run.read_json(verified(work / "summary.json", ex["summary_sha256"]))
        actual = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
        original = study["plans"][order]
        base = run.read_json(verified(Path(original["path"]), original["sha256"]))
        expected = dict(
            base, configurations=study["configs"], output_dir=str(work), resume=actual["resume"]
        )
        if mode == "release":
            expected[RELEASE] = True
        require(
            actual == expected
            and summary["processed_records"] == EXPECTED["continuous"]
            and summary["build_sha256"] == study["binary_sha256"]
            and summary["audit"]["source_sha256_verified"],
            "historical inputs or output changed",
        )
        rows = read_binary(stage / "results.bin", receipt["results_sha256"])
        archived = None
        if mode == "ordinary":
            reference = PARENT / "observed-v2/runs/continuous" / order / "verified.json"
            old = run.read_json(verified(reference, study["references"][order]))["execution"]
            directory = Path(old["result_dir"])
            metadata = run.read_json(verified(directory / "summary.json", old["summary_sha256"]))
            (archived,) = engine_results(directory, metadata)
        for arm, cfg, fr in zip(
            study["arms"][mode], study["configs"], engine_results(work, summary), strict=True
        ):
            require(
                fr["id"] == cfg["id"]
                and bool(fr["portfolio_selection"].get(SEATS)) == (arm in ("B", "D")),
                "arm mismatch",
            )
            if arm == "A":
                require(fr == archived, "archived control trade hash or financial frame changed")
            cases[arm][order] = summarize_frame(fr, rows[cfg["id"]], coverage, mode == "release")
    stats = compare(cases)
    for v in cases.values():
        require(set(v) == set(ORDERS), "one price order missing")
    save_binary(
        root / "comparison.bin",
        dict(
            schema="grid-venue-seats-results-v1",
            cases=cases,
            comparison=stats,
            calendar=coverage["months"],
            venue_month_fields=["source_records", "buys", "sells", "net_realized_profit"],
        ),
    )
    write_reports(root, cases, coverage, stats)
    files = {
        p: run.sha256(root / p)
        for p in (
            "comparison.bin",
            "RESULTS.md",
            "MONTHLY_TRADES.md",
            "replays.json",
            "study.json",
            "preflight.json",
            "runner.py",
        )
    }
    publication = dict(
        status="VERIFIED",
        cases=8,
        source_records_per_path=EXPECTED["continuous"],
        files=files,
        report_code=run.sha256(Path(__file__)),
        groups=replays["groups"],
        target=stats["worst_order"],
    )
    if (root / "publication.json").exists():
        require(run.read_json(root / "publication.json") == publication, "published study changed")
    else:
        run.write_json(root / "publication.json", publication)
    run.write_json(
        root / "progress.json",
        dict(status="VERIFIED", cases=8, publication_sha256=run.sha256(root / "publication.json")),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    publish(parser.parse_args().root.resolve(strict=True))
