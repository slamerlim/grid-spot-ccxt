"""Compare daily outcomes of the three new rankings to the pinned L30 control."""

from __future__ import annotations

import sys
from fractions import Fraction as F
from pathlib import Path

from scripts import research_sweep as run
from scripts.mr_adaptive_report import load
from scripts.mr_inputs import write
from scripts.mr_isolation_report import PERIODS, Cases, Row
from scripts.mr_rank90 import CHANGES, CONTROL, IDS
from scripts.mr_windows_report import compare_controls, tables
from scripts.research_accounting_output import require
from scripts.results_accounting import verified


def compare(cases: Cases) -> list[Row]:
    require(
        set(cases) == {(cid, p) for cid in (CONTROL, *IDS) for p in PERIODS},
        "incomplete rank90 comparison",
    )
    for period in PERIODS:
        base = cases[CONTROL, period]
        for cid, change in zip(IDS, CHANGES.values(), strict=True):
            test = cases[cid, period]
            require(
                base["listing_days_v1"] == test["listing_days_v1"] == 30
                and test["mr_v1"] == base["mr_v1"] | change
                and {v: x["available_months"] for v, x in base["venues"].items()}
                == {v: x["available_months"] for v, x in test["venues"].items()},
                "rank90 comparison changed policy or coverage",
            )
            buys = sum(x["buy_count"] for x in test["venues"].values())
            wicks = test["wicks"]["wick_buys"]
            require(0 <= wicks <= buys, "invalid wick count")
            test["wick_share_buy_pct"] = str(F(100 * wicks, buys)) if buys else None
            test["open_spent"] = test["tp_wait"]["open_cost"]
    return compare_controls(cases, dict.fromkeys((CONTROL, *IDS), CONTROL))


def main(root: Path) -> None:
    digest = run.read_json(root / "status.json")["results_sha256"]
    verified(root / "results.json", digest)
    cases = load(root, "rank90")
    ref = run.read_json(root / "adaptive.json")["reference"]
    old = run.read_json(verified(root / "reference.json", ref["report_sha256"]))
    require(old["results_sha256"] == ref["results_sha256"], "wrong L30 results")
    for row in old["scenarios"]:
        if row["config_id"] == CONTROL:
            key = row.pop("config_id"), row.pop("period")
            require(key not in cases, "duplicate L30 scenario")
            cases[key] = row
    scores = compare(cases)
    write(
        root / "rank90-report.json",
        dict(
            results_sha256=digest,
            reference_results_sha256=ref["results_sha256"],
            ranking=scores,
            scenarios=[dict(config_id=k, period=p, **v) for (k, p), v in sorted(cases.items())],
        ),
    )
    text = """# P12-A-step-cap · 90 суток для рейтинга

Контроль L30 использует protected с волатильностью за 7 суток. У protected90
изменено только окно волатильности. Тренд за 7 суток и просадка за 30 сохранены.
ABN10 и ABN EQB измеряют пересечения уровней за 90 суток до полуночи UTC
с обходом OHLC. Измерительный шаг 10% у ABN10 и 10–50% по листингам у ABN EQB.
ABN требует 7 суток после начала истории и затем 90 суток наблюдения с минимум
двумя свечами. После смены единиц или идентичности история собирается заново.
Доступность рейтинга и доступность свечей показаны раздельно через фактический охват.

У всех вариантов учёт листингов USDT за 30 суток, штраф за проколы за 30 суток,
почасовой топ 220 с резервом бирж, шаг торговой сетки и локальный TP 3–4%.
Стартовые 10 000 USDT разделены между семью биржами. Используются исторические
допущения B1. Первая строка рейтинга следует порядку критериев устойчивости.
"""
    (root / "rank90-report.md").write_text(text + tables(scores, cases, "L30"), encoding="utf8")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
