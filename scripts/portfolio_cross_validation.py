"""Apply the seven-day holding and thirty-percent SELL-day rule inside each validation fold."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from fractions import Fraction as F
from functools import cache
from typing import Any

import numpy as np

from scripts.portfolio_cross_leaders import leaders
from scripts.portfolio_funding_results import Comparison, robust
from scripts.portfolio_funding_validation import QUARTERS, Trial, interval, number
from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS
from scripts.tp_adaptive_panel import DAY_MS

Row = dict[str, Any]
PREFIXES = tuple(tuple(range(n)) for n in (4, 5, 6, 7))
PARTS = QUARTERS + PREFIXES + (tuple(range(8)),)
PART_MASK = np.asarray([[int(q in part) for q in range(8)] for part in PARTS], dtype=np.int64)


def holding_margins(months: list[Row]) -> list[F]:
    area: list[F] = []
    opening: list[F] = []
    for q in range(8):
        ms = months[3 * q : 3 * q + 3]
        area.append(
            sum((number(x) for m in ms for x in m["cost_ms"]), F())
            - 7 * DAY_MS * sum((number(x) for m in ms for x in m["purchases"]), F())
        )
        opening.append(7 * DAY_MS * number(ms[0]["opening"]))
    # Every disconnected test interval inherits its own opening inventory exactly once.
    return [
        sum((area[q] - (opening[q] if q - 1 not in part else 0) for q in part), F())
        for part in PARTS
    ]


def sale_pass(a: list[Row], b: list[Row]) -> np.ndarray:
    margins = np.zeros((8, 7), dtype=np.int64)
    for i, (x, y) in enumerate(zip(a, b, strict=True)):
        require(x["observed_days"] == y["observed_days"], "fold calendars differ")
        for v, observed in enumerate(x["observed_days"]):
            sold = x["trade_days"][v][1] | y["trade_days"][v][1]
            require(not (sold & ~observed), "sale outside fold calendar")
            margins[i // 3, v] += 10 * sold.bit_count() - 3 * observed.bit_count()
    return np.all(PART_MASK @ margins >= 0, axis=1)


def practical_validation(cmp: Comparison, rows: Row) -> Row:
    @cache
    def margins(k: str, o: str) -> list[F]:
        return holding_margins(cmp.books[k]["monthly"][o])

    @cache
    def sales(a: str, b: str, o: str) -> np.ndarray:
        return sale_pass(cmp.books[a]["monthly"][o], cmp.books[b]["monthly"][o])

    trials, flags, aliases = {}, {}, {}
    by_path: dict[tuple[str, bytes], str] = {}
    for k in sorted(rows):
        r = rows[k]
        a, b = r["books"]
        ok = np.ones(len(PARTS), dtype=bool)
        for o in ORDERS:
            ok &= sales(*sorted([a.removeprefix("2*"), b.removeprefix("2*")]), o)
            ok &= np.asarray(
                [x + y <= 0 for x, y in zip(margins(a, o), margins(b, o), strict=True)]
            )
        t = Trial(r, cmp.books)
        require(
            bool(ok[-1]) == (robust(r)["holding"] <= 7 and robust(r)["sells"] >= F(3, 10)),
            "independent practical limits differ",
        )
        alias = by_path.setdefault((t.signature, ok.tobytes()), k)
        aliases[k] = alias
        trials[k], flags[k] = t, ok
    common = [k for k in by_path.values() if not trials[k].missing]
    scores = {k: [x for p in QUARTERS if (x := trials[k].score(p)) is not None] for k in common}
    stable = [k for k in common if len(scores[k]) == len(QUARTERS)]
    folds: list[Row] = []
    failures, retained = F(), F()
    for j, part in enumerate(QUARTERS):
        allowed = [k for k in stable if flags[k][j]]
        if not allowed or len(stable) < 2:
            folds.append(dict(train=part, eligible=len(allowed), defined=False))
            continue
        best = max(scores[k][j] for k in allowed)
        winners = [k for k in allowed if scores[k][j] == best]
        other = QUARTERS.index(tuple(q for q in range(8) if q not in part))
        ranked = sorted(scores[k][other] for k in stable)
        ranks = [
            F(
                bisect_left(ranked, scores[k][other]) + bisect_right(ranked, scores[k][other]),
                2 * len(ranked),
            )
            for k in winners
        ]
        loss = F(sum(2 * int(x < F(1, 2)) + int(x == F(1, 2)) for x in ranks), 2 * len(ranks))
        feasible = F(sum(bool(flags[k][other]) for k in winners), len(winners))
        failures += loss
        retained += feasible
        folds.append(
            dict(
                train=part,
                eligible=len(allowed),
                defined=True,
                winners=winners,
                out_of_sample_ranks=list(map(str, ranks)),
                retained=str(feasible),
            )
        )
    count = sum(f["defined"] for f in folds)
    walk: list[Row] = []
    for n, prefix in enumerate(PREFIXES):
        end = len(prefix) * 3
        mask = (1 << len(prefix)) - 1
        # Retain distinct settings for tie-breaking on the actual training holding and sale rate.
        rates = {
            k: s
            for k, t in trials.items()
            if not (t.missing & mask)
            and flags[k][len(QUARTERS) + n]
            and (s := t.score(prefix)) is not None
        }
        if not rates:
            walk.append(dict(train=end, eligible=0, winner=None))
            continue
        best = max(rates.values())
        top = {k: interval(cmp, rows[k], 0, end) for k, s in rates.items() if s == best}
        winner = leaders(top)["practical"]
        require(winner is not None, "training constraints do not reproduce the practical choice")
        held = interval(cmp, rows[winner], end, end + 3)
        require(robust(held)["joint"] == trials[winner].score((end // 3,)), "wrong held-out peak")
        walk.append(
            dict(
                train=end,
                eligible=len(rates),
                winner=winner,
                training=top[winner],
                test=held,
                retained=leaders({winner: held})["practical"] is not None,
            )
        )
    return dict(
        pbo=dict(
            defined_splits=count,
            total_splits=len(QUARTERS),
            fraction=str(failures / count) if count else None,
            held_feasible=str(retained / count) if count else None,
            folds=folds,
            stable=len(stable),
        ),
        walk_forward=walk,
        aliases=aliases,
    )
