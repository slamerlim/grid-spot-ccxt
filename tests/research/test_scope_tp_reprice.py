from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_sweep_limit_orders import plan_for, trades


@pytest.fixture
def engine() -> Path:
    import os

    selected = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not selected:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the offline research executable")
    return Path(selected)


def test_tp_signal_price_replaces_inherited_sell_and_recovers(tmp_path: Path, engine: Path) -> None:
    inputs = tmp_path / "inputs"
    markets = [
        source(inputs, "bingx", "A", [100, 100, 95, 95, 95, 96, 101]),
        source(inputs, "bingx", "B", [100, 106, 107, 111, 112, 109, 109]),
        source(inputs, "bingx", "C", [100, 100, 101, 100, 100], [2, 3, 4, 5, 6]),
        source(inputs, "gate", "D", [100, 100, 100, 114, 115, 115, 115]),
    ]
    base = dict(
        plan_for(markets, tmp_path, "2", "3"),
        release_closed_pairs_on_global_tp_v1=True,
        release_closed_pairs_on_venue_tp_v1=True,
    )

    def replay(name: str, **changes: Any) -> Any:
        path = tmp_path / name
        return run.engine_run(engine, dict(base, output_dir=str(path / "engine"), **changes), path)[
            "summary"
        ]["configurations"][0]

    control = replay("fixed")
    counts = replay("counts", record_tp_signals_v1=True)
    months = counts["aggregate_cycles"].pop("monthly_tp_signals_v1")
    assert months[0][0] == START and months[0][1][:2] == [1, 1]
    assert counts == control
    assert trades(tmp_path / "fixed") == trades(tmp_path / "counts")

    flags = {"record_tp_signals_v1": True, "reprice_sell_on_scope_tp_v1": True}
    candidate = replay("reprice", **flags)
    for name, stamp, price in [("fixed", 360_000, 100), ("reprice", 300_000, 95)]:
        fills = [
            e
            for e in trades(tmp_path / name)
            if e["source_id"] == "bingx:A/USDT" and e["side"] == "SELL"
        ]
        assert (
            fills[0]["exit_scope"],
            fills[0]["timestamp_ms"] - START,
            Fraction(fills[0]["price"]),
        ) == ("global", stamp, Fraction(price))
    stop, restart = tmp_path / "stopped", tmp_path / "restart"
    run.engine_run(
        engine,
        dict(base, **flags, stop_after_blocks=4, output_dir=str(stop / "engine")),
        stop,
        expected_codes=(3,),
    )
    restart.mkdir()
    resumed = run.engine_run(engine, run.copy_checkpoint(engine, stop, restart), restart)
    assert resumed["summary"]["configurations"][0] == candidate
    assert trades(restart) == trades(tmp_path / "reprice")


@pytest.mark.parametrize(
    ("offsets", "prices", "expected"),
    [
        ([0, 1, 60, 61, 62, 63], [100, 100, 91, 94, 94, 95], (63, 94)),
        ([0, 1, 60, 70, 80, 81], [100, 100, 91, 93, 93, 95], (81, 93)),
        ([0, 1, 60, 61, 62, 63], [100, 100, 91, 101, 94, 95], (61, 100)),
    ],
)
def test_hourly_review_checks_the_existing_sell_first(
    tmp_path: Path, engine: Path, offsets: list[int], prices: list[int], expected: tuple[int, int]
) -> None:
    sources = [
        source(tmp_path / "src", "bingx", "A", prices, offsets),
        source(tmp_path / "src", "bingx", "B", [100, 106, 107, 107, 107, 107], offsets),
    ]
    directory = tmp_path / "hourly"
    plan = dict(
        plan_for(sources, directory, "2", "15"),
        hourly_pending_sell_reprice_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        record_tp_signals_v1=True,
        record_month_end_reserves_v1=True,
    )
    frame = run.engine_run(engine, plan, directory)["summary"]["configurations"][0]
    (event,) = [
        e
        for e in trades(directory)
        if e["source_id"] == "bingx:A/USDT"
        and e["side"] == "SELL"
        and e.get("exit_scope") == "venue"
    ]
    assert (event["timestamp_ms"] - START, Fraction(event["price"])) == (
        expected[0] * 60_000,
        Fraction(expected[1]),
    )
    counts = frame["aggregate_cycles"]["monthly_tp_signals_v1"]
    assert counts == [[START, [0, 1, 0, 0, 0, 0, 0, 0]]]
    stopped, resumed = tmp_path / "stop", tmp_path / "resumed"
    run.engine_run(
        engine,
        dict(plan, stop_after_blocks=3, output_dir=str(stopped / "engine")),
        stopped,
        expected_codes=(3,),
    )
    resumed.mkdir()
    copy = run.engine_run(engine, run.copy_checkpoint(engine, stopped, resumed), resumed)
    assert copy["summary"]["configurations"][0] == frame
    assert trades(resumed) == trades(directory)


