"""Order history expires before execution history. Only proven final orders can age out."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.spot import AccountRead, CCXTSpotTransport
from grid.live.owner import Owner
from grid.live.store import Store, restore
from grid.live.supervisor import PaperSupervisor
from tests.live.test_bingx_bitfinex_account import BFX, image
from tests.live.test_spot_snapshot import BTC
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW

ROSTER = {BTC: BFX}
HORIZON = 14 * 86_400_000


async def settle(root: Path, cfg: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    s = await service(root, cfg)
    try:
        await s.feed(facts(cfg, 0, "BTC"))
        await s.control("resume", "test", "mock", confirmed=True)
        assert (await s.step())["working_orders"] == 18
        a = s.accounts["bitfinex"]
        cid = next(k for k, o in a.orders.items() if o["price"] == "100")
        a.match(cid, NOW - 1)
        full = await image(a, ROSTER)
        assert [len(rows) for rows in full[1:]] == [17, 1, 0, 1, 0]
        t = CCXTSpotTransport("bitfinex", a.account, mock_responses=full)
        await s.watch_account(t, ROSTER)
        state = await s.step()
        assert not state["recovery_hold"] and state["markets"][0]["owned"] == "1"
        assert not t._replies and state["working_orders"] == 17
        # Inside the two-week window and at its boundary the exact order
        # must still be requested. Planning ahead cannot advance the owner.
        query = dict(type="bind_fixtures", venues=["bitfinex"], lookup_orders=True)
        for offset in (0, HORIZON, HORIZON + 1):
            plan = await s.owner.call(dict(query, lookup_ms=NOW + offset))
            assert plan["now_ms"] == NOW
            assert len(plan["lookup_orders"]["bitfinex"]) == (17 if offset > HORIZON else 18)
            old = plan.get("archived_orders", {}).get("bitfinex", {})
            assert old == ({a.orders[cid]["id"]: BTC} if offset > HORIZON else {})
        await s.backup()
        assert s.backup_path and restore(s.backup_path, root / "copy")["backup_verified"]
        del full[2]  # regular history is now empty, trades still include the BUY
        return full, state
    finally:
        await s.close()


async def reopen(
    root: Path, cfg: dict[str, Any], directory: str, pages: list[Any], age: int
) -> dict[str, Any]:
    owner = Owner(root / directory, cfg)
    s = PaperSupervisor(owner, root / "work", clock=lambda: NOW + age)
    try:
        t = CCXTSpotTransport("bitfinex", s.accounts["bitfinex"].account, mock_responses=pages)
        await s.watch_account(t, ROSTER)
        state = await s.start()
        assert not state["running"]
        if not state["recovery_hold"]:
            assert not t._replies
        return state
    finally:
        await s.close()


def test_expired_order_restart_and_restore_still_prove_every_fill(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("bitfinex",))
        history, state = await settle(tmp_path, cfg)
        for folder in ("state", "copy"):
            current = await reopen(tmp_path, cfg, folder, history, HORIZON + 1)
            assert not current["recovery_hold"], current["hold_reason"]
            assert current["funds"] == state["funds"]
            assert current["markets"][0]["owned"] == "1"
            assert current["working_orders"] == current["confirmed_open_orders"] == 17
            records: list[dict[str, Any]] = []
            with Store(tmp_path / folder) as journal:
                journal.replay(records.append)
            assert (
                sum(
                    len(r.get("fill_receipts", {})) + (r["input"]["type"] == "fill")
                    for r in records
                )
                == 1
            )

    asyncio.run(run())


def test_expiry_cannot_bypass_ownership_or_receipts(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("bitfinex",))
        history, state = await settle(tmp_path, cfg)
        # Each read uses its own stream and the same durable order and fill.
        for fault in (
            "young",
            "missing",
            "unknown",
            "changed",
            "duplicate",
            "open",
            "limit",
            "cid",
            "fee",
            "time",
        ):
            pages = deepcopy(history)
            age = HORIZON + 1
            if fault == "young":
                age = HORIZON
            elif fault == "missing":
                del pages[3]
            elif fault == "open":
                pages[1].pop()
            elif fault == "duplicate":
                pages[3].append(pages[3][0])
            else:
                index, value = dict(
                    unknown=(3, 777777),
                    changed=(0, 77777),
                    limit=(7, "101"),
                    cid=(11, 123456),
                    fee=(9, "-0.01"),
                    time=(2, NOW - 2),
                )[fault]
                pages[3][0][index] = value
            held = await reopen(tmp_path, cfg, "state", pages, age)
            assert held["recovery_hold"] and held["funds"] == state["funds"], fault
            assert held["markets"][0]["owned"] == "1" and not held["reconciled_venues"]
        assert not (await reopen(tmp_path, cfg, "state", history, HORIZON + 1))["recovery_hold"]

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["bitfinex", "okx"])
def test_archived_ids_require_a_disjoint_native_bitfinex_scope(venue: str) -> None:
    async def run() -> None:
        t = CCXTSpotTransport(venue, "invented", mock_responses=[])
        try:
            for old in ({"123": BTC}, {"0": BTC}, {"456": "ETH/USDT"}):
                with pytest.raises(ValueError):
                    AccountRead(
                        t,
                        ROSTER,
                        revision=lambda: 1,
                        native_scope="account",
                        known_orders={"123": BTC},
                        archived_orders=old,
                    )
        finally:
            await t.close()

    asyncio.run(run())
