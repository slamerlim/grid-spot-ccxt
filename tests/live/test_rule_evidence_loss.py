"""An incomplete P12 catalogue must not strand a confirmed basket without its SELL."""

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Any

import ccxt.pro as ccxt  # type: ignore[import-untyped]
import pytest

from tests.live.test_bingx_limits import market as bingx_market  # noqa: F401
from tests.live.test_spot_limits import okx as okx_market  # noqa: F401
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW


@pytest.mark.parametrize(
    ("venue", "field", "value", "scenario"),
    [
        ("okx", "minSz", None, "queued"),
        ("okx", "minSz", None, "hold"),
        ("okx", "maxLmtAmt", "n/a", "late_fill"),
        ("bingx", "minNotional", None, "queued"),
        ("bingx", "minNotional", None, "hold"),
        ("bingx", "minNotional", None, "late_fill"),
        ("okx", "expTime", str(NOW + 86_400_000), "retire"),
        ("okx", "tickSz", "0.01", "retire"),
    ],
)
def test_p12_refresh_with_funded_grid(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    venue: str,
    field: str,
    value: str | None,
    scenario: str,
) -> None:
    original = request.getfixturevalue(venue + "_market")["info"]
    changed = original.copy()
    if value is None:
        del changed[field]
    else:
        changed[field] = value
    retire = scenario == "retire"
    late_fill = scenario == "late_fill"

    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path, (venue,))
        s = await service(tmp_path, cfg, clock=lambda: now)
        a = s.accounts[venue]
        sdk = getattr(ccxt, venue)()
        sdk.number = str

        async def catalogue(info: dict[str, Any]) -> set[str]:
            return await s.catalogue(
                dict(
                    venue=venue,
                    complete=True,
                    precision_mode=sdk.precisionMode,
                    observed_ms=now,
                    verified_spot_ids=["BTC-USDT"],
                    markets=[sdk.parse_market(info.copy())],
                )
            )

        def open_sells() -> list[str]:
            return [k for k, r in a.orders.items() if r["side"] == "sell" and r["status"] == "open"]

        try:
            key = venue + ":BTC/USDT"
            assert await catalogue(original) == {key}
            _, history, book = facts(cfg, asset="BTC")
            if venue == "okx":
                book["reference"] = dict(
                    kind="okx_spot_limits",
                    buy_max="120",
                    sell_min="80",
                    timestamp=now,
                    usd_per_usdt="1",
                    index_ms=now,
                )
            await s.feed([history, book])
            await s.control("resume", "test", "invented", confirmed=True)
            if scenario == "queued":
                await s.owner.call(dict(type="tick", now_ms=now))
                assert len(await s.owner.call(dict(type="ready_commands"))) == 18
                now += 1
                assert not await catalogue(changed)
                assert not await s.owner.call(dict(type="ready_commands"))
                assert not (await s.step())["commands"] and not a.orders
                now += 1
                assert await catalogue(original) == {key}
                return
            assert (await s.step())["working_orders"] == 18
            buys = {r["price"]: k for k, r in a.orders.items()}
            a.match(buys["100"], now - 1)
            await s.step()
            (sell,) = open_sells()
            owned = Decimal(a.orders[buys["100"]]["amount"])
            if late_fill:
                await s.feed([dict(book, bid="95", ask="95.01", bids=[["95", "100"]])])
                # The venue executed a second BUY before the rules refresh.
                # Its account report will only reach the writer during the next step.
                a.match(buys["95"], now)
                owned += Decimal(a.orders[buys["95"]]["amount"])
            now += 1
            assert not await catalogue(changed)
            state = await s.step()
            held = state["markets"][0]
            assert not held["eligible"] and held["retired"] is retire
            assert held["rule_readiness"] == ("retired" if retire else "incomplete rules")
            assert Decimal(held["owned"]) == owned and not state["commands"]
            assert open_sells() == ([] if retire else [sell])
            assert all(o["status"] != "open" for o in a.orders.values() if o["side"] == "buy")
            assert len(a.orders) == 19
            now += 1
            if retire:
                assert not await catalogue(original)
                restored = (await s.step())["markets"][0]
                assert restored["retired"] and not restored["eligible"] and not open_sells()
                assert restored["rule_readiness"] == "retired"
                return
            assert held["rules_ms"] == NOW and held["rules_lost_ms"] == NOW + 1
            with pytest.raises(ValueError, match="regressing catalogue"):
                await s.catalogue(
                    dict(
                        venue=venue,
                        complete=True,
                        precision_mode=sdk.precisionMode,
                        observed_ms=NOW,
                        verified_spot_ids=[],
                        markets=[],
                    )
                )
            assert not (await s.step())["markets"][0]["retired"] and open_sells() == [sell]
            if late_fill:
                a.delay_cancel.add(sell)
            assert await catalogue(original) == {key}
            state = await s.step()
            assert state["markets"][0]["eligible"] and open_sells() == [sell]
            assert state["markets"][0]["rule_readiness"] == "ready"
            assert "rules_lost_ms" not in state["markets"][0]
            if late_fill:
                assert state["recovery_hold"] and len(a.orders) == 19
                a.finish_cancel(sell)
                assert not (await s.step())["recovery_hold"]
                await s.control("resume", "test", "final", confirmed=True)
                await s.step()
                (replacement,) = open_sells()
                assert replacement != sell and Decimal(a.orders[replacement]["amount"]) == owned
        finally:
            await sdk.close()
            await s.close()

    asyncio.run(run())
