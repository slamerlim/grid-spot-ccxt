"""XT production method contracts. The signer and all HTTP calls are intercepted."""

import asyncio
import base64
import time
from pathlib import Path
from typing import Any, cast

import pytest

from grid.exchange import spot
from grid.exchange.order_audit import limit_params
from grid.exchange.spot import CCXTSpotTransport
from grid.exchange.xt_preflight import XTProduct
from grid.live.owner import Owner
from grid.live.store import identity
from tests.live.test_private_spot import COMMAND, XT_CID, Interceptor
from tests.live.test_spot_snapshot import BTC
from tests.live.test_xt_limits import quote, xt_configuration
from tests.live.test_xt_orders import MID, xt_order, xt_reply
from tests.native.test_runtime import seed, start

type Row = dict[str, Any]
BUY = dict(COMMAND, venue="xt", raw_id=MID, client_id=XT_CID)
AGE = 60_000


def product(at: int, *, blank: bool = False) -> Row:
    return dict(
        symbol=MID,
        id=32,
        baseCurrencyId=1,
        quoteCurrencyId=2,
        stateTime=at - 3 * AGE,
        baseCurrency="btc",
        quoteCurrency="usdt",
        type="normal",
        plates=[],
        tags=[],
        state="ONLINE",
        tradingEnabled=True,
        openapiEnabled=True,
        pricePrecision=2,
        quantityPrecision=2,
        orderTypes=[] if blank else ["LIMIT"],
        timeInForces=[] if blank else ["GTC"],
        filters=[
            dict(filter="QUANTITY", min="1", tickSize="0.01", max="4"),
            dict(filter="QUOTE_QTY", min="5"),
            dict(
                filter="PROTECTION_LIMIT",
                buyMaxDeviation="0.8",
                buyPriceLimitCoefficient="4",
                sellMaxDeviation="4",
                sellPriceLimitCoefficient="0.8",
            ),
        ],
    )


def history(at: int) -> list[Row]:
    return [
        xt_order(
            orderId=str(i),
            clientOrderId="old" + str(i),
            side=side,
            state="FILLED",
            leavingQty="0",
            executedQty="1",
            tradeBase="1",
            tradeQuote="100",
            avgPrice="100",
            time=at - i,
            updatedTime=at,
            closed=True,
        )
        for i, side in enumerate(("BUY", "SELL"), 1)
    ]


def bind(
    monkeypatch: pytest.MonkeyPatch,
    native: Row,
    at: int,
    *replies: Row,
    account_id: str = "invented",
    activity: int | None = None,
) -> Interceptor:
    stub = Interceptor(monkeypatch, *replies)

    def binder(venue: str, account: str, client: Any) -> dict[str, XTProduct]:
        stub.bind(venue, account, client)
        client.set_markets([client.parse_market(native)])
        return {BTC: XTProduct(account_id, identity(client.markets[BTC]), at, AGE, activity)}

    monkeypatch.setattr(spot, "_bind_account", binder)
    return stub


