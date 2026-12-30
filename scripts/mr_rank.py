"""Matched hourly funding-order controls and integer rank/listing ladders."""

from __future__ import annotations

import sys
from pathlib import Path

from scripts import mr_defense
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import snapshot_study
from scripts.mr_study import Row, output_plan
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

SCHEMA = "grid-mr-rank-v1"
GROUPS = ("either", "up")
CAPS = (10, 20, 30, 50)


def variants(control: Row, group: str) -> list[Row]:
    require(group in GROUPS, "unknown wick direction")
    prior = mr_defense.variants(control)
    d01, d11, d08 = prior[0], prior[10], prior[7]
    controls = [
        dict(d01, id="P12-R01-P7-w30-top"),
        dict(d11, id="P12-R02-P7-w30-half"),
        dict(d08, id="P12-R03-P90-w60-top"),
        dict(
            d08,
            id="P12-R04-P90-w60-half",
            portfolio_selection_v1=d11["portfolio_selection_v1"],
            mr_v1=dict(d08["mr_v1"], venue_half=True, review_minutes=60),
        ),
    ]
    start = 5 if group == "either" else 9
    return (controls if group == "either" else []) + [
        dict(
            d08,
            id=f"P12-R{i:02d}-{group}-{cap}",
            mr_v1=dict(d08["mr_v1"], spacing="ranked", max_step_pct=cap, wick_signal=group),
        )
        for i, cap in enumerate(CAPS, start)
    ]


def packet(root: Path, name: str, meta: Row) -> Row:
    period, group = name[:7], name[8:]
    require(
        meta["schema"] == SCHEMA
        and meta["stage"] == "rank"
        and period in PERIODS
        and group in GROUPS
        and name == f"{period}-{group}",
        "invalid rank packet",
    )
    base = run.read_json(root / "templates" / f"{period}.json")
    require(
        _scientific_hash(base) == meta["templates"][period]
        and base["usdt_listings_v1"] is True
        and "all_quote_listings_v1" not in base
        and base.get("listing_days_v1", 30) == 30
        and base["market_rules_v1"]["sha256"] == run.sha256(root / "calendar.json"),
        "changed rank baseline",
    )
    if group == "up":
        base["windows_features_v1"] = meta["upper_windows"]
    return dict(
        base,
        configurations=variants(base["configurations"][0], group),
        threads=4,
        audit_threads=4,
        resume=False,
        output_dir=str(root / "runs" / name / "engine"),
    )


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    verified(root / "controls.json", meta["controls_sha256"])
    return {
        name: packet(root, name, meta)
        for period in PERIODS
        for group in GROUPS
        for name in (f"{period}-{group}",)
    }


def check_packet(root: Path, name: str, rows: list[Row], plan: Row, meta: Row) -> None:
    expected = output_plan(packet(root, name, meta), plan)
    require(_scientific_hash(plan) == _scientific_hash(expected), "changed rank experiment")
    for cfg, row in zip(expected["configurations"], rows, strict=True):
        wick = row["wicks"]
        policy = cfg["mr_v1"]
        steps = row["cycle_step_counts"].keys()
        require(
            row["period"] == name[:7]
            and row["config_id"] == row["label"] == cfg["id"]
            and row["funding"] == cfg["venue_funding_v1"]
            and row["mr_v1"] == policy
            and row["listing_days_v1"] == 30
            and steps == row["cycle_level_counts"].keys()
            and steps <= {str(s) for s in range(3, policy.get("max_step_pct", 4) + 1)}
            and (steps or not row["buy_count"])
            and 0 <= wick["wick_reversals"] <= wick["wick_buys"] <= row["buy_count"],
            "inconsistent rank, grid or fills",
        )


def prepare(root: Path, binary: Path, defense: Path, cache: Path) -> None:
    prior, rows = mr_defense._archive(defense)
    require(prior["adaptive"]["stage"] == "defense", "expected defense baseline")
    plan = run.read_json(cache / "plan.json")
    receipt = run.read_json(cache / "receipt.json")
    require(
        plan["upper_wicks_v1"] is True
        and receipt["schema"] == "grid-windows-receipt-v1"
        and receipt["path"] == str(cache / "windows.bin")
        and receipt["scanned_records"] > 0
        and verified(cache / "windows.bin", receipt["sha256"]).stat().st_size == receipt["bytes"],
        "wrong upper windows",
    )
    for p in PERIODS:
        base = run.read_json(defense / "templates" / f"{p}.json")
        require(
            plan["selection_features"] == base["selection_features"]
            and plan["market_rules_v1"] == base["market_rules_v1"]
            and receipt["trade_count"] == len(base["sources"]) == 5212,
            "changed feature inputs",
        )
    controls = {r["period"]: r for r in rows if r["config_id"] == "P12-D08-P90-w60-top"}
    require(controls.keys() == set(PERIODS), "missing D08 references")
    meta = dict(
        schema=SCHEMA,
        stage="rank",
        templates=prior["adaptive"]["templates"],
        prior=str(defense),
        prior_results_sha256=run.sha256(defense / "results.json"),
        upper_windows={k: receipt[k] for k in ("path", "sha256")},
    )
    mr_defense._copy_inputs(root, defense, prior, controls, meta)
    snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit("mr_rank NEW_ROOT GRID_BACKTEST DEFENSE_ROOT UPPER_CACHE")
    prepare(*(Path(arg).resolve() for arg in sys.argv[1:]))
