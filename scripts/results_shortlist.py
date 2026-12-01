"""Read and project the small, published comparison shown by the results viewer."""

from __future__ import annotations

import hashlib
import zlib
from fractions import Fraction
from pathlib import Path
from statistics import median
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import results_viewer_data as data

COLUMNS = (
    data.Column("rank", "Место"),
    data.Column("role", "Роль", "text"),
    data.BY_KEY["id"],
    data.Column("positive_months_pct", "Прибыльные месяцы в обоих порядках, %"),
    data.Column("hit_months_pct", "Месяцы с PnL >10% в обоих порядках, %"),
    data.Column("return_olhc", "PnL O→L→H→C, %"),
    data.Column("return_ohlc", "PnL O→H→L→C, %"),
    data.Column("median_olhc", "Медиана за месяц O→L→H→C, %"),
    data.Column("median_ohlc", "Медиана за месяц O→H→L→C, %"),
    data.Column("sharpe_olhc", "Sharpe O→L→H→C"),
    data.Column("sharpe_ohlc", "Sharpe O→H→L→C"),
    data.Column("sortino_olhc", "Sortino O→L→H→C"),
    data.Column("sortino_ohlc", "Sortino O→H→L→C"),
    data.BY_KEY["step_pct"],
    data.BY_KEY["tp_pct"],
    data.Column("special_tp", "TP первой позиции после углублённого входа, %"),
    data.BY_KEY["exchange_tp_pct"],
    data.BY_KEY["global_tp_pct"],
    data.BY_KEY["buy_floor_pct"],
)
BY_KEY = {column.key: column for column in COLUMNS}
MONTH_NAMES = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)


def month_label(month: str) -> str:
    year, number = month.split("-")
    return f"{MONTH_NAMES[int(number) - 1]} {year}"


def period_label(period: str, window: list[str]) -> str:
    if period != "overall":
        return month_label(period)
    first, last = window
    if first == last:
        return month_label(first)
    return f"{month_label(first)} — {month_label(last).lower()}"


def coverage_note(records: list[dict[str, Any]], period: str, window: list[str]) -> str:
    selected = [r for r in records if period == "overall" or r["month"] == period]
    if not selected:
        return ""
    parts = []
    bounds = [selected[0]["month"], selected[-1]["month"]]
    if period == "overall" and bounds != window:
        parts.append(f"Месяцы с данными: {period_label('overall', bounds)}.")
    partial = [month_label(r["month"]) for r in selected if not r["complete_month"]]
    if partial:
        parts.append("Неполные месяцы: " + ", ".join(partial) + ".")
    return " ".join(parts)


def load(path: Path, expected_sha256: str) -> dict[str, Any]:
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != expected_sha256:
        raise ValueError("Контрольная сумма публикации не совпадает")
    report: dict[str, Any] = msgpack.unpackb(zlib.decompress(blob), raw=False)
    rows = report["rows"]
    if (
        report["schema"] != "grid-results-shortlist-v1"
        or [r["rank"] for r in rows] != list(range(1, 11))
        or len({r["id"] for r in rows}) != 10
    ):
        raise ValueError("В публикации должны быть десять уникальных конфигураций по порядку мест")
    # All ten configurations ran on the same inputs. Verify the shared calendar
    # before using it for the period selector and exchange coverage notes.
    calendars = {
        scope: [(m["month"], m["complete_month"]) for m in orders["olhc"]]
        for scope, orders in rows[0]["monthly"].items()
    }
    portfolio = [m for m, _ in calendars["total"]]
    if (
        not portfolio
        or portfolio != sorted(set(portfolio))
        or report["window"] != [portfolio[0], portfolio[-1]]
    ):
        raise ValueError("Даты публикации расходятся с месячными итогами портфеля")
    for row in rows:
        if row["monthly"].keys() != calendars.keys() or any(
            [(m["month"], m["complete_month"]) for m in row["monthly"][scope][order]] != dates
            for scope, dates in calendars.items()
            for order in ("olhc", "ohlc")
        ):
            raise ValueError("Календари конфигураций или порядков цен расходятся")
    return report


def table_rows(report: dict[str, Any], venue: str, period: str) -> list[data.Row]:
    rows: list[data.Row] = []
    for profile in report["rows"]:
        rank, config_id = profile["rank"], profile["id"]
        roles = []
        if rank == 1:
            roles.append("Лидер")
        if config_id == report["control_id"]:
            roles.append("Контроль")
        row: data.Row = {"rank": rank, "id": config_id, "role": " · ".join(roles)}
        periods = profile["monthly"].get(venue, {})
        per_path: list[dict[str, tuple[Fraction, Fraction]]] = []
        for order in ("olhc", "ohlc"):
            selected = [
                month
                for month in periods.get(order, [])
                if period == "overall" or month["month"] == period
            ]
            if period == "overall":
                source = profile["overall"].get(venue, {}).get(order, {})
            else:
                source = selected[0] if selected else {}
            # The published overall return includes partial months and uses the peak
            # for this scope and path. A monthly record has its own denominator.
            for metric in ("return", "sharpe", "sortino"):
                value = source.get("return_pct" if metric == "return" else metric)
                row[f"{metric}_{order}"] = Fraction(value) if value is not None else None
            complete = {
                m["month"]: (Fraction(m["net_usdt"]), Fraction(m["peak_spent_usdt"]))
                for m in selected
                if m["complete_month"]
            }
            rates = [pnl * 100 / spent for pnl, spent in complete.values() if spent]
            row[f"median_{order}"] = median(rates) if rates else None
            per_path.append(complete)
        common = per_path[0].keys() & per_path[1].keys()
        positive = sum(all(s[m][0] > 0 for s in per_path) for m in common)
        hits = sum(all(10 * s[m][0] > s[m][1] > 0 for s in per_path) for m in common)
        row["positive_months_pct"] = Fraction(100 * positive, len(common)) if common else None
        row["hit_months_pct"] = Fraction(100 * hits, len(common)) if common else None
        config = profile["parameters"]
        for src, dst in (
            ("step_pct", "step_pct"),
            ("tp_pct", "tp_pct"),
            ("stale_initial_position_tp_pct", "special_tp"),
            ("exchange_tp_pct", "exchange_tp_pct"),
            ("global_tp_pct", "global_tp_pct"),
            ("grid_depth_pct", "buy_floor_pct"),
        ):
            value = config.get(src)
            row[dst] = (
                None
                if value is None
                else Fraction(str(value)) * (-1 if dst == "buy_floor_pct" else 1)
            )
        rows.append(row)
    return rows
