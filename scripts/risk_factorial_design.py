"""Frozen two-year rank-risk factorial and first-year-only sequential design."""

from __future__ import annotations

from fractions import Fraction
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS
from scripts.run_tp_buy_grace import PARENT, PARENT_SHA, parent_data
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.run_turnover_days import PARENT as RANK
from scripts.run_turnover_days import PARENT_SHA as RANK_SHA
from scripts.run_turnover_days import SEED, first_year
from scripts.tp_adaptive_model import InsufficientEvidence, improvement, predict

Row = dict[str, Any]
Base = tuple[int, int, int, int, int]
BASES: tuple[Base, ...] = tuple(
    product((10, 12, 14, 16), (2, 3, 4, 5), (5, 6, 7, 8), (35, 40, 45, 50), (14, 30))
)
MODES = tuple(product((3, 4), (0, 1), (60, 120)))
REF = (4, 0, 60)
CONTROL: Base = (12, 4, 6, 40, 30)
GRACE = PARENT.parent / "tp-buy-grace-24m-20261211"
GRACE_SHA = "9c3a86e4a3029dab47e6cd6a2fba12b8a6fc5f1b742ae48e0f9ee14c32e2aaac"
PARENTS = ((RANK, RANK_SHA), (PARENT, PARENT_SHA), (GRACE, GRACE_SHA))


def configuration(b: Base, venue: int, cut: int, minutes: int, *, global_tp: int = 2) -> Row:
    k, step, tp, depth, age = b
    cid = (
        f"s{2 * step:02d}-t{2 * tp:02d}-e{2 * venue:02d}-g{2 * global_tp:02d}"
        f"+ps-k{k}-protected-fixed-venue-seats"
        f"-d{depth}-a{age}-cancel-ranktp{cut}-ranked"
    )
    return dict(
        id=cid if minutes == 60 else cid + "-r120",
        step_pct=f"{step}.0",
        tp_pct=f"{tp}.0",
        exchange_tp_pct=f"{venue}.0",
        global_tp_pct=f"{global_tp}.0",
        grid_depth_pct=str(depth),
        portfolio_selection_v1=dict(top_k=k, score="protected", weight="fixed", one_per_venue=True),
        addition_age_v1=dict(days=age, resting_buy="cancel"),
        rank_exit_v1=dict(lower_tp_points=cut, resting_buy="ranked"),
    )


def base_of(c: Row) -> Base:
    return (
        c["portfolio_selection_v1"]["top_k"],
        int(Fraction(c["step_pct"])),
        int(Fraction(c["tp_pct"])),
        int(c["grid_depth_pct"]),
        c["addition_age_v1"]["days"],
    )


def reference_id(b: Base) -> str:
    return str(configuration(b, *REF)["id"])


def historical() -> tuple[Row, Row]:
    controls: Row = {}
    training: Row = {}
    for root, digest in PARENTS:
        pub, old = parent_data(root, digest)
        for cid, cfg in old["configs"].items():
            if cfg.get("rank_exit_v1", {}).get("resting_buy") != "ranked":
                continue
            b = base_of(cfg)
            cut = cfg["rank_exit_v1"]["lower_tp_points"]
            venue = int(Fraction(cfg["exchange_tp_pct"]))
            if b not in BASES or (venue, cut, 60) not in MODES:
                continue
            require(cfg == configuration(b, venue, cut, 60), "different historical rule")
            proofs = {}
            for o in ORDERS:
                evidence = old["evidence"][cid][o]
                key = evidence["group"]
                if pub["groups"].get(key) == evidence["receipt_sha256"]:
                    stamp = root / "runs" / key / "verified.json"
                    proofs[o] = descriptor(verified(stamp, evidence["receipt_sha256"]))
            if proofs:
                require(set(proofs) == set(ORDERS), "partial control provenance")
                controls[cid] = dict(config=cfg, receipts=proofs, daily_masks=root != RANK)
            if (venue, cut, 60) == REF:
                training[cid] = {o: old["monthly"][cid][o][:12] for o in ORDERS}
    require(
        len(controls) == 15
        and sum(c["daily_masks"] for c in controls.values()) == 13
        and len(training) == 8
        and first_year(training),
        "historical roster differs",
    )
    return controls, training


