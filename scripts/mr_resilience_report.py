"""Check resilience against the two published 15-minute TP controls, without replaying them."""

from __future__ import annotations

import json
import sys
from fractions import Fraction as F
from pathlib import Path

from scripts import research_sweep as run
from scripts.equity_variants import PROFILES
from scripts.mr_isolation_report import PERIODS, Cases, Row, daily_cases, fmt
from scripts.mr_resilience import ISOLATION_SHA, RESULTS_SHA, STUDY_SHA
from scripts.research_accounting_output import require
from scripts.results_accounting import verified

CONTROL = "mri-15m-wick"
BOTH = "mri-15m-oc"
BUY = "mrr-buy-oc"
SELL = "mrr-sell-oc"
ARMS = {
    CONTROL: "Контроль",
    BOTH: "BUY и SELL по O/C",
    BUY: "BUY по O/C",
    SELL: "SELL по O/C",
    "mrr-step3": "Шаг 3%",
    "mrr-step4": "Шаг 4%",
    "mrr-bar30": "Рейтинг 30 мин",
    "mrr-bar60": "Рейтинг 60 мин",
}


def matched_cases(root: Path) -> Cases:
    status = run.read_json(root / "status.json")
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    require(
        status["status"] == "COMPLETE"
        and status["completed"] == status["total"] == 48
        and study["resilience_parent_sha256"] == STUDY_SHA,
        "incomplete resilience study",
    )
    parent = root.parent / "equity-mr-isolation-20261228"
    verified(parent / "study.json", STUDY_SHA)
    prior = json.loads(verified(parent / "results.json", RESULTS_SHA).read_bytes())
    audit = run.read_json(verified(parent / "isolation.json", ISOLATION_SHA))
    require(audit["source"] == RESULTS_SHA, "wrong control report")
    old = daily_cases(parent, prior, rolling_30=True)
    funding = {(r["config_id"], r["period"]): r["funding"] for r in prior}
    rows = json.loads((root / "results.json").read_bytes())
    cases = daily_cases(root, rows, rolling_30=True)
    for r in rows:
        profile = r["config_id"].split("-")[0]
        require(
            r["funding"] == funding[f"{profile}-{CONTROL}", r["period"]],
            "different starting venue balances",
        )
    for r in audit["cases"]:
        cid, period = key = r["config_id"], r["period"]
        if cid.endswith((CONTROL, BOTH)):
            require(
                key not in cases
                and all(r[k] == v for k, v in old[key].items() if k != "worst_30d"),
                "control publication differs from audited run",
            )
            cases[key] = old[key]
    require(
        len(rows) == 48
        and cases.keys() == {(f"{p}-{arm}", t) for p in PROFILES for arm in ARMS for t in PERIODS},
        "incomplete control or variant grid",
    )
    return cases


def comparisons(cases: Cases) -> list[Row]:
    """Keep both conditional comparisons for each side. The two effects need not add up."""
    pairs = [(CONTROL, arm) for arm in ARMS if arm != CONTROL] + [(BUY, BOTH), (SELL, BOTH)]
    changes = []
    for profile in PROFILES:
        for before, after in pairs:
            for period in PERIODS:
                a, b = (cases[f"{profile}-{arm}", period] for arm in (before, after))
                changes.append(
                    dict(
                        profile=profile,
                        period=period,
                        before=before,
                        after=after,
                        **{
                            key: str(F(b[key]) - F(a[key]))
                            for key in ("growth", "dd", "days_below", "worst_30d", "hold")
                        },
                    )
                )
    return changes


