"""Matched offline P12/Q10 control and dated-identity replays, using one engine."""

from __future__ import annotations

import argparse
import fcntl
import time
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts import run_venue_funding as funding
from scripts.asset_identity import calendar
from scripts.asset_identity_metrics import daily_metrics
from scripts.funding_audit import verify
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest, _window_records
from scripts.results_accounting import verified
from scripts.run_delist_study import PERIODS, freeze
from scripts.run_global_tp_release import EXPECTED, WINDOWS
from scripts.token_units import _features
from scripts.venue_funding_inputs import LOOKBACK, feature_plan

Row = dict[str, Any]
LABELS = ("P12", "Q10")
ARMS = ("ticker", "project")
ORDERS = ("ohlc", "olhc")


def batch(index: Row, period: str, arm: str) -> Row:
    b = index[period + "-observed-r60-1"]
    configs = dict(zip(b["labels"], b["configurations"], strict=True))
    return dict(
        b,
        name=period + "-" + arm,
        labels=list(LABELS),
        configurations=[configs[label] for label in LABELS],
    )


def prepared(root: Path, base: Path) -> dict[str, tuple[Row, Row, Row]]:
    parent = run.read_json(base / "study.json")
    source = funding.inputs(base)
    require(
        parent == funding.manifest(base, run.sha256(base / "grid_backtest"), source),
        "unmatched funding inputs",
    )
    data, rules, features = source
    for name in rules:
        freeze(root / name, run.read_json(verified(base / name, rules[name]["sha256"])))
        verified(root / name, rules[name]["sha256"])
    producer = run.read_json(root / "feature-build.json")
    binary_sha = run.sha256(root / "grid_backtest")
    require(producer["sha256"] == binary_sha, "different feature and replay builds")
    evidence = verified(root / "registry.json", producer["registry_sha256"])
    events = calendar(run.read_json(evidence), data)
    updated = dict(data, asset_identity_v1=events)
    d = root / "features/observed"
    spec = feature_plan(root, "observed", updated)
    require(run.read_json(d / "plan.json") == spec, "different ranking template")
    current = _features(dict(spec, sources=data["sources"]), d / "plan.json", d / "receipt.json")
    freeze(
        root / "study.json",
        dict(
            schema="grid-identity-ab-v1",
            labels=list(LABELS),
            periods=list(PERIODS),
            policies=funding.POLICIES,
            arms=list(ARMS),
            parent_sha256=run.sha256(base / "study.json"),
            registry_sha256=producer["registry_sha256"],
            binary_sha256=binary_sha,
            features_sha256=[_digest(features["observed"]), _digest(current)],
            rules_sha256=parent["rules_sha256"],
            capital=funding.CAPITAL,
        ),
    )
    return {"ticker": source, "project": (updated, rules, {"observed": current})}


def funded(prior: Row, wallets: Row) -> Row:
    """Use the same market pass for both wallet policies, with independent positions."""
    rows = []
    for kind in funding.POLICIES:
        for label, c in zip(LABELS, prior["configurations"], strict=True):
            require(c["id"] == wallets[label]["config_id"], "misaligned allocation")
            rows.append(dict(c, id=c["id"] + "-" + kind, venue_funding_v1=wallets[label][kind]))
    return dict(prior, configurations=rows, threads=len(rows))


def audit(folder: Path, plan: Row, binary_sha: str, events: list[Row]) -> list[Row]:
    period, arm = folder.name.rsplit("-", 1)
    expected = EXPECTED["continuous" if period.startswith("24") else "annual"]
    _, hashes = funding.receipt(folder, plan, binary_sha, expected)
    rows = verify(folder)
    labels = [(label, kind) for kind in funding.POLICIES for label in LABELS]
    for r, cfg, (label, kind) in zip(rows, plan["configurations"], labels, strict=True):
        require(
            r["config_id"] == cfg["id"] == f"full-{label}-{kind}"
            and r["funding"] == cfg["venue_funding_v1"]
            and F(r["initial_capital"]) == funding.CAPITAL
            and r["order"].lower() == period[3:]
            and r["months"] == int(period[:2])
            and r["series_sha256"] == hashes["series.bin"],
            "unmatched identity audit",
        )
        r.update(arm=arm, period=period, label=label, policy=kind, packet=folder.name)
    metrics = daily_metrics(folder, rows, events)
    for r in rows:
        r.update(metrics[r["config_id"]])
    storage.pack_packet(folder, hashes)
    return rows


