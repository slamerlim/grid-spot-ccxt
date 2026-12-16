"""Offline LIMIT scope exits with a temporary or terminal quote gap."""

import json
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner

from .test_research_sweep_gap_policy import START, run_failure, source
from .test_sweep_limit_orders import binary as binary
from .test_sweep_limit_orders import plan_for, trades

MINUTE = 60_000


def _case(directory: Path, scope: str, fresh: int | None) -> dict[str, Any]:
    # At 107.50 the projected net after both fees is 2.075, just below
    # 2% of peak 105. Omitting either fee or retaining the last 5 triggers
    # too soon. The next observation at 108 clears the target with 2.574.
    prices = directory.parent / "prices"
    stale = source(
        prices,
        "gate" if scope == "venue" else "bingx",
        "A",
        [5] if fresh is None else [5, fresh, fresh, fresh + 1],
        [0] if fresh is None else [0, 64, 65, 66],
    )
    active = source(prices, "gate", "B", [100, 107.5, 108, 109, 109, 109, 109])
    plan = plan_for(
        [stale, active],
        directory,
        venue_tp="2" if scope == "venue" else "15",
        global_tp="2" if scope == "global" else "15",
    )
    return dict(
        plan,
        release_closed_pairs_on_venue_tp_v1=True,
        release_closed_pairs_on_global_tp_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        record_tp_signals_v1=True,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
    )


