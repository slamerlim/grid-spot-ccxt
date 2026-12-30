"""Matched one-book MR grid experiments. Raw input calendars and balances stay per window."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.equity_variants import PERIODS, PROFILES
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import WINDOWS

Row = dict[str, Any]
SCHEMA = "grid-equity-mr-v1"
PARENT_SHA = "b802bc47f21c405ef1b65e57e7a83bfd130d1bbf5eb9e1ecd176b04dc230baef"


def listing_windows(meta: Row) -> tuple[int, ...]:
    """Preserve the original pair's identity and admit the separate 90-day study."""
    if meta.get("schema") == "grid-mr-listing-age-90-v1":
        days = meta.get("listing_days_v1")
        require(type(days) is int and days == 90, "wrong MR listing window")
        return (90,)
    require(
        meta.get("schema", "grid-mr-listing-age-v1") == "grid-mr-listing-age-v1"
        and "listing_days_v1" not in meta,
        "wrong MR listing window",
    )
    return (7, 30)


def packet_builds(root: Path, study: Row, status: Row) -> dict[str, str]:
    """Resolve the finishing build and verify any cross-build checkpoint proof."""
    builds = {name: study["binary_sha256"] for name in study["plans"]}
    if "continuation_sha256" not in status:
        return builds
    record = run.read_json(verified(root / "continuation.json", status["continuation_sha256"]))
    optimized = record["optimized_packets"]
    digest = record["optimized_binary_sha256"]
    require(
        record["schema"] == "grid-mr-continuation-v1"
        and record["study_sha256"] == status["study_sha256"]
        and record["original_binary_sha256"] == study["binary_sha256"]
        and isinstance(digest, str)
        and len(digest) == 64
        and len(bytes.fromhex(digest)) == 32
        and digest != study["binary_sha256"]
        and isinstance(optimized, list)
        and len(optimized) == len(set(optimized))
        and set(optimized) < builds.keys()
        and bool(optimized),
        "invalid MR continuation",
    )
    if "checkpoint_parity_sha256" in record:
        proof = run.read_json(
            verified(root / "optimized/parity.json", record["checkpoint_parity_sha256"])
        )
        require(
            proof["schema"] == "grid-minute-checkpoint-parity-v1"
            and study.get("minute_balances_v1") is True
            and proof["study_sha256"] == status["study_sha256"]
            and proof["original"] == study["binary_sha256"]
            and proof["optimized"] == digest
            and set(proof["packets"]) == set(optimized),
            "wrong checkpoint comparison",
        )
        for name, pair in proof["packets"].items():
            require(
                pair["plan_sha256"] == study["plans"][name]
                and pair["original"] == pair["optimized"]
                and pair["original"]["blocks"] > pair["start_blocks"]
                and pair["original"]["minute_bytes"] > pair["start_minute_bytes"],
                "inconsistent checkpoint comparison",
            )
    for name in optimized:
        builds[name] = digest
    return builds


def variants(control: Row, profile: str) -> list[Row]:
    """Two controls, two bundled execution checks, and 16 matched policy variations."""
    entry = dict(lower_entry=True, trail_minutes=5, confirm_minutes=15)
    steps = dict(entry, listings=True, local_tp="step")
    arms: dict[str, Row] = {
        "control": {},
        "lower": entry,
        "step": steps,
        "half": dict(steps, local_tp="half"),
        "double": dict(steps, local_tp="double"),
        "recover": dict(steps, local_tp="recover"),
        "venue-mean": dict(steps, venue_mean=True),
        "abn10": dict(steps, score="abn10"),
        "abn-eqb": dict(steps, score="abn_eqb"),
        "abn-venue50": dict(steps, score="abn_eqb", venue_half=True),
    }
    result = []
    require(
        control["id"] == f"full-{profile}-equity-g10"
        and control["equity_tp_v1"]
        and control["tp_freshness_v1"] == "last_known_capped"
        and control["grid_depth_pct"] == {"P12": "60", "Q10": "50"}[profile]
        and control["tp_pct"] == "8.0"
        and control["exchange_tp_pct"] == "5.0"
        and len(control["venue_funding_v1"]) == 7
        and sum(map(Fraction, control["venue_funding_v1"].values())) == 10000,
        "unexpected funded baseline",
    )
    for label, policy in arms.items():
        ranking = dict(control["portfolio_selection_v1"], top_k=220)
        if policy.get("venue_half"):
            del ranking["one_per_venue"]
        cfg = dict(
            control,
            id=f"{profile}-mr-{label}",
            portfolio_selection_v1=ranking,
            step_pct="2.0",
            global_tp_pct="3",
        )
        if policy:
            cfg["mr_v1"] = policy
        result.append(cfg)
    return result


