"""Run matched MR sweeps on a prepared, immutable archive."""

from __future__ import annotations

import fcntl
import multiprocessing
import sys
import threading
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import mr_defense, mr_isolation, mr_protection, mr_resilience
from scripts import research_sweep as run
from scripts import run_venue_funding as funding
from scripts.equity_variants import PERIODS, ranking
from scripts.mr_inputs import input_set
from scripts.mr_study import (
    PARENT_SHA,
    SCHEMA,
    archived_wicks,
    full_fill_config,
    listing_windows,
    packet_builds,
    plans_for,
)
from scripts.mr_wicks import audit_funded, audit_worker_count
from scripts.realized_metrics import equity_result
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.run_delist_study import freeze
from scripts.run_global_tp_release import WINDOWS
from scripts.run_stability import replay
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
AUDIT_WORKERS = 3


def audit(
    root: Path, name: str, plan: Row, study: Row, digest: str
) -> tuple[list[Row], dict[str, str]]:
    folder = root / "runs" / name
    period = name[:7]
    window = "annual" if period.startswith("12") else "continuous"
    summary, hashes = funding.receipt(folder, plan, digest, study["records"][window])
    if study.get("minute_balances_v1"):
        from scripts.minute_series import check_minute_output

        check_minute_output(folder, plan, summary)
    report = folder / "results.json"
    proof = folder / "audit.json"
    study_hash = run.sha256(root / "study.json")
    stage = study.get("adaptive", {}).get("stage")
    reentry = stage in (
        "reentry",
        "age",
        "rank90",
        "eqb",
        "rank",
        "buy_only",
        "density",
        *mr_defense.STAGES,
        *mr_protection.STAGES,
    )
    if proof.exists():
        receipt = run.read_json(proof)
        require(receipt["study_sha256"] == study_hash, "unexpected MR study")
        rows = run.read_json(verified(report, receipt["results_sha256"]))["rows"]
    else:
        exits: dict[str, Row] = {}
        ledger, extras, wick = audit_funded(
            folder,
            plan,
            summary,
            workers=audit_worker_count(root, study, len(plan["configurations"])),
            count_reversals=stage in (*mr_protection.STAGES, "eqb", "rank", "buy_only", "density"),
            count_buys=any(
                k in study for k in ("resilience_parent_sha256", "steps_parent_sha256", "adaptive")
            ),
        )
        effective = {c["id"]: c for c in plan["configurations"]}
        if "adaptive" in study or archived_wicks(plan["configurations"]):
            # Keep the verified diagnostics available without re-expanding a financial tape.
            for frame in engine_results(folder / "engine", summary):
                cid = frame["id"]
                effective[cid] = full_fill_config(effective[cid], frame)
                if "adaptive" not in study:
                    continue
                if reentry:
                    from scripts.mr_exit_review import episodes

                    cycles = frame["aggregate_cycles"]
                    wait = cycles["tp_sell_wait_v1"]["total"]
                    exits[frame["id"]] = {"wait": wait, "events": cycles["tp_exit_episodes_v1"]}
                if effective[cid]["mr_v1"].get("trail_minimum"):
                    selected = frame["portfolio_selection"]
                    if stage in ("rank", "buy_only", "density"):
                        require(
                            selected["funding_order"] == "score_cost_sha256",
                            "wrong funding priority",
                        )
                    extras[frame["id"]].update(
                        grid_uplifts_v1=frame["grid_uplifts_v1"],
                        cycle_step_counts=selected["cycle_step_counts"],
                        cycle_level_counts=selected["cycle_level_counts"],
                        peak_planned_ladders=selected["peak_planned_ladders"],
                    )
                    if stage == "density":
                        extras[frame["id"]]["trade_hash"] = frame["trade_hash"]
                        if "listing_study_v1" in effective[cid]["mr_v1"]:
                            from scripts.mr_listing_study import step_totals

                            policy = effective[cid]["mr_v1"]["listing_study_v1"]
                            extras[cid].update(step_totals(selected, policy))
        rows = []
        for raw, cfg in zip(ledger, plan["configurations"], strict=True):
            cid = cfg["id"]
            require(
                raw["config_id"] == cid
                and raw["funding"] == cfg["venue_funding_v1"]
                and F(raw["initial_capital"]) == funding.CAPITAL
                and raw["order"].lower() == period[3:]
                and raw["months"] == int(period[:2])
                and raw["series_sha256"] == hashes["series.bin"]
                and F(raw["rp"]) == F(extras[cid]["realized_pnl"]),
                "MR ledger mismatch",
            )
            raw.update(extras[cid])
            row = equity_result(raw)
            if stage in (
                "age",
                "rank90",
                "eqb",
                "rank",
                "buy_only",
                "density",
                *mr_defense.STAGES,
                *mr_protection.STAGES,
            ):
                row["listing_days_v1"] = plan.get("listing_days_v1", 30)
            if reentry:
                info = exits.pop(cid)
                row["tp_exits"] = episodes(info["events"], row)
                row["tp_wait"] = info["wait"]
                require(0 <= F(info["wait"]["open_cost"]) <= F(row["spent"]), "invalid TP balance")
            if "steps_parent_sha256" in study or "adaptive" in study:
                row["bar_minutes"] = summary["selection_bar_minutes"]
                require(
                    row["bar_minutes"] == 15 and summary["selection_review_minutes"] == 60,
                    "changed ranking settings in grid step study",
                )
            if "resilience_parent_sha256" in study:
                row["bar_minutes"] = summary["selection_bar_minutes"]
                require(
                    name == f"{period}-bar{row['bar_minutes']}"
                    and summary["selection_review_minutes"] == 60,
                    "unexpected observation or review interval",
                )
            policy = effective[cid].get("mr_v1", {})
            if policy.get("venue_mean"):
                row["exchange_tp_pct"] = None
            metric = "profit" if "wick_profit" in wick[cid] else "pnl"
            local = F(wick[cid]["local_" + metric])
            gain = F(wick[cid]["wick_" + metric])
            require(0 <= gain <= local <= F(row["realized_profit"]), "inconsistent wick PnL")
            row.update(
                packet=name,
                period=period,
                label=cid,
                profile=cid.split("-")[0],
                policy="B1",
                mr_v1=policy,
                funding_policy=funding.POLICIES["demand"],
                wicks=wick[cid],
                wick_share_local_pct=str(100 * gain / local) if local else None,
                monthly_equity_pct=row["monthly_total_pnl_pct_of_initial_capital"],
                full_coverage=all(
                    v["active_months"] == v["available_months"] for v in row["venues"].values()
                ),
            )
            rows.append(row)
    require(all(r["build_sha256"] == digest for r in rows), "wrong MR report build")
    if "isolation_parent_sha256" in study:
        mr_isolation.check_control(root, name, rows)
    if study.get("adaptive", {}).get("stage") == "a":
        from scripts.mr_adaptive import check_control

        check_control(name, rows)
    if study.get("adaptive", {}).get("stage") == "windows":
        from scripts import mr_windows

        mr_windows.check_steps(rows)
    if study.get("adaptive", {}).get("stage") == "broader":
        from scripts import mr_broader

        mr_broader.check_packet(root, name, rows, study["adaptive"])
    if stage == "density":
        from scripts import mr_density

        mr_density.check_packet(root, name, rows, plan, study["adaptive"])
    elif stage == "buy_only":
        from scripts import mr_buy_only

        mr_buy_only.check_packet(root, name, rows, plan, study["adaptive"])
    elif stage == "rank":
        from scripts import mr_rank

        mr_rank.check_packet(root, name, rows, plan, study["adaptive"])
    elif stage == "eqb":
        from scripts import mr_eqb

        mr_eqb.check_packet(root, name, rows, plan, study["adaptive"])
    elif stage in mr_protection.STAGES:
        mr_protection.check_packet(root, name, rows, plan, study["adaptive"])
    elif stage in mr_defense.STAGES:
        mr_defense.check_packet(root, name, rows, plan, study["adaptive"])
    elif stage == "rank90":
        from scripts import mr_rank90

        mr_rank90.check_packet(name, rows, plan)
    elif stage == "age":
        from scripts import mr_age

        mr_age.check_packet(name, rows, plan)
    elif reentry:
        from scripts import mr_reentry

        mr_reentry.check_packet(root, name, rows, study["adaptive"])
    if study.get("adaptive", {}).get("stage") in ("paired", "abn"):
        from scripts import mr_paired

        mr_paired.check_packet(
            root,
            name,
            rows,
            study["paired_controls_sha256"],
            abn=study["adaptive"]["stage"] == "abn",
        )
    return rows, hashes


