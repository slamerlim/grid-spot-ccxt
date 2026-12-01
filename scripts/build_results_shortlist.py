"""Build the viewer's ten configurations from published, matched monthly replays."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import tempfile
import zlib
from collections import defaultdict
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts.research_sweep_binary import engine_results

ORDERS = ("olhc", "ohlc")
MONTHS = tuple(f"{2025 + i // 12}-{1 + i % 12:02}" for i in range(10, 22))
WINDOW_MS = (1761955200000, 1793491200000)
PERFORMANCE = (
    "sharpe",
    "sharpe_status",
    "sortino",
    "sortino_status",
    "buy_count",
    "sell_count",
    "realized_gross",
    "winning_closures",
    "losing_closures",
    "breakeven_closures",
)
type Track = tuple[tuple[Fraction, Fraction], ...]
type Arm = tuple[str, str, Track]  # study directory, engine ID, ordered monthly (net, peak)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verified_json(path: Path, sha: str) -> dict[str, Any]:
    raw = path.read_bytes()
    check(hashlib.sha256(raw).hexdigest() == sha, f"changed input: {path}")
    return dict(json.loads(raw))


def arms(path: Path, expected_sha: str) -> list[tuple[str, Track]]:
    """Use the same grouping keys as the reviewed paired-path comparison inventory."""
    check(digest(path) == expected_sha, f"changed monthly results: {path}")
    groups: dict[tuple[str, ...], dict[tuple[str, str], tuple[Fraction, Fraction]]] = defaultdict(
        dict
    )
    ids: dict[tuple[str, ...], str] = {}
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream)
        fields = list(reader.fieldnames or [])
        if {"arm", "state", "scope", "order"} <= set(fields):
            keys = ["arm"]
        elif "scenario" in fields:
            keys = fields[: fields.index("scenario")]
        else:
            keys = ["id", "venue_tp_pct"]
        if "arm" in fields and "arm" not in keys:
            keys.append("arm")
        for row in reader:
            scenario = row.get("scenario") or (
                (row.get("state") or row["start_state"]) + "-" + row["order"]
            )
            month = row.get("month", "")
            if (
                scenario not in ("fresh-olhc", "fresh-ohlc")
                or row.get("scope", "total") != "total"
                or month not in MONTHS
                or not row.get("peak_spent_usdt")
            ):
                continue
            arm = tuple(row[k] for k in keys)
            key = (scenario[6:], month)
            data = groups[arm]
            check(key not in data, f"duplicate observation in {path}: {arm} {key}")
            net, peak = Fraction(row["net_usdt"]), Fraction(row["peak_spent_usdt"])
            check(peak >= 0, f"negative spent in {path}")
            data[key] = (net, peak)
            config_id = row.get("config_id") or row.get("id") or row.get("arm") or ""
            check(ids.setdefault(arm, config_id) == config_id, f"ambiguous config ID in {path}")
    return [
        (ids[key], tuple(points[order, m] for order in ORDERS for m in MONTHS))
        for key, points in groups.items()
        if len(points) == 2 * len(MONTHS)
    ]


def score(track: Track) -> tuple[int, int, Fraction]:
    n = len(MONTHS)
    paired = list(zip(track[:n], track[n:], strict=True))
    positive = sum(a[0] > 0 and b[0] > 0 for a, b in paired)
    hits = sum(10 * a[0] > a[1] > 0 and 10 * b[0] > b[1] > 0 for a, b in paired)
    worst = min(sum((x[0] for x in side), Fraction()) for side in (track[:n], track[n:]))
    return positive, hits, worst


def monthly_values(raw: dict[str, Any]) -> dict[str, Any]:
    net, peak = Fraction(raw["total_pnl"]), Fraction(raw["peak_spent"])
    return {
        "month": datetime.fromtimestamp(raw["start_ms"] / 1000, UTC).strftime("%Y-%m"),
        "net_usdt": raw["total_pnl"],
        "peak_spent_usdt": raw["peak_spent"],
        "fees_usdt": raw["fees"],
        "closing_spent_usdt": raw["spent"],
        "return_pct": str(100 * net / peak) if peak else None,
        "complete_month": raw["complete_month"],
        **{k: raw[k] for k in PERFORMANCE},
    }


def read_order(
    study: Path,
    receipt: dict[str, Any],
    config_id: str,
    order: str,
    selection_sha: str,
    target: Track,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, str]]:
    for stage, run in sorted(receipt["runs"].items()):
        if f"fresh-{order}" not in Path(stage).parts:
            continue
        directory = study / stage
        hashes = run["sha256"]
        plan_path = directory / "plan.json"
        plan = verified_json(plan_path, hashes[str(plan_path)])
        config = next((c for c in plan["configurations"] if c["id"] == config_id), None)
        if config is None:
            continue
        check(
            plan["source_selection"]["manifest_sha256"] == selection_sha
            and (plan["start_ms"], plan["end_ms"]) == WINDOW_MS
            and plan["intraminute_order_v1"].lower() == order
            and run["processed_records"] == 35_363_567,
            f"incomparable sources, dates or order: {directory}",
        )
        engine = directory / "engine"
        summary_path = engine / "summary.json"
        summary = verified_json(summary_path, hashes[str(summary_path)])
        bin_path = engine / "configurations.bin"
        check(digest(bin_path) == hashes[str(bin_path)], f"changed engine results: {bin_path}")
        matched = [f for f in engine_results(engine, summary) if f["id"] == config_id]
        check(len(matched) == 1, f"missing or duplicate frame: {config_id}")
        frame = matched[0]
        perf = frame["performance"]
        scopes = {"total": perf["total"], **{p["venue"]: p for p in perf["venues"]}}
        totals = {"total": frame["total"], **{s["venue"]: s for s in frame["venues"]}}
        months = {s: [monthly_values(r) for r in p["monthly"]] for s, p in scopes.items()}
        observed = months["total"]
        check(
            tuple(r["month"] for r in observed) == MONTHS
            and all(r["complete_month"] for r in observed)
            and tuple((Fraction(r["net_usdt"]), Fraction(r["peak_spent_usdt"])) for r in observed)
            == target,
            f"engine and ranking monthly results disagree: {directory} {config_id}",
        )
        for r in observed:
            venue_net = sum(
                (
                    Fraction(v["net_usdt"])
                    for s, rows in months.items()
                    if s != "total"
                    for v in rows
                    if v["month"] == r["month"]
                ),
                Fraction(),
            )
            check(venue_net == Fraction(r["net_usdt"]), "monthly venue PnL sum mismatch")
        aggregate = {
            s: {**t, **{k: scopes[s]["overall"][k] for k in PERFORMANCE}} for s, t in totals.items()
        }
        bindings = {
            "plan_sha256": hashes[str(plan_path)],
            "frames_sha256": hashes[str(bin_path)],
            "summary_sha256": hashes[str(summary_path)],
            "trade_hash": frame["trade_hash"],
        }
        return config, months, aggregate, bindings
    raise ValueError(f"no verified engine frame for {study.name} {config_id} {order}")


def build(review: Path) -> dict[str, Any]:
    receipt_path = review / "review-publication.json"
    evidence = json.loads(receipt_path.read_bytes())
    check(evidence["status"] == "VERIFIED_HISTORICAL_COMPARISON", "review is incomplete")
    hashes = evidence["outputs"]
    inventory = verified_json(
        review / "complete-comparison-inventory.json", hashes["complete-comparison-inventory.json"]
    )
    plan = verified_json(review / "forward-plan.json", hashes["forward-plan.json"])
    control = plan["arms"]["control180"]
    control_id = control["id"]
    studies = inventory["monthly_artifacts"]
    unique: dict[tuple[Fraction, ...], Arm] = {}
    count = 0
    for study, sha in sorted(studies.items()):
        for config_id, trajectory in arms(review.parent / study / "monthly.csv", sha):
            count += 1
            key = tuple(x[0] for x in trajectory)
            item = (study, config_id, trajectory)
            previous = unique.get(key)
            if previous is not None:
                check(score(previous[2]) == score(trajectory), "aliases disagree on ranking")
                # Repeated equivalent replays appear once, with the exact canonical
                # control ID preferred wherever its trajectory has other aliases.
                if previous[1] == control_id or config_id != control_id:
                    continue
            unique[key] = item
    check(count == inventory["variants_including_repeats"], "incomplete archive scan")
    check(
        len(unique) == inventory["distinct_pairs_of_pnl_trajectories"], "trajectory count mismatch"
    )
    ordered = sorted(unique.values(), key=lambda x: (x[1], x[0]))
    ordered.sort(key=lambda x: score(x[2]), reverse=True)
    control_ranks = [i for i, candidate in enumerate(ordered, 1) if candidate[1] == control_id]
    check(len(control_ranks) == 1, "no unique verified control")
    selected = []
    for rank, (study, cid, track) in enumerate(ordered[:10], 1):
        path = review.parent / study
        published = path / "publication.json"
        receipt = json.loads(published.read_bytes())
        check(receipt.get("status") == "VERIFIED", f"unpublished study: {study}")
        config = None
        monthly: dict[str, dict[str, Any]] = defaultdict(dict)
        overall: dict[str, dict[str, Any]] = defaultdict(dict)
        bindings = {}
        pnl = {}
        for i, order in enumerate(ORDERS):
            n = len(MONTHS)
            args = track[i * n : (i + 1) * n]
            params, rows, totals, binding = read_order(
                path, receipt, cid, order, plan["selection_sha256"], args
            )
            check(config is None or config == params, "config differs between paths")
            config = params
            check(set(rows) == set(plan["venues"]) | {"total"}, "venue coverage mismatch")
            for scope in rows:
                monthly[scope][order] = rows[scope]
                overall[scope][order] = totals[scope]
            bindings[order] = binding
            pnl[order] = str(sum((v[0] for v in args), Fraction()))
        check(cid != control_id or config == control, "wrong control parameters")
        pos, hits, _ = score(track)
        selected.append(
            dict(
                rank=rank,
                id=cid,
                parameters=config,
                study=study,
                monthly_sha256=studies[study],
                publication_sha256=digest(published),
                positive_months=pos,
                hit_months=hits,
                pnl=pnl,
                monthly=dict(monthly),
                overall=dict(overall),
                bindings=bindings,
            )
        )
    check(len({r["id"] for r in selected}) == 10, "ten distinct engine IDs required")
    return dict(
        schema="grid-results-shortlist-v1",
        window=[MONTHS[0], MONTHS[-1]],
        universe=dict(
            arms=count,
            studies=len(studies),
            trajectories=len(unique),
            pairs=plan["sources"],
            venues=list(plan["venues"]),
        ),
        control_id=control_id,
        control_rank=control_ranks[0],
        rows=selected,
        review_sha256=digest(receipt_path),
    )


def write_snapshot(output: Path, data: dict[str, Any]) -> str:
    blob = zlib.compress(msgpack.packb(data, use_bin_type=True), 3)
    check(msgpack.unpackb(zlib.decompress(blob), raw=False) == data, "binary roundtrip failed")
    sha = hashlib.sha256(blob).hexdigest()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent) as tmp:
        tmp.write(blob)
        tmp.flush()
        os.fsync(tmp.fileno())
        os.fchmod(tmp.fileno(), 0o644)
        try:
            os.link(tmp.name, output)
        except FileExistsError:
            check(digest(output) == sha, f"different publication already exists: {output}")
    return sha


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("review", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(write_snapshot(args.output, build(args.review.resolve())))


if __name__ == "__main__":
    main()
