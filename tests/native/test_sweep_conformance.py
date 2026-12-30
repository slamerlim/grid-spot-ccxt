"""Matched P12 order economics, not execution timing or coordinator equivalence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import struct
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.native.owner import Owner
from scripts import research_sweep as runner
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start
from tests.research.test_research_sweep_gap_policy import source
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import (
    feature_file,
    plan_for,
)
from tests.research.test_sweep_portfolio_selection import (
    observation as feature_observation,
)


@pytest.mark.parametrize("last_price", [40, 110])
@pytest.mark.parametrize("significant", [False, True])
def test_native_orders_match_actual_research_fills(
    library: Path, tmp_path: Path, last_price: int, significant: bool
) -> None:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the current research executable")
    binary = Path(value).resolve()
    assert binary.is_file()
    configuration = config(tmp_path)
    configuration["venues"][0]["id"] = "okx"
    row = market(configuration)
    if significant:
        del row["rules"]["price_tick"]
        row["rules"].update(price_mode="significant", price_digits=3, max_price_decimals=8)
    archived = source(tmp_path / "prices", row["venue"], row["base"], [100, last_price])
    archived["rules"] = row["rules"]

    # One eligible candidate makes ranking immaterial here. Feature observations
    # are invented prior history, as in the existing research selection fixtures.
    path = tmp_path / "features.bin"
    descriptor = feature_file(path, [archived], {archived["id"]: [feature_observation(0.2)]})
    raw = path.read_bytes()
    header = list(struct.unpack("<8sIIQII", raw[:32]))
    metadata = json.loads(raw[32 : 32 + header[1]])
    metadata.update(
        schema="grid-portfolio-selection-cache-v2",
        observed_bars_v1=True,
        bar_minutes=60,
        feature_contract={
            "bar_minutes": 60,
            "observations": "closed_nonempty_UTC_bars_last_observed_minute_close",
            "topology_days": 30,
            "topology_window": "completed_valid_candle_in_(decision-30d,decision]",
            "sigma": (
                "two_or_more_observed_log_returns_with_both_ends_in_7d_scaled_by_sqrt_elapsed_bars"
            ),
            "trend": "abs_sum_raw_log_returns_over_sum_absolute_raw_log_returns_7d",
            "drawdown": "observed_closes_in_(decision-30d,decision]",
            "anchor": "last_observed_close_for_ranking_only",
        },
    )
    encoded = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode()
    records = raw[32 + header[1] :]
    header[1] = len(encoded)
    payload = struct.pack("<8sIIQII", *header) + encoded + records
    path.write_bytes(payload)
    descriptor["sha256"] = hashlib.sha256(payload).hexdigest()
    directory = tmp_path / "research"
    plan = plan_for([archived], directory, descriptor)
    profile = configuration["profile"]
    plan.update(profile["strategy_plan_options"])
    research_row = dict(profile["configuration"], venue_funding_v1={row["venue"]: "10000"})
    plan.update(
        configurations=[research_row],
        balance_statistics="daily",
        buy_age_tp_study_v1=True,
        single_daily_v1=True,
        result_output="framed_msgpack_v1",
        intraminute_order_v1="OHLC",
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
    )
    runner.engine_run(binary, plan, directory)
    recorded = trades(directory)

    async def native_orders() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        owner = Owner(library, tmp_path / "native", configuration)
        try:
            await seed(owner, row)
            await start(owner)
            buys = sorted(await owner.call({"type": "commands"}), key=lambda row: int(row["id"]))
            first = buys[0]
            await owner.call({"type": "attempt", "id": first["id"]})
            await owner.call(
                observation(
                    first,
                    status="closed",
                    filled=first["amount"],
                    trades=[fill(first, "seed", NOW - 100)],
                )
            )
            sell = next(
                command
                for command in await owner.call({"type": "commands"})
                if command["side"] == "sell"
            )
            return buys, sell
        finally:
            await owner.close()

    buys, sell = asyncio.run(native_orders())
    if last_price == 40:
        research_buys = [trade for trade in recorded if trade["side"] == "BUY"]
        assert len(research_buys) == len(buys) == 18
        assert [
            (Fraction(trade["price"]), Fraction(trade["quantity"])) for trade in research_buys
        ] == [(Fraction(command["price"]), Fraction(command["amount"])) for command in buys]
        assert all(
            Fraction(trade["fee"]) == Fraction(trade["cost"]) / 500 for trade in research_buys
        )
    else:
        research_sell = next(trade for trade in recorded if trade["side"] == "SELL")
        assert Fraction(research_sell["price"]) == Fraction(sell["price"]) == 108
        assert Fraction(research_sell["quantity"]) == Fraction(sell["amount"]) == 1
        assert Fraction(research_sell["fee"]) == Fraction(research_sell["cost"]) / 500
