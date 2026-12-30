"""Replay isolated fixed wallets or measure venue demand without a balance cap."""

from __future__ import annotations

import argparse
import fcntl
import json
import multiprocessing
import time
from collections.abc import Callable
from concurrent.futures import Future, ProcessPoolExecutor, as_completed
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.delist_storage_gate import STUDY_SHA
from scripts.funding_audit import SCHEMA, verify
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _digest, _window_records
from scripts.results_accounting import verified
from scripts.run_delist_study import BATCH_SHA, PARENT, PERIODS, freeze
from scripts.run_global_tp_release import EXPECTED, WINDOWS
from scripts.run_market_rules import PARENT as DELIST
from scripts.run_stability import replay
from scripts.stability_metrics import _scientific_hash
from scripts.token_units import _features
from scripts.venue_funding_inputs import (
    CACHE_SHA,
    LOOKBACK,
    VENUES,
    feature_plan,
    prepare_rules,
    roster,
)

Row = dict[str, Any]
CAPITAL = 10_000
MICRO = 1_000_000
# A non-binding probe only measures the preceding month's demand. Never include
# its funds, PnL, positions or outstanding orders in the evaluation period.
PROBE = "1000000000000"
POLICIES = {"demand": "По спросу", "equal": "Поровну"}
GROUPS = (
    ("observed-r30-1", "observed-r60-1", "original30-r60-4"),
    ("original30-r60-3",),
    ("original30-r60-2", "observed-r15-1"),
    ("original30-r60-1a", "original30-r60-1b", "complete-r15-1", "complete-r60-1"),
)
TOTAL = 72 * len(PERIODS) * len(POLICIES)
TP_POLICY = "last_known_capped"
TP_LEVELS = (3, 4, 5, 6, 7, 8)
TP_SUFFIX = "observed-r60-tp"
TP_GROUPS = (GROUPS[0], (TP_SUFFIX,), *GROUPS[1:])
TP_COUNT = 72 + 2 * len(TP_LEVELS)
TP_TOTAL = TP_COUNT * len(PERIODS) * len(POLICIES)
MEASURE_TOTAL = TP_COUNT * len(PERIODS)
UNLIMITED = "unlimited"
MEASURE_POLICY = "Без лимита баланса"
# Share an input pass only across identical clocks, feature caches and settings.
# Keep the original 1a/1b split. The pinned engine checks duplicate parameter
# sets within a packet without distinguishing hourly and two-hourly reviews.
PACKET_MERGES = {"observed-r60-1": TP_SUFFIX}


def allocate(need: dict[str, F], policy: str) -> dict[str, str]:
    """Split only indivisible micro-USDT, using the largest remainders."""
    require(
        policy in POLICIES and set(need) == set(VENUES) and min(need.values()) >= 0,
        "invalid allocation inputs",
    )
    total = sum(need.values(), F())
    base = F(1, len(VENUES))
    targets = {
        v: CAPITAL
        * MICRO
        * ((base + need[v] / total) / 2 if policy == "demand" and total else base)
        for v in VENUES
    }
    amounts = {v: int(q) for v, q in targets.items()}
    left = CAPITAL * MICRO - sum(amounts.values())
    for v in sorted(VENUES, key=lambda k: amounts[k] - targets[k])[:left]:
        amounts[v] += 1
    require(sum(amounts.values()) == CAPITAL * MICRO, "allocation does not balance")
    return {v: f"{n // MICRO}.{n % MICRO:06d}".rstrip("0").rstrip(".") for v, n in amounts.items()}


def estimates(a: Row, b: Row) -> dict[str, F]:
    """Same opening wallets for both simulated intraminute orders."""
    require(a.keys() == b.keys() == set(VENUES), "wrong calibration venues")
    return {v: max(F(a[v]), F(b[v])) for v in VENUES}


