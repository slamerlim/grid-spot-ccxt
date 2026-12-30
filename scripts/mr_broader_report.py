"""Contrast each broader grid against A at the same wick horizon and price path."""

from __future__ import annotations

import sys
from fractions import Fraction as F
from pathlib import Path

from scripts import mr_windows as windows
from scripts import research_sweep as run
from scripts.mr_adaptive_report import load
from scripts.mr_broader import STEPS, WICKS, config_id, references
from scripts.mr_inputs import write
from scripts.mr_isolation_report import PERIODS, Cases, Row, fmt
from scripts.mr_windows_report import compare_controls, tables
from scripts.research_accounting_output import require
from scripts.results_accounting import verified


def compare(cases: Cases, archive: Cases) -> list[Row]:
    controls = {
        config_id(spacing, wick): windows.config_id("narrow", wick, 7)
        for wick in WICKS
        for spacing in STEPS
    }
    require(
        set(cases) == {(cid, p) for cid in controls for p in PERIODS}
        and set(archive) == {(ref, p) for ref in controls.values() for p in PERIODS},
        "incomplete broader comparison",
    )
    for (cid, p), case in cases.items():
        mr = case["mr_v1"]
        old = archive[controls[cid], p]["mr_v1"]
        require(
            cid == config_id(mr["spacing"], mr["wick_days"])
            and mr == dict(old, spacing=mr["spacing"]),
            "different A ranking or lookback",
        )
    combined = compare_controls(cases | archive, controls | {cid: cid for cid in controls.values()})
    scores = [row for row in combined if row["config_id"] in controls]
    for row in scores:
        cid = row["config_id"]
        ref = controls[cid]
        row["control"] = ref
        for metric in ("dd", "hold", "wick_share_local_pct"):
            delta = {}
            for p in PERIODS:
                current, baseline = cases[cid, p][metric], archive[ref, p][metric]
                delta[p] = (
                    None if current is None or baseline is None else str(F(current) - F(baseline))
                )
            row[metric + "_delta"] = delta
    return scores


def _range(delta: Row) -> str:
    values = [F(v) for v in delta.values() if v is not None]
    if len(values) != len(PERIODS):
        return "—"
    return f"{fmt(min(values), True)} … {fmt(max(values), True)}"


def render(scores: list[Row], cases: Cases) -> str:
    lines = [
        "# P12 · расширенный шаг сетки",
        "",
        "Для single увеличенный шаг действует только при одном рынке актива. "
        "Начиная со второго рынка шаг равен 3%. Для ramp каждый дополнительный рынок "
        "снижает начальный шаг на 5 п. п. до 3%. Для wide диапазон 10–50%. "
        "Шаг фиксируется при открытии сетки. Локальный TP 8%, биржевой 5%, глобальный 3%.",
        "",
        "Рейтинг protected использует волатильность за 7 суток. Повторные проколы за "
        "7 (w007) или 30 (w030) суток в любую сторону снижают оценку вдвое. "
        "Применены исторические допущения B1.",
        "",
        "## Разница с A",
        "",
        "Сравнение с сохранённым A (шаг 4% при одном рынке, иначе 3%) с тем же окном, "
        "распределением средств, периодом и порядком цен. Контроль взят из прежней сборки "
        "без повторного расчёта. В каждой ячейке минимум и максимум разниц по четырём "
        "сценариям. Отрицательная разница просадки означает её уменьшение. "
        "Доля проколов показана в прибыли локальных TP. Прочерк означает неполные данные.",
        "",
        "| Вариант | Δ Equity в месяц, п. п. | Δ просадки, п. п. | Δ удержания, дни | "
        "Δ доли проколов, п. п. |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in scores:
        cells = " | ".join(
            _range(row[key])
            for key in ("growth_delta_pp", "dd_delta", "hold_delta", "wick_share_local_pct_delta")
        )
        lines.append(f"| {row['config_id']} | {cells} |")
    lines.extend(["", "## Все 18 вариантов", ""])
    return "\n".join(lines) + "\n" + tables(scores, cases, "A с тем же окном проколов")


def main(root: Path) -> None:
    digest = run.read_json(root / "status.json")["results_sha256"]
    verified(root / "results.json", digest)
    cases = load(root, "broader")
    meta = run.read_json(root / "adaptive.json")
    controls = references(root, meta)
    archive = {(r["config_id"], r["period"]): r for r in controls.values()}
    scores = compare(cases, archive)
    write(
        root / "broader-report.json",
        dict(
            results_sha256=digest,
            control_report_sha256=meta["control_report_sha256"],
            control_build_sha256=meta["control_build_sha256"],
            controls=controls,
            ranking=scores,
            scenarios=[dict(config_id=cid, period=p, **r) for (cid, p), r in sorted(cases.items())],
        ),
    )
    (root / "broader-report.md").write_text(render(scores, cases), encoding="utf8")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
