from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from scripts import stability_metrics as sm
from scripts.portfolio_funding_tapes import PACKED_UNIT
from scripts.results_accounting import DAY
from scripts.stability_archive import SCOPES

Row = dict[str, Any]


def _bar(values: list[int]) -> list[list[str]]:
    col = list(map(str, [values[0], max(values), min(values), values[-1]]))
    return [col.copy() for i in range(4)] + [["0"] * 4 for i in range(5)]


def _slice(t: int, values: list[int], dd: int) -> Row:
    return dict(
        scope="total",
        day_ms=t // DAY * DAY,
        first_ms=t,
        last_ms=t + 1000,
        ohlc=_bar(values),
        phase_high=str(max(values)),
        phase_low=str(min(values)),
        dd=str(dd),
    )


def test_phase_drawdown_and_block_boundary() -> None:
    s = sm._Slices()
    s.add(_slice(0, [80, 100], 0))
    s.add(_slice(60_000, [90, 70], 20))
    s.add(_slice(DAY, [101, 110], 0))
    assert s.dd == 30 and s.peak == 110
    assert s.daily["total"][0][1][0] == ["80", "100", "70", "70"]
    assert len(s.daily["total"]) == 2
    # The lowest point came before the new high. An unordered daily range would give 40.
    with pytest.raises(ValueError):
        s.add(_slice(DAY, [101, 110], 0))
    s.add(_slice(DAY + 60_000, [105, 120, 60], 60))
    assert s.dd == 60


def _tape(first: int, second: int) -> Row:
    def halves(x: int) -> list[int]:
        hi, lo = divmod(x * PACKED_UNIT, 2**64)
        return [lo, hi]

    times = np.array([0, 86_400], dtype=np.uint32)
    words = np.asarray([halves(first), halves(second)], dtype=np.uint64)
    empty: tuple[Any, ...] = (times, np.zeros((2, 2), dtype=np.uint64), {})
    full: tuple[Any, ...] = (times, words, {})

    def candle(x: int) -> list[list[str]]:
        bars = _bar([0])
        bars[8] = [str(x)] * 4
        return bars

    return dict(
        scopes=[full, *([empty] * 6), full],
        daily={
            v: [
                [0, candle(first if v in ("total", "bingx") else 0)],
                [DAY, candle(second if v in ("total", "bingx") else 0)],
            ]
            for v in SCOPES
        },
    )


def test_joint_peak_is_not_added_or_inflated_by_fill_order() -> None:
    a, b = _tape(40, 0), _tape(0, 30)
    edges = [0, DAY * 2]
    assert sm._joint_peaks([a, b], 1, edges)["total"] == [F(40)]
    assert sm._joint_peaks([a, b], 2, edges)["total"] == [F(60)]
    daily = _tape(40, 60)["daily"]
    sm._joint_check([a, b], 2, daily, edges)
    daily["total"][0][1][8][1] = "100"
    with pytest.raises(ValueError, match="joint monthly spent"):
        sm._joint_check([a, b], 2, daily, edges)


def test_missing_days_are_excluded_and_sale_days_not_multiplied() -> None:
    def period(day: int) -> Row:
        return dict(
            observed_days=[3] * 6 + [0],
            trade_days=[[0, day]] * 6 + [[0, 0]],
            buys=[1] * 6 + [0],
            sells=[1] * 6 + [0],
        )

    a, b = dict(months=[period(1)]), dict(months=[period(2)])
    result = sm._activity([a, b], [1, 2])
    assert (result["active"], result["available"]) == (6, 6)
    v = result["venues"]["gate"]
    assert v["buy"] == v["sell"] == 3 and v["days"] == v["sell_days"] == 2
    assert result["venues"]["xt"]["available"] == 0
    b["months"][0]["trade_days"][0] = [0, 4]
    with pytest.raises(ValueError, match="SELL outside"):
        sm._activity([a, b], [1, 2])


def test_joint_monthly_and_tp_per_independent_book(tmp_path: Path) -> None:
    def book(name: str, price: int, day: int) -> Row:
        m = dict(
            observed_days=[3] * 7,
            trade_days=[[0, day]] * 7,
            buys=[1] * 7,
            sells=[1] * 7,
            purchases=["10"] * 7,
            cost_ms=[str(day * 10 * DAY)] * 7,
            rp=str(price),
        )
        return dict(
            frame=dict(id=name),
            months=[m],
            tp={v: [day] for v in SCOPES},
            totals={v: dict(capital="7" if v == "total" else "1") for v in SCOPES},
        )

    daily = _tape(40, 60)["daily"]
    daily["total"][1][1][1] = ["13"] * 4
    a, b = book("B", 3, 1), book("C", 5, 2)
    r = sm._row(
        [a, b],
        [1, 2],
        daily,
        F(2),
        tmp_path / "series.bin",
        "BC12",
        True,
        True,
        1,
        "ohlc",
        [0, DAY * 2],
    )
    assert r["rp"] == "13" and r["peak"] == r["peak_sum"] == "60"
    assert F(r["exact_holding"]) == F(5, 3)
    assert r["tp"]["total"] == r["tp"]["gate"] == [1, 2]
    assert r["capital"]["total"] == "21" and r["trade_hash"] == ""
    b["months"][0]["rp"] = "6"
    with pytest.raises(ValueError, match="monthly joint RP mismatch"):
        sm._row(
            [a, b],
            [1, 2],
            daily,
            F(2),
            tmp_path / "series.bin",
            "BC12",
            True,
            True,
            1,
            "ohlc",
            [0, DAY * 2],
        )


def test_identity_is_bound_to_strategy_and_dataset() -> None:
    plan = dict(threads=1, selection_features={"path": "a", "sha256": "h"}, delay_buy_1m_v1=True)
    expected = sm._scientific_hash(plan)
    assert sm._scientific_hash(dict(plan, threads=32)) == expected
    assert sm._scientific_hash(dict(plan, delay_buy_1m_v1=False)) != expected
    assert (
        sm._scientific_hash(dict(plan, selection_features={"path": "a", "sha256": "i"})) != expected
    )
    abn: Row = dict(plan, abn_features_v1={"path": "first", "sha256": "a"})
    moved = dict(abn, abn_features_v1={"path": "second", "sha256": "a"})
    changed = dict(abn, abn_features_v1={"path": "first", "sha256": "b"})
    assert sm._scientific_hash(abn) == sm._scientific_hash(moved)
    assert sm._scientific_hash(abn) != sm._scientific_hash(changed)
    assert abn["abn_features_v1"]["path"] == "first"