def inventory(*, capped: bool = False) -> dict[str, Row]:
    rows = run.read_json(verified(PARENT / "batches.json", BATCH_SHA))["batches"]
    index = {b["name"]: b for b in rows}
    seen: set[str] = set()
    for group in GROUPS:
        names = []
        for suffix in group:
            first = index["24-ohlc-" + suffix]
            names.extend(first["labels"])
            for period in PERIODS:
                b = index[period + "-" + suffix]
                window = "annual" if period.startswith("12-") else "continuous"
                s = b["settings"]
                require(
                    b["period"] == period
                    and b["labels"] == first["labels"]
                    and b["configurations"] == first["configurations"]
                    and (s["start_ms"], s["end_ms"]) == WINDOWS[window]
                    and s["intraminute_order_v1"].lower() == period[3:]
                    and s["single_daily_v1"]
                    and len(b["configurations"]) == len(b["labels"])
                    and all(
                        c["prepost_full_grid_v1"] and "delay_buy_1m_v1" not in c
                        for c in b["configurations"]
                    ),
                    "unmatched strategy or period",
                )
        require(10 <= len(names) <= 20 and len(set(names) - seen) == len(names), "series mismatch")
        seen.update(names)
    require(len(index) == len(rows) == 40 and len(seen) == 72, "incomplete strategy roster")
    if capped:
        for b in rows:
            for c in b["configurations"]:
                require(
                    c["tp_freshness_v1"] == "portfolio" and c["independent_minute_tp_cycles_v1"],
                    "unexpected baseline TP policy",
                )
                c["tp_freshness_v1"] = TP_POLICY
        for period in PERIODS:
            base = index[period + "-observed-r60-1"]
            controls = dict(zip(base["labels"], base["configurations"], strict=True))
            variants = {}
            for label in ("P12", "Q10"):
                c = controls[label]
                require(
                    [F(c[k]) for k in ("tp_pct", "exchange_tp_pct", "global_tp_pct")] == [8, 5, 2],
                    "unexpected P12/Q10 control",
                )
                for pct in TP_LEVELS:
                    variants[f"{label}-g{pct}"] = dict(
                        c, id=f"{c['id']}-g{pct}", global_tp_pct=f"{pct}.0"
                    )
            require(len(seen | variants.keys()) == TP_COUNT, "duplicate TP variant")
            name = period + "-" + TP_SUFFIX
            index[name] = dict(
                base, name=name, labels=list(variants), configurations=list(variants.values())
            )
    return index


def study_batches(study: Row) -> dict[str, Row]:
    index = inventory(capped=study.get("tp_freshness_v1") == TP_POLICY)
    if not study.get("parallel_packets_v1"):
        return index
    for period in PERIODS:
        for keep, extra in PACKET_MERGES.items():
            a = index[f"{period}-{keep}"]
            b = index.pop(f"{period}-{extra}")
            require(
                a["period"] == b["period"] == period
                and a["settings"] == b["settings"]
                and a["cache"] == b["cache"]
                and len(a["labels"]) + len(b["labels"]) <= 16,
                "incompatible funding packets",
            )
            for key in ("labels", "configurations"):
                a[key] = a[key] + b[key]
    return index


def inputs(root: Path) -> tuple[Row, Row, Row]:
    if (root / "identity-replay.json").exists() or (root / "registry.json").exists():
        # The previous worker can load the publisher late in its lifetime.
        # Its original input module predates the optional identity registry.
        from scripts.venue_funding_inputs import study_roster

        data = study_roster(root)
    else:
        data = roster()
    rules = prepare_rules(root, data)
    features = {}
    for cache in CACHE_SHA:
        d = root / "features" / cache
        spec = feature_plan(root, cache, data)
        require(run.read_json(d / "plan.json") == spec, "wrong ranking history")
        features[cache] = _features(
            dict(spec, sources=data["sources"]), d / "plan.json", d / "receipt.json"
        )
    return data, rules, features


