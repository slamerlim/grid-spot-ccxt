"""Resume exact portfolio comparisons and first-BUY experiments from immutable GRID tapes."""

from __future__ import annotations

import argparse
import fcntl
import multiprocessing as mp
import os
import signal
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.portfolio_funding_design import ORDINARY, PRIMARY, venue_spent
from scripts.portfolio_funding_model import design, next_packet
from scripts.portfolio_funding_results import Comparison
from scripts.portfolio_funding_tapes import write_books
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.risk_factorial_report import get_bin
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_portfolio_funding import paired_group, static_batches, status, tape_ref
from scripts.run_risk_factorial import freeze_controller, snapshot
from scripts.run_tp_exit_repricing import descriptor
from scripts.sell_days_design import bound
from scripts.tp_adaptive_panel import monthly, source_frames
from scripts.tp_minute_report import coverage

Row = dict[str, Any]


def check_control(root: Path) -> None:
    from scripts.portfolio_funding_model import posterior
    from scripts.portfolio_funding_validation import bias_and_walk, reference, trading_months

    st = run.read_json(root / "study.json")
    pub = run.read_json(bound(st["parent"]))
    prior = get_bin(pub["comparison"])["monthly"]["portfolio-1x1"]
    helper = root / "joint-peaks.so"
    cmp = Comparison(
        get_bin(st["catalog"])["books"],
        run.read_json(root / "control-tapes.json"),
        helper,
        st["edges"],
    )
    control = cmp.pair(PRIMARY, ORDINARY)
    for o in ORDERS:
        highs = control["orders"][o]["peaks"][-1]
        require(
            list(map(Fraction, highs)) == [Fraction(m["peak"]) for m in prior[o]],
            "control differs from the published monthly peaks",
        )
    checks = reference(cmp, control)
    require(checks == 384, "incomplete monthly controls")
    save_binary(
        root / "control-summary.bin",
        dict(
            control=control,
            posterior=posterior(cmp.books, control, st["seed"]),
            independent_checks=checks,
            chronological=bias_and_walk(cmp, {"control": control}, st["screened"]),
            months=trading_months(control, cmp.books),
        ),
    )
    replay.freeze(
        root / "baseline-check.json",
        dict(
            binary_sha256=run.sha256(helper),
            independent_peak_comparisons=checks,
            months=24,
            orders=list(ORDERS),
            verified=True,
        ),
    )


def seal(root: Path) -> None:
    target = root / "continuation"
    target.mkdir(exist_ok=True)
    if not (root / "baseline-check.json").exists() or not (root / "control-summary.bin").exists():
        check_control(root)
    checks = {
        k: descriptor(root / k)
        for k in (
            "ctest.log",
            "workspace-ctest.log",
            "funding-regression.log",
            "workspace-r3.log",
            "baseline-check.json",
            "study-checks.log",
            "study-lint.log",
            "study-types.log",
        )
    }
    for k in ("ctest.log", "workspace-ctest.log"):
        require("100% tests passed" in bound(checks[k]).read_text(), "native tests incomplete")
    for k in ("funding-regression.log", "workspace-r3.log", "study-checks.log"):
        report = bound(checks[k]).read_text()
        require(
            " passed" in report and " failed" not in report and "ERROR" not in report,
            "Python tests incomplete",
        )
    require(run.read_json(bound(checks["baseline-check.json"]))["verified"], "unverified control")
    require(
        "All checks passed" in bound(checks["study-lint.log"]).read_text()
        and "Success:" in bound(checks["study-types.log"]).read_text(),
        "coordinator checks failed",
    )
    native = root / "native"
    validation = target / "validation.json"
    joint = root / "joint-peaks.so"
    require(
        run.read_json(bound(checks["baseline-check.json"]))["binary_sha256"] == run.sha256(joint),
        "reference checked a different peak helper",
    )
    replay.freeze(
        validation,
        dict(
            checks=checks,
            binary=descriptor(root / "build/grid_backtest"),
            joint=descriptor(joint),
            native={
                str(p.relative_to(native)): run.sha256(p)
                for p in sorted(native.rglob("*"))
                if p.is_file()
            },
        ),
    )
    freeze_controller(Path(__file__).resolve().parents[1], target, validation)
    st = run.read_json(root / "study.json")
    arms = design(get_bin(st["catalog"])["books"])
    replay.freeze(
        target / "plan.json",
        dict(
            schema="grid-funded-portfolio-experiment-v1",
            study=descriptor(root / "study.json"),
            capture=descriptor(root / "capture-plan.json"),
            controlled_tapes=descriptor(root / "control-tapes.json"),
            control_summary=descriptor(root / "control-summary.bin"),
            primary=descriptor(root / "primary.json"),
            validation=descriptor(validation),
            arms=arms,
            runner_sha256=run.sha256(target / "runner.json"),
            thresholds=dict(global_spent="10", sum_venue_peaks="10"),
            expected_venue_months=150,
            months=24,
            ratio=[1, 1],
            folds=st["folds"],
            seed=st["seed"],
        ),
    )