def compare(rows: list[Row]) -> list[Row]:
    pairs: dict[tuple[str, str, str], Row] = {}
    for row in rows:
        key = row["period"], row["label"], row["policy"]
        case = pairs.setdefault(key, {})
        require(row["arm"] in ARMS and row["arm"] not in case, "duplicate case")
        case[row["arm"]] = row
    result = []
    for (period, label, policy), pair in sorted(pairs.items()):
        before, after = (pair[arm] for arm in ARMS)
        same = before["funding"] == after["funding"]
        require(
            (same or policy == "demand")
            and before["days"] == after["days"]
            and before["build_sha256"] == after["build_sha256"]
            and before["processed_records"] == after["processed_records"],
            "unpaired scenario",
        )
        diffs: Row = {
            k: str(F(after[k]) - F(before[k]))
            for k in (
                "rp",
                "rp30",
                "spent_peak",
                "occupied_peak",
                "buy_count",
                "sell_count",
                "total_refusals",
                "holding_days",
                "max_drawdown",
                "global_tp_signals",
                "venue_tp_signals",
            )
        }
        for k in ("rp30_peak_pct", "rp30_occupied_pct", "monthly_rp_on_capital_pct"):
            diffs[k + "_pp"] = after[k] - before[k] if None not in (before[k], after[k]) else None
        result.append(
            dict(period=period, label=label, policy=policy, same_wallets=same, delta=diffs, **pair)
        )
    return result


def execute(root: Path, base: Path) -> None:
    for name in ("calibration", "runs", "checks", "allocations"):
        (root / name).mkdir(exist_ok=True)
    binary = root / "grid_backtest"
    sources = prepared(root, base)
    events = sources["project"][0]["asset_identity_v1"]
    digest = run.sha256(binary)
    index = funding.inventory()
    results: list[Row] = []
    for months, window in ((24, "continuous"), (12, "annual")):

        def progress(phase: str, months: int = months) -> None:
            print(time.ctime(), months, phase, len(results), flush=True)
            run.write_json(
                root / "status.json",
                dict(
                    status=phase,
                    months=months,
                    verified=len(results),
                    total=32,
                    updated=time.time(),
                ),
            )

        start = WINDOWS[window][0]
        span = start - LOOKBACK, start
        count = _window_records(sources["ticker"][0]["sources"], span)
        batches = {(a, o): batch(index, f"{months}-{o}", a) for a in ARMS for o in ORDERS}
        prior = {
            b["name"] + "-prior": funding.plan_for(root, sources[a], b, "prior", {})
            for (a, _), b in batches.items()
        }
        progress("CALIBRATING")
        funding.launch(root / "calibration", binary, prior, {span: count})
        plans = {}
        for arm in ARMS:
            history = {}
            for order in ORDERS:
                name = batches[arm, order]["name"] + "-prior"
                history[order] = funding.prior_needs(
                    root / "calibration" / name, prior[name], digest, count
                )
            wallets = funding.allocation_table(batches[arm, "ohlc"], history)
            freeze(root / "allocations" / f"{months}-{arm}.json", wallets)
            for order in ORDERS:
                b = batches[arm, order]
                p = funding.plan_for(root, sources[arm], b, "equal", wallets)
                name = b["name"]
                plans[name] = dict(
                    funded(p, wallets), output_dir=str(root / "runs" / name / "engine")
                )
        progress("RUNNING")
        funding.launch(root / "runs", binary, plans)
        progress("VERIFYING")
        with ProcessPoolExecutor(max_workers=4) as pool:
            jobs = {
                n: pool.submit(audit, root / "runs" / n, p, digest, events)
                for n, p in plans.items()
            }
            for name, job in jobs.items():
                packet = job.result()
                freeze(root / "checks" / (name + ".json"), dict(rows=packet))
                results.extend(packet)
        pairs = compare(results)
        run.write_json(
            root / "comparison.json",
            dict(results=pairs, study_sha256=run.sha256(root / "study.json")),
        )
    require(len(pairs) == 16, "incomplete identity comparison")
    progress("COMPLETE")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("base", type=Path)
    args = cli.parse_args()
    with (args.root / "run.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        execute(args.root.resolve(), args.base.resolve())
