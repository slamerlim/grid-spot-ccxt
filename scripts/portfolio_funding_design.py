"""Select independent GRID books from immutable two-year results and bound their joint funding."""

from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import defaultdict
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.risk_factorial_report import get_bin
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_portfolio_tp import controls
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.sell_days_design import bound
from scripts.tp_adaptive_panel import VENUES, source_frames

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/grid-portfolio-tp-24m-ytUgfo7Z")
PARENT_SHA = "09ccd36fa33facd3ed24f4236ba15581ad83cae1cda79a27659ddd58d8b68487"
PRIMARY, ORDINARY = [c["id"] for c in controls()]
PARTNERS = (
    ORDINARY,
    "s08-t10-e06-g04+ps-k10-protected-fixed-venue-seats-d50-a30-cancel-ranktp1-ranked-r120",
    "s06-t12-e06-g04+ps-k12-protected-fixed-venue-seats-d40-a30-cancel-ranktp1-ranked",
    "s10-t16-e06-g04+ps-k16-protected-fixed-venue-seats-d60-a30-cancel-ranktp1-ranked",
)
PRIORITY = (
    (
        "s04-t10-e06-g04+ps-k18-protected-fixed-venue-seats-d60-a30-cancel-ranktp1-ranked-r120",
        "s04-t10-e08-g04+ps-k16-protected-fixed-venue-seats-d60-a21-cancel-ranktp0-ranked-r120",
    ),
    (
        "s10-t16-e06-g04+ps-k16-protected-fixed-venue-seats-d60-a30-cancel-ranktp1-ranked",
        "s12-t16-e06-g04+ps-k16-protected-fixed-venue-seats-d55-a30-cancel-ranktp1-ranked",
    ),
)


def packet_sources(pub: Row, st: Row) -> list[tuple[Path, Row]]:
    direct = [(PARENT, run.read_json(bound(ref))["data"]) for ref in pub["packets"]]
    parent_path = bound(st["parent"])
    rank = run.read_json(parent_path)
    sell_path = bound(run.read_json(bound(rank["study"]))["previous"])
    sell = run.read_json(sell_path)
    risk = run.read_json(bound(run.read_json(bound(sell["study"]))["previous"]))
    for path, key, name in ((parent_path, rank, "packet_results"), (sell_path, sell, "packets")):
        direct.extend((path.parent, ref) for ref in get_bin(key["comparison"])[name])
    for wave in get_bin(risk["result"])["waves"].values():
        wp = bound(run.read_json(bound(wave))["publication"])
        comp = read_binary(wp.parent / "comparison.bin", run.read_json(wp)["results_sha256"])
        direct.extend((wp.parent, ref) for ref in comp["packets"])
    return direct


def month_edges(rows: list[Row], end: int) -> list[int]:
    return [
        int(datetime.strptime(m["month"], "%Y-%m").replace(tzinfo=UTC).timestamp()) * 1000
        for m in rows
    ] + [end]


def venue_spent(frame: Row, edges: list[int]) -> list[list[list[str]]]:
    by = {v["venue"]: v["monthly"] for v in frame["performance"]["venues"]}
    peaks, closes = [], []
    for v in VENUES:
        rows = {bisect_right(edges, m["start_ms"]) - 1: m for m in by[v]}
        require(
            len(rows) == len(by[v]) and all(0 <= i < len(edges) - 1 for i in rows),
            "invalid venue calendar",
        )
        peak, close, last = [], [], "0"
        for i in range(len(edges) - 1):
            if i in rows:
                m = rows[i]
                require(F(m["spent_open"]) == F(last), "monthly spent discontinuity")
                last = m["spent"]
                peak.append(m["peak_spent"])
            else:
                peak.append(last)
            close.append(last)
        total = next(s for s in frame["venues"] if s["venue"] == v)
        require(max(map(F, peak)) == F(total["peak_spent"]), "venue peak differs")
        peaks.append(peak)
        closes.append(close)
    # MessagePack decodes an array as a list. Keep fresh and archived controls identical.
    return [peaks, closes]


