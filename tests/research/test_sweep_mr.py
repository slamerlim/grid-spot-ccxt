"""A confirmed rise replaces an empty, funded grid. No holding-period filter on local TP."""

from collections.abc import Sequence
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from .test_leader_prepost import _job, _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills
from .test_sweep_equity_tp import _fund, _signals
from .test_sweep_portfolio_selection import feature_file, observation


def _grid(tmp_path: Path, bars: Sequence[tuple[int, ...]], budget: str = "2000") -> dict[str, Any]:
    plan = _job(tmp_path, list(bars))
    _fund(plan).update(
        venue_funding_v1={"gate": budget},
        mr_v1={"lower_entry": True, "trail_minutes": 5, "confirm_minutes": 15},
    )
    return plan


@pytest.mark.parametrize(("n", "expected"), [(5, []), (6, [108])])
def test_confirmed_trail_and_restart(
    engine: Path, tmp_path: Path, n: int, expected: list[int]
) -> None:
    # At 100 bids 90,81,72.9 rest. At 120 the new first level is 108.
    plan = _grid(tmp_path, [(p,) * 4 for p in [100] + [120] * n + [108, 107]])
    row = _result(engine, plan, tmp_path / "full")
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == expected
    check_restart(engine, tmp_path, plan, row, 4)


def test_no_trail_on_gap_or_dip(engine: Path, tmp_path: Path) -> None:
    prices = [100, 120, 120, 120, 120, 120, 120, 100, 120, 120, 107]
    plan = _grid(tmp_path, [(100,) * 4] * 13)
    market = source(tmp_path / "sparse", "gate", "A", prices, [0, 1, 2, 3, 6, 7, 8, 9, 10, 11, 12])
    plan["sources"] = [market]
    plan["selection_features"] = feature_file(
        tmp_path / "sparse.features", [market], {market["id"]: [observation(0.3)]}
    )
    _result(engine, plan, tmp_path / "full")
    assert not fills(tmp_path / "full")


def test_unfunded_raise_preserves_bids(engine: Path, tmp_path: Path) -> None:
    plan = _grid(tmp_path, [(p,) * 4 for p in [100] + [120] * 6 + [107, 89]], "250")
    _result(engine, plan, tmp_path / "full")
    (buy,) = fills(tmp_path / "full")
    assert F(buy["price"]) == 90 and buy["timestamp_ms"] == START + 8 * MINUTE


@pytest.mark.parametrize(("order", "phase"), [("OHLC", 1), ("OLHC", 2)])
def test_quiet_bid_at_other_markets_global_exit(
    engine: Path, tmp_path: Path, order: str, phase: int
) -> None:
    # A's high triggers the portfolio exit. B has a resting, untouched grid
    # with a new mark. The two walks must agree even across the mid-bar reset.
    bars: list[tuple[int, ...]] = [
        (100,) * 4,
        (89,) * 4,
        (89, 101, 88, 93),
        (103,) * 4,
        (82,) * 4,
    ]
    plan = _job(tmp_path, bars)
    b = source(tmp_path / "data", "okx", "B", [100, 98, 95, 94, 82])
    cfg = _fund(plan, b)
    cfg.update(
        global_tp_pct="1",
        exchange_tp_pct="5",
        mr_v1={"lower_entry": True, "trail_minutes": 5},
    )
    plan["intraminute_order_v1"] = order
    full, reference = tmp_path / "full", tmp_path / "reference"
    result = _result(engine, plan, full)
    signal = _signals(tmp_path)[0]
    assert signal["scope_index"] == 0
    assert signal["timestamp_ms"] == START + 2 * MINUTE + phase * 1000
    slow = dict(plan, selection_optimizations=False, output_dir=str(reference / "engine"))
    assert _result(engine, slow, reference) == result
    for name in ("trades.jsonl", "series.bin", "configurations.bin"):
        assert (full / "engine" / name).read_bytes() == (reference / "engine" / name).read_bytes()
    check_restart(engine, tmp_path, plan, result, 2)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_local_high_and_post_sale_trail(engine: Path, tmp_path: Path, order: str) -> None:
    bars = [(100,) * 4, (89,) * 4, (98, 120, 97, 98)] + [(120,) * 4] * 6 + [(107,) * 4]
    plan = _grid(tmp_path, bars)
    plan["intraminute_order_v1"] = order
    row = _result(engine, plan, tmp_path / "full")
    orders = fills(tmp_path / "full")
    assert [t["side"] for t in orders] == ["BUY", "SELL", "BUY"]
    assert [F(t["price"]) for t in orders] == [90, F("103.5"), 108]
    check_restart(engine, tmp_path, plan, row, 5)


@pytest.mark.parametrize(
    "extra",
    [
        {"score": "unknown"},
        {"trail_minutes": 61},
        {"confirm_minutes": 1.5},
        {"lower_entry": False},
        {"listings": 1},
        {"local_tp": "unimplemented"},
        {"typo": True},
    ],
)
def test_mr_invalid_policy_fails_explicitly(
    engine: Path, tmp_path: Path, extra: dict[str, Any]
) -> None:
    from .test_research_sweep_gap_policy import run_failure

    plan = _grid(tmp_path, [(100,) * 4])
    plan["configurations"][0]["mr_v1"].update(extra)
    assert run_failure(engine, plan, tmp_path / "bad")


def test_matched_mr_arms_keep_the_wallet_and_frozen_depth() -> None:
    from scripts.mr_study import variants

    for profile, depth in (("P12", "60"), ("Q10", "50")):
        control = dict(
            id=f"full-{profile}-equity-g10",
            equity_tp_v1=True,
            tp_freshness_v1="last_known_capped",
            grid_depth_pct=depth,
            tp_pct="8.0",
            exchange_tp_pct="5.0",
            venue_funding_v1={str(i): "1000" if i else "4000" for i in range(7)},
            portfolio_selection_v1=dict(
                score="protected", weight="fixed", top_k=40, one_per_venue=True
            ),
        )
        rows = variants(control, profile)
        assert len({r["id"] for r in rows}) == len(rows) == 10
        assert all(r["venue_funding_v1"] == control["venue_funding_v1"] for r in rows)
        assert all(r["grid_depth_pct"] == depth and r["global_tp_pct"] == "3" for r in rows)
        assert "mr_v1" not in rows[0]
        policies = [r["mr_v1"] for r in rows[1:]]
        assert all(
            p["lower_entry"] and p["confirm_minutes"] == 15 and p["trail_minutes"] == 5
            for p in policies
        )
        assert {p["local_tp"] for p in policies if p.get("listings")} == {
            "step",
            "half",
            "double",
            "recover",
        }
        assert sum(p.get("venue_mean", False) for p in policies) == 1
        assert sum(p.get("venue_half", False) for p in policies) == 1