def prepare_workers(root: Path, plans: dict[str, Row], study: Row, binding: Row) -> dict[str, Path]:
    original = root / "grid_backtest"
    accelerated = root / "optimized/grid_backtest"
    builds = packet_builds(root, study, binding)
    imports: dict[str, Row] = {}
    if "continuation_sha256" in binding:
        continuation = run.read_json(
            verified(root / "continuation.json", binding["continuation_sha256"])
        )
        if "checkpoint_parity_sha256" in continuation:
            imports = run.read_json(
                verified(root / "optimized/parity.json", continuation["checkpoint_parity_sha256"])
            )["packets"]
            require(
                study.get("adaptive", {}).get("stage") == "rank"
                and all(
                    (root / "runs" / k / "verified.json").exists()
                    for k in plans.keys() - imports.keys()
                )
                and sum(len(plans[k]["configurations"]) for k in imports) <= 32,
                "invalid continuation slots",
            )
    resilience = "resilience_parent_sha256" in study
    isolation = any(
        k in study for k in ("isolation_parent_sha256", "steps_parent_sha256", "adaptive")
    )
    require(builds.keys() == plans.keys(), "MR packet roster")
    executables: dict[str, Path] = {}
    for name, plan in plans.items():
        folder = root / "runs" / name
        path = original if builds[name] == study["binary_sha256"] else accelerated
        executables[name] = verified(path, builds[name])
        started = folder / "execution-start.json"
        if name in imports:
            # Completed packets use no compute slots. The remaining rank
            # packets can now run one worker per configuration.
            plan.update(threads=len(plan["configurations"]), audit_threads=8)
            if not started.exists():
                verified(
                    folder / "engine/checkpoint.latest.json", imports[name]["checkpoint_sha256"]
                )
                plan["resume"] = True
        if started.exists():
            receipt = run.read_json(started)
            saved = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
            require(
                receipt["binary_sha256"] == builds[name]
                and _scientific_hash(saved) == study["plans"][name],
                "MR restart would change build or scientific parameters",
            )
            if isolation or resilience:
                require(
                    saved["threads"] == plan["threads"]
                    and saved["audit_threads"] == plan["audit_threads"],
                    "MR isolation restart would change thread counts",
                )
            if (folder / "verified.json").exists():
                plans[name] = saved
                continue
        if isolation or resilience:
            continue
        plan["threads"] = 4
        plan["audit_threads"] = 4
        plan["runtime_limits"]["rss_bytes"] = 20 * 2**30
    if resilience:
        require(
            all(p["threads"] == len(p["configurations"]) for p in plans.values()),
            "invalid MR resilience threads",
        )
        return executables
    if study.get("adaptive", {}).get("stage") in (
        *mr_defense.STAGES,
        *mr_protection.STAGES,
        "density",
    ):
        require(
            sum(p["threads"] for p in plans.values()) <= 32
            and all(0 < p["threads"] <= len(p["configurations"]) for p in plans.values()),
            "invalid defense slots",
        )
        return executables
    if study.get("adaptive", {}).get("stage") == "rank90":
        require(
            len(plans) == len(PERIODS)
            and all(p["threads"] == len(p["configurations"]) == 3 for p in plans.values()),
            "invalid ranking study slots",
        )
        return executables
    if study.get("adaptive", {}).get("stage") == "age":
        require(
            len(plans) == len(PERIODS) * len(listing_windows(study["adaptive"]))
            and all(p["threads"] == len(p["configurations"]) == 1 for p in plans.values()),
            "invalid MR age slots",
        )
        return executables
    if isolation:
        require(
            bool(imports) or sum(p["threads"] for p in plans.values()) == 32,
            "invalid MR isolation slots",
        )
        return executables
    # Distribute spare slots to the longest runs. Checkpoints contain only
    # complete time blocks and are independent of thread assignment.
    active = sorted(
        (k for k in plans if not (root / "runs" / k / "verified.json").exists()),
        reverse=True,
    )
    for i, name in enumerate(active):
        slots, extra = divmod(32, len(active))
        plans[name]["threads"] = min(len(plans[name]["configurations"]), slots + int(i < extra))
        plans[name]["audit_threads"] = min(6, plans[name]["threads"])
    return executables


