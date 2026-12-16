"""Compare executed SELL days on observed calendars, exact RP and invested-USDT holding."""

from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts.research_accounting_output import require
from scripts.risk_factorial_report import FOLDS, get_bin
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES
from scripts.tp_adaptive_validation import selection_bias
from scripts.tp_fast_bayes import posterior
from scripts.tp_sell_study_report import money_paths
from scripts.turnover_days import score

Row = dict[str, Any]


def sell_share(s: Row) -> F | None:
    floors = []
    for o in ORDERS:
        days = s["orders"][o]["venue_days"]
        require(set(days) == set(VENUES), "incomplete venue-day roster")
        for v in days.values():
            require(0 <= v["sell_days"] <= v["active"] <= v["available"], "invalid SELL calendar")
        available = [F(v["sell_days"], v["available"]) for v in days.values() if v["available"]]
        if not available:
            return None
        floors.append(min(available))
    return min(floors)


def selection(scores: Row) -> Row:
    pts = {}
    for k, s in scores.items():
        sell = sell_share(s)
        if (
            s["possible"]
            and s["active"] == s["possible"]
            and sell is not None
            and s["rp"] is not None
            and s["days"] is not None
        ):
            pts[k] = (F(s["rp"]), -F(s["days"]), sell)
    ordered = sorted(pts, key=lambda k: (*(-v for v in pts[k]), k))
    front: list[str] = []
    for k in ordered:
        rp, hold, sell = pts[k]
        if not any(pts[j] != pts[k] and pts[j][1] >= hold and pts[j][2] >= sell for j in front):
            front.append(k)
    hits = [k for k in front if pts[k][0] >= 10]
    # Show alternatives without manufacturing a primary control or a distance for "close".
    short = min(hits, key=lambda k: (-pts[k][1], -pts[k][2], -pts[k][0], k)) if hits else None
    return dict(
        fully_covered=len(pts),
        target_hits=sum(p[0] >= 10 for p in pts.values()),
        pareto=front,
        shortest_at_target=short,
        highest_covered_rp=ordered[0] if ordered else None,
    )


def publish(root: Path, st: Row, receipts: list[Row], roster: set[str]) -> None:
    controls = st["anchors"]
    refs = [p["data"] for p in receipts]
    parents = {k: k for k in controls}
    for p in receipts:
        for cid in p["cases"]:
            parents[cid] = p["anchor"]
    scores: Row = {}
    paths: Row = {}
    folds: dict[int, Row] = {n: {} for n in FOLDS}
    sources = [(v["results"], {k}) for k, v in controls.items()]
    sources += [(p["data"], set(p["cases"])) for p in receipts]
    for ref, cases in sources:
        data = get_bin(ref)
        require(
            cases <= data["scores"].keys() and scores.keys().isdisjoint(cases),
            "duplicate or missing trajectory",
        )
        for cid in sorted(cases):
            s = data["scores"][cid]
            m = data["monthly"][cid]
            require(
                s == score(m, 0, 24) and s["possible"] == 150, "monthly or source coverage mismatch"
            )
            share = sell_share(s)
            scores[cid] = dict(s, sell_day_share=str(share) if share is not None else None)
            paths.update(money_paths({cid: m}))
            for n in FOLDS:
                folds[n][cid] = score(m, 0, n)
    require(
        set(scores) == roster | controls.keys() and not roster.intersection(controls),
        "portfolio roster mismatch",
    )
    result = selection(scores)
    finalists = set(controls)
    finalists.update(v for v in (result["shortest_at_target"], result["highest_covered_rp"]) if v)
    decisions = {}
    for n, prefix in folds.items():
        train = selection(prefix)
        choice = train["shortest_at_target"] or train["highest_covered_rp"]
        decisions[n] = dict(train_months=n, choice=choice, held_months=3, held={})
    panel: Row = {}
    venues: Row = {}
    months: list[str] = []
    for ref, cases in sources:
        wanted = cases & (finalists | {d["choice"] for d in decisions.values()})
        if not wanted:
            continue
        data = get_bin(ref)
        for cid in sorted(wanted):
            m = data["monthly"][cid]
            if cid in finalists:
                panel[cid] = data["panels"][cid]
                venues[cid] = data["exchanges"][cid]
                months = [v["month"] for v in m["ohlc"]]
            for n, item in decisions.items():
                if cid == item["choice"] or cid in controls:
                    item["held"][cid] = score(m, n, n + 3)
    for item in decisions.values():
        require(
            set(item["held"]) == set(controls) | ({item["choice"]} if item["choice"] else set()),
            "missing held-out trajectory",
        )
    validation = dict(
        walk_forward=list(decisions.values()),
        selection_bias=selection_bias(paths),
        scope="new two-year trials plus both frozen controls; exploratory retrospective validation",
        bootstrap={
            str(b): posterior(
                panel,
                months,
                b,
                draws=16384,
                seed=20261213,
                references={k: None if k in controls else parents[k] for k in panel},
            )
            for b in (3, 6)
        },
    )
    target = root / "comparison.bin"
    save_binary(
        target,
        dict(
            scores=scores,
            decision=result,
            controls=list(controls),
            packets=refs,
            venue_totals_for_finalists=venues,
            validation=validation,
        ),
    )
    lines = [
        "# Результаты за ноябрь 2024 — октябрь 2026",
        "",
        f"Новых конфигураций {len(roster)}, контролей {len(controls)}. "
        f"Полное покрытие получили {result['fully_covered']}. "
        f"Достигли 10% в обоих порядках при полном покрытии {result['target_hits']}.",
        "",
        "| Конфигурация | Средний RP OHLC / OLHC, % | Удержание, суток | "
        "Дни с исполненным SELL на наименее активной бирже, % |",
        "|---|---:|---:|---:|",
    ]
    for cid in sorted(finalists):
        s = scores[cid]
        rates = " / ".join(f"{float(F(s['orders'][o]['pct'])):.3f}" for o in ORDERS)
        lines.append(
            f"| {cid} | {rates} | {float(F(s['days'])):.3f} | "
            f"{100 * float(F(s['sell_day_share'])):.2f} |"
        )
    lines += [
        "",
        "| Конфигурация | Порядок | Биржа | BUY | SELL | Дни с SELL / дни с данными | "
        "Месяцы с торговлей / с данными |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for cid in sorted(finalists):
        for o in ORDERS:
            for v in VENUES:
                trades = venues[cid][o][v]
                days = scores[cid]["orders"][o]["venue_days"][v]
                lines.append(
                    f"| {cid} | {o.upper()} | {v} | {trades['buys']} | {trades['sells']} | "
                    f"{days['sell_days']}/{days['available']} | "
                    f"{trades['active']}/{trades['available']} |"
                )
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    freeze(
        root / "publication.json",
        dict(
            status="VERIFIED",
            study=descriptor(root / "study.json"),
            schedule=descriptor(root / "schedule.json"),
            new_configurations=len(roster),
            controls=list(controls),
            new_trajectories=2 * len(roster),
            records_per_trajectory=st["records"],
            inputs_after=descriptor(root / "final-inputs/input-verification.json"),
            comparison=descriptor(target),
            report=descriptor(root / "RESULTS.md"),
        ),
    )
