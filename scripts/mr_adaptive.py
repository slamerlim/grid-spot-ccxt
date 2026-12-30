"""Three predeclared MR comparisons with isolated funded wallets and frozen research inputs."""

from __future__ import annotations

import fcntl
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from scripts import mr_xt
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS, PROFILES
from scripts.mr_inputs import copy_study_input, snapshot_study, write
from scripts.mr_steps import STUDY_SHA
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
BASELINE = Path("/opt/grid-runs/equity-mr-resilience-20261228")
RESULTS_SHA = "caa06d5cc4d33b00776ce13016dab6a8e1fe6e53475adb0fe4cebb1e58ea51f1"
FEATURE_PLAN = "1400b90f7bfe2a11f1dae912e38f23897b8bb78489beba1da30088360eed4d09"
ABN_RECEIPT = "12a5bf34e8a1f2b664804cc91d8922f4947cf441569af42277a7efffcc1e33cb"
STAGES = ("a", "b", "xt")
XT_CACHE = Path("/opt/grid-runs/shared-research-inputs/mr-xt-20261228")


def variants(control: Row, stage: str, selected: list[str]) -> list[Row]:
    prefix = control["id"].removesuffix("-mrr-step3")
    require(
        prefix in PROFILES
        and control["id"] == prefix + "-mrr-step3"
        and control["step_pct"] == "3.0"
        and control["tp_pct"] == "8.0"
        and control["global_tp_pct"] == "3"
        and control["exchange_tp_pct"] == "5.0"
        and control["portfolio_selection_v1"]
        == dict(one_per_venue=True, score="protected", top_k=220, weight="fixed")
        and control["mr_v1"]
        == dict(
            lower_entry=True,
            trail_minutes=5,
            confirm_minutes=15,
            carry_gaps=True,
            wick_minimum=True,
        )
        and stage in STAGES,
        "wrong MR adaptive control",
    )
    if stage == "xt":
        candidates = {x["id"]: x for s in ("a", "b") for x in variants(control, s, [])}
        keys = [k for k in selected if k.startswith(prefix + "-")]
        require(
            len(selected) == len(set(selected)) == 10
            and len(keys) == 5
            and prefix + "-mra-03" in keys
            and prefix + "-mra-repeat" not in keys
            and set(keys) <= candidates.keys(),
            "wrong XT finalist list",
        )
        return [dict(candidates[k], id=k + "-xt") for k in keys]
    arms: dict[str, Row] = {}
    if stage == "a":
        arms.update(repeat={}, **{"03": {}, "04": {}})
        for mode in ("narrow", "medium", "wide"):
            arms[mode] = dict(spacing=mode)
        for signal in ("down", "either"):
            arms[signal] = dict(spacing="wick", wick_signal=signal)
            arms["narrow-" + signal] = dict(spacing="narrow_wick", wick_signal=signal)
    else:
        for signal in ("down", "either"):
            rank = dict(wick_rank=True, wick_signal=signal)
            arms["rank-" + signal] = rank
            arms["narrow-rank-" + signal] = dict(rank, spacing="narrow_wick")
            arms["medium-" + signal] = dict(spacing="medium_wick", wick_signal=signal)
            arms["medium-rank-" + signal] = dict(rank, spacing="medium_wick")
        arms["abn10"] = dict(score="abn10")
        arms["abn-eqb"] = dict(score="abn_eqb")
    return [
        dict(
            control,
            id=f"{prefix}-mr{stage}-{label}",
            step_pct="4.0" if label == "04" else "3.0",
            mr_v1=control["mr_v1"]
            if label == "repeat"
            else dict(control["mr_v1"], trail_minimum=True, **changes),
        )
        for label, changes in arms.items()
    ]


def _control(base: Row, profile: str) -> Row:
    return next(c for c in base["configurations"] if c["id"] == f"{profile}-mrr-step3")


