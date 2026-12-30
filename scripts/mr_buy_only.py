"""Two P12 batches with fixed local TP percentages and optional confirmed grid lifts."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import (
    SHARED_INPUTS,
    canonical,
    copy_study_input,
    input_set,
    snapshot_study,
    write,
)
from scripts.mr_study import Row, archived_wicks, full_fill_config
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

SCHEMA = "grid-mr-buy-only-v1"
MATRIX_SHA = "ac80d137f8838664947d7ac4df3f7bb692ea17239b1440198d8715e231b52082"
SOURCE_SHA = "e0da09199f408f6ad5c0a2f3fb0a2b2612aa445ad344780d6f24fb6af7617527"
RECIPE = SHARED_INPUTS / "p12-buy-only-v1"


def title(meta: Row) -> str:
    variant = (
        "подтягивание оставшихся BUY и локального SELL"
        if meta.get("lift_open_grid")
        else "шаг BUY и фиксированный TP"
    )
    return f"P12 · {variant} · серия {meta['batch']}"


def groups(batch: int) -> dict[str, tuple[str, ...]]:
    """Separate the upper-wick cache in batch 1 and expensive venue halves in batch 2."""
    require(type(batch) is int and batch in (1, 2), "expected BUY-only batch 1 or 2")
    if batch == 1:
        return {
            "either": tuple(f"F{i:02d}" for i in range(1, 9)),
            "up": ("F09", "F10", "F11", "F12"),
        }
    return {
        "top": ("F13", "F14", "F17", "F18", "F19", "F20"),
        "half": ("F15", "F16", "F21", "F22", "F23", "F24"),
    }


def _lift_matrix(proposal: Row) -> None:
    """Derive the treatment from the pinned control, preserving the F01–F24 pairing."""
    for case in proposal["scenarios"]:
        cfg = case["proposed_config"]
        cfg["id"] += "-lift"
        cfg["mr_v1"]["lift_open_grid"] = True


def _metadata(batch: int, matrix: Row, *, lift_open_grid: bool = False) -> Row:
    ids = sorted(key for group in groups(batch).values() for key in group)
    require(ids == matrix["batches"][batch - 1], "wrong BUY-only batch")
    require(type(lift_open_grid) is bool, "invalid grid lift switch")
    meta: Row = dict(
        schema=SCHEMA,
        stage="buy_only",
        batch=batch,
        matrix_sha256=MATRIX_SHA,
        source_study_sha256=SOURCE_SHA,
        source_results_sha256=matrix["source_results_sha256"],
    )
    if lift_open_grid:
        meta.update(
            lift_open_grid=True,
            control_matrix_sha256=MATRIX_SHA,
            matrix_sha256=hashlib.sha256(canonical(matrix)).hexdigest(),
        )
    return meta


def load_matrix(root: Path, meta: Row) -> Row:
    lift = "lift_open_grid" in meta
    control = "matrix.base.json" if lift else "matrix.json"
    matrix = run.read_json(verified(root / control, MATRIX_SHA))
    if lift:
        require(meta["lift_open_grid"] is True, "invalid grid lift switch")
        _lift_matrix(matrix)
    expected = _metadata(meta["batch"], matrix, lift_open_grid=lift)
    require(meta == expected, "changed BUY-only study")
    if lift:
        verified(root / "matrix.json", expected["matrix_sha256"])
    return matrix


def _packet(
    root: Path,
    name: str,
    meta: Row,
    matrix: Row,
    templates: dict[str, Row],
    *,
    archive: bool = False,
) -> Row:
    period, group = name[:7], name[8:]
    arms = groups(meta["batch"])
    require(
        period in PERIODS and group in arms and name == f"{period}-{group}",
        "invalid BUY-only packet",
    )
    cases = [
        case
        for case in matrix["scenarios"]
        if case["scenario"] == period and case["study_id"] in arms[group]
    ]
    require(tuple(case["study_id"] for case in cases) == arms[group], "missing BUY-only scenario")
    source = cases[0]["source_plan"]
    template = f"{period}-{'up' if group == 'up' else 'either'}"
    require(source["packet"] == template, "wrong BUY-only feature table")
    if template not in templates:
        path = verified(root / "templates" / f"{template}.json", source["sha256"])
        templates[template] = run.read_json(path)
    base = templates[template]
    verified(root / "calendar.json", base["market_rules_v1"]["sha256"])
    require(
        base["minute_balances_v1"] is True
        and not base.get("duration_seconds")
        and not base.get("stop_after_blocks"),
        "changed BUY-only inputs",
    )
    controls = {cfg["id"]: cfg for cfg in base["configurations"]}
    configs = []
    for case in cases:
        current = case["proposed_config"]
        control = controls[case["base_config_id"]]
        policy = dict(control["mr_v1"], local_tp="fixed")
        if meta.get("lift_open_grid"):
            require(
                policy.get("cap_reentry") is True
                and policy.get("trail_minimum") is True
                and policy.get("trail_minutes") == 5,
                "invalid open grid lift control",
            )
            policy["lift_open_grid"] = True
        index = int(case["study_id"][1:])
        if index >= 17:
            policy.update(spacing="ranked", max_step_pct=(4, 5, 7, 10)[(index - 17) % 4])
        target = (4 if index % 2 else 6) if 13 <= index <= 16 else 8
        expected = dict(control, id=current["id"], tp_pct=f"{target}.0", mr_v1=policy)
        scope = "none"
        if policy["spacing"] == "ranked":
            scope = (
                "selected_pairs_within_venue" if policy.get("venue_half") else "selected_portfolio"
            )
        require(
            case["batch"] == meta["batch"]
            and case["source_plan"] == source
            and case["buy_step_rank_scope"] == scope
            and current == expected,
            "unexpected change to the approved BUY-only comparison",
        )
        configs.append(current if archive else full_fill_config(current))
    # Eight packets share 32 slots. In the open-grid replay each price order
    # lends one annual half-market slot to the longer top-market packet.
    # Both half-market packets retain the full four-worker minute compressor.
    slots = {"either": 5, "up": 3, "top": 2, "half": 6}[group]
    if meta.get("lift_open_grid") and group == "top" and period.startswith("24-"):
        slots = 3
    if meta.get("lift_open_grid") and group == "half" and period.startswith("12-"):
        slots = 5
    rss_gib = 22 if group in ("either", "half") else 20
    return dict(
        base,
        configurations=configs,
        threads=slots,
        audit_threads=slots,
        runtime_limits=dict(base["runtime_limits"], rss_bytes=rss_gib * 2**30),
        resume=False,
        checkpoint_seconds=300,
        output_dir=str(root / "runs" / name / "engine"),
    )


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    matrix = load_matrix(root, meta)
    source = run.read_json(verified(root / "source-study.json", SOURCE_SHA))
    verified(root / "tools/verify_packets.py", source["ledger_sha256"])
    verified(root / "calendar.json", source["calendar_sha256"])
    require(run.read_json(root / "records.json") == source["records"], "changed record counts")
    # The two packets in each batch-2 period share the same read-only archive inputs.
    templates: dict[str, Row] = {}
    frozen = root / "study.json"
    archive = frozen.exists() and archived_wicks(run.read_json(frozen)["catalogue"])
    return {
        name: _packet(root, name, meta, matrix, templates, archive=archive)
        for period in PERIODS
        for group in groups(meta["batch"])
        for name in (f"{period}-{group}",)
    }


def check_packet(root: Path, name: str, rows: list[Row], plan: Row, meta: Row) -> None:
    expected = _packet(
        root,
        name,
        meta,
        load_matrix(root, meta),
        {},
        archive=archived_wicks(plan["configurations"]),
    )
    require(_scientific_hash(plan) == _scientific_hash(expected), "changed BUY-only experiment")
    for cfg, row in zip(expected["configurations"], rows, strict=True):
        policy, wick = full_fill_config(cfg, row)["mr_v1"], row["wicks"]
        steps = row["cycle_step_counts"].keys()
        lifts = row.get("grid_uplifts_v1", {})
        if policy.get("lift_open_grid"):
            require(
                row["mr_v1"].get("lift_open_grid") is True
                and type(lifts.get("raised")) is int
                and type(lifts.get("raised_with_sell")) is int
                and 0 <= lifts["raised_with_sell"] <= lifts["raised"],
                "invalid count of grid lifts with SELL",
            )
        else:
            require("raised_with_sell" not in lifts, "unexpected grid lifts with SELL")
        require(
            row["packet"] == name
            and row["period"] == name[:7]
            and row["config_id"] == row["label"] == cfg["id"]
            and row["funding"] == cfg["venue_funding_v1"]
            and row["mr_v1"] == policy
            and row["listing_days_v1"] == 30
            and steps == row["cycle_level_counts"].keys()
            and steps <= {str(s) for s in range(3, policy.get("max_step_pct", 4) + 1)}
            and (steps or not row["buy_count"])
            and 0 <= wick["wick_reversals"] <= wick["wick_buys"] <= row["buy_count"],
            "inconsistent BUY-only result",
        )


def prepare(
    root: Path,
    binary: Path,
    source: Path,
    matrix: Path,
    batch: int,
    *,
    lift_open_grid: bool = False,
) -> None:
    """Prepare a study from pinned inputs without any parent results or checkpoints."""
    proposal = run.read_json(verified(matrix, MATRIX_SHA))
    if lift_open_grid:
        _lift_matrix(proposal)
    meta = _metadata(batch, proposal, lift_open_grid=lift_open_grid)
    # A frozen recipe has templates only. Keep the old export layout readable.
    recipe = (source / "source-study.json").is_file()
    descriptor = source / ("source-study.json" if recipe else "study.json")
    parent = run.read_json(verified(descriptor, SOURCE_SHA))
    inputs = {
        ("matrix.base.json" if lift_open_grid else "matrix.json"): matrix,
        "source-study.json": descriptor,
        "tools/verify_packets.py": verified(
            source / "tools/verify_packets.py", parent["ledger_sha256"]
        ),
        "calendar.json": verified(source / "calendar.json", parent["calendar_sha256"]),
    }
    plans = {
        c["source_plan"]["packet"]: c["source_plan"]["sha256"]
        for c in proposal["scenarios"]
        if c["batch"] == batch
    }
    for name, digest in plans.items():
        target = f"templates/{name}.json"
        template = source / target if recipe else source / "runs" / name / "plan.json"
        inputs[target] = verified(template, digest)
    root.mkdir(mode=0o700)
    (root / "templates").mkdir()
    (root / "tools").mkdir()
    for dst, src in inputs.items():
        if source == RECIPE and dst.startswith("templates/"):
            # These read-only templates also contain the engine's inline event arrays.
            (root / dst).symlink_to(src)
        else:
            copy_study_input(src, root / dst)
    if lift_open_grid:
        write(root / "matrix.json", proposal)
    write(root / "records.json", parent["records"])
    write(root / "adaptive.json", meta)
    prepared = matched_plans(root, meta)
    if recipe:
        write(root / "input-set.json", input_set(root, prepared))
    snapshot_study(root, binary)


if __name__ == "__main__":
    args = sys.argv[1:]
    lift = args[-1:] == ["--lift-open-grid"]
    if lift:
        args.pop()
    if len(args) == 3:
        args[2:2] = [str(RECIPE), str(RECIPE / "matrix.json")]
    if len(args) != 5:
        sys.exit(
            "mr_buy_only NEW_ROOT GRID_BACKTEST [SOURCE_ROOT MATRIX_JSON] BATCH [--lift-open-grid]"
        )
    output, engine, parent, proposal = (Path(arg).resolve() for arg in args[:4])
    prepare(output, engine, parent, proposal, int(args[4]), lift_open_grid=lift)
