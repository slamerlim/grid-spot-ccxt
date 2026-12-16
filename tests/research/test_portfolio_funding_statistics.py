from __future__ import annotations

from copy import deepcopy
from fractions import Fraction as F
from typing import Any

import numpy as np

from scripts.portfolio_funding_design import PARTNERS, PRIMARY
from scripts.portfolio_funding_model import calendar_blocks, design, next_packet, targets
from scripts.portfolio_funding_results import representatives
from scripts.portfolio_funding_validation import Trial, pareto, trading_months
from scripts.run_global_tp_release import ORDERS
from scripts.tp_adaptive_panel import DAY_MS, VENUES

Row = dict[str, Any]


def panel() -> tuple[Row, Row, Row]:
    books: Row = {k: dict(minutes=60 if i < 2 else 120) for i, k in enumerate(PARTNERS)}
    arms = design(books)

    def source(i: int) -> Row:
        return {
            o: [
                dict(
                    month=f"m{m}",
                    rp=str((i + 1) * (1 + m % 3)),
                    purchases=["2"] * 7,
                    cost_ms=[str(4 * DAY_MS)] * 7,
                    trade_days=[[1, 1 << ((i + j) % 3)] for j in range(7)],
                    observed_days=[7] * 7,
                    records=[3] * 7,
                    buys=[1] * 7,
                    sells=[1] * 7,
                )
                for m in range(24)
            ]
            for o in ORDERS
        }

    books[PRIMARY] = dict(monthly=source(0))
    done = {}
    for k, a in arms.items():
        if not (a["mode"] == "ordinary" or (a["mode"] == "market-inside" and not a["offset"])):
            continue
        books.setdefault(a["book"], {})["monthly"] = source(a["family"] + int(bool(a["offset"])))
        done[k] = dict(
            books=[PRIMARY, a["book"]],
            orders={o: dict(peaks=[["2"] * 24 for _ in range(7)] + [["8"] * 24]) for o in ORDERS},
        )
    return books, arms, done


def test_funding_counts_and_thresholds() -> None:
    books, _, done = panel()
    row = next(iter(done.values()))
    trial = Trial(row, books)
    assert trial.score(tuple(range(8))) == F(400, 14)
    assert trial.score((0, 2, 4, 6)) == F(400, 14)
    blocks, ok = calendar_blocks(books, row, 12, 3)
    observed = targets(blocks[None, ...], np.full((1, 4), 0.25), 3)
    assert ok and np.allclose(observed[0, 0, 0], [400 / 14, -2, 100 / 3])
    counts = trading_months(row, books)["ohlc"][0]["venues"]
    assert list(counts) == list(VENUES)
    assert counts["gate"] == dict(buys=2, sells=2, sell_days=1, observed_days=3, records=3)
    books[row["books"][0]]["monthly"]["ohlc"][0]["rp"] = "-10000"
    negative = Trial(row, books)
    assert negative.score((0,)) == F((-10000 + 11) * 100, 3 * 8)
    for k in row["books"]:
        m = books[k]["monthly"]["olhc"][0]
        m["buys"][0] = m["sells"][0] = 0
        m["trade_days"][0] = [0, 0]
    assert Trial(row, books).missing == 1
    assert not calendar_blocks(books, row, 12, 3)[1]


def test_sequential_design_never_reads_validation_year() -> None:
    books, arms, done = panel()
    before = next_packet(arms, done, books, 473, 64)
    changed = deepcopy(books)
    for book in changed.values():
        for months in book.get("monthly", {}).values():
            for m in months[12:]:
                m["rp"] = "unexpected future"
    assert before == next_packet(arms, done, changed, 473, 64)
    assert before["training_end_exclusive"] == "2025-11-01"
    assert len(set(before["selected"])) == len(before["selected"])
    assert not set(before["selected"]) & set(done)


def test_exact_pareto_and_two_goals() -> None:
    def row(p: str, f: str, days: str, sell: str, active: int = 150) -> Row:
        return dict(
            orders={
                o: dict(
                    summary=dict(
                        pooled_pct=p,
                        funded_pct=f,
                        holding_days=days,
                        sell_day_share=sell,
                        possible=150,
                        active=active,
                    )
                )
                for o in ORDERS
            }
        )

    rows = dict(
        a=row("12", "10", "5", "3/4"),
        b=row("18", "9", "1", "1"),
        c=row("12", "10", "4", "2/3"),
        d=row("11", "10", "6", "1/2"),
        e=row("21", "20", "1", "1", 149),
    )
    assert set(pareto(rows)) == {"a", "c"}
    names = representatives(rows)
    assert names["hits"] == 3 and names["sells"] == "a" and names["shortest"] == "c"
