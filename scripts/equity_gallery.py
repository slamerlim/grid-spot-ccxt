"""Admit completed funded Equity studies to the existing daily gallery."""

from __future__ import annotations

from collections import defaultdict
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import mr_study
from scripts import research_sweep as run
from scripts import run_venue_funding as funding
from scripts.equity_variants import PERIODS
from scripts.mr_study import listing_windows as listing_windows
from scripts.realized_metrics import equity_result
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import EXPECTED, WINDOWS

Row = dict[str, Any]
MR = mr_study.SCHEMA
SCHEMAS = (
    "grid-equity-tp-v1",
    "grid-equity-tp-v2",
    "grid-equity-top-100-v1",
    "grid-equity-top-200-v1",
    "grid-equity-variants-v2",
    MR,
)


def packet_rows(root: Path, study: Row, results: list[Row]) -> list[Row]:
    """Match all four scenarios to the completed packets in engine order, including old reports."""
    status = run.read_json(root / "status.json")
    verified(root / "study.json", status["study_sha256"])
    require(
        study["schema"] in SCHEMAS
        and status["status"] == "COMPLETE"
        and status["completed"] == status["total"] == study["comparisons"] == len(results) > 0
        and study["windows"] == {k: list(v) for k, v in WINDOWS.items()},
        "incomplete Equity study",
    )
    groups: dict[str, dict[str, Row]] = defaultdict(dict)
    roster: dict[str, set[str]] = defaultdict(set)
    experiment = study["schema"] == MR and "experiment_sha256" in study
    if experiment:
        verified(root / "experiment.json", study["experiment_sha256"])
        require(set(study["plans"]) == set(PERIODS), "incomplete experimental plans")
    for r in results:
        packet, cid, period = r["packet"], r["config_id"], r["period"]
        require(
            period in PERIODS
            and Path(packet).name == packet
            and (packet == period if experiment else packet.startswith(period + "-"))
            and cid not in roster[period],
            "invalid or duplicate Equity scenario",
        )
        roster[period].add(cid)
        groups[packet][cid] = r
    catalogue = {c["id"]: c for c in study.get("catalogue", [])}
    ids = roster[PERIODS[0]]
    meta = study.get("adaptive", {})
    ages = listing_windows(meta) if meta.get("stage") == "age" else ()
    if ages:
        require(
            study["schema"] == MR and ids == {f"P12-A-step-cap-L{days:02d}" for days in ages},
            "wrong MR listing roster",
        )
    rank90 = meta.get("stage") == "rank90"
    if rank90:
        from scripts import mr_rank90

        require(
            study["schema"] == MR
            and meta.get("schema") == mr_rank90.SCHEMA
            and meta.get("usdt_listings_v1") is True
            and ids == set(mr_rank90.IDS),
            "wrong MR rank90 roster",
        )
    require(
        all(roster[p] == ids for p in PERIODS)
        and (not catalogue or ids == catalogue.keys())
        and status.get("complete_configs", len(ids)) == len(ids)
        and study.get("packets", len(groups))
        == status.get("verified_packets", len(groups))
        == len(groups),
        "incomplete Equity roster",
    )
    builds = None
    if study["schema"] == MR and "continuation_sha256" in status:
        builds = mr_study.packet_builds(root, study, status)
        require(builds.keys() == groups.keys(), "different MR continuation packets")
    ordered = []
    for name, group in groups.items():
        binary = builds[name] if builds is not None else study["binary_sha256"]
        folder = root / "runs" / name
        report = folder / "results.json"
        if study["schema"] in ("grid-equity-variants-v2", MR):
            audit = run.read_json(folder / "audit.json")
            require(audit["study_sha256"] == status["study_sha256"], "different Equity study")
            verified(report, audit["results_sha256"])
        packet = run.read_json(report)["rows"]
        plan = run.read_json(folder / "plan.json")
        period = name[:7]
        window = "annual" if period.startswith("12") else "continuous"
        records = EXPECTED[window]
        if study["schema"] == MR:
            records = study["records"][window]
            require(type(records) is int and records > 0, "missing MR archive count")
        m, hashes = funding.receipt(folder, plan, binary, records)
        if study["schema"] == MR:
            require(study["plans"][name] == m["plan_sha256"], "different MR plan")
            if meta.get("stage") == "buy_only":
                from scripts import mr_buy_only

                mr_buy_only.check_packet(root, name, packet, plan, meta)
            if meta.get("stage") == "density":
                from scripts import mr_density

                mr_density.check_packet(root, name, packet, plan, meta)
            if meta.get("stage") == "rank":
                from scripts import mr_rank

                mr_rank.check_packet(root, name, packet, plan, meta)
            if meta.get("stage") == "eqb":
                from scripts import mr_eqb

                mr_eqb.check_packet(root, name, packet, plan, meta)
            if meta.get("stage") in ("defense", "defense_stress"):
                from scripts import mr_defense

                mr_defense.check_packet(root, name, packet, plan, meta)
            if meta.get("stage") in ("protection", "protection_buy", "protection_final"):
                from scripts import mr_protection

                mr_protection.check_packet(root, name, packet, plan, meta)
        if rank90:
            mr_rank90.check_packet(name, packet, plan)
            require(
                plan["abn_features_v1"] == meta.get("abn_features_v1")
                and all(r.get("label") == r["config_id"] for r in packet),
                "wrong MR rank90 packet",
            )
        require(
            len(group) == len(packet)
            and (plan["start_ms"], plan["end_ms"]) == WINDOWS[window]
            and plan["intraminute_order_v1"] == period[3:].upper()
            and plan["asset_identity_v1"]
            and m["trading_universe_v1"]["eligible_count"] > 0,
            "wrong Equity period or universe",
        )
        for cfg, raw in zip(plan["configurations"], packet, strict=True):
            cid = cfg["id"]
            require(
                raw == group.get(cid)
                and raw["series_sha256"] == hashes["series.bin"]
                and raw["build_sha256"] == binary
                and raw["order"] == plan["intraminute_order_v1"]
                and raw["months"] == int(period[:2])
                and F(raw["initial_capital"]) == F(study["capital"])
                and raw["funding"] == cfg["venue_funding_v1"]
                and raw["tp_basis"] == ("equity" if cfg.get("equity_tp_v1") else "peak_spent")
                and (not catalogue or cfg == dict(catalogue[cid], venue_funding_v1=raw["funding"])),
                "Equity summary differs from its verified packet",
            )
            # Only the gallery's legacy storage adapter uses the old signed key.
            row = equity_result(raw)
            if study["schema"] == MR:
                # A current engine can run an old template. The card builder
                # checks the effective policy against the verified frame too.
                expected = mr_study.full_fill_config(cfg, raw)
                require(raw["mr_v1"] == expected.get("mr_v1", {}), "wrong MR policy")
                if ages:
                    days = plan.get("listing_days_v1", 30)
                    require(
                        plan.get("usdt_listings_v1") is True
                        and type(days) is int
                        and days in ages
                        and type(raw.get("listing_days_v1")) is int
                        and raw["listing_days_v1"] == days
                        and raw.get("label") == cid
                        and name == f"{period}-L{days:02d}"
                        and cid.endswith(f"-L{days:02d}"),
                        "wrong MR listing window",
                    )
                if "resilience_parent_sha256" in study:
                    require(
                        raw.get("bar_minutes") == m["selection_bar_minutes"]
                        and m["selection_review_minutes"] == 60,
                        "wrong MR selection interval",
                    )
                row["mr_archive_records"] = records
            row.update(
                rp=row["realized_pnl"],
                monthly_rp_pct=float(F(row["monthly_realized_pnl_pct_of_peak_spent"])),
                monthly_rp_on_capital_pct=float(
                    F(row["monthly_realized_pnl_pct_of_initial_capital"])
                ),
                project_grouping=True,
            )
            ordered.append(row)
    return ordered