def store(path: Path, value: Any) -> Row:
    path.parent.mkdir(parents=True, exist_ok=True)
    save_binary(path, value)
    return descriptor(path)


def guard(root: Path, st: Row, stop: Any) -> None:
    if stop.is_set():
        raise InterruptedError("stopped at a resumable boundary")
    run.check_resources(run.resource_observation(root, os.getpid()), st["limits"])


def await_capture(root: Path, receipt: Path, stop: Any) -> None:
    while not receipt.exists():
        p = root / "static-progress.json"
        if p.exists() and run.read_json(p)["status"] in ("PAUSED", "STOPPED"):
            raise RuntimeError(f"source capture requires attention: {p}")
        if stop.wait(30):
            raise InterruptedError("capture still queued")


def collect_static(
    root: Path, st: Row, cat: Row, cmp: Comparison, stop: Any
) -> tuple[list[Row], Row]:
    results: Row = {}
    packs = []
    total = len(cat["pairs"])
    pairs = {f"static-{i:05d}": p for i, p in enumerate(cat["pairs"])}
    batches = static_batches(dict(cat, priority=st["priority"]))
    for i, (_, keys) in enumerate(batches):
        receipt = root / "packets" / f"static-{i:02d}" / "receipt.json"
        status(
            root,
            "analysis",
            "WAITING_FOR_TAPES",
            packet=i + 1,
            total_packets=len(batches),
            compared=len(results),
            total=total,
        )
        await_capture(root, receipt, stop)
        guard(root, st, stop)
        rec = run.read_json(receipt)
        require(rec["ids"] == keys, "different static packet")
        manifest = run.read_json(bound(rec["manifest"]))
        require(
            manifest["parent"] == descriptor(root / "study.json")
            and manifest["binary"] == st["binary"],
            "unbound static input",
        )
        status(
            root,
            "analysis",
            "VERIFYING_EXECUTIONS",
            packet=i + 1,
            compared=len(results),
            total=total,
        )
        for o in ORDERS:
            verified(
                root / "runs" / f"static-{i:02d}" / "once60" / o / "verified.json", rec["groups"][o]
            )
            refs = write_books(
                root, rec["tapes"][o], o, {k: cmp.books[k] for k in keys}, st["edges"]
            )
            require(not (set(refs) & set(cmp.tapes[o])), "duplicate static book")
            cmp.tapes[o].update(refs)
        ready = [
            k
            for k, (a, b) in pairs.items()
            if k not in results and a in cmp.tapes["ohlc"] and b in cmp.tapes["ohlc"]
        ]
        for j in range(0, len(ready), 96):
            guard(root, st, stop)
            chunk = ready[j : j + 96]
            dst = root / "exact" / f"static-{i:02d}-{j // 96:03d}.bin"
            stamp = dst.with_suffix(".json")
            if stamp.exists():
                saved = run.read_json(stamp)
                require(
                    saved["packet"] == descriptor(receipt)
                    and saved["keys"] == chunk
                    and saved["study"] == descriptor(root / "study.json"),
                    "changed exact packet",
                )
                part = get_bin(saved["data"])
            else:
                part = {k: cmp.pair(*pairs[k]) for k in chunk}
                saved = replay.freeze(
                    stamp,
                    dict(
                        packet=descriptor(receipt),
                        study=descriptor(root / "study.json"),
                        keys=chunk,
                        data=store(dst, part),
                    ),
                )
            require(
                list(part) == chunk and all(v["books"] == pairs[k] for k, v in part.items()),
                "incomplete exact packet",
            )
            results.update(part)
            packs.append(saved["data"])
            for pos, priority in enumerate(st["priority"], 1):
                hit = next((k for k, v in part.items() if set(v["books"]) == set(priority)), None)
                if hit:
                    replay.freeze(
                        root / f"priority-{pos}.json",
                        dict(
                            status="VERIFIED_COMPARISON",
                            row=hit,
                            data=saved["data"],
                            books=priority,
                        ),
                    )
            status(root, "analysis", "COMPARING", packet=i + 1, compared=len(results), total=total)
    await_capture(root, root / "static-capture.json", stop)
    end = run.read_json(root / "static-capture.json")
    require(
        end["status"] == "VERIFIED"
        and end["parent"] == descriptor(root / "study.json")
        and end["packets"]
        == [
            descriptor(root / "packets" / f"static-{j:02d}" / "receipt.json")
            for j in range(len(batches))
        ]
        and set(results) == set(pairs)
        and all(set(cmp.tapes[o]) == set(cat["books"]) for o in ORDERS),
        "static capture or matrix incomplete",
    )
    replay.freeze(
        root / "static-index.json",
        dict(
            capture=descriptor(root / "static-capture.json"),
            count=len(results),
            packets=packs,
            books=store(root / "exact/book-tapes.bin", cmp.tapes),
        ),
    )
    return packs, results


