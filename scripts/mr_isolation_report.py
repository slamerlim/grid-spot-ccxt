"""Pair MR outcomes within profile, starting date and path. Read verified daily packs."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.mr_isolation import STUDY_SHA
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_viewer_jobs import DetailCatalog

Row = dict[str, Any]
Cases = dict[tuple[str, str], Row]
PERIODS = ("12-ohlc", "12-olhc", "24-ohlc", "24-olhc")
CLOCKS = ("now", "close", "15m")
FILLS = ("wick", "oc")


def daily_risk(initial: F, closes: list[F]) -> Row:
    peak = last = initial
    drawdown = F()
    below = longest = down_days = 0
    for equity in closes:
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) * 100 / peak)
        below = below + 1 if equity < peak else 0
        longest = max(longest, below)
        down_days += equity < last
        last = equity
    return dict(dd=str(drawdown), days_below=longest, down_days=down_days)


def worst_30d(initial: F, closes: list[F]) -> F:
    """Worst rolling 30-day Equity change, including the first opening balance."""
    require(len(closes) >= 30 and initial > 0, "missing 30-day history or capital")
    values = [initial, *closes]
    return 100 * min(values[i] - values[i - 30] for i in range(30, len(values))) / initial


def daily_cases(
    root: Path, rows: list[Row], *, rolling_30: bool = False, monthly: bool = False
) -> Cases:
    digest = run.sha256(root / "results.json")
    by_packet = {(r["config_id"], r["packet"]): r for r in rows}
    cases: Cases = {}
    for manifest in (root / "publication/packs" / digest).glob("*/*/manifest.json"):
        folder = manifest.parent
        spec = run.read_json(verified(manifest, folder.name))
        packet = folder.parent.name
        require(
            spec["identity"]["study"] == digest
            and spec["identity"]["packet"] == packet
            and spec["metrics"] == list(METRICS),
            "unexpected daily source",
        )
        for name in ("details.bin", "details.sqlite"):
            verified(folder / name, spec["files"][name])
        uri = (folder / "details.sqlite").as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db, closing(DetailCatalog(folder)) as cat:
            for (uid,) in db.execute("SELECT scope FROM records WHERE kind='binding'"):
                binding = next(cat.rows("binding", uid))
                cid = binding["scenario"].split(" · ")[0]
                r = by_packet[cid, packet]
                key = (cid, r["period"])
                scope = binding["scopes"]["total"]
                start, end = scope["start_ms"], scope["end_ms"]
                initial = F(r["initial_capital"])
                days = [b for block in cat.rows("days", uid + "/total") for b in block["data"]]
                closes = [initial + F(b[METRICS.index("equity")][3]) for _, b in days]
                require(
                    key not in cases
                    and binding["source"] == digest
                    and binding["uid"] == uid
                    and initial == 10000
                    and len(closes) == r["days"]
                    and [ts for ts, _ in days] == list(range(start, end, DAY))
                    and closes[-1] == F(r["ending_equity"])
                    and (closes[-1] - initial) * 100
                    == initial * r["months"] * F(r["monthly_equity_pct"])
                    and F(days[-1][1][METRICS.index("rp")][3]) == F(r["realized_pnl"]),
                    "daily balances do not reconcile",
                )
                cases[key] = dict(
                    uid=uid,
                    growth=r["monthly_equity_pct"],
                    hold=r["holding_days"],
                    coverage=r["full_coverage"],
                    global_tp=r["global_tp_signals"],
                    venue_tp=r["venue_tp_signals"],
                    realized_pnl=r["realized_pnl"],
                    realized_profit=r["realized_profit"],
                    **daily_risk(initial, closes),
                )
                if rolling_30:
                    cases[key]["worst_30d"] = str(worst_30d(initial, closes))
                if monthly:
                    # Adjacent month ends within the same continuous trajectory.
                    endpoints = [initial] + [
                        close
                        for (ts, _), close in zip(days, closes, strict=True)
                        if datetime.fromtimestamp((ts + DAY) // 1000, UTC).day == 1
                    ]
                    require(
                        len(endpoints) == 1 + r["months"] and endpoints[-1] == closes[-1],
                        "incomplete calendar months",
                    )
                    cases[key]["monthly_changes_pct"] = [
                        str(100 * (b - a) / initial)
                        for a, b in zip(endpoints, endpoints[1:], strict=False)
                    ]
    require(len(cases) == len(rows), "missing daily cases")
    return cases


def pairs(cases: Cases) -> list[Row]:
    comparisons = [
        (f"{a}-{e}", f"{b}-{e}")
        for e in FILLS
        for a, b in (("now", "close"), ("now", "15m"), ("close", "15m"))
    ]
    comparisons += [(f"{t}-wick", f"{t}-oc") for t in CLOCKS]
    rows = []
    for profile in ("P12", "Q10"):
        for before, after in comparisons:
            for period in PERIODS:
                a = cases[f"{profile}-mri-{before}", period]
                b = cases[f"{profile}-mri-{after}", period]
                deltas = {
                    k: str(F(b[k]) - F(a[k]))
                    for k in (
                        "growth",
                        "dd",
                        "hold",
                        "days_below",
                        "down_days",
                        "global_tp",
                        "venue_tp",
                    )
                }
                rows.append(
                    dict(profile=profile, before=before, after=after, period=period, **deltas)
                )
    return rows


def fmt(value: F, signed: bool = False) -> str:
    return format(float(value), "+.2f" if signed else ".2f").replace(".", ",")


def report(cases: Cases, changes: list[Row]) -> str:
    lines = [
        "# P12 и Q10. Проверка времени подтверждения TP и исполнения LIMIT",
        "",
        "В каждом сравнении одинаковы семейство, период, порядок цен и начальные суммы по биржам. "
        "Изменяется ровно одно условие. now — немедленно, close — на закрытии минуты, "
        "15m — после подтверждения 15 минут. wick допускает ограниченные исполнения на тенях, "
        "oc разрешает исполнение только в точках Open и Close. Для обоих режимов "
        "High и Low участвуют в переоценке, проверке порогов и управлении сеткой.",
        "",
        "Показан худший результат каждого показателя по четырём сценариям. "
        "Рост за месяц равен изменению Equity относительно 10 000 USDT, делённому на 12 или 24. "
        "Просадка вычислена по закрытиям суток UTC от предыдущего максимума, включая старт. "
        "Удержание взвешено по вложенным USDT. Охват требует сделки на каждой бирже в "
        "каждый месяц с данными.",
        "",
        "| Вариант | Рост в месяц, % | Просадка, % | Дней ниже пика | Удержание, дней | "
        "Охват во всех |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name in sorted({k[0] for k in cases}):
        group = [cases[name, p] for p in PERIODS]
        growth = min(F(x["growth"]) for x in group)
        dd = max(F(x["dd"]) for x in group)
        duration = max(x["days_below"] for x in group)
        hold = max(F(x["hold"]) for x in group)
        coverage = "да" if all(x["coverage"] for x in group) else "нет"
        lines.append(
            f"| {name} | {fmt(growth)} | {fmt(dd)} | {duration} | {fmt(hold)} | {coverage} |"
        )
    lines.extend(
        [
            "",
            "## Парные изменения",
            "",
            "Каждая разница рассчитана внутри одного сценария как второе значение минус первое. "
            "В таблице даны минимум и максимум четырёх разниц. "
            "Снижение просадки имеет отрицательный знак. Периоды пересекаются.",
            "",
            "| Семейство | Сравнение | Рост, п.п. | Просадка, п.п. | Меньше просадка, из 4 |",
            "|---|---|---:|---:|---:|",
        ]
    )
    for i in range(0, len(changes), 4):
        block = changes[i : i + 4]
        r = block[0]
        ranges = []
        for field in ("growth", "dd"):
            values = [F(x[field]) for x in block]
            ranges.append(fmt(min(values), True) + " … " + fmt(max(values), True))
        lines.append(
            f"| {r['profile']} | {r['before']} → {r['after']} | {ranges[0]} | "
            f"{ranges[1]} | {sum(F(x['dd']) < 0 for x in block)} |"
        )
    lines.extend(
        [
            "",
            "## Диагностика срабатываний на High",
            "",
            "Для оценки устойчивости порога сохранены позиции на момент сигнала и "
            "использован Close той же минуты. "
            "Это приближённая переоценка без последующих сделок. Прочерк означает "
            "отсутствие сигналов на High. "
            "Свечи не подтверждают доступную ликвидность. При ограничении теней текущий "
            "Close используется "
            "для классификации исполнения внутри минуты.",
            "",
            "| Вариант | Сценарий | Рост, % | Просадка, % | Глобальных TP | Биржевых TP "
            "| Ниже порога к Close из TP на High |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
    )
    for (name, period), x in sorted(cases.items()):
        g, gb, v, vb = x["high_test"]
        estimate = f"{gb + vb} / {g + v}" if g + v else "—"
        lines.append(
            f"| {name} | {period} | {fmt(F(x['growth']))} | {fmt(F(x['dd']))} | "
            f"{x['global_tp']} | {x['venue_tp']} | {estimate} |"
        )
    return "\n".join(lines) + "\n"


def main(root: Path) -> None:
    from scripts.mr_signal_check import diagnose

    status = run.read_json(root / "status.json")
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    require(
        status["status"] == "COMPLETE"
        and status["completed"] == 48
        and study["isolation_parent_sha256"] == STUDY_SHA,
        "incomplete MR study",
    )
    rows = json.loads((root / "results.json").read_bytes())
    cases = daily_cases(root, rows)
    changes = pairs(cases)
    signals = diagnose(root, rows)
    require(len(cases) == 48 and signals.keys() == cases.keys(), "missing signal check")
    for key, case in cases.items():
        case["high_test"] = signals[key]
    run.write_json(
        root / "isolation.json",
        dict(
            source=run.sha256(root / "results.json"),
            cases=[dict(config_id=c, period=p, **r) for (c, p), r in sorted(cases.items())],
            changes=changes,
        ),
    )
    temp = root / "isolation.md.tmp"
    temp.write_text(report(cases, changes))
    temp.replace(root / "isolation.md")
    print("Verified 48 cases and 72 paired contrasts", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