def feasible(names: list[str], months: Row, funds: Row) -> list[list[str]]:
    # Directed bounds enclose every exact positive candidate. Recheck the threshold
    # in Fraction before accepting it. A rejected float upper bound is conservative.
    shape = (len(names), len(ORDERS), len(VENUES), 24)
    peaks = np.empty(shape)
    closes = np.empty(shape)
    gains = np.empty((len(names), 2))
    masks: list[list[int]] = []
    for i, k in enumerate(names):
        mask = []
        for j, o in enumerate(ORDERS):
            p, c = funds[k][o]
            peaks[i, j] = [[float(F(t)) for t in row] for row in p]
            closes[i, j] = [[float(F(t)) for t in row] for row in c]
            gains[i, j] = float(sum(F(m["rp"]) for m in months[k][o]))
            mask.append(
                sum(
                    1 << (7 * a + b)
                    for a, m in enumerate(months[k][o])
                    for b in range(7)
                    if m["buys"][b] + m["sells"][b]
                )
            )
        masks.append(mask)
    exact_peak = {
        k: {o: [max(map(F, row)) for row in funds[k][o][0]] for o in ORDERS} for k in names
    }
    exact_close = {
        k: {o: [list(map(F, row)) for row in funds[k][o][1]] for o in ORDERS} for k in names
    }
    exact_gain = {k: {o: sum(F(m["rp"]) for m in months[k][o]) for o in ORDERS} for k in names}
    peak = np.nextafter(peaks.max(3), -np.inf)
    closes = np.nextafter(closes, -np.inf)
    gains = np.nextafter(gains, np.inf)
    answer = []
    for i, k in enumerate(names[:-1]):
        tail = slice(i + 1, None)
        end_cost = np.nextafter(closes[i] + closes[tail], -np.inf).max(3)
        per_venue = np.maximum(np.maximum(peak[i], peak[tail]), end_cost)
        reserve = np.zeros_like(gains[tail])
        for v in range(len(VENUES)):
            reserve = np.nextafter(reserve + per_venue[:, :, v], -np.inf)
        potential = np.nextafter(gains[i] + gains[tail], np.inf) >= np.nextafter(
            2.4 * reserve, -np.inf
        )
        for j in map(int, np.flatnonzero(potential.all(1)) + i + 1):
            h = names[j]
            if not all((masks[i][b] | masks[j][b]).bit_count() == 150 for b in range(2)):
                continue
            for o in ORDERS:
                lower = sum(
                    max(a, b, max(x + y for x, y in zip(c, d, strict=True)))
                    for a, b, c, d in zip(
                        exact_peak[k][o],
                        exact_peak[h][o],
                        exact_close[k][o],
                        exact_close[h][o],
                        strict=True,
                    )
                )
                if 100 * (exact_gain[k][o] + exact_gain[h][o]) < 240 * lower:
                    break
            else:
                answer.append([k, h])
    return answer


def prepare(root: Path) -> None:
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    st = run.read_json(bound(pub["study"]))
    groups: dict[tuple[Path, str, str], set[str]] = defaultdict(set)
    history: Row = {}
    evidence: Row = {}
    funds: Row = {}
    cases: Row = {}
    for directory, ref in packet_sources(pub, st):
        d = get_bin(ref)
        for k, os in d["evidence"].items():
            if k in history:
                require(history[k] == d["monthly"][k], "conflicting archived observations")
                continue
            history[k] = d["monthly"][k]
            evidence[k] = {}
            funds[k] = {}
            for o in ORDERS:
                entry = os[o]
                groups[directory, entry["group"], entry["receipt_sha256"]].add(k)
                evidence[k][o] = dict(root=str(directory), **entry)
    edges = month_edges(history[PRIMARY]["ohlc"], st["window"][1])
    require(len(edges) == 25 and len(history) == 1694, "changed paired archive")
    for (folder, group, sha), keys in groups.items():
        receipt = run.read_json(verified(folder / "runs" / group / "verified.json", sha))
        ex = receipt["execution"]
        plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
        o = group.rsplit("/", 1)[1]
        require(plan["intraminute_order_v1"].lower() == o, "wrong scenario")
        for row in plan["configurations"]:
            k = row["id"]
            if k in keys:
                cfg = {s: v for s, v in row.items() if s != "record_portfolio_phases_v1"}
                item = dict(config=cfg, minutes=plan["selection_review_minutes"])
                require(cases.setdefault(k, item) == item, "incompatible archived terms")
        found = set()
        for frame in source_frames(folder, group, sha):
            k = frame["id"]
            if k in keys:
                ev = evidence[k][o]
                require(
                    k not in found
                    and (ev["trade_hash"], ev["pairs"])
                    == (frame["trade_hash"], frame["pair_fingerprint"]),
                    "changed archived fills",
                )
                funds[k][o] = venue_spent(frame, edges)
                found.add(k)
        require(found == keys, "missing archived source frames")
    pairs = feasible(sorted(history), history, funds)
    wanted = {k for pair in pairs for k in pair}
    require(
        len(pairs) == 11317 and len(wanted) == 361 and all(sorted(p) in pairs for p in PRIORITY),
        f"candidate screen changed: {len(pairs)} pairs, {len(wanted)} books",
    )
    material = sorted(wanted | {PRIMARY, *PARTNERS})
    roster = root / "roster.bin"
    save_binary(
        roster,
        dict(
            pairs=pairs,
            books={
                k: dict(**cases[k], monthly=history[k], evidence=evidence[k], venue_spent=funds[k])
                for k in material
            },
        ),
    )
    freeze(
        root / "study.json",
        dict(
            schema="grid-two-book-seven-venues-v1",
            parent=descriptor(PARENT / "publication.json"),
            catalog=descriptor(roster),
            window=st["window"],
            records=st["records"],
            daily_coverage=st["daily_coverage"],
            references=st["references"],
            binary=st["binary"],
            input_study=st["input_study"],
            input_evidence=pub["final_sources"],
            limits=st["limits"],
            edges=edges,
            archive_cases=len(history),
            screened=len(history) * (len(history) - 1) // 2,
            eligible=len(pairs),
            required_books=len(wanted),
            primary=PRIMARY,
            partners=list(PARTNERS),
            priority=list(map(list, PRIORITY)),
            folds=[12, 15, 18, 21],
            seed=20261213,
            objectives=[
                "100*net_RP/months/global_peak_spent",
                "100*net_RP/months/sum_venue_peak_spent",
            ],
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    prepare(parser.parse_args().root.resolve())
