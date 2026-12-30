"""Reconcile the five full BUY grids to candles, phases and financial frames before publication."""

from __future__ import annotations

import argparse
import os
import tempfile
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction as F
from itertools import pairwise
from pathlib import Path
from typing import Any

from scripts import leader_execution_extremes, leader_execution_report, leader_execution_stats
from scripts import research_sweep as run
from scripts import stability_metrics as metrics
from scripts.portfolio_funding_design import month_edges
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_reference import price_phases
from scripts.results_accounting import verified
from scripts.results_viewer_jobs import _raw_frames
from scripts.run_global_tp_release import EXPECTED, WINDOWS, save_binary
from scripts.run_leader_execution import BUILD, PREVIOUS_BUILD, design
from scripts.run_stability import publish_to_gallery
from scripts.stability_archive import SCOPES
from scripts.stability_minute_audit import MinuteAudit
from scripts.stability_minute_report import _wait_days
from scripts.stability_report import _Book
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]
_MR_DEFAULTS: Row = dict(
    listings=False,
    lower_entry=False,
    venue_mean=False,
    venue_half=False,
    confirm_minutes=0,
    trail_minutes=0,
    score="protected",
    local_tp="fixed",
)


def _check_experimental_grid(cfg: Row, frame: Row, plan: Row) -> None:
    """Bind the two isolated research builds to their effective cycle settings."""
    policy = cfg["mr_v1"]
    selection, results = cfg["portfolio_selection_v1"], frame["portfolio_selection"]
    depth = selection.get("research_depth_v1")
    steps, levels = results.get("cycle_step_counts"), results.get("cycle_level_counts")
    wallets = cfg.get("venue_funding_v1")
    require(
        isinstance(wallets, dict)
        and wallets.keys() == set(VENUES)
        and sum(map(F, wallets.values())) == 10000
        and frame.get("venue_funding_v1", {}).keys() == wallets.keys()
        and all(F(frame["venue_funding_v1"][v]["initial"]) == F(x) > 0 for v, x in wallets.items())
        and cfg.get("equity_tp_v1") is frame.get("equity_tp_v1") is True
        and cfg["tp_freshness_v1"] == "last_known_capped"
        and F(cfg["grid_depth_pct"]) == 60
        and F(cfg["exchange_tp_pct"]) == 5
        and F(cfg["global_tp_pct"]) == 3
        and selection["score"] == "protected"
        and selection["weight"] == "fixed"
        and selection["top_k"] == 220
        and plan.get("selection_review_minutes") == 60
        and plan.get("listing_days_v1", 30) == 30
        and "selection_review_offset_minutes_v1" not in plan
        and "two_hour_review_v1" not in cfg
        and results.get("funding_order") == "score_cost_sha256"
        and isinstance(steps, dict)
        and bool(steps)
        and isinstance(levels, dict)
        and levels.keys() == steps.keys()
        and all(type(n) is type(levels[k]) is int and 0 < n <= levels[k] for k, n in steps.items()),
        "invalid experimental grid controls",
    )
    if depth is not None:
        # This variant overrides mr_v1.spacing=narrow with a fixed 3% BUY.
        # The sibling control has no depth extension and retains its 3–4% steps.
        data = results.get("research_depth_v1")
        require(
            isinstance(depth, dict)
            and depth.keys() == {"cap", "listing_weight"}
            and isinstance(data, dict)
            and data.keys() == {"cap", "listing_weight", "admitted", "orders"}
            and all(type(data[k]) is type(v) is int and data[k] == v for k, v in depth.items())
            and depth["cap"] in range(10, 61, 10)
            and -1 <= depth["listing_weight"] <= 100
            and policy
            == dict(
                spacing="narrow",
                local_tp="fixed",
                sigma_days=90,
                wick_days=60,
                wick_rank=True,
                wick_signal="either",
                lower_entry=True,
                lift_open_grid=True,
                trail_minimum=True,
                cap_reentry=True,
                carry_gaps=True,
                confirm_minutes=15,
                trail_minutes=5,
            )
            and plan.get("usdt_listings_v1") is True
            and "all_quote_listings_v1" not in plan
            and selection.get("one_per_venue") is True
            and F(cfg["step_pct"]) == 3
            and F(cfg["tp_pct"]) == 8
            and steps.keys() == {"3"},
            "invalid experimental depth settings",
        )
        admitted, orders = data["admitted"], data["orders"]
        require(
            isinstance(admitted, list)
            and isinstance(orders, list)
            and len(admitted) == len(orders) == 7
            and all(type(v) is int and v >= 0 for v in admitted + orders)
            and sum(admitted) == steps["3"]
            and sum(orders) == levels["3"]
            and all(
                n <= orders[i] <= n * limit
                and (not n or 0 < 10 * i <= depth["cap"])
                and (not n or depth["listing_weight"] >= 0 or 10 * i == depth["cap"])
                for i, (n, limit) in enumerate(
                    zip(admitted, (0, 3, 7, 11, 16, 22, 30), strict=True)
                )
            ),
            "inconsistent experimental depth admissions",
        )
        return

    # The ABN comparison has its own complete policy and no historical
    # wick/re-entry options. Do not relax the ordinary MR admission below.
    all_quotes = plan.get("all_quote_listings_v1") is True
    half = policy.get("venue_half") is True
    ceiling = {"eqb30": 30, "eqb50": 50}.get(policy.get("spacing"))
    expected = dict(
        listings=True,
        lower_entry=True,
        venue_mean=policy.get("venue_mean") is True,
        venue_half=half,
        confirm_minutes=15,
        trail_minutes=5,
        score=policy.get("score"),
        local_tp=policy.get("local_tp"),
        review_minutes=1440,
        carry_gaps=True,
        trail_minimum=True,
        cap_reentry=True,
        spacing=policy.get("spacing"),
    )
    require(
        ceiling is not None
        and "research_depth_v1" not in selection
        and "research_depth_v1" not in results
        and "abn_features_v1" in plan
        and "windows_features_v1" not in plan
        and (
            (all_quotes and "usdt_listings_v1" not in plan)
            or ("all_quote_listings_v1" not in plan and plan.get("usdt_listings_v1") is True)
        )
        and policy == expected == frame.get("mr_v1")
        and all(type(policy[k]) is type(frame["mr_v1"][k]) is type(v) for k, v in expected.items())
        and policy["local_tp"] in ("half", "step", "double", "recover")
        and policy["score"] in ("abn10", "abn_eqb")
        and (ceiling == 50 or policy["score"] == "abn10")
        and (not policy["venue_mean"] or (all_quotes and policy["score"] == "abn_eqb"))
        and (not half or policy["venue_mean"])
        and (("one_per_venue" not in selection) if half else selection.get("one_per_venue") is True)
        and F(cfg["step_pct"]) == F(cfg["tp_pct"]) == 10
        and steps.keys() <= {str(s) for s in range(10, ceiling + 1, 5)},
        "invalid experimental ABN grid",
    )