@pytest.mark.parametrize("with_gap", [False, True])
def test_minute_reprice_wait_and_restoration(tmp_path: Path, engine: Path, with_gap: bool) -> None:
    # B reaches venue TP at minute 1. B then sells at 106. A's first lower
    # quote reprices its sell to 98, equality leaves it resting, and 99 fills it.
    offset = 7 if with_gap else 2
    ticks = [0, 1, offset, offset + 1, offset + 2]
    markets = [
        source(tmp_path / "in", "bingx", "A", [100, 100, 98, 98, 99], ticks),
        source(tmp_path / "in", "bingx", "B", [100, 106, 107, 107, 107], ticks),
    ]
    full = tmp_path / "full"
    plan = dict(
        plan_for(markets, full, "2", "15"),
        reprice_sell_on_scope_tp_v1=True,
        pending_sell_reprice_minutes_v1=1,
        record_tp_sell_wait_v1=True,
        start_ms=START,
        end_ms=START + (offset + 3) * 60_000,
    )
    frame = run.engine_run(engine, plan, full)["summary"]["configurations"][0]
    sales = [
        (e["source_id"], Fraction(e["price"]), e["timestamp_ms"] - START)
        for e in trades(full)
        if e["side"] == "SELL"
    ]
    assert sales == [
        ("bingx:B/USDT", Fraction(106), offset * 60_000),
        ("bingx:A/USDT", Fraction(98), (offset + 2) * 60_000),
    ]
    wait = frame["aggregate_cycles"]["tp_sell_wait_v1"]
    stats = wait["total"]
    assert stats == wait["venues"]["bingx"]
    assert (stats["filled_positions"], stats["open_positions"], stats["periodic_replacements"]) == (
        2,
        0,
        1,
    )
    assert Fraction(stats["filled_cost"]) == 200
    assert Fraction(stats["filled_cost_ms"]) == 100 * 2 * offset * 60_000
    stop, resume = tmp_path / "stop", tmp_path / "resume"
    run.engine_run(
        engine,
        dict(plan, output_dir=str(stop / "engine"), stop_after_blocks=3),
        stop,
        expected_codes=(3,),
    )
    resume.mkdir()
    restored = run.engine_run(engine, run.copy_checkpoint(engine, stop, resume), resume)
    assert restored["summary"]["configurations"][0] == frame
    assert trades(resume) == trades(full)


def test_wait_survives_takeover_and_censors_missing_quote_at_end(
    tmp_path: Path, engine: Path
) -> None:
    # A gets its venue TP at minute 1, followed by the global TP at minute 2.
    # It then has no observations. B sells at minute 4. End is minute 6.
    markets = [
        source(tmp_path / "in", "bingx", "A", [100, 103, 102]),
        source(tmp_path / "in", "gate", "B", [100, 98, 110, 110, 112]),
    ]
    work = tmp_path / "obs"
    plan = dict(
        plan_for(markets, work, "2", "4"),
        reprice_sell_on_scope_tp_v1=True,
        record_tp_sell_wait_v1=True,
        pending_sell_reprice_minutes_v1=1,
        start_ms=START,
        end_ms=START + 6 * 60_000,
    )
    frame = run.engine_run(engine, plan, work)["summary"]["configurations"][0]
    sales = [r for r in trades(work) if r["side"] == "SELL"]
    assert [(r["source_id"], r["exit_scope"], r["timestamp_ms"] - START) for r in sales] == [
        ("gate:B/USDT", "global", 4 * 60_000)
    ]
    stats = frame["aggregate_cycles"]["tp_sell_wait_v1"]
    a, b, t = stats["venues"]["bingx"], stats["venues"]["gate"], stats["total"]
    assert a["open_positions"] == b["filled_positions"] == 1
    assert Fraction(a["open_cost_ms"]) == 100 * 5 * 60_000
    assert Fraction(b["filled_cost_ms"]) == 100 * 2 * 60_000
    for key in (
        "open_cost",
        "open_cost_ms",
        "filled_cost",
        "filled_cost_ms",
        "periodic_replacements",
        "filled_positions",
        "open_positions",
    ):
        assert Fraction(t[key]) == Fraction(a[key]) + Fraction(b[key])
    quiet = tmp_path / "unobserved"
    other = run.engine_run(
        engine, dict(plan, output_dir=str(quiet / "engine"), record_tp_sell_wait_v1=False), quiet
    )["summary"]["configurations"][0]
    del frame["aggregate_cycles"]["tp_sell_wait_v1"]
    assert frame == other and trades(work) == trades(quiet)


