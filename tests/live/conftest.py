from __future__ import annotations

from pathlib import Path

import pytest
import pytest_socket


@pytest.fixture(autouse=True)
def local_async_sockets() -> None:
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)


@pytest.fixture(autouse=True)
def isolated_public_routes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from grid.exchange import public_routes

    monkeypatch.setattr(public_routes, "SYSTEM_POOL", tmp_path / "no-host-proxies")


@pytest.fixture
def empty_htx_conditional_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.live.test_private_spot import provide_htx_conditional_inventory

    provide_htx_conditional_inventory(monkeypatch)


@pytest.fixture
def empty_conditional_inventory(
    monkeypatch: pytest.MonkeyPatch, empty_htx_conditional_inventory: None
) -> None:
    """Supply separate invented conditional inventories to account scenarios."""
    from tests.live.test_private_spot import (
        provide_bingx_oco_inventory,
        provide_gate_price_inventory,
        provide_kucoin_conditional_inventory,
        provide_okx_algo_inventory,
    )

    provide_okx_algo_inventory(monkeypatch)
    provide_bingx_oco_inventory(monkeypatch)
    provide_gate_price_inventory(monkeypatch)
    provide_kucoin_conditional_inventory(monkeypatch)
