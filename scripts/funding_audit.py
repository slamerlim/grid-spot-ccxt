"""Check the seven isolated opening balances on the existing dated-rules fill ledger."""

from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts.research_accounting_output import require
from scripts.results_accounting import METRICS
from scripts.tp_adaptive_panel import VENUES

SCHEMA = "grid-venue-funding-v1"
Row = dict[str, Any]
FREE = METRICS.index("quote_free")
USED = METRICS.index("quote_used")


class FundingCheck:
    """Daily free quote is relative to zero and excludes fees on outstanding BUYs."""

    def __init__(self, funding: Row):
        require(isinstance(funding, dict) and funding.keys() == set(VENUES), "funding venues")
        self.funding = funding
        self.initial = {v: F(q) for v, q in funding.items()}
        self.total = sum(self.initial.values(), F())
        require(min(self.initial.values()) >= 0 and self.total > 0, "invalid opening capital")
        self.low: dict[str, F] = {}
        self.after_fee = self.initial.copy()

    def observe_day(self, event: Row) -> None:
        # Scope and row ordering are checked independently by verify_packets.
        j = event["scope_index"]
        if not j:
            return
        v = VENUES[j - 1]
        free, used = event["ohlc"][FREE], event["ohlc"][USED]
        low = self.initial[v] + F(free[2])
        self.low[v] = min(self.low.get(v, low), low)
        # Intraday highs of quote_used and lows of quote_free need not coincide.
        # Only opening and closing edges are simultaneous observations.
        self.after_fee[v] = min(
            self.after_fee[v],
            low,
            *(self.initial[v] + F(free[i]) - F(used[i]) / 500 for i in (0, 3)),
        )
        require(self.after_fee[v] >= 0, f"insufficient venue cash on {v} at {event['day_ms']}")

    def finish(self, frame: Row, result: Row) -> Row:
        balances = frame["balances"]
        report = frame["venue_funding_v1"]
        require(
            self.low.keys() == report.keys() == self.initial.keys()
            and F(balances["total"]["capital"]) == self.total,
            "incomplete or inconsistent funding",
        )
        needed = {}
        refusals = {}
        minimum = {}
        for v, b in zip(VENUES, balances["venues"], strict=True):
            info = report[v]
            value = F(info["minimum_free"])
            require(
                b["venue"] == v
                and F(b["capital"]) == F(info["initial"]) == self.initial[v]
                and type(info["refusals"]) is int
                and info["refusals"] >= 0
                and 0 <= value <= self.after_fee[v],
                f"inconsistent funded balance for {v}",
            )
            minimum[v] = str(value)
            needed[v] = self.initial[v] - value
            refusals[v] = info["refusals"]
        return dict(
            funding=self.funding,
            initial_capital=str(self.total),
            required_by_venue={v: str(q) for v, q in needed.items()},
            required_capital=str(sum(needed.values(), F())),
            min_quote_free={v: str(q) for v, q in self.low.items()},
            min_quote_free_after_reserve=minimum,
            funding_refusals=refusals,
            total_refusals=sum(refusals.values()),
            monthly_rp_on_capital_pct=float(100 * F(result["rp"]) / result["months"] / self.total),
        )


def verify(
    folder: Path,
    *,
    measured: bool = False,
    wick_sells: dict[str, set[tuple[int, str]]] | None = None,
) -> list[Row]:
    """Use the dated-rules verifier, including its exact FIFO, fee and delisting checks."""
    from scripts.market_rules_audit import verify as check_rules

    rows = check_rules(folder, wick_sells=wick_sells) if wick_sells else check_rules(folder)
    return check_funded(rows, measured)


def check_funded(rows: list[Row], measured: bool = False) -> list[Row]:
    require(
        bool(rows)
        and all(
            ("funding" in r) != measured
            and (not measured or "required_by_venue" in r)
            and r["mode"] == "block_all"
            and r["market_rules"]["policy"] == "B1"
            for r in rows
        ),
        "expected fully funded B1 study with all BUYs blocked after notices",
    )
    return rows
