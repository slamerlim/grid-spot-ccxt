"""Bitfinex terminal IDs grouped only after exhaustive active and history reads."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.domain.numbers import DomainError
from grid.exchange.order_audit import (
    BITFINEX_TERMINAL_BATCH,
    PaperBuilder,
    Recorder,
    TransportReached,
)
from grid.exchange.spot import AccountRead, CCXTSpotTransport
from grid.live.store import restore
from tests.live.test_account_sync import venue_replies
from tests.live.test_bingx_bitfinex_account import BFX, AccountWire
from tests.live.test_bingx_bitfinex_account import image as bitfinex_image
from tests.live.test_private_spot import bitfinex_notification, exact_command
from tests.live.test_spot_snapshot import BTC
from tests.live.test_supervision import facts, service, settings

ETH = "ETH/USDT"
ETH_ID = "tETHUST"
PATH = "auth/r/orders/{symbol}/hist"
ALL_PATH = "auth/r/orders/hist"


def terminal(oid: int, mid: str = BFX) -> list[Any]:
    row: list[Any] = bitfinex_notification("buy", cancel=True)[4]
    row[0], row[2], row[3] = oid, oid + 1000, mid
    return row


def replies(*batches: Any) -> list[Any]:
    return [venue_replies("bitfinex")[0], [], [], *batches, []]


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    ("stream", "status", "remaining"),
    [
        ("open", "ACTIVE", "0.5"),
        ("open", "PARTIALLY FILLED @ 100(0.5)", "1"),
        ("closed", "CANCELED was: PARTIALLY FILLED @ 100(0.5)", "1"),
        ("closed", "INSUFFICIENT MARGIN was: PARTIALLY FILLED @ 100(0.5)", "1"),
    ],
)
def test_native_order_status_agrees_with_fill_progress(
    side: str, stream: str, status: str, remaining: str
) -> None:
    async def run() -> None:
        sign = "-" if side == "sell" else ""
        payload = bitfinex_notification(side, cancel=stream == "closed")[4]
        good = payload[0] if stream == "open" else payload
        good[3] = BFX
        good[6], good[13], good[17] = sign + "0.5", status.replace("(0.5)", f"({sign}0.5)"), "100"
        if status == "ACTIVE":
            good[6], good[17] = sign + "1", "0"
        bad = good.copy()
        bad[6] = sign + remaining
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=[[bad], [good]])
        try:
            with pytest.raises(ValueError, match="Bitfinex"):
                await t.page(stream, BTC, BFX)
            (row,) = await t.page(stream, BTC, BFX)
            assert row["side"] == side and row["filled"] == ("0" if status == "ACTIVE" else "0.5")
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_bitfinex_mutation_reply_checks_declared_partial_fill(cancel: bool) -> None:
    async def run() -> None:
        before = "CANCELED was: " if cancel else ""
        bad, good = (bitfinex_notification("buy", cancel) for _ in range(2))
        row, accepted = [p[4] if cancel else p[4][0] for p in (bad, good)]
        row[13] = accepted[13] = before + "PARTIALLY FILLED @ 100(0.5)"
        accepted[6], accepted[17] = "0.5", "100"
        cmd = exact_command("bitfinex", "buy")
        if cancel:
            cmd.update(kind="Cancel", external_id="100001")
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=[bad, good])
        try:
            with pytest.raises(ValueError, match="response refused"):
                await t.execute(cmd)
            ack = await t.execute(cmd)
            assert ack["status"] == ("canceled" if cancel else "open") and ack["filled"] == "0.5"
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_recovery_holds_bitfinex_cancel_with_conflicting_partial_fill(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("bitfinex",))
        s = await service(tmp_path, cfg)
        account = s.accounts["bitfinex"]
        roster = {BTC: BFX}
        try:
            await s.feed(facts(cfg, 0, "BTC"))
            await s.control("resume", "test", "invented Bitfinex", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            baseline = await bitfinex_image(account, roster)
            target, *remaining = baseline[1]
            account.finish_cancel(str(target[2]))
            wallet = [list(row) for row in baseline[0]]
            next(row for row in wallet if row[1] == "UST")[4] = account.balances()["USDT"]["free"]
            # Omit the order from the history scan so only the ID-filtered
            # read can establish its outcome. A real canceled spot order
            # cannot have both a partial execution and its full remainder.
            prefix = [wallet, remaining, []]
            canceled = target.copy()
            canceled[13] = "CANCELED"
            contradictory = canceled.copy()
            contradictory[13] = "CANCELED was: PARTIALLY FILLED @ 100(0.5)"
            t = CCXTSpotTransport("bitfinex", account.account, mock_responses=baseline)
            sync = await s.watch_account(t, roster)
            first = await s.step()
            assert not first["recovery_hold"] and first["working_orders"] == 18
            sync.stream.inject("gap")
            assert (await s.step())["recovery_hold"]
            await sync.reconnect()
            assert t._replies is not None and not t._replies
            t._replies.extend([*prefix, [contradictory], []])
            held = await s.step()
            assert (held["recovery_hold"], held["working_orders"]) == (True, 18)
            assert held["funds"] == first["funds"]
            assert t._replies.popleft() == [] and not t._replies
            frame = t._preflight()
            assert frame["path"] == PATH and frame["params"] == {
                "id": [target[0]],
                "symbol": BFX,
            }

            t._replies.extend([*prefix, [canceled], []])
            recovered = await s.step()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert recovered["working_orders"] == recovered["confirmed_open_orders"] == 17
            assert account.calls["place"] == 18 and not t._replies
            await s.backup()
            assert s.backup_path and restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await s.close()

    asyncio.run(run())


def test_resumable_groups_are_scoped_and_exclude_ids_already_seen() -> None:
    async def run() -> None:
        active = terminal(40001, ETH_ID)
        active[13] = "ACTIVE"
        first = list(range(10001, 10001 + BITFINEX_TERMINAL_BATCH))
        second, eth = [20001, 20002], [30001, 30002]
        known = {"40001": ETH, "40002": BTC, str(first[0]): BTC, str(eth[0]): ETH}
        known.update({str(i): BTC for i in first[1:] + second})
        known[str(eth[1])] = ETH
        pages = [
            venue_replies("bitfinex")[0],
            [active],
            [terminal(40002)],
            [],
            [terminal(i) for i in reversed(first)],
            [terminal(i, ETH_ID) for i in reversed(eth)] + [terminal(i) for i in reversed(second)],
            [],
        ]
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=pages)
        try:
            read = AccountRead(
                t,
                {BTC: BFX, ETH: ETH_ID},
                revision=lambda: 1,
                native_scope="account",
                known_orders=known,
                max_requests=len(pages),
            )
            known.clear()
            assert await read.advance(4) is None
            for mid, group in ((BFX, first), ("", second + eth)):
                assert await read.advance(1) is None
                assert t._preflight() == dict(
                    api=["private"],
                    method="POST",
                    path=PATH if mid else ALL_PATH,
                    params=dict(id=group, limit=len(group), **({"symbol": mid} if mid else {})),
                )
            result = await read.advance(1)
            assert result and read.requests == 7 and not t._replies
            assert [r["id"] for r in result["open"]] == ["40001"]
            assert [int(r["id"]) for r in result["closed"]] == [40002, *first, *second, *eth]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault",
    [
        "empty",
        "short",
        "extra",
        "duplicate",
        "foreign",
        "wrong_market",
        "open",
        "margin",
        "reversed",
        "wrong_type",
    ],
)
def test_bad_terminal_batch_invalidates_all_recovery(fault: str) -> None:
    async def run() -> None:
        batch = [terminal(1), terminal(2)]
        if fault in ("short", "empty"):
            batch = batch[: int(fault == "short")]
        elif fault == "extra":
            batch.append(terminal(3))
        else:
            index, value = {
                "duplicate": (0, 1),
                "foreign": (0, 3),
                "wrong_market": (3, ETH_ID),
                "open": (13, "ACTIVE"),
                "margin": (8, "LIMIT"),
                "reversed": (6, "-1"),
                "wrong_type": (0, "2"),
            }[fault]
            batch[1][index] = value
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=replies(batch))
        try:
            read = AccountRead(
                t,
                {BTC: BFX},
                revision=lambda: 1,
                native_scope="account",
                required_terminal_ids={BTC: ("1", "2")},
            )
            assert await read.advance(3) is None
            with pytest.raises(ValueError):
                await read.advance(1)
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
            assert read.requests == 4 and t._replies and len(t._replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


def test_filters_are_validated_before_interception() -> None:
    async def run() -> None:
        sdk = PaperBuilder("bitfinex")
        try:
            for invalid in (
                (),
                ("1", "1"),
                ("1", "01"),
                ("-1",),
                ("0",),
                (str(2**63),),
                tuple(str(i + 1) for i in range(BITFINEX_TERMINAL_BATCH + 1)),
            ):
                with pytest.raises(DomainError):
                    await sdk.account_page("closed", None, BFX, terminal_ids=invalid)
            for stream, mid in (("open", BFX), ("trades", BFX), ("trades", "")):
                with pytest.raises(DomainError):
                    await sdk.account_page(stream, None, mid, terminal_ids=("1", "2"))
            with pytest.raises(DomainError):
                await sdk.account_page("closed", None, "", terminal_ids=("1",))
            assert sdk.recorder.frame is None
            for path, values in (
                ("auth/r/orders/{symbol}", [1, 2]),
                (PATH, [1, False]),
                (PATH, [1, 1]),
                (PATH, [1, 2**63]),
                (ALL_PATH, [1, 2]),
            ):
                guard = Recorder()
                guard.account_request = True
                with pytest.raises(TransportReached):
                    await guard.request(
                        path, ["private"], "POST", dict(symbol=BFX, id=values, limit=2)
                    )
        finally:
            await sdk.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["changed_ids", "disconnect", "cancel"])
def test_request_mutation_disconnect_or_cancellation_discards_prefix(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        t = CCXTSpotTransport(
            "bitfinex", "invented", mock_responses=replies([terminal(1), terminal(2)])
        )
        revision = 1
        entered = asyncio.Event()
        method = t._client.privatePostAuthROrdersSymbolHist

        async def intercept(params: dict[str, Any]) -> Any:
            nonlocal revision
            # Mock mode shares one SDK instance. Change only the replay,
            # after the recorder has captured an unmodified preflight.
            if fault == "changed_ids" and t._sdk.recorder.frame is not None:
                params["id"][1] = 3
            response = await method(params)
            if fault == "disconnect":
                revision += 1
            if fault == "cancel":
                entered.set()
                await asyncio.Event().wait()
            return response

        monkeypatch.setattr(t._client, "privatePostAuthROrdersSymbolHist", intercept)
        try:
            read = AccountRead(
                t,
                {BTC: BFX},
                revision=lambda: revision,
                native_scope="account",
                known_orders={"1": BTC, "2": BTC},
            )
            assert await read.advance(3) is None
            if fault == "cancel":
                work = asyncio.create_task(read.advance(1))
                await asyncio.wait_for(entered.wait(), 2)
                work.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await work
            else:
                with pytest.raises(ValueError):
                    await read.advance(1)
            assert t._preflight()["params"]["id"] == [1, 2]
            assert t._replies and len(t._replies) == (2 if fault == "changed_ids" else 1)
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
            assert not t._lock.locked()
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("tamper", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
def test_terminal_id_filter_must_survive_signing(
    monkeypatch: pytest.MonkeyPatch, tamper: bool, mixed: bool
) -> None:
    async def run() -> None:
        roster = {BTC: BFX, ETH: ETH_ID} if mixed else {BTC: BFX}
        pages = replies([terminal(2, ETH_ID if mixed else BFX), terminal(1)])
        simulated = AccountWire(monkeypatch, "bitfinex", *pages, pages[0])
        t = CCXTSpotTransport("bitfinex", "invented")
        client = t._client
        if mixed:
            btc = client.market(BTC)
            client.set_markets([btc, dict(btc, base="ETH", baseId="ETH", symbol=ETH, id=ETH_ID)])
        sign = client.sign

        def intercepted_sign(path: str, api: list[str], method: str, params: dict[str, Any]) -> Any:
            request = sign(path, api, method, params)
            if path in (PATH, ALL_PATH) and "id" in params:
                # Mirror CCXT 4.5.91 with a stub signer. Symbol belongs only
                # in the path. No credentials or actual signature are used.
                body = client.omit(params, client.extract_params(path))
                if tamper:
                    body["id"] = [1, 3]
                request["body"] = client.json(body)
            return request

        monkeypatch.setattr(client, "sign", intercepted_sign)
        try:
            read = AccountRead(
                t,
                roster,
                revision=lambda: 1,
                native_scope="account",
                known_orders={"1": BTC, "2": ETH if mixed else BTC},
            )
            if tamper:
                with pytest.raises(PermissionError):
                    await read.advance()
                assert len(simulated.sent) == 3
            else:
                result = await read.advance()
                assert result and not result["complete"] and not simulated.replies
                assert simulated.sent[3] == (
                    "/v2/auth/r/orders/hist" if mixed else f"/v2/auth/r/orders/{BFX}/hist"
                )
                assert [r["id"] for r in result["closed"]] == ["1", "2"]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["swapped", "missing", "repeated", "unexpected", "open"])
def test_cross_market_lookup_checks_each_binding_before_delivery(fault: str) -> None:
    async def run() -> None:
        rows = [terminal(1), terminal(2, ETH_ID)]
        if fault == "swapped":
            rows[0][3], rows[1][3] = ETH_ID, BFX
        elif fault == "missing":
            rows.pop()
        elif fault == "repeated":
            rows[1] = rows[0]
        elif fault == "unexpected":
            rows[1][0] = 3
        else:
            rows[1][13] = "ACTIVE"
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=replies(rows))
        try:
            read = AccountRead(
                t,
                {BTC: BFX, ETH: ETH_ID},
                revision=lambda: 1,
                native_scope="account",
                known_orders={"1": BTC, "2": ETH},
            )
            assert await read.advance(3) is None
            with pytest.raises(ValueError):
                await read.advance(1)
            assert t._preflight()["path"] == ALL_PATH
            assert t._replies and len(t._replies) == 1
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
        finally:
            await t.close()

    asyncio.run(run())
