"""Exact portfolio funding, realized returns, holding and observed trading calendars."""

from __future__ import annotations

from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.portfolio_funding_tapes import Peaks, load_scopes
from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS, read_binary
from scripts.tp_adaptive_panel import DAY_MS, VENUES

Row = dict[str, Any]


@lru_cache(maxsize=80)
def compact(path: str, sha: str) -> tuple[Any, Any]:
    doc = read_binary(Path(path), sha)
    return load_scopes(doc), doc["age"]


def ratio(x: F, y: F) -> str | None:
    return str(x / y) if y else None


class Comparison:
    def __init__(self, books: Row, tapes: Row, binary: Path, edges: list[int]) -> None:
        self.books, self.tapes = books, tapes
        self.peak = Peaks(binary, edges)
        self._summaries: dict[tuple[str, str, int, int], Row] = {}

    def series(self, key: str, o: str) -> tuple[Any, Any]:
        ref = self.tapes[o][key]
        return compact(ref["path"], ref["sha256"])

    def component(self, k: str, o: str, a: int, b: int) -> Row:
        key = k, o, a, b
        if key in self._summaries:
            return self._summaries[key]
        ms = self.books[k]["monthly"][o][a:b]
        _, ages = self.series(k, o)
        result: Row = dict(
            rp=sum(F(m["rp"]) for m in ms),
            invested=F(ms[0]["opening"]) + sum(F(x) for m in ms for x in m["purchases"]),
            area=sum(F(x) for m in ms for x in m["cost_ms"]),
            open=sum(map(F, ms[-1]["closing"])),
            open_age=sum(map(F, ages[b - 1]["open_age"])),
            closed=sum(F(x) for m in ages[a:b] for x in m["closed_principal"]),
            closed_age=sum(F(x) for m in ages[a:b] for x in m["closed_age"]),
            buys=[sum(m["buys"][i] for m in ms) for i in range(7)],
            sells=[sum(m["sells"][i] for m in ms) for i in range(7)],
            active=[
                sum((1 << j) for j, m in enumerate(ms) if m["buys"][i] + m["sells"][i])
                for i in range(7)
            ],
            sell_days=[
                sum(m["trade_days"][i][1] << (32 * j) for j, m in enumerate(ms)) for i in range(7)
            ],
            observed=[
                sum(m["observed_days"][i] << (32 * j) for j, m in enumerate(ms)) for i in range(7)
            ],
            possible=sum(bool(n) for m in ms for n in m["records"]),
        )
        require(
            result["invested"] == result["open"] + result["closed"],
            "closed principal identity failed",
        )
        previous = sum(map(F, ages[a - 1]["open_age"])) if a else F()
        require(
            result["area"] == result["closed_age"] + result["open_age"] - previous,
            "holding duration identity failed",
        )
        self._summaries[key] = result
        return result

    def summary(
        self, left: str, right: str, o: str, p: list[list[F]], a: int = 0, b: int = 24
    ) -> Row:
        x, y = [self.component(k, o, a, b) for k in (left, right)]
        require(
            x["observed"] == y["observed"] and x["possible"] == y["possible"],
            "portfolio coverage differs",
        )
        peak = [max(s[a:b]) for s in p]
        net = x["rp"] + y["rp"]
        reserve = sum(peak[:7], F())
        require(peak[7] <= reserve, "pooled peak exceeds local funding")
        ven = {}
        for i, v in enumerate(VENUES):
            observed = x["observed"][i]
            sells = x["sell_days"][i] | y["sell_days"][i]
            require(sells & ~observed == 0, "SELL outside observed days")
            ven[v] = dict(
                buys=x["buys"][i] + y["buys"][i],
                sells=x["sells"][i] + y["sells"][i],
                active_months=(x["active"][i] | y["active"][i]).bit_count(),
                sell_days=sells.bit_count(),
                observed_days=observed.bit_count(),
                peak_spent=str(peak[i]),
            )
        possible = x["possible"]
        active = sum(v["active_months"] for v in ven.values())
        floor = min(
            (F(v["sell_days"], v["observed_days"]) for v in ven.values() if v["observed_days"]),
            default=None,
        )
        return dict(
            rp=str(net),
            pooled_peak=str(peak[7]),
            venue_funding=str(reserve),
            pooled_pct=ratio(100 * net, (b - a) * peak[7]),
            funded_pct=ratio(100 * net, (b - a) * reserve),
            holding_days=ratio(x["area"] + y["area"], DAY_MS * (x["invested"] + y["invested"])),
            open_days=ratio(x["open_age"] + y["open_age"], DAY_MS * (x["open"] + y["open"])),
            closed_days=ratio(
                x["closed_age"] + y["closed_age"], DAY_MS * (x["closed"] + y["closed"])
            ),
            open_principal=str(x["open"] + y["open"]),
            closed_principal=str(x["closed"] + y["closed"]),
            sell_day_share=str(floor) if floor is not None else None,
            active=active,
            possible=possible,
            venues=ven,
        )

    def pair(self, left: str, right: str) -> Row:
        result = {}
        for o in ORDERS:
            x, _ = self.series(left, o)
            y, _ = self.series(right, o)
            ps = [self.peak(a, b) for a, b in zip(x, y, strict=True)]
            result[o] = dict(
                peaks=[list(map(str, scope)) for scope in ps],
                summary=self.summary(left, right, o, ps),
            )
        return dict(books=[left, right], orders=result)


def robust(row: Row) -> Row:
    orders = [row["orders"][o]["summary"] for o in ORDERS]

    def lower(field: str) -> F | None:
        return (
            min(F(s[field]) for s in orders) if all(s[field] is not None for s in orders) else None
        )

    pooled, funded, sells = lower("pooled_pct"), lower("funded_pct"), lower("sell_day_share")
    hold = (
        max(F(s["holding_days"]) for s in orders)
        if all(s["holding_days"] is not None for s in orders)
        else None
    )
    both = min(pooled, funded) if pooled is not None and funded is not None else None
    return dict(
        pooled=pooled,
        funded=funded,
        joint=both,
        holding=hold,
        sells=sells,
        coverage=all(s["possible"] > 0 and s["active"] == s["possible"] for s in orders),
        passed=both is not None
        and both >= 10
        and all(s["active"] == s["possible"] and s["possible"] for s in orders),
    )


def representatives(rows: Row) -> Row:
    scores = {
        k: v
        for k, r in rows.items()
        if (v := robust(r))["coverage"]
        and v["joint"] is not None
        and v["holding"] is not None
        and v["sells"] is not None
    }
    hits = [k for k, s in scores.items() if s["passed"]]
    if not scores:
        return dict(hits=0, eligible=0, best=None, shortest=None, sells=None, gap=None)
    best = min(
        scores, key=lambda k: (-scores[k]["joint"], scores[k]["holding"], -scores[k]["sells"], k)
    )
    shortest = (
        min(hits, key=lambda k: (scores[k]["holding"], -scores[k]["sells"], -scores[k]["joint"], k))
        if hits
        else None
    )
    frequent = (
        min(hits, key=lambda k: (-scores[k]["sells"], scores[k]["holding"], -scores[k]["joint"], k))
        if hits
        else None
    )
    return dict(
        hits=len(hits),
        eligible=len(scores),
        best=best,
        shortest=shortest,
        sells=frequent,
        gap=str(max(F(), 10 - scores[best]["joint"])),
    )