def experiment(
    root: Path,
    st: Row,
    job: Row,
    cmp: Comparison,
    arms: Row,
    keys: list[str],
    index: int,
    cover: Row,
    stop: Any,
) -> tuple[Row, Row]:
    arm = f"peer-{index:02d}"
    folder = root / "packets" / arm
    folder.mkdir(parents=True, exist_ok=True)
    first = arms[keys[0]]
    mode = first["mode"]
    peer = mode != "ordinary"
    cadence, offset = first["cadence"], first["offset"]
    terms = []
    for k in keys:
        spec = arms[k]
        require(
            (spec["cadence"], spec["offset"], spec["mode"] != "ordinary")
            == (cadence, offset, peer),
            "incompatible replay schedules",
        )
        cfg = dict(cmp.books[spec["partner"]]["config"], id=k, record_portfolio_phases_v1=True)
        if peer:
            scope, replacement = spec["mode"].split("-")
            cfg["peer_first_buy_v1"] = dict(scope=scope, replacement=replacement)
        terms.append(cfg)
    primary = run.read_json(bound(job["primary"]))
    refs = {}
    for o in ORDERS:
        template = run.read_json(bound(st["references"][f"{cadence}/{o}"]))
        if peer:
            bound(primary[o])
            template["primary_book_v1"] = primary[o]
        if offset:
            template["selection_review_offset_minutes_v1"] = offset
        path = folder / (o + "-template.json")
        replay.freeze(path, template)
        refs[arm + "/" + o] = descriptor(path)
    manifest = folder / "study.json"
    replay.freeze(
        manifest,
        dict(
            parent=descriptor(root / "continuation/plan.json"),
            records=st["records"],
            binary=run.read_json(bound(job["validation"]))["binary"],
            configs={arm + "/once60": terms},
            references=refs,
        ),
    )
    receipt = folder / "receipt.json"
    if not receipt.exists():
        status(
            root,
            "analysis",
            "REPLAYING_PARTNERS",
            packet=index + 1,
            strategies=keys,
            progress={o: str(root / "runs" / arm / "once60" / o / "progress.json") for o in ORDERS},
        )
        groups = paired_group(root, arm, manifest, stop)
        new = {
            k: dict(config=cfg, minutes=cadence, monthly={}, venue_spent={}, evidence={})
            for k, cfg in zip(keys, terms, strict=True)
        }
        tapes = {}
        compact = {}
        for o in ORDERS:
            guard(root, st, stop)
            key = f"{arm}/once60/{o}"
            rec = run.read_json(verified(root / "runs" / key / "verified.json", groups[o]))
            tapes[o] = tape_ref(rec)
            found = set()
            for f in source_frames(root, key, groups[o]):
                k = f["id"]
                require(
                    k in new
                    and k not in found
                    and f.get("peer_first_buy_v1") == new[k]["config"].get("peer_first_buy_v1")
                    and f.get("selection_review_offset_minutes_v1", 0) == offset,
                    "wrong partner policy",
                )
                found.add(k)
                new[k]["monthly"][o] = monthly(f, cover, 24)
                new[k]["venue_spent"][o] = venue_spent(f, st["edges"])
                new[k]["evidence"][o] = dict(
                    group=key,
                    receipt_sha256=groups[o],
                    trade_hash=f["trade_hash"],
                    pairs=f["pair_fingerprint"],
                )
            require(found == set(keys), "incomplete partner replays")
            compact[o] = write_books(root, tapes[o], o, new, st["edges"])
        data = store(folder / "books.bin", dict(books=new, compact=compact))
        replay.freeze(
            receipt,
            dict(groups=groups, manifest=descriptor(manifest), ids=keys, tapes=tapes, data=data),
        )
    saved = run.read_json(receipt)
    require(
        saved["ids"] == keys and saved["manifest"] == descriptor(manifest),
        "resumed different partner packet",
    )
    for o in ORDERS:
        verified(root / "runs" / arm / "once60" / o / "verified.json", saved["groups"][o])
        bound(saved["tapes"][o])
    native = get_bin(saved["data"])
    cmp.books.update(native["books"])
    for o in ORDERS:
        cmp.tapes[o].update(native["compact"][o])
    return {k: cmp.pair(PRIMARY, k) for k in keys}, descriptor(receipt)


