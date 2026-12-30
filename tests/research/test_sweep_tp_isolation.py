"""Keep the TP observation clock independent of the eligible LIMIT fill phases."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, run_failure
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills
from .test_sweep_equity_tp import _signals
from .test_sweep_mr import _grid


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("scope", [0, 1])
@pytest.mark.parametrize("mode", ["now", "close", "15m"])
@pytest.mark.parametrize("oc", [False, True])
def test_only_trigger_clock_changes(
    engine: Path, tmp_path: Path, order: str, scope: int, mode: str, oc: bool
) -> None:
    # Buy at the preposted 90. High 101 clears 2% of 479 after fees, but the
    # same minute ends below target. 100 then holds for exactly 15 minutes.
    bars = [(100,) * 4, (89,) * 4, (91, 101, 91, 91)] + [(100,) * 4] * 16
    plan = _grid(tmp_path, bars, "479")
    plan["intraminute_order_v1"] = order
    cfg = plan["configurations"][0]
    cfg["global_tp_pct"] = "10" if scope else "2"
    policy = cfg["mr_v1"]
    policy.update(wick_minimum=True, carry_gaps=True, open_close_only=oc)
    if mode != "15m":
        del policy["confirm_minutes"]
    if mode == "close":
        policy["tp_close_only"] = True
    row = _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    expected = {
        "now": 2 * MINUTE + order.index("H") * 1000,
        "close": 3 * MINUTE + 3000,
        "15m": 18 * MINUTE,
    }
    assert signal["scope_index"] == scope
    assert signal["timestamp_ms"] == START + expected[mode]
    assert ("confirmation_start_ms" in signal) == (mode == "15m")
    assert row["mr_v1"].get("tp_close_only", False) == (mode == "close")
    assert row["mr_v1"].get("open_close_only", False) == oc
    assert [x["side"] for x in fills(tmp_path / "full")] == ["BUY"]
    if oc and mode == "15m":
        check_restart(engine, tmp_path, plan, row, 7)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_only_oc_crossings_fill_ladder_and_local_sell(
    engine: Path, tmp_path: Path, order: str
) -> None:
    # A wick crosses the resting levels, but Close merely touches the first.
    # The following Close crosses all three. The later SELL waits through a High.
    bars = [(100,) * 4, (100, 100, 60, 90), (91, 91, 60, 60), (82, 110, 80, 82), (95,) * 4]
    plan = _grid(tmp_path, bars)
    plan["intraminute_order_v1"] = order
    plan["configurations"][0]["mr_v1"].update(open_close_only=True, wick_minimum=True)
    row = _result(engine, plan, tmp_path / "full")
    log = fills(tmp_path / "full")
    assert [x["side"] for x in log] == ["BUY", "BUY", "BUY", "SELL"]
    assert [F(x["price"]) for x in log[:3]] == [90, 81, F("72.9")]
    assert [x["timestamp_ms"] - START for x in log] == [2 * MINUTE + 3000] * 3 + [4 * MINUTE]
    check_restart(engine, tmp_path, plan, row, 3)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("venue", [False, True])
@pytest.mark.parametrize("mode", ["open_close_only", "buy_open_close_only", "sell_open_close_only"])
def test_scope_exit_uses_sell_clock(
    engine: Path, tmp_path: Path, order: str, venue: bool, mode: str
) -> None:
    bars = [(100,) * 4, (89,) * 4, (100,) * 4, (100, 110, 99, 100), (100, 102, 99, 102)]
    plan = _grid(tmp_path, bars, "479")
    plan["intraminute_order_v1"] = order
    cfg = plan["configurations"][0]
    cfg["global_tp_pct"] = "10" if venue else "2"
    del cfg["mr_v1"]["confirm_minutes"]
    cfg["mr_v1"].update(tp_close_only=True, wick_minimum=True, **{mode: True})
    row = _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    assert signal["scope_index"] == int(venue)
    assert signal["timestamp_ms"] == START + 2 * MINUTE + 3000
    buy, sell = fills(tmp_path / "full")
    assert buy["side"] == "BUY" and sell["side"] == "SELL" and F(sell["price"]) == 100
    expected = (
        3 * MINUTE + order.index("H") * 1000 if mode == "buy_open_close_only" else 4 * MINUTE + 3000
    )
    assert sell["timestamp_ms"] == START + expected
    check_restart(engine, tmp_path, plan, row, 4)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("mode", ["buy_open_close_only", "sell_open_close_only"])
def test_independent_fill_clocks(
    engine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, mode: str
) -> None:
    pytest.importorskip("numpy")
    from scripts import mr_wicks
    from scripts import research_sweep as runner
    from scripts.leader_execution_audit import check_execution_settings
    from scripts.research_sweep_binary import engine_results
    from scripts.results_viewer_jobs import _raw_frames

    # A lower wick crosses three bids, Close only touches the first one.
    # With an O/C BUY clock, only two fill at the next Open. With an O/C SELL
    # clock, the upper wick cannot sell any of the three filled bids.
    bars = [(100,) * 4, (96, 96, 60, 90), (79,) * 4, (92, 110, 92, 92), (110,) * 4]
    plan = _grid(tmp_path, bars)
    plan["intraminute_order_v1"] = order
    cfg = plan["configurations"][0]
    cfg["mr_v1"].update(wick_minimum=True, carry_gaps=True, **{mode: True})
    folder = tmp_path / "full"
    summary = runner.engine_run(engine, plan, folder)["summary"]
    (row,) = engine_results(folder / "engine", summary)
    check_execution_settings(cfg, row, plan, freshness="last_known_capped")
    report = mr_wicks.audit_wicks(folder, plan, summary, count_buys=True)[cfg["id"]]
    log = fills(folder)
    buy_oc = mode == "buy_open_close_only"
    *buys, sale = log
    assert [F(t["price"]) for t in buys] == ([90, 81] if buy_oc else [90, 81, F("72.9")])
    buy_at = 2 * MINUTE if buy_oc else MINUTE + order.index("L") * 1000
    sell_at = 3 * MINUTE + order.index("H") * 1000 if buy_oc else 4 * MINUTE
    assert all(t["side"] == "BUY" and t["timestamp_ms"] == START + buy_at for t in buys)
    assert sale["side"] == "SELL" and sale["timestamp_ms"] == START + sell_at
    assert F(sale["quantity"]) == len(buys)
    assert report["wick_sells"] == int(buy_oc)
    assert report["wick_buys"] == (0 if buy_oc else 3)
    check_restart(engine, tmp_path, plan, row, 4)

    frames = [
        e for e in _raw_frames(folder / "engine/series.bin") if e["kind"] == "portfolio_phase_v1"
    ]
    frames[0 if buy_oc else -1]["at"] += order.index("L" if buy_oc else "H") * 1000
    monkeypatch.setattr(mr_wicks, "_raw_frames", lambda _: iter(frames))
    with pytest.raises(ValueError, match="fill phase"):
        mr_wicks.audit_wicks(folder, plan, summary)


@pytest.mark.parametrize(
    "invalid",
    [
        {"tp_close_only": True},  # Already requests a 15-minute timer.
        {"open_close_only": 1},
        {"buy_open_close_only": "true"},
        {"sell_open_close_only": 1},
        {"open_close_only": True, "buy_open_close_only": True},
        {"open_close_only": True, "sell_open_close_only": True},
        {"buy_open_close_only": True, "sell_open_close_only": True},
        {"buy_open_close_only": True, "lower_entry": False, "trail_minutes": 0},
        {"sell_open_close_only": True, "lower_entry": False, "trail_minutes": 0},
        {"tp_close_only": "yes"},
        {"open_close_only": True, "lower_entry": False, "trail_minutes": 0},
    ],
)
def test_reject_ambiguous_or_invalid_modes(
    engine: Path, tmp_path: Path, invalid: dict[str, object]
) -> None:
    plan = _grid(tmp_path, [(100,) * 4])
    plan["configurations"][0]["mr_v1"].update(invalid)
    assert run_failure(engine, plan, tmp_path / "bad")
