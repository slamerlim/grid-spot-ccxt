"""Isolate ranking and wick penalties on the same A/E trading grids."""

from __future__ import annotations

import sys
from fractions import Fraction as F
from pathlib import Path

from scripts.mr_isolation_report import PERIODS, Cases, Row, fmt
from scripts.mr_paired import PROFILES, SCORES
from scripts.mr_paired_report import report
from scripts.mr_windows_report import compare_controls, tables
from scripts.research_accounting_output import require


def compare(cases: Cases) -> tuple[list[Row], list[Row]]:
    controls = {}
    pairs = []
    for profile in PROFILES:
        prefix = f"P12-{profile}-"
        for score in SCORES:
            pairs.append((prefix + score + "-rank", prefix + score + "-none"))
            for mode in ("rank", "none"):
                cid = prefix + score + "-" + mode
                baseline = prefix + "protected-" + mode
                controls[cid] = baseline
                if cid != baseline:
                    pairs.append((cid, baseline))
    require(set(cases) == {(cid, p) for cid in controls for p in PERIODS}, "incomplete ABN matrix")
    scores = compare_controls(cases, controls)
    differences = []
    for left, right in pairs:
        changes = {}
        for p in PERIODS:
            lcase, rcase = cases[left, p], cases[right, p]
            require(lcase["funding"] == rcase["funding"], "different ABN funding")
            changes[p] = str(F(lcase["growth"]) - F(rcase["growth"]))
        differences.append(dict(left=left, right=right, growth_delta_pp=changes))
    return scores, differences


def render(scores: list[Row], differences: list[Row], cases: Cases) -> str:
    lines = [
        "# P12 · ABN и проколы",
        "",
        "В A шаг BUY от 3 до 4%, в E от 3 до 8% по числу рынков. "
        "Локальный TP 8%, биржевой 5%, глобальный 3%. "
        "В rank повторные проколы за 30 суток снижают оценку пары вдвое, "
        "в none оценка сохраняется. Прочие правила торговли одинаковы.",
        "",
        "Для protected волатильность и тренд измеряются за 7 суток, просадка за 30. "
        "ABN раз в сутки оценивает пересечения уровней за предыдущие 90 суток "
        "в порядке OHLC даже в сценариях исполнения OLHC. В abn10 измерительный шаг 10%, "
        "в abn_eqb от 10 до 50% по числу рынков. Эти шаги используются только в рейтинге.",
        "",
        "При новом листинге или сбросе истории ABN пропускает первую неделю, "
        "затем ждёт 90 суток и требует минимум две свечи в окне. "
        "Историческая оценка использует точность цены на момент расчёта. "
        "У protected другие требования к истории. На различия влияют и доступность "
        "пар после прогрева, и сам рейтинг. Для правил заявок действуют допущения B1.",
        "",
        "## Влияние рейтинга и проколов",
        "",
        "Разница среднемесячного роста Equity в п. п. при изменении одного параметра.",
        "",
        "| Сравнение | " + " | ".join(p.upper() for p in PERIODS) + " |",
        "|---|---:|---:|---:|---:|",
    ]
    for d in differences:
        cells = " | ".join(fmt(F(d["growth_delta_pp"][p]), True) for p in PERIODS)
        lines.append(f"| {d['left']} − {d['right']} | {cells} |")
    lines += ["", "## Все 12 вариантов", ""]
    return (
        "\n".join(lines)
        + "\n"
        + tables(scores, cases, "protected того же профиля и режима проколов")
    )


if __name__ == "__main__":
    report(Path(sys.argv[1]).resolve(strict=True), "abn", compare, render)
