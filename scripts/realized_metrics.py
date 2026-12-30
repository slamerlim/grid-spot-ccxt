"""Exact amounts for one portfolio/venue over one period, never a gallery index row."""

from collections.abc import Mapping
from fractions import Fraction
from typing import Any


def _read(stats: Mapping[str, Any], *names: str) -> Fraction | None:
    values = {Fraction(stats[k]) for k in names if stats.get(k) is not None}
    if len(values) > 1:
        raise ValueError(f"Conflicting amounts for {names[0]}")
    return values.pop() if values else None


def realized_amounts(stats: Mapping[str, Any]) -> dict[str, Fraction | None]:
    """Read old full-period amounts and new names. A signed total alone cannot give RP."""
    profit = _read(stats, "realized_profit", "profit_closed", "net_profit_closed")
    loss = _read(stats, "realized_loss", "loss_closed", "net_loss_closed")
    net = _read(stats, "realized_pnl", "rp")
    total = _read(stats, "total_pnl")
    unrealized = _read(stats, "unrealized_pnl")
    if profit is not None and net is not None and loss is None:
        loss = profit - net
    if profit is not None and profit < 0:
        raise ValueError("Сумма прибыльных закрытий не может быть отрицательной")
    if loss is not None and loss < 0:
        raise ValueError("Сумма убытков не может быть отрицательной")
    if profit is not None and loss is not None:
        if net is not None and net != profit - loss:
            raise ValueError("Inconsistent realized PnL")
        net = profit - loss
    if total is not None and net is not None:
        if unrealized is not None and unrealized != total - net:
            raise ValueError("Inconsistent total PnL")
        unrealized = total - net
    return dict(
        realized_profit=profit,
        realized_loss=loss,
        realized_pnl=net,
        unrealized_pnl=unrealized,
        total_pnl=total,
    )


def monthly_realized_pnl(stats: Mapping[str, Any], months: int | None) -> Fraction | None:
    """Calendar-month average of all net closures, including losses."""
    if months and months > 0:
        net = realized_amounts(stats)["realized_pnl"]
        if net is not None:
            return net / months
    return _read(stats, "monthly_realized_pnl_usdt", "monthly_rp_usdt")


def equity_result(source: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a funded Equity result without modifying the legacy ledger or its hashes."""
    row = dict(source)
    capital, end = Fraction(row["initial_capital"]), Fraction(row["ending_equity"])
    months, peak = row["months"], Fraction(row["spent_peak"])
    if capital <= 0 or type(months) is not int or months <= 0 or peak < 0:
        raise ValueError("Invalid period or capital")
    row.setdefault("total_pnl", str(end - capital))
    amounts = realized_amounts(row)
    if amounts["total_pnl"] != end - capital:
        raise ValueError("Inconsistent ending Equity")
    for field in (
        "rp",
        "profit_closed",
        "loss_closed",
        "net_profit_closed",
        "net_loss_closed",
        "monthly_rp_pct",
        "monthly_rp_on_capital_pct",
    ):
        row.pop(field, None)
    for key, value in amounts.items():
        if value is None:
            raise ValueError("Missing Equity component")
        row[key] = str(value)
        if key != "unrealized_pnl":
            monthly = value / months
            row[f"monthly_{key}_usdt"] = str(monthly)
            row[f"monthly_{key}_pct_of_initial_capital"] = str(100 * monthly / capital)
            row[f"monthly_{key}_pct_of_peak_spent"] = str(100 * monthly / peak) if peak else None
    # Old funding summaries stored these two ratios as floats. Check them only
    # at their original precision. All new rates above come from exact amounts.
    for old, base in (
        ("monthly_rp_pct", "peak_spent"),
        ("monthly_rp_on_capital_pct", "initial_capital"),
    ):
        expected = row[f"monthly_realized_pnl_pct_of_{base}"]
        if source.get(old) is not None and (
            expected is None or float(Fraction(source[old])) != float(Fraction(expected))
        ):
            raise ValueError(f"Conflicting legacy rate for {old}")
    for old, new in (
        ("daily_rp_20251229", "daily_realized_pnl_20251229"),
        ("negative_realized_days", "negative_realized_pnl_days"),
        ("worst_realized_day", "worst_realized_pnl_day"),
        ("worst_realized_day_ms", "worst_realized_pnl_day_ms"),
    ):
        if old in row:
            if new in row and row[new] != row[old]:
                raise ValueError(f"Conflicting values for {new}")
            row[new] = row.pop(old)
    return row
