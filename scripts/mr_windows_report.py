"""Compare the 18 window pairs on a common listing-based BUY grid."""

from __future__ import annotations

import sys
from fractions import Fraction as F
from pathlib import Path

from scripts import research_sweep as run
from scripts.mr_adaptive_report import load, ranking
from scripts.mr_inputs import write
from scripts.mr_isolation_report import PERIODS, Cases, Row, fmt
from scripts.mr_windows import SIGMA_DAYS, STEPS, WICK_DAYS, config_id
from scripts.research_accounting_output import require
from scripts.results_accounting import verified

CONTROL = config_id("wide", 30, 7)


def compare(cases: Cases, spacing: str = "wide") -> list[Row]:
    """Keep paired growth differences apart from differences of worst cases."""
    control = config_id(spacing, 30, 7)
    ids = {
        config_id(spacing, w, s) for group in WICK_DAYS.values() for w in group for s in SIGMA_DAYS
    }
    require(set(cases) == {(cid, p) for cid in ids for p in PERIODS}, "incomplete window matrix")
    for (cid, _), c in cases.items():
        mr = c["mr_v1"]
        require(
            cid == config_id(spacing, mr["wick_days"], mr["sigma_days"])
            and mr["spacing"] == spacing
            and all(int(step) in STEPS[spacing] for step in c["cycle_step_counts"])
            and mr["wick_signal"] == "either"
            and mr["wick_rank"],
            "inconsistent window pair",
        )
    return compare_controls(cases, dict.fromkeys(ids, control))


def compare_controls(cases: Cases, controls: dict[str, str]) -> list[Row]:
    scores = ranking(cases)
    for score in scores:
        cid = score["config_id"]
        diff = {}
        for p in PERIODS:
            c, ref = cases[cid, p], cases[controls[cid], p]
            require(c["funding"] == ref["funding"], "inconsistent window funding")
            for metric in ("realized_profit", "realized_pnl"):
                c["monthly_" + metric] = str(F(c[metric]) / (100 * int(p[:2])))
            diff[p] = str(F(c["growth"]) - F(ref["growth"]))
        rows = [cases[cid, p] for p in PERIODS]
        score.update(
            pnl=str(min(F(r["monthly_realized_pnl"]) for r in rows)),
            profit=str(min(F(r["monthly_realized_profit"]) for r in rows)),
            growth_delta_pp=diff,
            missed=max(
                sum(v["available_months"] - v["active_months"] for v in r["venues"].values())
                for r in rows
            ),
        )
    return scores


def render(scores: list[Row], cases: Cases, spacing: str = "wide") -> str:
    steps_range = STEPS[spacing]
    lines = [
        f"# P12 · шаг BUY от {min(steps_range)} до {max(steps_range)}% по числу рынков",
        "",
        "В названии w — дни наблюдения за проколами, s — дни для волатильности. "
        "Порог прокола 3%. Локальный TP 8%. Тренд за 7 дней, просадка для рейтинга за 30. "
        "Сравнение с 30/7 на такой же динамической сетке.",
    ]
    return "\n".join(lines) + "\n" + tables(scores, cases, "30/7")