def execute(root: Path, stop: Any) -> None:
    job = run.read_json(root / "continuation/plan.json")
    require(snapshot(root / "continuation") == job["runner_sha256"], "different study controller")
    st = run.read_json(bound(job["study"]))
    bound(job["capture"])
    v = run.read_json(bound(job["validation"]))
    bound(v["binary"])
    helper = bound(v["joint"])
    for ref in v["checks"].values():
        bound(ref)
    cat = get_bin(st["catalog"])
    controls = run.read_json(bound(job["controlled_tapes"]))
    require(all(set(controls[o]) == {PRIMARY, ORDINARY} for o in ORDERS), "wrong controls")
    cmp = Comparison(cat["books"].copy(), controls, helper, st["edges"])
    require(
        cmp.pair(PRIMARY, ORDINARY) == get_bin(job["control_summary"])["control"],
        "the known two-book portfolio changed",
    )
    run.LIMITS, run._ACTIVE_JOB_ROOT = st["limits"], root
    static, all_rows = collect_static(root, st, cat, cmp, stop)
    arms = design(cat["books"])
    require(arms == job["arms"], "different partner matrix")
    done = {
        k: cmp.pair(PRIMARY, a["partner"]) for k, a in arms.items() if a["book"] == a["partner"]
    }
    cover = coverage(st["daily_coverage"])
    packets = []
    i = 0
    while set(done) != set(arms):
        guard(root, st, stop)
        decision = next_packet(arms, done, cmp.books, st["seed"] + i)
        require(set(decision["selected"]) <= arms.keys() - done.keys(), "repeated partner")
        folder = root / "packets" / f"peer-{i:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        replay.freeze(folder / "decision.json", decision)
        # The previous capture releases its job lock after publishing the final receipt.
        while True:
            lock = run.HeavyJobLock()
            try:
                lock.__enter__()
            except BlockingIOError:
                if stop.wait(10):
                    raise InterruptedError("waiting for native slot") from None
            else:
                break
        try:
            branch, receipt = experiment(
                root, st, job, cmp, arms, decision["selected"], i, cover, stop
            )
        finally:
            lock.__exit__(None, None, None)
        done.update(branch)
        packets.append(dict(decision=descriptor(folder / "decision.json"), receipt=receipt))
        i += 1
        status(
            root,
            "analysis",
            "PARTNER_PACKET_VERIFIED",
            partners_completed=len(done),
            partners_total=len(arms),
        )
    require(len(done) == 40 and len(all_rows) == st["eligible"] == 11317, "incomplete comparison")
    dyn = store(root / "exact/partner-results.bin", done)
    replay.freeze(
        root / "partner-index.json",
        dict(data=dyn, packets=packets, arm_count=len(done), trajectories=2 * len(done), reused=4),
    )
    all_rows.update(done)
    from scripts.portfolio_funding_validation import publish

    status(root, "analysis", "VALIDATING", portfolios=len(all_rows))
    guard(root, st, stop)
    publish(root, st, cmp, all_rows, static, dyn)
    status(
        root,
        "analysis",
        "VERIFIED",
        portfolios=len(all_rows),
        publication=descriptor(root / "publication.json"),
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=("seal", "run"))
    ap.add_argument("root", type=Path)
    args = ap.parse_args()
    root = args.root.resolve()
    if args.command == "seal":
        seal(root)
        return
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: stop.set())
    with (root / "continuation/owner.lock").open("a+b") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            execute(root, stop)
        except BaseException as exc:
            status(root, "analysis", "PAUSED" if stop.is_set() else "STOPPED", error=str(exc))
            raise


if __name__ == "__main__":
    main()
