"""Construct date-limited observations from verified, exact replay frames."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_adaptive import PARENT, PARENT_SHA, config
from scripts.run_tp_minute import freeze
from scripts.tp_fast_report import original_frame
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
DAY_MS = 86400000
VENUES = ("bingx", "bitfinex", "gate", "htx", "kucoin", "okx", "xt")


def source_frames(root: Path, key: str, sha: str) -> Iterator[Row]:
    receipt = run.read_json(verified(root / "runs" / key / "verified.json", sha))
    ex = receipt["execution"]
    directory = Path(ex["result_dir"])
    summary = run.read_json(verified(directory / "summary.json", ex["summary_sha256"]))
    require(
        receipt["records"] == summary["processed_records"] == 2849453500
        and summary["audit"]["source_sha256_verified"]
        and tuple(summary["venue_order"]) == VENUES,
        "unmatched historical data or market order",
    )
    yield from engine_results(directory, summary)


def old_control(point: tuple[int, ...], order: str) -> Row:
    venue = point[3]
    if venue == 4:
        root, sha, key = PARENT, PARENT_SHA, "D/signal"
    elif venue == 3:
        root = PARENT.parent / "tp-leaders-15m-24m-20261208"
        sha, key = "b745ed5543ab8e343dff33aadf04c47962b37006bde98dcc0b80aff6d619698c", "D/signal"
    else:
        root = PARENT.parent / "tp-sell-reprice-24m-20261208-pQoBd6Lh"
        sha, key = (
            "e1473f933501182e63343507a867ae51a50f2d9e41c7647a628a76bf6a9c3955",
            "release/signal",
        )
    key += "/" + order
    pub = run.read_json(verified(root / "publication.json", sha))
    return original_frame(
        root / "runs" / key / "verified.json", pub["groups"][key], config(point)["id"]
    )


def compare_control(new: Row, old: Row, *, trade_days: bool = False) -> None:
    # Preserve every previously recorded field and only allow the known added observations.
    explicit = {
        "monthly_holding_v1",
        "tp_exit_episodes_v1",
        "tp_sell_wait_v1",
        "month_end_reserves_v1",
        "monthly_tp_signals_v1",
    }
    before, after = old["aggregate_cycles"], new["aggregate_cycles"]
    if trade_days:
        require(
            set(after) == set(before) | {"monthly_trade_days_v1"},
            "unexpected change to the control frame",
        )
        explicit.add("monthly_trade_days_v1")
    require(
        set(before) <= set(after) and set(after) - set(before) <= explicit,
        "unrecognized control observation",
    )
    check = {**new, "aggregate_cycles": {k: after[k] for k in before}}
    if "grid_depth_pct" not in old and F(check["grid_depth_pct"]) == 60:
        del check["grid_depth_pct"]
    require(
        check == old,
        f"historical control {old['id']} changed in "
        + str([k for k in old if check.get(k) != old[k]]),
    )


def monthly(frame: Row, cover: Row, count: int) -> list[Row]:
    require(1 <= count <= 24, "invalid calendar projection")
    perf = frame["performance"]
    day_rows = None
    if "observed_day_masks" in cover:
        day_rows = frame["aggregate_cycles"].get("monthly_trade_days_v1")
        require(isinstance(day_rows, list), "missing trade day evidence")
    day_masks = dict(day_rows or [])
    require(len(day_masks) == len(day_rows or []), "duplicate trade day month")
    obs = frame["aggregate_cycles"]["monthly_holding_v1"][:count]
    scopes = {
        v["venue"]: {m["start_ms"]: m for m in v["monthly"] if m["start_ms"] < obs[-1][0]}
        for v in perf["venues"]
    }
    current = [F(0)] * 7
    output = []
    for i, (m, (end, raw)) in enumerate(zip(perf["total"]["monthly"][:count], obs, strict=True)):
        label = datetime.fromtimestamp(m["start_ms"] / 1000, UTC).strftime("%Y-%m")
        require(
            label == cover["months"][i] and end == m["end_ms"] and len(raw) == 7, "unbound calendar"
        )
        net = F(m["net_profit_closed"]) - F(m["net_loss_closed"])
        start_cost = F(m["spent_open"])
        area, bought, exposure, buy, sell, records, venue_rp = [], [], [], [], [], [], []
        for j, v in enumerate(VENUES):
            principal, cost_ms, closing = map(F, raw[j])
            # A venue can start after day one of its first calendar month.
            vm = next((s for t, s in scopes[v].items() if m["start_ms"] <= t < end), None)
            buys = sells = 0
            vrp = F(0)
            if vm is not None:
                delta = F(vm["spent"]) - F(vm["spent_open"])
                expected = (500 * F(vm["fees"]) - F(vm["realized_gross"]) + delta) / 2
                vrp = F(vm["net_profit_closed"]) - F(vm["net_loss_closed"])
                require(
                    principal == expected
                    and closing == F(vm["spent"])
                    and F(vm["spent_open"]) == current[j]
                    and vrp == F(vm["realized_gross"]) - F(vm["fees"]) + delta / 500,
                    "venue ledger mismatch",
                )
                buys, sells = vm["buy_count"], vm["sell_count"]
            else:
                require(principal == 0 and closing == current[j], "unobserved venue traded")
            n = cover["venues"][v][i][0]
            require(
                min(principal, cost_ms, closing) >= 0 and (n or not (buys + sells)),
                "invalid occupied cost or coverage",
            )
            bought.append(str(principal))
            area.append(str(cost_ms))
            exposure.append(str(closing))
            buy.append(buys)
            sell.append(sells)
            records.append(n)
            venue_rp.append(str(vrp))
        require(
            sum(current) == start_cost
            and sum(map(F, exposure)) == F(m["spent"])
            and sum(map(F, venue_rp)) == net
            and sum(buy) == m["buy_count"]
            and sum(sell) == m["sell_count"]
            and net == F(m["realized_gross"]) - F(m["fees"]) + (F(m["spent"]) - start_cost) / 500,
            "portfolio/venue monthly accounting mismatch",
        )
        output.append(
            dict(
                month=label,
                rp=str(net),
                peak=str(F(m["peak_spent"])),
                opening=str(start_cost),
                purchases=bought,
                cost_ms=area,
                closing=exposure,
                buys=buy,
                sells=sell,
                records=records,
                venue_rp=venue_rp,
            )
        )
        current = list(map(F, exposure))
        if day_rows is not None:
            masks = day_masks.get(m["start_ms"], [[0, 0] for _ in VENUES])
            available = cover["observed_day_masks"][i]
            require(len(masks) == len(VENUES), "trade days miss a venue")
            for (b, s), n, nb, ns in zip(masks, available, buy, sell, strict=True):
                require(
                    type(b) is int
                    and type(s) is int
                    and min(b, s) >= 0
                    and not ((b | s) & ~n)
                    and bool(b) == bool(nb)
                    and bool(s) == bool(ns)
                    and b.bit_count() <= nb
                    and s.bit_count() <= ns,
                    "trade day/count mismatch",
                )
            output[-1].update(observed_days=available, trade_days=masks)
    if day_rows is not None and count == 24:
        require(
            set(day_masks) <= {m["start_ms"] for m in perf["total"]["monthly"]},
            "trade day outside the study period",
        )
    if count == 24:
        occupied_ms = sum(F(x) for m in output for x in m["cost_ms"])
        if "portfolio_selection" in frame:
            require(
                occupied_ms == 60000 * F(frame["portfolio_selection"]["inventory_cost_minutes"]),
                "event-level capital-time integral differs from original observer",
            )
        else:
            from scripts.venue_seats_report import principal_and_time

            principal, minute_samples = principal_and_time(
                frame["total"], frame["balances"]["total"]
            )
            require(
                abs(occupied_ms - 60000 * minute_samples) <= 60000 * principal,
                "cost-time integral exceeds minute-sampling tolerance",
            )
    return output


def outcome(months: list[Row], *, holding_only: bool = False) -> Row:
    require(bool(months), "an empty window cannot be scored")
    net = sum(F(m["rp"]) for m in months)
    peak = max(F(m["peak"]) for m in months)
    cost_time = [sum(F(m["cost_ms"][j]) for m in months) for j in range(7)]
    invested = F(months[0]["opening"]) + sum(F(x) for m in months for x in m["purchases"])
    area = sum(cost_time)
    possible = sum(bool(n) for m in months for n in m["records"])
    activity = sum(b + s > 0 for m in months for b, s in zip(m["buys"], m["sells"], strict=True))
    return dict(
        rp=str(net),
        peak=str(peak),
        pct=str(100 * net / len(months) / peak) if peak else None,
        holding=str(area / invested / DAY_MS) if invested else None,
        **(
            {}
            if holding_only
            else {"concentration": str(100 * max(cost_time) / area) if area else None}
        ),
        venue_cost_ms=list(map(str, cost_time)),
        invested=str(invested),
        active=activity,
        possible=possible,
    )


def extract_round(root: Path, n: int, groups: Row) -> None:
    folder = root / "rounds" / f"{n:02d}"
    s = run.read_json(folder / "study.json")
    c = coverage()
    training: Row = {}
    for arm, configs in sorted(s["configs"].items()):
        for order in ORDERS:
            key = arm + "/" + order
            for cfg, f in zip(configs, source_frames(root, key, groups[key]), strict=True):
                cid = f["id"]
                require(
                    cid == cfg["id"] and order not in training.setdefault(cid, {}),
                    "duplicate or unbound training path",
                )
                training[cid][order] = monthly(f, c, 12)
    # Only this artifact, the fixed grid, and the seed are inputs to the next decision.
    persist_training(folder, dict(months=c["months"][:12], cases=training))


def persist_training(folder: Path, prefix: Row) -> None:
    path = folder / "training.bin"
    save_binary(path, prefix)
    freeze(folder / "training-receipt.json", dict(months=prefix["months"], sha256=run.sha256(path)))


def read_training(folder: Path) -> Row:
    receipt = run.read_json(folder / "training-receipt.json")
    data: Row = read_binary(folder / "training.bin", receipt["sha256"])
    require(data["months"] == receipt["months"], "training receipt calendar differs")
    return data
