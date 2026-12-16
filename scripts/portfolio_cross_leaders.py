"""Compose independent, calendar-aligned GRID books and reproduce the published controls."""

from __future__ import annotations

import hashlib
import itertools
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.portfolio_funding_design import packet_sources
from scripts.portfolio_funding_results import robust
from scripts.portfolio_weight_neighbors import CONTROLS, WEIGHTS, WeightedComparison
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.risk_factorial_design import configuration
from scripts.risk_factorial_report import get_bin
from scripts.run_global_tp_release import ORDERS
from scripts.run_portfolio_funding import status
from scripts.run_portfolio_funding_study import guard, store
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.run_weighted_neighbors import PARENT_SHA
from scripts.sell_days_design import bound, catalog_ids

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/grid-weighted-leaders-24m-20261215")
PUBLICATION_SHA = "1961ea256c77e73ad01ecc8cce13f5f343ff8ddfaa1418e451441c8a1f3dc1ca"
REVIEW_SHA = "2be9facf45d0df72cf8602488d37eb02972a0c17e642740ad469d71a0138979c"
MAX_CONTROL = (
    "static-07454/leg1/s10-t16-e06-g04+ps-k16-protected-fixed-venue-seats-"
    "d55-a30-cancel-ranktp1-ranked@2:1"
)
PRACTICAL = "static-00061"
SCHEDULE = (0, 2, 1, 3) * 3 + (0, 2)


def portfolio_id(books: list[str]) -> str:
    require(
        len(books) == 2 and books[0].removeprefix("2*") != books[1].removeprefix("2*"),
        "portfolio needs two distinct books",
    )
    return "cross-" + hashlib.sha256("\n".join(sorted(books)).encode()).hexdigest()[:24]


