"""Build the full-history view for a fixed list of ten ranked configurations."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts.build_results_shortlist import (
    ORDERS,
    PERFORMANCE,
    check,
    digest,
    monthly_values,
    verified_json,
    write_snapshot,
)
from scripts.research_sweep_binary import engine_results
from scripts.results_shortlist import load


def build_history(ranking_file: Path, ranking_sha: str, replay_receipt: Path) -> dict[str, Any]:
    ranking = load(ranking_file, ranking_sha)
    receipt_sha = digest(replay_receipt)
    receipt = verified_json(replay_receipt, receipt_sha)
    check(
        receipt["status"] == "VERIFIED"
        and receipt["shortlist_sha256"] == ranking_sha
        and receipt["source_hashes_reverified"]
        and receipt["source_count"] == ranking["universe"]["pairs"],
        "replay does not match the verified shortlist",
    )
    first, end = receipt["window"]
    venues = {"total", *ranking["universe"]["venues"]}
    profiles = {
        r["id"]: {
            "id": r["id"],
            "rank": r["rank"],
            "parameters": r["parameters"],
            "ranking_study": r["study"],
            "study": replay_receipt.parent.name,
            "monthly": {},
            "overall": {},
            "bindings": {},
        }
        for r in ranking["rows"]
    }
    original_sources = None
    input_records = 0
    for stage, run in sorted(receipt["runs"].items()):
        directory = replay_receipt.parent / stage
        plan_path = directory / "plan.json"
        hashes = run["sha256"]
        plan = verified_json(plan_path, hashes[str(plan_path)])
        sources = plan["sources"]
        records = sum(s["records"] for s in sources)
        if original_sources is None:
            original_sources, input_records = sources, records
        check(
            sources == original_sources
            and plan["source_selection"]["manifest_sha256"] == receipt["source_selection_sha256"]
            and set(plan["source_selection"]["expected_venues"]) == venues - {"total"}
            and len(sources) == receipt["source_count"]
            and records == run["processed_records"]
            and (plan["start_ms"], plan["end_ms"]) == (first, end)
            and (first, end)
            == (min(s["first_ms"] for s in sources), max(s["last_ms"] for s in sources) + 60_000),
            f"wrong source roster, input record count or history window: {stage}",
        )
        (params,) = plan["configurations"]
        profile = profiles[params["id"]]
        order = plan["intraminute_order_v1"].lower()
        check(
            params == profile["parameters"]
            and order in ORDERS
            and order not in profile["bindings"],
            f"changed or duplicate configuration: {stage}",
        )
        engine = directory / "engine"
        summary_path, bin_path = engine / "summary.json", engine / "configurations.bin"
        summary = verified_json(summary_path, hashes[str(summary_path)])
        check(
            summary["status"] in {"COMPLETE", "COMPLETE_DIAGNOSTIC"}
            and summary["build_sha256"] == run["binary_sha256"]
            and summary["audit"]["source_sha256_verified"]
            and summary["processed_records"] == records
            and summary["binary_configurations"]["sha256"] == hashes[str(bin_path)],
            f"unverified replay: {stage}",
        )
        (frame,) = engine_results(engine, summary)
        check(
            frame["id"] == params["id"] == run["config_id"]
            and frame["trade_hash"] == run["trade_hash"]
            and frame["pair_fingerprint"] == run["pair_fingerprint"]
            and frame["pair_fingerprint"]["rows"] == len(sources),
            f"incorrect trade or configuration identity: {stage}",
        )
        performance = frame["performance"]
        stats = {"total": performance["total"], **{s["venue"]: s for s in performance["venues"]}}
        totals = {"total": frame["total"], **{s["venue"]: s for s in frame["venues"]}}
        check(set(stats) == set(totals) == venues, f"incomplete venue coverage: {stage}")
        for scope, stats_row in stats.items():
            group = [s for s in sources if scope == "total" or s["venue"] == scope]
            monthly = stats_row["monthly"]
            whole = totals[scope]
            check(
                monthly[0]["start_ms"] == min(s["first_ms"] for s in group)
                and monthly[-1]["end_ms"] == max(s["last_ms"] for s in group) + 60_000
                and sum(Fraction(m["total_pnl"]) for m in monthly) == Fraction(whole["total_pnl"])
                and max(Fraction(m["peak_spent"]) for m in monthly)
                == Fraction(whole["peak_spent"]),
                f"monthly records disagree with full-history inputs or totals: {stage} {scope}",
            )
            profile["monthly"].setdefault(scope, {})[order] = [monthly_values(m) for m in monthly]
            profile["overall"].setdefault(scope, {})[order] = {
                **whole,
                **{k: stats_row["overall"][k] for k in PERFORMANCE},
            }
        profile["bindings"][order] = {
            "plan_sha256": hashes[str(plan_path)],
            "frames_sha256": hashes[str(bin_path)],
            "summary_sha256": hashes[str(summary_path)],
            "trade_hash": frame["trade_hash"],
            "replay_build_sha256": summary["build_sha256"],
            "pair_fingerprint": frame["pair_fingerprint"],
        }
    check(
        all(set(p["bindings"]) == set(ORDERS) for p in profiles.values()),
        "incomplete full-history replays",
    )
    return dict(
        schema=ranking["schema"],
        window=[datetime.fromtimestamp(t / 1000, UTC).strftime("%Y-%m") for t in (first, end - 1)],
        ranking_window=ranking["window"],
        ranking_publication_sha256=ranking_sha,
        history_start_ms=first,
        history_end_exclusive_ms=end,
        source_selection_sha256=receipt["source_selection_sha256"],
        input_records=input_records,
        history_publication_sha256=receipt_sha,
        history_publication=str(replay_receipt),
        universe=ranking["universe"],
        control_id=ranking["control_id"],
        control_rank=ranking["control_rank"],
        review_sha256=ranking["review_sha256"],
        rows=list(profiles.values()),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ranking", type=Path)
    parser.add_argument("ranking_sha256")
    parser.add_argument("replay_receipt", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = build_history(args.ranking, args.ranking_sha256, args.replay_receipt.resolve())
    print(write_snapshot(args.output, result))


if __name__ == "__main__":
    main()