@pytest.mark.parametrize("scope", ["venue", "global"])
def test_zero_mark_only_changes_scope_decision(tmp_path: Path, binary: Path, scope: str) -> None:
    old, new = tmp_path / "original", tmp_path / "zero"
    original = _case(old, scope, None)
    baseline = runner.engine_run(binary, original, old)["summary"]["configurations"][0]
    assert not baseline["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert [t["side"] for t in trades(old)] == ["BUY", "BUY"]

    plan = dict(original, output_dir=str(new / "engine"), stale_zero_tp_v1=True)
    result = runner.engine_run(binary, plan, new)["summary"]["configurations"][0]
    assert result["stale_zero_tp_v1"] is True
    cycles = result["aggregate_cycles"]
    signals = cycles["monthly_tp_signals_v1"][0][1]
    assert sum(signals) == 1 and signals[int(scope == "venue")] == 1
    (episode,) = cycles["tp_exit_episodes_v1"]
    assert episode["scope"] == ("gate" if scope == "venue" else "total")
    assert episode["start_ms"] == START + 2 * MINUTE
    assert episode["original"] == 2 and episode["remaining"] == 1
    assert F(episode["remaining_spent"]) == 5
    assert cycles["tp_sell_wait_v1"]["total"]["open_positions"] == 1
    sales = [t for t in trades(new) if t["side"] == "SELL"]
    assert [(t["source_id"], F(t["price"]), t["timestamp_ms"], t["exit_scope"]) for t in sales] == [
        ("gate:B/USDT", F(108), START + 3 * MINUTE, scope)
    ]
    # Portfolio reporting retains the original mark. Realized sale at 108,
    # new B seed at 109, unsold A at 5. No synthetic terminal write-off.
    assert F(result["total"]["open_value"]) == 114
    assert F(result["total"]["spent"]) == 114
    assert F(result["total"]["total_pnl"]) == 8 - F(105 + 108 + 109, 500)


@pytest.mark.parametrize("scope", ["venue", "global"])
@pytest.mark.parametrize("fresh", [3, 8])
def test_wait_for_quote_then_post_and_wait_for_strict_crossing(
    tmp_path: Path, binary: Path, scope: str, fresh: int
) -> None:
    # 3 crosses the old BUY. 8 crosses the old SELL. Neither order survives
    # the signal. On return only a new SELL may be posted at the fresh price.
    directory = tmp_path / "full"
    # The quote returns more than an hour after the signal. There is no
    # working order to review until the first fresh price is observed.
    plan = dict(
        _case(directory, scope, fresh),
        stale_zero_tp_v1=True,
        review_pending_sell_once_after_hour_v1=True,
    )
    result = runner.engine_run(binary, plan, directory)["summary"]["configurations"]
    stale = plan["sources"][0]["id"]
    events = [t for t in trades(directory) if t["source_id"] == stale]
    seed, sale = events[:2]
    assert seed["side"] == "BUY" and seed["timestamp_ms"] == START
    assert sale["side"] == "SELL" and sale["exit_scope"] == scope
    assert sale["timestamp_ms"] == sale["quote_timestamp_ms"] == START + 66 * MINUTE
    assert F(sale["price"]) == fresh and F(sale["quantity"]) == 1
    (episode,) = result[0]["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert episode["start_ms"] == START + 2 * MINUTE
    assert episode["remaining"] == 0 and episode["last_fill_ms"] == sale["timestamp_ms"]

    paused = tmp_path / "paused"
    runner.engine_run(
        binary,
        dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=3),
        paused,
        expected_codes=(3,),
    )
    checkpoint = json.loads((paused / "engine/checkpoint.latest.json").read_bytes())
    pending = checkpoint["configurations"][0]["pairs"][0]
    assert pending[f"pending_{scope}_sell"]
    assert pending["awaiting_exit_quote"] is True
    assert F(pending["accepted_sell_lots"]) == 0
    assert F(pending["metrics"]["value"]) == 5
    resumed = tmp_path / "resumed"
    resumed.mkdir()
    restored = runner.copy_checkpoint(binary, paused, resumed)
    assert runner.engine_run(binary, restored, resumed)["summary"]["configurations"] == result
    assert trades(resumed) == trades(directory)


def test_zero_mark_requires_repricing(tmp_path: Path, binary: Path) -> None:
    directory = tmp_path / "invalid"
    plan = dict(_case(directory, "global", None), stale_zero_tp_v1=True)
    del plan["reprice_sell_on_scope_tp_v1"]
    assert "stale_zero_tp_v1" in run_failure(binary, plan, directory)


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("venue", {"venue": "venue", "zero": "venue"}),
        ("global", {"portfolio": "global", "zero": "global"}),
        ("both", {"venue": "venue", "portfolio": "global", "zero": "global"}),
    ],
)
def test_independent_tp_quote_modes_in_one_batch(
    tmp_path: Path, binary: Path, target: str, expected: dict[str, str]
) -> None:
    # In the last case both targets are reached on the same venue. An
    # eligible global exit takes precedence, even under the zero policy.
    directory = tmp_path / "modes"
    plan = _case(directory, "global" if target == "global" else "venue", None)
    (base,) = plan["configurations"]
    if target == "both":
        base["global_tp_pct"] = "2"
    modes = ("fresh", "venue", "portfolio", "zero")
    plan["configurations"] = [dict(base, id=m, tp_freshness_v1=m) for m in modes]
    plan["threads"] = 4
    plan["balance_statistics"] = "daily"
    result = runner.engine_run(binary, plan, directory)["summary"]["configurations"]
    events = trades(directory)
    for mode, row in zip(modes, result, strict=True):
        assert row["id"] == row["tp_freshness_v1"] == mode
        scope = expected.get(mode)
        episodes = row["aggregate_cycles"]["tp_exit_episodes_v1"]
        sales = [t for t in events if t["config_id"] == mode and t["side"] == "SELL"]
        if scope is None:
            assert not episodes and not sales
            assert F(row["total"]["spent"]) == 105
            continue
        (signal,) = episodes
        assert signal["scope"] == ("gate" if scope == "venue" else "total")
        assert signal["start_ms"] == START + 2 * MINUTE
        assert signal["remaining"] == 1 and F(signal["remaining_spent"]) == 5
        (sale,) = sales
        assert sale["source_id"] == "gate:B/USDT" and sale["exit_scope"] == scope
        assert sale["timestamp_ms"] == START + 3 * MINUTE and F(sale["price"]) == 108


@pytest.mark.parametrize(
    "invalid",
    [
        "unknown",
        "legacy-true",
        "legacy-false",
        "reprice_sell_on_scope_tp_v1",
        "release_closed_pairs_on_global_tp_v1",
        "release_closed_pairs_on_venue_tp_v1",
    ],
)
def test_reject_invalid_or_ambiguous_scope_policy(
    tmp_path: Path, binary: Path, invalid: str
) -> None:
    directory = tmp_path / "invalid"
    plan = _case(directory, "global", None)
    plan["configurations"][0]["tp_freshness_v1"] = "unknown" if invalid == "unknown" else "venue"
    if invalid.startswith("legacy-"):
        plan["stale_zero_tp_v1"] = invalid == "legacy-true"
    elif invalid != "unknown":
        del plan[invalid]
    assert "tp_freshness_v1" in run_failure(binary, plan, directory)


