"""Measure first-anchor changes against their own uncapped twins, after publication."""

from __future__ import annotations

import sys
from fractions import Fraction as F
from pathlib import Path

from scripts import research_sweep as run
from scripts.mr_adaptive_report import load
from scripts.mr_inputs import write
from scripts.mr_isolation_report import PERIODS, Cases, Row, fmt
from scripts.mr_reentry import FORMULAS, SPACINGS
from scripts.mr_windows import PREFIXES
from scripts.mr_windows_report import compare_controls, tables
from scripts.research_accounting_output import require
from scripts.results_accounting import verified


def compare(cases: Cases) -> tuple[list[Row], list[Row]]:
    refs = [f"{PREFIXES[s]}-{tp}" for s in SPACINGS for tp in FORMULAS]
    controls = {ref + suffix: ref for ref in refs for suffix in ("", "-cap")}
    require(set(cases) == {(k, p) for k in controls for p in PERIODS}, "incomplete reentry study")
    scores = compare_controls(cases, controls)
    changes = []
    for ref in refs:
        for period in PERIODS:
            base, test = cases[ref, period], cases[ref + "-cap", period]
            require(
                "cap_reentry" not in base["mr_v1"]
                and test["mr_v1"] == dict(base["mr_v1"], cap_reentry=True),
                "reentry comparison must change only the anchor",
            )
            changes.append(
                dict(
                    control=ref,
                    period=period,
                    **{k: str(F(test[k]) - F(base[k])) for k in ("growth", "dd", "hold")},
                    open_spent=str(
                        F(test["tp_wait"]["open_cost"]) - F(base["tp_wait"]["open_cost"])
                    ),
                )
            )
    return scores, changes


def render(cases: Cases, scores: list[Row], changes: list[Row], *, usdt: bool = False) -> str:
    lines = [
        "# P12 · повторный вход после полного SELL по биржевому или глобальному TP",
        "",
        "Шаг BUY по листингам составляет 3–4% у A, 3–5% у B и 3–6% у C. "
        "step задаёт локальный TP в один шаг, recover возвращает цену одной покупки к якорю "
        "до округления. Вариант cap ограничивает начальную цену сетки ценой последней "
        "полной продажи по биржевому или глобальному TP. Подтягивание сохраняется. "
        "Исторические допущения B1, штраф за возвраты за 30 суток, волатильность за 7 суток.",
        "",
        "## Защита минус контроль по одинаковым траекториям",
        "",
        "Положительное изменение просадки, времени удержания или остатка означает "
        "увеличение риска. "
        "Для spent учитываем позицию один раз с первого общего TP, даже при смене области выхода.",
        "",
        "| Контроль | Период | Δ Equity, п. п. | Δ просадка, п. п. | "
        "Δ удержание, дни | Δ spent в TP, USDT |",
        "|---|---|---:|---:|---:|---:|",
    ]
    if usdt:
        lines[2:2] = [
            "Учитываются только пары к USDT с закрытой свечой за предыдущие 30 суток. "
            "Рынки без правил покупки участвуют только в подсчёте листингов. "
            "Вне известных остановок торгов доступность оценивается по свечам.",
            "",
        ]
    for d in changes:
        values = " | ".join(fmt(F(d[k]), True) for k in ("growth", "dd", "hold", "open_spent"))
        lines.append(f"| {d['control']} | {d['period']} | {values} |")
    lines += [
        "",
        "## Остатки на конец периода",
        "",
        "Первые две суммы могут пересекаться. Время ожидания считается от первого сигнала "
        "для оставшейся позиции до конца периода и взвешено по занятому spent.",
        "",
        "| Вариант | Период | Биржевой, USDT | Глобальный, USDT | Всего, USDT | "
        "Позиций | Ожидание, дни |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for (cid, period), case in sorted(cases.items()):
        scopes, wait = case["tp_exits"], case["tp_wait"]
        spent = F(wait["open_cost"])
        days = fmt(F(wait["open_cost_ms"]) / spent / 86400000) if spent else "—"
        lines.append(
            f"| {cid} | {period} | {fmt(F(scopes['venue']['spent']))} | "
            f"{fmt(F(scopes['global']['spent']))} | {fmt(spent)} | "
            f"{wait['open_positions']} | {days} |"
        )
    lines += ["", "## Устойчивость и торговля по биржам"]
    return "\n".join(lines) + "\n" + tables(scores, cases, "своего варианта без cap")


def main(root: Path) -> None:
    status = run.read_json(root / "status.json")
    verified(root / "results.json", status["results_sha256"])
    cases = load(root, "reentry")
    meta = run.read_json(root / "adaptive.json")
    usdt = meta.get("usdt_listings_v1") is True
    scores, changes = compare(cases)
    write(
        root / "reentry-report.json",
        dict(
            results_sha256=status["results_sha256"],
            ranking=scores,
            differences=changes,
            **(
                {"features_plan_sha256": meta["features_plan_sha256"], "usdt_listings_v1": True}
                if usdt
                else {}
            ),
            scenarios=[dict(config_id=k, period=p, **v) for (k, p), v in sorted(cases.items())],
        ),
    )
    (root / "reentry-report.md").write_text(
        render(cases, scores, changes, usdt=usdt), encoding="utf8"
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
