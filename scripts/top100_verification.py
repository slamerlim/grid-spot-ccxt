"""Check a full-history ranking packet before packing its two financial files."""

from __future__ import annotations

from contextlib import nullcontext
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from grid.instruments import INSTRUMENT_POLICY_SHA256, instrument_exclusion
from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.delist_audit import _calendar
from scripts.leader_execution_audit import check_execution_settings
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import STATISTICS_POLICY, _digest, _verified_results
from scripts.results_accounting import DAY, verified
from scripts.stability_metrics import _scientific_hash
from scripts.top100_inputs import PARENT, WINDOWS
from scripts.venue_funding_inputs import VENUES

Row = dict[str, Any]


def _logical_sources(sources: list[Row], summary: Row, expected: int = 5212) -> list[Row]:
    """Keep prefix SHA bindings intact. The accounting verifier needs combined spans."""
    excluded = {}
    logical = []
    for s in sources:
        reason = instrument_exclusion(s["venue"], s["symbol"].partition("/")[0], s)
        if reason:
            excluded[s["id"]] = reason
        tail = s.get("tail_v1", {})
        n = s["records"] + tail.get("records", 0)
        logical.append(dict(s, records=n, bytes=n * 24, last_ms=tail.get("last_ms", s["last_ms"])))
    require(
        len(sources) == summary["source_count"] == expected
        and len(excluded) == 5212 - 4744
        and summary["trading_universe_v1"]
        == dict(
            instrument_policy_sha256=INSTRUMENT_POLICY_SHA256,
            eligible_count=len(sources) - len(excluded),
            excluded=excluded,
        )
        and summary["input_records"] == sum(s["records"] for s in logical),
        "incorrect historical roster, excluded instruments or extension records",
    )
    return logical


def _financial(frame: Row, start: int, end: int) -> Row:
    """All money values are exact. Closed profits include both executed fees."""
    stats = frame["performance"]["total"]
    balance = frame["balances"]["total"]
    total = stats["overall"]
    require(
        (start, end)
        == (total["start_ms"], total["end_ms"])
        == (balance["start_ms"], balance["end_ms"])
        and F(balance["rp_total"]) == F(total["net_profit_closed"]) - F(total["net_loss_closed"]),
        "wrong portfolio calendar or realised PnL",
    )
    venues = {}
    for venue, ledger, perf in zip(
        VENUES, frame["balances"]["venues"], frame["performance"]["venues"], strict=True
    ):
        scope = perf["overall"]
        require(
            ledger["venue"] == perf["venue"] == venue
            and (ledger["start_ms"], ledger["end_ms"]) == (scope["start_ms"], scope["end_ms"])
            and F(ledger["rp_total"])
            == F(scope["net_profit_closed"]) - F(scope["net_loss_closed"]),
            f"wrong venue calendar or realised PnL on {venue}",
        )
        venues[venue] = dict(
            buy_count=scope["buy_count"],
            sell_count=scope["sell_count"],
            active_months=sum(bool(m["buy_count"] or m["sell_count"]) for m in perf["monthly"]),
            realized_pnl=ledger["rp_total"],
            profit_closed=scope["net_profit_closed"],
            loss_closed=scope["net_loss_closed"],
            peak_spent=scope["peak_spent"],
        )
    for key in ("profit_closed", "loss_closed"):
        require(
            sum(F(v[key]) for v in venues.values()) == F(total["net_" + key]),
            f"inconsistent aggregate {key}",
        )
    # Retain the final partial UTC month in totals, but never count it as a full month.
    complete = [m for m in stats["monthly"] if m["complete_month"]]
    net = sum((F(m["net_profit_closed"]) - F(m["net_loss_closed"]) for m in complete), F())
    peak = F(total["peak_spent"])
    return dict(
        config_id=frame["id"],
        trade_hash=frame["trade_hash"],
        start_ms=start,
        end_ms=end,
        scope_days=sum(
            (b["end_ms"] + DAY - 1) // DAY - b["start_ms"] // DAY
            for b in [balance, *frame["balances"]["venues"]]
            if b["minutes"]
        ),
        months=len(stats["monthly"]),
        complete_months=len(complete),
        rp=balance["rp_total"],  # Signed legacy field used by funding reports.
        realized_pnl=balance["rp_total"],
        profit_closed=total["net_profit_closed"],
        loss_closed=total["net_loss_closed"],
        complete_monthly_realized_pnl=str(net / len(complete)) if complete else None,
        complete_monthly_realized_on_peak_pct=(
            str(100 * net / len(complete) / peak) if complete and peak else None
        ),
        total_pnl=total["total_pnl"],
        max_drawdown=frame["total"]["max_drawdown"],
        spent=total["spent"],
        peak_spent=total["peak_spent"],
        spent_mean=balance["spent_mean"],
        committed_max=balance["committed_max"],
        required_capital=balance["capital"],
        required_by_venue={v["venue"]: v["capital"] for v in frame["balances"]["venues"]},
        buy_count=total["buy_count"],
        sell_count=total["sell_count"],
        venues=venues,
    )


