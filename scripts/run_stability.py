"""Matched offline LIMIT replays. One shared source pass per window/order/BUY policy."""

from __future__ import annotations

import argparse
import signal
import tempfile
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from itertools import product
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_daily_balances import (
    Batch,
    ReplayMemory,
    _retain_attempt,
    replay_plan,
    run_packet,
)
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS, save_binary

Row = dict[str, Any]
ROOT = Path("/opt/grid-runs")
# Hash the original scientific inputs including all market rules and prices.
PARENTS = (
    (
        "grid-portfolio-tp-24m-ytUgfo7Z/runs/single-conditions/once60/ohlc/.000000-_55fh7cv/plan.json",
        "ce7adedbe4d592332dabab2b882ada098c2b74bb8a75003397bd791f73b501ef",
        "s10-t14-e10-g04+ps-k16-protected-fixed-venue-seats-d50-a30-cancel-ranktp0-ranked-r120",
    ),
    (
        "grid-seven-wallets-24m-20261214/runs/static-00/once60/ohlc/.000000-qzz1859r/plan.json",
        "fa4bdad0d751d6e5cde41a9a00edbc4004b5773ef3699b650449e9743c051571",
        "s04-t10-e06-g04+ps-k18-protected-fixed-venue-seats-d60-a30-cancel-ranktp1-ranked-r120-confirmed-at-departure",
    ),
    (
        "grid-weighted-leaders-24m-20261215/runs/packet-03/once60/ohlc/.000000-x7euv_u_/plan.json",
        "8865c29a2a33f234dd49efe0fcfa162a0624d5e8c87a9bc41353366bdfa2773b",
        "s12-t16-e06-g04+ps-k14-protected-fixed-venue-seats-d55-a30-cancel-ranktp1-ranked",
    ),
)
JOBS = list(product((24, 12), ORDERS, (False, True)))
READERS = 5
TP_POLICIES = ("fresh", "venue", "portfolio", "zero")
CYCLE_LEVELS = {"base": (3, 2), "venue2": (2, 2), "global3": (3, 3)}


def cycle_books(books: list[Row]) -> list[Row]:
    return [
        dict(
            book,
            id=book["id"]
            .replace("-confirmed-at-departure", "-out")
            .replace("-e06-g04+", f"-e{venue * 2:02d}-g{total * 2:02d}+")
            + f"-portfolio-{level}-{restart}",
            exchange_tp_pct=f"{venue}.0",
            global_tp_pct=f"{total}.0",
            tp_freshness_v1="portfolio",
            **({"global_minimum_restart_v1": True} if restart == "restart" else {}),
        )
        for level, (venue, total) in CYCLE_LEVELS.items()
        for restart in ("wait", "restart")
        for book in books
    ]


ADD_POLICIES = ("control", "young5", "day1", "both")


def addition_books(books: list[Row]) -> list[Row]:
    """Keep R6's control IDs and share a single C book across all four B arms."""
    b, c = [x for x in cycle_books(books) if x["id"].endswith("-venue2-restart")]
    variants = [b]
    for policy in ADD_POLICIES[1:]:
        tag = "y5" if policy == "young5" else policy
        cfg = dict(b, id=b["id"].removesuffix("-restart") + f"-{tag}-restart")
        if policy in ("day1", "both"):
            cfg["addition_age_v1"] = dict(days=1, resting_buy="cancel")
            cfg["id"] = cfg["id"].replace("-a30-", "-a1-")
        if policy in ("young5", "both"):
            cfg["young_five_buys_v1"] = True
        variants.append(cfg)
    return [*variants, c]


B_WIDTHS = (10, 12, 14, 16, 18, 20)


def width_books(books: list[Row]) -> list[Row]:
    """Only vary B's number of ranked assets. All portfolios share the control C."""
    b, c = [x for x in cycle_books(books) if x["id"].endswith("-venue2-restart")]
    base = b["portfolio_selection_v1"]
    require(base["top_k"] == 18 and "-k18-" in b["id"], "incorrect B control")
    return [
        dict(
            b,
            id=b["id"].replace("-k18-", f"-k{k}-"),
            portfolio_selection_v1=dict(base, top_k=k),
        )
        for k in B_WIDTHS
    ] + [c]


