"""Sequential choices use only complete, published and reconciled four-path results."""

from __future__ import annotations

import sys
from fractions import Fraction as F
from math import sqrt
from pathlib import Path

from scripts import mr_defense_report as defense
from scripts import mr_protection as study
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_retention import measure
from scripts.mr_study import Row
from scripts.research_accounting_output import require
from scripts.results_accounting import verified


def summarize(root: Path, count: int, subset: set[str] | None = None) -> Row:
    _, manifest, cases = defense._read(root, count)
    ids = {c["id"] for c in manifest["catalogue"]}
    if subset is not None:
        require(subset <= ids, "missing controls")
        ids = subset
    retained = measure(root, [r for (cid, _), r in cases.items() if cid in ids])
    scores = {}
    for cid in sorted(ids):
        s = defense._score(cid, cases)
        paths: dict[str, Row] = {}
        for p in PERIODS:
            r = cases[cid, p]
            paths[p] = dict(
                pnl=float(F(r["realized_pnl"]) / (100 * r["months"])),
                dd=float(r["dd"]),
                growth=float(F(r["monthly_equity_pct"])),
                missed={
                    v: m["available_months"] - m["active_months"]
                    for v, m in r["venues"].items()
                    if m["active_months"] < m["available_months"]
                },
                **retained[cid, p],
            )
        row = {
            k: float(s[k])
            for k in ("growth", "pnl", "rp", "buy", "sell", "hold", "dd", "tail", "negative")
        }
        if "wick_reversals" in cases[cid, PERIODS[0]]["wicks"]:
            row["reversals"] = max(
                100 * cases[cid, p]["wicks"]["wick_reversals"] / cases[cid, p]["buy_count"]
                for p in PERIODS
            )
        scores[cid] = dict(
            row,
            eligible=s["screens"][0],
            paths=paths,
            sigma=sqrt(s["variance"]),
            p95=max(r["p95_days"] for r in paths.values()),
            old=max(r["old_usdt"] for r in paths.values()),
        )
    return scores


def order(scores: Row, candidates: list[str], criteria: tuple[str, ...]) -> list[str]:
    """Minimize worst rank, then rank sum. A dominated point cannot win this order."""

    def key(cid: str) -> tuple[int, int, str]:
        ranks = [sum(scores[other][k] < scores[cid][k] for other in candidates) for k in criteria]
        return max(ranks), sum(ranks), cid

    return sorted(candidates, key=key)


def changes(base: Row, stress: Row) -> Row:
    """Only paired changes within a path. Improvements can't hide damage elsewhere."""
    paired = [(base["paths"][p], stress["paths"][p]) for p in PERIODS]
    return dict(
        pnl_drop=max(max(0.0, a["pnl"] - b["pnl"]) for a, b in paired),
        dd_rise=max(max(0.0, b["dd"] - a["dd"]) for a, b in paired),
        old_rise=max(max(0.0, b["old_usdt"] - a["old_usdt"]) for a, b in paired),
        missed=max(sum(b["missed"].values()) for _, b in paired),
    )


def choose(meta: Row, scores: Row, fresh: list[str]) -> Row:
    stage = meta["stage"]
    if stage == study.STAGES[0]:
        eligible = sorted(c for c in fresh if scores[c]["eligible"])
        selected: dict[str, str] = {}
        for objective, keys in (
            ("защита", ("buy", "reversals", "sell")),
            ("устойчивость PnL", ("sigma", "dd", "tail", "negative")),
            ("удержание", ("hold", "p95", "old")),
        ):
            ranked = order(scores, eligible, keys)
            for cid in ranked:
                if cid not in selected.values():
                    selected[objective] = cid
                    break
        parents = meta["buy_controls"] + list(selected.values())
        require(all(scores[c]["eligible"] for c in parents), "ineligible BUY candidate")
        return dict(eligible=eligible, selected=selected, next=[[c, "buy"] for c in parents])

    tests = {}
    for k in fresh:
        cid, side, _ = k.rsplit("-", 2)
        tests[k] = changes(scores[cid], scores[k])
    if stage == study.STAGES[1]:
        parents = [cid for cid, _ in meta["arms"]] + meta["previous_stress"]
        for cid in meta["previous_stress"]:
            k = cid + "-buy-oc"
            tests[k] = changes(scores[cid], scores[k])
        eligible = sorted(
            c for c in parents if scores[c]["eligible"] and scores[c + "-buy-oc"]["eligible"]
        )
        losses = {c: tests[c + "-buy-oc"] for c in eligible}
        ranked = order(losses, eligible, ("pnl_drop", "dd_rise", "old_rise", "missed"))
        finalists = ranked[:2]
        arms = [
            [c, side]
            for c in finalists
            for side in ("sell", "both")
            if side != "sell" or c not in meta["previous_stress"]
        ]
        return dict(eligible=eligible, selected=finalists, changes=tests, next=arms)

    require(stage == study.STAGES[2], "unknown selection stage")
    eligible = []
    for cid in sorted({cid for cid, _ in meta["arms"]}):
        checks = [f"{cid}-{side}-oc" for side in study.MODES]
        for k in checks:
            tests[k] = changes(scores[cid], scores[k])
        if all(scores[k]["eligible"] for k in [cid, *checks]):
            eligible.append(cid)
    return dict(eligible=eligible, changes=tests, next=[])