def plan_for(root: Path, src: tuple[Row, Row, Row], b: Row, kind: str, wallets: Row) -> Row:
    data, rules, features = src
    cfg = b["configurations"]
    prior = kind == "prior"
    require(prior or kind in POLICIES or kind == UNLIMITED, "unknown funding policy")
    name = b["name"] + "-" + kind
    s = b["settings"]
    start = s["start_ms"]
    terms = (
        "prior-calendar.json" if prior and start == WINDOWS["continuous"][0] else "calendar.json"
    )
    workers = 8
    if kind == UNLIMITED:
        require(not wallets and not any("venue_funding_v1" in c for c in cfg), "unexpected wallet")
        configs = [dict(c, measure_venue_funding_v1=True) for c in cfg]
        # Each suffix has two orders. A final unpaired suffix has 16 cores per order.
        if any(len(g) % 2 and b["name"] == b["period"] + "-" + g[-1] for g in TP_GROUPS):
            workers = 16
    else:
        configs = [
            dict(
                c,
                venue_funding_v1=(dict.fromkeys(VENUES, PROBE) if prior else wallets[label][kind]),
            )
            for c, label in zip(cfg, b["labels"], strict=True)
        ]
    limits = run.read_json(verified(DELIST / "study.json", STUDY_SHA))["limits"]
    return dict(
        s,
        **data,
        schema="grid-research-sweep-plan-v2",
        start_ms=start - LOOKBACK if prior else start,
        end_ms=start if prior else s["end_ms"],
        configurations=configs,
        market_rules_v1=rules[terms],
        selection_features=features[b["cache"]],
        threads=min(workers, len(cfg)),
        audit_threads=5,
        scheduler="dynamic",
        checkpoint_seconds=180,
        resume=False,
        output_dir=str(root / ("calibration" if prior else "runs") / name / "engine"),
        runtime_limits=dict(limits, rss_bytes=(12 if b["cache"] == "original30" else 19) * 2**30),
    )


def receipt(folder: Path, plan: Row, binary_sha: str, records: int) -> tuple[Row, dict[str, str]]:
    from scripts.mr_xt import source_count

    result = run.read_json(folder / "verified.json")
    actual = run.read_json(verified(folder / "plan.json", result["plan_sha256"]))
    m = run.read_json(verified(folder / "engine/summary.json", result["summary_sha256"]))
    require(
        actual == dict(plan, resume=actual["resume"], runtime_limits=actual["runtime_limits"])
        and m == result["summary"]
        and m["plan_sha256"] == _scientific_hash(plan)
        and binary_sha == m["build_sha256"] == result["binary_sha256"]
        and result["exit_code"] == 0
        and not result["cancelled"]
        and not result["resource_error"]
        and m["status"] == "COMPLETE_DIAGNOSTIC"
        and not m["duration_stopped"]
        and m["audit"]["source_sha256_verified"]
        and m["source_count"] == source_count(plan)
        and m["venue_order"] == list(VENUES)
        and m["processed_records"] == records
        and m["configuration_count"] == len(plan["configurations"])
        and m["delistings_v1"]["sha256"] == _digest(plan["delistings_v1"])
        and m["market_rules_v1"]["policy"] == "B1"
        and m["market_rules_v1"]["sha256"] == plan["market_rules_v1"]["sha256"]
        and m["last_ms"] == plan["end_ms"] - 57000,
        f"mismatched simulation {folder.name}",
    )
    hashes = {
        m[k]["file"]: m[k]["sha256"] for k in ("portfolio_phases_v1", "binary_configurations")
    }
    require(set(hashes) == set(storage.FINANCIAL), "missing financial files")
    if any(c.get("tp_freshness_v1") == TP_POLICY for c in plan["configurations"]):
        from scripts.leader_execution_audit import check_execution_settings

        with storage.packet_files(folder, series=False) as packet:
            frames = engine_results(packet / "engine", m)
            for cfg, frame in zip(plan["configurations"], frames, strict=True):
                check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    return m, hashes


