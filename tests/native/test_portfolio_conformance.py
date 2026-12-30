"""Direct native/sweep checks using the same raw history and isolated wallets."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.native.owner import Owner
from scripts import research_sweep as runner
from scripts.research_sweep_binary import engine_results
from tests.native.test_runtime import config, fill, market, observation
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import plan_for, prepare_feature_plan

HOUR = 3_600_000
MINUTE = 60_000


@pytest.fixture
def research_binary() -> Path:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if value is None:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the current research executable")
    binary = Path(value).resolve()
    assert binary.is_file()
    return binary


def prepare(
    root: Path,
    binary: Path,
    specifications: list[tuple[str, str, int, list[int]]],
    budgets: dict[str, str],
    *,
    top_k: int,
    seats: bool = True,
    offsets: list[int] | None = None,
    targets: tuple[str | None, str | None] = ("5", "2"),
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    configuration = config(root, len(budgets))
    for row, (venue, amount) in zip(configuration["venues"], sorted(budgets.items()), strict=True):
        row.update(id=venue, allocated_usdt=amount)
    # Full, one-settlement invented fills make fee reservations exactly match
    # the research assumption. No real fee schedule is inferred from this.
    for side in ("buy", "sell"):
        configuration[f"paper_{side}_fee"]["max_settlements"] = 1
    profile = configuration["profile"]
    policy = profile["configuration"]
    policy["portfolio_selection_v1"]["top_k"] = top_k
    if not seats:
        del policy["portfolio_selection_v1"]["one_per_venue"]
    policy["exchange_tp_pct"], policy["global_tp_pct"] = targets
    sources = []
    for venue, asset, peak, prices in specifications:
        actual_offsets = list(range(len(prices))) if offsets is None else offsets
        row = source(
            root / "prices",
            venue,
            asset,
            [100, peak, 100, *prices],
            [-180, -120, -60, *actual_offsets],
        )
        # Both owners consume the same bytes under the spot archive name.
        path = Path(row["path"])
        row["path"] = str(path.rename(path.with_name(f"{venue}_USDT_{asset}.bin")))
        row["rules"]["min_cost"] = "85"
        sources.append(row)
    minutes = max(row["last_ms"] for row in sources) - START
    hours = minutes // HOUR + 1
    path, _ = prepare_feature_plan(root / "feature-input", sources, hours)
    feature_plan = json.loads(path.read_bytes())
    feature_plan.update(
        schema="grid-portfolio-selection-features-v2", observed_bars_v1=True, bar_minutes=60
    )
    runner.write_json(path, feature_plan)
    generated = subprocess.run(
        [str(binary), "selection-features", str(path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert generated.returncode == 0, generated.stderr
    receipt = json.loads(generated.stdout)
    features = {"parts": receipt["parts"]}
    directory = root / "research"
    plan = plan_for(sources, directory, features)
    plan.update(profile["strategy_plan_options"])
    plan.update(
        configurations=[dict(policy, venue_funding_v1=budgets)],
        balance_statistics="daily",
        buy_age_tp_study_v1=True,
        single_daily_v1=True,
        result_output="framed_msgpack_v1",
        intraminute_order_v1="OHLC",
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
        start_ms=START,
        end_ms=START + minutes + MINUTE,
    )
    summary = runner.engine_run(binary, plan, directory)["summary"]
    result = list(engine_results(directory / "engine", summary))[0]
    return configuration, sources, result, trades(directory)


async def initialize(
    owner: Owner, configuration: dict[str, Any], sources: list[dict[str, Any]]
) -> None:
    indexes = {row["id"]: i for i, row in enumerate(configuration["venues"])}
    for saved in sources:
        row = market(configuration, indexes[saved["venue"]], saved["symbol"].split("/")[0])
        row.update(observed_ms=START, rules=saved["rules"])
        await owner.call({"type": "market", "market": row})
        await import_history(owner, saved, START)
        await mark(owner, saved["id"], 100, START)
    status = await owner.call({"type": "status"})
    status = await owner.call(
        {
            "type": "reconcile",
            "source": "synthetic_account",
            "complete": True,
            "expected_sequence": status["sequence"],
            "quote_balances": status["funds"],
            "base_balances": {},
            "open_clients": [],
            "unowned_orders": [],
        }
    )
    await owner.call(
        {
            "type": "resume",
            "actor": "conformance-test",
            "reason": "finite invented account",
            "confirmed": True,
            "expected_sequence": status["sequence"],
        }
    )
    await owner.call({"type": "tick", "now_ms": START})


async def import_history(owner: Owner, saved: dict[str, Any], at: int) -> None:
    await owner.call(
        {
            "type": "import_history",
            "market": saved["id"],
            "path": saved["path"],
            "sha256": saved["sha256"],
            "begin_ms": saved["first_ms"],
            "end_ms": at,
            "observed_ms": at,
        }
    )


async def mark(owner: Owner, key: str, price: int, at: int) -> None:
    await owner.call(
        {
            "type": "book",
            "market": key,
            "bid": str(price),
            "ask": str(Decimal(price) + Decimal("0.01")),
            "observed_ms": at,
        }
    )


async def seed_fills(owner: Owner) -> None:
    commands = await owner.call({"type": "commands"})
    for buy in commands:
        if buy["side"] != "buy" or buy["price"] != "100":
            continue
        await owner.call({"type": "attempt", "id": buy["id"]})
        await owner.call(
            observation(
                buy,
                status="closed",
                filled=buy["amount"],
                trades=[fill(buy, "seed", START)],
            )
        )


@pytest.mark.parametrize("seats", [False, True])
def test_ranking_uses_same_observed_binary_history(
    library: Path, research_binary: Path, tmp_path: Path, seats: bool
) -> None:
    specifications = [
        ("gate", "A", 110, [100]),
        ("gate", "B", 109, [100]),
        ("gate", "Z", 105, [100]),
        ("okx", "C", 104, [100]),
        ("okx", "E", 104, [100]),
        ("okx", "A", 110, [100]),
        ("bingx", "D", 102, [100]),
    ]
    configuration, sources, _, recorded = prepare(
        tmp_path,
        research_binary,
        specifications,
        {"gate": "10000", "okx": "10000", "bingx": "10000"},
        top_k=3,
        seats=seats,
    )
    selected = {trade["source_id"] for trade in recorded if trade["side"] == "BUY"}
    assert selected == (
        {"gate:A/USDT", "okx:C/USDT", "bingx:D/USDT"}
        if seats
        else {"gate:A/USDT", "gate:B/USDT", "gate:Z/USDT"}
    )

    async def scenario() -> None:
        owner = Owner(library, tmp_path / "native", configuration)
        try:
            await initialize(owner, configuration, sources)
            status = await owner.call({"type": "status"})
            commands = await owner.call({"type": "commands"})
            assert {row["market"] for row in status["markets"] if row["selected"]} == selected
            assert {command["market"] for command in commands} == selected
            assert len(commands) == 18 * len(selected)
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_competing_funded_admission_matches_research_source_order(
    library: Path, research_binary: Path, tmp_path: Path
) -> None:
    configuration, sources, result, recorded = prepare(
        tmp_path,
        research_binary,
        [("gate", "A", 102, [100]), ("gate", "B", 110, [100]), ("okx", "C", 104, [100])],
        {"gate": "2500", "okx": "10000"},
        top_k=3,
    )
    admitted = {trade["source_id"] for trade in recorded if trade["side"] == "BUY"}
    assert admitted == {"gate:A/USDT", "okx:C/USDT"}
    assert result["venue_funding_v1"]["gate"]["refusals"] == 1

    async def scenario() -> None:
        owner = Owner(library, tmp_path / "native", configuration)
        try:
            await initialize(owner, configuration, sources)
            status = await owner.call({"type": "status"})
            commands = await owner.call({"type": "commands"})
            assert status["selected_count"] == 3
            assert {command["market"] for command in commands} == admitted
            assert len(commands) == 18 * len(admitted)
            await seed_fills(owner)
            status = await owner.call({"type": "status"})
            for venue in configuration["venues"]:
                key = f"{venue['id']}:{venue['account']}"
                assert Fraction(status["funds"][key]) == Fraction(
                    result["venue_funding_v1"][venue["id"]]["minimum_free"]
                )
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_waiting_grid_admits_only_after_confirmed_local_release(
    library: Path, research_binary: Path, tmp_path: Path
) -> None:
    configuration, sources, result, recorded = prepare(
        tmp_path,
        research_binary,
        [
            ("gate", "A", 110, [100, 107, 107]),
            ("gate", "B", 109, [100, 100, 100]),
            ("gate", "D", 109, [100, 100, 100]),
            ("okx", "C", 102, [100, 100, 100]),
        ],
        {"gate": "2500", "okx": "10000"},
        top_k=3,
        offsets=[0, 59, 60],
        targets=(None, None),
    )
    research_buys = [(row["source_id"], row["timestamp_ms"]) for row in recorded]
    assert research_buys == [
        ("gate:A/USDT", START),
        ("okx:C/USDT", START),
        ("gate:B/USDT", START + HOUR),
    ]
    assert all(row["side"] == "BUY" for row in recorded)

    async def scenario() -> None:
        owner = Owner(library, tmp_path / "native", configuration)
        try:
            await initialize(owner, configuration, sources)
            buys = await owner.call({"type": "commands"})
            assert {row["market"] for row in buys} == {"gate:A/USDT", "okx:C/USDT"}
            for buy in buys:
                await owner.call({"type": "attempt", "id": buy["id"]})
                await owner.call(observation(buy))
            for buy in buys:
                if buy["price"] == "100":
                    await owner.call(
                        observation(
                            buy,
                            status="closed",
                            filled=buy["amount"],
                            trades=[fill(buy, "seed", START)],
                        )
                    )
            for saved in sources:
                await import_history(owner, saved, START + HOUR)
                await mark(
                    owner,
                    saved["id"],
                    107 if saved["id"] == "gate:A/USDT" else 100,
                    START + HOUR,
                )
            await owner.call({"type": "tick", "now_ms": START + HOUR})
            commands = await owner.call({"type": "commands"})
            assert not any(row["side"] == "buy" and row["kind"] == "PlaceLimit" for row in commands)
            cancels = [row for row in commands if row["kind"] == "Cancel"]
            assert len(cancels) == 17
            assert all(row["market"] == "gate:A/USDT" for row in cancels)
            for cancel in cancels:
                await owner.call({"type": "attempt", "id": cancel["id"]})
                await owner.call(observation(cancel, status="canceled"))
            await owner.call({"type": "tick", "now_ms": START + HOUR})
            commands = await owner.call({"type": "commands"})
            admitted = [row for row in commands if row["side"] == "buy"]
            assert len(admitted) == 18 and {row["market"] for row in admitted} == {"gate:B/USDT"}
            first = next(row for row in admitted if row["price"] == "100")
            await owner.call({"type": "attempt", "id": first["id"]})
            await owner.call(
                observation(
                    first,
                    status="closed",
                    filled=first["amount"],
                    trades=[fill(first, "seed", START + HOUR)],
                )
            )
            status = await owner.call({"type": "status"})
            assert {row["market"] for row in status["markets"] if row["owned"] == "1"} == {
                "gate:A/USDT",
                "gate:B/USDT",
                "okx:C/USDT",
            }
            for venue in configuration["venues"]:
                key = f"{venue['id']}:{venue['account']}"
                assert Fraction(status["funds"][key]) == Fraction(
                    result["venue_funding_v1"][venue["id"]]["minimum_free"]
                )
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("gate_price", "okx_price", "expected"),
    [(102, 102, set()), (106, 98, {"gate"}), (104, 104, {"*"})],
)
def test_venue_and_global_tp_trigger_matches_research(
    library: Path,
    research_binary: Path,
    tmp_path: Path,
    gate_price: int,
    okx_price: int,
    expected: set[str],
) -> None:
    configuration, sources, result, _ = prepare(
        tmp_path,
        research_binary,
        [("gate", "A", 102, [100, gate_price]), ("okx", "B", 102, [100, okx_price])],
        {"gate": "10000", "okx": "10000"},
        top_k=2,
    )
    episodes = result["aggregate_cycles"]["tp_exit_episodes_v1"]
    research_scopes = {"*" if row["scope"] == "total" else row["scope"] for row in episodes}
    assert research_scopes == expected

    async def scenario() -> None:
        owner = Owner(library, tmp_path / "native", configuration)
        try:
            await initialize(owner, configuration, sources)
            await seed_fills(owner)
            await mark(owner, "gate:A/USDT", gate_price, START + MINUTE)
            await mark(owner, "okx:B/USDT", okx_price, START + MINUTE)
            status = await owner.call({"type": "tick", "now_ms": START + MINUTE})
            assert {scope for scope, cycle in status["cycles"].items() if cycle["signals"]} == (
                research_scopes
            )
            assert {row["market"] for row in status["markets"] if row["selected"]} == {
                row["source_id"] for row in result["portfolio_selection"]["end_selected"]
            }
            for scope in research_scopes:
                assert status["cycles"][scope]["signals"] == 1
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_pending_exit_members_remain_in_hourly_ranking(
    library: Path, research_binary: Path, tmp_path: Path
) -> None:
    configuration, sources, result, _ = prepare(
        tmp_path,
        research_binary,
        [("gate", "A", 102, [100, 104, 103]), ("okx", "B", 102, [100, 104, 103])],
        {"gate": "10000", "okx": "10000"},
        top_k=2,
        offsets=[0, 1, 60],
    )
    selected = {row["source_id"] for row in result["portfolio_selection"]["end_selected"]}
    assert selected == {"gate:A/USDT", "okx:B/USDT"}
    assert result["portfolio_selection"]["updates"] == 2
    assert result["aggregate_cycles"]["global"]["completed_count"] == 0

    async def scenario() -> None:
        owner = Owner(library, tmp_path / "native", configuration)
        try:
            await initialize(owner, configuration, sources)
            await seed_fills(owner)
            for saved in sources:
                await mark(owner, saved["id"], 104, START + MINUTE)
            await owner.call({"type": "tick", "now_ms": START + MINUTE})
            for saved in sources:
                await import_history(owner, saved, START + HOUR)
                await mark(owner, saved["id"], 103, START + HOUR)
            status = await owner.call({"type": "tick", "now_ms": START + HOUR})
            assert {row["market"] for row in status["markets"] if row["selected"]} == selected
            assert all(row["global_exit"] and row["owned"] == "1" for row in status["markets"])
            assert status["cycles"]["*"]["signals"] == 1
            assert status["cycles"]["*"]["completed"] == 0
            assert all(row["side"] == "sell" for row in await owner.call({"type": "commands"}))
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_global_takeover_keeps_pending_venue_position_in_target(
    library: Path, research_binary: Path, tmp_path: Path
) -> None:
    configuration, sources, result, recorded = prepare(
        tmp_path,
        research_binary,
        [("gate", "A", 102, [100, 106, 105]), ("okx", "B", 102, [100, 98, 107])],
        {"gate": "10000", "okx": "10000"},
        top_k=2,
    )
    episodes = result["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert [(row["scope"], row["original"], row["start_ms"]) for row in episodes] == [
        ("gate", 1, START + MINUTE),
        ("total", 2, START + 2 * MINUTE),
    ]
    assert all(row["side"] == "BUY" for row in recorded)

    async def scenario() -> None:
        owner = Owner(library, tmp_path / "native", configuration)
        try:
            await initialize(owner, configuration, sources)
            await seed_fills(owner)
            for minute, (gate_price, okx_price) in enumerate([(106, 98), (105, 107)], 1):
                await mark(owner, "gate:A/USDT", gate_price, START + minute * MINUTE)
                await mark(owner, "okx:B/USDT", okx_price, START + minute * MINUTE)
                status = await owner.call({"type": "tick", "now_ms": START + minute * MINUTE})
                assert status["cycles"]["gate"]["signals"] == 1
                assert status["cycles"]["*"]["signals"] == minute - 1
            assert status["cycles"]["gate"]["completed"] == 0
            assert status["cycles"]["gate"]["superseded"] == 1
            assert status["cycles"]["*"]["completed"] == 0
            assert all(row["global_exit"] and not row["venue_exit"] for row in status["markets"])
            commands = await owner.call({"type": "commands"})
            assert {(row["market"], row["side"], row["price"]) for row in commands} == {
                ("gate:A/USDT", "sell", "105"),
                ("okx:B/USDT", "sell", "107"),
            }
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("restart", [False, True])
def test_completed_global_members_reenter_with_research_fresh_seed(
    library: Path, research_binary: Path, tmp_path: Path, restart: bool
) -> None:
    configuration, sources, result, recorded = prepare(
        tmp_path,
        research_binary,
        [("gate", "A", 102, [100, 104, 105]), ("okx", "B", 102, [100, 104, 105])],
        {"gate": "10000", "okx": "10000"},
        top_k=2,
    )
    assert result["aggregate_cycles"]["global"]["completed_count"] == 1
    resumed = [
        row for row in recorded if row["side"] == "BUY" and row["timestamp_ms"] > START + 2 * MINUTE
    ]
    assert {(row["source_id"], Fraction(row["price"])) for row in resumed} == {
        ("gate:A/USDT", Fraction(105)),
        ("okx:B/USDT", Fraction(105)),
    }

    async def scenario() -> None:
        owner = Owner(library, tmp_path / "native", configuration)
        try:
            await initialize(owner, configuration, sources)
            await seed_fills(owner)
            for saved in sources:
                await mark(owner, saved["id"], 104, START + MINUTE)
            await owner.call({"type": "tick", "now_ms": START + MINUTE})
            sells = await owner.call({"type": "commands"})
            assert len(sells) == 2 and all(row["side"] == "sell" for row in sells)
            for sell in sells:
                await owner.call({"type": "attempt", "id": sell["id"]})
                await owner.call(observation(sell))
            for saved in sources:
                await mark(owner, saved["id"], 105, START + 2 * MINUTE)
            await owner.call({"type": "tick", "now_ms": START + 2 * MINUTE})
            for cancel in await owner.call({"type": "commands"}):
                assert cancel["kind"] == "Cancel"
                await owner.call({"type": "attempt", "id": cancel["id"]})
            for sell in sells:
                await owner.call(
                    observation(
                        sell,
                        status="closed",
                        filled=sell["amount"],
                        trades=[fill(sell, "scope-fill", START + 2 * MINUTE)],
                    )
                )
            assert await owner.call({"type": "commands"}) == []
            if restart:
                before = await owner.call({"type": "status"})
                await owner.close()
                owner = Owner(library, tmp_path / "native", configuration)
                restored = await owner.call({"type": "status"})
                assert restored["recovery_hold"] is True
                assert restored["funds"] == before["funds"]
                assert restored["markets"] == before["markets"]
                assert restored["cycles"] == before["cycles"]
                await owner.call(
                    {
                        "type": "reconcile",
                        "source": "synthetic_account",
                        "complete": True,
                        "expected_sequence": restored["sequence"],
                        "quote_balances": restored["funds"],
                        "base_balances": {},
                        "open_clients": [],
                        "unowned_orders": [],
                    }
                )
            next_observation = START + 2 * MINUTE + 1000
            for saved in sources:
                await mark(owner, saved["id"], 105, next_observation)
            status = await owner.call({"type": "tick", "now_ms": next_observation})
            assert status["cycles"]["*"]["completed"] == 1
            commands = await owner.call({"type": "commands"})
            assert len(commands) == 36 and all(row["side"] == "buy" for row in commands)
            assert {
                (row["market"], Fraction(row["price"])) for row in commands if row["price"] == "105"
            } == {(row["source_id"], Fraction(row["price"])) for row in resumed}
            for buy in commands:
                if buy["price"] != "105":
                    continue
                await owner.call({"type": "attempt", "id": buy["id"]})
                await owner.call(
                    observation(
                        buy,
                        status="closed",
                        filled=buy["amount"],
                        trades=[fill(buy, "next-seed", next_observation)],
                    )
                )
            status = await owner.call({"type": "status"})
            assert status["cycles"]["*"]["signals"] == 1
            assert Fraction(status["cycles"]["*"]["peak"]) == Fraction(
                result["aggregate_cycles"]["global"]["peak_spent"]
            )
            assert sum(Fraction(row["realized"]) for row in status["markets"]) == Fraction(
                result["balances"]["total"]["rp_total"]
            )
            for balance in result["balances"]["venues"]:
                venue = next(
                    row for row in configuration["venues"] if row["id"] == balance["venue"]
                )
                available = Fraction(status["funds"][f"{venue['id']}:{venue['account']}"])
                # Research quote_free excludes future BUY fees; native reserves
                # those fees with the principal. Compare the same spendable cash.
                assert (
                    available
                    == Fraction(balance["quote_free"]) - Fraction(balance["quote_used"]) / 500
                )
        finally:
            await owner.close()

    asyncio.run(scenario())
