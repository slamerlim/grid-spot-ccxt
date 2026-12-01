"""Independent minute-close and phase-extrema checks on small real engine replays."""

from __future__ import annotations

import hashlib
import os
import struct
from collections import defaultdict
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from statistics import mean, median
from typing import Any

import pytest

from scripts import research_accounting_output as output
from scripts import research_sweep as runner
from scripts import research_sweep_matrix as matrix
from scripts.research_accounting_output import write_shard
from scripts.research_sweep_reference import Position, reference, verify_result
from scripts.results_accounting import profit_metrics
from scripts.results_viewer_jobs import DetailCatalog, _raw_frames

FIELDS = (
    "equity",
    "rp_total",
    "quote_total",
    "quote_free",
    "quote_used",
    "base_cost_total",
    "base_cost_free",
    "base_cost_used",
    "spent",
)
MINUTE = 60_000
HOUR = 60 * MINUTE


def test_positive_close_profit_uses_days_and_distinct_spent_bases() -> None:
    scope = dict(minutes=15 * 1440, spent_max="100", spent_median="25", spent_mean="50")
    assert profit_metrics(F(10), scope) == {
        "profit_closed": "10/1",
        "profit_30d": "20/1",
        "profit_30d_pct_max": "20/1",
        "profit_30d_pct_median": "80/1",
        "profit_30d_pct_mean": "40/1",
    }
    assert profit_metrics(F(10), dict(scope, spent_median="0"))["profit_30d_pct_median"] is None
    assert profit_metrics(F(), scope)["profit_30d_pct_mean"] == "0/1"
    blank = profit_metrics(F(), dict(minutes=0, spent_max="0", spent_median=None, spent_mean=None))
    assert blank.pop("profit_closed") == "0/1" and all(value is None for value in blank.values())


