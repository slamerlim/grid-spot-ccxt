"""Recover smaller-universe annual winners from local receipts and content-addressed recipes."""

from __future__ import annotations

import hashlib
import json
import re
import zlib
from collections.abc import Iterator
from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

import msgpack

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS
from scripts.run_tp_exit_repricing import descriptor
from scripts.tp_sell_roster import RUNS

Row = dict[str, Any]
LOCAL = Path("/tmp/grid-rp-percent-20261201-LHu2T1OF")
SWITCHES = ("research_profile_timing_v1", "research_special_tp_v1", "research_profile_grid_v1")


def original_digest(row: Row) -> str:
    # Same identity used by the archived funding_trials.signature / fee_trials.signature.
    d = {k: v for k, v in row.items() if k not in ("id", *SWITCHES)}
    for k in (
        "step_pct",
        "tp_pct",
        "exchange_tp_pct",
        "global_tp_pct",
        "grid_depth_pct",
        "stale_initial_position_tp_pct",
        "stale_first_buy_depth_pct",
    ):
        if d.get(k) is not None:
            d[k] = str(F(d[k]))
    if "mature_global_tp_v1" in d:
        g = d["mature_global_tp_v1"]
        d["mature_global_tp_v1"] = dict(g, tp_pct=str(F(g["tp_pct"])))
    return hashlib.sha256(
        json.dumps(d, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:20]


def changes(c: Row) -> Iterator[Row]:
    # Historical candidate fields only. A reconstructed recipe is usable exclusively
    # if its canonical digest matches the archived winner's identifier.
    for k, vs in (
        ("second_buy_min_gap_half_v1", [None, *range(1, 25)]),
        ("slow_third_buy_days", range(0, 15)),
        ("slow_third_buy_pause_days", range(1, 22)),
        ("stale_initial_position_tp_pct", ["4", "5", "6", "7", "7.5", "8", "8.5", "9", "10"]),
        ("grid_depth_pct", ["45", "50", "55", "60"]),
        (
            "holding_tp_cap_v1",
            [
                dict(days=n, tp_half=h)
                for n, h in product((14, 21, 28, 35, 42, 49, 56), range(2, 17))
            ],
        ),
        (
            "position_tier_tp_v1",
            [dict(after_buys=n, tp_half=h) for n, h in product((2, 3, 4), range(2, 21))],
        ),
        (
            "weekly_first_buy_v1",
            [
                dict(fall_bps=f, ordinary_half=o, fall_half=falling)
                for f, o, falling in product(
                    (300, 800, 1400),
                    (6, 12, 18, 24, 30, 36, 42, 45, 48, 54),
                    (18, 30, 42, 45, 50, 56, 64, 72),
                )
            ],
        ),
    ):
        for v in vs:
            d = dict(c)
            if v is None:
                d.pop(k, None)
            else:
                d[k] = v
            yield d
    plain = {k: v for k, v in c.items() if k != "weekly_first_buy_v1"}
    for threshold, quiet, active in product(
        (350, 500, 650), (5, 10, 16, 22, 30, 38, 45, 52), (8, 16, 24, 32, 40, 45, 52, 60, 72)
    ):
        yield dict(
            plain,
            volatility_first_buy_v1=dict(
                threshold_bps=threshold, quiet_half=quiet, active_half=active
            ),
        )
    for distance in (6, 12, 20, 30, 38, 45, 52):
        yield dict(plain, first_buy_distance_half_v1=distance)


def matrix_cfg(cid: str, model: str, settings: Row) -> Row:
    m = re.fullmatch(r"s(\d+)-t(\d+)-e(\d+)-g(\d+)(?:-d(\d+))?", cid)
    require(m is not None, "legacy matrix id lacks a recipe")
    assert m
    s, t, e, g, d = m.groups()
    cfg = dict(
        id=cid,
        step_pct=str(int(s) / 2),
        tp_pct=str(int(t) / 2),
        exchange_tp_pct=str(int(e) / 2),
        global_tp_pct=str(int(g) / 2),
        grid_depth_pct=d or "60",
    )
    if model != "baseline":
        return dict(cfg, id=cid + "+" + model, portfolio_selection_v1=settings)
    return cfg


def exact_paths(rows: list[list[Any]]) -> Row:
    out = {}
    for order, a in zip(ORDERS, rows, strict=True):
        require(F(a[0]) == 100 * F(a[1]) / 12 / F(a[2]), "legacy signed RP differs")
        out[order] = dict(pct=str(F(a[0])), rp=a[1], peak=a[2], trade_hash=a[-1])
    return out


def transfers(nominations: list[Row]) -> tuple[list[tuple[Row, Row, Row]], Row]:
    strict = next(r for r in nominations if r["pairs"] == 109)
    published = run.read_json(
        verified(Path(strict["publication"]["path"]), strict["publication"]["sha256"])
    )
    strict_cfg = published["leader_parameters"]
    require(original_digest(strict_cfg) == strict_cfg["id"].split("-")[1], "strict recipe identity")
    known = {strict_cfg["id"]: strict_cfg}
    collected: list[tuple[Row, Row, Row]] = []
    missing: Row = {}

    def add(
        file: Path, cid: str, paths: Row, cfg: Row, flags: Row, scenario: str = "annual"
    ) -> None:
        collected.append(
            (
                dict(
                    study=str(file.parent.relative_to(RUNS)),
                    scenario=scenario,
                    pairs=109,
                    cid=cid,
                    paths=paths,
                    publication=descriptor(file),
                    winner=True,
                    at_target=False,
                ),
                cfg,
                flags,
            )
        )

    def signed_summary(root: Path) -> Row:
        stamp = run.read_json(root / "receipt.json")
        fields = next(stamp[k] for k in ("sha256", "files", "files_sha256") if k in stamp)
        return run.read_json(verified(root / "summary.json", fields["summary.json"]))

    rc = next(RUNS.glob("grid-risk-36-net-fees-*/annual-net-rp-over-peak"))
    ar = signed_summary(rc)
    require("annual simultaneous peak spent" in ar["formula"], "older fee denominator differs")
    scores = ar["all_policies"]
    best = max(min(map(F, row["scores"])) for row in scores.values())
    for model, row in scores.items():
        if min(map(F, row["scores"])) == best:
            cid = row["id"]
            cfg = matrix_cfg(cid, model, ar["policy_params"].get(model, {}))
            detail = ar["leaders_detailed"][cid + "|" + model]
            paths = exact_paths([detail[o]["values"] for o in ORDERS])
            add(rc / "receipt.json", cfg["id"], paths, cfg, {})
    r = next(RUNS.glob("grid-hourly-selection-pure-rp-*"))
    sm = signed_summary(r)
    best = max(min(map(F, row[1])) for row in sm["arms"].values())
    for label, v in sm["top"]:
        if min(map(F, v)) != best:
            continue
        cid, model = label.split("|")
        cfg = matrix_cfg(
            cid, model, {"top_k": int(model[1:3]), "score": "protected", "weight": "fixed"}
        )
        require(model == "k01-pf", "unknown small-universe ranking model")
        add(r / "receipt.json", cfg["id"], exact_paths(sm["details"][label]["risk"]), cfg, {})
    r = next(RUNS.glob("grid-risk-portfolio-rung-refine-*"))
    sm = signed_summary(r)
    c = sm["best_config"]
    require(c["id"] == sm["rank"][0] == sm["winner"], "unproven rung winner")
    add(
        r / "receipt.json",
        c["id"],
        {o: dict(pct=x) for o, x in sm["rates"][c["id"]].items()},
        c,
        dict(selection_control_v1=True),
    )
    folders = sorted(
        next(RUNS.glob("grid-rp-percent-annual-*")).glob("all-pairs/annual-rp-*/receipt.json")
    )
    folders += sorted(RUNS.glob("grid-*20261202-*/receipt.json"))
    folders += sorted(RUNS.glob("grid-*20261202-*/*/receipt.json"))
    pending: list[tuple[Path, str, Row, bool]] = []
    for file in folders:
        if file.parent == r:
            continue
        receipt = run.read_json(file)
        src = file.parent.name
        if src.startswith("annual-rp-") and "study" in receipt:
            h = receipt["study"]
            require(
                h["approved_pairs"] == 109
                and h["first"] == "2025-11"
                and h["last"] == "2026-10"
                and h["metric"]
                == "100 * (annual net realized RP / 12) / annual peak of simultaneous open spent",
                "unmatched archived RP experiment",
            )
            # Restored numerical records must match the original receipt byte-for-byte.
            blob = LOCAL / src / "results.bin"
            if blob.is_file():
                packed = msgpack.unpackb(
                    zlib.decompress(
                        verified(blob, receipt["files_sha256"]["results.bin"]).read_bytes()
                    ),
                    raw=False,
                )
                require(packed["summary"] == h, "legacy results and receipt differ")
                # The original top20 has deterministic descending order. Inspect all rows,
                # including every tie at the first score.
                known_best = next(values for name, values in packed["rows"] if name == h["winner"])
                maxscore = min(F(a[0]) for a in known_best)
                for name, values in packed["rows"]:
                    if not all(a is not None and a[0] is not None for a in values):
                        continue
                    score = min(F(a[0]) for a in values)
                    require(score <= maxscore, "unseen higher legacy score")
                    if score == maxscore:
                        cid, model = name.split("|")
                        require(model == "baseline", "unexpected mixed risk recipe")
                        pending.append((file, cid, exact_paths(values), False))
            else:
                pending.append((file, h["winner"].split("|")[0], {}, False))
            continue
        sm = signed_summary(file.parent) if (file.parent / "summary.json").is_file() else {}
        name = str(file.parent.relative_to(RUNS))
        winner = (
            receipt.get("winner_config")
            or sm.get("winning_id")
            or receipt.get("winner")
            or sm.get("winner")
            or sm.get("best")
        )
        if isinstance(winner, list):
            winner = winner[0]
        if not winner and sm.get("rank"):
            winner = sm["rank"][0]
        if src.startswith("grid-risk-annual-split"):
            # The annual rules in this document are also verified in the 36-model archive.
            for label, choice in receipt["selected"].items():
                if not label.endswith("по году"):
                    continue
                cid, model = choice.split("|")
                cfg = matrix_cfg(cid, model, ar["policy_params"].get(model, {}))
                detail = ar["leaders_detailed"][choice]
                add(
                    file,
                    cfg["id"],
                    exact_paths([detail[o]["values"] for o in ORDERS]),
                    cfg,
                    {},
                    label,
                )
            continue
        if src.startswith("grid-late-buy-timing") and winner == "1_9":
            # Same baseline is explicitly bound by the subsequent TP study.
            winner = signed_summary(next(RUNS.glob("grid-pause9-special-tp-age-*")))["control"]
        if not isinstance(winner, str) or not winner.startswith(("rp-", "fee-")):
            if any(
                k in receipt
                for k in (
                    "ranked_by_smaller_monthly_RP_over_annual_spent_pct",
                    "winner",
                    "winner_config",
                )
            ):
                missing[name] = dict(
                    receipt=descriptor(file),
                    winner=winner,
                    reason="full winning recipe is absent from the receipt",
                )
            continue
        distinct = src.startswith(
            ("grid-strict-", "grid-distinct-float", "grid-conservative-crossings")
        )
        paths = strict["paths"] if distinct and winner == strict_cfg["id"] else {}
        pending.append((file, winner, paths, distinct))
    targets = {cid.split("-")[1]: cid for _, cid, _, _ in pending}
    donors = [strict_cfg, c]
    scratch = Path("/tmp/grid-paired-gates-Nk5ISc0a/parameters.bin")
    if scratch.is_file():
        obj = msgpack.unpackb(scratch.read_bytes(), raw=False)
        donors += [
            a
            for a in obj["groups"]["shortlist"]
            if a["id"].startswith(("rp-", "fee-")) and original_digest(a) == a["id"].split("-")[1]
        ]
    # Repeat only from new confirmed winners. Exact IDs bind every trade-relevant field.
    while donors:
        found = []
        for donor in donors:
            for alt in (donor, *changes(donor)):
                cid = targets.get(original_digest(alt))
                if cid is None or cid in known:
                    continue
                cfg = dict(alt, id=cid)
                if F(cfg["stale_initial_position_tp_pct"]) > 4:
                    cfg["research_special_tp_v1"] = True
                known[cid] = cfg
                found.append(cfg)
        donors = found
    for file, cid, paths, distinct in pending:
        if cid not in known:
            missing[str(file.parent.relative_to(RUNS))] = dict(
                winner=cid,
                receipt=descriptor(file),
                reason="archived winner has no recoverable matching parameter digest",
            )
            continue
        flags: Row = dict(selection_control_v1=True)
        if distinct:
            flags["fill_crossing_v1"] = "distinct_float32"
        add(file, cid, paths, known[cid], flags)
    return collected, missing