@pytest.mark.parametrize(
    ("first_fresh", "prices", "fill_index", "fill_price", "replacements"),
    [
        (1441, [100, 100, 94, 90, 90, 80, 81, 91], 7, 90, 1),
        (1500, [100, 100, 94, 90, 90, 80, 81, 91], 7, 90, 1),
        (1441, [100, 100, 94, 100, 90, 80, 81, 101], 7, 100, 0),
        (1441, [100, 100, 94, 101, 90, 80, 81, 91], 3, 100, 0),
    ],
)
@pytest.mark.parametrize("day", [True, False], ids=["day", "hour"])
def test_one_time_review_freshness_priority_and_recovery(
    tmp_path: Path,
    engine: Path,
    first_fresh: int,
    prices: list[int],
    fill_index: int,
    fill_price: int,
    replacements: int,
    day: bool,
) -> None:
    interval = 1440 if day else 60
    first_fresh += interval - 1440
    ticks = [0, 1, interval, first_fresh, first_fresh + 1, 3000, 3001, 3002]
    flag = (
        "review_pending_sell_once_after_day_v1" if day else "review_pending_sell_once_after_hour_v1"
    )
    markets = [
        source(tmp_path / "in", "bingx", "A", prices, ticks),
        source(tmp_path / "in", "bingx", "B", [100, 106, *([107] * 6)], ticks),
    ]
    full = tmp_path / "full"
    plan = dict(
        plan_for(markets, full, "2", "15"),
        reprice_sell_on_scope_tp_v1=True,
        **{flag: True},
        record_tp_sell_wait_v1=True,
        start_ms=START,
        end_ms=START + (ticks[-1] + 1) * 60_000,
    )
    summary = run.engine_run(engine, plan, full)["summary"]
    assert summary[flag] is True
    frame = summary["configurations"][0]
    event = next(
        e for e in trades(full) if e["source_id"] == "bingx:A/USDT" and e["side"] == "SELL"
    )
    assert (event["exit_scope"], event["timestamp_ms"], Fraction(event["price"])) == (
        "venue",
        START + ticks[fill_index] * 60_000,
        Fraction(fill_price),
    )
    assert (
        frame["aggregate_cycles"]["tp_sell_wait_v1"]["total"]["periodic_replacements"]
        == replacements
    )
    for blocks in (3, 5):
        stop, resume = tmp_path / f"stop-{blocks}", tmp_path / f"resume-{blocks}"
        run.engine_run(
            engine,
            dict(plan, output_dir=str(stop / "engine"), stop_after_blocks=blocks),
            stop,
            expected_codes=(3,),
        )
        resume.mkdir()
        restored = run.engine_run(engine, run.copy_checkpoint(engine, stop, resume), resume)
        assert restored["summary"]["configurations"][0] == frame
        assert trades(resume) == trades(full)


@pytest.mark.parametrize("interval", [60, 1440])
def test_one_review_restarts_at_global_takeover(
    tmp_path: Path, engine: Path, interval: int
) -> None:
    ticks = [0, 1, 2, interval + 1, interval + 2, interval + 3, interval + 4]
    flag = (
        "review_pending_sell_once_after_day_v1"
        if interval == 1440
        else "review_pending_sell_once_after_hour_v1"
    )
    markets = [
        source(tmp_path / "in", "bingx", "A", [100, 103, 102, 90, 94, 94, 95], ticks),
        source(tmp_path / "in", "gate", "B", [100, 98, 110, 111, 111, 111, 111], ticks),
    ]
    full = tmp_path / "takeover"
    plan = dict(
        plan_for(markets, full, "2", "4"),
        reprice_sell_on_scope_tp_v1=True,
        **{flag: True},
        record_tp_sell_wait_v1=True,
        start_ms=START,
        end_ms=START + (interval + 5) * 60_000,
    )
    run.engine_run(engine, plan, full)
    sale = next(e for e in trades(full) if e["source_id"] == "bingx:A/USDT" and e["side"] == "SELL")
    assert (sale["exit_scope"], sale["timestamp_ms"], Fraction(sale["price"])) == (
        "global",
        START + (interval + 4) * 60_000,
        Fraction(94),
    )


