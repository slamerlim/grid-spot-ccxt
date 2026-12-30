"""Five fixed spot leaders, with a funded resting BUY grid and independent LIMIT exits."""

from __future__ import annotations

import argparse
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_sources import refresh_bingx_rules
from scripts.results_accounting import verified
from scripts.run_daily_balances import Batch, replay_plan
from scripts.run_global_tp_release import ORDERS, WINDOWS
from scripts.run_stability import replay, status

Row = dict[str, Any]
TEMPLATES = {
    "standard": "d2d200915715fd7fc691db044f985d08fcbc5543d851e158adadc51a0c45749f",
    "complete": "7c018c7b47d82f63d5958785e8d3fbf5a6bb73dd41cb0cc375b2687ac1e4018e",
}
LEADERS = dict(
    zip(
        "ABCDE",
        [
            "s10-t14-e10-g04+ps-k16-protected-fixed-venue-seats-d50-a30-cancel-ranktp0-ranked-r120",
            "s10-t14-e08-g04+ps-k16-protected-fixed-venue-seats-d50-a30-cancel-ranktp0-ranked-r120",
            "s10-t16-e08-g02+ps-k16-protected-fixed-venue-seats-d55-a21-cancel-ranktp1-ranked",
            "s10-t16-e10-g04+ps-k20-protected-fixed",
            "s10-t16-e10-g04+ps-k40-protected-fixed",
        ],
        strict=True,
    )
)
READERS = 6
BUILD = "build-grid-no-delay/grid_backtest"
PREVIOUS_BUILD = "build-five-nonempty/grid_backtest"


@lru_cache(maxsize=2)
def template(history: Path, group: str) -> Row:
    path = history / f"stability-r10/24-ohlc-{group}/plan.json"
    return run.read_json(verified(path, TEMPLATES[group]))


def variant(history: Path, base: str, months: int, order: str) -> Row:
    require(base in LEADERS and order in ORDERS and months in (12, 24), "invalid study")
    observed = base in ("A", "B", "C")
    plan = template(history, "standard" if observed else "complete").copy()
    config = plan["configurations"][{"A": 0, "B": 3, "C": 4, "D": 0, "E": 0}[base]].copy()
    config["id"] = LEADERS[base]
    if base == "C":
        config["global_tp_pct"] = "1.0"
    if base == "E":
        config["portfolio_selection_v1"] = dict(config["portfolio_selection_v1"], top_k=40)
        plan["selection_review_minutes"] = 60
    config.update(
        prepost_full_grid_v1=True, independent_minute_tp_cycles_v1=True, tp_freshness_v1="portfolio"
    )
    plan.pop("review_pending_sell_once_after_hour_v1", None)
    # The frozen R10 template predates the fully posted LIMIT grid.
    plan.pop("delay_buy_1m_v1", None)
    plan.update(
        reprice_sell_on_scope_tp_v1=True,
        reprice_sell_on_new_minute_v1=True,
        release_closed_pairs_on_venue_tp_v1=True,
    )
    start, end = WINDOWS["annual" if months == 12 else "continuous"]
    plan.update(
        configurations=[config], start_ms=start, end_ms=end, intraminute_order_v1=order.upper()
    )
    return plan


def design(
    root: Path, binary: Path, *, compare_empty: bool = False, previous: bool = False
) -> tuple[Row, dict[str, Row]]:
    history = root.parent
    sources = template(history, "standard")["sources"]
    require(
        len({s["id"] for s in sources}) == len(sources) == 5212
        and len({s["venue"] for s in sources}) == 7
        and sources == template(history, "complete")["sources"],
        "source roster drift",
    )
    jobs: dict[str, Row] = {}
    cases: list[Row] = []
    if not previous:
        sources = refresh_bingx_rules(sources)
    for months in (12, 24):
        for order in ORDERS:
            for group in ("ABC", "D", "E"):
                name = f"{months}-{order}-{group}"
                folder = root / name
                plan = variant(history, group[0], months, order)
                for base in group:
                    part = variant(history, base, months, order)
                    cfg = part.pop("configurations")[0]
                    require(
                        plan == dict(part, configurations=plan["configurations"]),
                        "incompatible clocks",
                    )
                    if base != group[0]:
                        plan["configurations"].append(cfg)
                    cases.append(
                        dict(
                            base=base,
                            stage="prepost",
                            months=months,
                            order=order,
                            config_id=cfg["id"],
                            folder=str(folder),
                        )
                    )
                if compare_empty:
                    for case, cfg in zip(
                        cases[-len(group) :], plan["configurations"].copy(), strict=True
                    ):
                        cid = cfg["id"] + "-empty-reset"
                        plan["configurations"].append(
                            dict(cfg, id=cid, empty_reset_control_v1=True)
                        )
                        cases.append(dict(case, stage="empty-reset", config_id=cid))
                plan["sources"] = sources
                jobs[name] = replay_plan(Batch(binary, plan), folder, 6, READERS)
    require(
        len(cases) == (40 if compare_empty else 20) and len(jobs) == 12,
        "missing full-grid scenarios",
    )
    manifest: Row = dict(
        schema="grid-five-prepost-v2" if previous else "grid-five-prepost-v3",
        compare_empty=compare_empty,
        binary_sha256=run.sha256(binary),
        templates=TEMPLATES,
        leaders=LEADERS,
        cases=cases,
        packets=list(jobs),
    )
    if not previous:
        manifest["bingx_limit_notional_v1"] = True
        manifest["sources_sha256"] = hashlib.sha256(
            json.dumps(sources, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    return manifest, jobs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument(
        "--compare-empty",
        action="store_true",
        help="Pair each strategy with the old empty TP reset, using identical global valuation",
    )
    args = parser.parse_args()
    root = args.root.resolve()
    binary = root.parent / BUILD
    manifest, plans = design(root, binary, compare_empty=args.compare_empty)
    path = root / "study.json"
    if args.resume:
        require(run.read_json(path) == manifest, "study changed")
    else:
        root.mkdir()
        run.write_json(path, manifest)
    if args.prepare:
        print(len(plans), "packets", len(manifest["cases"]), "observations")
        return
    try:
        # Start longer two-year packets first so they overlap other readers.
        replay(root, binary, dict(reversed(list(plans.items()))), readers=READERS)
        status(root, "REPLAY_COMPLETE", completed=sorted(plans), packets=len(plans))
    except BaseException as exc:
        status(
            root,
            "STOPPED",
            completed=sorted(n for n in plans if (root / n / "verified.json").exists()),
            packets=len(plans),
            reason=str(exc),
        )
        raise


if __name__ == "__main__":
    main()