def tables(scores: list[Row], cases: Cases, reference: str) -> str:
    lines = [
        "",
        "Для каждого столбца взят худший результат из четырёх сценариев. "
        "Equity, реализованный PnL и RP даны в среднем за месяц в процентах от 10 000 USDT. "
        "RP учитывает только прибыльные закрытия, PnL включает убытки. "
        "Просадка рассчитана по дневным закрытиям UTC. Удержание взвешено по USDT. "
        "Пропуски — бирже-месяцы с данными без сделок. Цель требует роста Equity от 10% "
        "и полного охвата во всех сценариях. Если цель не достигнута, порядок строк "
        "отражает охват и стабильность и сам по себе не означает пригодности стратегии.",
        "",
        "| Вариант | Equity % | PnL % | RP % | Просадка % | Дней ниже пика | "
        "Удержание, дни | Худшие 30 дней % | Пропуски | Цель |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in scores:
        lines.append(
            f"| {r['config_id']} | {fmt(F(r['growth']))} | {fmt(F(r['pnl']))} | "
            f"{fmt(F(r['profit']))} | {fmt(F(r['dd']))} | {r['days_below']} | "
            f"{fmt(F(r['hold']))} | {fmt(F(r['worst_30d']))} | {r['missed']} | "
            f"{'да' if r['target'] else 'нет'} |"
        )
    lines += [
        "",
        "## Сравнение внутри каждого периода",
        "",
        "Отдельные старты 1 ноября 2024 и 2025, конец 31 октября 2026. "
        "Периоды пересекаются. Δ — разница среднемесячного роста Equity в п. п. "
        f"относительно {reference} при том же порядке цен. Доля проколов измерена в прибыли "
        "по локальным TP. По каждой бирже указаны BUY / SELL и активные месяцы из доступных.",
    ]
    for period in PERIODS:
        lines += ["", "### " + period.upper(), ""]
        for r in scores:
            cid = r["config_id"]
            c = cases[cid, period]
            wick = c["wick_share_local_pct"]
            venue = " · ".join(
                f"{v} {x['buy_count']}/{x['sell_count']} "
                f"({x['active_months']}/{x['available_months']})"
                for v, x in sorted(c["venues"].items())
            )
            steps = ", ".join(
                f"{s}% × {n}"
                for s, n in sorted(c["cycle_step_counts"].items(), key=lambda x: int(x[0]))
            )
            lines += [
                f"- [{cid}](http://127.0.0.1:8888/module1/backtesting/?record={c['uid']}) "
                f"Equity {fmt(F(c['growth']))}% · Δ {fmt(F(r['growth_delta_pp'][period]), True)} · "
                f"PnL {fmt(F(c['monthly_realized_pnl']))}% · "
                f"RP {fmt(F(c['monthly_realized_profit']))}% · "
                f"проколы {fmt(F(wick)) + '%' if wick is not None else '—'}",
                "  - " + venue,
                "  - Шаг и число сеток · " + (steps or "нет сеток"),
            ]
    return "\n".join(lines) + "\n"


def main(root: Path) -> None:
    digest = run.read_json(root / "status.json")["results_sha256"]
    verified(root / "results.json", digest)
    cases = load(root, "windows")
    spacing = run.read_json(root / "adaptive.json")["spacing"]
    scores = compare(cases, spacing)
    document = dict(
        results_sha256=digest,
        spacing=spacing,
        control=config_id(spacing, 30, 7),
        ranking=scores,
        scenarios=[dict(config_id=k, period=p, **v) for (k, p), v in sorted(cases.items())],
    )
    write(root / "windows-report.json", document)
    (root / "windows-report.md").write_text(render(scores, cases, spacing), encoding="utf8")


def combined(queue: Path, previous: Path | None = None) -> None:
    """Compare identical observation windows against A on the same price path."""
    cases: Cases = {}
    metrics = {}
    hashes = {}
    common = None
    builds: dict[str, str] = {}
    series = {"a": "narrow", "b": "narrow5", "c": "narrow6"}
    if previous is not None:
        series.update(d="narrow7", e="medium", f="narrow9", g="narrow10")
        proof = run.read_json(queue / "extended-check.json")
        require(proof["matched"] == 9 and proof["records"] > 0, "unverified build comparison")
        builds = {"abc": proof["old"], "defg": proof["new"]}
    # A may have started before a verified performance rebuild for B–G.
    transition = (previous or queue) / "performance-check.json"
    if transition.exists():
        proof = run.read_json(transition)
        require(
            proof["matched"] == 9
            and proof["records"] > 0
            and proof["series_sha256"] == proof["reference_sha256"]
            and len(proof["series_sha256"]) == 64
            and (not builds or (builds["abc"], builds["defg"]) == (proof["old"], proof["new"])),
            "unverified performance build",
        )
        builds = {"a": proof["old"], "bc": proof["new"]}
        if previous is not None:
            builds["defg"] = proof["new"]
    for key, spacing in series.items():
        group = "abc" if key in "abc" else "defg"
        parent = previous if previous is not None and group == "abc" else queue
        if "bc" in builds and group == "abc":
            group = "a" if key == "a" else "bc"
        root = parent.with_name(parent.name + "-" + key)
        handoff = run.read_json(root / "handoff.json")
        status = run.read_json(verified(root / "status.json", handoff["status_sha256"]))
        study = run.read_json(verified(root / "study.json", status["study_sha256"]))
        meta = study["adaptive"]
        inputs = (meta["templates"], meta["windows_features_v1"])
        builds.setdefault(group, study["binary_sha256"])
        doc = run.read_json(verified(root / "windows-report.json", handoff["report_sha256"]))
        require(
            status["status"] == "COMPLETE"
            and study["binary_sha256"] == builds[group]
            and doc["spacing"] == meta["spacing"] == spacing
            and doc["results_sha256"] == status["results_sha256"]
            and (common is None or common == inputs),
            "incompatible grid comparison",
        )
        common = inputs
        hashes[key] = handoff["report_sha256"]
        rows = {(r["config_id"], r["period"]): r for r in doc["scenarios"]}
        for r in compare(rows, spacing):
            metrics[r["config_id"]] = r
        cases.update(rows)
    scores = ranking(cases)
    limits = ", ".join(f"{k.upper()} — {max(STEPS[v])}%" for k, v in series.items())
    lines = [
        "# P12 · динамический шаг BUY при одинаковых окнах",
        "",
        f"Начальный шаг при одном рынке для {limits}. "
        "Каждый дополнительный рынок уменьшает шаг на один процентный пункт до 3%. "
        "Все показатели взяты по худшему из четырёх сценариев. "
        "Для Δ сначала сравниваем рост Equity с A при том же окне и порядке цен, "
        "затем показываем наименьшую и наибольшую разницу в п. п.",
        "",
        *(
            [
                "Серии A–C и D–G используют две сборки. На общем отрезке архива совпали "
                "состояния девяти контрольных расчётов A–C. Полный период повторно не считали.",
                "",
            ]
            if previous is not None
            else []
        ),
        "| Вариант | Цель и охват | Equity %/мес | Δ к A | PnL %/мес | RP %/мес | "
        "Просадка % | Дней ниже пика | Удержание, дни | Пропуски бирже-месяцев |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in scores:
        cid = r["config_id"]
        r.update(metrics[cid])
        delta = {}
        for period in PERIODS:
            c = cases[cid, period]
            mr = c["mr_v1"]
            ref = cases[config_id("narrow", mr["wick_days"], mr["sigma_days"]), period]
            require(c["funding"] == ref["funding"], "different venue allocation")
            delta[period] = F(c["growth"]) - F(ref["growth"])
        r["delta_vs_a_pp"] = {p: str(d) for p, d in delta.items()}
        low, high = min(delta.values()), max(delta.values())
        lines.append(
            f"| {cid} | {'да' if r['target'] else 'нет'} | {fmt(F(r['growth']))} | "
            f"{fmt(low, True)} … {fmt(high, True)} | {fmt(F(r['pnl']))} | "
            f"{fmt(F(r['profit']))} | {fmt(F(r['dd']))} | {r['days_below']} | "
            f"{fmt(F(r['hold']))} | {r['missed']} |"
        )
    (queue / "comparison.md").write_text("\n".join(lines) + "\n", encoding="utf8")
    write(queue / "comparison.json", dict(reports=hashes, builds=builds, ranking=scores))


if __name__ == "__main__":
    if len(sys.argv) in (3, 4) and sys.argv[1] == "--combined":
        combined(Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) == 4 else None)
    else:
        main(Path(sys.argv[1]))