@pytest.mark.parametrize("interval", [0, -1, True, 1.5, "1"])
def test_invalid_minute_interval(tmp_path: Path, engine: Path, interval: Any) -> None:
    src = source(tmp_path / "in", "gate", "A", [100, 100])
    p = dict(
        plan_for([src], tmp_path, "2", "4"),
        reprice_sell_on_scope_tp_v1=True,
        pending_sell_reprice_minutes_v1=interval,
    )
    assert "positive integer" in run_failure(engine, p, tmp_path / "bad").lower()


@pytest.mark.parametrize(
    "changes",
    [
        {"reprice_sell_on_scope_tp_v1": False},
        {"pending_sell_reprice_minutes_v1": 1440},
        {"hourly_pending_sell_reprice_v1": True},
        {"reprice_on_each_observation_v1": True},
    ],
)
def test_one_review_excludes_other_schedules(
    tmp_path: Path, engine: Path, changes: dict[str, Any]
) -> None:
    src = source(tmp_path / "in", "gate", "A", [100, 100])
    p = dict(
        plan_for([src], tmp_path, "2", "4"),
        reprice_sell_on_scope_tp_v1=True,
        review_pending_sell_once_after_day_v1=True,
    )
    p.update(changes)
    assert "one-time tp sell review" in run_failure(engine, p, tmp_path / "bad").lower()


def test_explicit_60_minutes_agrees_with_existing_hourly_policy(
    tmp_path: Path, engine: Path
) -> None:
    ticks = [0, 1, 60, 61, 62, 63]
    markets = [
        source(tmp_path / "in", "gate", "A", [100, 100, 91, 94, 94, 95], ticks),
        source(tmp_path / "in", "gate", "B", [100, 106, 107, 107, 107, 107], ticks),
    ]
    old, new = tmp_path / "hourly", tmp_path / "minutes"
    plan = dict(plan_for(markets, old, "2", "15"), reprice_sell_on_scope_tp_v1=True)
    legacy = run.engine_run(engine, dict(plan, hourly_pending_sell_reprice_v1=True), old)
    explicit = run.engine_run(
        engine, dict(plan, pending_sell_reprice_minutes_v1=60, output_dir=str(new / "engine")), new
    )
    assert explicit["summary"]["configurations"] == legacy["summary"]["configurations"]
    assert trades(old) == trades(new)


@pytest.mark.parametrize("venue_tp,global_tp,scope", [("2", "15", "venue"), (None, "2", "global")])
def test_first_scope_can_keep_accepted_sell(
    tmp_path: Path, engine: Path, venue_tp: str | None, global_tp: str, scope: str
) -> None:
    # Both positions enter at 100 with a resting individual LIMIT of 115.
    # B starts the exit at 106; later observations at 115 are equal to the old LIMIT.
    markets = [
        source(tmp_path / "in", "bingx", "A", [100, 100, 101, 115, 116]),
        source(tmp_path / "in", "bingx", "B", [100, 106, 108, 115, 116]),
    ]
    for keep, expected in [(True, [(115, 4), (115, 4)]), (False, [(100, 2), (106, 2)])]:
        work = tmp_path / str(keep)
        plan = dict(
            plan_for(markets, work, venue_tp, global_tp),
            keep_accepted_sell_on_scope_tp_v1=keep,
            reprice_sell_on_scope_tp_v1=not keep,
            record_tp_sell_wait_v1=True,
        )
        result = run.engine_run(engine, plan, work)["summary"]
        first = {}
        for e in trades(work):
            if e["side"] == "SELL":
                first.setdefault(
                    e["source_id"],
                    (Fraction(e["price"]), (e["timestamp_ms"] - START) // 60_000, e["exit_scope"]),
                )
        assert list(first.values()) == [(price, minute, scope) for price, minute in expected]
        if keep:
            stopped, resumed = tmp_path / "stopped", tmp_path / "resumed"
            run.engine_run(
                engine,
                dict(plan, stop_after_blocks=3, output_dir=str(stopped / "engine")),
                stopped,
                expected_codes=(3,),
            )
            resumed.mkdir()
            assert (
                run.engine_run(engine, run.copy_checkpoint(engine, stopped, resumed), resumed)[
                    "summary"
                ]["configurations"]
                == result["configurations"]
            )
            assert trades(resumed) == trades(work)
