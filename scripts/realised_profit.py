"""Positive closing results from audited SELL fills, by UTC day and venue."""

from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from typing import Any

from scripts.portfolio_funding_tapes import UNIT, units
from scripts.results_accounting import DAY

# The LIMIT engine charges 1/500 on each leg. Retain the common denominator
# through aggregation, including sub-lots released after a change of units.
SCALE = 500 * UNIT * UNIT
Row = dict[str, Any]


class ClosedDays:
    def __init__(self) -> None:
        self.days: dict[tuple[str, int], list[Any]] = defaultdict(lambda: [0, 0, 0])

    def add(self, phase: Row) -> None:
        day = phase["at"] // DAY
        for (symbol, buy, price, movement), audit in zip(
            phase["fills"], phase["audit"], strict=True
        ):
            if buy is True:
                continue
            # Executed amount uses the order's own tick. A SELL's negative
            # spent movement releases just the cost basis of the quantity sold.
            proceeds = units(price) * units(audit[2]) * int(audit[3])
            released = -units(movement) * UNIT
            if proceeds <= 0 or released <= 0 or buy is not False:
                raise ValueError("Invalid audited SELL")
            net = 499 * proceeds - 501 * released
            cell = self.days[symbol.partition(":")[0], day]
            if net > 0:
                cell[0] += net
            cell[1] += net
            cell[2] += 1

    def checked(self, stats: dict[str, Row]) -> dict[str, list[tuple[int, str]]]:
        """Reconcile wins, signed PnL and the number of SELLs separately per scope."""
        rows: dict[str, list[tuple[int, str]]] = {scope: [] for scope in stats}
        totals = {scope: [0, 0, 0] for scope in stats}
        portfolio: dict[int, int | Fraction] = defaultdict(int)
        for (venue, day), (wins, net, sells) in sorted(self.days.items()):
            if venue == "total" or venue not in stats:
                raise ValueError("Invalid venue")
            for scope in (venue, "total"):
                result = totals[scope]
                result[0] += wins
                result[1] += net
                result[2] += sells
            if wins:
                rows[venue].append((day, str(Fraction(wins, SCALE))))
                portfolio[day] += wins
        rows["total"] = [(d, str(Fraction(x, SCALE))) for d, x in sorted(portfolio.items())]
        for scope, (positive, signed, count) in totals.items():
            saved = stats[scope]
            if (
                count != saved["sell_count"]
                or Fraction(signed, SCALE) != Fraction(saved["rp"])
                or Fraction(positive, SCALE) != Fraction(saved["profit_closed"])
            ):
                raise ValueError(f"Daily SELL totals disagree with published {scope} accounting")
        return rows
