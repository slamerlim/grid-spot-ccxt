"""Compare grid spacings on identical execution assumptions, profiles and market paths."""

from __future__ import annotations

import json
import sys
from fractions import Fraction as F
from itertools import combinations, product
from pathlib import Path

from scripts import research_sweep as run
from scripts.equity_variants import PROFILES
from scripts.mr_isolation_report import PERIODS, Cases, Row, daily_cases, fmt
from scripts.research_accounting_output import require
from scripts.results_accounting import verified

STUDY_SHA = "98e333e92f3c1886ae4e7f4f56034eb1a6e6c0a69ec025d74e57a673dcd4baa3"
RESULTS_SHA = "caa06d5cc4d33b00776ce13016dab6a8e1fe6e53475adb0fe4cebb1e58ea51f1"
REPORT_SHA = "d7b64262b1c3fca99ff293fffde4e6f349f9f9046db03433b31b6dc326ba7df7"
STEPS = (2, 3, 4)
MODES = {"wick": "Контроль", "buy": "BUY", "sell": "SELL", "both": "BUY и SELL"}


def cid(profile: str, step: int, mode: str) -> str:
    if step == 2:
        suffix = {"wick": "mri-15m-wick", "both": "mri-15m-oc"}.get(mode, f"mrr-{mode}-oc")
    else:
        suffix = f"mrr-step{step}" if mode == "wick" else f"mrs-s{step}-{mode}-oc"
    return f"{profile}-{suffix}"


def matched_cases(root: Path) -> Cases:
    status = run.read_json(root / "status.json")
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    require(
        status["status"] == "COMPLETE"
        and status["completed"] == status["total"] == 48
        and study["steps_parent_sha256"] == STUDY_SHA,
        "incomplete grid step study",
    )
    parent = root.parent / "equity-mr-resilience-20261228"
    verified(parent / "study.json", STUDY_SHA)
    prior = json.loads(verified(parent / "results.json", RESULTS_SHA).read_bytes())
    report = run.read_json(verified(parent / "resilience.json", REPORT_SHA))
    require(report["source"] == RESULTS_SHA, "different control results")
    funding = {(r["config_id"], r["period"]): r["funding"] for r in prior}
    controls = {
        cid(p, s, m): cid(p, s, "wick")
        for p, s, m in product(PROFILES, (3, 4), ("buy", "sell", "both"))
    }
    rows = json.loads((root / "results.json").read_bytes())
    require(
        len(rows) == 48
        and {(r["config_id"], r["period"]) for r in rows} == set(product(controls, PERIODS)),
        "different step experiment roster",
    )
    for r in rows:
        require(
            r["funding"] == funding[controls[r["config_id"]], r["period"]],
            "different starting venue balances",
        )
    cases = daily_cases(root, rows, rolling_30=True)
    # The pinned report already verified the earlier controls against their daily packs.
    old = {(x["config_id"], x["period"]): x for x in report["cases"]}
    for p, s, m, t in product(PROFILES, STEPS, MODES, PERIODS):
        name = cid(p, s, m)
        if name not in controls:
            row = old[name, t]
            cases[name, t] = {k: v for k, v in row.items() if k not in ("config_id", "period")}
    require(len(cases) == 96, "incomplete step comparison")
    return cases


def comparisons(cases: Cases) -> list[Row]:
    changes = []
    for profile in PROFILES:
        pairs = [
            (cid(profile, a, mode), cid(profile, b, mode))
            for mode in MODES
            for a, b in combinations(STEPS, 2)
        ]
        pairs.extend(
            (cid(profile, step, "wick"), cid(profile, step, mode))
            for step in STEPS
            for mode in ("buy", "sell", "both")
        )
        for (before, after), period in product(pairs, PERIODS):
            x, y = cases[before, period], cases[after, period]
            diffs = {
                k: str(F(y[k]) - F(x[k]))
                for k in ("growth", "dd", "days_below", "worst_30d", "hold")
            }
            changes.append(
                dict(profile=profile, before=before, after=after, period=period, **diffs)
            )
    return changes


