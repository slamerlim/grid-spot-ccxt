"""Attribute a verified identity comparison to affected markets and other fills."""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.asset_identity_metrics import _frames, _series
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.run_asset_identity import ARMS, compare
from scripts.run_delist_study import freeze

Row = dict[str, Any]


def closing_rp(px: str, movement: str, tick: str, units: str) -> F:
    """The principal released by the SELL is the negative spent movement."""
    gross = F(px) * F(tick) * int(units)
    principal = -F(movement)
    require(gross > 0 and principal > 0, "invalid sale")
    return (499 * gross - 501 * principal) / 500


def _packet(folder: Path, rows: list[Row]) -> list[Row]:
    receipt = run.read_json(folder / "verified.json")
    summary = run.read_json(verified(folder / "engine/summary.json", receipt["summary_sha256"]))
    tape = summary["portfolio_phases_v1"]
    by_id = {r["config_id"]: r for r in rows}
    require(
        len(by_id) == len(rows)
        and all(r["series_sha256"] == tape["sha256"] and r["packet"] == folder.name for r in rows),
        "different financial tape",
    )
    with storage.packet_files(folder, series=False) as extracted:
        frames = {
            c["id"]: c["balances"]["total"] for c in engine_results(extracted / "engine", summary)
        }
    require(by_id.keys() == frames.keys(), "unexpected configurations")
    # Verify both commissions again independently of the emitted RP and daily statistics.
    realized: dict[str, dict[str, F]] = {k: defaultdict(F) for k in frames}
    with storage._locked(folder), _series(folder, summary) as stream:
        for e in _frames(stream, tape):
            if e["kind"] != "portfolio_phase_v1":
                continue
            amounts = realized[e["config_id"]]
            for (key, buy, px, delta), meta in zip(e["fills"], e["audit"], strict=True):
                if not buy:
                    amounts[key] += closing_rp(px, delta, meta[2], meta[3])
    for cid, row in by_id.items():
        amounts = realized[cid]
        q = frames[cid]
        rp = F(row["rp"])
        peak = F(q["committed_max"])
        require(
            sum(amounts.values(), F()) == rp == F(q["rp_total"])
            and F(q["rp_30d"]) == F(row["rp30"])
            and peak >= max(F(row["spent_peak"]), F(row["occupied_peak"]))
            and F(q["rp_30d_over_committed_peak_pct"]) * peak == 100 * F(row["rp30"]),
            "inconsistent realized result or capital",
        )
        row["committed_max"] = str(peak)
        row["rp30_committed_pct"] = float(F(q["rp_30d_over_committed_peak_pct"]))
        for k, m in row["markets"].items():
            m["rp"] = str(amounts.get(k, F()))
        row["affected_rp"] = str(sum((F(m["rp"]) for m in row["markets"].values()), F()))
        row["other_rp"] = str(rp - F(row["affected_rp"]))
    return rows


def enrich(root: Path) -> None:
    source = run.read_json(root / "comparison.json")
    verified(root / "study.json", source["study_sha256"])
    cases = source["results"]
    rows = [c[arm] for c in cases for arm in ARMS]
    require(compare(rows) == cases, "changed pairing or deltas")
    groups: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        groups[r["packet"]].append(r)
    dst = root / "attribution"
    dst.mkdir(exist_ok=True)
    enriched = []
    with ProcessPoolExecutor(max_workers=4) as pool:
        jobs = {}
        for name, group in groups.items():
            folder = root / "runs" / name
            require(folder.name == name and folder.parent == root / "runs", "invalid packet path")
            check = root / "checks" / (name + ".json")
            require(
                sorted(run.read_json(check)["rows"], key=lambda r: r["config_id"]) == group,
                "unverified comparison",
            )
            output = dst / check.name
            if not output.exists():
                jobs[name] = pool.submit(_packet, folder, group)
        for name in groups:
            check = root / "checks" / (name + ".json")
            output = dst / check.name
            if name in jobs:
                freeze(output, dict(input_sha256=run.sha256(check), rows=jobs[name].result()))
            result = run.read_json(output)
            verified(check, result["input_sha256"])
            enriched.extend(result["rows"])
    paired = compare(enriched)
    for c in paired:
        a, b = c["ticker"], c["project"]
        for field in ("affected_rp", "other_rp", "committed_max"):
            c["delta"][field] = str(F(b[field]) - F(a[field]))
        c["delta"]["rp30_committed_pct_pp"] = b["rp30_committed_pct"] - a["rp30_committed_pct"]
    run.write_json(root / "attributed.json", dict(source, results=paired))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    enrich(cli.parse_args().root.resolve())