def ladder_design(second_k: int) -> list[tuple[int, int]]:
    require(
        type(second_k) is int and second_k in B_WIDTHS and second_k != 18,
        "unknown second K",
    )
    return list(product((18, second_k), (1, 2, 3)))


def ladder_books(books: list[Row], second_k: int) -> list[Row]:
    """The one-order arms are byte-identical to the matched width controls."""
    *base, c = width_books(books)
    ladder = []
    for k, depth in ladder_design(second_k):
        b = base[B_WIDTHS.index(k)]
        if depth != 1:
            b = dict(b, id=b["id"] + f"-q{depth}", resting_grid_buys_v1=depth)
        ladder.append(b)
    return [*ladder, c]


def inputs() -> tuple[Row, list[Row]]:
    baseline: Row = {}
    legs = []
    for path, sha, cid in PARENTS:
        plan = run.read_json(verified(ROOT / path, sha))
        (leg,) = [c for c in plan.pop("configurations") if c["id"] == cid]
        plan.pop("output_dir")
        if plan.pop("rank_review_120m_v1", False):
            require(plan["selection_review_minutes"] == 120, "reference cadence")
            leg["two_hour_review_v1"] = True
            plan["selection_review_minutes"] = 60
        if baseline:
            require(baseline == plan, "parent study settings differ")
        baseline = plan
        legs.append(leg)
    require(
        len(baseline["sources"]) == 5212
        and len({p["id"] for p in baseline["sources"]}) == 5212
        and len({p["venue"] for p in baseline["sources"]}) == 7
        and baseline["observed_bars_v1"]
        and baseline["review_pending_sell_once_after_hour_v1"]
        and baseline["reprice_sell_on_scope_tp_v1"],
        "changed market or execution assumptions",
    )
    return baseline, legs


def arm(leg: Row, seats: bool, delay: bool) -> Row:
    policy = leg["portfolio_selection_v1"].copy()
    cid = leg["id"]
    if not seats:
        require(policy.pop("one_per_venue") is True, "parent seat rule")
        cid = cid.replace("-venue-seats", "-global")
    if delay:
        cid += "-delay"
    return dict(leg, id=cid, portfolio_selection_v1=policy)


def neighbors(configs: list[Row], high: bool) -> None:
    """Each book changes exactly one setting relative to the matched skip control."""
    k, cap = (18, 3) if high else (14, 2)
    require(len(configs) == 6, "expected two matched sets of A/B/C")
    for i, c in enumerate(configs):
        policy = c["portfolio_selection_v1"]
        require(
            policy["top_k"] == (16, 18, 14)[i % 3]
            and policy.get("one_per_venue", False) is (i < 3)
            and c["id"].endswith("-v2-skip")
            and "max_additions_v1" not in c,
            "unexpected neighbor control",
        )
        if i % 3 == 0:
            policy["top_k"] = k
            c["id"] = c["id"].replace("-k16-", f"-k{k}-")
        else:
            c["max_additions_v1"] = cap
            c["id"] += f"-cap{cap}"