def full_fill_config(cfg: Row, reported: Row | None = None) -> Row:
    """Drop only the retired fill switch, without changing the pinned source template."""
    policy = cfg.get("mr_v1", {})
    if "wick_minimum" not in policy:
        return cfg
    require(type(policy["wick_minimum"]) is bool, "invalid MR execution switch")
    if reported and reported.get("mr_v1", {}).get("wick_minimum") is True:
        return cfg  # Historical execution, never a switch for the new simulator.
    return dict(cfg, mr_v1={k: v for k, v in policy.items() if k != "wick_minimum"})


def archived_wicks(configs: list[Row]) -> bool:
    return any("wick_minimum" in cfg.get("mr_v1", {}) for cfg in configs)


def plans_for(root: Path) -> dict[str, Row]:
    """New GRID studies keep 1m observations. Reopen frozen studies in their original format."""
    # Reconstruct historical parents verbatim for their hash checks. Only
    # afterwards remove the retired cap from every newly executable plan.
    plans = _study_plans(root)
    frozen = root / "study.json"
    study = run.read_json(frozen) if frozen.exists() else {}
    archive = archived_wicks(study.get("catalogue", []))
    minute = not study or study.get("minute_balances_v1")
    for plan in plans.values():
        if not archive and "configurations" in plan:
            plan["configurations"] = [full_fill_config(c) for c in plan["configurations"]]
        if minute and plan.get("balance_statistics") == "daily":
            plan["minute_balances_v1"] = True
    return plans


def output_plan(expected: Row, actual: Row) -> Row:
    """Reconstruct the requested output mode on top of a frozen comparison template."""
    if not archived_wicks(actual["configurations"]):
        expected = dict(
            expected, configurations=[full_fill_config(c) for c in expected["configurations"]]
        )
    if "minute_balances_v1" not in actual:
        return expected
    require(actual["minute_balances_v1"] is True, "invalid minute observation flag")
    return dict(expected, minute_balances_v1=True)


def _study_plans(root: Path) -> dict[str, Row]:
    if (root / "adaptive.json").exists():
        from scripts import mr_adaptive

        return mr_adaptive.matched_plans(root)

    if (root / "steps-parent-study.json").exists():
        from scripts import mr_steps

        return mr_steps.matched_plans(root)
    isolation = root / "isolation-parent-study.json"
    feature = run.read_json(root / "features/receipt.json")
    abn = run.read_json(root / "abn/receipt.json")
    if not isolation.exists():
        require(abn["sha256"] == run.sha256(Path(abn["path"])), "ABN hash mismatch")
    plans = {}
    for period in sorted(PERIODS):
        plan = run.read_json(root / "templates" / (period + ".json"))
        window = "annual" if period.startswith("12") else "continuous"
        require(
            (plan["start_ms"], plan["end_ms"]) == WINDOWS[window]
            and plan["intraminute_order_v1"] == period[3:].upper()
            and plan["delistings_v1"]["mode"] == "block_all"
            and plan["market_rules_v1"]["policy"] == "B1"
            and plan["market_rules_v1"]["sha256"] == run.sha256(root / "calendar.json")
            and plan["asset_identity_v1"]
            and plan["selection_review_minutes"] == 60
            and plan["observed_bars_v1"]
            and not plan.get("duration_seconds")
            and not plan.get("stop_after_blocks")
            and not plan["resume"],
            "unexpected baseline window or order model",
        )
        for profile in PROFILES:
            (ctrl,) = [c for c in plan["configurations"] if c["id"] == f"full-{profile}-equity-g10"]
            name = f"{period}-{profile}"
            plans[name] = dict(
                plan,
                configurations=variants(ctrl, profile),
                selection_features={"parts": feature["parts"]},
                abn_features_v1={k: abn[k] for k in ("path", "sha256")},
                threads=10,
                audit_threads=6,
                checkpoint_seconds=300,
                runtime_limits=dict(plan["runtime_limits"], rss_bytes=26 * 2**30),
                output_dir=str(root / "runs" / name / "engine"),
            )
    parent = root / "parent-study.json"
    if parent.exists():
        from scripts.mr_inputs import wick_ledger
        from scripts.stability_metrics import _scientific_hash

        # Compare all eight plans before applying the two experimental switches.
        # This also binds the archived wallets, raw inputs, rule and feature hashes.
        frozen = run.read_json(verified(parent, PARENT_SHA))
        base = verified(root / "tools/parent_ledger.py", frozen["ledger_sha256"])
        require(
            frozen["plans"] == {name: _scientific_hash(p) for name, p in plans.items()}
            and wick_ledger(base.read_text()) == (root / "tools/verify_packets.py").read_text()
            and frozen["records"] == run.read_json(root / "records.json"),
            "MR parent experiment differs",
        )
        # This intermediate form is also the pinned parent of the isolation study.
        for packet in plans.values():
            for cfg in packet["configurations"]:
                cfg["mr_v1"] = dict(cfg.get("mr_v1", {}), wick_minimum=True, carry_gaps=True)
    if isolation.exists():
        from scripts.mr_isolation import isolate

        isolate(plans, root)
        if (root / "resilience-parent-study.json").exists():
            from scripts.mr_resilience import matched_plans

            return matched_plans(root, plans)
    return plans
