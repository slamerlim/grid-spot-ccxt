"""Paired P12 wick-defense experiment, then two separate stress checks per finalist."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from scripts import mr_paired, mr_rank90, mr_windows
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import copy_study_input, snapshot_study, write
from scripts.mr_study import Row, output_plan
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

SCHEMA = "grid-mr-defense-v1"
STAGES = ("defense", "defense_stress")
CONTROLS = (mr_rank90.CONTROL, *mr_rank90.IDS[:2])
# Ranking, wick lookback, largest step, admission. ABN always measures 90 days.
DESIGN = (
    ("P7", 30, 4, "top"),
    ("P90", 30, 4, "top"),
    ("ABN10", 30, 4, "top"),
    ("P30", 30, 4, "top"),
    ("P30", 7, 4, "top"),
    ("P30", 14, 4, "top"),
    ("P90", 14, 4, "top"),
    ("P90", 60, 4, "top"),
    ("P30", 30, 5, "top"),
    ("P90", 30, 5, "top"),
    ("P7", 30, 4, "half"),
    ("P30", 30, 4, "half"),
    ("P90", 30, 4, "half"),
    ("ABN10", 30, 4, "half"),
    ("ABN10", 30, 4, "top-day"),
    ("ABN10", 30, 4, "half-day"),
)


def variants(control: Row) -> list[Row]:
    p90, abn, _ = mr_rank90.variants(control)
    result = []
    for i, (score, wick, ceiling, selection) in enumerate(DESIGN, 1):
        policy = dict(
            control["mr_v1"],
            wick_days=wick,
            spacing="narrow5" if ceiling == 5 else "narrow",
        )
        if score == "ABN10":
            policy["score"] = "abn10"
        else:
            policy["sigma_days"] = int(score[1:])
        roster = control["portfolio_selection_v1"].copy()
        if selection.startswith("half"):
            del roster["one_per_venue"]
            policy["venue_half"] = True
            policy["review_minutes"] = 60
        if selection.endswith("-day"):
            policy["review_minutes"] = 1440
        cid = f"P12-D{i:02}-{score}-w{wick:02}-{selection}" + ("-s5" if ceiling == 5 else "")
        result.append(dict(control, id=cid, mr_v1=policy, portfolio_selection_v1=roster))
    for trial, reference in zip(result[:3], (control, p90, abn), strict=True):
        require(dict(trial, id=reference["id"]) == reference, "changed defense control")
    return result


def stress_variants(configs: list[Row], finalists: list[str]) -> list[Row]:
    by_id = {c["id"]: c for c in configs}
    require(
        len(finalists) == len(set(finalists)) == 2 and set(finalists) <= by_id.keys(),
        "expected two distinct defense finalists",
    )
    return [
        dict(
            by_id[cid],
            id=f"{cid}-{side}-oc",
            mr_v1=by_id[cid]["mr_v1"] | {side + "_open_close_only": True},
        )
        for cid in finalists
        for side in ("buy", "sell")
    ]


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    require(
        meta["schema"] == SCHEMA and meta["stage"] in STAGES and meta["usdt_listings_v1"] is True,
        "invalid defense study",
    )
    reference = run.read_json(verified(root / "controls.json", meta["controls_sha256"]))
    abn = meta["abn_features_v1"]
    verified(Path(abn["path"]), abn["sha256"])
    plans = {}
    for period in PERIODS:
        base = run.read_json(root / "templates" / (period + ".json"))
        require(
            _scientific_hash(base) == meta["templates"][period]
            and base["usdt_listings_v1"] is True
            and base.get("listing_days_v1", 30) == 30
            and base["selection_review_minutes"] == 60
            and base["market_rules_v1"]["sha256"] == run.sha256(root / "calendar.json")
            and "windows_features_v1" in base
            and "abn_features_v1" not in base,
            "changed L30 inputs",
        )
        (control,) = base["configurations"]
        configs = variants(control)
        for cfg, ref in zip(configs[:3], reference[period], strict=True):
            require(
                cfg["mr_v1"] == ref["mr_v1"] and cfg["venue_funding_v1"] == ref["funding"],
                "defense control policy or wallets changed",
            )
        if meta["stage"] == "defense":
            groups = {"ratings": configs[:8], "selection": configs[8:]}
            slots = 5 if period.startswith("24") else 3
        else:
            groups = {"stress": stress_variants(configs, meta["finalists"])}
            slots = 4
        for group, arms in groups.items():
            name = period + "-" + group
            packet = dict(
                base,
                configurations=arms,
                threads=slots,
                audit_threads=slots,
                resume=False,
                runtime_limits=base["runtime_limits"].copy(),
                output_dir=str(root / "runs" / name / "engine"),
            )
            if any(c["mr_v1"].get("score") == "abn10" for c in arms):
                packet["abn_features_v1"] = abn
            plans[name] = packet
    return plans


def check_packet(root: Path, name: str, rows: list[Row], plan: Row, meta: Row) -> None:
    period, group = name[:7], name[8:]
    require(
        meta["schema"] == SCHEMA
        and meta["stage"] in STAGES
        and period in PERIODS
        and plan.get("usdt_listings_v1") is True
        and plan.get("listing_days_v1", 30) == 30
        and "windows_features_v1" in plan
        and plan.get("selection_review_minutes") == 60,
        "invalid defense packet",
    )
    base = run.read_json(root / "templates" / (period + ".json"))
    require(_scientific_hash(base) == meta["templates"][period], "changed defense template")
    configs = variants(base["configurations"][0])
    if meta["stage"] == "defense":
        require(group in ("ratings", "selection"), "unexpected defense group")
        expected = configs[:8] if group == "ratings" else configs[8:]
    else:
        require(group == "stress", "unexpected stress group")
        expected = stress_variants(configs, meta["finalists"])
    expected = output_plan(dict(configurations=expected), plan)["configurations"]
    abn = any(c["mr_v1"].get("score") == "abn10" for c in expected)
    require(
        expected == plan["configurations"]
        and plan.get("abn_features_v1") == (meta["abn_features_v1"] if abn else None),
        "wrong defense treatments",
    )
    for cfg, row in zip(expected, rows, strict=True):
        policy = cfg["mr_v1"]
        wick = row["wicks"]
        counts = row["cycle_step_counts"]
        require(
            row["period"] == period
            and row["config_id"] == row["label"] == cfg["id"]
            and row["funding"] == cfg["venue_funding_v1"]
            and row["mr_v1"] == policy
            and row["listing_days_v1"] == 30
            and counts.keys() == row["cycle_level_counts"].keys()
            and counts.keys() <= {str(x) for x in mr_windows.STEPS[policy["spacing"]]}
            and (bool(counts) or not row["buy_count"])
            and (not policy.get("buy_open_close_only") or not wick["wick_buys"])
            and (not policy.get("sell_open_close_only") or not wick["wick_sells"]),
            f"inconsistent defense result for {cfg['id']}",
        )
    if group == "ratings":
        prior = run.read_json(verified(root / "controls.json", meta["controls_sha256"]))
        for old, new in zip(prior[period], rows[:3], strict=True):
            mr_paired.check_repeat(old, new)


def _archive(root: Path) -> tuple[Row, list[Row]]:
    handoff = run.read_json(root / "handoff.json")
    status = run.read_json(verified(root / "status.json", handoff["status_sha256"]))
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    rows = json.loads(verified(root / "results.json", status["results_sha256"]).read_bytes())
    require(
        status["status"] == "COMPLETE"
        and len(rows) == status["total"] == status["completed"] == study["comparisons"],
        "incomplete defense reference",
    )
    return study, rows


def _copy_inputs(root: Path, prior: Path, study: Row, controls: Row, meta: Row) -> None:
    root.mkdir(mode=0o700)
    (root / "tools").mkdir()
    for key, digest in (
        ("calendar.json", "calendar_sha256"),
        ("tools/verify_packets.py", "ledger_sha256"),
    ):
        copy_study_input(verified(prior / key, study[digest]), root / key)
    shutil.copytree(prior / "templates", root / "templates")
    write(root / "records.json", study["records"])
    write(root / "controls.json", controls)
    meta["controls_sha256"] = run.sha256(root / "controls.json")
    write(root / "adaptive.json", meta)
    from scripts.mr_adaptive import matched_plans as prepared_plans

    prepared_plans(root)


def prepare(root: Path, binary: Path, rank90: Path, age: Path) -> None:
    prior, rankings = _archive(rank90)
    age_study, ages = _archive(age)
    meta = prior["adaptive"]
    require(
        meta["schema"] == mr_rank90.SCHEMA
        and meta["reference"]["results_sha256"] == run.sha256(age / "results.json")
        and meta["templates"] == {p: age_study["plans"][p + "-L30"] for p in PERIODS},
        "mismatched ranking and age references",
    )
    by_id = {(r["period"], r["config_id"]): r for r in ages + rankings}
    controls = {p: [by_id[p, cid] for cid in CONTROLS] for p in PERIODS}
    _copy_inputs(root, rank90, prior, controls, dict(meta, schema=SCHEMA, stage="defense"))
    snapshot_study(root, binary)


def follow_up(root: Path) -> None:
    """Start only after complete, published and verified results. Resume the same child."""
    study, _ = _archive(root)
    receipt = run.read_json(root / "handoff.json")
    report = verified(root / "defense-report.json", receipt["report_sha256"])
    finalists = run.read_json(report)["finalists"]
    parent = study["adaptive"]
    meta = dict(
        parent,
        stage="defense_stress",
        finalists=finalists,
        parent=str(root),
        parent_report_sha256=receipt["report_sha256"],
    )
    child = root.with_name(root.name + "-stress")
    if not child.exists():
        controls = run.read_json(verified(root / "controls.json", parent["controls_sha256"]))
        _copy_inputs(child, root, study, controls, meta)
        snapshot_study(child, verified(root / "grid_backtest", study["binary_sha256"]))
    require(
        not child.is_symlink()
        and run.read_json(child / "adaptive.json") == meta
        and run.sha256(child / "grid_backtest") == study["binary_sha256"],
        "stress archive already exists with different inputs",
    )
    print("Stress finalists", finalists, flush=True)
    with (child / "run.log").open("ab", buffering=0) as log:
        subprocess.run([child / "launch"], stdout=log, stderr=subprocess.STDOUT, check=True)
    require((child / "handoff.json").is_file(), "stress report missing")


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit("mr_defense NEW_ROOT GRID_BACKTEST RANK90_ROOT AGE_ROOT")
    prepare(*(Path(arg).resolve() for arg in sys.argv[1:]))
