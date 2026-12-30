"""Current-source admission boundaries, selected receipt, and isolated fee funds."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.config import ConfigurationError, number, validate_configuration
from grid.live.owner import Owner
from tests.native.test_portfolio_conformance import initialize, prepare
from tests.research.test_research_sweep_gap_policy import run_failure

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def binary() -> Path:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to a frozen current C++ research executable")
    executable = Path(value).resolve()
    assert executable.is_file()
    return executable


@pytest.mark.parametrize("value", ["٥", "٥.٠", "５", "5e٠", "٥e+0", "١/٢", "1/٢", "١٢٣"])
def test_exact_numeric_inputs_require_ascii_digits(value: str) -> None:
    with pytest.raises(ConfigurationError, match="ASCII"):
        number(value)


@pytest.mark.parametrize("value", ["+5", "5.", ".5", "5E+0", "5e-0", "-1/3"])
def test_ascii_exact_numeric_forms_remain_admitted(value: str) -> None:
    assert number(value) == Fraction(value)


@pytest.mark.parametrize("value", ["٥", "٥.٠", "５", "5e٠"])
def test_unicode_strategy_numbers_are_rejected_by_both_engines(
    tmp_path: Path, binary: Path, value: str
) -> None:
    configuration, _, _, _ = prepare(
        tmp_path, binary, [("okx", "A", 110, [100])], {"okx": "10000"}, top_k=1
    )
    plan = json.loads((tmp_path / "research/plan.json").read_bytes())
    plan["configurations"][0]["step_pct"] = value
    directory = tmp_path / "invalid"
    plan["output_dir"] = str(directory / "engine")
    assert "invalid decimal" in run_failure(binary, plan, directory)
    configuration["profile"]["configuration"]["step_pct"] = value
    with pytest.raises(ConfigurationError, match="ASCII"):
        validate_configuration(configuration)


def test_saved_p12_receipt_binds_exact_original_result_and_options() -> None:
    receipt = json.loads((ROOT / "research/live_profile_p12.json").read_bytes())
    assert receipt["selected_result_uid"] == "a9ec5f1be419a1daa8d8828edcba6255"
    provenance = receipt["provenance"]
    paths = {name: Path(provenance[name]) for name in ("source_plan", "source_result_index")}
    if not all(path.is_file() for path in paths.values()):
        pytest.skip("retained P12 source plan and result index are unavailable")
    decoded = {}
    for name, path in paths.items():
        assert path.stat().st_size <= 32 * 1024 * 1024
        raw = path.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == provenance[name + "_sha256"]
        decoded[name] = json.loads(raw)
    rows = [
        row
        for row in decoded["source_result_index"]
        if row["uid"] == receipt["selected_result_uid"]
    ]
    assert len(rows) == 1
    selected = rows[0]
    assert (selected["cid"], selected["mode"], selected["months"], selected["price_order"]) == (
        "full-P12",
        "B1",
        24,
        "ohlc",
    )
    configurations = [
        row for row in decoded["source_plan"]["configurations"] if row["id"] == selected["cid"]
    ]
    assert configurations == [receipt["configuration"]]
    assert all(
        decoded["source_plan"][key] == value
        for key, value in receipt["strategy_plan_options"].items()
    )


@pytest.mark.parametrize("settlements", [1, 64])
def test_fee_reserve_boundary_keeps_every_venue_independently_funded(
    tmp_path: Path, binary: Path, settlements: int
) -> None:
    # The real research wallet uses one exact 0.2% settlement. The live default
    # conservatively budgets 64 roundings; this difference must withhold an
    # entire grid, even when another separately owned venue has spare funds.
    exact_grid_with_one_fee = "2085.99366"
    configuration, sources, result, recorded = prepare(
        tmp_path,
        binary,
        [("gate", "A", 110, [100]), ("okx", "B", 109, [100])],
        {"gate": exact_grid_with_one_fee, "okx": "10000"},
        top_k=2,
    )
    assert {row["source_id"] for row in recorded if row["side"] == "BUY"} == {
        "gate:A/USDT",
        "okx:B/USDT",
    }
    assert Fraction(result["venue_funding_v1"]["gate"]["minimum_free"]) == 0
    configuration["paper_buy_fee"]["max_settlements"] = settlements

    async def run() -> None:
        owner = Owner(tmp_path / "python", configuration)
        try:
            await initialize(cast(Any, owner), configuration, sources)
            status = await owner.call({"type": "status"})
            commands = await owner.call({"type": "commands"})
            expected = {"okx:B/USDT"} | ({"gate:A/USDT"} if settlements == 1 else set())
            assert status["selected_count"] == 2
            assert {command["market"] for command in commands} == expected
            assert len(commands) == 18 * len(expected)
            venue = configuration["venues"][0]
            assert venue["id"] == "gate"
            available = Fraction(status["funds"][f"gate:{venue['account']}"])
            if settlements == 1:
                assert available == 0
            else:
                assert available == Fraction(exact_grid_with_one_fee)
                waiting = next(row for row in status["markets"] if row["market"] == "gate:A/USDT")
                assert waiting["waiting"] == "waiting for complete grid funding and fees"
                assert owner._runtime.allocations[waiting["market"]].state["orders"] == []
        finally:
            await owner.close()

    asyncio.run(run())