def _check_mr(cfg: Row, frame: Row, plan: Row) -> Row:
    depth = any(
        "research_depth_v1" in selection
        for selection in (
            cfg.get("portfolio_selection_v1", {}),
            frame.get("portfolio_selection", {}),
        )
    )
    if "mr_v1" not in cfg:
        require("mr_v1" not in frame and not depth, "unexpected mr_v1 settings")
        return {}
    policy = cfg["mr_v1"]
    reported = frame.get("mr_v1")
    if not isinstance(policy, dict) or not isinstance(reported, dict):
        raise ValueError("missing mr_v1 settings")
    if depth or policy.get("spacing") in ("eqb30", "eqb50"):
        _check_experimental_grid(cfg, frame, plan)
        if not depth:
            return policy
    # Current engines accept the obsolete input for replay but never emit it.
    # Archived frames report the cap explicitly and still require the matching plan.
    legacy_input = "wick_minimum" in policy
    if legacy_input and "wick_minimum" not in reported:
        require(type(policy["wick_minimum"]) is bool, "invalid MR execution switch")
        policy = {k: v for k, v in policy.items() if k != "wick_minimum"}
    defaults = _MR_DEFAULTS.copy()
    expected: Row = _MR_DEFAULTS | policy
    windowed = "wick_days" in policy or "sigma_days" in policy
    fill_modes = ("open_close_only", "buy_open_close_only", "sell_open_close_only")
    for switch in (
        "wick_minimum",
        "carry_gaps",
        "tp_close_only",
        "trail_minimum",
        "wick_rank",
        *fill_modes,
    ):
        if switch in policy:
            require(type(policy[switch]) is bool, "invalid MR execution switch")
            if policy[switch] or (windowed and switch == "wick_rank"):
                defaults[switch] = False
            else:
                del expected[switch]
    for name, default in (("spacing", "fixed"), ("wick_signal", "none")):
        if policy.get(name, default) == default:
            expected.pop(name, None)
        else:
            defaults[name] = default
    spacing = policy.get("spacing", "fixed")
    signal = policy.get("wick_signal", "none")
    abn_cap = (
        spacing == "narrow"
        and policy.get("cap_reentry") is True
        and expected["local_tp"] == "step"
        and expected["score"] in ("abn10", "abn_eqb")
    )
    selection = cfg["portfolio_selection_v1"]
    if "sigma_days" in policy and "wick_days" not in policy:
        # The shared table also stores old shadow flags. Never admit these
        # as a ranking input to the listing-only studies.
        extra: Row = {}
        if "listing_study_v1" in policy or "usdt_counts_v1" in plan:
            from scripts.mr_inputs import canonical
            from scripts.mr_listing_counts import COUNTS_SHA256
            from scripts.mr_listing_study import (
                PATH_WAVE,
                SPLIT_WAVES,
                TOP_WAVES,
                WIDE_WAVE,
                settings,
            )

            waves = (*range(1, WIDE_WAVE + 1), *SPLIT_WAVES, PATH_WAVE, *TOP_WAVES)
            cases = {k: v for n in waves for k, v in settings(n).items()}
            require(
                cfg["id"] in cases
                and spacing == "narrow9"
                and F(cfg["tp_pct"]) == 8
                and selection.get("top_k") == 220
                and plan.get("all_quote_listings_v1") is True
                and plan.get("usdt_counts_v1", {}).get("sha256") == COUNTS_SHA256
                and canonical(policy.get("listing_study_v1")) == canonical(cases[cfg["id"]])
                and canonical(expected) == canonical(reported),
                "invalid listing comparison",
            )
            extra["listing_study_v1"] = cases[cfg["id"]]
        require(
            policy
            == dict(
                sigma_days=90,
                local_tp="fixed",
                spacing=spacing,
                lower_entry=True,
                trail_minutes=5,
                confirm_minutes=15,
                cap_reentry=True,
                lift_open_grid=True,
                trail_minimum=True,
                carry_gaps=True,
                **extra,
            )
            and spacing in ("narrow", "narrow9")
            and expected == reported
            and all(type(v) is type(reported[k]) for k, v in expected.items())
            and "windows_features_v1" in plan
            and selection.get("one_per_venue") is True
            and selection["score"] == "protected"
            and selection["weight"] == "fixed"
            and F(cfg["step_pct"]) == 3
            and F(cfg["grid_depth_pct"]) == 60
            and bool(cfg.get("venue_funding_v1"))
            and frame["portfolio_selection"]["funding_order"] == "score_cost_sha256"
            and cfg.get("equity_tp_v1") is frame.get("equity_tp_v1") is True
            and cfg["tp_freshness_v1"] == "last_known_capped",
            "invalid listing-only P12 profile",
        )
        return expected
    wick_comparison = (
        windowed
        and policy.get("cap_reentry") is True
        and expected["score"] == "protected"
        and expected["local_tp"] == "step"
        and spacing in ("narrow", "narrow_wick", "ranked")
        and not expected["venue_half"]
        and "review_minutes" not in policy
        and policy.get("carry_gaps")
        and expected["trail_minutes"] == 5
        and expected["confirm_minutes"] == 15
        and selection.get("one_per_venue") is True
    )
    ranked = spacing == "ranked"
    half = expected["venue_half"]
    windows = policy.get("sigma_days"), policy.get("wick_days")
    listing_ladder = (
        spacing == "narrow9"
        and windows == (90, 60)
        and policy.get("lift_open_grid") is True
        and signal == "either"
        and not half
    )
    fixed_reentry = (
        policy.get("cap_reentry") is True
        and policy.get("local_tp") == "fixed"
        and F(cfg.get("step_pct", 0)) == 3
        and F(cfg.get("grid_depth_pct", 0)) == 60
        and bool(cfg.get("venue_funding_v1"))
        and frame.get("portfolio_selection", {}).get("funding_order") == "score_cost_sha256"
        and expected["score"] == "protected"
        and not expected["venue_mean"]
        and (spacing in ("narrow", "ranked") or listing_ladder)
        and all(policy.get(k) for k in ("lower_entry", "wick_rank", "trail_minimum", "carry_gaps"))
        and not any(policy.get(k) for k in fill_modes)
        and expected["trail_minutes"] == 5
        and expected["confirm_minutes"] == 15
        and (
            (half and policy.get("review_minutes") == 60 and not selection.get("one_per_venue"))
            or (
                not half
                and "review_minutes" not in policy
                and selection.get("one_per_venue") is True
            )
        )
        and (
            (windows == (7, 30) and signal == "either")
            or (windows == (90, 60) and not (half and ranked))
        )
    )
    if ranked:
        cap = policy.get("max_step_pct")
        require(
            (wick_comparison or fixed_reentry)
            and type(cap) is int
            and 4 <= cap <= 50
            and policy.get("wick_rank") is True
            and not any(policy.get(k) for k in fill_modes)
            and (fixed_reentry or windows == (90, 60))
            and F(cfg["step_pct"]) == 3
            and F(cfg["grid_depth_pct"]) == 60
            and bool(cfg.get("venue_funding_v1"))
            and frame["portfolio_selection"]["funding_order"] == "score_cost_sha256",
            "invalid MR ranked ladder",
        )
        defaults["max_step_pct"] = 0
    reentry = (
        fixed_reentry
        or wick_comparison
        or (
            windowed
            and spacing in ("narrow", "narrow5", "narrow6")
            and expected["local_tp"] in ("step", "recover")
            and policy.get("wick_rank") is True
            and (expected["score"] == "protected" or abn_cap)
        )
    )
    if "cap_reentry" in policy:
        require(reentry and policy["cap_reentry"] is True, "invalid MR reentry settings")
        defaults["cap_reentry"] = False
    if "lift_open_grid" in policy:
        require(
            fixed_reentry and policy["lift_open_grid"] is True,
            "invalid MR open grid lift",
        )
        defaults["lift_open_grid"] = False
    if "rank_guard" in policy:
        require(
            fixed_reentry
            and listing_ladder
            and "shadow_flags_v1" in plan
            and "wick_density_v1" not in plan
            and policy["rank_guard"] in ("upper", "either", "decline"),
            "invalid MR shadow guard",
        )
        defaults["rank_guard"] = ""
    if "density_floor_pct" in policy:
        require(
            fixed_reentry
            and policy.get("lift_open_grid") is True
            and windows == (90, 60)
            and spacing == "narrow"
            and signal == "either"
            and not half
            and "wick_density_v1" in plan
            and policy["density_floor_pct"] in (15, 20),
            "invalid MR wick density floor",
        )
        defaults["density_floor_pct"] = 0
    if "review_minutes" in policy:
        review = policy["review_minutes"]
        half = expected["venue_half"]
        score = expected["score"]
        hourly_half = half and review == 60 and score in ("protected", "abn10")
        daily_abn = (
            score == "abn10"
            and review == 1440
            and (half or (selection.get("one_per_venue") is True and selection.get("top_k") == 220))
        )
        require(
            (hourly_half or daily_abn)
            and policy.get("cap_reentry") is True
            and (fixed_reentry or (spacing == "narrow" and expected["local_tp"] == "step"))
            and (
                policy.get("wick_days") == 30
                or (
                    hourly_half and policy.get("wick_days") == 60 and policy.get("sigma_days") == 90
                )
            )
            and policy.get("carry_gaps") is True
            and not expected.get("open_close_only")
            and expected["trail_minutes"] == 5
            and expected["confirm_minutes"] == 15
            and type(selection.get("top_k")) is int
            and 1 <= selection["top_k"] <= 300
            and type(plan.get("selection_review_minutes", 60)) is int
            and plan.get("selection_review_minutes", 60) == 60
            and "selection_review_offset_minutes_v1" not in plan
            and "two_hour_review_v1" not in cfg,
            "invalid MR review comparison",
        )
        defaults["review_minutes"] = 0
    uses_wick = spacing in ("wick", "narrow_wick", "medium_wick")
    isolated_abn = (
        windowed
        and spacing in ("narrow", "medium")
        and policy.get("wick_days") == 30
        and policy.get("sigma_days") == 7
        and expected["score"] in ("abn10", "abn_eqb")
        and not expected["venue_mean"]
        and (expected["local_tp"] == "fixed" or abn_cap)
    )
    if windowed:
        from scripts.mr_windows import BROADER_STEPS

        paired = spacing in ("narrow", "medium")
        widened = spacing in ("narrow_wick", "medium_wick")
        broader = spacing in BROADER_STEPS
        if broader:
            require(
                policy.get("wick_days") in (7, 30)
                and policy.get("sigma_days") == 7
                and F(cfg.get("step_pct", 0)) == 3
                and F(cfg.get("grid_depth_pct", 0)) == 60,
                "inconsistent broader MR schedule",
            )
        require(
            "wick_rank" in policy
            and (
                paired
                or widened
                or broader
                or ranked
                or spacing in ("wide", "narrow5", "narrow6", "narrow7", "narrow9", "narrow10")
            )
            and (policy["wick_rank"] or paired or widened)
            and (expected["score"] == "protected" or isolated_abn)
            and (
                (not expected["venue_mean"] and expected["local_tp"] == "fixed")
                or (paired and policy["wick_rank"])
                or reentry
            )
            and (not expected["venue_mean"] or expected["local_tp"] == "fixed")
            and (signal == "either" or (ranked and signal == "up"))
            and policy.get("wick_days") in (7, 14, 30, 60, 90, 180)
            and policy.get("sigma_days") in (7, 30, 90)
            and "wick_features_v1" not in plan,
            "inconsistent MR ranking windows",
        )
        defaults.update(wick_days=0, sigma_days=0)
    feature_table = "windows_features_v1" if windowed else "wick_features_v1"
    require(
        (windowed or spacing in ("fixed", "narrow", "medium", "wide") or uses_wick)
        and (signal in ("none", "down", "either") or (ranked and signal == "up"))
        and (signal != "none") == (windowed or uses_wick or policy.get("wick_rank", False))
        and (signal == "none" or feature_table in plan)
        and (not policy.get("wick_rank") or expected["score"] == "protected" or isolated_abn)
        and (policy.get("trail_minimum") or (spacing == "fixed" and signal == "none"))
        and (
            not policy.get("trail_minimum")
            or (
                expected["trail_minutes"]
                and expected["lower_entry"]
                and not expected["listings"]
                and (not expected["venue_half"] or "review_minutes" in policy)
                and (windowed or (not expected["venue_mean"] and expected["local_tp"] == "fixed"))
            )
        ),
        "inconsistent adaptive MR settings",
    )
    require(
        defaults.keys() == expected.keys()
        and (expected != defaults or legacy_input)
        and expected == reported
        and all(
            type(expected[k]) is type(reported[k]) is type(default)
            for k, default in defaults.items()
        )
        and 0 <= expected["confirm_minutes"] <= 60
        and 0 <= expected["trail_minutes"] <= 60
        and sum(key in expected for key in fill_modes) <= int(expected["lower_entry"])
        and (not expected.get("tp_close_only") or not expected["confirm_minutes"])
        and (not expected["trail_minutes"] or expected["lower_entry"])
        and expected["local_tp"] in ("fixed", "half", "step", "double", "recover")
        and expected["score"] in ("protected", "abn10", "abn_eqb")
        and (expected["score"] == "protected" or "abn_features_v1" in plan)
        and (not expected["venue_half"] or "one_per_venue" not in selection)
        and selection["score"] == "protected"
        and selection["weight"] == "fixed"
        and cfg.get("equity_tp_v1") is frame.get("equity_tp_v1") is True
        and cfg["tp_freshness_v1"] == "last_known_capped",
        "invalid or inconsistent mr_v1 settings",
    )
    return expected


