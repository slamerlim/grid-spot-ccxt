"""Match P12-A-step-cap outcomes by start and price path, varying listing recency."""

from __future__ import annotations

import sys
from fractions import Fraction as F
from itertools import product
from pathlib import Path

from scripts import research_sweep as run
from scripts.mr_adaptive_report import load
from scripts.mr_inputs import write
from scripts.mr_isolation_report import PERIODS, Cases, Row, fmt
from scripts.mr_windows_report import compare_controls, tables
from scripts.research_accounting_output import require
from scripts.results_accounting import verified

CONTROL = "P12-A-step-cap-L30"
TEST = "P12-A-step-cap-L07"
LONG = "P12-A-step-cap-L90"


def compare(cases: Cases, *, extended: bool = False) -> tuple[list[Row], list[Row]]:
    controls = {CONTROL: CONTROL, TEST: CONTROL}
    if extended:
        controls[LONG] = CONTROL
    require(set(cases) == {(k, p) for k in controls for p in PERIODS}, "incomplete age study")
    scores = compare_controls(cases, controls)
    changes = []
    for cid, period in product((k for k in controls if k != CONTROL), PERIODS):
        base, test = cases[CONTROL, period], cases[cid, period]
        require(
            base["listing_days_v1"] == 30
            and test["listing_days_v1"] == int(cid[-2:])
            and base["mr_v1"] == test["mr_v1"]
            and {v: x["available_months"] for v, x in base["venues"].items()}
            == {v: x["available_months"] for v, x in test["venues"].items()},
            "inconsistent listing comparison",
        )
        for case in (base, test):
            buys = sum(v["buy_count"] for v in case["venues"].values())
            wicks = case["wicks"]["wick_buys"]
            require(0 <= wicks <= buys, "inconsistent wick BUY count")
            case["wick_share_buy_pct"] = str(F(100 * wicks, buys)) if buys else None
            case["open_spent"] = case["tp_wait"]["open_cost"]
        delta: Row = {"period": period}
        if extended:
            delta["config_id"] = cid
        for key in (
            "growth",
            "monthly_realized_pnl",
            "monthly_realized_profit",
            "dd",
            "days_below",
            "hold",
            "wick_share_buy_pct",
            "wick_share_local_pct",
            "spent_peak",
            "open_spent",
        ):
            delta[key] = (
                str(F(test[key]) - F(base[key]))
                if test[key] is not None and base[key] is not None
                else None
            )
        changes.append(delta)
    return scores, changes


def _delta(value: str | None) -> str:
    if value is None:
        return "—"
    n = F(value)
    if 0 < abs(n) < F(1, 100):
        return f"{float(n):+.3g}".replace(".", ",")
    return fmt(n, True) if n else "0"


def render(cases: Cases, scores: list[Row], changes: list[Row]) -> str:
    variants = "L07 и L90" if (LONG, "24-ohlc") in cases else "L07"
    lines = [
        "# P12-A-step-cap · срок учёта листинга",
        "",
        "Число после L — срок учёта последней закрытой свечи рынка в сутках. "
        "Известные остановки торгов исключают рынок сразу. Считаются только пары к USDT. "
        "При одном рынке шаг новой сетки 4%, при нескольких 3%. "
        "Во всех вариантах волатильность оценивается за 7 суток, проколы за 30 суток. "
        "Это симуляция по свечам с историческими допущениями B1.",
        "",
        f"## Изменение относительно L30 для {variants}",
        "",
        "В каждой строке вычтен результат L30 того же сценария. Положительное изменение "
        "просадки означает рост риска. Дни ниже пика — самая длинная серия дневных "
        "закрытий Equity ниже прежнего максимума, включая незавершённую серию.",
        "",
        "| Сценарий | Рост Equity в месяц, п. п. | Просадка, п. п. | Дни ниже пика | "
        "Удержание, дни | BUY на тенях, п. п. | RP локальных TP на тенях, п. п. | "
        "Пик spent, USDT | Остаток в TP, USDT |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for d in changes:
        values = " | ".join(
            _delta(d[k])
            for k in (
                "growth",
                "dd",
                "days_below",
                "hold",
                "wick_share_buy_pct",
                "wick_share_local_pct",
                "spent_peak",
                "open_spent",
            )
        )
        lines.append(f"| {d.get('config_id', TEST)[-3:]} {d['period']} | {values} |")
    lines += [
        "",
        "BUY на тенях — доля покупок, когда только Low опустился ниже лимита. "
        "Для локальных TP показана доля прибыли от продаж, когда только High превысил лимит. "
        "Остаток в TP — занятый spent на конец периода после биржевого или глобального сигнала.",
        "",
        "## Устойчивость и активность по биржам",
    ]
    return "\n".join(lines) + "\n" + tables(scores, cases, "L30")


def main(root: Path) -> None:
    digest = run.read_json(root / "status.json")["results_sha256"]
    verified(root / "results.json", digest)
    cases = load(root, "age")
    extension = {}
    if any(cid == LONG for cid, _ in cases):
        require(set(cases) == {(LONG, p) for p in PERIODS}, "incomplete L90 results")
        ref = run.read_json(root / "adaptive.json")["reference"]
        archive = run.read_json(verified(root / "reference.json", ref["report_sha256"]))
        require(
            archive["results_sha256"] == ref["results_sha256"]
            and len(archive["scenarios"]) == 2 * len(PERIODS),
            "inconsistent reference",
        )
        for row in archive["scenarios"]:
            key = row.pop("config_id"), row.pop("period")
            require(key not in cases, "repeated age scenario")
            cases[key] = row
        extension["reference_results_sha256"] = ref["results_sha256"]
    scores, changes = compare(cases, extended=bool(extension))
    write(
        root / "age-report.json",
        dict(
            results_sha256=digest,
            **extension,
            ranking=scores,
            differences=changes,
            scenarios=[dict(config_id=k, period=p, **v) for (k, p), v in sorted(cases.items())],
        ),
    )
    (root / "age-report.md").write_text(render(cases, scores, changes), encoding="utf8")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
