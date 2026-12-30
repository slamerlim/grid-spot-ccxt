"""Prepare the dated-identity successor of a funded study, then wait without holding its locks."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_venue_funding as funding
from scripts.asset_identity import calendar
from scripts.funding_identity_reuse import stage
from scripts.mr_inputs import copy_study_input
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_delist_study import PERIODS, freeze
from scripts.venue_funding_inputs import VENUES, prepare_features, prepare_rules, roster

Row = dict[str, Any]


def opening_wallets(rows: list[Row], *, count: int = 72) -> Row:
    wallets: Row = {}
    seen = set()
    for r in rows:
        label, period, policy = r["label"], r["period"], r["funding_policy"]
        wallet = r["funding"]
        key = (label, period, policy)
        require(
            period in PERIODS
            and policy in funding.POLICIES.values()
            and key not in seen
            and set(wallet) == set(VENUES)
            and sum(map(F, wallet.values())) == funding.CAPITAL
            and min(map(F, wallet.values())) >= 0,
            "wrong or duplicate funded case",
        )
        seen.add(key)
        entry = wallets.setdefault(period[:2], {}).setdefault(label, {})
        require(entry.setdefault(policy, wallet) == wallet, "wallets differ by price order")
    require(
        len(seen) == count * len(PERIODS) * len(funding.POLICIES)
        and all(len(wallets.get(m, {})) == count for m in ("12", "24"))
        and wallets["12"].keys() == wallets["24"].keys(),
        "incomplete opening wallets",
    )
    return wallets


def wallet_changes(old: Row, rows: list[Row], *, count: int = 72) -> Row:
    """Report each changed starting split once, even though both orders use it."""
    current = opening_wallets(rows, count=count)
    require(
        current.keys() == old.keys() and all(current[m].keys() == old[m].keys() for m in current),
        "parent strategies differ",
    )
    changed = []
    for r in rows:
        policy, m, label = r["funding_policy"], r["period"][:2], r["label"]
        prior = old[m][label][policy]
        if r["funding"] == prior:
            continue
        require(policy == funding.POLICIES["demand"], "equal split changed")
        r["previous_funding"] = prior
        if r["order"] == "OHLC":
            changed.append(dict(months=int(m), label=label, previous=prior, current=r["funding"]))
    return dict(
        demand_windows=sum(map(len, current.values())), changed=len(changed), allocations=changed
    )


def stage_queue(root: Path, parent: Path, pilot: Path, retirement: Path) -> str:
    require(
        root.name.startswith("venue-funding-")
        and root.parent == parent.parent
        and root not in (parent, pilot)
        and not (root / "study.json").exists(),
        "wrong destination",
    )
    state = run.read_json(parent / "status.json")
    study = run.read_json(verified(parent / "study.json", state["study_sha256"]))
    require(
        study
        == funding.manifest(parent, run.sha256(parent / "grid_backtest"), funding.inputs(parent)),
        "changed predecessor manifest",
    )
    require(
        run.read_json(pilot / "study.json")["parent_sha256"] == state["study_sha256"],
        "pilot has different parent",
    )
    reuse = stage(root, pilot)
    files = {
        "grid_backtest": (pilot, reuse["binary_sha256"]),
        "registry.json": (pilot, reuse["registry_sha256"]),
        "rule-coverage.json": (parent, run.read_json(parent / "calendar.json")["coverage_sha256"]),
    }
    files.update({name: (parent, digest) for name, digest in study["rules_sha256"].items()})
    for name, (base, sha) in files.items():
        dst = root / name
        if not dst.exists():
            copy_study_input(verified(base / name, sha), dst)
        verified(dst, sha)
    if not (root / "features_engine").exists():
        os.link(root / "grid_backtest", root / "features_engine")
    verified(root / "features_engine", reuse["binary_sha256"])
    inputs = roster()
    prepare_rules(root, inputs)
    events = calendar(run.read_json(root / "registry.json"), inputs)
    seal = run.read_json(retirement)["seal"]
    verified(retirement.parent / "sealed.json", seal)
    spec = dict(
        binary_sha256=reuse["binary_sha256"],
        registry_sha256=reuse["registry_sha256"],
        events_sha256=_digest(events),
        reuse=reuse,
        previous_study_sha256=state["study_sha256"],
    )
    freeze(
        root / "queue.json",
        dict(parent=str(parent), retirement=str(retirement), seal=seal, identity=spec),
    )
    return run.sha256(root / "queue.json")


def stage_full_replay(
    root: Path, parent: Path, registry_sha256: str, *, unlimited: bool = False
) -> str:
    """Replay all controls and TP levels with the verified identity calendar."""
    require(
        root.name.startswith("venue-funding-")
        and root.parent == parent.parent
        and root != parent
        and not (root / "study.json").exists(),
        "wrong replay destination",
    )
    digest = run.sha256(parent / "grid_backtest")
    if not unlimited:
        verified(root / "grid_backtest", digest)
    # Ranking and execution must use the same instrument policy, including
    # markets present only in the topology graph.
    producer = run.sha256(root / "grid_backtest")
    if not (root / "features_engine").exists():
        os.link(root / "grid_backtest", root / "features_engine")
    verified(root / "features_engine", producer)
    registry = run.read_json(verified(root / "registry.json", registry_sha256))
    study = run.read_json(parent / "study.json")
    data, rules, features = funding.inputs(parent)
    require(
        "asset_identity_v1" not in data
        and study == funding.manifest(parent, digest, (data, rules, features), capped=True)
        and prepare_rules(root, data) == rules,
        "incompatible predecessor or market rules",
    )
    spec: Row = dict(
        binary_sha256=digest,
        registry_sha256=registry_sha256,
        events_sha256=_digest(calendar(registry, data)),
        previous_study_sha256=run.sha256(parent / "study.json"),
    )
    if unlimited:
        spec.update(
            binary_sha256=producer,
            feature_binary_sha256=producer,
            measure_venue_funding_v1=True,
            parallel_packets_v1=True,
        )
    freeze(
        root / "queue.json",
        dict(
            parent=str(parent),
            identity=spec,
            tp_freshness_v1=funding.TP_POLICY,
        ),
    )
    return run.sha256(root / "queue.json")


def readiness(parent: Path, cfg: Row) -> str:
    status = run.read_json(parent / "status.json")
    require(
        status["study_sha256"] == cfg["identity"]["previous_study_sha256"], "changed predecessor"
    )
    if status["status"] != "COMPLETE":
        return "WAITING_FOR_FUNDING"
    capped = cfg.get("tp_freshness_v1") == funding.TP_POLICY
    require(
        status["audited"]
        == status["completed"]
        == status["total"]
        == (funding.TP_TOTAL if capped else funding.TOTAL),
        "incomplete predecessor",
    )
    pub = parent / "publication/status.json"
    if not pub.exists() or run.read_json(pub)["status"] != "PUBLISHED":
        return "WAITING_FOR_PUBLICATION"
    if capped:
        return "READY"
    cleanup = run.read_json(Path(cfg["retirement"]))
    require(cleanup["seal"] == cfg["seal"], "retirement job changed")
    if cleanup["status"] not in ("COMPLETE", "BLOCKED"):
        return "WAITING_FOR_RETIREMENT"
    return "READY"


def run_queue(root: Path, pin: str) -> None:
    cfg = run.read_json(verified(root / "queue.json", pin))
    parent = Path(cfg["parent"])
    capped = cfg.get("tp_freshness_v1") == funding.TP_POLICY
    total = funding.TP_TOTAL if capped else funding.TOTAL
    unlimited = cfg["identity"].get("measure_venue_funding_v1") is True
    if unlimited:
        require(capped and "reuse" not in cfg["identity"], "wrong unlimited replay mode")
        total = funding.MEASURE_TOTAL
    reused = 0 if capped else 16
    previous = ""

    def progress(phase: str, **kw: Any) -> None:
        print(time.ctime(), phase, kw, flush=True)
        run.write_json(
            root / "queue-status.json",
            dict(
                status=phase,
                updated=time.time(),
                queue_sha256=pin,
                replay=total - reused,
                reused=reused,
                **kw,
            ),
        )

    try:
        while True:
            phase = readiness(parent, cfg)
            if phase != previous:
                progress(phase)
                previous = phase
            if phase == "READY":
                break
            time.sleep(45)
        # The cleanup task shares this lock with its predecessor. Acquire it only
        # after both have reached a terminal state, then release before replay.
        with (parent / "run.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            require(readiness(parent, cfg) == "READY", "predecessor changed")
            spec = cfg["identity"]
            verified(parent / "study.json", spec["previous_study_sha256"])
            sha = run.read_json(parent / "status.json")["results_sha256"]
            result_file = verified(parent / "results.json", sha)
            replay = dict(spec, previous_results_sha256=sha)
            if not unlimited:
                freeze(
                    root / "opening-wallets.json",
                    opening_wallets(
                        json.loads(result_file.read_bytes()),
                        count=funding.TP_COUNT if capped else 72,
                    ),
                )
                replay["opening_wallets_sha256"] = run.sha256(root / "opening-wallets.json")
            freeze(root / "identity-replay.json", replay)
        progress("PREPARING_FEATURES")
        while True:
            try:
                prepare_features(root)
                break
            except BlockingIOError:
                time.sleep(15)
        progress("REPLAY_AND_PUBLISH")
        command = [sys.executable, "-u", "-m", "scripts.run_venue_funding", str(root)]
        if capped:
            command.append("--capped-tp")
        subprocess.run(command, check=True)
        state = run.read_json(root / "status.json")
        publication = run.read_json(root / "publication/status.json")
        require(
            state["status"] == "COMPLETE"
            and state["audited"] == total
            and publication["status"] == "PUBLISHED",
            "missing verified publication",
        )
        progress("PUBLISHED", edition=publication["edition"])
    except BaseException as error:
        progress("STOPPED", reason=repr(error))
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--stage", metavar=("PARENT", "PILOT", "RETIREMENT_STATUS"), nargs=3, type=Path
    )
    mode.add_argument("--run", metavar="QUEUE_SHA256")
    mode.add_argument("--stage-full", metavar=("PARENT", "REGISTRY_SHA256"), nargs=2)
    parser.add_argument(
        "--unlimited", action="store_true", help="measure venue demand after replay"
    )
    args = parser.parse_args()
    if args.unlimited and not args.stage_full:
        parser.error("--unlimited belongs to --stage-full")
    path = args.root.resolve()
    path.mkdir(exist_ok=True)
    with (path / "queue.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.stage:
            print(stage_queue(path, *(p.resolve() for p in args.stage)))
        elif args.stage_full:
            print(
                stage_full_replay(
                    path,
                    Path(args.stage_full[0]).resolve(),
                    args.stage_full[1],
                    unlimited=args.unlimited,
                )
            )
        else:
            run_queue(path, args.run)