def make_inputs(
    binary: Path,
    root: Path,
    strict_grid: bool = False,
    vary: bool = False,
    freshness: bool = False,
    scopes: bool = False,
    cycles: bool = False,
    adds: bool = False,
    width: bool = False,
    ladder: int | None = None,
) -> dict[str, Row]:
    plan, legs = inputs()
    shared = adds or width or ladder is not None
    split = scopes or cycles or shared
    out = {}
    for n, order, delay in JOBS:
        if split and not delay:
            continue
        policy = None
        if strict_grid or vary or freshness or split:
            policy = "skip" if delay or vary or freshness else "wait"
        name = f"{n}-{order}-{policy or ('delay' if delay else 'normal')}"
        configs = [arm(leg, seats, delay and not policy) for seats in (True, False) for leg in legs]
        if policy:
            for config in configs:
                config["id"] += "-v2-" + policy
        if vary:
            neighbors(configs, delay)
            name = f"{n}-{order}-{'high' if delay else 'low'}"
        if freshness:
            name = f"{n}-{order}-{'zero' if delay else 'fresh'}"
        if scopes:
            name = f"{n}-{order}-scopes"
            # Each pair shares the same selection, calendar and settings. Its two
            # executions also provide both portfolio weights, without replays.
            configs = [
                dict(c, id=f"{c['id']}-{mode}", tp_freshness_v1=mode)
                for mode in TP_POLICIES
                for c in configs[1:3]
            ]
        if cycles:
            name = f"{n}-{order}-cycles"
            configs = cycle_books(configs[1:3])
        if adds:
            name = f"{n}-{order}-adds"
            configs = addition_books(configs[1:3])
        if width:
            name = f"{n}-{order}-width"
            configs = width_books(configs[1:3])
        if ladder is not None:
            name = f"{n}-{order}-ladder"
            configs = ladder_books(configs[1:3], ladder)
        start, end = WINDOWS["annual" if n == 12 else "continuous"]
        job = Batch(
            binary,
            dict(
                plan,
                start_ms=start,
                end_ms=end,
                delay_buy_1m_v1=bool(policy) or delay,
                **({"grid_buy_policy_v2": policy} if policy else {}),
                **({"stale_zero_tp_v1": True} if freshness and delay else {}),
                **({"shared_joint_right_v1": True} if shared else {}),
                joint_daily_v1=[[i, len(configs) - 1] for i in range(len(configs) - 1)]
                if shared
                else [[i, i + 1] for i in range(0, len(configs), 2)]
                if split
                else [[1, 2], [4, 5]],
                balance_statistics="daily",
                intraminute_order_v1=order.upper(),
                checkpoint_seconds=300,
                configurations=configs,
            ),
        )
        out[name] = replay_plan(job, root / name, min(8, len(configs)), 4 if split else READERS)
    return out


def status(root: Path, state: str, **fields: Any) -> None:
    run.write_json(root / "status.json", dict(status=state, updated=time.time(), **fields))


