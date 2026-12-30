"""Report matched changes without mixing price orders or periods."""

from __future__ import annotations

import sys
from fractions import Fraction as F
from math import sqrt
from pathlib import Path

from scripts import mr_defense_report as defense
from scripts import mr_eqb
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_study import Row
from scripts.research_accounting_output import require

NAMES = dict(none="Без защиты в отборе", rank="Балл ÷ 2", widen="Шаг 4%", both="Оба правила")


def metrics(r: Row) -> Row:
    wick, buys = r["wicks"], r["buy_count"]
    steps = r["cycle_step_counts"]
    require(
        buys > 0 and sum(steps.values()) > 0 and F(wick["local_profit"]) > 0,
        "no trades for wick comparison",
    )
    return dict(
        growth=float(F(r["monthly_equity_pct"])),
        pnl=float(F(r["monthly_realized_pnl_pct_of_initial_capital"])),
        rp=float(F(r["monthly_realized_profit_pct_of_initial_capital"])),
        dd=float(r["dd"]),
        sigma=sqrt(r["variance"]),
        hold=float(24 * F(r["holding_days"])),
        peak_spent=float(F(r["spent_peak"])),
        buy=100 * wick["wick_buys"] / buys,
        reversals=100 * wick["wick_reversals"] / buys,
        sell=float(100 * F(wick["wick_profit"]) / F(wick["local_profit"])),
        step4=100 * steps.get("4", 0) / sum(steps.values()),
        missed=sum(v["available_months"] - v["active_months"] for v in r["venues"].values()),
    )


def comparisons(cases: Row) -> Row:
    """A separate matched difference for each path, never a difference of extrema."""
    pairs = [(f"usdt-{a}", f"eqb-{a}") for a in mr_eqb.ARMS]
    pairs += [
        (f"{g}-{x}", f"{g}-{y}")
        for g in mr_eqb.GROUPS
        for x, y in (("none", "rank"), ("none", "widen"), ("rank", "both"), ("widen", "both"))
    ]
    deltas = {}
    for a, b in pairs:
        before, after = cases["P12-F-" + a], cases["P12-F-" + b]
        deltas[f"{a} → {b}"] = {
            p: {k: v - before[p][k] for k, v in after[p].items()} for p in PERIODS
        }
    return deltas


def render(cases: Row, deltas: Row) -> str:
    lines = [
        "# P12 · Влияние листингов и проколов",
        "",
        "В обеих группах сделки только к USDT. EQB дополнительно учитывает обе стороны "
        "рынков с другими котировками. История листингов 30 суток, Protected 90 суток, "
        "проколы за 60 суток, топ-220 с резервом мест. Старт 10 000 USDT, правила B1.",
        "",
        "У одного рынка шаг 4%, у остальных 3%. При повторных возвратах отдельно проверены "
        "снижение балла вдвое и назначение шага 4% при создании сетки. Локальный TP равен шагу.",
        "",
        "## Худшие значения в четырёх сценариях",
        "",
        "Минимум для месячного роста Equity, реализованного PnL и положительных закрытий RP "
        "в процентах от старта. Для остальных показателей взят максимум. "
        "DD по дневным закрытиям. Обе доли BUY рассчитаны от всех покупок. "
        "Пропуски учитывают только доступные бирже-месяцы.",
        "",
        "| Каталог | Защита | Equity % | PnL % | RP % | DD % | BUY на тени % "
        "| С возвратом % | Часы | Пропуски |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cid, paths in cases.items():
        _, _, group, arm = cid.split("-")
        values = [
            (min if k in ("growth", "pnl", "rp") else max)(v[k] for v in paths.values())
            for k in ("growth", "pnl", "rp", "dd", "buy", "reversals", "hold", "missed")
        ]
        lines.append(
            f"| {group.upper()} | {NAMES[arm]} | " + " | ".join(f"{v:.2f}" for v in values) + " |"
        )
    lines.extend(
        [
            "",
            "## Разница между вариантами на одних и тех же данных",
            "",
            "Показан диапазон изменений в процентных пунктах по четырём сценариям. "
            "Плюс означает увеличение. Год и два года перекрываются. Результаты зависят от "
            "допущений по исполнению. Доля возвратов не доказывает фиктивность сделок.",
            "",
            "| Изменение | Equity | PnL | DD | BUY на тени | BUY с возвратом | Циклы с шагом 4% |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for pair, paths in deltas.items():
        spans = []
        for k in ("growth", "pnl", "dd", "buy", "reversals", "step4"):
            x = [v[k] for v in paths.values()]
            spans.append(f"{min(x):+.2f} … {max(x):+.2f}")
        lines.append(f"| {pair} | " + " | ".join(spans) + " |")
    lines += [
        "",
        "## Сценарии",
        "",
        "| Вариант | Период и порядок | Equity % | PnL % | RP % | DD % | Часы "
        "| BUY с возвратом % |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for cid, paths in cases.items():
        for p, row in paths.items():
            lines.append(
                f"| {cid} | {p} | "
                + " | ".join(
                    f"{row[k]:.2f}" for k in ("growth", "pnl", "rp", "dd", "hold", "reversals")
                )
                + " |"
            )
    return "\n".join(lines) + "\n"


def write_report(root: Path) -> None:
    digest, study, data = defense._read(root, 8)
    require(study["adaptive"]["schema"] == mr_eqb.SCHEMA, "wrong EQB study")
    cases = {c["id"]: {p: metrics(data[c["id"], p]) for p in PERIODS} for c in study["catalogue"]}
    deltas = comparisons(cases)
    run.write_json(
        root / "eqb-report.json", dict(results_sha256=digest, cases=cases, deltas=deltas)
    )
    (root / "eqb-report.md").write_text(render(cases, deltas))


if __name__ == "__main__":
    write_report(Path(sys.argv[1]))