def prior_needs(folder: Path, plan: Row, binary_sha: str, records: int) -> Row:
    m, hashes = receipt(folder, plan, binary_sha, records)
    with storage.packet_files(folder, series=False) as packet:
        by_id = {}
        for c in engine_results(packet / "engine", m):
            info = c["venue_funding_v1"]
            require(
                set(info) == set(VENUES)
                and c["id"] not in by_id
                and all(
                    F(q["initial"]) == F(PROBE)
                    and q["refusals"] == 0
                    and 0 <= F(q["minimum_free"]) <= F(PROBE)
                    for q in info.values()
                ),
                "binding or invalid calibration budget",
            )
            by_id[c["id"]] = {v: str(F(PROBE) - F(q["minimum_free"])) for v, q in info.items()}
    require(set(by_id) == {c["id"] for c in plan["configurations"]}, "incomplete calibration")
    storage.pack_packet(folder, hashes)
    return by_id


def allocation_table(b: Row, past: Row) -> Row:
    result = {}
    for c, label in zip(b["configurations"], b["labels"], strict=True):
        prior = {o: past[o][c["id"]] for o in ("ohlc", "olhc")}
        demand = estimates(prior["ohlc"], prior["olhc"])
        result[label] = dict(
            config_id=c["id"], prior=prior, **{k: allocate(demand, k) for k in POLICIES}
        )
    return result


def evaluate(folder: Path, plan: Row, b: Row, kind: str, digest: str) -> list[Row]:
    window = "annual" if b["period"].startswith("12-") else "continuous"
    _, hashes = receipt(folder, plan, digest, EXPECTED[window])
    measured = kind == UNLIMITED
    rows = verify(folder, measured=measured)
    for row, label, c in zip(rows, b["labels"], plan["configurations"], strict=True):
        require(
            row["config_id"] == c["id"]
            and (
                c.get("measure_venue_funding_v1") is True
                if measured
                else row["funding"] == c["venue_funding_v1"]
                and F(row["initial_capital"]) == CAPITAL
            )
            and row["order"].lower() == b["period"][3:]
            and row["months"] == int(b["period"][:2])
            and row["series_sha256"] == hashes["series.bin"],
            "wrong funded result",
        )
        row.update(
            packet=folder.name,
            period=b["period"],
            label=label,
            policy="B1",
            funding_policy=MEASURE_POLICY if measured else POLICIES[kind],
        )
    storage.pack_packet(folder, hashes)
    return rows


def manifest(root: Path, digest: str, src: tuple[Row, Row, Row], *, capped: bool = False) -> Row:
    parent = run.read_json(verified(DELIST / "study.json", STUDY_SHA))
    study: Row = dict(
        schema=SCHEMA,
        capital=CAPITAL,
        comparisons=TOTAL,
        policies=POLICIES,
        groups=[list(x) for x in GROUPS],
        periods=list(PERIODS),
        binary_sha256=digest,
        features_sha256=_digest(src[2]),
        feature_build=run.read_json(root / "feature-build.json"),
        rules_sha256={k: v["sha256"] for k, v in src[1].items()},
        policy="B1",
        calibration_days=30,
        order_policy="max_per_venue",
        demand_share="1/2",
        gate59_sha256=parent["gate59_sha256"],
        parent_sha256=STUDY_SHA,
        identity_sha256=run.sha256(PARENT / "identity.json"),
        batches_sha256=BATCH_SHA,
        delisting_mode="block_all",
        limits=parent["limits"],
    )
    if capped:
        study.update(
            comparisons=TP_TOTAL,
            groups=[list(g) for g in TP_GROUPS],
            tp_freshness_v1=TP_POLICY,
            extra_global_tp=list(TP_LEVELS),
        )
    if "asset_identity_v1" in src[0]:
        identity = run.read_json(root / "identity-replay.json")
        producer = digest
        if identity.get("measure_venue_funding_v1") is True:
            require(capped and "opening_wallets_sha256" not in identity, "unexpected wallet input")
            producer = identity["feature_binary_sha256"]
            study.update(
                capital=None,
                comparisons=MEASURE_TOTAL,
                policies={UNLIMITED: MEASURE_POLICY},
                calibration_days=0,
                order_policy="per_order",
                demand_share=None,
                measure_venue_funding_v1=True,
            )
            if identity.get("parallel_packets_v1") is True:
                groups = [[s for s in g if s not in PACKET_MERGES.values()] for g in TP_GROUPS]
                study.update(parallel_packets_v1=True, groups=[g for g in groups if g])
        require(
            identity["binary_sha256"] == digest
            and producer == study["feature_build"]["sha256"]
            and (not capped or "reuse" not in identity)
            and identity["events_sha256"] == _digest(src[0]["asset_identity_v1"]),
            "changed identity build or calendar",
        )
        study["asset_identity_v1"] = identity
    return study