def choose(history: Row, done: set[Base], controls: Row, wave: int) -> Row:
    require(
        first_year(history) and len(done) == (wave - 1) * 32 and 1 <= wave <= 16,
        "unexpected wave or training calendar",
    )
    ids = [reference_id(b) for b in BASES]
    coords = np.array(BASES, dtype=float)
    coords = (coords - coords.min(axis=0)) / np.ptp(coords, axis=0)
    available = [i for i, b in enumerate(BASES) if b not in done]
    selected: list[int] = []
    if wave == 1:
        forced = [base_of(c["config"]) for c in controls.values()]
        forced += [(k, s, 6, 40, 30) for k in (12, 14) for s in (3, 4)]
        forced += [(14, 4, 5, 50, 30), (12, 3, 5, 50, 30)]
        selected = list(dict.fromkeys(BASES.index(p) for p in forced))
    required_count = len(selected)
    require(required_count < 32, "anchor bases exceed wave")
    gp_slots = (32 - required_count) // 2
    method = "paired hierarchical Matern GP, constrained expected hypervolume improvement"
    acquisition: Row = {}
    length = None
    reason = None
    seed = SEED + wave - 1
    try:
        names, _, y, valid, draws, prob, length = predict(
            history,
            12,
            seed,
            design=(ids, coords),
            families=np.array([b[4] for b in BASES]),
            holding_only=True,
        )
        front = y[valid].min(axis=1)
        require(len(front) > 0, "no covered first-year control")
        floor = y[names.index(reference_id(CONTROL))].min(axis=0) - np.maximum(
            np.ptp(front, axis=0), 1
        )
        gain = improvement(draws.min(axis=2), front, floor).mean(axis=0) * prob
        if not np.isfinite(gain).all():
            raise FloatingPointError("nonfinite improvement")
        acquisition = {ids[i]: float(gain[i]) for i in available}
        selected += sorted(
            (i for i in available if i not in selected), key=lambda i: (-gain[i], i)
        )[:gp_slots]
    except (InsufficientEvidence, np.linalg.LinAlgError, FloatingPointError) as e:
        method, reason = "deterministic maximal distance", str(e)
    gp_count = len(selected) - required_count
    seen = [BASES.index(b) for b in sorted(done)] + selected
    while len(selected) < 32:
        pool = [i for i in available if i not in selected]
        i = max(
            pool,
            key=lambda j: (
                np.min(np.sum((coords[j] - coords[seen]) ** 2, axis=1)) if seen else 0,
                -j,
            ),
        )
        selected.append(i)
        seen.append(i)
    return dict(
        wave=wave,
        seed=seed,
        training_sha256=_digest(history),
        training_months=12,
        train_end_exclusive="2025-11-01",
        method=method,
        fallback_reason=reason,
        required=required_count,
        gp=gp_count,
        maximal_distance=32 - required_count - gp_count,
        length=length,
        acquisition=acquisition,
        bases=[list(BASES[i]) for i in selected],
    )


def packets(bases: list[Base], controls: Row, wave: int) -> dict[str, list[Row]]:
    arms = {}
    for minutes in (60, 120):
        cases = [configuration(b, v, c, t) for b in bases for v, c, t in MODES if t == minutes]
        if minutes == 60 and wave == 1:
            cases.sort(key=lambda c: c["id"] not in controls)
        for n in range(0, len(cases), 16):
            arms[f"r{minutes}-p{n // 16 + 1:02d}"] = cases[n : n + 16]
    require(
        len(arms) == 16
        and len({c["id"] for rows in arms.values() for c in rows}) == 256
        and all(len(x) == 16 for x in arms.values()),
        "incomplete paired wave",
    )
    return arms


def study(root: Path, controls: Row, runner_sha: str) -> Row:
    prepared = run.read_json(
        verified(
            PARENT / "study.json",
            run.read_json(verified(PARENT / "publication.json", PARENT_SHA))["study_sha256"],
        )
    )
    validation = run.read_json(root / "validation.json")
    require(
        validation["binary"] == descriptor(root / "build/grid_backtest")
        and validation["status"] == "VERIFIED",
        "unverified executable",
    )
    for path, sha in validation["evidence"].items():
        verified(root / path, sha)
    refs = {}
    for o in ORDERS:
        ref = prepared["references"][o]
        src = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
        require(
            src["selection_review_minutes"] == 60 and "rank_review_120m_v1" not in src,
            "unexpected source review",
        )
        refs[f"60/{o}"] = ref
        path = root / "inputs" / f"{o}-120.json"
        freeze(path, dict(src, selection_review_minutes=120, rank_review_120m_v1=True))
        refs[f"120/{o}"] = descriptor(path)
    roster = [[list(b), list(m), configuration(b, *m)["id"]] for b in BASES for m in MODES]
    require(len(roster) == len({r[2] for r in roster}) == 4096, "incomplete economic design")
    return freeze(
        root / "study.json",
        dict(
            schema="grid-risk-factorial-24m-v1",
            parents={str(p): s for p, s in PARENTS},
            controls=controls,
            control=reference_id(CONTROL),
            references=refs,
            binary=validation["binary"],
            validation_sha256=run.sha256(root / "validation.json"),
            runner_sha256=runner_sha,
            input_sha256=run.sha256(root / "input-verification.json"),
            design=roster,
            target_pct=10,
            divisions=24,
            folds=[12, 15, 18, 21],
            seed=SEED,
            comparison="min RP, max holding, min venue active/observed days over both orders",
            coverage="every venue-month with source data; BUY or SELL",
            **{k: prepared[k] for k in ("daily_coverage", "records", "window", "limits")},
        ),
    )