def _rows(
    engine: Path, plan: Row, summary: Row, sources: list[Row], window: str, source_hash: str
) -> list[Row]:
    # LIMIT uses each venue's observed span even without a gap-free selection manifest.
    frames = _verified_results(
        dict(summary, statistics_calendar_scope=STATISTICS_POLICY["calendar_scope"]),
        plan["configurations"],
        sources,
        full_history=window == "full",
        statistics_required=True,
        result_dir=engine,
    )
    rows = []
    for cfg, frame in zip(plan["configurations"], frames, strict=True):
        check_execution_settings(cfg, frame, plan, freshness="last_known_capped")
        require(
            cfg["portfolio_selection_v1"]["top_k"] == 100
            and cfg["measure_venue_funding_v1"] is frame["measure_venue_funding_v1"] is True
            and "venue_funding_v1" not in cfg
            and "venue_funding_v1" not in frame,
            "expected top 100 with measured funding",
        )
        rows.append(
            dict(
                _financial(frame, plan["start_ms"], plan["end_ms"]),
                order=plan["intraminute_order_v1"],
                series_sha256=summary["portfolio_phases_v1"]["sha256"],
                configurations_sha256=summary["fingerprint"]["configurations_sha256"],
                scientific_sha256=summary["plan_sha256"],
                sources_sha256=source_hash,
                binary_sha256=summary["build_sha256"],
            )
        )
    require(len({row["config_id"] for row in rows}) == len(rows) > 0, "empty or duplicate IDs")
    return rows


def verify(
    folder: Path,
    plan: Row,
    result: Row,
    binary_sha: str,
    records: int,
    *,
    materialized: Path | None = None,
) -> tuple[dict[str, str], list[Row]]:
    """Verify engine receipts, canonical financial frames and exact venue rollups."""
    root = folder.parent.parent
    study = run.read_json(root / "study.json")
    engine = folder / "engine"
    actual = run.read_json(verified(folder / "plan.json", result["plan_sha256"]))
    summary = run.read_json(verified(engine / "summary.json", result["summary_sha256"]))
    start, end = plan["start_ms"], plan["end_ms"]
    window = next((k for k, v in WINDOWS.items() if v == (start, end)), None)
    order = plan["intraminute_order_v1"]
    if window is None:
        raise ValueError("unexpected history replay calendar")
    require(
        study["windows"][window] == [start, end]
        and study["parent"] == str(PARENT)
        and study["expected_records"][window] == records == summary["processed_records"]
        and actual == dict(plan, resume=actual["resume"], runtime_limits=actual["runtime_limits"])
        and Path(actual["output_dir"]) == engine == Path(result["result_dir"])
        and summary == result["summary"]
        and summary["plan_sha256"] == _scientific_hash(plan)
        and summary["build_sha256"]
        == result["binary_sha256"]
        == study["binary_sha256"]
        == binary_sha
        and result["exit_code"] == 0
        and not result["cancelled"]
        and not result["resource_error"]
        and summary["status"] == "COMPLETE_DIAGNOSTIC"
        and not summary["duration_stopped"]
        and summary["assumption_based"] is True
        and summary["certified_historical_performance"] is False
        and summary["venue_order"] == list(VENUES)
        and summary["intraminute_order_v1"] == order in ("OHLC", "OLHC")
        and summary["execution_model"] == plan["execution_model"] == "limit_orders_v1"
        and summary["selection_review_minutes"] == plan["selection_review_minutes"]
        and summary["balance_statistics"] == "daily"
        and start <= summary["last_ms"] < end
        and summary["last_ms"] % 60_000 == 3000,
        f"inconsistent history replay receipt {folder.name}",
    )
    template = run.read_json(verified(root / "template.json", study["template_sha256"]))
    sources = _logical_sources(plan["sources"], summary)
    if window == "full":
        require(
            min(s["first_ms"] for s in sources) == start
            and max(s["last_ms"] for s in sources) + 3000 == summary["last_ms"],
            "incomplete full-history replay",
        )
    rules = plan["market_rules_v1"]
    units = plan["token_units_v1"]
    require(
        study["source_hash"] == _digest(plan["sources"])
        and plan["asset_identity_v1"]
        and all(
            template[k] == plan[k]
            for k in ("asset_identity_v1", "token_units_v1", "delistings_v1", "market_rules_v1")
        )
        and _calendar(plan, summary).mode == "block_all"
        and summary["token_units_v1"] == dict(count=len(units), sha256=_digest(units))
        and rules["policy"] == "B1"
        and summary["market_rules_v1"]
        == dict(policy="B1", count=len(rules["events"]), sha256=rules["sha256"]),
        "historical rules or identity calendar changed",
    )
    phases = summary["portfolio_phases_v1"]
    daily = summary["daily_balance_series_v1"]
    require(
        phases["file"] == "series.bin"
        and daily["tp_starts"] is True
        and phases["bytes"] > 0
        and all(daily[k] == phases[k] for k in ("file", "bytes", "sha256")),
        "invalid daily series",
    )
    hashes = {s["file"]: s["sha256"] for s in (phases, summary["binary_configurations"])}
    require(set(hashes) == set(storage.FINANCIAL), "incomplete financial packet")
    context = (
        storage.packet_files(folder, series=False)
        if materialized is None
        else nullcontext(materialized)
    )
    with context as packet:
        series = packet / "engine/series.bin"
        if packet == folder or materialized is not None:
            require(
                not series.is_symlink()
                and verified(series, phases["sha256"]).stat().st_size == phases["bytes"],
                "daily series length mismatch",
            )
        else:
            # On a restart, check the decompressed bytes without creating a large series copy.
            descriptor = storage._manifest(folder, hashes)[series.name]
            require(descriptor["bytes"] == phases["bytes"], "packed series length mismatch")
            storage._decode(folder / "packed/series.bin.zst", descriptor)
        rows = _rows(packet / "engine", plan, summary, sources, window, study["source_hash"])
    return hashes, rows