def evaluation_batch(b: Row, study: Row) -> Row:
    """Only the original identity study reused the two pilot strategies."""
    if "asset_identity_v1" not in study or study.get("tp_freshness_v1") == TP_POLICY:
        return b
    from scripts.run_asset_identity import LABELS

    keep = [i for i, label in enumerate(b["labels"]) if label not in LABELS]
    require(bool(keep), "empty evaluation batch")
    return dict(
        b,
        labels=[b["labels"][i] for i in keep],
        configurations=[b["configurations"][i] for i in keep],
    )


def complete_identity_rows(
    root: Path,
    study: Row,
    src: tuple[Row, Row, Row],
    rows: list[Row],
    *,
    writing: bool,
) -> dict[str, dict[str, str]]:
    """Bind any historical pilot packets and annotate changed initial balances."""
    if "asset_identity_v1" not in study:
        return {}
    from scripts.funding_identity_reuse import reuse_rows
    from scripts.queue_identity_funding import wallet_changes

    spec = study["asset_identity_v1"]
    capped = study.get("tp_freshness_v1") == TP_POLICY
    if study.get("measure_venue_funding_v1"):
        require(
            capped
            and spec.get("measure_venue_funding_v1")
            and "reuse" not in spec
            and len(rows) == MEASURE_TOTAL
            and len({(r["label"], r["period"]) for r in rows}) == MEASURE_TOTAL
            and all(
                r["funding_policy"] == MEASURE_POLICY
                and "funding" not in r
                and "initial_capital" not in r
                and "previous_funding" not in r
                and set(r["required_by_venue"]) == set(VENUES)
                and min(map(F, r["required_by_venue"].values())) >= 0
                and sum(map(F, r["required_by_venue"].values())) == F(r["required_capital"]) > 0
                for r in rows
            ),
            "wrong unlimited replay coverage",
        )
        return {}
    if capped:
        require("reuse" not in spec and len(rows) == TP_TOTAL, "wrong full replay coverage")
        packets = {}
    else:
        wallets = {
            n: run.read_json(root / "allocations" / f"{n}-observed-r60-1.json") for n in (12, 24)
        }
        extra, packets = reuse_rows(root, spec["reuse"], src, study["binary_sha256"], wallets)
        require(
            len(rows) == 560 and len(extra) == 16 and len(packets) == 4, "wrong replay coverage"
        )
        rows.extend(extra)
    old = run.read_json(verified(root / "opening-wallets.json", spec["opening_wallets_sha256"]))
    changes = wallet_changes(old, rows, count=TP_COUNT if capped else 72)
    path = root / "wallet-changes.json"
    if writing:
        freeze(path, changes)
    else:
        require(run.read_json(path) == changes, "changed funding differences")
    return packets


def launch(
    base: Path, binary: Path, plans: Row, counts: dict[tuple[int, int], int] | None = None
) -> None:
    while True:
        try:
            replay(base, binary, plans, readers=4, calibration_records=counts)
            return
        except BlockingIOError:
            print("Waiting for the shared research lock", flush=True)
            time.sleep(15)


