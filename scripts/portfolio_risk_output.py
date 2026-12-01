"""Exact monthly pair evidence and rankings for the historical risk study."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction
from functools import lru_cache
from itertools import islice
from typing import Any, cast

from scripts.research_accounting_output import require
from scripts.results_accounting import Publication, _blocks, _shard
from scripts.results_viewer_jobs import DetailCatalog

METRICS = ("total_pnl", "p", "rp")
PAIR_FIELDS = (
    "ordinal",
    "p",
    "rp",
    "pnl",
    "fees",
    "peak_spent",
    "spent",
    "quantity",
    "value",
    "last_ms",
    "buy_count",
    "sell_count",
    "decisions",
)


def month_ordinal(timestamp: int) -> int:
    date = datetime.fromtimestamp(timestamp // 1000, UTC)
    return date.year * 12 + date.month - 1


@lru_cache(maxsize=2048)
def _observation_months(begin: int, end: int, first: int, last: int) -> int:
    first, last = max(begin, first), min(end - 1, last)
    if first > last:
        return 0
    origin = month_ordinal(begin)
    lo, hi = month_ordinal(first) - origin, month_ordinal(last) - origin + 1
    return (1 << hi) - (1 << lo)


def _scope_reports(frame: dict[str, Any]) -> dict[str, Any]:
    report = frame["performance"]
    return {"total": report["total"], **{v["venue"]: v for v in report["venues"]}}


def _signed(row: dict[str, Any]) -> Fraction:
    return Fraction(row["net_profit_closed"]) - Fraction(row["net_loss_closed"])


def _scaled(raw: Any, denominator: int) -> int:
    value = Fraction(raw) * denominator
    require(value.denominator == 1, "aggregate is outside its declared money scale")
    return value.numerator


def _additive(row: dict[str, Any], denominator: int) -> tuple[int, ...]:
    profit = _scaled(row["net_profit_closed"], denominator)
    return (
        profit,
        profit - _scaled(row["net_loss_closed"], denominator),
        _scaled(row["total_pnl"], denominator),
        _scaled(row["fees"], denominator),
        row["buy_count"],
        row["sell_count"],
    )


def _add(totals: list[int], values: tuple[int, int, int, int, int, int], factor: int) -> None:
    for i in range(4):
        totals[i] += values[i] * factor
    totals[4] += values[4]
    totals[5] += values[5]


def _pair_values(row: list[Any]) -> tuple[int, int, int, int, int, int]:
    return int(row[1]), int(row[2]), int(row[3]), int(row[4]), row[10], row[11]


def _zero() -> list[int]:
    return [0, 0, 0, 0, 0, 0]


def verify_pairs(frame: dict[str, Any], sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Reconcile all additive amounts in source quanta, without per-row Fraction work."""
    report = cast(dict[str, Any], frame["pair_months"])
    require(
        report["schema"] == "grid-pair-months-v1" and tuple(report["fields"]) == PAIR_FIELDS,
        "unknown monthly pair layout",
    )
    scopes = _scope_reports(frame)
    scale = {name: int(scope["money_scale_denominator"]) for name, scope in scopes.items()}
    begin, end = report["start_ms"], report["end_ms"]
    origin = month_ordinal(begin)
    months = month_ordinal(end - 1) - origin + 1
    require(end > begin and 0 < months <= 2_400, "invalid pair calendar")
    periods = {name: _zero() for name in scopes}
    monthly: dict[str, defaultdict[int, list[int]]] = {name: defaultdict(_zero) for name in scopes}
    decision_count = len(report["decision_fields"])
    with_policy = "portfolio_selection" in frame
    seen = set()
    for index, money, quantity, overall, rows in report["pairs"]:
        require(
            type(index) is int and 0 <= index < len(sources) and index not in seen,
            "invalid or repeated pair ordinal",
        )
        seen.add(index)
        source = sources[index]
        venue = source["venue"]
        divisor = int(money)
        require(divisor > 0 and int(quantity) > 0, "invalid pair money or quantity scale")
        global_factor, remainder = divmod(scale["total"], divisor)
        local_factor, local_remainder = divmod(scale[venue], divisor)
        require(not remainder and not local_remainder, "pair scale cannot reconcile to scope")
        require(
            len(overall) == len(PAIR_FIELDS) and overall[0] is None,
            "missing whole-period pair row",
        )
        last = -1
        mask = 0
        sums, peak = _zero(), 0
        decisions = [0] * decision_count
        for row in rows:
            require(len(row) == len(PAIR_FIELDS), "invalid pair row width")
            month = row[0]
            require(type(month) is int and last < month < months, "pair month out of order")
            last = month
            mask |= 1 << month
            p, rp, pnl, fees, buys, sells = values = _pair_values(row)
            month_peak, spent, held, value = (int(row[i]) for i in range(5, 9))
            require(
                p >= max(0, rp)
                and fees >= 0
                and month_peak >= spent >= 0
                and held >= 0
                and value >= 0
                and buys >= 0
                and sells >= 0,
                "invalid pair monthly accounting",
            )
            if row[9] is not None:
                require(begin <= row[9] < end, "invalid pair mark time")
            if with_policy:
                require(
                    len(row[12]) == decision_count
                    and all(type(n) is int and n >= 0 for n in row[12]),
                    "invalid pair decisions",
                )
                for i, n in enumerate(row[12]):
                    decisions[i] += n
            else:
                require(row[12] is None, "baseline has selection decisions")
            _add(sums, (p, rp, pnl, fees, buys, sells), 1)
            _add(monthly["total"][month], values, global_factor)
            _add(monthly[venue][month], values, local_factor)
            peak = max(peak, month_peak)
        require(
            tuple(sums) == _pair_values(overall)
            and peak == int(overall[5])
            and (decisions if with_policy else None) == overall[12],
            "pair months do not reconcile to its period",
        )
        if rows:
            require(rows[-1][6:10] == overall[6:10], "pair ending inventory differs")
        audit = source.get("audit", {})
        if audit.get("missing_minutes") == 0:
            expected = _observation_months(begin, end, source["first_ms"], source["last_ms"])
            if int(overall[6]) > 0:
                require(expected > 0, "position without observations")
                expected |= (1 << months) - (1 << (expected.bit_length() - 1))
            require(mask & expected == expected, "gap in observed or carried pair months")
        _add(periods["total"], _pair_values(overall), global_factor)
        _add(periods[venue], _pair_values(overall), local_factor)
    require(len(seen) == len(sources), "pair report lost a market")
    for name, scope in scopes.items():
        require(
            tuple(periods[name]) == _additive(scope["overall"], scale[name]),
            f"pair period totals differ for {name}",
        )
        for record in scope["monthly"]:
            slot = month_ordinal(record["start_ms"]) - origin
            require(
                tuple(monthly[name][slot]) == _additive(record, scale[name]),
                f"pair monthly totals differ for {name}/{slot}",
            )
    return report


