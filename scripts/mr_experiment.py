"""Import a registered four-window GRID experiment into the usual verified study layout."""

from __future__ import annotations

import argparse
import fcntl
import json
import shutil
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import mr_study
from scripts import research_sweep as run
from scripts import run_venue_funding as funding
from scripts.equity_variants import PERIODS
from scripts.leader_execution_audit import check_execution_settings
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.run_delist_study import freeze
from scripts.run_global_tp_release import WINDOWS
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]


def _copy(path: Path, target: Path, digest: str) -> None:
    if target.exists():
        verified(target, digest)
        return
    target.parent.mkdir(exist_ok=True, parents=True)
    temp = target.with_suffix(target.suffix + ".part")
    shutil.copyfile(path, temp)
    verified(temp, digest).replace(target)


def register(source: Path, root: Path, calendar: Path) -> None:
    """Record an explicit job before its workers finish. Never discover arbitrary tmp files."""
    source = source.resolve(strict=True)
    manifest = source / "manifest.json"
    spec = run.read_json(manifest)
    require(
        set(spec["plans"]) == set(PERIODS) and spec["ids"] and root != source,
        "expected four matched experimental packets",
    )
    root.mkdir(parents=True, exist_ok=True)
    require(
        not root.is_symlink() and ((root / "experiment.json").exists() or not any(root.iterdir())),
        "expected a dedicated experiment directory",
    )
    path = root / "calendar.json"
    if not path.is_symlink():
        path.symlink_to(calendar.resolve(strict=True))
    require(path.samefile(calendar), "different shared calendar")
    freeze(
        root / "experiment.json",
        dict(
            source=str(source),
            manifest_sha256=run.sha256(manifest),
            calendar_sha256=run.sha256(path),
        ),
    )


def _packet(source: Path, root: Path, name: str, spec: Row) -> tuple[Row, Row, list[Row]]:
    src, dst = source / name, root / "runs" / name
    plan_sha = spec["plans"][name]["new"]
    _copy(src / "plan.json", dst / "plan.json", plan_sha)
    plan = run.read_json(dst / "plan.json")
    cmd = run.read_json(src / "receipt.json")
    summary = run.read_json(src / "engine/summary.json")
    ids = [c["id"] for c in plan["configurations"]]
    require(
        cmd["code"] == 0
        and cmd["command"]
        == [str(source / "grid_backtest"), "research-sweep", str(src / "plan.json")]
        and plan["output_dir"] == str(src / "engine")
        and spec["ids"] == {cid: i for i, cid in enumerate(ids)}
        and len(ids) == len(spec["ids"])
        and summary["plan_sha256"] == _scientific_hash(plan)
        and summary["build_sha256"] == spec["binary_sha256"]
        and summary["status"] == "COMPLETE_DIAGNOSTIC"
        and summary["audit"]["source_sha256_verified"]
        and plan["intraminute_order_v1"].lower() == name[3:]
        and (plan["start_ms"], plan["end_ms"])
        == WINDOWS["annual" if name.startswith("12") else "continuous"],
        "wrong experiment output",
    )
    for file in ("engine/plan.json", "engine/summary.json", "receipt.json"):
        _copy(src / file, dst / file, run.sha256(src / file))
    freeze(
        dst / "verified.json",
        dict(
            summary=summary,
            plan_sha256=plan_sha,
            summary_sha256=run.sha256(dst / "engine/summary.json"),
            binary_sha256=summary["build_sha256"],
            exit_code=cmd["code"],
            command=cmd["command"],
            cancelled=False,
            resource_error=None,
            launcher=dict(kind="direct-experiment"),
        ),
    )
    files = {}
    proof = run.read_json(src / "packed/ok.json")
    for key in ("portfolio_phases_v1", "binary_configurations"):
        info = summary[key]
        file = info["file"]
        require(
            file in storage.FINANCIAL and proof[Path(file).stem] == info["sha256"],
            "wrong experiment tape",
        )
        rel = Path("packed") / (file + ".zst")
        _copy(src / rel, dst / rel, proof[Path(file).stem + "_zst"])
        files[file] = dict(
            bytes=info["bytes"], sha256=info["sha256"], packed_bytes=(dst / rel).stat().st_size
        )
    freeze(dst / "packed/manifest.json", dict(schema=storage.SCHEMA, packet=name, files=files))
    if plan.get("minute_balances_v1"):
        info = summary["minute_balances_v1"]
        _copy(src / "engine/minutes.bin.zst", dst / "engine/minutes.bin.zst", info["sha256"])
    rows: list[Row] = json.loads((src / "verified.json").read_bytes())
    require([r["config_id"] for r in rows] == ids, "incomplete experimental ledger")
    with storage.packet_files(dst, series=False, scratch=Path("/dev/shm")) as tmp:
        frames = engine_results(tmp / "engine", summary)
        for cfg, row, frame in zip(plan["configurations"], rows, frames, strict=True):
            check_execution_settings(cfg, frame, plan, freshness=funding.TP_POLICY)
            require(
                frame["id"] == row["config_id"]
                and row["trade_hash"] == frame["trade_hash"]
                and row["period"] == name
                and row["series_sha256"] == files["series.bin"]["sha256"]
                and row["funding"] == cfg["venue_funding_v1"]
                and row["build_sha256"] == spec["binary_sha256"]
                and row["processed_records"] == summary["processed_records"],
                "mismatched experimental ledger",
            )
            row.update(
                packet=name,
                label=cfg["id"],
                policy="B1",
                mr_v1=cfg["mr_v1"],
                funding_policy=funding.POLICIES["demand"],
                listing_days_v1=plan.get("listing_days_v1", 30),
            )
            if cfg["mr_v1"].get("lift_open_grid"):
                row["grid_uplifts_v1"] = frame["grid_uplifts_v1"]
    return plan, summary, rows