def matched_plans(root: Path) -> dict[str, Row]:
    meta = run.read_json(root / "adaptive.json")
    if meta["stage"] == "density":
        from scripts import mr_density

        return mr_density.matched_plans(root, meta)
    if meta["stage"] == "buy_only":
        from scripts import mr_buy_only

        return mr_buy_only.matched_plans(root, meta)
    if meta["stage"] == "rank":
        from scripts import mr_rank

        return mr_rank.matched_plans(root, meta)
    if meta["stage"] == "eqb":
        from scripts import mr_eqb

        return mr_eqb.matched_plans(root, meta)
    if meta["stage"] in ("protection", "protection_buy", "protection_final"):
        from scripts import mr_protection

        return mr_protection.matched_plans(root, meta)
    if meta["stage"] in ("defense", "defense_stress"):
        from scripts import mr_defense

        return mr_defense.matched_plans(root, meta)
    if meta["stage"] == "rank90":
        from scripts import mr_rank90

        return mr_rank90.matched_plans(root, meta)
    if meta["stage"] == "age":
        from scripts import mr_age

        return mr_age.matched_plans(root, meta)
    if meta["stage"] == "reentry":
        from scripts import mr_reentry

        return mr_reentry.matched_plans(root, meta)
    if meta["stage"] == "windows":
        from scripts import mr_windows

        return mr_windows.matched_plans(root, meta)
    if meta["stage"] == "broader":
        from scripts import mr_broader

        return mr_broader.matched_plans(root, meta)
    if meta["stage"] in ("paired", "abn"):
        from scripts import mr_paired

        return mr_paired.matched_plans(root, meta)
    stage, selected = meta["stage"], meta["leaders"]
    plans = {}
    for period in PERIODS:
        base = run.read_json(
            verified(root / "templates" / f"{period}.json", meta["templates"][period])
        )
        for profile in PROFILES:
            configs = variants(_control(base, profile), stage, selected)
            name = f"{period}-{profile}"
            slots = (
                (5 if stage == "xt" else 6)
                if period.startswith("24")
                else (3 if stage == "xt" else 2)
            )
            plan = dict(
                base,
                configurations=configs,
                threads=slots,
                audit_threads=slots,
                output_dir=str(root / "runs" / name / "engine"),
                runtime_limits=dict(base["runtime_limits"], rss_bytes=20 * 2**30),
            )
            if any(c["mr_v1"].get("score") for c in configs):
                plan["abn_features_v1"] = meta["abn_features_v1"]
            if any(c["mr_v1"].get("wick_signal") for c in configs):
                plan["wick_features_v1"] = meta["wick_features_v1"]
            require(
                mr_xt.source_count(plan) == len(plan["sources"])
                and (len(plan["sources"]) == mr_xt.SOURCE_COUNT) == (stage == "xt")
                and run.sha256(root / "calendar.json") == plan["market_rules_v1"]["sha256"]
                and not plan["resume"]
                and not plan.get("duration_seconds")
                and not plan.get("stop_after_blocks"),
                "changed adaptive study inputs",
            )
            plans[name] = plan
    return plans


def check_control(packet: str, rows: list[Row]) -> None:
    """The unchanged 3% control must reproduce all of the archived economic results."""
    previous = json.loads(verified(BASELINE / "results.json", RESULTS_SHA).read_bytes())
    period, profile = packet.rsplit("-", 1)
    (old,) = [
        r for r in previous if r["period"] == period and r["config_id"] == profile + "-mrr-step3"
    ]
    (repeat,) = [r for r in rows if r["config_id"] == profile + "-mra-repeat"]
    ignore = {"build_sha256", "series_sha256", "config_id", "label", "packet"}
    diff = [
        k
        for k in (old.keys() | repeat.keys()) - ignore
        if k not in old or k not in repeat or old[k] != repeat[k]
    ]
    require(not diff, f"{packet} control changed: {sorted(diff)}")


def _inputs(root: Path) -> None:
    """Only the baseline metadata is copied. The existing read-only 15 min cache is shared."""
    study = run.read_json(verified(BASELINE / "study.json", STUDY_SHA))
    for name in ("templates", "features", "tools"):
        (root / name).mkdir()
    for name, digest in (
        ("calendar.json", study["calendar_sha256"]),
        ("tools/verify_packets.py", study["ledger_sha256"]),
        ("features/plan.json", FEATURE_PLAN),
    ):
        copy_study_input(verified(BASELINE / name, digest), root / name)
    for period in PERIODS:
        packet = period + "-bar15"
        path = BASELINE / "runs" / packet / "plan.json"
        base = run.read_json(path)
        require(_scientific_hash(base) == study["plans"][packet], "wrong archived plan")
        write(root / "templates" / (period + ".json"), base)
    write(root / "records.json", study["records"])