def score_input(scope: dict[str, Any], start: int) -> list[list[Any]]:
    """A compact exact representation for all three ranking methods."""
    origin = month_ordinal(start)
    words = [[0, 0] for _ in METRICS]
    for month in scope["monthly"]:
        if not month["complete_month"]:
            continue
        slot = month_ordinal(month["start_ms"]) - origin
        require(0 <= slot < 64, "ranking window exceeds the encoded calendar")
        bit, peak = 1 << slot, Fraction(month["peak_spent"])
        profit = Fraction(month["net_profit_closed"])
        for word, amount in zip(
            words, (Fraction(month["total_pnl"]), profit, _signed(month)), strict=True
        ):
            if amount > 0:
                word[0] |= bit
            if peak > 0 and 10 * amount > peak:
                word[1] |= bit
    overall = scope["overall"]
    amounts = (overall["total_pnl"], overall["net_profit_closed"], str(_signed(overall)))
    return [[*word, amount] for word, amount in zip(words, amounts, strict=True)]


def rankings(left: dict[str, Any], right: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    require(left.keys() == right.keys() and bool(left), "ranking scenarios cover different IDs")
    result: dict[str, list[dict[str, Any]]] = {}
    for i, name in enumerate(METRICS):
        scored = []
        for cid, rows in left.items():
            first, second = rows[i], right[cid][i]
            score = (
                (first[0] & second[0]).bit_count(),
                (first[1] & second[1]).bit_count(),
                min(Fraction(first[2]), Fraction(second[2])),
            )
            scored.append((score, cid))
        scored.sort(key=lambda item: item[1])
        scored.sort(key=lambda item: item[0], reverse=True)
        result[name] = [
            {
                "id": cid,
                "positive_months": score[0],
                "months_above_10_pct": score[1],
                "worst_usdt": str(score[2]),
            }
            for score, cid in scored
        ]
    return result


def write_extra(
    cat: DetailCatalog, ordinal: int, frame: dict[str, Any], sources: list[dict[str, Any]]
) -> None:
    pair_report = verify_pairs(frame, sources)
    cat.put("pair_months", "total", ordinal, pair_report)
    scopes = _scope_reports(frame)
    stats = {
        name: [[m["start_ms"], m["net_profit_closed"], str(_signed(m))] for m in scope["monthly"]]
        for name, scope in scopes.items()
    }
    cat.put(
        "risk",
        "total",
        ordinal,
        {
            "id": frame["id"],
            "scores": score_input(scopes["total"], pair_report["start_ms"]),
            "closed_by_month": stats,
            "selection": frame.get("portfolio_selection"),
            "exposure": frame.get("exposure"),
        },
    )


def _parent_frames(
    pub: Publication,
    group: str,
    period: str,
    order: str,
    kind: str,
    scope: str,
    first: int,
    end: int,
) -> Iterator[dict[str, Any]]:
    for part in pub._parts(group, period, order):
        start, stop = max(first, part["first"]), min(end, part["end"])
        if start >= stop:
            continue
        with closing(DetailCatalog(_shard(pub.root, part))) as cat:
            if kind != "table":
                yield from _blocks(cat, kind, scope, start, stop)
                continue
            (page_start,) = cat.connection.execute(
                "SELECT max(ordinal) FROM records WHERE kind='table' AND scope=? AND ordinal<=?",
                (scope, start),
            ).fetchone()
            pages = _blocks(cat, kind, scope, page_start, stop)
            rows = (
                dict(zip(page["fields"], values, strict=True))
                for page in pages
                for values in page["rows"]
            )
            yield from islice(rows, start - page_start, stop - page_start)


def baseline_rows(
    pub: Publication, group: str, period: str, order: str, first: int, end: int
) -> Iterable[tuple[dict[str, Any], ...]]:
    """Read a bounded section of each parent index once, in configuration order."""
    scopes = ("total", *pub.manifest["venues"])
    streams = [
        _parent_frames(pub, group, period, order, kind, scope, first, end)
        for kind, scope in (
            ("binding", "total"),
            ("months", "total"),
            *(("table", s) for s in scopes),
        )
    ]
    return zip(*streams, strict=True)
