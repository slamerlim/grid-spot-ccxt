"""Matched R10 terms, real order ownership and the calendar headroom."""

import struct
from dataclasses import asdict
from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import run_stability
from scripts import stability_leaders as leaders
from scripts import stability_report as audit


def test_fifteen_disjoint_singles() -> None:
    arms = leaders.ARMS
    assert [a.number for a in arms] == list(range(1, 16))
    assert len(leaders.BY_ID) == len(arms)
    for group, n in zip(leaders.GROUPS, (11, 2, 2), strict=True):
        configs = leaders.configurations(group)
        assert len(configs) == n
        for c in configs:
            assert all(F(v).denominator == 1 for k, v in c.items() if k.endswith("_pct"))
            assert c["global_tp_pct"] == "2.0"
            assert c["portfolio_selection_v1"]["weight"] == "fixed"
            assert c["record_portfolio_phases_v1"] and "resting_grid_buys_v1" not in c
    assert arms[0].config()["id"] == run_stability.PARENTS[0][2] + "-v2-skip"
    assert arms[1].config()["id"] == (
        "s12-t16-e06-g04+ps-k16-protected-fixed-venue-seats-d60-a21-cancel-ranktp1-ranked-v2-skip"
    )
    for i, j, factor in (
        (1, 4, "venue"),
        (5, 6, "venue"),
        (1, 11, "age"),
        (2, 12, "depth"),
        (2, 13, "step"),
    ):
        x, y = asdict(arms[i - 1]), asdict(arms[j - 1])
        assert {k for k in x if x[k] != y[k]} == {"number", factor}
    for k in (14, 15):
        c = arms[k - 1].config()
        assert c["tp_freshness_v1"] == "portfolio" and c["global_minimum_restart_v1"]


def test_annual_factorial() -> None:
    chosen = set()
    for a in leaders.ARMS[6:10]:
        cfg = a.config()
        assert not {"rank_exit_v1", "addition_age_v1", "tp_freshness_v1"}.intersection(cfg)
        assert a.review == 15
        chosen.add((a.group, cfg["portfolio_selection_v1"].get("one_per_venue", False)))
    assert chosen == {
        (method, seats) for method in ("observed", "complete") for seats in (True, False)
    }
    with pytest.raises(ValueError):
        leaders.configurations("unknown")


def test_inherited_limit_is_not_repriced_on_global_or_hour(tmp_path: Path) -> None:
    path = tmp_path / "market.bin"
    path.write_bytes(
        b"".join(
            struct.pack("<qffff", t, p, p, p, p)
            for t, p in ((0, 100), (60_000, 94), (3_600_000, 88), (3_660_000, 87), (3_720_000, 103))
        )
    )
    market = dict(
        path=str(path), records=5, rules=dict(price_mode="tick", price_tick="1", min_cost="1")
    )
    phases = (0, 1, 2, 3)
    b = audit._Book(4_000_000, set(), True, "skip")
    b.keep_venue_limit = True
    b.strategy = leaders.ARMS[6].config()
    sym = "gate:TEST"
    b.open[sym] = (F(80), F(1), F(0), 0)
    for scope in ("gate", "total"):
        b.cycles[scope].peak = b.cycles[scope].spent = F(80)
    b._verify_signal("gate", 0, {sym: market}, phases)
    b._verify_signal("total", 60000, {sym: market}, phases)
    b._verify_limit(sym, market, phases, ["global"], 3720000, F(100), F(1), F(80), 0, 60000)
    assert not b.original_limits
    assert audit._scope_limit(market, phases, 60000, 3720000, F(1)) == 87
