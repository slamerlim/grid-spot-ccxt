"""Elapsed calendar minutes from a TP signal to the last original position's fill."""

from fractions import Fraction as F
from statistics import median
from typing import Any

from scripts.research_accounting_output import require


def episode_stats(episodes: list[dict[str, Any]]) -> dict[str, Any]:
    durations: list[int] = []
    unfinished = empty = open_positions = 0
    remaining_spent = F(0)
    for e in episodes:
        n, left, amount = e["original"], e["remaining"], F(e["remaining_spent"])
        start, last = e["start_ms"], e["last_fill_ms"]
        require(
            0 <= left <= n
            and amount >= 0
            and bool(amount) == bool(left)
            and ((last is None and n == left) or (last is not None and n > left and last > start)),
            "invalid original TP positions",
        )
        if left:
            unfinished += 1
            open_positions += left
            remaining_spent += amount
        elif n:
            durations.append(last // 60000 - start // 60000)
        else:
            empty += 1
    return dict(
        signals=len(episodes),
        completed=len(durations),
        unfinished=unfinished,
        empty=empty,
        median_minutes=str(F(median(durations))) if durations else None,
        max_minutes=max(durations, default=None),
        same_minute=durations.count(0),
        open_positions=open_positions,
        remaining_spent=str(remaining_spent),
    )
