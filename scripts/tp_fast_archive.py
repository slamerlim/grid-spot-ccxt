"""Compare saved trajectories on matching windows, universes and paired price orders."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_gallery import DEFAULT, Gallery, decode_curve
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_tp_fast import PARENT, PARENT_SHA
from scripts.run_tp_minute import freeze

TWO_YEARS = "2024-11-01 — 2026-10-31"
Row = dict[str, Any]


def archive_overview(
    root: Path, cover: Row, *, parent: Path = PARENT, parent_sha: str = PARENT_SHA
) -> Row:
    verified_parent = run.sha256(parent / "publication.json")
    receipt = run.read_json(parent / "streamlit-publication.json")
    require(
        receipt["status"] == "VERIFIED"
        and verified_parent == receipt["publication_sha256"] == parent_sha,
        "unbound parent gallery",
    )
    gallery = Gallery(DEFAULT, edition=receipt["edition"])
    groups: dict[tuple[str, str, str, str, int], Row] = defaultdict(dict)
    available = {
        v: {m for m, r in zip(cover["months"], rows, strict=True) if r[0]}
        for v, rows in cover["venues"].items()
    }
    periods: Counter[str] = Counter()
    studies: set[str] = set()
    counts: Counter[str] = Counter()
    full: list[Row] = []
    strongest: dict[str, Row] = {}
    with closing(gallery.connect()) as db:

        @lru_cache(maxsize=8000)
        def traded(curve: int) -> tuple[tuple[str, int, int], ...]:
            out = []
            for point in decode_curve(gallery.blob(db, curve)):
                b, s = point["buys"], point["sells"]
                require(
                    b is not None and s is not None and b == int(b) and s == int(s),
                    "invalid monthly trades",
                )
                out.append(
                    (
                        datetime.fromtimestamp(point["ms"] / 1000, UTC).strftime("%Y-%m"),
                        int(b),
                        int(s),
                    )
                )
            return tuple(out)

        for r in db.execute(
            "select * from cases where study != ? order by study,scenario,cid", (root.name,)
        ):
            period, roster = r["period"], r["pairs"]
            periods[period] += 1
            studies.add(r["study"])
            scenario, sep, order = r["scenario"].rpartition("/")
            if not sep or order != r["price_order"] or order not in ORDERS:
                counts["unpaired_format"] += 1
                continue
            key = r["study"], scenario, r["cid"], period, roster
            require(order not in groups[key], "repeated historical trajectory")
            groups[key][order] = r
        for (study, scenario, cid, period, roster), rows in groups.items():
            if set(rows) != set(ORDERS):
                counts["single_order"] += len(rows)
                continue
            if any(r["rp"] is None for r in rows.values()):
                counts["no_period_ratio"] += 1
                continue
            # The cards store the signed rational RP, the required peak and the exact quotient.
            per_order: Row = {}
            for order in ORDERS:
                record = rows[order]
                c = gallery.blob(db, record["card"])
                stats = c["scopes"]["total"]["stats"]
                score = F(stats["monthly_rp_pct"])
                per_order[order] = {"rp_pct": str(score), "uid": record["uid"]}
                if period != TWO_YEARS or roster != 5212:
                    continue
                require(
                    score == 100 * F(stats["rp"]) / 24 / F(stats["spent_max"]),
                    "archived RP denominator differs",
                )
                require(set(c["scopes"]) == {"total", *available}, "historical venues differ")
                activity = 0
                for venue, mask in available.items():
                    scope = c["scopes"][venue]
                    ms = traded(scope["curve"]) if scope["curve"] else ()
                    active = {m for m, b, s in ms if b or s}
                    require(
                        active <= mask
                        and sum(b for _, b, _ in ms) == scope["stats"]["buy_count"]
                        and sum(s for _, _, s in ms) == scope["stats"]["sell_count"],
                        "archive activity not bound to data",
                    )
                    activity += len(active)
                per_order[order]["active"] = activity
            floor = min(F(s["rp_pct"]) for s in per_order.values())
            row = dict(
                study=study, scenario=scenario, id=cid, orders=per_order, rp_floor=str(floor)
            )
            cohort = f"{period} · {roster}"
            if cohort not in strongest or F(strongest[cohort]["rp_floor"]) < floor:
                strongest[cohort] = row
            if period == TWO_YEARS and roster == 5212:
                row["coverage_floor"] = min(s["active"] for s in per_order.values())
                full.append(row)
    return dict(
        edition=gallery.directory.name,
        trajectories=sum(periods.values()),
        studies=len(studies),
        periods=dict(periods),
        omitted=dict(counts),
        best_by_window_roster=strongest,
        paired_two_year=sorted(full, key=lambda r: -F(r["rp_floor"])),
    )


def freeze_archive(
    root: Path, cover: Row, *, parent: Path = PARENT, parent_sha: str = PARENT_SHA
) -> Row:
    stamp = root / "historical-comparison.json"
    if stamp.exists():
        existing = run.read_json(stamp)
        receipt = run.read_json(parent / "streamlit-publication.json")
        require(
            run.sha256(parent / "publication.json") == receipt["publication_sha256"] == parent_sha
            and receipt["status"] == "VERIFIED"
            and existing["edition"] == receipt["edition"],
            "historical catalog belongs to another study",
        )
        return existing
    row = archive_overview(root, cover, parent=parent, parent_sha=parent_sha)
    path = root / "historical-comparison.bin"
    save_binary(path, row)
    return freeze(
        stamp,
        dict(
            sha256=run.sha256(path),
            edition=row["edition"],
            trajectories=row["trajectories"],
            studies=row["studies"],
            paired=len(row["paired_two_year"]),
        ),
    )