def report(cases: Cases, changes: list[Row]) -> str:
    lines = [
        "# P12 и Q10. Зависимость результата от шага сетки и исполнения заявок",
        "",
        "48 новых расчётов и 48 сохранённых контролей. Отдельные старты 1 ноября 2024 и 2025 "
        "года, конец 31 октября 2026 года. Оба порядка цен. В контроле исполнение на тенях "
        "ограничено минимальным лотом. В остальных режимах указанная сторона исполняется "
        "только на Open и Close минуты. Такой тест меняет и последующие сделки. "
        "Доступный объём по свечам установить нельзя.",
        "",
        "## Худшие значения по всем режимам",
        "",
        "В каждой колонке взят худший результат из 16 сценариев. Среднемесячный рост Equity "
        "и изменение за 30 суток рассчитаны от стартовых 10 000 USDT. Просадка и срок ниже "
        "пика измерены по закрытиям суток UTC с учётом начального баланса. Удержание взвешено "
        "по вложенным USDT. Охват требует сделки на каждой бирже в каждом месяце с данными.",
        "",
        "| Стратегия | Рост в месяц, % | Просадка, % | Дней ниже пика | Худшие 30 суток, % "
        "| Удержание, дней | Полный охват |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for p, s in product(PROFILES, STEPS):
        group = [cases[cid(p, s, m), t] for m, t in product(MODES, PERIODS)]
        lines.append(
            f"| {p} · {s}% | {fmt(min(F(x['growth']) for x in group))} | "
            f"{fmt(max(F(x['dd']) for x in group))} | {max(x['days_below'] for x in group)} | "
            f"{fmt(min(F(x['worst_30d']) for x in group))} | "
            f"{fmt(max(F(x['hold']) for x in group))} | {sum(x['coverage'] for x in group)}/16 |"
        )
    lines += [
        "",
        "## Парные изменения",
        "",
        "Диапазон разниц между вторым и первым вариантом в четырёх совпадающих сценариях, "
        "в процентных пунктах. Для просадки отрицательная разница означает улучшение.",
        "",
        "| Сравнение | Рост в месяц | Просадка | Худшие 30 суток |",
        "|---|---:|---:|---:|",
    ]
    titles = {
        cid(p, s, m): f"{p} · {s}% · {MODES[m]}" for p, s, m in product(PROFILES, STEPS, MODES)
    }
    for i in range(0, len(changes), len(PERIODS)):
        block = changes[i : i + len(PERIODS)]
        r = block[0]
        cells = [f"{titles[r['before']]} → {titles[r['after']]}"]
        for k in ("growth", "dd", "worst_30d"):
            values = [F(v[k]) for v in block]
            cells.append(f"{fmt(min(values), True)} … {fmt(max(values), True)}")
        lines.append("| " + " | ".join(cells) + " |")
    lines += [
        "",
        "## Результаты и карточки Streamlit",
        "",
        "| Карточка | Месяцы и путь | Рост в месяц, % | Просадка, % | Дней ниже пика "
        "| Худшие 30 суток, % | Удержание, дней | Охват |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for name, period in product(titles, PERIODS):
        c = cases[name, period]
        url = f"http://127.0.0.1:8888/module1/backtesting/?record={c['uid']}&units=pct"
        lines.append(
            f"| [{name}]({url}) | {period} | {fmt(F(c['growth']))} | {fmt(F(c['dd']))} | "
            f"{c['days_below']} | {fmt(F(c['worst_30d']))} | {fmt(F(c['hold']))} | "
            f"{'да' if c['coverage'] else 'нет'} |"
        )
    return "\n".join(lines) + "\n"


def main(root: Path) -> None:
    cases = matched_cases(root)
    changes = comparisons(cases)
    run.write_json(
        root / "steps.json",
        dict(
            source=run.sha256(root / "results.json"),
            controls=REPORT_SHA,
            cases=[dict(config_id=c, period=p, **v) for (c, p), v in sorted(cases.items())],
            changes=changes,
        ),
    )
    tmp = root / "steps.md.tmp"
    tmp.write_text(report(cases, changes))
    tmp.replace(root / "steps.md")
    print(f"Verified {len(cases)} cases and {len(changes)} paired contrasts", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