def _expanded_features(root: Path, binary: Path, abn: Path, selected: list[str]) -> Row:
    inputs = root / "features"
    plan = run.read_json(inputs / "plan.json")
    plan.pop("output_file")
    if (XT_CACHE / "features/receipt.json").exists():
        receipt = run.read_json(XT_CACHE / "features/receipt.json")
    else:
        require(
            shutil.disk_usage(root).free >= 50 * 2**30, "XT features need 18 GiB + 32 GiB reserve"
        )
        receipt = json.loads(
            subprocess.check_output([binary, "selection-features", inputs / "plan.json"])
        )
    require(
        receipt["trade_count"] == mr_xt.SOURCE_COUNT
        and receipt["parts"]
        and receipt["source_manifest_sha256"] == plan["source_manifest_sha256"]
        and receipt["plan_sha256"] == _digest(plan)
        and all(p["plan_sha256"] == receipt["plan_sha256"] for p in receipt["parts"]),
        "incomplete expanded XT feature cache",
    )
    for part in receipt["parts"]:
        verified(Path(part["path"]), part["sha256"])
    write(inputs / "receipt.json", receipt)
    for period in PERIODS:
        path = root / "templates" / (period + ".json")
        base = run.read_json(path)
        base["selection_features"] = {"parts": receipt["parts"]}
        write(path, base)
    if not any(k.endswith(("-abn10", "-abn-eqb")) for k in selected):
        return {}
    folder = root / "abn"
    folder.mkdir()
    write(
        folder / "plan.json",
        dict(
            schema="grid-abn-preparation-v1",
            selection_features=base["selection_features"],
            market_rules_v1=base["market_rules_v1"],
        ),
    )
    if (XT_CACHE / "abn/receipt.json").exists():
        require(
            run.read_json(XT_CACHE / "abn/plan.json") == run.read_json(folder / "plan.json"),
            "XT ABN inputs changed",
        )
        scores = run.read_json(XT_CACHE / "abn/receipt.json")
    else:
        scores = json.loads(
            subprocess.check_output([abn, folder / "plan.json", folder / "scores.bin", "32"])
        )
    require(scores["trade_count"] == mr_xt.SOURCE_COUNT, "incomplete XT ABN cache")
    write(folder / "receipt.json", scores)
    return scores


def _child(queue: Path, stage: str) -> Path:
    return queue.with_name(queue.name + "-" + stage)


def prepare_stage(queue: Path, stage: str) -> Path:
    from scripts.mr_wick_features import prepare

    root = _child(queue, stage)
    parent = _child(queue, "a")
    abn, binary = queue / "grid_abn", queue / "grid_backtest"
    root.mkdir(mode=0o700)
    write(root / "preparation.json", {"queue_sha256": run.sha256(queue / "pinned.sha256")})
    _inputs(root)
    selected: list[str] = []
    scores: Row = {}
    if stage == "xt":
        from scripts.mr_adaptive_report import leaders

        selected = leaders(parent, _child(queue, "b"))
        mr_xt.extend(root, queue / "xt.json.gz")
        scores = _expanded_features(root, binary, abn, selected)
    elif stage == "b":
        scores = run.read_json(verified(BASELINE / "abn/receipt.json", ABN_RECEIPT))
    if scores:
        verified(Path(scores["path"]), scores["sha256"])
    if stage == "b":
        flags = run.read_json(parent / "adaptive.json")["wick_features_v1"]
        verified(Path(flags["path"]), flags["sha256"])
    else:
        base = run.read_json(root / "templates/24-ohlc.json")
        flags = prepare(base, root / "wicks", abn)
    write(
        root / "adaptive.json",
        dict(
            schema="grid-mr-adaptive-v1",
            stage=stage,
            leaders=selected,
            queue=str(queue),
            queue_sha256=run.sha256(queue / "pinned.sha256"),
            baseline=str(BASELINE),
            templates={p: run.sha256(root / "templates" / f"{p}.json") for p in PERIODS},
            wick_features_v1=flags,
            abn_features_v1={k: scores[k] for k in ("path", "sha256")} if scores else None,
        ),
    )
    matched_plans(root)
    snapshot_study(root, binary)
    return root