def prepare(root: Path) -> bool:
    """Leave incomplete experiments pending. Only COMPLETE is visible to the publisher."""
    with (root / ".import.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if (root / "status.json").exists():
            return bool(run.read_json(root / "status.json")["status"] == "COMPLETE")
        ticket = run.read_json(root / "experiment.json")
        source = Path(ticket["source"])
        if not all(
            (source / name / file).is_file()
            for name in PERIODS
            for file in ("verified.json", "packed/ok.json")
        ):
            return False
        spec = run.read_json(verified(source / "manifest.json", ticket["manifest_sha256"]))
        verified(root / "calendar.json", ticket["calendar_sha256"])
        _copy(source / "grid_backtest", root / "grid_backtest", spec["binary_sha256"])
        _copy(source / "manifest.json", root / "manifest.json", ticket["manifest_sha256"])
        packets = {}
        records: dict[str, int] = {}
        plans = {}
        catalogue: dict[str, Row] = {}
        results = []
        for name in PERIODS:
            plan, summary, rows = _packet(source, root, name, spec)
            for cfg in plan["configurations"]:
                params = {k: v for k, v in cfg.items() if k != "venue_funding_v1"}
                require(
                    catalogue.setdefault(cfg["id"], params) == params, "changed experiment settings"
                )
            window = "annual" if name.startswith("12") else "continuous"
            require(
                records.setdefault(window, summary["processed_records"])
                == summary["processed_records"],
                "changed input",
            )
            plans[name] = summary["plan_sha256"]
            packets[name] = {
                summary[k]["file"]: summary[k]["sha256"]
                for k in ("portfolio_phases_v1", "binary_configurations")
            }
            freeze(root / "runs" / name / "results.json", dict(rows=rows))
            results.extend(rows)
        storage.check_packets(
            {root / "runs" / name: hashes for name, hashes in packets.items()}, workers=4
        )
        minute = [
            bool(run.read_json(root / "runs" / name / "plan.json").get("minute_balances_v1"))
            for name in PERIODS
        ]
        require(len(set(minute)) == 1, "mixed experiment time resolution")
        freeze(
            root / "study.json",
            dict(
                schema=mr_study.SCHEMA,
                capital=funding.CAPITAL,
                comparisons=len(results),
                plans=plans,
                packets=len(plans),
                catalogue=list(catalogue.values()),
                windows={k: list(v) for k, v in WINDOWS.items()},
                records=records,
                calendar_sha256=ticket["calendar_sha256"],
                binary_sha256=spec["binary_sha256"],
                minute_balances_v1=minute[0],
                experiment_sha256=run.sha256(root / "experiment.json"),
            ),
        )
        digest = run.sha256(root / "study.json")
        for name in PERIODS:
            folder = root / "runs" / name
            freeze(
                folder / "audit.json",
                dict(study_sha256=digest, results_sha256=run.sha256(folder / "results.json")),
            )
        run.write_json(root / "results.json", results)
        run.write_json(
            root / "status.json",
            dict(
                status="COMPLETE",
                study_sha256=digest,
                results_sha256=run.sha256(root / "results.json"),
                completed=len(results),
                total=len(results),
                complete_configs=len(catalogue),
                verified_packets=len(plans),
                packet_hashes=packets,
            ),
        )
        return True


if __name__ == "__main__":
    from scripts.auto_publish_gallery import publish_completed

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("root", type=Path)
    parser.add_argument("calendar", type=Path)
    args = parser.parse_args()
    register(args.source, args.root, args.calendar)
    if prepare(args.root):
        publish_completed(args.root, reuse=True)
