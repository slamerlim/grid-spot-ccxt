"""Dated LIMIT rules change new placements, never the terms of accepted fills."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.research_accounting_output import financial_rows
from scripts.research_sweep_matrix import _digest

from .test_leader_prepost import _job, _result
from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills, phases
from .test_sweep_portfolio_selection import feature_file, observation
from .test_token_unit_execution import event

Row = dict[str, Any]


def dated(
    root: Path,
    prices: list[int],
    changes: Row,
    *,
    initial: Row | None = None,
    policy: str = "B1",
    blocked: bool = False,
    minute: int = 1,
    **options: Any,
) -> Row:
    plan = _job(root, [(price,) * 4 for price in prices])
    market = plan["sources"][0]
    before = dict(
        id=market["id"],
        sha256=market["sha256"],
        at_ms=START,
        rules=dict(market["rules"], **(initial or {})),
        block_buy=blocked,
        cancel=False,
    )
    after = dict(
        before,
        at_ms=START + minute * MINUTE,
        rules=dict(before["rules"], **changes),
        block_buy=False,
    )
    after.update(options)
    events = [before, after]
    return dict(
        plan,
        schema="grid-research-sweep-plan-v2",
        market_rules_v1=dict(policy=policy, events=events, sha256=_digest(events)),
    )


@pytest.mark.parametrize("stop", [1, 2, 3])
def test_grandfathered_grid_and_later_minimum_on_restart(
    tmp_path: Path, engine: Path, stop: int
) -> None:
    plan = dated(
        tmp_path,
        [100, 94, 90, 110, 95],
        dict(min_amount="0.3", price_tick="1", amount_tick="0.1"),
    )
    full = tmp_path / "full"
    row = _result(engine, plan, full)
    trades = fills(full)
    # The original BUY 90.25 remains valid. A replacement SELL now rounds
    # upward to 103, and the subsequent ladder uses the new minimum of 0.3.
    assert [F(t["price"]) for t in trades] == [100, 95, F("90.25"), 103, 97]
    assert [F(t["quantity"]) for t in trades] == [1, 1, 1, 3, F("0.3")]
    assert F(row["balances"]["total"]["spent"]) == F("29.1")
    audits = [p["audit"][0] for p in phases(full)]
    assert [a[10] for a in audits] == [START + k * MINUTE for k in (0, 0, 0, 2, 3)]
    assert [F(a[1]) / F(a[2]) for a in audits] == [100, 94, 90, 110, 95]
    assert [F(a[2]) * int(a[3]) for a in audits] == [F(t["quantity"]) for t in trades]
    assert F(audits[2][7]) / F(audits[2][2]) == 100
    assert F(audits[4][7]) / F(audits[4][2]) == 110
    check_restart(engine, tmp_path, plan, row, stop)


def check_restart(engine: Path, tmp_path: Path, plan: Row, row: Row, stop: int) -> None:
    full = tmp_path / "full"
    partial, resume = tmp_path / "partial", tmp_path / "resume"
    runner.engine_run(
        engine,
        dict(plan, stop_after_blocks=stop, output_dir=str(partial / "engine")),
        partial,
        expected_codes=(3,),
    )
    resume.mkdir()
    continued = runner.copy_checkpoint(engine, partial, resume)
    assert _result(engine, continued, resume) == row
    for name in ("trades.jsonl", "series.bin", "configurations.bin"):
        assert (full / "engine" / name).read_bytes() == (resume / "engine" / name).read_bytes()


def test_b2_suppresses_only_new_buys(tmp_path: Path, engine: Path) -> None:
    for policy in ("B1", "B2"):
        folder = tmp_path / policy
        plan = dated(folder, [100, 94, 90, 110], {}, policy=policy, block_buy=True)
        _result(engine, plan, folder / "full")
        orders = fills(folder / "full")
        assert [t["side"] for t in orders] == (
            ["BUY", "BUY", "BUY", "SELL"] if policy == "B1" else ["BUY", "SELL"]
        )
        assert F(orders[-1]["quantity"]) == (3 if policy == "B1" else 1)
    blocked = tmp_path / "initial"
    plan = dated(blocked, [100, 94, 90], {}, policy="B2", blocked=True, minute=2)
    assert F(_result(engine, plan, blocked / "full")["balances"]["total"]["spent"]) == 0
    assert not fills(blocked / "full")


@pytest.mark.parametrize("policy", ["B1", "B2"])
def test_swap_uses_new_step_and_b2_permits_reentry(
    tmp_path: Path, engine: Path, policy: str
) -> None:
    # No print in minute 2. The first fresh post-swap market trades in whole units.
    plan = dated(
        tmp_path,
        [100, 100, 1, 2],
        dict(min_amount="1", amount_tick="1"),
        policy=policy,
        minute=3,
        initial=dict(min_amount="0.015", amount_tick="0.001"),
        blocked=True,
    )
    market = source(tmp_path / "swap", "gate", "A", [100, 100, 1, 2, 2], [0, 1, 3, 4, 60])
    swap = event(market, old=1, new=100)
    rules = plan["market_rules_v1"]
    for version in rules["events"]:
        version["sha256"] = market["sha256"]
    rules["sha256"] = _digest(rules["events"])
    plan.update(
        sources=[market],
        token_units_v1=[swap],
        end_ms=market["last_ms"] + MINUTE,
        selection_features=feature_file(
            tmp_path / "rank.bin",
            [market],
            {market["id"]: [observation(0.3), observation(0.3)]},
            calendar=[swap],
        ),
    )
    full = tmp_path / "full"
    result = _result(engine, plan, full)
    if policy == "B1":
        seed, sale = fills(full)
        assert F(seed["quantity"]) == F("0.015") and F(sale["quantity"]) == 1
        (adjustment,) = result["token_units_v1"][market["id"]]["adjustments"]
        assert F(adjustment["after"]) == F("1.5")
        assert F(adjustment["residue"]) == F(result["balances"]["total"]["spent"]) == F("0.5")
        assert sale["timestamp_ms"] == START + 4 * MINUTE
    else:
        # Once the swap completes, the next hourly ranking can admit the pair.
        (seed,) = fills(full)
        assert seed["timestamp_ms"] == START + 60 * MINUTE
        assert F(seed["quantity"]) == 1 and F(seed["cost"]) == 2
        assert not result["token_units_v1"]


def test_explicit_cancel_posts_new_orders_only_below_current_price(
    tmp_path: Path, engine: Path
) -> None:
    plan = dated(
        tmp_path,
        [100, 94, 90],
        dict(min_amount="0.1", amount_tick="0.1", min_cost="15"),
        cancel=True,
    )
    full = tmp_path / "full"
    _result(engine, plan, full)
    seed, order = fills(full)
    assert F(seed["quantity"]) == 1
    # 95 was canceled before 94 arrived. At 90.25 one lot costs only 9.025.
    assert F(order["price"]) == F("90.25") and F(order["quantity"]) == F("0.2")
    assert phases(full)[1]["audit"][0][10] == START + MINUTE < order["timestamp_ms"]


def test_conditional_cancel_keeps_accepted_on_tick_level(tmp_path: Path, engine: Path) -> None:
    plan = dated(tmp_path, [100, 94, 89], dict(price_tick="1"), cancel_off_tick=True)
    full = tmp_path / "full"
    _result(engine, plan, full)
    assert [F(t["price"]) for t in fills(full)] == [100, 95, 90]
    seed, kept, replacement = phases(full)
    assert kept["audit"][0][10] == seed["at"]
    assert kept["at"] <= replacement["audit"][0][10] < replacement["at"]


@pytest.mark.parametrize("minute", [1, 3])
def test_coarser_quantity_tick_does_not_round_away_owned_coins(
    tmp_path: Path, engine: Path, minute: int
) -> None:
    plan = dated(
        tmp_path,
        [100, 94, 90, 110],
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.1", min_amount="0.1"),
        minute=minute,
    )
    full = tmp_path / "full"
    row = _result(engine, plan, full)
    trades = fills(full)
    assert [F(t["quantity"]) for t in trades[:3]] == [F("0.1")] * 3
    if minute == 1:
        # A new SELL would be below the new minimum. Keep the position and its cost.
        assert len(trades) == 3
        assert F(row["balances"]["total"]["spent"]) == F("28.525")
    else:
        # Prior SELL already accepted for 0.3 before the tick changed.
        assert F(trades[-1]["quantity"]) == F("0.3") and trades[-1]["side"] == "SELL"
        assert F(row["balances"]["total"]["spent"]) == 0


@pytest.mark.parametrize("stop", [1, 2, 3])
@pytest.mark.parametrize("low", [94, 85])
def test_preposted_fills_form_whole_lots_and_preserve_fifo_tail(
    tmp_path: Path, engine: Path, low: int, stop: int
) -> None:
    plan = dated(
        tmp_path,
        [100, low, 110, 110],
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.1", min_amount="0.6"),
    )
    full = tmp_path / "full"
    row = _result(engine, plan, full)
    *buys, sell = fills(full)
    prices = [F(100), F(95)]
    if low == 85:
        prices += [F("90.25"), F("85.73")]
    assert [F(t["price"]) for t in buys] == prices
    assert all(t["side"] == "BUY" and F(t["quantity"]) == F("0.6") for t in buys)
    assert all(a[10] == START for p in phases(full)[:2] for a in p["audit"])
    # At 94, .6+ .6 permits selling one whole unit at a FIFO cost of 98.
    # At 85, four prior orders crossed. Recompute the remainder on all 2.4 units.
    sold, dust = (1, F("0.2")) if low == 94 else (2, F("0.4"))
    basis = dust * prices[-1]
    released = sum(prices) * F("0.6") - basis
    assert sell["side"] == "SELL" and F(sell["quantity"]) == sold
    assert sell["timestamp_ms"] == START + 2 * MINUTE
    sale = phases(full)[-1]
    assert sale["audit"][0][0] == "individual" and F(sale["audit"][0][2]) == 1
    assert sale["audit"][0][10] == START + MINUTE
    assert F(sale["fills"][0][3]) == -released
    proceeds = F(sell["cost"])
    balance = row["balances"]["total"]
    assert F(balance["spent"]) == basis
    assert F(balance["base_cost_free"]) == F(row["total"]["open_value"]) == dust * 110
    assert F(balance["base_cost_used"]) == 0
    assert F(balance["rp_total"]) == proceeds - released - (proceeds + released) / 500
    check_restart(engine, tmp_path, plan, row, stop)


def test_restart_excludes_unranked_dust_from_draining_cost(tmp_path: Path, engine: Path) -> None:
    plan = dated(
        tmp_path,
        [100] * 59 + [94, 110, 110],
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.1", min_amount="0.6"),
    )
    market = plan["sources"][0]
    # The pair leaves the ranking at minute 60, just before its one-lot SELL.
    plan["selection_features"] = feature_file(
        tmp_path / "rank.bin",
        [market],
        {market["id"]: [observation(0.3), (0, 0, 0, 0, 0, 0, 0)]},
    )
    row = _result(engine, plan, tmp_path / "full")
    selection = row["portfolio_selection"]
    assert not selection["end_selected"] and selection["end_open_positions"] == 0
    assert F(selection["draining_cost_minutes"]) == 0
    # The unsellable 0.2 units bought at 95 still count toward spent.
    assert F(row["balances"]["total"]["spent"]) == 19
    check_restart(engine, tmp_path, plan, row, stop=61)


def test_publisher_requires_exact_fifo_proof_for_only_sub_lots(
    tmp_path: Path, engine: Path
) -> None:
    plan = dated(
        tmp_path,
        [100, 94, 110, 110],
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.1", min_amount="0.6"),
    )
    row = _result(engine, plan, tmp_path / "full")
    # Two 0.6 BUYs and one whole-unit SELL leave 0.2 at 95 with no open grid.
    assert row["aggregate_cycles"]["global"]["open_positions"] == 0
    with pytest.raises(ValueError, match="invalid ending inventory"):
        financial_rows(row)
    key = plan["sources"][0]["id"]
    proof = {key: dict(quantity="0.2", spent="19")}
    row["audited_ending_residues"] = proof
    totals, _ = financial_rows(row)
    for scope in ("gate", "total"):
        assert totals[scope]["open_positions"] == 0
        assert F(totals[scope]["spent"]) == 19
        assert F(totals[scope]["base_cost_free"]) == 22
    for qty, cost in (("0", "19"), ("0.2", "19.000001")):
        with pytest.raises(ValueError, match="invalid ending"):
            financial_rows(dict(row, audited_ending_residues={key: dict(quantity=qty, spent=cost)}))
    row["balances"]["venues"][0]["base_cost_used"] = "1"
    with pytest.raises(ValueError, match="invalid ending inventory"):
        financial_rows(row)


@pytest.mark.parametrize("scope", ["venue", "global"])
@pytest.mark.parametrize("reprice", [False, True])
def test_scope_sell_preserves_old_quantity_until_repriced(
    tmp_path: Path, engine: Path, scope: str, reprice: bool
) -> None:
    # The signal at 101 places 1.2 units before the whole-unit rule. A cross
    # at 102 fills that order. A fall to 99 instead requires a new LIMIT.
    prices = [100, 94, 101] + ([99, 100] if reprice else [102])
    plan = dated(
        tmp_path,
        prices,
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.1", min_amount="0.6"),
        minute=3,
    )
    if scope == "venue":
        plan["configurations"][0].update(exchange_tp_pct="2", global_tp_pct="5")
    full = tmp_path / "full"
    row = _result(engine, plan, full)
    _, _, sell, *later = fills(full)
    assert sell["side"] == "SELL" and all(t["side"] == "BUY" for t in later)
    assert F(sell["price"]) == (99 if reprice else 101)
    assert F(sell["quantity"]) == (1 if reprice else F("1.2"))
    audit = phases(full)[2]["audit"][0]
    assert audit[0] == scope and audit[10] == START + (3 if reprice else 2) * MINUTE
    assert sell["timestamp_ms"] == audit[10] + MINUTE
    (episode,) = row["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert episode["scope"] == ("gate" if scope == "venue" else "total")
    assert episode["remaining"] == 0 and episode["last_fill_ms"] == sell["timestamp_ms"]
    assert episode["start_ms"] == START + 2 * MINUTE
    assert F(row["balances"]["total"]["spent"]) - sum(F(t["cost"]) for t in later) == (
        19 if reprice else 0
    )
    if reprice:
        assert F(row["balances"]["total"]["rp_total"]) == 1 - F(99 + 98, 500)
        check_restart(engine, tmp_path, plan, row, 4)


def test_rejoined_fifo_tail_cannot_sell_at_reentry_quote(tmp_path: Path, engine: Path) -> None:
    # A repriced global SELL can offer only 1 of 1.8 units after the step change.
    # The retained 0.8 at 95 joins the next seed at 140. Its FIFO cost makes
    # the new one-unit TP (104 * 1.08) immediately marketable.
    plan = dated(
        tmp_path,
        [100, 94, 101, 99, 140, 141],
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.1", min_amount="0.9"),
        minute=3,
    )
    full = tmp_path / "full"
    row = _result(engine, plan, full)
    _, _, exit_fill, seed, sale, *_ = fills(full)
    assert exit_fill["exit_scope"] == "global" and F(exit_fill["quantity"]) == 1
    assert seed["side"] == "BUY" and F(seed["price"]) == 140
    assert sale["side"] == "SELL" and F(sale["quantity"]) == 1
    assert sale["timestamp_ms"] > seed["timestamp_ms"]
    assert F(phases(full)[4]["fills"][0][3]) == -104
    check_restart(engine, tmp_path, plan, row, 5)


@pytest.mark.parametrize(
    "scope,review_price",
    [("venue", 103), ("venue", 99), ("global", 103), ("global", 99)],
)
def test_accepted_scope_sell_survives_when_replacement_is_impossible(
    tmp_path: Path, engine: Path, scope: str, review_price: int
) -> None:
    # Even after the lot step grows to 1, the previously accepted 0.6 SELL is valid.
    # An equal or lower quote cannot fill it. A later cross must still be honored.
    plan = dated(
        tmp_path,
        [100, 103, review_price, 104],
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.1", min_amount="0.6"),
        minute=2,
    )
    if scope == "venue":
        plan["configurations"][0].update(exchange_tp_pct="2", global_tp_pct="5")
    full = tmp_path / "full"
    result = _result(engine, plan, full)
    (sale,) = (t for t in fills(full) if t["side"] == "SELL")
    assert F(sale["quantity"]) == F("0.6") and F(sale["price"]) == 103
    audit = phases(full)[1]["audit"][0]
    assert audit[0] == scope and audit[10] == START + MINUTE
    assert sale["timestamp_ms"] == START + 3 * MINUTE
    (episode,) = result["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert episode["remaining"] == 0 and episode["last_fill_ms"] == sale["timestamp_ms"]


@pytest.mark.parametrize(
    "initial",
    [
        dict(max_cost="50"),
        dict(max_amount="0.5", min_amount="0.5", amount_tick="0.5", min_cost="100"),
    ],
)
def test_impossible_minimum_blocks_new_seed(tmp_path: Path, engine: Path, initial: Row) -> None:
    plan = dated(tmp_path, [100, 94], {}, initial=initial)
    full = tmp_path / "full"
    row = _result(engine, plan, full)
    assert not fills(full)
    assert F(row["balances"]["total"]["quote_used"]) == 0


@pytest.mark.parametrize("bad", ["hash", "schema", "minute", "duplicate", "missing", "policy"])
def test_invalid_dated_plan_rejected(tmp_path: Path, engine: Path, bad: str) -> None:
    plan = dated(tmp_path, [100, 94], dict(min_amount="3"))
    rows = plan["market_rules_v1"]["events"]
    if bad == "hash":
        rows[0]["sha256"] = "f" * 64
    elif bad == "schema":
        plan["schema"] = "grid-research-sweep-plan-v1"
    elif bad == "minute":
        rows[1]["at_ms"] += 1
    elif bad == "duplicate":
        rows[1]["at_ms"] = START
    elif bad == "missing":
        rows.pop(0)
    else:
        plan["market_rules_v1"]["policy"] = "unknown"
    assert run_failure(engine, plan, tmp_path / "full")


def test_shared_price_steps_match_sequential_execution(engine: Path, tmp_path: Path) -> None:
    from scripts.research_sweep_binary import engine_results

    # Deep geometric levels require arbitrary precision for a small shared tick.
    # Exercise both the initial copy of the rules and the dated replacement.
    plan = dated(
        tmp_path,
        [100, 35, 111, 108, 40, 122],
        dict(price_tick="0.0000001"),
        initial=dict(price_tick="0.00000001"),
        minute=2,
    )
    cfg = plan["configurations"][0]
    plan["configurations"].append(dict(cfg, id="other", grid_depth_pct="50"))
    runs = []
    for threads in (1, 2):
        path = tmp_path / f"workers-{threads}"
        job = dict(plan, threads=threads, output_dir=str(path / "engine"))
        result = runner.engine_run(engine, job, path)
        rows = list(engine_results(path / "engine", result["summary"]))
        assert len(rows) == 2
        runs.append(rows)
    assert runs[0] == runs[1]