def finish(root: Path) -> None:
    """Retry just the handoff on restart. Only discard checkpoints after a checked report."""
    from scripts import delist_storage as storage
    from scripts.auto_publish_gallery import publish_completed

    status = run.read_json(root / "status.json")
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    require(
        status["status"] == "COMPLETE"
        and study["adaptive"] == run.read_json(root / "adaptive.json")
        and status["completed"] == status["total"] == study["comparisons"]
        and status["packet_hashes"].keys() == study["plans"].keys()
        and all(Path(k).name == k and k not in ("", "..") for k in study["plans"]),
        "incomplete adaptive study",
    )
    verified(root / "results.json", status["results_sha256"])
    proof = root / "handoff.json"
    stage = study["adaptive"]["stage"]
    kind = (
        stage
        if stage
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
        )
        else "adaptive"
    )
    if stage in ("defense", "defense_stress"):
        kind = "defense"
    if stage in ("protection", "protection_buy", "protection_final"):
        kind = "protection"
    report = root / f"{kind}-report.json"
    text = root / f"{kind}-report.md"
    if proof.exists():
        saved = run.read_json(proof)
        verified(root / "status.json", saved["status_sha256"])
        verified(report, saved["report_sha256"])
        verified(text, saved["text_sha256"])
        return
    publish_completed(root, reuse=True)
    require(
        run.read_json(root / "publication/status.json")["status"] == "PUBLISHED",
        "unpublished adaptive experiment",
    )
    if kind == "density":
        from scripts import mr_density

        mr_density.write_report(root, study["adaptive"])
    elif kind == "defense":
        from scripts.mr_defense_report import write_report

        if stage == "defense_stress":
            parent = Path(study["adaptive"]["parent"])
            verified(parent / "defense-report.json", study["adaptive"]["parent_report_sha256"])
            write_report(parent, root)
        else:
            write_report(root)
    else:
        subprocess.run([sys.executable, "-uB", "-m", f"scripts.mr_{kind}_report", root], check=True)
    require(run.read_json(report)["results_sha256"] == status["results_sha256"], "wrong report")
    record = dict(
        status_sha256=run.sha256(root / "status.json"),
        report_sha256=run.sha256(report),
        text_sha256=run.sha256(text),
    )
    for name, hashes in status["packet_hashes"].items():
        storage.remove_checkpoints(root / "runs" / name, hashes)
    write(proof, record)


def execute(queue: Path) -> None:
    binding = run.sha256(queue / "pinned.sha256")
    for stage in STAGES:
        root = _child(queue, stage)
        run.write_json(
            queue / "progress.json", dict(stage=stage, status="PREPARING", root=str(root))
        )
        if root.exists() and not (root / "pinned.sha256").exists():
            # No worker can start without the frozen manifest. Preserve aborted
            # input preparation separately and never rename a simulation.
            require(
                not root.is_symlink()
                and run.read_json(root / "preparation.json")["queue_sha256"] == binding
                and not (root / "runs").exists()
                and not (root / "study.json").exists(),
                "incomplete adaptive study with unknown owner",
            )
            root.rename(queue / f"preparation-{stage}-{time.time_ns()}")
        if not root.exists():
            prepare_stage(queue, stage)
        require(
            not root.is_symlink()
            and run.read_json(root / "adaptive.json")["queue_sha256"] == binding,
            "different adaptive queue",
        )
        run.write_json(queue / "progress.json", dict(stage=stage, status="RUNNING", root=str(root)))
        with (root / "run.log").open("ab", buffering=0) as log:
            subprocess.run([root / "launch"], stdout=log, stderr=subprocess.STDOUT, check=True)
        require(
            run.read_json(root / "status.json")["status"] == "COMPLETE"
            and (root / "handoff.json").is_file()
            and run.read_json(root / "publication/status.json")["status"] == "PUBLISHED",
            "unpublished adaptive experiment",
        )
    run.write_json(queue / "progress.json", dict(stage="xt", status="COMPLETE", completed=200))


def plan(queue: Path, binary: Path, abn: Path) -> None:
    require(not any(_child(queue, s).exists() for s in STAGES), "adaptive studies already present")
    queue.mkdir(mode=0o700)
    shutil.copy(abn.resolve(strict=True), queue / "grid_abn")
    shutil.copyfile(verified(mr_xt.SNAPSHOT, mr_xt.SNAPSHOT_SHA), queue / "xt.json.gz")
    write(queue / "queue.json", dict(stages=list(STAGES), scenarios=[80, 80, 40]))
    snapshot_study(queue, binary.resolve(strict=True))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--run":
        q = Path(sys.argv[2]).resolve(strict=True)
        with (q / "queue.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                execute(q)
            except Exception as error:
                progress = q / "progress.json"
                if progress.exists():
                    run.write_json(
                        progress,
                        dict(run.read_json(progress), status="INTERRUPTED", error=repr(error)),
                    )
                raise
    elif len(sys.argv) == 4:
        plan(*(Path(a).resolve() for a in sys.argv[1:]))
    else:
        sys.exit("mr_adaptive QUEUE_DIR GRID_BACKTEST GRID_ABN")
