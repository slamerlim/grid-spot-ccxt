"""Ten matched P12 changes, then BUY-only and finalist-only wick sensitivity checks."""

from __future__ import annotations

import subprocess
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

SCHEMA = "grid-mr-protection-v1"
STAGES = ("protection", "protection_buy", "protection_final")
ARCHIVED = (1, 2, 6, 7, 8)
BUY_CONTROLS = (2, 6, 8)
# Each row changes exactly one field of its numbered D control.
DESIGN = (
    (6, "top_k", 160),
    (7, "top_k", 160),
    (8, "top_k", 160),
    (6, "first_buy_confirm_reviews", 2),
    (7, "first_buy_confirm_reviews", 2),
    (8, "first_buy_confirm_reviews", 2),
    (7, "wick_days", 7),
    (8, "wick_days", 90),
    (8, "wick_days", 180),
    (6, "wick_days", 60),
)
MODES = {"buy": "buy_open_close_only", "sell": "sell_open_close_only", "both": "open_close_only"}


def variants(control: Row) -> list[Row]:
    prior = mr_defense.variants(control)
    result = []
    for i, (d, key, value) in enumerate(DESIGN, 1):
        cfg = prior[d - 1].copy()
        section = "mr_v1" if key == "wick_days" else "portfolio_selection_v1"
        cfg[section] = cfg[section] | {key: value}
        policy, selection = cfg["mr_v1"], cfg["portfolio_selection_v1"]
        label = f"P{policy['sigma_days']}-w{policy['wick_days']:02}-k{selection['top_k']}"
        cfg["id"] = f"P12-E{i:02}-{label}" + ("-r2" if key == "first_buy_confirm_reviews" else "")
        result.append(cfg)
    return result


def groups(control: Row, meta: Row) -> dict[str, list[Row]]:
    new = variants(control)
    if meta["stage"] == STAGES[0]:
        return {"first": new[:5], "second": new[5:]}
    old = mr_defense.variants(control)
    configs = {c["id"]: c for c in [old[d - 1] for d in ARCHIVED] + new}
    arms = meta["arms"]
    buy = meta["stage"] == STAGES[1]
    parents = {cid for cid, _ in arms}
    if buy:
        required = {old[d - 1]["id"] for d in BUY_CONTROLS}
        require(
            required <= parents <= required | {c["id"] for c in new} and len(arms) <= 6,
            "wrong BUY screening group",
        )
    else:
        require(1 <= len(parents) <= 2, "expected one or two finalists")
    expected = {
        (cid, side)
        for cid in parents
        for side in (("buy",) if buy else ("sell", "both"))
        if side != "sell" or cid not in meta["previous_stress"]
    }
    require(
        parents <= configs.keys()
        and len(arms) == len(expected)
        and {(cid, side) for cid, side in arms} == expected,
        "duplicate or missing OC check",
    )
    return {
        "stress": [
            dict(
                configs[cid],
                id=f"{cid}-{side}-oc",
                mr_v1=configs[cid]["mr_v1"] | {MODES[side]: True},
            )
            for cid, side in arms
        ]
    }


def template(root: Path, period: str, meta: Row) -> Row:
    base = run.read_json(root / "templates" / (period + ".json"))
    require(
        meta["schema"] == SCHEMA
        and meta["stage"] in STAGES
        and _scientific_hash(base) == meta["templates"][period]
        and base["usdt_listings_v1"] is True
        and base.get("listing_days_v1", 30) == 30
        and base["selection_review_minutes"] == 60
        and base["market_rules_v1"]["sha256"] == run.sha256(root / "calendar.json")
        and "windows_features_v1" in base
        and "abn_features_v1" not in base,
        "changed P12 protection inputs",
    )
    return base


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    verified(root / "controls.json", meta["controls_sha256"])
    plans = {}
    for period in PERIODS:
        base = template(root, period, meta)
        (control,) = base["configurations"]
        for group, arms in groups(control, meta).items():
            name = period + "-" + group
            slots = len(arms) if group == "stress" or period.startswith("24") else 3
            plans[name] = dict(
                base,
                configurations=arms,
                threads=slots,
                audit_threads=slots,
                resume=False,
                runtime_limits=base["runtime_limits"].copy(),
                output_dir=str(root / "runs" / name / "engine"),
            )
    return plans


