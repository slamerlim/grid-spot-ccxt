"""Only a successful reconciliation immediately before a tick may omit status."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.live.store import publish, read_snapshot
from tests.live.test_supervision import launch, service, settings
from tests.native.test_runtime import NOW


def test_step_reuses_tick_status_but_keeps_hold_and_emergency_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            account = await launch(s)
            call = s.owner.call
            responses: list[tuple[str, bool]] = []

            async def trace(request: dict[str, Any]) -> Any:
                result = await call(request)
                if request["type"] in ("account_sync", "status", "tick"):
                    responses.append((request["type"], "markets" in result))
                return result

            monkeypatch.setattr(s.owner, "call", trace)
            standalone = await s.gateway.synchronize(service_emergency=True)
            assert standalone["working_orders"] == 18
            assert responses == [("account_sync", True)]
            responses.clear()
            account.dirty.set()
            status = await s.step()
            assert responses == [("account_sync", False), ("tick", True)]
            assert status == await call({"type": "status"})
            assert not account.dirty.is_set()

            responses.clear()
            account.disconnect()
            held = await s.step()
            assert responses[0] == ("account_sync", True)
            assert held["recovery_hold"] and held["working_orders"] == 18
            account.reconnect()
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            responses.clear()
            halted = await s.step()
            assert responses[0] == ("account_sync", True)
            assert halted["emergency"] and halted["working_orders"] == 0
            assert account.calls["cancel"] == 18
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["shutdown", "pause"])
def test_control_during_read_restores_full_status_before_stop_or_deferred_feed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            account = await launch(s)
            snapshot, feed = account.snapshot, s.feed
            account.match(next(iter(account.orders)), NOW - 1)
            events = [] if action == "shutdown" else [dict(type="reconnect", venue="demo")]

            async def interrupted() -> dict[str, Any]:
                result = await snapshot()
                if not s.last_input:
                    publish(
                        s.workspace,
                        "input.bin",
                        dict(
                            session=s.session,
                            sequence=1,
                            events=events,
                            control=dict(action=action, actor="test", reason="interrupt"),
                        ),
                    )
                return result

            async def deferred(rows: list[dict[str, Any]]) -> None:
                assert rows == events
                assert s.status == await s.owner.call({"type": "status"})
                assert s.status["markets"][0]["owned"] == "1"
                await feed(rows)

            monkeypatch.setattr(account, "snapshot", interrupted)
            monkeypatch.setattr(s, "feed", deferred)
            result = await s.step()
            assert s.last_input == 1 and not s._deferred_events and not result["running"]
            assert s.stop.is_set() == (action == "shutdown")
            assert result == await s.owner.call({"type": "status"})
            assert not account.dirty.is_set()
            monitor = read_snapshot(s.workspace, "monitor.bin")
            assert monitor["status"]["markets"][0]["owned"] == "1"
            assert monitor["status"]["sequence"] == result["sequence"]
        finally:
            await s.close()

    asyncio.run(run())
