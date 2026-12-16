"""Paired local search around two equally weighted, observed two-year controls."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from fractions import Fraction
from itertools import product
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT
from scripts.risk_factorial_design import base_of, configuration
from scripts.run_tp_exit_repricing import descriptor

Row = dict[str, Any]
PACKET = 64
HOURS = 20
PERIOD = "2024-11-01 — 2026-10-31"
AXES = (
    (10, 12, 14, 16, 18, 20),  # top K
    (1, 2, 3, 4, 5, 6),  # BUY spacing
    (4, 5, 6, 7, 8, 9),  # coin TP
    (40, 45, 50, 55, 60),  # BUY depth
    (14, 21, 30, 45),  # maximum age for additions
    (3, 4, 5),  # exchange TP
    (1, 2, 3),  # global TP
)


def bound(ref: Row) -> Path:
    return verified(Path(ref["path"]), ref["sha256"])


def catalog_ids() -> tuple[set[str], Row]:
    edition = run.read_json(DEFAULT)["edition"]
    ref = DEFAULT.parent / edition / "manifest.json"
    meta = run.read_json(verified(ref, edition))
    require(meta["status"] == "VERIFIED", "catalog edition is incomplete")
    index = verified(ref.parent / "index.sqlite", meta["files"]["index.sqlite"])
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        ids = {
            row[0]
            for row in db.execute(
                "select cid from cases where pairs=5212 and period=? "
                "and price_order in ('ohlc','olhc') group by cid "
                "having count(distinct price_order)=2",
                (PERIOD,),
            )
        }
    return ids, descriptor(ref)


def terms(c: Row) -> list[int]:
    return [*base_of(c), int(Fraction(c["exchange_tp_pct"])), int(Fraction(c["global_tp_pct"]))]


def case(coords: list[int], anchor: Row) -> Row:
    k, step, tp, depth, age, venue, global_tp = coords
    return configuration(
        (k, step, tp, depth, age),
        venue,
        anchor["configuration"]["rank_exit_v1"]["lower_tp_points"],
        anchor["selection_review_minutes"],
        global_tp=global_tp,
    )


def candidates(anchor: Row, leading: Row, known: set[str]) -> list[list[int]]:
    center = terms(anchor["configuration"])
    require(case(center, anchor) == anchor["configuration"], "control terms differ")
    saved = leading["choices"]
    priority = {r["config"]: i for i, r in enumerate(saved)}
    require(
        len(saved) == len(priority)
        and all(case([*r["base"], *center[-2:]], anchor)["id"] == r["config"] for r in saved),
        "GP proposals do not match this control",
    )
    origin = [axis.index(val) for val, axis in zip(center, AXES, strict=True)]
    ranked = []
    for indices in product(*(range(len(axis)) for axis in AXES)):
        dist = [abs(i - j) for i, j in zip(indices, origin, strict=True)]
        changed = sum(d > 0 for d in dist)
        if not 1 <= changed <= 3:
            continue
        coords = [axis[i] for axis, i in zip(AXES, indices, strict=True)]
        cid = case(coords, anchor)["id"]
        if cid not in known:
            ranked.append(
                ((priority.get(cid, len(priority)), changed, max(dist), sum(dist), cid), coords)
            )
    ranked.sort()
    return [coords for _, coords in ranked]


def per_family(seconds_a: float, seconds_b: float, available: int) -> int:
    """Set the number of configurations once. Elapsed wall-clock time is never a stop rule."""
    require(
        available >= PACKET and all(math.isfinite(v) and v > 0 for v in (seconds_a, seconds_b)),
        "missing valid paired packet times or configurations",
    )
    count = int(HOURS * 3600 * PACKET / (seconds_a + seconds_b))
    return min(available, max(PACKET, count // 16 * 16))