def summary(rows: list[Row]) -> Row:
    measured = bool(rows) and rows[0]["funding_policy"] == MEASURE_POLICY
    paired: dict[str, Row] = {}
    for r in rows:
        require((r["funding_policy"] == MEASURE_POLICY) == measured, "mixed funding policies")
        k = r["label"] + " / " + r["funding_policy"]
        paired.setdefault(k, {})[r["period"]] = r
    result = []
    for k, cases in sorted(paired.items()):
        if set(cases) != set(PERIODS):
            continue
        capital = {
            p: F(r["required_capital"]) if measured else F(CAPITAL) for p, r in cases.items()
        }
        rp = {p: F(r["rp"]) * 100 / r["months"] / capital[p] for p, r in cases.items()}
        result.append(
            dict(
                strategy=k,
                monthly_rp_pct={p: float(q) for p, q in rp.items()},
                worst_pct=float(min(rp.values())),
                both_24m_pct=float(min(rp[p] for p in PERIODS if p.startswith("24"))),
                worst_dd_pct=float(
                    max(F(r["max_drawdown"]) / capital[p] for p, r in cases.items()) * 100
                ),
                max_hold_days=float(max(F(r["holding_days"]) for r in cases.values())),
                hits_all_four=min(rp.values()) >= 10,
                full_coverage=all(
                    v["available_months"] == v["active_months"]
                    for r in cases.values()
                    for v in r["venues"].values()
                ),
            )
        )
    return dict(
        denominator="required_capital" if measured else CAPITAL,
        verified_cases=len(rows),
        ranking=sorted(result, key=lambda x: -x["worst_pct"]),
    )


def parallel_replay(
    root: Path,
    binary: Path,
    study: Row,
    idx: dict[str, Row],
    src: tuple[Row, Row, Row],
    results: list[Row],
    progress: Callable[..., None],
) -> None:
    """Use one reader queue and audit completed packets while other engines run."""
    require(
        study.get("measure_venue_funding_v1") and study["policies"] == {UNLIMITED: MEASURE_POLICY},
        "parallel replay requires measured funding",
    )
    jobs = {}
    for group in study["groups"]:
        for months in (24, 12):
            for suffix in group:
                for order in ("ohlc", "olhc"):
                    key = f"{months}-{order}-{suffix}"
                    jobs[f"{key}-{UNLIMITED}"] = idx[key]
    require(
        len(jobs) == len(idx)
        and sum(len(b["labels"]) for b in jobs.values()) == study["comparisons"],
        "incomplete parallel study",
    )
    # Keep the deterministic publication order in jobs. Start longer histories first.
    plans = {
        name: plan_for(root, src, jobs[name], UNLIMITED, {})
        for name in sorted(jobs, key=lambda k: not k.startswith("24-"))
    }
    audits: dict[Future[list[Row]], str] = {}
    checked: dict[str, list[Row]] = {}

    def collect(future: Future[list[Row]]) -> None:
        name = audits.pop(future)
        rows = future.result()
        freeze(root / "checks" / (name + ".json"), dict(rows=rows))
        checked[name] = rows
        results[:] = [row for k in jobs if k in checked for row in checked[k]]
        run.write_json(root / "results.json", results)
        run.write_json(root / "comparison.json", summary(results))
        progress(
            "RUNNING" if len(checked) + len(audits) < len(jobs) else "AUDITING",
            verified_packets=len(checked),
            packets=len(jobs),
            auditing=list(audits.values()),
        )

    # Never fork a threaded reader or share the engines' checkpoint handles.
    with ProcessPoolExecutor(
        max_workers=2, mp_context=multiprocessing.get_context("spawn")
    ) as pool:

        def dispatch(name: str) -> None:
            audits[
                pool.submit(
                    evaluate,
                    root / "runs" / name,
                    plans[name],
                    jobs[name],
                    UNLIMITED,
                    study["binary_sha256"],
                )
            ] = name
            for ready in list(audits):
                if ready.done():
                    collect(ready)

        progress("RUNNING", verified_packets=0, packets=len(jobs))
        replay(root / "runs", binary, plans, readers=5, engine_threads=32, on_verified=dispatch)
        for ready in as_completed(list(audits)):
            collect(ready)