def check_execution_settings(
    cfg: Row, frame: Row, plan: Row, *, freshness: str = "portfolio"
) -> None:
    mr = _check_mr(cfg, frame, plan)
    selection = cfg["portfolio_selection_v1"].copy()
    review = plan.get("selection_review_minutes", 60)
    expected_review = 120 if cfg.get("two_hour_review_v1") else review
    confirmations = selection.get("first_buy_confirm_reviews", 1)
    reported = frame["portfolio_selection"].get("first_buy_confirm_reviews", 1)
    if mr:
        selection["score"] = mr["score"]
        if mr["venue_half"]:
            selection["top_k"] = None
            expected_review = 1440
        expected_review = mr.get("review_minutes", expected_review)
    require(
        frame["id"] == cfg["id"]
        and cfg["prepost_full_grid_v1"] is True
        and frame.get("prepost_full_grid_v1") is True
        and freshness in ("portfolio", "last_known", "last_known_capped")
        and frame.get("tp_freshness_v1") == cfg.get("tp_freshness_v1") == freshness
        and frame.get("empty_reset_control_v1", False) is cfg.get("empty_reset_control_v1", False)
        and frame.get("resting_grid_buys_v1") == 184
        and plan.get("delay_buy_1m_v1", False) is False
        and frame.get("delay_buy_1m_v1", False) is False
        and plan["grid_buy_policy_v2"] == frame["grid_buy_policy_v2"] == "skip"
        and plan["single_daily_v1"] is frame["single_daily_v1"] is True
        and cfg["independent_minute_tp_cycles_v1"]
        is frame["independent_minute_tp_cycles_v1"]
        is True
        and all(
            F(frame[k]) == F(cfg[k])
            for k in ("step_pct", "tp_pct", "grid_depth_pct", "exchange_tp_pct", "global_tp_pct")
        )
        and all(frame.get(k) == cfg.get(k) for k in ("rank_exit_v1", "addition_age_v1"))
        and frame["portfolio_selection"].get("venue_half", False) is mr.get("venue_half", False)
        and type(confirmations) is type(reported) is int
        and confirmations == reported in (1, 2)
        and all(
            frame["portfolio_selection"].get(k, False) == selection.get(k, False)
            for k in ("top_k", "one_per_venue", "score", "weight")
        )
        and type(frame.get("selection_review_minutes", review)) is int
        and frame.get("selection_review_minutes", review) == expected_review,
        "unexpected grid, exit or ranking settings",
    )