@pytest.mark.parametrize("blank", [False, True])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_private_review_to_exact_limit(
    monkeypatch: pytest.MonkeyPatch, blank: bool, side: str
) -> None:
    async def run() -> None:
        at = time.time_ns() // 1_000_000
        pages = [xt_reply(dict(items=history(at)))] if blank else []
        amount = "1" if side == "buy" else "2"
        ack = xt_reply(dict(orderId="100001"))
        order = xt_reply(
            xt_order(
                origQty=amount, leavingQty=amount, origQuoteQty=amount + "00", side=side.upper()
            )
        )
        stub = bind(monkeypatch, product(at, blank=blank), at, *pages, ack, order)
        t = CCXTSpotTransport("xt", "invented")
        try:
            receipt = await t.review_xt_market(BTC)
            assert receipt["permission_source"] == (
                "account_spot_history" if blank else "catalogue"
            )
            assert (
                "paper_order_assumption" not in receipt and "xt_permissions_pending" not in receipt
            )
            assert receipt["expires_ms"] == at + AGE - (2 if blank else 0)
            calls = ["/v4/history-order"] if blank else []
            assert stub.sent == calls
            if blank:
                assert stub.frames[0]["params"] == dict(
                    symbol=MID, bizType="SPOT", limit=100, state="FILLED"
                )
            command = dict(BUY, xt_review=receipt["xt_review"], side=side, amount=amount)
            monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
            row = await t.execute(command)
            assert row["id"] == "100001"
            assert stub.sent == calls + ["/v4/order", "/v4/order/100001"]
            assert stub.frames[-2]["params"] == dict(
                clientOrderId=XT_CID,
                symbol=MID,
                side=side.upper(),
                type="LIMIT",
                timeInForce="GTC",
                bizType="SPOT",
                quantity=amount,
                price="100",
            )
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault",
    [
        "empty",
        "one_side",
        "stale",
        "future",
        "backward_update",
        "future_update",
        "malformed_update",
        "duplicate",
        "duplicate_client",
        "wrong_type",
        "changed_state",
        "no_scope",
        "missing",
        "partial",
        "conflict",
        "inactive",
        "opening",
        "missing_floor",
        "wrong_id",
    ],
)
def test_blank_permissions_require_positive_private_evidence(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        at = time.time_ns() // 1_000_000
        info = product(at, blank=True)
        rows = history(at)
        account = "invented"
        if fault == "empty":
            rows.clear()
        if fault == "one_side":
            rows.pop()
        if fault == "stale":
            rows[0]["time"] = at - AGE
        if fault == "future":
            rows[0]["time"] = at + AGE
        if fault == "backward_update":
            rows[0]["updatedTime"] = rows[0]["time"] - 1
        if fault == "future_update":
            rows[0]["updatedTime"] = at + AGE
        if fault == "malformed_update":
            rows[0]["updatedTime"] = str(at)
        if fault == "duplicate":
            rows[0]["orderId"] = rows[1]["orderId"]
        if fault == "duplicate_client":
            rows[0]["clientOrderId"] = rows[1]["clientOrderId"]
        if fault == "wrong_type":
            rows[0]["timeInForce"] = "IOC"
        if fault == "changed_state":
            info["stateTime"] = at
        if fault == "no_scope":
            account = "another"
        if fault == "missing":
            del info["orderTypes"]
        if fault == "partial":
            info["timeInForces"] = ["GTC"]
        if fault == "conflict":
            info.update(orderTypes=["MARKET"], timeInForces=["GTC"])
        if fault == "inactive":
            info["openapiEnabled"] = False
        if fault == "opening":
            info["filters"].append(
                dict(filter="PROTECTION_ONLINE", durationSeconds="60", maxPriceMultiple="2")
            )
        if fault == "missing_floor":
            info["filters"] = info["filters"][2:]
        if fault == "wrong_id":
            info["id"] = True
        stub = bind(monkeypatch, info, at, xt_reply(dict(items=rows)), account_id=account)
        t = CCXTSpotTransport("xt", "invented")
        try:
            with pytest.raises((ValueError, PermissionError)):
                await t.review_xt_market(BTC)
            with pytest.raises(PermissionError):
                await t.execute(dict(BUY, xt_review="claimed"))
            assert stub.sent == (
                ["/v4/history-order"]
                if fault
                in {
                    "empty",
                    "one_side",
                    "stale",
                    "future",
                    "backward_update",
                    "future_update",
                    "malformed_update",
                    "duplicate",
                    "duplicate_client",
                    "wrong_type",
                    "changed_state",
                }
                else []
            )
        finally:
            await t.close()

    asyncio.run(run())


def test_market_binding_and_private_authorization_are_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        at = time.time_ns() // 1_000_000
        stub = bind(monkeypatch, product(at), at)
        t = CCXTSpotTransport("xt", "invented")
        try:
            receipt = await t.review_xt_market(BTC)
            cmd = dict(BUY, xt_review=receipt["xt_review"])
            receipt["rules"]["min_amount"] = "0"
            for change in (
                dict(paper_origin=True),
                dict(paper_order_assumption="xt_limit_gtc"),
                dict(invented_rule_evidence=True),
                dict(xt_review=None),
                dict(amount="0.5"),
                dict(amount="1.01"),
                dict(side="sell", amount="5"),
                dict(price="100.001"),
            ):
                with pytest.raises(PermissionError):
                    await t.execute(dict(cmd, **change))
                assert not t._xt_reviews
                cmd["xt_review"] = (await t.review_xt_market(BTC))["xt_review"]
            with pytest.raises(ValueError, match="client ID"):
                limit_params(t._client, dict(cmd, client_id="g" + "1" * 26))
            # No patch to _authorize_order. A valid private review cannot send.
            with pytest.raises(PermissionError):
                await t.execute(cmd)
            assert not stub.frames
        finally:
            await t.close()
        for new in (
            CCXTSpotTransport("xt", "invented"),
            CCXTSpotTransport("xt", "invented", mock_responses=[]),
        ):
            try:
                if new._replies is not None:
                    with pytest.raises(PermissionError):
                        await new.review_xt_market(BTC)
                else:
                    await new.review_xt_market(BTC)
                    with pytest.raises(PermissionError):
                        await new.execute(cmd)
            finally:
                await new.close()
        assert not stub.sent

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["changed", "expired", "signed", "withdrawn"])
def test_recheck_after_throttle_and_before_network(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        at = time.time_ns() // 1_000_000
        stub = bind(monkeypatch, product(at), at)
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport("xt", "invented")
        try:
            cmd = dict(BUY, xt_review=(await t.review_xt_market(BTC))["xt_review"])

            async def throttle(cost: Any) -> None:
                if fault == "changed":
                    t._client.markets[BTC]["info"]["stateTime"] += 1
                elif fault == "expired":
                    monkeypatch.setattr(time, "time_ns", lambda: (at + AGE) * 1_000_000)
                elif fault == "withdrawn":
                    t._xt_products.clear()

            t._client.throttle = throttle
            if fault == "signed":
                sign = t._client.sign

                def changed(*args: Any) -> Row:
                    return dict(sign(*args), body="{}")

                t._client.sign = changed
            with pytest.raises(PermissionError):
                await t.execute(cmd)
            assert not stub.sent and len(stub.frames) == int(fault == "signed")
        finally:
            await t.close()

    asyncio.run(run())


def test_xt_client_binding_survives_owner_restart(tmp_path: Path) -> None:
    async def run() -> None:
        cfg, paper = xt_configuration(tmp_path)
        owner = Owner(tmp_path / "state", cfg)
        try:
            await seed(cast(Any, owner), paper)
            await owner.call(dict(type="book", market=paper["id"], **quote("100")))
            await start(cast(Any, owner))
            commands = await owner.call(dict(type="commands"))
            assert commands and len({c["client_id"] for c in commands}) == len(commands)
            for cmd in commands:
                internal = identity([owner._runtime.run_id, cmd["market"], cmd["order_id"]])
                assert len(internal) == 64
                assert cmd["paper_origin"] and len(cmd["client_id"]) == 22
                assert cmd["client_id"] == "g" + base64.b32encode(
                    bytes.fromhex(internal[:26])
                ).decode().rstrip("=")
        finally:
            await owner.close()
        owner = Owner(tmp_path / "state", cfg)
        try:
            bindings = owner._runtime.allocations[paper["id"]].bindings
            for cmd in commands:
                binding = bindings[cmd["order_id"]]
                assert binding["internal_id"] == identity(
                    [owner._runtime.run_id, cmd["market"], cmd["order_id"]]
                )
                assert binding["client_id"] == cmd["client_id"]
        finally:
            await owner.close()

    asyncio.run(run())


def test_ambiguous_placement_revokes_review_without_blocking_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        at = time.time_ns() // 1_000_000
        stub = bind(
            monkeypatch,
            product(at),
            at,
            xt_reply(dict(orderId="100001")),
            xt_reply(xt_order(orderId="100002")),
            xt_reply(dict(cancelId="909090")),
            xt_reply(
                xt_order(
                    orderId="800001", clientOrderId="g" + "3" * 21, state="CANCELED", leavingQty="0"
                )
            ),
        )
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport("xt", "invented")
        try:
            command = dict(BUY, xt_review=(await t.review_xt_market(BTC))["xt_review"])
            with pytest.raises(ValueError):
                await t.execute(command)
            with pytest.raises(PermissionError):
                await t.execute(command)
            result = await t.execute(
                dict(BUY, kind="Cancel", external_id="800001", client_id="g" + "3" * 21)
            )
            assert result["status"] == "canceled" and result["id"] == "800001"
            assert [f["method"] for f in stub.frames] == ["POST", "GET", "DELETE", "GET"]
            assert stub.sent[2:] == ["/v4/order/800001"] * 2
        finally:
            await t.close()

    asyncio.run(run())


def test_changed_product_invalidates_review_and_paper_cancels_never_sign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        at = time.time_ns() // 1_000_000
        stub = bind(monkeypatch, product(at), at)
        t = CCXTSpotTransport("xt", "invented")
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        try:
            cmd = dict(BUY, xt_review=(await t.review_xt_market(BTC))["xt_review"])
            info = t._client.markets[BTC]["info"]
            info["openapiEnabled"] = False
            with pytest.raises(PermissionError):
                await t.execute(cmd)
            info["openapiEnabled"] = True
            with pytest.raises(PermissionError):
                await t.execute(cmd)
            with pytest.raises(PermissionError):
                await t.execute(dict(cmd, paper_origin=True, kind="Cancel", external_id="100001"))
            with pytest.raises(ValueError):
                await t.lookup_xt_placement(dict(cmd, paper_origin=True))
            assert not stub.frames
        finally:
            await t.close()

    asyncio.run(run())


def test_explicit_permissions_still_require_product_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        at = time.time_ns() // 1_000_000
        info = product(at)
        del info["plates"]
        stub = bind(monkeypatch, info, at)
        t = CCXTSpotTransport("xt", "invented")
        try:
            with pytest.raises(PermissionError, match="classifiers"):
                await t.review_xt_market(BTC)
            assert not stub.frames
        finally:
            await t.close()

    asyncio.run(run())