def execute(root: Path) -> None:
    from scripts.auto_publish_gallery import publish_completed

    status = root / "status.json"
    if status.is_file() and run.read_json(status)["status"] == "COMPLETE":
        publish_completed(root, reuse=True)
        return
    binary = root / "grid_backtest"
    plans = plans_for(root)
    ledger = root / "tools/verify_packets.py"
    sys.path.insert(0, str(ledger.parent))
    catalogue: dict[str, Row] = {}
    for plan in plans.values():
        for cfg in plan["configurations"]:
            params = {k: v for k, v in cfg.items() if k != "venue_funding_v1"}
            require(
                catalogue.setdefault(cfg["id"], params) == params,
                "different parameters across windows",
            )
    resilience = (root / "resilience-parent-study.json").exists()
    steps = root / "steps-parent-study.json"
    isolation = (root / "isolation-parent-study.json").exists() and not resilience
    adaptive = run.read_json(root / "adaptive.json") if (root / "adaptive.json").exists() else None
    count = 12 if isolation or resilience or steps.exists() else 20
    if adaptive and adaptive["stage"] == "xt":
        count = 10
    if adaptive and adaptive["stage"] in ("windows", "paired", "broader"):
        count = 18
    if adaptive and adaptive["stage"] in ("abn", "reentry"):
        count = 12
    expected_packets = 12 if resilience else 8
    if adaptive and adaptive["stage"] in mr_defense.STAGES:
        count, expected_packets = (16, 8) if adaptive["stage"] == "defense" else (4, 4)
    if adaptive and adaptive["stage"] in mr_protection.STAGES:
        count, expected_packets = (
            (10, 8) if adaptive["stage"] == "protection" else (len(adaptive["arms"]), 4)
        )
    if adaptive and adaptive["stage"] == "rank90":
        count, expected_packets = 3, len(PERIODS)
    if adaptive and adaptive["stage"] in ("rank", "buy_only"):
        count, expected_packets = 12, 2 * len(PERIODS)
    if adaptive and adaptive["stage"] == "density":
        from scripts import mr_density

        count, expected_packets = mr_density.case_count(adaptive), len(PERIODS)
    if adaptive and adaptive["stage"] == "eqb":
        count, expected_packets = 8, 2 * len(PERIODS)
    if adaptive and adaptive["stage"] == "age":
        count = len(listing_windows(adaptive))
        expected_packets = count * len(PERIODS)
    require(len(catalogue) == count and len(plans) == expected_packets, "incomplete series")
    study: Row = dict(
        schema=SCHEMA,
        comparisons=count * len(PERIODS),
        packets=len(plans),
        capital=funding.CAPITAL,
        windows={k: list(v) for k, v in WINDOWS.items()},
        records=run.read_json(root / "records.json"),
        catalogue=list(catalogue.values()),
        policy="B1",
        binary_sha256=run.sha256(binary),
        plans={name: _scientific_hash(plan) for name, plan in plans.items()},
        calendar_sha256=run.sha256(root / "calendar.json"),
        ledger_sha256=run.sha256(ledger),
        tp_freshness_v1="last_known_capped",
        delisting_mode="block_all",
    )
    if any(p.get("delisting_exit_v1") for p in plans.values()):
        require(all(p.get("delisting_exit_v1") is True for p in plans.values()), "mixed exits")
        study["delisting_exit_v1"] = True
    if any(p.get("minute_balances_v1") for p in plans.values()):
        require(all(p.get("minute_balances_v1") for p in plans.values()), "mixed time resolution")
        study["minute_balances_v1"] = True
    if adaptive:
        study["adaptive"] = adaptive
        if adaptive["stage"] in ("paired", "abn"):
            from scripts import mr_paired

            study["paired_controls_sha256"] = mr_paired.bind_controls(root, adaptive)
    if (root / "parent-study.json").exists():
        study["parent_study_sha256"] = PARENT_SHA
    if steps.exists():
        study["steps_parent_sha256"] = run.sha256(steps)
    if isolation:
        study["isolation_parent_sha256"] = mr_isolation.STUDY_SHA
        study["isolation_results_sha256"] = mr_isolation.RESULTS_SHA
    if resilience:
        study["resilience_parent_sha256"] = mr_resilience.STUDY_SHA
        study["resilience_results_sha256"] = mr_resilience.RESULTS_SHA
    freeze(root / "study.json", study)
    binding = dict(study_sha256=run.sha256(root / "study.json"))
    continuation = root / "continuation.json"
    if continuation.exists():
        binding["continuation_sha256"] = run.sha256(continuation)
    if (root / "status.json").exists():
        previous = run.read_json(root / "status.json")
        if "continuation_sha256" in previous:
            require(
                previous["continuation_sha256"] == binding.get("continuation_sha256"),
                "changed MR continuation",
            )
    executables = prepare_workers(root, plans, study, binding)
    # A restart can select an already saved packet. Check the final paths
    # because relocation intentionally does not alter the scientific hash.
    freeze(root / "input-set.json", input_set(root, plans))
    builds = packet_builds(root, study, binding)
    results: list[Row] = []
    packets: dict[str, dict[str, str]] = {}

    def progress(status: str, **extra: Any) -> None:
        scores = ranking(results)
        run.write_json(root / "results.json", results)
        run.write_json(root / "ranking.json", scores)
        run.write_json(
            root / "status.json",
            dict(
                status=status,
                completed=len(results),
                total=study["comparisons"],
                complete_configs=len(scores),
                verified_packets=len(packets),
                **binding,
                **extra,
            ),
        )

    writer = threading.Lock()

    def receive(name: str) -> None:
        print("Verifying", name, flush=True)
        rows, hashes = checks.submit(audit, root, name, plans[name], study, builds[name]).result()
        folder = root / "runs" / name
        # These receipts belong to this packet only. Freeze them before packing
        # so recovery can reuse the ledger even if compression is interrupted.
        report = folder / "results.json"
        freeze(report, {"rows": rows})
        freeze(
            folder / "audit.json",
            dict(study_sha256=binding["study_sha256"], results_sha256=run.sha256(report)),
        )
        storage.pack_packet(folder, hashes, pool=compressors)
        with writer:
            packets[name] = hashes
            results.extend(rows)
            progress("RUNNING")
            print("Verified", name, len(results), flush=True)

    (root / "runs").mkdir(exist_ok=True)
    progress("RUNNING")
    # Start the independent ledger as soon as the packet releases compute slots.
    audit_workers = (
        min(len(plans), 8)
        if study.get("adaptive", {}).get("stage")
        in (
            "windows",
            "paired",
            "abn",
            "broader",
            "reentry",
            "age",
            "rank90",
            "eqb",
            "rank",
            "buy_only",
            "density",
            *mr_defense.STAGES,
            *mr_protection.STAGES,
        )
        else AUDIT_WORKERS
    )
    try:
        # The minute replay reserves 8 GiB for all compressors together.
        # Only publication of the shared results and status needs serialization.
        with (
            ProcessPoolExecutor(
                max_workers=audit_workers, mp_context=multiprocessing.get_context("spawn")
            ) as checks,
            storage.PackingPool(1, minute=bool(study.get("minute_balances_v1"))) as compressors,
        ):
            replay(
                root / "runs",
                binary,
                plans,
                readers=5 if resilience else min(len(plans), 8),
                engine_threads=32,
                packet_binaries=executables,
                # Different bar intervals map different files. Charge each packet in full.
                shared_features=not resilience,
                overlap_audit=True,
                audit_workers=audit_workers,
                window_records=study["records"],
                on_verified=receive,
            )
        require(
            len(results) == study["comparisons"] and len(ranking(results)) == count,
            "incomplete MR experiment",
        )
        storage.check_packets(
            {root / "runs" / name: hashes for name, hashes in packets.items()},
            workers=min(8, len(packets)),
        )
        if not adaptive:
            for name, hashes in packets.items():
                storage.remove_checkpoints(root / "runs" / name, hashes)
    except BaseException as error:
        progress("INTERRUPTED", error=repr(error))
        raise
    if adaptive:
        progress(
            "COMPLETE", results_sha256=run.sha256(root / "results.json"), packet_hashes=packets
        )
    else:
        progress("COMPLETE")
    # A gallery failure must never roll back COMPLETE or rerun the simulator.
    publish_completed(root, reuse=True)


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve(strict=True)
    with (root / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (root / "adaptive.json").exists():
            from scripts.mr_adaptive import finish

            status = root / "status.json"
            if not status.exists() or run.read_json(status)["status"] != "COMPLETE":
                execute(root)
            finish(root)
            if run.read_json(root / "adaptive.json")["stage"] == "defense":
                mr_defense.follow_up(root)
            if run.read_json(root / "adaptive.json")["stage"] in mr_protection.STAGES[:-1]:
                mr_protection.follow_up(root)
            if run.read_json(root / "adaptive.json")["stage"] == "reentry":
                from scripts import mr_tp_age

                mr_tp_age.main(root)
        else:
            execute(root)