def test_restart_keeps_an_independent_minimum_sell_until_crossing(
    tmp_path: Path, binary: Path
) -> None:
    minutes = [0, 1, 2, 3, 61, 62, 63, 64, 65, 66]
    a = source(
        tmp_path / "prices", "bingx", "A", [5, 4.8, 4.8, 4.8, 4.8, 4.8, 4.8, 5, 6, 6], minutes
    )
    a["rules"]["min_cost"] = "5"
    b = source(
        tmp_path / "prices",
        "gate",
        "B",
        [100, 105, 106, 106, 106, 109, 110, 110, 110, 110],
        minutes,
    )
    d = tmp_path / "restart"
    plan = dict(
        plan_for([a, b], d, venue_tp="15"),
        release_closed_pairs_on_venue_tp_v1=True,
        release_closed_pairs_on_global_tp_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        record_tp_signals_v1=True,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
        review_pending_sell_once_after_hour_v1=True,
    )
    cfg = plan["configurations"][0]
    cfg["tp_freshness_v1"] = "portfolio"
    ctrl = tmp_path / "wait"
    baseline = runner.engine_run(binary, dict(plan, output_dir=str(ctrl / "engine")), ctrl)[
        "summary"
    ]["configurations"][0]
    assert baseline["aggregate_cycles"]["tp_exit_episodes_v1"][1]["start_ms"] > START + 65 * MINUTE
    cfg["global_minimum_restart_v1"] = True
    result = runner.engine_run(binary, plan, d)["summary"]["configurations"]
    old, new = result[0]["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert old["detached"] == [[a["id"], START + 61 * MINUTE]]
    assert old["last_fill_ms"] == START + 65 * MINUTE and old["remaining"] == 0
    assert new["start_ms"] == START + 62 * MINUTE and new["original"] == 1
    assert new["last_fill_ms"] == START + 63 * MINUTE and new["remaining"] == 0
    assert [
        (x["source_id"], F(x["price"]), x["exit_scope"]) for x in trades(d) if x["side"] == "SELL"
    ] == [(b["id"], F(105), "global"), (b["id"], F(109), "global"), (a["id"], F(5), "global")]
    assert F(result[0]["total"]["spent"]) == 116
    assert F(result[0]["aggregate_cycles"]["global"]["baseline_fees"]) == F(
        5 + 5 + 100 + 105 + 106 + 109, 500
    )
    partial = tmp_path / "partial"
    runner.engine_run(
        binary,
        dict(plan, output_dir=str(partial / "engine"), stop_after_blocks=6),
        partial,
        expected_codes=(3,),
    )
    ckpt = json.loads((partial / "engine/checkpoint.latest.json").read_bytes())["configurations"][0]
    assert ckpt["pairs"][0]["detached_global_sell"]
    assert F(ckpt["pairs"][0]["accepted_sell_lots"]) == 1
    assert F(ckpt["total"]["spent"]) == 111
    assert F(ckpt["aggregate_cycles"]["global"]["peak_spent"]) == 106
    resume = tmp_path / "resume"
    resume.mkdir()
    restored = runner.copy_checkpoint(binary, partial, resume)
    assert runner.engine_run(binary, restored, resume)["summary"]["configurations"] == result
    assert trades(resume) == trades(d)


def test_restart_does_not_detach_at_tick_equality(tmp_path: Path, binary: Path) -> None:
    d = tmp_path / "tick"
    a = source(tmp_path / "prices", "bingx", "A", [5, 4.999, 4.999, 5, 5.01], [0, 1, 61, 62, 63])
    a["rules"]["min_cost"] = "5"
    b = source(
        tmp_path / "prices",
        "gate",
        "B",
        [100, 105, 106, 106, 106, 109, 109],
        [0, 1, 2, 3, 61, 62, 63],
    )
    plan = dict(
        plan_for([a, b], d, venue_tp="15"),
        release_closed_pairs_on_venue_tp_v1=True,
        release_closed_pairs_on_global_tp_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        record_tp_signals_v1=True,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
        review_pending_sell_once_after_hour_v1=True,
    )
    plan["configurations"][0].update(tp_freshness_v1="portfolio", global_minimum_restart_v1=True)
    r = runner.engine_run(binary, plan, d)["summary"]["configurations"][0]
    first = r["aggregate_cycles"]["tp_exit_episodes_v1"][0]
    assert "detached" not in first and first["last_fill_ms"] == START + 63 * MINUTE
    bad = tmp_path / "bad"
    plan.pop("review_pending_sell_once_after_hour_v1")
    assert "global_minimum_restart_v1" in run_failure(
        binary, dict(plan, output_dir=str(bad / "engine")), bad
    )