def report(cases: Cases, changes: list[Row]) -> str:
    lines = [
        "# P12 и Q10. Устойчивость к проколам и изменению отбора",
        "",
        "48 новых расчётов и 16 контрольных из предыдущего прогона. В каждом сценарии "
        "10 000 USDT распределены по семи биржам. Подтверждение биржевого и глобального TP "
        "занимает 15 минут. В контроле шаг 2%, рейтинг по 15-минутным закрытиям. "
        "Во всех вариантах топ-220 пересматривается каждый час.",
        "",
        "В контроле исполнения на тенях ограничены минимальным лотом. O/C допускает "
        "исполнения указанной стороны только на открытии и закрытии минуты. "
        "Изменение результата включает влияние последующих сделок. "
        "По свечам нельзя установить фактическую ликвидность или очередь заявок.",
        "",
        "## Худшие результаты",
        "",
        "Каждая колонка показывает худшее значение по двум периодам и двум порядкам цен. "
        "Рост за месяц и изменение Equity за 30 суток рассчитаны от стартовой суммы. "
        "Просадка и срок под пиком измерены по закрытиям суток UTC, включая старт. "
        "Удержание взвешено по вложенным USDT. Охват требует хотя бы одной сделки в каждом "
        "доступном бирже-месяце.",
        "",
        "| Вариант | Рост в месяц, % | Просадка, % | Дней под пиком | Худшие 30 суток, % "
        "| Удержание, дней | Полный охват |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for profile in PROFILES:
        for arm, title in ARMS.items():
            group = [cases[f"{profile}-{arm}", p] for p in PERIODS]
            coverage = "да" if all(x["coverage"] for x in group) else "нет"
            lines.append(
                f"| {profile} · {title} | {fmt(min(F(x['growth']) for x in group))} | "
                f"{fmt(max(F(x['dd']) for x in group))} | {max(x['days_below'] for x in group)} | "
                f"{fmt(min(F(x['worst_30d']) for x in group))} | "
                f"{fmt(max(F(x['hold']) for x in group))} | {coverage} |"
            )
    lines += [
        "",
        "## Изменения в парных сравнениях",
        "",
        "Для каждого периода и порядка цен берём разницу между вторым и первым вариантом. "
        "В таблице приведён диапазон четырёх разниц в процентных пунктах. "
        "Уменьшение просадки показано со знаком минус. В последних двух строках каждого "
        "семейства проверяется ограничение второй стороны при уже ограниченной первой.",
        "",
        "| Семейство | Изменение | Рост за месяц | Просадка | Худшие 30 суток |",
        "|---|---|---:|---:|---:|",
    ]
    for i in range(0, len(changes), len(PERIODS)):
        block = changes[i : i + len(PERIODS)]
        row = block[0]
        spans = []
        for key in ("growth", "dd", "worst_30d"):
            values = [F(x[key]) for x in block]
            spans.append(f"{fmt(min(values), True)} … {fmt(max(values), True)}")
        lines.append(
            f"| {row['profile']} | {ARMS[row['before']]} → {ARMS[row['after']]} | "
            + " | ".join(spans)
            + " |"
        )
    lines += [
        "",
        "## Отдельные сценарии",
        "",
        "Начало 1 ноября 2024 или 2025 года с пустыми позициями. Конец 31 октября 2026 года "
        "включительно. Ссылки открывают карточки в локальном Streamlit.",
        "",
        "| Карточка | Месяцы и путь | Рост в месяц, % | Просадка, % | Дней под пиком "
        "| Худшие 30 суток, % | Удержание, дней |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for (cid, period), c in sorted(cases.items()):
        url = f"http://127.0.0.1:8888/module1/backtesting/?record={c['uid']}&units=pct"
        lines.append(
            f"| [{cid}]({url}) | {period} | {fmt(F(c['growth']))} | {fmt(F(c['dd']))} | "
            f"{c['days_below']} | {fmt(F(c['worst_30d']))} | {fmt(F(c['hold']))} |"
        )
    return "\n".join(lines) + "\n"


def main(root: Path) -> None:
    cases = matched_cases(root)
    changes = comparisons(cases)
    run.write_json(
        root / "resilience.json",
        dict(
            source=run.sha256(root / "results.json"),
            controls=RESULTS_SHA,
            cases=[dict(config_id=c, period=p, **r) for (c, p), r in sorted(cases.items())],
            changes=changes,
        ),
    )
    tmp = root / "resilience.md.tmp"
    tmp.write_text(report(cases, changes))
    tmp.replace(root / "resilience.md")
    print(f"Verified {len(cases)} cases and {len(changes)} paired contrasts", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
