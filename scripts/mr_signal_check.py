"""Would a High-phase TP still qualify at Close, holding the signal inventory fixed?

This estimates the change in the signal valuation only. It preserves recorded
fees, frozen marks and the cost cap for unsellable holdings, but approximates
lot tails using whole-position minima. No later trades or decisions are replayed.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import numpy as np

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.asset_identity_metrics import _series
from scripts.mr_wicks import BAR, MINUTE
from scripts.portfolio_funding_tapes import UNIT, units
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import FRAME_HEADER, MAX_FRAME_BYTES
from scripts.results_accounting import verified

Row = dict[str, Any]
Result = dict[tuple[str, str], tuple[int, int, int, int]]


def _packet(folder: Path, rows: dict[str, Row]) -> Result:
    with storage._locked(folder):
        return _read_signals(folder, rows)


def _read_signals(folder: Path, rows: dict[str, Row]) -> Result:
    receipt = run.read_json(folder / "verified.json")
    plan = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
    summary_path = verified(folder / "engine/summary.json", receipt["summary_sha256"])
    summary = run.read_json(summary_path)
    tape = summary["portfolio_phases_v1"]
    order = summary["intraminute_order_v1"]
    require(
        order in ("OHLC", "OLHC")
        and summary["audit"]["source_sha256_verified"]
        and rows.keys() <= {c["id"] for c in plan["configurations"]}
        and all(
            r["series_sha256"] == tape["sha256"] and r["order"] == order for r in rows.values()
        ),
        "wrong signal packet",
    )
    sources = {s["id"]: s for s in plan["sources"]}
    rules: dict[str, list[tuple[int, Row]]] = defaultdict(list)
    stops: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for e in plan["market_rules_v1"]["events"]:
        rules[e["id"]].append((e["at_ms"], e["rules"]))
    for e in plan["delistings_v1"]["events"]:
        stops[e["id"]].append((e["stop_ms"], e["resume_ms"] or 2**63))

    held: dict[str, dict[str, int | F]] = {cid: {} for cid in rows}
    spent: dict[str, dict[str, int | F]] = {cid: {} for cid in rows}
    totals = {cid: [0, 0] for cid in rows}
    signals: list[tuple[str, int]] = []
    margin: list[F] = []
    pending: dict[tuple[str, bool], list[tuple[int, int, F, F]]] = defaultdict(list)
    digest = hashlib.sha256()
    remaining = tape["bytes"]
    with _series(folder, summary) as stream:
        while header := stream.read(FRAME_HEADER.size):
            size, _ = FRAME_HEADER.unpack(header)
            remaining -= FRAME_HEADER.size + size
            require(remaining >= 0 and 0 < size <= MAX_FRAME_BYTES, "invalid signal frame")
            raw = stream.read(size)
            digest.update(header)
            digest.update(raw)
            if b"balance_day_v1" in raw:
                continue
            e = msgpack.unpackb(raw)
            cid = e["config_id"]
            if cid not in rows:
                continue
            qty, cost = held[cid], spent[cid]
            if e["kind"] == "portfolio_phase_v1":
                for (key, buy, _, movement), obs in zip(e["fills"], e["audit"], strict=True):
                    lots = units(obs[2]) * int(obs[3])
                    qty[key] = qty.get(key, 0) + (lots if buy else -lots)
                    cost[key] = cost.get(key, 0) + units(movement)
                    require(qty[key] >= 0 and cost[key] >= 0, "negative signal inventory")
                    if not qty[key]:
                        require(not cost[key], "orphaned signal cost")
                        del qty[key], cost[key]
            elif e["kind"] == "token_units_v1":
                key = e["source_id"]
                require(qty.get(key, 0) == units(e["before"]), "wrong pre-conversion inventory")
                qty[key] = units(e["after"])
            elif e["kind"] == "balance_tp_start_v1":
                venue = e["scope"].split(":")[-1]
                side = int(venue != "all")
                totals[cid][side] += 1
                at = e["timestamp_ms"]
                if at % MINUTE != order.index("H") * 1000:
                    continue
                t = at - at % MINUTE
                pct = F(
                    e.get("target_pct", rows[cid]["exchange_tp_pct" if side else "global_tp_pct"])
                )
                signals.append((cid, side))
                margin.append(F(e["equity_at_signal"]) - F(e["equity_before"]) * (1 + pct / 100))
                require(margin[-1] >= 0, "invalid signal margin")
                for key, amount in qty.items():
                    if not amount or (side and key.split(":")[0] != venue):
                        continue
                    if any(a <= t < b for a, b in stops[key]):
                        continue
                    frozen = rows[cid]["frozen_on_relisting"].get(key)
                    if frozen and any(a <= t for a, _ in stops[key]) and units(frozen) == cost[key]:
                        continue
                    tail = sources[key].get("tail_v1")
                    pending[key, bool(tail and t >= tail["first_ms"])].append(
                        (t, len(signals) - 1, F(amount, UNIT), F(cost[key], UNIT))
                    )
    require(remaining == 0 and digest.hexdigest() == tape["sha256"], "wrong signal tape hash")

    for (key, use_tail), points in pending.items():
        src = sources[key]["tail_v1"] if use_tail else sources[key]
        path = Path(src["path"])
        stat = path.stat()
        require(
            not path.is_symlink()
            and stat.st_size == src["records"] * BAR.itemsize
            and max(stat.st_mtime_ns, stat.st_ctime_ns) <= summary_path.stat().st_mtime_ns,
            "changed signal source",
        )
        bars = np.memmap(path, dtype=BAR, mode="r")
        indices = bars["ms"].searchsorted([p[0] for p in points])
        for i, (t, index, q, basis) in zip(indices, points, strict=True):
            if i == len(bars) or bars["ms"][i] != t:
                continue  # No observation. Keep the archived signal mark.
            _, hi, _, close = bars["prices"][i].tolist()
            if hi == close:
                continue
            rule = next(r for when, r in reversed(rules[key]) if when <= t)
            values = []
            for price in (hi, close):
                value = q * F(price)
                net = value * F(499, 500)
                if q < F(rule["min_amount"]) or value < F(rule["min_cost"]):
                    net = min(net, basis * F(501, 500))
                values.append(net)
            margin[index] -= values[0] - values[1]
        del bars
        require(path.stat().st_ctime_ns == stat.st_ctime_ns, "changed signal candles")

    counts = {cid: [0, 0, 0, 0] for cid in rows}
    for (cid, side), value in zip(signals, margin, strict=True):
        counts[cid][2 * side] += 1
        counts[cid][2 * side + 1] += int(value < 0)
    result: Result = {}
    for cid, row in rows.items():
        require(totals[cid] == [row["global_tp_signals"], row["venue_tp_signals"]], "TP counts")
        g, gb, v, vb = counts[cid]
        result[cid, row["period"]] = (g, gb, v, vb)
    return result


def diagnose(root: Path, rows: list[Row]) -> Result:
    """Return global High, global below, venue High, venue below for each case."""
    packets: dict[str, dict[str, Row]] = defaultdict(dict)
    for row in rows:
        name = row["packet"]
        require(Path(name).name == name and name.startswith(row["period"] + "-"), "wrong packet")
        packets[name][row["config_id"]] = row
    result: Result = {}
    folders = [root / "runs" / name for name in packets]
    if len(rows) >= 48 and len(folders) > 1:
        with ProcessPoolExecutor(max_workers=min(4, len(folders))) as pool:
            for cases in pool.map(_packet, folders, packets.values()):
                result.update(cases)
    else:
        for folder, configs in zip(folders, packets.values(), strict=True):
            result.update(_packet(folder, configs))
    require(len(result) == len(rows), "duplicate TP scenarios")
    return result
