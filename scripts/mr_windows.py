"""Prepare the matched wick-history × volatility-history study around one P12 control."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import copy_study_input, snapshot_study, write
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
BASELINE = Path("/opt/grid-runs/equity-mr-adaptive-20261228-b")
STUDY_SHA = "0990abc189c5ade7eea5f3b1f5f6150b69a6edf6bc4b38596889e5c5463d6ae8"
CACHE = Path("/opt/grid-runs/shared-research-inputs/mr-windows-20261229")
TEMPLATE = "P12-mrb-rank-either"
WICK_DAYS = {"short": (7, 14, 30), "long": (60, 90, 180)}
SIGMA_DAYS = (7, 30, 90)
# Index by P - 1, repeating the last entry for all larger listing counts.
# These mixed-profile packets are separate from the 18-window sweeps.
BROADER_STEPS: dict[str, tuple[int, ...]] = {
    **{f"single{top}": (top, 3) for top in (15, 20, 25, 30)},
    **{f"ramp{top}": (*range(top, 0, -5), 3) for top in (15, 20, 25, 30)},
}
STEPS = {
    "wide": range(10, 51, 5),
    "narrow": range(3, 5),
    "narrow5": range(3, 6),
    "narrow6": range(3, 7),
    "narrow7": range(3, 8),
    "medium": range(3, 9),
    "narrow9": range(3, 10),
    "narrow10": range(3, 11),
}
PREFIXES = {
    "wide": "P12",
    "narrow": "P12-A",
    "narrow5": "P12-B",
    "narrow6": "P12-C",
    "narrow7": "P12-D",
    "medium": "P12-E",
    "narrow9": "P12-F",
    "narrow10": "P12-G",
}


def config_id(spacing: str, wick: int, sigma: int) -> str:
    return f"{PREFIXES[spacing]}-w{wick:03d}-s{sigma:02d}"


def variant(control: Row, spacing: str, wick: int, sigma: int) -> Row:
    # The engine requires a base step field. MR freezes the actual step
    # by observed listing count at the start of each cycle, including 30/7.
    return dict(
        control,
        id=config_id(spacing, wick, sigma),
        step_pct=f"{STEPS[spacing].start}.0",
        mr_v1=dict(control["mr_v1"], spacing=spacing, wick_days=wick, sigma_days=sigma),
    )


def variants(control: Row, group: str, spacing: str = "wide") -> list[Row]:
    return [variant(control, spacing, w, s) for w in WICK_DAYS[group] for s in SIGMA_DAYS]


def check_steps(rows: list[Row]) -> None:
    require(bool(rows), "empty MR windows packet")
    spacing = rows[0]["mr_v1"]["spacing"]
    require(spacing in STEPS, "unsupported MR windows spacing")
    allowed = {str(p) for p in STEPS[spacing]}
    for row in rows:
        counts = row["cycle_step_counts"]
        require(
            row["mr_v1"]["spacing"] == spacing
            and row["config_id"].startswith(PREFIXES[spacing] + "-w")
            and counts.keys() == row["cycle_level_counts"].keys()
            and counts.keys() <= allowed
            and (bool(counts) or not row["buy_count"]),
            f"unexpected dynamic steps in {row['config_id']}",
        )


def packet_templates(root: Path, meta: Row) -> Iterator[tuple[str, Row, Row]]:
    features = meta["windows_features_v1"]
    verified(Path(features["path"]), features["sha256"])
    if meta.get("stage") == "abn":
        abn = meta["abn_features_v1"]
        verified(Path(abn["path"]), abn["sha256"])
    for period in PERIODS:
        template = root / "templates" / f"{period}.json"
        base = run.read_json(verified(template, meta["templates"][period]))
        (control,) = [c for c in base["configurations"] if c["id"] == TEMPLATE]
        if meta.get("usdt_listings_v1"):
            require(
                base.get("usdt_listings_v1") is True
                and not {"wick_features_v1", "abn_features_v1"} & base.keys()
                and base["selection_features"]["parts"]
                and all(
                    p["plan_sha256"] == meta["features_plan_sha256"]
                    for p in base["selection_features"]["parts"]
                ),
                "different USDT listing inputs",
            )
        else:
            del base["wick_features_v1"]
            if meta.get("stage") == "abn":
                require(base["abn_features_v1"] == meta["abn_features_v1"], "different ABN inputs")
            else:
                del base["abn_features_v1"]
        # Four packets per horizon, up to nine strategies per packet. Three
        # annual workers and five continuous workers fit the 32-slot host.
        slots = 5 if period.startswith("24") else 3
        base.update(
            windows_features_v1=features,
            threads=slots,
            audit_threads=slots,
            resume=False,
            runtime_limits=dict(base["runtime_limits"], rss_bytes=20 * 2**30),
        )
        yield period, base, control


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    plans = {}
    require(meta["spacing"] in STEPS, "unsupported MR windows spacing")
    for period, base, control in packet_templates(root, meta):
        for group in WICK_DAYS:
            name = f"{period}-{group}"
            plans[name] = dict(
                base,
                configurations=variants(control, group, meta["spacing"]),
                output_dir=str(root / "runs" / name / "engine"),
                runtime_limits=base["runtime_limits"].copy(),
            )
    return plans


def baseline_templates() -> tuple[Row, dict[str, Row]]:
    study = run.read_json(verified(BASELINE / "study.json", STUDY_SHA))
    templates = {}
    for period in PERIODS:
        name = period + "-P12"
        base = run.read_json(BASELINE / "runs" / name / "plan.json")
        require(
            _scientific_hash(base) == study["plans"][name]
            and len(base["sources"]) == 5212
            and base["market_rules_v1"]["sha256"] == study["calendar_sha256"]
            and not base.get("duration_seconds")
            and not base.get("stop_after_blocks"),
            "windows study inputs differ from stage B",
        )
        templates[period] = base
    return study, templates


def prepare_inputs(
    root: Path, *, usdt: tuple[Path, Path] | None = None, listing_days: int = 30
) -> Row:
    """Freeze stage B inputs, including its independent opening balances for each period."""
    study, originals = baseline_templates()
    policy = {}
    if usdt:
        from scripts import mr_usdt

        cache, binary = usdt
        plan = mr_usdt.inputs(originals, cache, listing_days=listing_days)
        rules = next(iter(originals.values()))["market_rules_v1"]
        selection, receipt = mr_usdt.prepare(plan, rules, cache, binary)
        policy = dict(usdt_listings_v1=True, features_plan_sha256=mr_usdt.plan_digest(plan))
        if "listing_days_v1" in plan:
            policy["listing_days_v1"] = plan["listing_days_v1"]
        for base in originals.values():
            del base["wick_features_v1"], base["abn_features_v1"]
            base.update(
                selection_features=selection,
                usdt_listings_v1=True,
                observation_delistings_v1=plan["observation_delistings_v1"],
            )
            if "listing_days_v1" in plan:
                base["listing_days_v1"] = plan["listing_days_v1"]
    else:
        require(listing_days == 30, "non-default listing age requires USDT inputs")
        cache = CACHE
        source = run.read_json(cache / "plan.json")
        receipt = run.read_json(cache / "receipt.json")
        for base in originals.values():
            require(
                source == {k: base[k] for k in ("selection_features", "market_rules_v1")},
                "windows study inputs differ from stage B",
            )
    path = cache / "windows.bin"
    require(
        receipt["schema"] == "grid-windows-receipt-v1"
        and receipt["path"] == str(path)
        and receipt["trade_count"] == 5212
        and receipt["scanned_records"] > 0
        and receipt["bytes"] == path.stat().st_size > 0,
        "invalid windows feature receipt",
    )
    verified(path, receipt["sha256"])
    root.mkdir(mode=0o700)
    (root / "tools").mkdir()
    (root / "templates").mkdir()
    for name, checksum in (
        ("calendar.json", study["calendar_sha256"]),
        ("tools/verify_packets.py", study["ledger_sha256"]),
    ):
        copy_study_input(verified(BASELINE / name, checksum), root / name)
    write(root / "records.json", study["records"])
    write(root / "windows-receipt.json", receipt)
    templates = {}
    for period, base in originals.items():
        template = root / "templates" / f"{period}.json"
        write(template, base)
        templates[period] = run.sha256(template)
    return dict(
        baseline=str(BASELINE),
        baseline_study_sha256=STUDY_SHA,
        template_id=TEMPLATE,
        templates=templates,
        windows_features_v1={"path": str(path), "sha256": receipt["sha256"]},
        **policy,
    )


def prepare(root: Path, binary: Path, spacing: str = "wide") -> None:
    require(spacing in STEPS, "unsupported MR windows spacing")
    meta = dict(prepare_inputs(root), schema="grid-mr-windows-v1", stage="windows", spacing=spacing)
    write(root / "adaptive.json", meta)
    matched_plans(root, meta)
    snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4) or (len(sys.argv) == 4 and sys.argv[3] not in STEPS):
        sys.exit(f"mr_windows NEW_ROOT GRID_BACKTEST [{'|'.join(STEPS)}]")
    prepare(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(strict=True), *sys.argv[3:])
