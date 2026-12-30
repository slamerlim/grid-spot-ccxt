"""Publish one verified row per traded market. The viewer never reads private run files."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts import asset_minutes as assets
from scripts import minute_series as ms
from scripts import research_sweep as run
from scripts.asset_candles import last_close
from scripts.research_accounting_output import require
from scripts.results_accounting import verified

Row = dict[str, Any]
FORMAT = "grid-market-overview-v1"
INDEX = "index.msgpack.zst"
TOTALS = ("realized_profit", "realized_pnl", "total_pnl", "spent", "buy_count", "sell_count")


def _summary(history: Row, parts: list[Row], stops: list[int], end: int) -> Row | None:
    fills = history["fills"]
    position = history["points"][-1]
    _, qty, spent, realized, profit = position
    if not fills and not qty:
        return None
    price = F()
    if qty:
        # Suspended positions stay marked at the last price before the halt.
        price = last_close(parts, history.get("frozen_since", end))
    buys = sum(fill[1] == "BUY" for fill in fills)
    return dict(
        realized_profit=profit,
        realized_pnl=realized,
        total_pnl=assets._marked(position, price),
        spent=spent,
        peak=max(point[2] for point in history["points"]),
        buy_count=buys,
        sell_count=len(fills) - buys,
        stops=stops,
    )


def _case(
    root: Path, digest: str, expected: Row, stage: Path, journals: Path
) -> tuple[str, str, str]:
    cid, period = expected["config_id"], expected["period"]
    packet = expected["packet"]
    doc = assets._catalog(journals, digest, packet)
    tape = journals / packet / assets.TAPE
    require(
        expected["series_sha256"] == doc["series"] and cid in doc["refs"],
        "wrong market journal",
    )
    plan = run.read_json(verified(root / "runs" / packet / "plan.json", doc["plan"]))
    stops: dict[str, list[int]] = {}
    for event in plan.get("delistings_v1", {}).get("events", []):
        stops.setdefault(event["id"], []).append(event["stop_ms"])
    rows = {}
    for name in sorted(doc["refs"][cid]):
        records = assets._records(tape, doc, cid, name)
        dates = sorted(stops.get(name, []))
        history = assets._position(records, doc["start"], doc["end"], stops=tuple(dates))
        row = _summary(history, doc["sources"][name], dates, doc["end"])
        if row is not None:
            rows[name] = row
    for key in TOTALS:
        require(sum(row[key] for row in rows.values()) == F(expected[key]), f"{cid} {period} {key}")
    for row in rows.values():
        for key, value in row.items():
            if isinstance(value, F):
                row[key] = str(value)
    data = dict(format=FORMAT, source=digest, period=period, cid=cid, rows=rows)
    name = hashlib.sha256(f"{period}/{cid}".encode()).hexdigest()
    sha = ms._index_file(stage / name, data)
    (stage / name).rename(stage / sha)
    return period, cid, sha


def prepare_tables(root: Path, stage: Path, viewer: Path, status: Row, rows: list[Row]) -> None:
    digest = status["results_sha256"]
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    packets = sorted({r["packet"] for r in rows})
    require(packets == sorted(study["plans"]), "wrong market packets")
    if study.get("minute_balances_v1"):
        minutes = viewer / "minutes" / digest
        for row in rows:
            case = ms._select(minutes, digest, row["config_id"], row["period"])
            require(case is not None and case["packet"] == row["packet"], "wrong minute card")
        journals = minutes / "assets"
    else:
        # Keep this separate from minutes/<digest>, which denotes portfolio minute balances.
        mapping: Row = {}
        for row in rows:
            mapping.setdefault(row["period"], {})[row["config_id"]] = row["packet"]
        assets._link_assets(root, stage, status, packets, cases=mapping)
        journals = stage / "assets"
    cases: Row = {}
    with ProcessPoolExecutor(max_workers=min(32, len(os.sched_getaffinity(0)), len(rows))) as pool:
        tasks = [pool.submit(_case, root, digest, row, stage, journals) for row in rows]
        for task in tasks:
            period, cid, sha = task.result()
            cases.setdefault(period, {})[cid] = sha
    ms._index_file(stage / INDEX, dict(format=FORMAT, source=digest, cases=cases))
    # Only these studies also publish the historical P12 signal overlay.
    if (study.get("adaptive") or {}).get("schema") in ("grid-mr-density-v1", "grid-mr-shadow-v1"):
        from scripts import market_features

        plan: Row = {}
        fields = ("selection_features", "windows_features_v1", "wick_density_v1", "shadow_flags_v1")
        for packet in packets:
            folder = root / "runs" / packet
            sha = run.read_json(folder / "verified.json")["plan_sha256"]
            other = run.read_json(verified(folder / "plan.json", sha))
            if plan:
                require(all(plan.get(k) == other.get(k) for k in fields), "different hourly inputs")
            plan = other
        market_features.prepare(plan, stage / "features")


def directory(root: Path, digest: str, *, viewer: Path | None = None) -> Path:
    default = ms._folder(root, digest).parents[1]
    return (viewer or default) / "markets" / digest


def publish(root: Path, *, viewer: Path | None = None) -> None:
    status = run.read_json(root / "status.json")
    digest = status["results_sha256"]
    require(status["status"] == "COMPLETE", "incomplete study")
    rows = json.loads(verified(root / "results.json", digest).read_bytes())
    require(
        0 < status["completed"] == status["total"] == len(rows)
        and len({(r["period"], r["config_id"]) for r in rows}) == len(rows),
        "incomplete or duplicate market cards",
    )
    folder = directory(root, digest, viewer=viewer)
    if folder.exists():
        require(not folder.is_symlink(), "linked market publication")
        for row in rows:
            _read(folder, digest, row["config_id"], row["period"])
        return
    if not folder.parent.exists():
        folder.parent.mkdir(exist_ok=True)
        folder.parent.chmod(0o755)
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        stage = Path(tmp) / "ready"
        stage.mkdir()
        prepare_tables(root, stage, folder.parents[1], status, rows)
        stage.chmod(0o755)
        stage.rename(folder)


@lru_cache(maxsize=6)
def _read(folder: Path, digest: str, cid: str, period: str) -> Row:
    index = ms._index(folder / INDEX, FORMAT)
    require(index["source"] == digest, "market catalogue mismatch")
    sha = index["cases"][period][cid]
    require(len(sha) == 64 and all(c in "0123456789abcdef" for c in sha), "invalid market ID")
    doc = ms._index(verified(folder / sha, sha), FORMAT)
    require((doc["source"], doc["cid"], doc["period"]) == (digest, cid, period), "wrong card")
    return dict(doc["rows"])


def overview(source: assets.Source) -> Row | None:
    root, digest, cid, period = source
    folder = directory(root, digest)
    return _read(folder, digest, cid, period) if folder.exists() else None


if __name__ == "__main__":
    for path in sys.argv[1:]:
        publish(Path(path).resolve(strict=True))
