"""Python owner against actual C++ research, with matched execution assumptions.

Reuse the retained observations and financial assertions, changing only the
owner constructor. C++ still computes history features and executes each sweep;
neither its outputs nor the research process are mocked. These finite fixtures
do not claim equivalent real-world execution timing or venue acceptance.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import Owner
from tests.native import test_portfolio_conformance as portfolio
from tests.native import test_sweep_conformance as orders

NO_NATIVE_LIBRARY = Path("/no-native-library-required-by-python-owner")


def python_owner(library: Path, directory: Path, configuration: dict[str, Any]) -> Owner:
    """Retain the fixture signature while running only the Python live owner."""
    assert library == NO_NATIVE_LIBRARY
    return Owner(directory, configuration)


@pytest.fixture(autouse=True)
def python_execution_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(portfolio, "Owner", python_owner)
    monkeypatch.setattr(orders, "Owner", python_owner)


@pytest.fixture
def research_binary() -> Path:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if value is None:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the actual C++ research executable")
    binary = Path(value).resolve()
    assert binary.is_file()
    return binary


@pytest.mark.parametrize("last_price", [40, 110])
@pytest.mark.parametrize("significant", [False, True])
def test_python_orders_match_actual_cpp_research(
    research_binary: Path, tmp_path: Path, last_price: int, significant: bool
) -> None:
    assert research_binary.is_file()
    orders.test_native_orders_match_actual_research_fills(
        NO_NATIVE_LIBRARY, tmp_path, last_price, significant
    )


@pytest.mark.parametrize("seats", [False, True])
def test_python_ranking_matches_cpp_observed_binary_history(
    research_binary: Path, tmp_path: Path, seats: bool
) -> None:
    portfolio.test_ranking_uses_same_observed_binary_history(
        NO_NATIVE_LIBRARY, research_binary, tmp_path, seats
    )


def test_python_funded_admission_matches_cpp_source_order(
    research_binary: Path, tmp_path: Path
) -> None:
    portfolio.test_competing_funded_admission_matches_research_source_order(
        NO_NATIVE_LIBRARY, research_binary, tmp_path
    )


def test_python_waiting_grid_matches_cpp_after_confirmed_local_release(
    research_binary: Path, tmp_path: Path
) -> None:
    portfolio.test_waiting_grid_admits_only_after_confirmed_local_release(
        NO_NATIVE_LIBRARY, research_binary, tmp_path
    )


@pytest.mark.parametrize(
    ("gate_price", "okx_price", "expected"),
    [(102, 102, set()), (106, 98, {"gate"}), (104, 104, {"*"})],
)
def test_python_scope_tp_matches_cpp(
    research_binary: Path,
    tmp_path: Path,
    gate_price: int,
    okx_price: int,
    expected: set[str],
) -> None:
    portfolio.test_venue_and_global_tp_trigger_matches_research(
        NO_NATIVE_LIBRARY, research_binary, tmp_path, gate_price, okx_price, expected
    )


def test_python_pending_exit_selection_matches_cpp(research_binary: Path, tmp_path: Path) -> None:
    portfolio.test_pending_exit_members_remain_in_hourly_ranking(
        NO_NATIVE_LIBRARY, research_binary, tmp_path
    )


def test_python_global_takeover_matches_cpp(research_binary: Path, tmp_path: Path) -> None:
    portfolio.test_global_takeover_keeps_pending_venue_position_in_target(
        NO_NATIVE_LIBRARY, research_binary, tmp_path
    )


@pytest.mark.parametrize("restart", [False, True])
def test_python_completed_scope_reseed_matches_cpp(
    research_binary: Path, tmp_path: Path, restart: bool
) -> None:
    portfolio.test_completed_global_members_reenter_with_research_fresh_seed(
        NO_NATIVE_LIBRARY, research_binary, tmp_path, restart
    )