def _ledger(cfg: Row, frame: Row, plan: Row) -> _Book:
    check_execution_settings(cfg, frame, plan)
    book = _Book(plan["end_ms"], set(), buy_policy="skip", prepost=True, freshness="portfolio")
    book.strategy = cfg
    book.minute = MinuteAudit(True, allow_missing_global=True)
    book.independent = True
    return book


def _case(book: Row, audit: _Book, case: Row, series: Path, edges: list[int]) -> Row:
    frame = book["frame"]
    cycles = frame["aggregate_cycles"]
    if audit.minute is None:
        raise ValueError("missing exit checks")
    audit.minute.reconcile(cycles["tp_sell_wait_v1"])
    book.pop("tape").finish()
    metrics._daily_check(book, edges)
    row = metrics._row(
        [book],
        [1],
        book["daily"],
        F(frame["total"]["max_drawdown"]),
        series,
        case["base"],
        case["base"] in "ABC",
        False,
        case["months"],
        case["order"],
        edges,
    )
    closes = [F()] + [F(bars[1][3]) for _, bars in row["daily"]["total"]]
    loss = max([F()] + [a - b for a, b in pairwise(closes)])
    wait = cycles["tp_sell_wait_v1"]["total"]
    days = _wait_days(wait)
    episodes = cycles["tp_exit_episodes_v1"]
    control = case["stage"] == "empty-reset"
    require(
        control is frame.get("empty_reset_control_v1", False)
        and control is cycles.get("empty_reset_control_v1", False)
        and (control or all(e["original"] > 0 for e in episodes))
        and sorted((e["start_ms"], e["scope"]) for e in episodes) == sorted(book["signals"]),
        "empty or misattributed TP signal",
    )
    require(
        row["available"] == {12: 79, 24: 150}[case["months"]]
        and sum(d.rp for d in audit.days.values()) == F(row["rp"])
        and audit.spent == F(frame["total"]["spent"]),
        "calendar, net RP or open cost drift",
    )
    row.update(
        case,
        id=case["base"] + "-" + case["stage"],
        engine=str(series.parent),
        wait=wait,
        wait_days=None if days is None else float(F(days)),
        episodes=episodes,
        deferred=audit.deferred,
        day_loss_pct=str(100 * loss / F(row["peak"])),
        placements=audit.placements,
        checked_fills=audit.confirmed,
    )
    return row


