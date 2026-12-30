"""Realised Profit is computed per fill, before netting trades, days or venues."""

from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.realised_profit import ClosedDays
from scripts.research_daily import publish
from scripts.results_accounting import DAY
from scripts.results_daily import PROFIT_SCHEMA, _archived_profit, checked_profit, read_days
from scripts.results_viewer_jobs import DetailCatalog

from .test_research_sweep_gap_policy import source
from .test_single_daily import single_plan
from .test_sweep_portfolio_selection import binary as fixture_binary  # noqa: F401
from .test_sweep_portfolio_selection import feature_file, observation


def test_positive_closes_before_netting() -> None:
    book = ClosedDays()
    # Each SELL releases 500 in principal. After both fees the two SELLs
    # on the first day contribute +10 and -4.
    book.add(
        dict(
            at=3 * DAY - 1,
            fills=[
                ("gate:X", True, "100", "100"),
                ("gate:X", False, "127750/499", "-500"),
                ("gate:Y", False, "124250/499", "-500"),
            ],
            audit=[[], ["sell", "", "1/2", 4], ["sell", "", "1", 2]],
        )
    )
    book.add(
        dict(
            at=3 * DAY,
            fills=[("htx:X", False, "501", "-500")],
            audit=[["sell", "", "1", 1]],
        )
    )  # Nominal +1 becomes a net loss of 1.002.
    stats: dict[str, dict[str, Any]] = {
        "gate": dict(profit_closed="10", rp="6", sell_count=2),
        "htx": dict(profit_closed="0", rp="-1.002", sell_count=1),
        "total": dict(profit_closed="10", rp="4.998", sell_count=3),
    }
    rows = book.checked(stats)
    assert rows == {"gate": [(2, "10")], "htx": [], "total": [(2, "10")]}
    row = dict(days=rows["total"], source="source", trade_hash="trades")
    assert checked_profit(row, "source", "trades", 1, 4, "10") == [0, 10, 0]
    with pytest.raises(ValueError, match="другому"):
        checked_profit(row, "source", "other", 1, 4, "10")
    with pytest.raises(ValueError, match="итогом"):
        checked_profit(row, "source", "trades", 1, 4, "8")
    for days in ([(0, "9")], [(4, "9")], [(2, "10"), (3, "-1")], [(2, "4"), (2, "5")]):
        with pytest.raises(ValueError, match="ряд"):
            checked_profit(dict(row, days=days), "source", "trades", 1, 4, "9")
    for key in ("profit_closed", "rp", "sell_count"):
        bad = dict(stats, gate={**stats["gate"], key: 0})
        with pytest.raises(ValueError, match="gate"):
            book.checked(bad)


def test_archive_profit_binding_and_integrity(tmp_path: Path) -> None:
    target = tmp_path / "realised-v1"
    assert _archived_profit(tmp_path, "a/total") is None
    target.mkdir()
    row = dict(source="source", trade_hash="trade", days=[[1, "21/4"]])
    with closing(DetailCatalog(target, create=True)) as cat:
        cat.put("profit", "a/total", 0, row)
        cat.commit({}, complete=True)
    files = {k: runner.sha256(target / k) for k in ("details.bin", "details.sqlite")}
    runner.write_json(
        target / "manifest.json", dict(schema=PROFIT_SCHEMA, files=files, identity={})
    )
    assert _archived_profit(tmp_path, "a/total") == row
    assert _archived_profit(tmp_path, "a/gate") is None
    (target / "details.bin").write_bytes(b"truncated")
    with pytest.raises(ValueError, match="checksum"):
        _archived_profit(tmp_path, "a/total")


def test_daily_profit_from_native_audit(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    binary = request.getfixturevalue("fixture_binary")
    market = source(tmp_path / "prices", "gate", "A", [100, 99, 90, 120, 130])
    feature = feature_file(tmp_path / "cache.bin", [market], {market["id"]: [observation(0.3)]})
    plan = single_plan(tmp_path, market, feature)
    job = tmp_path / "full"
    summary = runner.engine_run(binary, plan, job)["summary"]
    frame = summary["configurations"][0]
    expected = frame["performance"]["total"]["overall"]["net_profit_closed"]
    assert F(expected) > 0
    binding = dict(uid="id", source="source", trade_hash=frame["trade_hash"])
    root = tmp_path / "published"
    publish(root, {}, [frame], job / "engine/series.bin", {frame["id"]: binding}, lambda: None)
    b = frame["balances"]["total"]
    stats = dict(spent_max=b["spent_max"], rp=b["rp_total"], profit_closed=expected)
    for scope in ("total", "gate"):
        result = read_days(root, "id", "source", frame["trade_hash"], scope, stats)
        assert result
        meta, bars = result
        assert len(meta["daily_profit"]) == len(bars)
        assert sum(meta["daily_profit"]) == F(expected)
