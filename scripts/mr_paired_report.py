"""Compare within each grid profile, period and price order after publication."""

from __future__ import annotations

import sys
from collections.abc import Callable
from fractions import Fraction as F
from pathlib import Path

from scripts import research_sweep as run
from scripts.mr_adaptive_report import load
from scripts.mr_inputs import write
from scripts.mr_isolation_report import PERIODS, Cases, Row, fmt
from scripts.mr_paired import PROFILES, variants
from scripts.mr_windows_report import compare_controls, tables
from scripts.research_accounting_output import require
from scripts.results_accounting import verified


def compare(cases: Cases) -> tuple[list[Row], list[Row]]:
    control = {"mr_v1": {"wick_rank": True, "wick_signal": "either"}}
    controls = {
        cfg["id"]: f"P12-{profile}-rank"
        for profile in PROFILES
        for cfg in variants(control, profile)
    }
    require(
        set(cases) == {(cid, p) for cid in controls for p in PERIODS}, "incomplete paired matrix"
    )
    scores = compare_controls(cases, controls)
    differences = []
    # Each comparison changes one decision while keeping its other factor fixed.
    for profile in PROFILES:
        for a, b in (("rank", "none"), ("widen", "none"), ("both", "rank"), ("both", "widen")):
            left, right = f"P12-{profile}-{a}", f"P12-{profile}-{b}"
            changes = {
                p: str(F(cases[left, p]["growth"]) - F(cases[right, p]["growth"])) for p in PERIODS
            }
            differences.append(dict(left=left, right=right, growth_delta_pp=changes))
    return scores, differences


def render(scores: list[Row], differences: list[Row], cases: Cases) -> str:
    lines = [
        "# P12 · шаг сетки, проколы и TP",
        "",
        "Шаг BUY зависит от числа рынков актива. Для A диапазон 3–4%, для E 3–8%. "
        "Контроль rank в каждом профиле совпал с сохранённым 30/7 во всех четырёх сценариях. "
        "Порог прокола 3%, окно 30 суток, волатильность за 7 суток.",
        "",
        "Вариант none сохраняет обычный рейтинг и шаг. При частых проколах rank делит оценку "
        "пополам, widen выбирает максимальный шаг профиля, both применяет оба правила. "
        "Правила исполнения на тенях одинаковы во всех вариантах.",
        "",
        "У этих четырёх вариантов локальный TP 8%, биржевой 5%, глобальный 3%. "
        "На базе rank отдельно меняли локальный TP на половину шага (half), шаг (step), "
        "два шага (double) и 100 × s / (100 − s) при шаге s в процентах (recover). "
        "В mean изменён только биржевой TP, он равен среднему шагу работающих сеток биржи.",
        "",
        "## Влияние повторяющихся проколов",
        "",
        "Разница среднемесячного роста Equity в п. п. при одинаковом старте и порядке цен.",
        "",
        "| Сравнение | " + " | ".join(p.upper() for p in PERIODS) + " |",
        "|---|---:|---:|---:|---:|",
    ]
    for d in differences:
        cells = " | ".join(fmt(F(d["growth_delta_pp"][p]), True) for p in PERIODS)
        lines.append(f"| {d['left']} − {d['right']} | {cells} |")
    lines += [
        "",
        "## Все 18 вариантов",
        "",
        "Результаты симуляции зависят от допущений об исполнении и исторических правилах B1.",
    ]
    return "\n".join(lines) + "\n" + tables(scores, cases, "rank своего профиля")


def report(
    root: Path,
    stage: str,
    comparison: Callable[[Cases], tuple[list[Row], list[Row]]],
    render_text: Callable[[list[Row], list[Row], Cases], str],
) -> None:
    status = run.read_json(root / "status.json")
    verified(root / "results.json", status["results_sha256"])
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    verified(root / "controls.json", study["paired_controls_sha256"])
    cases = load(root, stage)
    scores, differences = comparison(cases)
    write(
        root / f"{stage}-report.json",
        dict(
            results_sha256=status["results_sha256"],
            paired_controls_sha256=study["paired_controls_sha256"],
            ranking=scores,
            differences=differences,
            scenarios=[dict(config_id=k, period=p, **v) for (k, p), v in sorted(cases.items())],
        ),
    )
    (root / f"{stage}-report.md").write_text(
        render_text(scores, differences, cases), encoding="utf8"
    )


def main(root: Path) -> None:
    report(root, "paired", compare, render)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
