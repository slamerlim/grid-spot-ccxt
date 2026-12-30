"""The drawdown report must use the same ordered marks as the Equity chart."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts.results_viewer_jobs import _raw_frames

from .test_leader_prepost import _job, _result
from .test_research_sweep_gap_policy import START, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import fills
from .test_sweep_portfolio_selection import feature_file, observation


@pytest.mark.parametrize(("order", "phase_ms"), [("OHLC", 1000), ("OLHC", 2000)])
@pytest.mark.parametrize("minutes", [False, True])
def test_sell_releases_intraphase_equity_peak(
    engine: Path, tmp_path: Path, order: str, phase_ms: int, minutes: bool
) -> None:
    plan = _job(tmp_path, [(100,) * 4, (104, 200, 103, 110)])
    plan.update(intraminute_order_v1=order, minute_balances_v1=minutes)
    plan["configurations"][0].update(exchange_tp_pct="12", global_tp_pct="12")
    folder = tmp_path / "full"
    result = _result(engine, plan, folder)
    buy, sell = fills(folder)
    assert (buy["side"], F(buy["price"]), F(buy["quantity"])) == ("BUY", F(100), F(1))
    assert (sell["side"], F(sell["price"]), F(sell["quantity"])) == ("SELL", F(108), F(1))
    assert sell["timestamp_ms"] == START + 60_000 + phase_ms

    # The daily low is the earlier BUY fee. Within the High phase, the held coin
    # is first marked at 200 and then sold at its resting limit of 108.
    peak = 200 - 100 - F("0.20")
    close = 108 - 100 - F("0.20") - F("0.216")
    frames = _raw_frames(folder / "engine" / "series.bin")
    equity = {
        x["scope"]: tuple(map(F, x["ohlc"][0])) for x in frames if x["kind"] == "balance_day_v1"
    }
    assert equity == dict.fromkeys(("all", "venue:gate"), (F(0), peak, -F("0.20"), close))
    for scope in (result["total"], *result["venues"]):
        assert F(scope["total_pnl"]) == close
        assert F(scope["max_drawdown"]) == peak - close
        assert scope["max_drawdown_ms"] == sell["timestamp_ms"]


def test_month_and_pair_charts_keep_the_pre_sell_peak(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(100,) * 4, (104, 200, 103, 110)])
    plan.update(
        trace=False,
        chart_mode="eager",
        detail_mode="monthly_drawdown_v1",
        chart_pair_source_id=plan["sources"][0]["id"],
    )
    plan["configurations"][0].update(exchange_tp_pct="12", global_tp_pct="12")
    folder = tmp_path / "full"
    result = _result(engine, plan, folder)
    at = START + 61_000
    risk = result["detail"]
    for month in (risk["total"][0], risk["venues"][0]["monthly"][0]):
        assert F(month["max_drawdown"]) == F("92.216")
        assert month["max_drawdown_ms"] == at
    frames = {
        row["scope"]: row
        for row in _raw_frames(folder / "engine" / "series.bin")
        if "detail" in row and row["pnl_max_ms"] == at
    }
    assert frames.keys() == {"all", "venue:gate", "pair:gate:A/USDT"}
    for row in frames.values():
        assert F(row["pnl_max"]) == F("99.80")
        assert F(row["detail"]["dd_max"]) == F("92.216")
        assert row["detail"]["dd_max_ms"] == at


@pytest.mark.parametrize("other_venue", ["bingx", "gate", "htx"])
def test_simultaneous_marks_precede_sell(engine: Path, tmp_path: Path, other_venue: str) -> None:
    # B is processed before A, on the same venue, or after A, respectively.
    plan = _job(tmp_path, [(100,) * 4, (200,) * 4, (200,) * 4])
    markets = plan["sources"]
    markets.append(source(tmp_path / "data", other_venue, "B", [100, 96, 95]))
    markets.sort(key=lambda item: item["id"])
    plan["selection_features"] = feature_file(
        tmp_path / "features.bin", markets, {m["id"]: [observation(0.3)] for m in markets}
    )
    plan.update(intraminute_order_v1="OHLC", minute_balances_v1=True)
    plan["configurations"][0].update(exchange_tp_pct="12", global_tp_pct="12")
    folder = tmp_path / "full"
    result = _result(engine, plan, folder)
    assert [(t["side"], F(t["price"])) for t in fills(folder)] == [
        ("BUY", F(100)),
        ("BUY", F(100)),
        ("SELL", F(108)),
    ]

    # At minute 1, A jumps to 200 as B falls to 96. Marking A alone would
    # create a fictitious portfolio peak of 99.6. At minute 2 B loses another 1.
    a_peak = 200 - 100 - F("0.20")
    a_close = 108 - 100 - F("0.20") - F("0.216")
    b_close = 95 - 100 - F("0.20")
    peak = a_peak + (96 - 100 - F("0.20"))
    close = a_close + b_close
    expected = {"all": (peak, close, START + 120_000)}
    if other_venue == "gate":
        expected["venue:gate"] = expected["all"]
    else:
        expected["venue:gate"] = (a_peak, a_close, START + 60_000)
        expected[f"venue:{other_venue}"] = (F(0), b_close, START + 120_000)

    frames = _raw_frames(folder / "engine" / "series.bin")
    highs = {x["scope"]: F(x["ohlc"][0][1]) for x in frames if x["kind"] == "balance_day_v1"}
    reports = {"all": result["total"], **{f"venue:{v['venue']}": v for v in result["venues"]}}
    assert reports.keys() == highs.keys() == expected.keys()
    for scope, (high, end, at) in expected.items():
        assert highs[scope] == high
        assert F(reports[scope]["total_pnl"]) == end
        assert F(reports[scope]["max_drawdown"]) == high - end
        assert reports[scope]["max_drawdown_ms"] == at
