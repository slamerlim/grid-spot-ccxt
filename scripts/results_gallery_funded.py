"""Recover funded GRID observations with their original equity denominator."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.compute as pc  # type: ignore[import-untyped]
import pyarrow.ipc as ipc  # type: ignore[import-untyped]

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.results_gallery import GRAPH_FIELDS, MONEY_FIELDS, Writer, encode_curve
from scripts.results_gallery_archived import utc

Row = dict[str, Any]


def source_months(f: Path) -> dict[str, list[Row]]:
    by_job: dict[str, list[Row]] = defaultdict(list)
    with pa.memory_map(str(f), "r") as stream:
        a = ipc.open_file(stream)
        for i in range(a.num_record_batches):
            for r in a.get_batch(i).to_pylist():
                # The simultaneous portfolio has its own consolidated published table.
                if not r["run_id"].startswith("portfolio-") and r["status"] == "available":
                    by_job[r["run_id"]].append(r)
    with (f.parent / "monthly_portfolio_results.csv").open() as inp:
        for r in csv.DictReader(inp):
            if r["status"] == "available":
                by_job[r["run_id"]].append(r)
    return by_job


def nav_card(
    w: Writer,
    study: str,
    cid: str,
    model: str,
    scope: str,
    start: int,
    end: int,
    observed: list[Row],
    monthly: list[Row],
    params: Row,
    proof: Row,
    pairs: int | None,
    *,
    observations_from_percent: bool = False,
) -> bool:
    if len(observed) < 2 or any(
        row.get("net_nav") is None or not row.get("cash_benchmark") for row in observed
    ):
        return False
    capital = F(observed[0]["cash_benchmark"])
    if capital <= 0:
        return False
    timeline: list[tuple[int, list[float | None]]] = []
    observed_money = []
    for r in observed:
        exact: dict[str, F] = {}
        if not observations_from_percent:
            exact["equity_change"] = F(r["net_nav"]) - capital
        require(F(r["cash_benchmark"]) == capital, "funding changes inside the reported window")
        points: list[float | None] = [None] * len(GRAPH_FIELDS)
        points[GRAPH_FIELDS.index("equity_change")] = float(
            100 * (F(r["net_nav"]) - capital) / capital
        )
        # Preserve actual sample timestamps for funded studies without a monthly table.
        allocations = r.get("allocations")
        if (
            not monthly
            and allocations
            and all(
                all(a.get(k) is not None for k in ("cash", "reserved", "raw")) for a in allocations
            )
        ):
            cash = sum((F(a["cash"]) for a in allocations), F())
            reserved = sum((F(a["reserved"]) for a in allocations), F())
            raw = sum((F(a["raw"]) for a in allocations), F())
            require(
                raw == F(r["raw_nav"]) and 0 <= reserved <= cash <= raw,
                "funded observed allocation balances disagree",
            )
            for key, amount in (
                ("quote_total", cash),
                ("quote_used", reserved),
                ("quote_free", cash - reserved),
                ("base_cost_total", raw - cash),
            ):
                exact[key] = amount
                points[GRAPH_FIELDS.index(key)] = float(100 * amount / capital)
            if raw == cash:
                exact["base_cost_used"] = F()
                points[GRAPH_FIELDS.index("base_cost_used")] = 0.0
        timeline.append((r["timestamp_ms"], points))
        observed_money.append((r["timestamp_ms"], [exact.get(k) for k in MONEY_FIELDS]))
    require(start <= timeline[0][0] <= timeline[-1][0] <= end, "NAV samples outside the study")
    equity_bytes = encode_curve(timeline)
    known_months: list[tuple[int, list[float | None]]] = []
    stats: Row = {}
    monthly_money = []
    if monthly:
        monthly.sort(key=lambda r: int(r["start_ms"]))
        for r in monthly:
            if r["net_return_pct"] is None:
                continue
            amounts: dict[str, F] = {}
            if r.get("net_pnl_usdt") not in (None, ""):
                amounts["pnl"] = F(r["net_pnl_usdt"])
            p: list[float | None] = [None] * len(GRAPH_FIELDS)
            p[0] = float(F(r["net_return_pct"]))
            p[GRAPH_FIELDS.index("buys")] = int(r["buy_fills"])
            p[GRAPH_FIELDS.index("sells")] = int(r["sell_fills"])
            for key, source in (
                ("quote_total", "closing_cash_usdt"),
                ("quote_free", "closing_available_usdt"),
                ("quote_used", "closing_reserved_usdt"),
                ("base_cost_total", "closing_inventory_value_usdt"),
            ):
                if r.get(source) not in ("", None):
                    amounts[key] = F(r[source])
                    p[GRAPH_FIELDS.index(key)] = float(100 * amounts[key] / capital)
            if all(
                r.get(k) not in (None, "")
                for k in ("closing_cash_usdt", "closing_available_usdt", "closing_reserved_usdt")
            ):
                require(
                    F(r["closing_cash_usdt"])
                    == F(r["closing_available_usdt"]) + F(r["closing_reserved_usdt"]),
                    "funded month-end quote balances disagree",
                )
            if r.get("closing_inventory_value_usdt") not in (None, ""):
                inventory = F(r["closing_inventory_value_usdt"])
                require(inventory >= 0, "negative funded month-end inventory")
                if r.get("closing_raw_equity_usdt") not in (None, "") and r.get(
                    "closing_cash_usdt"
                ) not in (None, ""):
                    require(
                        inventory == F(r["closing_raw_equity_usdt"]) - F(r["closing_cash_usdt"]),
                        "funded month-end inventory differs from equity",
                    )
                if inventory == 0:
                    amounts["base_cost_used"] = F()
                    p[GRAPH_FIELDS.index("base_cost_used")] = 0.0
            # The funded cost basis includes purchase fees. It cannot identify sweep spent.
            stamp = utc(r["month_utc"])
            known_months.append((stamp, p))
            monthly_money.append((stamp, [amounts.get(k) for k in MONEY_FIELDS]))
        stats = dict(
            buy_count=sum(int(r["buy_fills"]) for r in monthly),
            sell_count=sum(int(r["sell_fills"]) for r in monthly),
        )
        if (
            all(
                r.get("net_pnl_usdt") not in (None, "") and r.get("end_ms_exclusive") is not None
                for r in monthly
            )
            and int(monthly[0]["start_ms"]) == start
            and int(monthly[-1]["end_ms_exclusive"]) == end
            and all(
                int(a["end_ms_exclusive"]) == int(b["start_ms"])
                for a, b in zip(monthly, monthly[1:], strict=False)
            )
        ):
            stats["total_pnl"] = str(sum((F(r["net_pnl_usdt"]) for r in monthly), F()))
    monthly_bytes = encode_curve(known_months) if known_months else None
    equity = w.blob(equity_bytes)
    primary = w.blob(monthly_bytes) if monthly_bytes else equity
    obs_money_id = w.money_curve(observed_money)
    detail = dict(
        curve=primary,
        observed_equity=equity,
        stats=stats,
        money_curve=w.money_curve(monthly_money) if monthly_bytes else obs_money_id,
        observed_equity_money=obs_money_id,
    )
    scopes = {"total": detail}
    if scope:
        scopes[scope] = detail
    card = dict(
        scopes=scopes,
        parameters=params,
        provenance=proof,
        granularity=(
            "Балансы показаны на конец каждого сохранённого месяца. Equity показана по "
            "исходным датам оценки."
            if known_months
            else "Балансы и Equity показаны по фактическим датам сохранённых оценок."
        ),
        notes="Это симуляция с заданным начальным капиталом.",
        equity_axis="% от начальной Equity",
        quote_axis="% от начальной Equity",
        balance_axis="% от начальной Equity",
        pnl_axis="% от начальной Equity месяца",
    )

    def dt(t: int) -> str:
        return datetime.fromtimestamp(t // 1000, UTC).strftime("%Y-%m-%d")

    w.add(study, model, cid, f"{dt(start)} — {dt(end - 1)}", "исходный сценарий", pairs, card)
    return True


def add_pair_curves(w: Writer, source: Path, study: str) -> None:
    raw = source.parent / "chart_data.json"
    table = source.parent / "pair_results.json"
    if not raw.is_file() or not table.is_file():
        return
    rows = [r for r in run.read_json(table)["rows"] if r["kind"] == "continuous"]
    for curve in run.read_json(raw)["equity"]:
        dates = [int(datetime.fromisoformat(d).timestamp()) * 1000 for d in curve["x"]]
        values = curve["y"]
        if not dates or len(dates) != len(values) or any(v is None for v in values):
            continue
        matches = [
            r
            for r in rows
            if (r["market"], r["start_ms"], r["end_ms"]) == (curve["name"], dates[0], dates[-1])
            and F(str(values[-1])) == 100 * F(r["trigger_basis_return_fraction"])
        ]
        if len(matches) != 1:
            continue
        r = matches[0]
        receipt = source.parent.parent / "runs" / r["run_id"] / "receipt.json"
        if not receipt.is_file() or run.read_json(receipt).get("exit_code") != 0:
            continue
        capital = F(r["cash_benchmark"])
        observed = [
            dict(timestamp_ms=day, net_nav=capital * (1 + F(str(v)) / 100), cash_benchmark=capital)
            for day, v in zip(dates, values, strict=True)
        ]
        nav_card(
            w,
            study,
            r["run_id"],
            r["kind"],
            r["market"].split(":")[0],
            dates[0],
            dates[-1],
            observed,
            [],
            dict(market=r["market"], policy=r["policy"], execution=r["model"]),
            dict(
                receipt_sha256=run.sha256(receipt),
                chart_sha256=run.sha256(raw),
                pair_table_sha256=run.sha256(table),
            ),
            1,
            observations_from_percent=True,
        )


def add_funded(w: Writer, base: Path) -> None:
    for f in base.glob("htx-parameter-study-*/reports/monthly_symbol_results.arrow"):
        root = f.parent.parent
        study = str(f.parent.relative_to(base))
        w.source(study, f)
        portfolio_months_sha = run.sha256(f.parent / "monthly_portfolio_results.csv")
        months = source_months(f)
        for receipt in sorted((root / "runs").glob("*/receipt.json")):
            doc = run.read_json(receipt)
            src = receipt.parent / "observations.arrow"
            if (
                doc.get("status") != "PASS"
                or doc.get("exit_code") != 0
                or doc.get("observation_errors")
                or not src.is_file()
            ):
                continue
            original = doc.get("hashes", {}).get(src.name)
            if not original:
                continue
            j = doc["job_identity"]
            period = j["period"]
            cid = j["id"]
            require(cid == receipt.parent.name, "funded allocation identity differs")
            observed = []
            with pa.memory_map(str(verified(src, original)), "r") as handle:
                a = ipc.open_file(handle)
                for i in range(a.num_record_batches):
                    batch = a.get_batch(i)
                    nav = batch.filter(pc.equal(batch.column("kind"), "portfolio_nav"))
                    for row in nav.to_pylist():
                        v = json.loads(row["payload"])
                        require(
                            v["timestamp_ms"] == row["timestamp_ms"], "NAV observation time differs"
                        )
                        observed.append(v)
            markets = j.get("markets", [j.get("market")])
            params = dict(experiment=j["experiment"], period=period["id"])
            if "funding" in period:
                params["funding"] = period["funding"]
            if j.get("market"):
                params["market"] = j["market"]
            nav_card(
                w,
                study,
                cid,
                period["id"],
                "htx",
                period["start_ms"],
                period["end_ms_exclusive"],
                observed,
                months.get(cid, []),
                params,
                dict(
                    receipt_sha256=run.sha256(receipt),
                    observation_sha256=original,
                    **(
                        {"portfolio_months_sha256": portfolio_months_sha}
                        if cid.startswith("portfolio-")
                        else {}
                    ),
                ),
                len(markets),
            )
    for source in base.glob("truthful-profitability-*/reports/portfolio_results.json"):
        study = str(source.parent.relative_to(base))
        w.source(study, source)
        add_pair_curves(w, source, study)
        for r in run.read_json(source)["rows"]:
            if r["kind"] not in ("portfolio_window", "portfolio_continuous", "stress"):
                continue
            job = source.parent.parent / "runs" / r["run_id"] / "receipt.json"
            if not job.is_file():
                continue
            job_receipt = run.read_json(job)
            if job_receipt.get("exit_code") != 0 or job_receipt.get("errors"):
                continue
            points = r["equity_series"]
            markets = {a["market"] for q in points for a in q["allocations"]}
            venues = {s.split(":")[0] for s in markets}
            if not points:
                continue
            # The first and last recorded valuation bound the reported observations.
            nav_card(
                w,
                study,
                r["run_id"],
                r["kind"],
                next(iter(venues)) if len(venues) == 1 else "",
                points[0]["timestamp_ms"],
                points[-1]["timestamp_ms"] + 1,
                points,
                [],
                dict(policy=r["policy"], execution=r["model"]),
                dict(receipt_sha256=run.sha256(job)),
                len(markets),
            )