def collect(item: tuple[Path, Row, list[Row], str]) -> list[Row]:
    folder, expected, cases, binary_sha = item
    engine = folder / "engine"
    outcome = run.read_json(folder / "verified.json")
    plan = run.read_json(verified(folder / "plan.json", outcome["plan_sha256"]))
    summary = run.read_json(verified(engine / "summary.json", outcome["summary_sha256"]))
    months = cases[0]["months"]
    window = "annual" if months == 12 else "continuous"
    require(
        plan == dict(expected, resume=plan["resume"], runtime_limits=plan["runtime_limits"])
        and summary == outcome["summary"]
        and summary["plan_sha256"] == metrics._scientific_hash(plan)
        and summary["build_sha256"] == outcome["binary_sha256"] == binary_sha
        and summary["status"] == "COMPLETE_DIAGNOSTIC"
        and not summary["duration_stopped"]
        and summary["source_count"] == len(plan["sources"]) == 5212
        and summary["configuration_count"] == len(plan["configurations"]) == len(cases)
        and summary["processed_records"] == EXPECTED[window]
        and summary["audit"]["source_sha256_verified"]
        and summary["intraminute_order_v1"]
        == plan["intraminute_order_v1"]
        == cases[0]["order"].upper()
        and summary["execution_model"] == plan["execution_model"] == "limit_orders_v1"
        and (plan["start_ms"], plan["end_ms"]) == WINDOWS[window]
        and tuple(summary["venue_order"]) == VENUES
        and summary["daily_balance_series_v1"]["tp_starts"],
        f"{folder.name} execution identity mismatch",
    )
    descriptor = summary["daily_balance_series_v1"]
    series = verified(engine / "series.bin", descriptor["sha256"])
    for d in (descriptor, summary["portfolio_phases_v1"]):
        require(
            d["file"] == series.name
            and d["sha256"] == descriptor["sha256"]
            and d["bytes"] == series.stat().st_size,
            "unbound daily tape",
        )
    coverage = metrics._cover(months)
    edges = month_edges([{"month": m} for m in coverage["months"]], plan["end_ms"])
    sources = {s["id"]: s for s in plan["sources"]}
    phases = price_phases(plan)
    books = {}
    audits = {}
    for case, cfg, frame in zip(
        cases, plan["configurations"], engine_results(engine, summary), strict=True
    ):
        cid = case["config_id"]
        require(cid == cfg["id"] and cid not in books, "wrong grid in packet")
        audits[cid] = _ledger(cfg, frame, plan)
        books[cid] = metrics._book(frame, coverage, edges, window)
    for event in _raw_frames(series):
        cid = event["config_id"]
        book = books[cid]
        kind = event["kind"]
        if kind == "portfolio_phase_v1":
            require(0 < len(event["fills"]) == len(event["audit"]), "incomplete BUY audit")
            book["tape"].feed(event)
        else:
            index = event["scope_index"]
            require(type(index) is int and 0 <= index < len(SCOPES), "unknown scope")
            scope = SCOPES[index]
            require(event["scope"] == ("all" if not index else "venue:" + scope), "wrong scope")
            if kind == "balance_day_v1":
                metrics._ohlc(event["ohlc"])
                book["daily"][scope].append([event["day_ms"], event["ohlc"]])
                continue
            require(kind == "balance_tp_start_v1", "unknown event in daily ledger")
            book["signals"].append((event["timestamp_ms"], scope))
        audits[cid].feed(event, sources, phases)
    rows = []
    for case in cases:
        cid = case["config_id"]
        audits[cid].finish(sources, phases)
        rows.append(_case(books[cid], audits[cid], case, series, edges))
    print("Verified", folder.name, flush=True)
    return rows