def values(positions: list[Position]) -> tuple[F, ...]:
    cash = rp = reserved = marked = locked = spent = F()
    for p in positions:
        cash += p.realized - p.spent - p.fees
        marked += p.qty * p.mark
        if p.sell:
            locked += p.qty * p.mark
        spent += p.spent
        # Allocate both commissions to a position only once it closes.
        cost_basis = F()
        for trade in p.trades:
            if trade["side"] == "BUY":
                cost_basis += trade["cost"] + trade["fee"]
            else:
                rp += trade["cost"] - trade["fee"] - cost_basis
                cost_basis = F()
        if p.buy:
            tick = F(p.rules["amount_tick"])
            raw = max(tick, F(p.rules["min_amount"]), F(p.rules["min_cost"]) / p.buy)
            lots = -((-raw) // tick)
            reserved += lots * tick * p.buy
    return (
        cash + marked,
        rp,
        cash,
        cash - reserved,
        reserved,
        marked,
        marked - locked,
        locked,
        spent,
    )


def fixture(directory: Path, order: str) -> dict[str, Any]:
    directory.mkdir()
    first = 1_704_067_200_000
    venues = ["bingx", "gate", "htx", "kucoin", "okx"]
    sources: list[dict[str, Any]] = []
    for i, venue in enumerate(venues):
        # There are two entirely quiet portfolio hours between the cohorts.
        start, length = (i, 70) if i < 3 else (260 + i, 7)
        bars = []
        for index in range(length):
            opening = (100, 105, 99, 94, 103)[(index + i) % 5]
            bars.append(
                (first + MINUTE * (start + index), opening, opening + 15, opening - 17, opening + 1)
            )
        path = directory / f"{venue}.bin"
        payload = b"".join(struct.pack("<qffff", *bar) for bar in bars)
        path.write_bytes(payload)
        sources.append(
            {
                "id": f"{venue}:A/USDT",
                "venue": venue,
                "symbol": "A/USDT",
                "path": str(path),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "records": length,
                "first_ms": bars[0][0],
                "last_ms": bars[-1][0],
                "rules": {
                    "price_mode": "tick",
                    "price_tick": "0.1",
                    "amount_tick": "0.2",
                    "min_amount": "0.4",
                    "min_cost": "54",
                },
            }
        )
    ids = sorted(s["id"] for s in sources)
    plan = runner.make_plan(
        sources,
        directory.parent / "run/engine",
        "validation",
        threads=1,
        configurations=[
            {
                "id": "test-balance",
                "step_pct": "10",
                "tp_pct": "15",
                "exchange_tp_pct": "2",
                "global_tp_pct": "2",
                "grid_depth_pct": "50",
            }
        ],
    )
    plan.update(
        matrix_kind=matrix.MATRIX_KIND,
        statistics_mode="monthly_v1",
        chart_mode="on_demand",
        intraminute_order_v1=order,
        balance_statistics="hourly",
        source_selection={
            "history_policy": "gap_free_own_span",
            "expected_venues": venues,
            "manifest_sha256": "13" * 32,
            "source_ids": ids,
            "selected_source_ids": ids,
        },
    )
    return plan


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_spent_reserves_profit_and_hour_bars(tmp_path: Path, order: str) -> None:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("explicit compiled offline sweep executable required")
    plan = fixture(tmp_path / "fixture", order)
    directory = Path(plan["output_dir"])
    summary = runner.engine_run(Path(value), plan, directory.parent)["summary"]
    verify_result(plan, directory)
    result = summary["configurations"][0]
    matrix.check_balance_summary(result)
    # Keep a profitable closure and a larger losing closure distinct from signed RP.
    # Use a copy of the aggregate so the original engine fixture remains independently verifiable.
    synthetic_overall = dict(result["performance"]["total"]["overall"])
    synthetic_overall.update(net_profit_closed="10", net_loss_closed="15")
    stats = dict(result["performance"]["total"], overall=synthetic_overall)
    signed = dict(result["balances"]["total"], rp_total="-5")
    synthetic = dict(
        result,
        performance=dict(result["performance"], total=stats),
        balances=dict(result["balances"], total=signed),
    )
    published, _ = output.financial_rows(synthetic)
    assert F(published["total"]["profit_closed"]) == 10 and F(published["total"]["rp"]) == -5
    assert F(published["total"]["profit_30d"]) == F(10 * 43_200, signed["minutes"])
    packed = matrix.encode_result(result)
    assert matrix.decode_result(*packed) == result
    sources = plan["sources"]
    owners = {s["id"]: s["venue"] for s in sources}
    spans = {s["venue"]: (s["first_ms"], s["last_ms"] + MINUTE) for s in sources}
    spans["all"] = (min(x[0] for x in spans.values()), max(x[1] for x in spans.values()))
    points: dict[str, dict[int, list[tuple[F, ...]]]] = {
        scope: defaultdict(list) for scope in spans
    }

    def capture(config_id: str, ts: int, states: dict[str, Position]) -> None:
        assert config_id == result["id"]
        for scope, (start, stop) in spans.items():
            if start <= ts < stop:
                held = [p for key, p in states.items() if scope == "all" or owners[key] == scope]
                points[scope][ts // MINUTE * MINUTE].append(values(held))

    reference(plan, observe=capture)
    balances = result["balances"]
    scopes = {"all": balances["total"], **{v["venue"]: v for v in balances["venues"]}}
    capitals = {
        s: max(F(), max(-point[3] for ticks in rows.values() for point in ticks))
        for s, rows in points.items()
        if s != "all"
    }
    capitals["all"] = sum(capitals.values(), F())
    expected_hours = {}
    for scope, (begin, end) in spans.items():
        hours: dict[int, list[tuple[F, ...]]] = defaultdict(list)
        closes = []
        last = tuple(F() for _ in FIELDS)
        for minute in range(begin, end, MINUTE):
            ticks = points[scope].get(minute, [last])
            hours[minute // HOUR * HOUR].extend(ticks)
            last = ticks[-1]
            closes.append(last[-1])
        reported = scopes[scope]
        assert (reported["start_ms"], reported["end_ms"], reported["minutes"]) == (
            begin,
            end,
            len(closes),
        )
        assert F(reported["spent_mean"]) == mean(closes)
        assert F(reported["spent_median"]) == median(closes)
        assert F(reported["capital"]) == capitals[scope]
        for field, final in zip(FIELDS, last, strict=True):
            if field in ("quote_total", "quote_free"):
                final += capitals[scope]
            assert F(reported[field]) == final, (scope, field)
        for hour, observations in hours.items():
            expected_hours[scope, hour] = [
                (column[0], max(column), min(column), column[-1])
                for column in zip(*observations, strict=True)
            ]
    for frame in _raw_frames(directory / "series.bin"):
        assert frame["kind"] == "balance_hour_v1"
        scope = frame["scope"].removeprefix("venue:")
        expected = expected_hours.pop((scope, frame["hour_ms"]))
        assert [tuple(map(F, edges)) for edges in frame["ohlc"]] == expected
    assert not expected_hours
    # Native rows may omit their config ID in a single-config hourly replay.
    assert write_shard(tmp_path / "catalog", [result], 0, {}, directory / "series.bin") == 1


def test_explicit_mismatched_chart_id_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = {
        "scope": "all",
        "kind": "balance_hour_v1",
        "config_id": "another",
        "hour_ms": 0,
        "ohlc": [["0"] * 4 for _ in FIELDS],
    }
    monkeypatch.setattr(output, "_raw_frames", lambda _: [frame])
    with (
        closing(DetailCatalog(tmp_path, create=True)) as catalog,
        pytest.raises(ValueError, match="unexpected series config"),
    ):
        output.write_hours(catalog, tmp_path / "series.bin", {"total": {}}, "selected")


def test_exact_archive_comparison_retains_unknown_and_null_fields() -> None:
    old: dict[str, Any] = {
        "id": "x",
        "exchange_tp_pct": None,
        "performance": {
            "schema": matrix.MONTHLY_V1,
            "total": {
                "overall": {
                    "profit_factor": None,
                    "profit_factor_status": "no_losses",
                    "fees": "1/2",
                },
                "monthly": [],
            },
            "venues": [],
            "calendar": None,
        },
    }
    new: dict[str, Any] = {
        **old,
        "performance": {
            "schema": matrix.MONTHLY_V2,
            "total": {"overall": {"fees": "1/2"}, "monthly": []},
            "venues": [],
            "calendar": None,
        },
    }
    output.archive_match(new, old)
    with pytest.raises(ValueError, match="fields differ"):
        output.archive_match({k: v for k, v in new.items() if k != "exchange_tp_pct"}, old)
    with pytest.raises(ValueError, match="archived performance"):
        output.archive_match(
            {
                **new,
                "performance": {k: v for k, v in new["performance"].items() if k != "calendar"},
            },
            old,
        )


def limit_balance_fixture(
    root: Path, prices: dict[str, list[int]], min_cost: str
) -> dict[str, Any]:
    plan = fixture(root, "OHLC")
    first = min(source["first_ms"] for source in plan["sources"])
    for source in plan["sources"]:
        levels = prices.get(source["venue"], [100] * 61)
        data = b"".join(
            struct.pack("<qffff", first + i * MINUTE, p, p, p, p) for i, p in enumerate(levels)
        )
        Path(source["path"]).write_bytes(data)
        source.update(
            sha256=hashlib.sha256(data).hexdigest(),
            first_ms=first,
            last_ms=first + (len(levels) - 1) * MINUTE,
            records=len(levels),
            rules=dict(
                price_mode="tick",
                price_tick="0.1",
                amount_tick="1",
                min_amount="1",
                min_cost=min_cost,
            ),
        )
    config = plan["configurations"][0]
    config.update(exchange_tp_pct=None, global_tp_pct=None)
    plan["execution_model"] = "limit_orders_v1"
    return plan


def test_accepted_sell_reservations_at_each_event_and_minute_close(tmp_path: Path) -> None:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("explicit compiled offline sweep executable required")
    # Three higher BUYs require one coin apiece. The next lower BUY (72.9)
    # requires two coins to satisfy a minimum notional of 75.
    plan = limit_balance_fixture(tmp_path / "fixture", {"bingx": [100, 89, *([80] * 58), 72]}, "75")
    directory = Path(plan["output_dir"])
    summary = runner.engine_run(Path(value), plan, directory.parent)["summary"]["configurations"][0]
    matrix.check_balance_summary(summary)
    venue = next(row for row in summary["balances"]["venues"] if row["venue"] == "bingx")
    assert F(venue["base_cost_total"]) == F(venue["base_cost_used"]) == 5 * 72
    assert F(venue["base_cost_free"]) == 0
    assert venue["first_buy_replacement_ms"] == plan["sources"][0]["first_ms"] + MINUTE
    rows = [row for row in _raw_frames(directory / "series.bin") if row["scope"] == "venue:bingx"]
    assert len(rows) == 2
    last = rows[1]["ohlc"]
    assert list(map(F, last[FIELDS.index("base_cost_free")])) == list(map(F, (0, 360, 0, 0)))
    assert list(map(F, last[FIELDS.index("base_cost_used")])) == list(map(F, (216, 360, 0, 360)))
    assert list(map(F, last[FIELDS.index("base_cost_total")])) == list(map(F, (216, 360, 216, 360)))
    assert F(venue["spent_mean"]) == (100 + 190 + 58 * 271 + F("416.8")) / 61

    plan.update(output_dir=str(tmp_path / "summary/engine"), balance_statistics="summary")
    compact = runner.engine_run(Path(value), plan, tmp_path / "summary")["summary"][
        "configurations"
    ][0]
    assert compact == summary


def test_shared_price_point_marks_offset_before_a_buy(tmp_path: Path) -> None:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("explicit compiled offline sweep executable required")
    plan = limit_balance_fixture(
        tmp_path / "fixture", {"bingx": [100] * 60 + [89], "okx": [100] * 60 + [111]}, "0"
    )
    directory = Path(plan["output_dir"])
    runner.engine_run(Path(value), plan, directory.parent)
    rows = [row for row in _raw_frames(directory / "series.bin") if row["scope"] == "all"]
    # The two simultaneous price changes (+11 and -11) cancel exactly.
    # The new BUY executes at 90 and is marked at 89 with a 0.18 fee.
    assert list(map(F, rows[-1]["ohlc"][0])) == [F(-1), F(-1), F("-2.18"), F("-2.18")]


def test_simultaneous_buy_and_sell_retain_shared_spent_peak(tmp_path: Path) -> None:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("explicit compiled offline sweep executable required")
    plan = limit_balance_fixture(
        tmp_path / "fixture", {"bingx": [100] * 60 + [89], "okx": [100] * 60 + [116]}, "0"
    )
    directory = Path(plan["output_dir"])
    row = runner.engine_run(Path(value), plan, directory.parent)["summary"]["configurations"][0]
    # The first source buys for 90 and the last sells a position that cost 100.
    # A temporary 590 due only to that iteration order is not a shared spent peak.
    balances = row["balances"]["total"]
    assert F(balances["spent_max"]) == 500 and F(balances["spent"]) == 490
    hours = [frame for frame in _raw_frames(directory / "series.bin") if frame["scope"] == "all"]
    assert list(map(F, hours[-1]["ohlc"][-1])) == list(map(F, (500, 500, 490, 490)))
    assert write_shard(tmp_path / "catalog", [row], 0, {}, directory / "series.bin") == 1


def test_scope_without_observations_has_no_rates_or_candles(tmp_path: Path) -> None:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("explicit compiled offline sweep executable required")
    plan = fixture(tmp_path / "fixture", "OHLC")
    plan["max_records"] = 1
    directory = Path(plan["output_dir"])
    row = runner.engine_run(Path(value), plan, directory.parent)["summary"]["configurations"][0]
    matrix.check_balance_summary(row)
    no_data = {s["venue"] for s in row["balances"]["venues"] if s["minutes"] == 0}
    assert no_data == {"gate", "htx", "kucoin", "okx"}
    for scope in row["balances"]["venues"]:
        if scope["venue"] in no_data:
            assert scope["start_ms"] == scope["end_ms"]
            assert F(scope["rp_total"]) == F(scope["spent_max"]) == 0
            assert all(
                scope[field] is None
                for field in (
                    "spent_mean",
                    "spent_median",
                    "rp_30d",
                    "rp_30d_over_peak_pct",
                    "rp_30d_over_median_pct",
                    "rp_30d_over_mean_pct",
                )
            )
    assert all(
        f["scope"].removeprefix("venue:") not in no_data
        for f in _raw_frames(directory / "series.bin")
    )


def test_hour_catalog_resource_failure_cannot_publish_a_complete_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("explicit compiled offline sweep executable required")
    plan = fixture(tmp_path / "fixture", "OHLC")
    directory = Path(plan["output_dir"])
    row = runner.engine_run(Path(value), plan, directory.parent)["summary"]["configurations"][0]
    calls = []

    def limit(root: Path, pid: int) -> dict[str, int]:
        calls.append((root, pid))
        return {
            "available_bytes": runner.LIMITS["min_available_bytes"],
            "free_disk_bytes": runner.LIMITS["min_free_disk_bytes"],
            "rss_bytes": 1,
            "artifact_bytes": 1 if len(calls) < 3 else runner.LIMITS["max_output_bytes"] + 1,
        }

    # Advance the writer's sampling clock between the frame and its nested OHLC scan.
    from types import SimpleNamespace

    monkeypatch.setattr(output, "time", SimpleNamespace(monotonic=iter(range(100)).__next__))
    monkeypatch.setattr(runner, "resource_observation", limit)
    target = tmp_path / "catalog"
    with pytest.raises(runner.ResourceLimit):
        write_shard(target, [row], 0, {}, directory / "series.bin", resource_root=tmp_path)
    with closing(matrix._readonly(target / "details.sqlite")) as db:
        assert db.execute("SELECT value FROM metadata WHERE key='complete'").fetchone() is None
    assert len(calls) == 3 and all(root == tmp_path for root, _ in calls)