def replay(root: Path, binary: Path, plans: dict[str, Row], *, readers: int = READERS) -> None:
    stopped = threading.Event()
    memory = ReplayMemory()
    lock = threading.Lock()
    done: list[str] = []

    def packet(name: str) -> None:
        folder = root / name
        plan = plans[name]
        receipt = folder / "verified.json"
        if receipt.exists():
            outcome = run.read_json(receipt)
        else:
            if (folder / "execution-start.json").exists():
                plan = dict(plan, resume=_retain_attempt(binary, folder))
            outcome = run_packet(binary, plan, folder, memory, stopped)
        summary = outcome["summary"]
        window = "annual" if name.startswith("12-") else "continuous"
        actual = run.read_json(verified(folder / "plan.json", outcome["plan_sha256"]))
        require(
            actual == dict(plan, resume=actual["resume"], runtime_limits=actual["runtime_limits"])
            and summary["build_sha256"] == outcome["binary_sha256"] == run.sha256(binary)
            and summary["configuration_count"] == len(plan["configurations"])
            and summary["source_count"] == 5212
            and summary["audit"]["source_sha256_verified"]
            and not summary["duration_stopped"]
            and summary["status"] == "COMPLETE_DIAGNOSTIC"
            and summary["processed_records"] == EXPECTED[window]
            and summary["daily_balance_series_v1"]["workers"] == plan["threads"],
            "unverified execution",
        )
        verified(folder / "engine/summary.json", outcome["summary_sha256"])
        if not receipt.exists():
            run.write_json(receipt, outcome)
        with lock:
            done.append(name)
            status(root, "RUNNING", completed=sorted(done), packets=len(plans))

    with run.HeavyJobLock():
        previous = run._ACTIVE_JOB_ROOT
        run._ACTIVE_JOB_ROOT = root
        sigs = {
            s: signal.signal(s, lambda *_: stopped.set()) for s in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            status(root, "RUNNING", completed=[], packets=len(plans))
            with ThreadPoolExecutor(max_workers=readers) as pool:
                list(pool.map(packet, plans))
        finally:
            run._ACTIVE_JOB_ROOT = previous
            for sig, handler in sigs.items():
                signal.signal(sig, handler)


def _collect(folder: Path, months: int, order: str, delay: bool, policy: str | None) -> list[Row]:
    from scripts.stability_metrics import collect

    batch = collect(folder, months, order, delay, policy)
    variant = folder.name.rsplit("-", 1)[-1]
    if variant in ("fresh", "zero"):
        require(policy == "skip" and delay, "unexpected TP comparison policy")
        for r in batch:
            r.update(freshness=variant, id=f"{r['id']}-{variant}")
    if variant in ("low", "high"):
        require(policy == "skip" and delay, "unexpected neighbor policy")
        for r in batch:
            if r["family"] == "A":
                suffix = "k14" if variant == "low" else "k18"
            else:
                suffix = "cap2" if variant == "low" else "cap3"
            r.update(variant=variant, id=f"{r['id']}-{suffix}")
    return batch


def publish(root: Path, plans: dict[str, Row]) -> None:
    from scripts.stability_report import report
    from scripts.stability_validation import analyze

    output = Path(tempfile.mkdtemp(prefix=".analysis-", dir=root))
    rows: list[Row] = []
    scopes = all(k.endswith("-scopes") for k in plans)
    cycles = all(k.endswith("-cycles") for k in plans)
    adds = all(k.endswith("-adds") for k in plans)
    width = all(k.endswith(("-width", "-ladder")) for k in plans)
    jobs = [job for job in JOBS if job[2] or not (scopes or cycles or adds or width)]
    count = (
        3 * len(B_WIDTHS) + 1 if width else 13 if adds else 18 if cycles else 16 if scopes else 20
    )
    with ProcessPoolExecutor(max_workers=len(plans)) as pool:
        tasks = {}
        for name, (n, order, _) in zip(plans, jobs, strict=True):
            plan = plans[name]
            tasks[name] = pool.submit(
                _collect,
                root / name,
                n,
                order,
                plan["delay_buy_1m_v1"],
                plan.get("grid_buy_policy_v2"),
            )
        for name, task in tasks.items():
            status(root, "VERIFYING", current=name, verified_rows=len(rows))
            batch = task.result()
            require(len(batch) == count * 4 // len(plans), "missing trajectory")
            save_binary(output / (name + ".bin"), batch)
            rows.extend(batch)
    require(
        len(rows) == count * 4 and len({r["id"] for r in rows}) == count,
        "incomplete factorial study",
    )
    status(root, "AUDITING", verified_rows=len(rows))
    report(rows, output)
    analyze(rows, output)
    files = {f.name: run.sha256(f) for f in output.iterdir() if f.is_file()}
    run.write_json(
        output / "verified.json",
        dict(
            trajectories=len(rows),
            files=files,
            study=run.sha256(root / "study.json"),
            receipts={k: run.sha256(root / k / "verified.json") for k in plans},
            analysis={p.name: run.sha256(p) for p in Path(__file__).parent.glob("stability_*.py")},
        ),
    )
    output.rename(root / "verified")
    status(
        root,
        "COMPLETE",
        verified_rows=len(rows),
        receipt=run.sha256(root / "verified/verified.json"),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--strict-grid",
        action="store_true",
        help="compare wait and skip on fresh quotes",
    )
    mode.add_argument(
        "--neighbors",
        action="store_true",
        help="compare top sizes for A and addition caps for B/C",
    )
    mode.add_argument(
        "--tp-freshness",
        action="store_true",
        help="compare full quote coverage with zero stale value for TP signals",
    )
    mode.add_argument(
        "--tp-scopes",
        action="store_true",
        help="compare venue and portfolio quote policies separately",
    )
    mode.add_argument(
        "--tp-cycles",
        action="store_true",
        help="compare global cycle rearming at three TP settings",
    )
    mode.add_argument(
        "--tp-additions",
        action="store_true",
        help="compare five BUYs on young entries and a one-day BUY expiry",
    )
    mode.add_argument(
        "--tp-width",
        action="store_true",
        help="compare B top sizes with unchanged TP and one shared C",
    )
    mode.add_argument(
        "--tp-ladder",
        type=int,
        choices=[k for k in B_WIDTHS if k != 18],
        help="compare one, two and three funded lower BUYs at K=18 and a second tested K",
    )
    args = parser.parse_args()
    is_width = args.tp_width or args.tp_ladder is not None
    root = args.root.resolve()
    binary = args.binary.resolve(strict=True)
    plans = make_inputs(
        binary,
        root,
        args.strict_grid,
        args.neighbors,
        args.tp_freshness,
        args.tp_scopes,
        args.tp_cycles,
        args.tp_additions,
        args.tp_width,
        args.tp_ladder,
    )
    manifest = dict(
        schema="grid-stability-v1",
        parents=[list(p) for p in PARENTS],
        binary=run.sha256(binary),
        packets=list(plans),
        books=next(iter(plans.values()))["configurations"],
        windows={k: list(v) for k, v in WINDOWS.items()},
        assumption_based=True,
        threads=32,
        active_books=len(next(iter(plans.values()))["configurations"]),
        readers=4 if args.tp_scopes or args.tp_cycles or args.tp_additions or is_width else READERS,
        weights=[[1, 1], [1, 2]],
        joint_price_phases=True,
    )
    if (
        args.strict_grid
        or args.neighbors
        or args.tp_freshness
        or args.tp_scopes
        or args.tp_cycles
        or args.tp_additions
        or is_width
    ):
        manifest.update(
            schema="grid-stability-v2",
            grid_policies=["wait", "skip"],
            cooldown="per_pair_until_next_minute",
            skips_below_floor=False,
        )
    if args.neighbors:
        manifest.update(
            schema="grid-stability-v3",
            grid_policies=["skip"],
            variants={v: plans[f"24-ohlc-{v}"]["configurations"] for v in ("low", "high")},
        )
    if args.tp_freshness:
        manifest.update(
            schema="grid-stability-v4",
            grid_policies=["skip"],
            tp_quote_policy=["fresh", "zero"],
            stale_exit="wait_for_fresh_quote_then_post_limit",
        )
    if args.tp_scopes:
        manifest.update(
            schema="grid-stability-v5",
            grid_policies=["skip"],
            tp_quote_policy=list(TP_POLICIES),
            stale_exit="wait_for_fresh_quote_then_post_limit",
        )
    if args.tp_cycles:
        manifest.update(
            schema="grid-stability-v6",
            grid_policies=["skip"],
            tp_quote_policy=["portfolio"],
            levels={k: list(t) for k, t in CYCLE_LEVELS.items()},
            weights=[[1, 2]],
            stale_exit="wait_for_fresh_quote_then_post_limit",
            exit_cycles=["wait", "restart_on_global_review_if_minimum_raises_limit"],
        )
    if args.tp_additions or is_width:
        manifest.update(
            schema="grid-stability-v8" if args.tp_width else "grid-stability-v7",
            grid_policies=["skip"],
            tp_quote_policy=["portfolio"],
            levels={"venue2": [2, 2]},
            exit_cycles=["restart_on_global_review_if_minimum_raises_limit"],
            stale_exit="wait_for_fresh_quote_then_post_limit",
            shared_c=True,
            threads=sum(p["threads"] for p in plans.values()),
        )
    if args.tp_ladder is not None:
        manifest.update(
            schema="grid-stability-v9",
            b_top_k=[18, args.tp_ladder],
            resting_buys=[1, 2, 3],
            shared_c=True,
            cooldown="new_orders_only_until_next_minute",
        )
    if args.tp_width:
        manifest.update(b_top_k=list(B_WIDTHS), b_control=18)
    if args.tp_additions:
        manifest.update(
            b_policies=list(ADD_POLICIES),
            young_cap={"age_at_entry_days_lt": 30, "max_filled_buys": 5},
            day1={"cancel_additions_hours": 24},
        )
    if args.resume:
        require(
            run.read_json(root / "study.json") == manifest and not (root / "verified").exists(),
            "invalid recovery",
        )
    else:
        root.mkdir(parents=True)
        run.write_json(root / "study.json", manifest)
    try:
        replay(root, binary, plans)
        publish(root, plans)
    except Exception as exc:
        status(
            root,
            "INTERRUPTED" if isinstance(exc, InterruptedError) else "FAILED",
            error=str(exc),
            completed=[n for n in plans if (root / n / "verified.json").exists()],
        )
        raise


if __name__ == "__main__":
    main()
