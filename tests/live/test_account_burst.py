"""Multiple WS notifications share a wallet read and retain the full audit clock."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.spot import CCXTSpotTransport
from tests.live.test_seven_account_sync import image, native_id
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW


@pytest.mark.usefixtures("empty_conditional_inventory")
@pytest.mark.parametrize("venue", ["htx", "kucoin"])
@pytest.mark.parametrize("overlap", [False, True])
def test_two_markets_replay_and_unscoped_recovery(
    venue: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overlap: bool
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, (venue,))
        cfg["venues"][0]["allocated_usdt"] = "1000000"
        s = await service(tmp_path, cfg)
        a = s.accounts[venue]
        try:
            for i in range(8):
                await s.feed(facts(cfg, 0, f"TEST{i}"))
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 144
            roster = {o["symbol"]: native_id(venue, o["symbol"]) for o in a.orders.values()}
            baseline = await image(a, roster)
            selected = sorted(roster)[:2]
            for cid, o in a.orders.items():
                if o["symbol"] in selected and o["price"] == "100":
                    a.match(cid, NOW - 1)
            assert len(a.trades) == 2
            scoped: list[Any]
            if venue == "htx":
                singles = [await image(a, {sym: roster[sym]}) for sym in selected]
                assert all(len(r) == 7 for r in singles)
                scoped = [singles[0][0]]
                for idx in (1, 3, 5):
                    for replies in singles:
                        scoped.extend(replies[idx : idx + 2])
            else:
                scoped = await image(a, {sym: roster[sym] for sym in selected})
            full = await image(a, roster)
            stale = baseline[:1] if overlap else []
            t = CCXTSpotTransport(
                venue, a.account, mock_responses=baseline + stale + scoped * 2 + full
            )
            sync = await s.watch_account(t, roster)
            assert not (await s.step())["recovery_hold"]
            baseline_at = sync.status()["full_ms"]
            if overlap:
                original = t.balances

                async def raced(**kwargs: Any) -> dict[str, Any]:
                    wallet = await original(**kwargs)
                    monkeypatch.setattr(t, "balances", original)
                    sync.stream.inject("trades", [a.trades[1]])
                    return wallet

                monkeypatch.setattr(t, "balances", raced)
            for attempt in range(2):
                during_read = overlap and not attempt
                if not during_read:
                    sync.stream.inject("trades", list(reversed(a.trades)))
                sync.stream.inject("orders", [a.trades[0]])
                result = await s.step()
                assert not result["recovery_hold"] and result["working_orders"] == 142
                assert sum(row["owned"] == "1" for row in result["markets"]) == 2
                assert sync.status()["last_read"] == "symbols"
                assert sync.status()["full_ms"] == baseline_at
                assert sync.status()["requests"] == 13 + during_read
            sync.stream.inject("orders", a.trades)
            sync.stream.inject("balance", {"total": {"USDT": "1"}})
            state = await s.step()
            assert not state["recovery_hold"] and state["working_orders"] == 142
            assert sync.status()["last_read"] == "full" and not t._replies
            assert state["funds"] == result["funds"]
        finally:
            await s.close()

    asyncio.run(run())
