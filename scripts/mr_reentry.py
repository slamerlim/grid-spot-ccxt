"""P12 A/B/C x local TP x first anchor after a completed collective SELL."""

from __future__ import annotations

import sys
from pathlib import Path

from scripts import mr_paired, mr_usdt, mr_windows
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import snapshot_study, write
from scripts.mr_study import Row
from scripts.research_accounting_output import require
from scripts.results_accounting import verified

SPACINGS = ("narrow", "narrow5", "narrow6")
FORMULAS = ("step", "recover")
SCHEMA = "grid-mr-reentry-usdt-v1"


def _usdt(meta: Row) -> bool:
    if meta.get("schema") == SCHEMA:
        require(meta.get("usdt_listings_v1") is True, "USDT listing policy missing")
        return True
    require(
        meta.get("schema") == "grid-mr-reentry-v1" and "usdt_listings_v1" not in meta,
        "unknown reentry listing policy",
    )
    return False


def variants(control: Row, formula: str) -> list[Row]:
    require(formula in FORMULAS, "unknown reentry TP")
    configs: list[Row] = []
    for spacing in SPACINGS:
        cfg = mr_windows.variant(control, spacing, 30, 7)
        policy = dict(cfg["mr_v1"], local_tp=formula)
        require(
            policy.get("wick_rank") is True
            and policy.get("wick_signal") == "either"
            and "cap_reentry" not in policy,
            "wrong reentry reference",
        )
        cid = f"{mr_windows.PREFIXES[spacing]}-{formula}"
        configs.extend(
            (
                dict(cfg, id=cid, mr_v1=policy),
                dict(cfg, id=cid + "-cap", mr_v1=dict(policy, cap_reentry=True)),
            )
        )
    return configs


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    _usdt(meta)
    controls = run.read_json(verified(root / "controls.json", meta["controls_sha256"]))
    plans = {}
    for period, base, control in mr_windows.packet_templates(root, meta):
        for formula in FORMULAS:
            packet = f"{period}-{formula}"
            old = controls[packet]
            configs = variants(control, formula)
            require(
                old["period"] == period
                and old["config_id"] == configs[0]["id"]
                and old["mr_v1"] == configs[0]["mr_v1"]
                and old["funding"] == configs[0]["venue_funding_v1"],
                f"mismatched A reference in {packet}",
            )
            plans[packet] = dict(
                base,
                configurations=configs,
                output_dir=str(root / "runs" / packet / "engine"),
                runtime_limits=base["runtime_limits"].copy(),
            )
    return plans


def check_packet(root: Path, packet: str, rows: list[Row], meta: Row) -> None:
    controls = run.read_json(verified(root / "controls.json", meta["controls_sha256"]))
    old = controls[packet]
    expected = variants({"mr_v1": old["mr_v1"]}, old["mr_v1"]["local_tp"])
    for cfg, row in zip(expected, rows, strict=True):
        counts = row["cycle_step_counts"]
        steps = mr_windows.STEPS[cfg["mr_v1"]["spacing"]]
        require(
            row["config_id"] == cfg["id"]
            and row["period"] == old["period"]
            and row["mr_v1"] == cfg["mr_v1"]
            and row["funding"] == old["funding"]
            and counts.keys() == row["cycle_level_counts"].keys()
            and counts.keys() <= {str(p) for p in steps}
            and (bool(counts) or not row["buy_count"]),
            f"inconsistent reentry result for {cfg['id']}",
        )
    # Only the archived graph shared the previous paired study's exact inputs.
    if not _usdt(meta):
        mr_paired.check_repeat(old, rows[0], extra={"tp_wait", "tp_exits"})


def prepare(root: Path, binary: Path, cache: Path = mr_usdt.CACHE) -> None:
    if root.exists():
        raise FileExistsError(root)
    meta = dict(
        mr_windows.prepare_inputs(root, usdt=(cache, binary)), schema=SCHEMA, stage="reentry"
    )
    controls = {}
    for period, _, base in mr_windows.packet_templates(root, meta):
        for formula in FORMULAS:
            cfg = variants(base, formula)[0]
            controls[f"{period}-{formula}"] = dict(
                period=period,
                config_id=cfg["id"],
                mr_v1=cfg["mr_v1"],
                funding=cfg["venue_funding_v1"],
            )
    require(len(controls) == len(PERIODS) * len(FORMULAS), "missing reentry references")
    write(root / "controls.json", controls)
    meta["controls_sha256"] = run.sha256(root / "controls.json")
    write(root / "adaptive.json", meta)
    matched_plans(root, meta)
    snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit("mr_reentry NEW_ROOT GRID_BACKTEST [USDT_CACHE]")
    prepare(
        Path(sys.argv[1]).resolve(),
        Path(sys.argv[2]).resolve(strict=True),
        Path(sys.argv[3]).resolve() if len(sys.argv) == 4 else mr_usdt.CACHE,
    )