def check_packet(root: Path, name: str, rows: list[Row], plan: Row, meta: Row) -> None:
    period, group = name[:7], name[8:]
    require(period in PERIODS, "unknown protection period")
    base = template(root, period, meta)
    configs = groups(base["configurations"][0], meta)[group]
    expected = output_plan(dict(base, configurations=configs), plan)
    require(
        plan["configurations"] == expected["configurations"]
        and _scientific_hash(expected) == _scientific_hash(plan),
        "wrong protection packet",
    )
    for cfg, r in zip(expected["configurations"], rows, strict=True):
        policy, wick = cfg["mr_v1"], r["wicks"]
        counts = r["cycle_step_counts"]
        both = policy.get("open_close_only")
        require(
            r["config_id"] == r["label"] == cfg["id"]
            and r["period"] == period
            and r["funding"] == cfg["venue_funding_v1"]
            and r["mr_v1"] == policy
            and r["listing_days_v1"] == 30
            and counts.keys() == r["cycle_level_counts"].keys()
            and counts.keys() <= {"3", "4"}
            and (counts or not r["buy_count"])
            and 0 <= wick["wick_reversals"] <= wick["wick_buys"] <= r["buy_count"]
            and (not (both or policy.get("buy_open_close_only")) or not wick["wick_buys"])
            and (not (both or policy.get("sell_open_close_only")) or not wick["wick_sells"]),
            f"unverified protection settings or fills for {cfg['id']}",
        )


def prepare_inputs(root: Path, defense: Path, stress: Path) -> None:
    from scripts.mr_protection_report import summarize

    prior, rows = mr_defense._archive(defense)
    comparison, _ = mr_defense._archive(stress)
    parent = prior["adaptive"]
    child = comparison["adaptive"]
    require(
        parent["schema"] == mr_defense.SCHEMA
        and parent["stage"] == "defense"
        and child["stage"] == "defense_stress"
        and child["parent"] == str(defense)
        and child["parent_report_sha256"] == run.sha256(defense / "defense-report.json")
        and child["templates"] == parent["templates"]
        and prior["records"] == comparison["records"],
        "unmatched historic controls",
    )
    for period in PERIODS:
        base = run.read_json(defense / "templates" / (period + ".json"))
        old = mr_defense.variants(base["configurations"][0])
        by_id = {r["config_id"]: r for r in rows if r["period"] == period}
        for d in ARCHIVED:
            cfg = old[d - 1]
            row = by_id[cfg["id"]]
            require(
                row["funding"] == cfg["venue_funding_v1"]
                and row["mr_v1"] == cfg["mr_v1"]
                and dict(cfg, venue_funding_v1=None)
                in [dict(c, venue_funding_v1=None) for c in prior["catalogue"]],
                "changed D control",
            )
    names = {d: old[d - 1]["id"] for d in ARCHIVED}
    require(set(child["finalists"]) == {names[1], names[7]}, "unexpected old OC checks")
    meta = dict(
        schema=SCHEMA,
        stage=STAGES[0],
        templates=parent["templates"],
        usdt_listings_v1=True,
        previous_stress=child["finalists"],
        buy_controls=[names[i] for i in BUY_CONTROLS],
        reference={p.name: run.sha256(p / "results.json") for p in (defense, stress)},
    )
    controls = summarize(defense, 16, set(names.values())) | summarize(stress, 4)
    mr_defense._copy_inputs(root, defense, prior, controls, meta)


def prepare(root: Path, binary: Path, defense: Path, stress: Path) -> None:
    prepare_inputs(root, defense, stress)
    snapshot_study(root, binary)


def follow_up(root: Path) -> None:
    study, _ = mr_defense._archive(root)
    parent = study["adaptive"]
    receipt = run.read_json(root / "handoff.json")
    report = run.read_json(verified(root / "protection-report.json", receipt["report_sha256"]))
    if not report["next"]:
        require(parent["stage"] == STAGES[1] and not report["eligible"], "missing selections")
        print("No eligible finalists after BUY stress.", flush=True)
        return
    stage = STAGES[STAGES.index(parent["stage"]) + 1]
    meta = dict(
        parent,
        stage=stage,
        arms=report["next"],
        parent=str(root),
        parent_report_sha256=receipt["report_sha256"],
    )
    child = root.with_name(
        root.name + "-buy" if stage == STAGES[1] else root.name.removesuffix("-buy") + "-final"
    )
    if not child.exists():
        mr_defense._copy_inputs(child, root, study, report["scores"], meta)
        snapshot_study(child, verified(root / "grid_backtest", study["binary_sha256"]))
    require(
        not child.is_symlink()
        and run.read_json(child / "adaptive.json") == meta
        and run.sha256(child / "grid_backtest") == study["binary_sha256"]
        and run.read_json(child / "controls.json") == report["scores"],
        "unexpected child archive",
    )
    print(stage, report["next"], flush=True)
    with (child / "run.log").open("ab", buffering=0) as log:
        subprocess.run([child / "launch"], stdout=log, stderr=subprocess.STDOUT, check=True)
    require((child / "handoff.json").is_file(), "missing protection report")


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit("mr_protection NEW_ROOT GRID_BACKTEST DEFENSE_ROOT STRESS_ROOT")
    prepare(*(Path(arg).resolve() for arg in sys.argv[1:]))