def execute(root: Path, binary: Path, *, capped: bool = False) -> None:
    for name in ("runs", "calibration", "checks", "rank-checks", "allocations"):
        (root / name).mkdir(exist_ok=True)
    src = inputs(root)
    digest = run.sha256(binary)
    study = manifest(root, digest, src, capped=capped)
    idx = study_batches(study)
    freeze(root / "study.json", study)
    freeze(
        root / "gate59.json",
        run.read_json(verified(DELIST / "gate59.json", study["gate59_sha256"])),
    )
    results: list[Row] = []
    path = root / "status.json"
    started = run.read_json(path)["started"] if path.is_file() else time.time()
    series = 0

    def progress(phase: str, **kw: Any) -> None:
        run.write_json(
            path,
            dict(
                status=phase,
                started=started,
                updated=time.time(),
                total=study["comparisons"],
                series=series,
                completed=len(results),
                audited=len(results),
                study_sha256=run.sha256(root / "study.json"),
                **kw,
            ),
        )
        print(time.ctime(), phase, series, len(results), kw.get("error", ""), flush=True)

    try:
        progress("PREPARING")
        measured = study.get("measure_venue_funding_v1", False)
        counts = {}
        if not measured:
            counts = {
                (start - LOOKBACK, start): _window_records(
                    src[0]["sources"], (start - LOOKBACK, start)
                )
                for start, _ in WINDOWS.values()
            }
            freeze(root / "windows.json", {str(t): n for (_, t), n in counts.items()})
        groups = study["groups"]
        if study.get("parallel_packets_v1"):
            parallel_replay(root, binary, study, idx, src, results, progress)
            groups = []
        for number, group in enumerate(groups, 1):
            series = number
            # Never mix the prior month's orders or cash with the evaluated windows.
            # Process the two-year window first, including both paths before sizing.
            for months in (24, 12):
                prior = {}
                if not measured:
                    for suffix in group:
                        for o in ("ohlc", "olhc"):
                            b = idx[f"{months}-{o}-{suffix}"]
                            prior[b["name"] + "-prior"] = plan_for(root, src, b, "prior", {})
                    progress("CALIBRATING", active=list(prior), months=months)
                    launch(root / "calibration", binary, prior, counts)
                plans = {}
                jobs = {}
                for suffix in group:
                    wallets = {}
                    if not measured:
                        history = {}
                        for o in ("ohlc", "olhc"):
                            name = f"{months}-{o}-{suffix}-prior"
                            plan = prior[name]
                            history[o] = prior_needs(
                                root / "calibration" / name,
                                plan,
                                digest,
                                counts[plan["start_ms"], plan["end_ms"]],
                            )
                        wallets = allocation_table(idx[f"{months}-ohlc-{suffix}"], history)
                        freeze(root / "allocations" / f"{months}-{suffix}.json", wallets)
                    for kind in study["policies"]:
                        for o in ("ohlc", "olhc"):
                            b = evaluation_batch(idx[f"{months}-{o}-{suffix}"], study)
                            name = b["name"] + "-" + kind
                            plans[name] = plan_for(root, src, b, kind, wallets)
                            jobs[name] = (b, kind)
                # Commit verified packet rows incrementally. No partial gallery.
                for offset in range(0, len(plans), 4):
                    chunk = {k: plans[k] for k in list(plans)[offset : offset + 4]}
                    progress("RUNNING", active=list(chunk), months=months)
                    launch(root / "runs", binary, chunk)
                    progress("AUDITING", active=list(chunk), months=months)
                    with ProcessPoolExecutor(max_workers=min(len(chunk), 4)) as pool:
                        checks = {
                            k: pool.submit(evaluate, root / "runs" / k, plan, *jobs[k], digest)
                            for k, plan in chunk.items()
                        }
                        for name, future in checks.items():
                            rows = future.result()
                            freeze(root / "checks" / (name + ".json"), dict(rows=rows))
                            results.extend(rows)
                            run.write_json(root / "results.json", results)
                            run.write_json(root / "comparison.json", summary(results))
                            progress("AUDITING", active=list(chunk), months=months)
        if "asset_identity_v1" in study:
            progress(
                "VERIFYING_DEMAND"
                if measured
                else "COMPARING_WALLETS"
                if capped
                else "VERIFYING_REUSE"
            )
            complete_identity_rows(root, study, src, results, writing=True)
            run.write_json(root / "results.json", results)
            run.write_json(root / "comparison.json", summary(results))
        require(
            len(results) == study["comparisons"]
            and len(summary(results)["ranking"]) * len(PERIODS) == study["comparisons"],
            "incomplete results",
        )
        progress("COMPLETE", results_sha256=run.sha256(root / "results.json"))
    except BaseException as e:
        progress("STOPPED", error=repr(e))
        raise