def render(report: Row) -> str:
    lines = [
        "# P12 · Проверка защиты от проколов",
        "",
        "Минимальный среднемесячный прирост Equity, реализованный PnL и RP в % от старта. "
        "Остальные столбцы показывают худшее из четырёх сочетаний периода и порядка цен. "
        "RP включает только положительные закрытия после комиссий. "
        "Просадка рассчитана по дневным закрытиям. "
        "Возвратом считается Low ниже 97% Open при Close от 97% Open.",
        "",
        "| Конфигурация | Equity | PnL | RP | σ PnL | DD | BUY на тени, % | "
        "BUY на тени с возвратом, % всех BUY | RP локальных SELL на тени, % | "
        "Часы | P95, дн. | >30 дн., USDT | Пропуски, бирже-месяцы |",
        "|---|" + "---:|" * 12,
    ]
    for cid, s in sorted(report["scores"].items()):
        rev = f"{s['reversals']:.2f}" if "reversals" in s else "—"
        missing = max(sum(r["missed"].values()) for r in s["paths"].values())
        lines.append(
            f"| {cid} | {s['growth']:.2f} | {s['pnl']:.2f} | {s['rp']:.2f} | {s['sigma']:.2f} | "
            f"{s['dd']:.2f} | {s['buy']:.2f} | {rev} | {s['sell']:.2f} | {24 * s['hold']:.2f} | "
            f"{s['p95']:.2f} | {s['old']:.2f} | {missing} |"
        )
    lines += [
        "",
        "Удержание взвешено по стоимости покупок. Открытые суммы учитываются до конца периода. "
        "Прочерк означает, что показатель отсутствует в архивной сводке. "
        "Для прохождения требуется рост Equity от 10% в месяц и сделки "
        "в каждом доступном бирже-месяце во всех четырёх сценариях.",
        "",
    ]
    if "changes" in report:
        lines += [
            "## Ухудшение относительно своего контроля",
            "",
            "Максимальное ухудшение внутри одной и той же траектории. Улучшения считаются нулём.",
            "",
            "| Проверка | Потеря PnL, п. п. | Рост DD, п. п. | Рост >30 дн., USDT | Пропуски |",
            "|---|---:|---:|---:|---:|",
        ]
        for k, v in report["changes"].items():
            lines.append(
                f"| {k} | {v['pnl_drop']:.2f} | {v['dd_rise']:.2f} | {v['old_rise']:.2f} | "
                f"{v['missed']} |"
            )
    lines += ["", "## Итог этапа", ""]
    if report["stage"] == study.STAGES[0]:
        lines.extend(f"- {why} — {cid}" for why, cid in report["selected"].items())
    if report["next"]:
        lines.append(
            "Далее проверяются " + ", ".join(f"{c}-{s}-oc" for c, s in report["next"]) + "."
        )
    elif report["eligible"]:
        lines.append("Все четыре режима прошли " + ", ".join(report["eligible"]) + ".")
    else:
        lines.append("Ни один вариант не сохранил порог Equity и охват во всех режимах.")
    lines += [
        "",
        "OC ограничивает цену исполнения указанной стороны фазами Open и Close. "
        "Это проверка чувствительности на том же архиве с допущениями B1. "
        "Биржевые исполнения и объём по свечам не подтверждаются.",
    ]
    return "\n".join(lines) + "\n"


def write_report(root: Path) -> None:
    meta = run.read_json(root / "adaptive.json")
    status = run.read_json(root / "status.json")
    prior = run.read_json(verified(root / "controls.json", meta["controls_sha256"]))
    if meta["stage"] != study.STAGES[0]:
        parent = run.read_json(
            verified(Path(meta["parent"]) / "protection-report.json", meta["parent_report_sha256"])
        )
        require(parent["next"] == meta["arms"] and parent["scores"] == prior, "wrong stress inputs")
    current = summarize(root, 10 if meta["stage"] == study.STAGES[0] else len(meta["arms"]))
    require(not prior.keys() & current.keys(), "repeated OC check")
    scores = prior | current
    report = dict(
        stage=meta["stage"],
        results_sha256=status["results_sha256"],
        scores=scores,
        **choose(meta, scores, sorted(current)),
    )
    run.write_json(root / "protection-report.json", report)
    (root / "protection-report.md").write_text(render(report))


if __name__ == "__main__":
    write_report(Path(sys.argv[1]))