def inputs(root: Path) -> list[tuple[Path, Row, list[Row], str]]:
    spec = run.read_json(root / "study.json")
    previous = spec["schema"] == "grid-five-prepost-v2"
    archived = root.parent / "build-five-bingx/grid_backtest"
    binary = root.parent / (PREVIOUS_BUILD if previous else BUILD)
    if not previous and archived.is_file() and run.sha256(archived) == spec["binary_sha256"]:
        binary = archived
    manifest, plans = design(
        root,
        binary,
        compare_empty=spec["compare_empty"],
        previous=previous,
    )
    require(spec == manifest, "study changed")
    if previous or binary == archived:
        # Reconstruct the exact archived plan only for read-only receipt checks.
        for plan in plans.values():
            plan["delay_buy_1m_v1"] = False
    return [
        (
            root / name,
            plan,
            [c for c in manifest["cases"] if Path(c["folder"]) == root / name],
            manifest["binary_sha256"],
        )
        for name, plan in plans.items()
    ]


def publish(root: Path) -> None:
    tasks = inputs(root)
    with ProcessPoolExecutor(max_workers=6) as pool:
        rows = [row for packet in pool.map(collect, tasks) for row in packet]
    _publish(root, tasks, rows)
    publish_to_gallery(root)


def _publish(root: Path, tasks: list[tuple[Path, Row, list[Row], str]], rows: list[Row]) -> None:
    destination = root / "verified"
    status = run.read_json(root / "status.json")
    require(
        not destination.exists()
        and status["status"] == "REPLAY_COMPLETE"
        and sorted(status["completed"]) == sorted(d.name for d, *_ in tasks),
        "incomplete or published",
    )
    with tempfile.TemporaryDirectory(dir=root, prefix=".audit-") as scratch:
        dest = Path(scratch)
        save_binary(dest / "rows.bin", rows)
        study = run.read_json(root / "study.json")
        corrected = study.get("bingx_limit_notional_v1") is True
        if study["compare_empty"]:
            leader_execution_report.compare_empty(rows, dest, corrected=corrected)
        else:
            leader_execution_extremes.analyze(rows, dest)
            leader_execution_stats.analyze(rows, dest)
            leader_execution_report.report(rows, dest)
        files = {path.name: run.sha256(path) for path in sorted(dest.iterdir())}
        run.write_json(
            dest / "verified.json",
            dict(
                schema="grid-five-prepost-audit-v3" if corrected else "grid-five-prepost-audit-v2",
                study_sha256=run.sha256(root / "study.json"),
                files=files,
                packets={d.name: run.sha256(d / "verified.json") for d, *_ in tasks},
                scenarios=len(rows),
            ),
        )
        os.rename(dest, destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    publish(parser.parse_args().root.resolve())