def archive() -> tuple[WeightedComparison, Row, Row, list[list[str]], Row, Row]:
    pub = run.read_json(verified(PARENT / "publication.json", PUBLICATION_SHA))
    review = run.read_json(verified(PARENT / "archive-review-receipt.json", REVIEW_SHA))
    old = run.read_json(bound(pub["study"]))
    parent = run.read_json(verified(bound(old["publication"]), PARENT_SHA))
    require(
        pub["status"] == parent["status"] == review["status"] == "VERIFIED", "unverified archive"
    )
    st = run.read_json(bound(parent["study"]))
    idx = run.read_json(bound(parent["static_index"]))
    cat = get_bin(st["catalog"])
    books = cat["books"]
    tapes = get_bin(idx["books"])
    controls = old["arms"]["controls"]
    groups = [[controls[str(g)]["leg"]] for g in range(4)]
    training = {}
    saved = get_bin(pub["results"])
    for i in range(4):
        training[f"control-leg-{i}"] = saved[CONTROLS[i // 2]]
    for packet in pub["packets"]:
        rec = run.read_json(bound(packet["native"]))
        keys = run.read_json(bound(packet["decision"]))["selected"]
        require(keys == rec["ids"], "archive native selection differs")
        data = get_bin(rec["data"])
        for key in keys:
            group = old["arms"]["proposals"][key]["group"]
            groups[group].append(key)
            training[key] = saved[f"{CONTROLS[group // 2]}/{key}@1:1"]
            books[key] = data["books"][key]
            for order in ORDERS:
                tapes[order][key] = data["tapes"][order][key]
    expected = {cid: saved[cid] for cid in CONTROLS}
    practical_pair = cat["pairs"][int(PRACTICAL.split("-")[1])]
    for ref in idx["packets"]:
        if PRACTICAL in run.read_json(Path(ref["path"]).with_suffix(".json"))["keys"]:
            expected[PRACTICAL] = get_bin(ref)[PRACTICAL]
            break
    expected[MAX_CONTROL] = get_bin(review["files"]["matched-weights.bin"])["weights"][MAX_CONTROL]
    require(
        expected[PRACTICAL]["books"] == practical_pair
        and practical_pair[1] == groups[1][0]
        and expected[MAX_CONTROL]["books"][1] == groups[3][0],
        "unexpected champion partner",
    )
    groups[0].append(practical_pair[0])
    groups[2].append(expected[MAX_CONTROL]["books"][0].removeprefix("2*"))
    roster = set(itertools.chain.from_iterable(groups))
    require(
        list(map(len, groups)) == [22, 21, 22, 21]
        and len(roster) == 86
        and all(roster <= tapes[o].keys() for o in ORDERS),
        "incomplete archive of independent books",
    )
    cmp = WeightedComparison(books, tapes, bound(old["joint"]), st["edges"])
    return cmp, old, st, groups, expected, training


def all_pairs(groups: list[list[str]]) -> list[tuple[str, str]]:
    return [
        (a, b)
        for left, right in itertools.combinations(groups, 2)
        for a, b in itertools.product(sorted(left), sorted(right))
    ]


def leaders(rows: Row) -> Row:
    scores = {
        k: s
        for k, r in rows.items()
        if (s := robust(r))["coverage"]
        and all(s[f] is not None for f in ("joint", "holding", "sells"))
    }

    def key(k: str) -> tuple[Any, ...]:
        s = scores[k]
        return -s["joint"], s["holding"], -s["sells"], k

    practical = [k for k, s in scores.items() if s["holding"] <= 7 and s["sells"] >= F(3, 10)]
    return dict(
        rp=min(scores, key=key, default=None),
        practical=min(practical, key=key, default=None),
        eligible=len(scores),
        practical_eligible=len(practical),
        reached_10=sum(s["passed"] for s in scores.values()),
    )


def verify_controls(cmp: WeightedComparison, expected: Row) -> Row:
    checked = {}
    for name, original in expected.items():
        for book in original["books"]:
            if book.startswith("2*"):
                cmp.book_key(book[2:], 2)
        row = cmp.pair(*original["books"])
        require(row == original, f"24-month control diverged: {name}")
        checked[name] = portfolio_id(row["books"])
    return checked


def source_bindings() -> Row:
    return dict(
        publication=descriptor(verified(PARENT / "publication.json", PUBLICATION_SHA)),
        review=descriptor(verified(PARENT / "archive-review-receipt.json", REVIEW_SHA)),
    )


def trial_inventory(current: Row) -> Row:
    review = run.read_json(verified(PARENT / "archive-review-receipt.json", REVIEW_SHA))["files"]
    originals = set(get_bin(review["historical-native.bin"]))
    history = get_bin(review["historical-comparisons.bin"])
    previous = get_bin(
        run.read_json(verified(PARENT / "publication.json", PUBLICATION_SHA))["results"]
    )
    matched = get_bin(review["matched-weights.bin"])["weights"]
    extra = set()

    def count(pair: list[str]) -> None:
        if not all(k in originals for k in pair):
            extra.add(portfolio_id(pair))

    for r in history["per_wallet_complete"].values():
        count(r["book"])
    for ratios in history["weights"].values():
        for r in ratios.values():
            count(r["books"])
    for cohort in (matched, previous, current):
        for r in cohort.values():
            count(r["books"])
    initial = len(originals) * (len(originals) - 1) // 2
    require(initial == 1433971, "wrong size of original equal-weight search")
    return dict(
        original_equal_weight=initial, other_distinct=len(extra), raw_trials=initial + len(extra)
    )


def design(old: Row, st: Row, cmp: WeightedComparison, training: Row) -> Row:
    known, gallery = catalog_ids()
    require(gallery == old["gallery"], "annual and two-year catalog edition changed")
    prior = run.read_json(bound(st["parent"]))
    for _, ref in packet_sources(prior, run.read_json(bound(prior["study"]))):
        known.update(get_bin(ref)["evidence"])
    known.update(cmp.books)
    controls = old["arms"]["controls"]
    # Previous observations keep their original model coordinates and family.
    proposals = {k: old["arms"]["proposals"][k] for k in training if k in old["arms"]["proposals"]}
    choices: dict[str, tuple[tuple[Any, ...], Row]] = {}
    for group in range(4):
        c = controls[str(group)]
        center = c["origin"]
        axes = (
            (14, 16, 18, 20, 22),
            (1, 2, 3, 4, 5, 6),
            (5, 6, 7, 8),
            (45, 50, 55, 60),
            (14, 21, 30),
            (3, 4, 5),
        )
        cut = cmp.books[c["leg"]]["config"]["rank_exit_v1"]["lower_tp_points"]
        for n in (1, 2, 3):
            for indices in itertools.combinations(range(6), n):
                for vals in itertools.product(*(axes[i] for i in indices)):
                    if any(v == center[i] for i, v in zip(indices, vals, strict=True)):
                        continue
                    x = center.copy()
                    for i, v in zip(indices, vals, strict=True):
                        x[i] = v
                    if abs(x[0] - center[0]) > 4 or abs(x[1] - center[1]) > 2:
                        continue
                    k, step, tp, depth, age, venue, glob = x
                    cfg = configuration(
                        (k, step, tp, depth, age), venue, cut, c["minutes"], global_tp=glob
                    )
                    cid = cfg["id"]
                    if cid in known:
                        continue
                    # Prefer simpler contrasts and ranges supported by matched trials.
                    priority = (
                        n,
                        depth not in (50, 55),
                        tp not in ((5, 6) if group == 0 else (7, 8)),
                        abs(step - (2 if group == 0 else center[1])),
                        abs(k - center[0])
                        + abs(depth - center[3]) // 5
                        + abs(tp - center[2])
                        + abs(venue - center[5]),
                        group,
                        cid,
                    )
                    if cid not in choices or priority < choices[cid][0]:
                        choices[cid] = (
                            priority,
                            dict(group=group, config=cfg, coords=x, axes=list(indices)),
                        )
    for group in range(4):
        candidates = sorted((p, r) for p, r in choices.values() if r["group"] == group)
        limit = SCHEDULE.count(group) * 10
        require(len(candidates) >= limit, "insufficient new integer settings")
        for _, r in candidates[: limit + 24]:
            proposals[r["config"]["id"]] = r
    return dict(controls=controls, proposals=proposals)


def packet_count(elapsed_seconds: float, durations: list[float]) -> int:
    require(len(durations) == 2 and min(durations) > 0, "two completed packets needed for forecast")
    # Reserve two hours for final checks. Keep equal numbers of packets in both directions.
    remaining = max(0.0, 12 * 3600 - elapsed_seconds - 2 * 3600)
    return min(len(SCHEDULE), 2 + 2 * int(remaining // sum(durations)))


def archive_phase(
    root: Path,
    cmp: WeightedComparison,
    st: Row,
    groups: list[list[str]],
    expected: Row,
    stop: Any,
) -> tuple[Row, Row]:
    study = descriptor(root / "study.json")
    anchors = verify_controls(cmp, expected)
    pairs = all_pairs(groups)
    require(len(pairs) == 2773, "wrong cross-family universe")
    packets: list[Row] = []
    rows: Row = {}
    for first in range(0, len(pairs), 64):
        guard(root, st, stop)
        batch = pairs[first : first + 64]
        path = root / "archive" / f"pairs-{first:04d}.json"
        keys = [
            portfolio_id([cmp.book_key(a, aw), cmp.book_key(b, bw)])
            for a, b in batch
            for aw, bw in WEIGHTS
        ]
        if path.exists():
            meta = run.read_json(path)
            require(meta["study"] == study and meta["keys"] == keys, "incompatible archive packet")
            part = get_bin(meta["data"])
        else:
            part = {}
            for a, b in batch:
                for row in cmp.ratios([a, b]).values():
                    part[portfolio_id(row["books"])] = row
            data = store(path.with_suffix(".bin"), part)
            freeze(path, dict(study=study, keys=keys, data=data))
        require(
            list(part) == keys and not rows.keys() & part.keys(),
            "duplicate or missing archived portfolio",
        )
        rows.update(part)
        packets.append(descriptor(path))
        status(
            root,
            "run",
            "COMBINING_ARCHIVED_FILLS",
            verified_portfolios=len(rows),
            archive_total=8319,
        )
    require(len(rows) == 8319, "incomplete archive coverage")
    for name, key in anchors.items():
        require(
            rows[key]["orders"] == expected[name]["orders"], f"published control mismatch: {name}"
        )
    receipt = dict(
        schema="grid-archived-cross-portfolios-v1",
        study=study,
        sources=source_bindings(),
        status="VERIFIED",
        packets=packets,
        portfolios=len(rows),
        controls=anchors,
        winners=leaders(rows),
    )
    freeze(root / "archive-publication.json", receipt)
    return rows, anchors
