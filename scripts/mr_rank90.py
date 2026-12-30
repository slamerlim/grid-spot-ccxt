"""Replay three rankings on the exact L30 plans, retaining the published control."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from scripts import mr_age, mr_usdt
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import copy_study_input, snapshot_study, write
from scripts.mr_study import Row
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

SCHEMA = "grid-mr-rank90-v1"
CACHE = mr_usdt.CACHE.with_name("mr-usdt-rank90-v1")
CONTROL = mr_age.PROFILE + "-L30"
CHANGES = {
    "protected90": {"sigma_days": 90},
    "abn10": {"score": "abn10"},
    "abn_eqb": {"score": "abn_eqb"},
}
IDS = tuple(f"{mr_age.PROFILE}-{key}" for key in CHANGES)


def variants(control: Row) -> list[Row]:
    policy = control["mr_v1"]
    require(
        control["id"] == CONTROL
        and policy["spacing"] == "narrow"
        and policy["local_tp"] == "step"
        and policy["cap_reentry"] is True
        and policy["wick_rank"] is True
        and policy["wick_signal"] == "either"
        and policy["wick_days"] == 30
        and policy["sigma_days"] == 7
        and "score" not in policy,
        "wrong L30 ranking control",
    )
    return [
        dict(control, id=cid, mr_v1=policy | change)
        for cid, change in zip(IDS, CHANGES.values(), strict=True)
    ]


def check_packet(name: str, rows: list[Row], plan: Row) -> None:
    require(
        len(rows) == len(plan["configurations"]) == len(IDS)
        and plan.get("usdt_listings_v1") is True
        and plan.get("listing_days_v1", 30) == 30
        and "abn_features_v1" in plan
        and "windows_features_v1" in plan,
        "inconsistent rank90 packet",
    )
    first = plan["configurations"][0]
    control = dict(first, id=CONTROL, mr_v1=dict(first["mr_v1"], sigma_days=7))
    require(plan["configurations"] == variants(control), "unmatched rank90 settings")
    for cfg, row in zip(plan["configurations"], rows, strict=True):
        counts = row["cycle_step_counts"]
        require(
            name == row["period"] + "-rank90"
            and row["config_id"] == cfg["id"]
            and row["listing_days_v1"] == 30
            and row["funding"] == cfg["venue_funding_v1"]
            and row["mr_v1"] == cfg["mr_v1"]
            and counts.keys() == row["cycle_level_counts"].keys()
            and counts.keys() <= {"3", "4"}
            and (bool(counts) or not row["buy_count"]),
            "inconsistent rank90 result",
        )


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    require(meta["schema"] == SCHEMA and meta["stage"] == "rank90", "wrong ranking study")
    abn = meta["abn_features_v1"]
    verified(Path(abn["path"]), abn["sha256"])
    plans = {}
    for period in PERIODS:
        base = run.read_json(root / "templates" / (period + ".json"))
        require(
            _scientific_hash(base) == meta["templates"][period]
            and base["usdt_listings_v1"] is True
            and base.get("listing_days_v1", 30) == 30
            and "abn_features_v1" not in base,
            "changed L30 reference plan",
        )
        (control,) = base["configurations"]
        name = period + "-rank90"
        plans[name] = dict(
            base,
            configurations=variants(control),
            abn_features_v1=abn,
            threads=len(IDS),
            audit_threads=8,
            resume=False,
            output_dir=str(root / "runs" / name / "engine"),
        )
    return plans


def prepare(root: Path, binary: Path, prior: Path, cache: Path = CACHE) -> None:
    if root.exists():
        raise FileExistsError(root)
    handoff = run.read_json(prior / "handoff.json")
    status = run.read_json(verified(prior / "status.json", handoff["status_sha256"]))
    study = run.read_json(verified(prior / "study.json", status["study_sha256"]))
    report = verified(prior / "age-report.json", handoff["report_sha256"])
    verified(prior / "results.json", status["results_sha256"])
    require(
        study["adaptive"]["schema"] == mr_age.SCHEMA
        and status["status"] == "COMPLETE"
        and status["completed"] == status["total"] == 8
        and run.read_json(report)["results_sha256"] == status["results_sha256"],
        "incomplete L30 reference",
    )
    abn = run.read_json(cache / "receipt.json")
    windows = run.read_json(prior / "windows-receipt.json")
    require(
        abn["schema"] == "grid-abn-receipt-v1"
        and abn["path"] == str(cache / "scores.bin")
        and abn["bytes"] == (cache / "scores.bin").stat().st_size > 0
        and all(
            abn[k] == windows[k]
            for k in ("binding_sha256", "start_ms", "day_count", "trade_count", "scanned_records")
        )
        and study["adaptive"]["windows_features_v1"]["sha256"] == windows["sha256"],
        "ABN and L30 use different observations",
    )
    root.mkdir(mode=0o700)
    (root / "tools").mkdir()
    (root / "templates").mkdir()
    for key, digest in (
        ("calendar.json", "calendar_sha256"),
        ("tools/verify_packets.py", "ledger_sha256"),
    ):
        copy_study_input(verified(prior / key, study[digest]), root / key)
    shutil.copyfile(report, root / "reference.json")
    write(root / "records.json", study["records"])
    write(root / "abn-receipt.json", abn)
    meta: Row = dict(
        schema=SCHEMA,
        stage="rank90",
        usdt_listings_v1=True,
        templates={period: study["plans"][period + "-L30"] for period in PERIODS},
        abn_features_v1=dict(path=abn["path"], sha256=abn["sha256"]),
        reference=dict(
            report_sha256=handoff["report_sha256"], results_sha256=status["results_sha256"]
        ),
    )
    for period in PERIODS:
        shutil.copyfile(
            prior / "runs" / (period + "-L30") / "plan.json",
            root / "templates" / (period + ".json"),
        )
    matched_plans(root, meta)
    write(root / "adaptive.json", meta)
    snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("mr_rank90 NEW_ROOT GRID_BACKTEST PRIOR_L07_L30_ROOT")
    prepare(
        Path(sys.argv[1]).resolve(),
        Path(sys.argv[2]).resolve(strict=True),
        Path(sys.argv[3]).resolve(strict=True),
    )
