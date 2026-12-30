"""Compare the age of a USDT listing, holding P12-A-step-cap and funding fixed."""

import shutil
import sys
from pathlib import Path

from scripts import mr_reentry, mr_usdt, mr_windows
from scripts import research_sweep as run
from scripts.mr_inputs import snapshot_study, write
from scripts.mr_study import Row, listing_windows
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

SHORT = mr_usdt.CACHE.with_name("mr-usdt-listings-7d-v1")
LONG = mr_usdt.CACHE.with_name("mr-usdt-listings-90d-v1")
SCHEMA = "grid-mr-listing-age-v1"
LONG_SCHEMA = "grid-mr-listing-age-90-v1"
PROFILE = "P12-A-step-cap"


def check_short(meta: Row) -> None:
    short = meta["seven_days"]
    flags = short["windows_features_v1"]
    verified(Path(flags["path"]), flags["sha256"])
    parts = short["selection_features"]["parts"]
    require(
        parts
        and all(p["plan_sha256"] == short["features_plan_sha256"] for p in parts)
        and short["features_plan_sha256"] != meta["features_plan_sha256"]
        and flags["path"] != meta["windows_features_v1"]["path"],
        "listing windows must have separately bound inputs",
    )


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    require(
        meta["schema"] in (SCHEMA, LONG_SCHEMA) and meta["usdt_listings_v1"] is True,
        "wrong listing age study",
    )
    horizons = listing_windows(meta)
    if 7 in horizons:
        check_short(meta)
    plans = {}
    for period, base, control in mr_windows.packet_templates(root, meta):
        (cfg,) = [c for c in mr_reentry.variants(control, "step") if c["id"] == PROFILE]
        require(
            base.get("listing_days_v1") == meta.get("listing_days_v1"),
            "unexpected control listing age",
        )
        for days in reversed(horizons):
            suffix = f"-L{days:02}"
            name = period + suffix
            plan = dict(
                base,
                configurations=[dict(cfg, id=PROFILE + suffix)],
                output_dir=str(root / "runs" / name / "engine"),
                runtime_limits=base["runtime_limits"].copy(),
                threads=1,
                audit_threads=8 // len(horizons),
            )
            if days == 7:
                short = meta["seven_days"]
                plan.update(
                    listing_days_v1=7,
                    selection_features=short["selection_features"],
                    windows_features_v1=short["windows_features_v1"],
                )
            plans[name] = plan
    return plans


def check_packet(name: str, rows: list[Row], plan: Row) -> None:
    (row,) = rows
    (cfg,) = plan["configurations"]
    days = plan.get("listing_days_v1", 30)
    suffix = f"-L{days:02}"
    counts = row["cycle_step_counts"]
    require(
        days in (7, 30, 90)
        and name == row["period"] + suffix
        and row["listing_days_v1"] == days
        and row["config_id"] == cfg["id"] == PROFILE + suffix
        and row["funding"] == cfg["venue_funding_v1"]
        and row["mr_v1"] == cfg["mr_v1"]
        and counts.keys() == row["cycle_level_counts"].keys()
        and counts.keys() <= {"3", "4"}
        and (bool(counts) or not row["buy_count"]),
        "inconsistent listing age result",
    )


def prepare(root: Path, binary: Path, cache: Path = mr_usdt.CACHE, short: Path = SHORT) -> None:
    if root.exists():
        raise FileExistsError(root)
    _, templates = mr_windows.baseline_templates()
    plan = mr_usdt.inputs(templates, short)
    plan["listing_days_v1"] = 7
    rules = next(iter(templates.values()))["market_rules_v1"]
    selection, receipt = mr_usdt.prepare(plan, rules, short, binary)
    require(
        receipt["schema"] == "grid-windows-receipt-v1"
        and receipt["path"] == str(short / "windows.bin")
        and receipt["bytes"] == (short / "windows.bin").stat().st_size > 0
        and receipt["scanned_records"] > 0
        and receipt["trade_count"] == 5212,
        "invalid seven-day evidence",
    )
    meta = mr_windows.prepare_inputs(root, usdt=(cache, binary))
    require(
        meta["features_plan_sha256"]
        == mr_usdt.plan_digest({k: v for k, v in plan.items() if k != "listing_days_v1"}),
        "only listing age may differ between feature plans",
    )
    meta.update(
        schema=SCHEMA,
        stage="age",
        seven_days=dict(
            features_plan_sha256=mr_usdt.plan_digest(plan),
            selection_features=selection,
            windows_features_v1=dict(path=receipt["path"], sha256=receipt["sha256"]),
        ),
    )
    write(root / "seven-day-receipt.json", receipt)
    write(root / "adaptive.json", meta)
    matched_plans(root, meta)
    snapshot_study(root, binary)


def bind_reference(root: Path, prior: Path, plans: dict[str, Row]) -> Row:
    """Pin the published comparison and verify each archived starting point."""
    handoff = run.read_json(prior / "handoff.json")
    status = run.read_json(verified(prior / "status.json", handoff["status_sha256"]))
    study = run.read_json(verified(prior / "study.json", status["study_sha256"]))
    report = verified(prior / "age-report.json", handoff["report_sha256"])
    verified(prior / "results.json", status["results_sha256"])
    require(
        study["adaptive"]["schema"] == SCHEMA
        and status["status"] == "COMPLETE"
        and status["completed"] == status["total"] == 8
        and run.read_json(report)["results_sha256"] == status["results_sha256"],
        "incomplete age reference",
    )
    for name, plan in plans.items():
        for days in (7, 30):
            ref = name[:-2] + f"{days:02}"
            old = run.read_json(prior / "runs" / ref / "plan.json")
            require(
                _scientific_hash(old) == study["plans"][ref]
                and old.get("listing_days_v1", 30) == days,
                "unverified age reference",
            )
            # Align only the horizon-specific cache bindings and configuration name.
            aligned = dict(
                old,
                listing_days_v1=90,
                selection_features=plan["selection_features"],
                windows_features_v1=plan["windows_features_v1"],
                configurations=[dict(c, id=PROFILE + "-L90") for c in old["configurations"]],
            )
            require(_scientific_hash(aligned) == _scientific_hash(plan), "unmatched age inputs")
    shutil.copyfile(report, root / "reference.json")
    return dict(report_sha256=handoff["report_sha256"], results_sha256=status["results_sha256"])


def extend(root: Path, binary: Path, prior: Path, cache: Path = LONG) -> None:
    if root.exists():
        raise FileExistsError(root)
    meta = mr_windows.prepare_inputs(root, usdt=(cache, binary), listing_days=90)
    meta.update(schema=LONG_SCHEMA, stage="age")
    meta["reference"] = bind_reference(root, prior, matched_plans(root, meta))
    write(root / "adaptive.json", meta)
    snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit("mr_age NEW_ROOT GRID_BACKTEST [PRIOR_L07_L30_ROOT]")
    target, engine = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(strict=True)
    if len(sys.argv) == 4:
        extend(target, engine, Path(sys.argv[3]).resolve(strict=True))
    else:
        prepare(target, engine)
