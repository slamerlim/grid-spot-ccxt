"""Matched comparisons of shared TP timing and eligible LIMIT fill phases."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.equity_variants import PROFILES
from scripts.mr_inputs import snapshot_study
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
STUDY_SHA = "a6347ce08dfd2f833c13776f7970870552945262e014aa1adb1e3a87973eee85"
PINS_SHA = "0e73c3176751eb6e7ff75035ff03a004788993525004c7e029eaebf1c2ab9300"
RESULTS_SHA = "cf828f1fb8d64100c5316cadf42eed49a176f35b7e741560c511642949c04d02"


def variants(lower: Row) -> list[Row]:
    """Keep the funded lower entry and its five-minute trailing rule in every arm."""
    profile = lower["id"].removesuffix("-mr-lower")
    policy = dict(lower_entry=True, trail_minutes=5, wick_minimum=True, carry_gaps=True)
    require(
        profile in PROFILES
        and lower["id"] == f"{profile}-mr-lower"
        and lower["mr_v1"] == dict(policy, confirm_minutes=15),
        "unexpected MR lower control",
    )
    timers: dict[str, Row] = {
        "now": {},
        "close": {"tp_close_only": True},
        "15m": {"confirm_minutes": 15},
    }
    executions: dict[str, Row] = {"wick": {}, "oc": {"open_close_only": True}}
    return [
        dict(lower, id=f"{profile}-mri-{timer}-{execution}", mr_v1=policy | timing | limits)
        for execution, limits in executions.items()
        for timer, timing in timers.items()
    ]


def isolate(plans: dict[str, Row], root: Path) -> None:
    """Check all parent inputs before reducing each packet to its six matched arms."""
    parent = run.read_json(verified(root / "isolation-parent-study.json", STUDY_SHA))
    require(
        parent["plans"] == {name: _scientific_hash(p) for name, p in plans.items()}
        and parent["ledger_sha256"] == run.sha256(root / "tools/verify_packets.py")
        and parent["records"] == run.read_json(root / "records.json"),
        "MR wick study mismatch",
    )
    verified(root / "isolation-parent-results.json", RESULTS_SHA)
    for name, plan in plans.items():
        cid = name.split("-")[-1] + "-mr-lower"
        (lower,) = [c for c in plan["configurations"] if c["id"] == cid]
        plan["configurations"] = variants(lower)
        # All arms use protected. The engine rejects unused ABN caches.
        del plan["abn_features_v1"]
        # Six configs per packet. One wave for two years, three shorter
        # waves for a year. Keep the same 32-slot assignment on restart.
        plan["threads"] = plan["audit_threads"] = 6 if name.startswith("24-") else 2
        # The parent peaked at 15.91 GiB. Eight initial reservations cost
        # 82 GiB after the shared 10 GiB mapping, with RSS retry unchanged.
        plan["runtime_limits"]["rss_bytes"] = 19 * 2**30


def check_control(root: Path, packet: str, rows: list[Row]) -> None:
    """Match the 15-minute wick replay to the archived lower result before packing."""
    previous = json.loads(
        verified(root / "isolation-parent-results.json", RESULTS_SHA).read_bytes()
    )
    profile = packet.split("-")[-1]
    (base,) = [
        r for r in previous if r["packet"] == packet and r["config_id"] == f"{profile}-mr-lower"
    ]
    (control,) = [r for r in rows if r["config_id"] == f"{profile}-mri-15m-wick"]
    # The binary, packet-level tape and configuration name have new identities.
    ignore = {"build_sha256", "series_sha256", "config_id", "label"}
    changed = sorted(
        k
        for k in (control.keys() | base.keys()) - ignore
        if k not in base or k not in control or control[k] != base[k]
    )
    require(not changed, f"{packet} control differs from MR lower in {changed}")


def prepare(parent: Path, root: Path, binary: Path) -> None:
    from scripts.mr_study import plans_for

    parent = parent.resolve(strict=True)
    binary = binary.resolve(strict=True)
    pins = verified(parent / "pinned.sha256", PINS_SHA)
    study = verified(parent / "study.json", STUDY_SHA)
    results = verified(parent / "results.json", RESULTS_SHA)
    root = root.resolve()
    root.mkdir(mode=0o700)
    shutil.copyfile(study, root / "isolation-parent-study.json")
    shutil.copyfile(results, root / "isolation-parent-results.json")
    copy_inputs(parent, root, pins)
    plans_for(root)
    snapshot_study(root, binary, isolation=True)


def copy_inputs(parent: Path, root: Path, pins: Path) -> None:
    # Only compact metadata. The original read-only feature parts and candle
    # files are addressed by their verified descriptors, never copied.
    for line in pins.read_text().splitlines():
        digest, name = line.split("  ", 1)
        if name.startswith("snapshot/") or name in ("grid_backtest", "launch"):
            continue
        target = root / name
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(verified(parent / name, digest), target)


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("mr_isolation WICK_STUDY NEW_ROOT BINARY")
    prepare(*map(Path, sys.argv[1:]))