def publication_packets(root: Path) -> dict[str, dict[str, str]]:
    state = run.read_json(root / "status.json")
    study = run.read_json(verified(root / "study.json", state["study_sha256"]))
    digest = study["binary_sha256"]
    capped = study.get("tp_freshness_v1") == TP_POLICY
    src = inputs(root)
    require(
        state["status"] == "COMPLETE"
        and state["audited"] == state["completed"] == state["total"] == study["comparisons"]
        and study == manifest(root, digest, src, capped=capped),
        "invalid funding study",
    )
    results = json.loads(verified(root / "results.json", state["results_sha256"]).read_bytes())
    idx = study_batches(study)
    measured = study.get("measure_venue_funding_v1", False)
    windows = {} if measured else run.read_json(root / "windows.json")
    packets = {}
    checked = []
    for group in study["groups"]:
        for n in (24, 12):
            for suffix in group:
                w = {}
                if not measured:
                    past = {}
                    for o in ("ohlc", "olhc"):
                        b = idx[f"{n}-{o}-{suffix}"]
                        plan = plan_for(root, src, b, "prior", {})
                        past[o] = prior_needs(
                            root / "calibration" / (b["name"] + "-prior"),
                            plan,
                            digest,
                            windows[str(plan["end_ms"])],
                        )
                    w = allocation_table(idx[f"{n}-ohlc-{suffix}"], past)
                    require(
                        run.read_json(root / "allocations" / f"{n}-{suffix}.json") == w,
                        "changed funding",
                    )
                for kind in study["policies"]:
                    for o in ("ohlc", "olhc"):
                        b = evaluation_batch(idx[f"{n}-{o}-{suffix}"], study)
                        name = b["name"] + "-" + kind
                        plan = plan_for(root, src, b, kind, w)
                        _, hashes = receipt(
                            root / "runs" / name,
                            plan,
                            digest,
                            EXPECTED["annual" if n == 12 else "continuous"],
                        )
                        packets[name] = hashes
                        rows = run.read_json(root / "checks" / (name + ".json"))["rows"]
                        for x, label, c in zip(
                            rows, b["labels"], plan["configurations"], strict=True
                        ):
                            require(
                                x["label"] == label
                                and x["config_id"] == c["id"]
                                and x["period"] == b["period"]
                                and x["packet"] == name
                                and x["funding_policy"] == study["policies"][kind]
                                and (measured or x["funding"] == w[label][kind])
                                and x["series_sha256"] == hashes["series.bin"]
                                and x["build_sha256"] == digest,
                                "changed audited results",
                            )
                        checked.extend(rows)
    reused = complete_identity_rows(root, study, src, checked, writing=False)
    require(not packets.keys() & reused.keys(), "duplicate packet path")
    packets.update(reused)
    require(
        results == checked and len(results) == study["comparisons"], "funding study roster mismatch"
    )
    return packets


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--capped-tp", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    require(
        root.parent == DELIST.parent and root.name.startswith("venue-funding-"),
        "invalid study root",
    )
    with (root / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = root / "status.json"
        if not state.is_file() or run.read_json(state)["status"] != "COMPLETE":
            execute(root, root / "grid_backtest", capped=args.capped_tp)
        packets = publication_packets(root)
        for name, hashes in packets.items():
            storage.check_packet(root / "runs" / name, hashes)
        for name, hashes in packets.items():
            storage.remove_checkpoints(root / "runs" / name, hashes)
        from scripts.auto_publish_gallery import publish_completed

        publish_completed(root)


if __name__ == "__main__":
    main()
