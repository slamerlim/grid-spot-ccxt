"""MR decisions through the Python owner. No transport or candle fills."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.config import validate_configuration
from grid.live.mr import HOUR, MINUTE, Minutes, cycle_inputs
from grid.live.owner import Owner
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.native.test_runtime import NOW, config, fill, market, observation, start

type Row = dict[str, Any]


def settings(directory: Path, venues: int = 1) -> Row:
    c = config(directory, venues)
    c["schema"] = "grid-python-runtime-v1"
    c["profile"] = json.loads(Path("research/mr_paper.example.json").read_bytes())
    return c


def bars(key: str, spikes: bool = False, offset: int = 0) -> Row:
    rows = []
    for i in range(60):
        price = str(100 + offset + (i // 15) % 2)
        rows.append(
            [NOW - HOUR + i * MINUTE, price, "110" if spikes and i < 2 else price, price, price]
        )
    return {
        "type": "mr_minutes",
        "market": key,
        "rows": rows,
        "observed_ms": NOW,
        "epoch": "asset-1",
    }


async def quote(o: Owner, key: str, price: str, at: int) -> None:
    await o.call(dict(type="book", market=key, bid=price, ask=price, observed_ms=at))


async def tick(o: Owner, key: str, price: str, minutes: int) -> Row:
    at = NOW + minutes * MINUTE
    await quote(o, key, price, at)
    return cast(Row, await o.call({"type": "tick", "now_ms": at}))


async def prepare(o: Owner, c: Row) -> str:
    m = market(c)
    await o.call({"type": "market", "market": m})
    await o.call(bars(m["id"], True))
    await quote(o, m["id"], "100", NOW)
    await start(cast(Any, o))
    return str(m["id"])


def test_minutes_are_causal_and_expire() -> None:
    h = Minutes("a", 7)
    rows = bars("a", True)["rows"]
    rows[0][3] = rows[1][3] = "96"
    h.append(rows[:-1], NOW)
    assert h.flags == 0 and h.last_close == 0
    h.append(rows[-1:], NOW)
    h.append(rows[-1:], NOW)
    assert h.flags == 3 and h.last_close == NOW
    for i in range(7 * 24):
        h.append([[NOW + i * HOUR + n * MINUTE] for n in range(60)], NOW + (i + 1) * HOUR)
        assert h.flags == (3 if i < 167 else 0)
    assert h.last_close == NOW
    for bad in (
        [[h.end + MINUTE]],
        [[h.end, "1", "2", "3", "2"]],
        [[h.end - MINUTE, "1", "2", "1", "2"]],
        [[h.end]],
    ):
        with pytest.raises(ValueError):
            h.append(bad, h.end if bad == [[h.end]] else h.end + 2 * MINUTE)


def test_mr_profile_boundaries(tmp_path: Path) -> None:
    c = settings(tmp_path)
    validate_configuration(c)
    params = c["profile"]["configuration"]["mr_v1"]
    assert [cycle_inputs(params, n, 0)["step"] for n in (1, 2, 3)] == [4, 3, 3]
    params["spacing"] = "narrow10"
    assert [cycle_inputs(params, n, 3)["step"] for n in (1, 2, 3, 8)] == [10, 9, 8, 3]
    for k, v in (
        ("wick_minimum", True),
        ("sigma_days", 91),
        ("sigma_days", True),
        ("wick_rank", 1),
        ("local_tp", "half"),
        ("trail_minutes", True),
    ):
        bad = settings(tmp_path)
        bad["profile"]["configuration"]["mr_v1"][k] = v
        with pytest.raises(ValueError):
            validate_configuration(bad)


@pytest.mark.parametrize(
    "overrides",
    [
        {"cap_reentry": True},
        {"local_tp": "step", "cap_reentry": 1},
        {"local_tp": "recover", "cap_reentry": False},
        {"local_tp": "step", "cap_reentry": True, "spacing": "medium"},
    ],
)
def test_invalid_mr_reentry_settings(tmp_path: Path, overrides: Row) -> None:
    c = settings(tmp_path)
    c["profile"]["configuration"]["mr_v1"].update(overrides)
    with pytest.raises(ValueError, match="unsupported MR reentry profile"):
        validate_configuration(c)


@pytest.mark.parametrize(("days", "winner"), [(7, 1), (30, 0), (90, 0)])
def test_rank_decision_uses_profile_volatility(tmp_path: Path, days: int, winner: int) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, 2)
        cfg["profile"]["configuration"]["portfolio_selection_v1"]["top_k"] = 1
        cfg["profile"]["configuration"]["mr_v1"]["sigma_days"] = days
        validate_configuration(cfg)
        owner = Owner(tmp_path / "state", cfg)
        now = 100 * 24 * HOUR
        try:
            for i in range(2):
                m = dict(market(cfg, i), observed_ms=now)
                await owner.call(dict(type="market", market=m))
                # Venue 1 wins on recent variation. Only venue 0 had a large
                # move ten days ago. The weekly trend is identical for both.
                prices = {
                    -14430: 10 if i == 0 else 100,
                    -14415: 100,
                    -60: 100,
                    -45: 101 + i,
                    -30: 100,
                    -15: 101 + i,
                }
                for begin in range(-14430, 0, 1000):
                    rows = [
                        [now + t * MINUTE] + ([str(prices[t])] * 4 if t in prices else [])
                        for t in range(begin, min(begin + 1000, 0))
                    ]
                    await owner.call(
                        dict(
                            type="mr_minutes",
                            market=m["id"],
                            rows=rows,
                            observed_ms=now,
                            epoch="asset-1",
                        )
                    )
            status = await owner.call(dict(type="rank", now_ms=now))
            assert [r["selected"] for r in status["markets"]] == [winner == 0, winner == 1]
        finally:
            await owner.close()

    asyncio.run(run())


def test_rank_flags_topology_and_restart(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path, 2)
        c["profile"]["configuration"]["portfolio_selection_v1"]["top_k"] = 1
        owner = Owner(tmp_path / "state", c)
        try:
            for i in range(2):
                m = market(c, i)
                await owner.call(dict(type="market", market=m))
                await owner.call(bars(m["id"], i == 0))
            rows = (await owner.call(dict(type="rank", now_ms=NOW)))["markets"]
            assert [x["selected"] for x in rows] == [False, True]
            assert rows[0]["mr_next"] == {"paths": 2, "wick_flags": 2, "step": 3}
            assert rows[1]["mr_next"]["wick_flags"] == 0
            await owner.close()
            owner = Owner(tmp_path / "state", c)
            assert (await owner.call(dict(type="rank", now_ms=NOW)))["markets"] == rows
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize("late_fill", [False, True])
def test_confirmed_lift_after_final_cancels(tmp_path: Path, late_fill: bool) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            orders = sorted(await o.call({"type": "commands"}), key=lambda x: int(x["id"]))
            assert max(Decimal(x["price"]) for x in orders) == 96
            assert all(x["side"] == "buy" for x in orders)
            gateway = OfflineGateway(o, SyntheticAccount())
            for command in orders:
                await gateway.dispatch(command["id"])
            assert (await tick(o, key, "104", 1))["markets"][0]["mr_rise"]["low"] == "104"
            assert (await tick(o, key, "100", 2))["markets"][0]["mr_rise"] is None
            await tick(o, key, "110", 3)
            await tick(o, key, "104", 4)
            for minute in range(5, 8):
                assert not (await tick(o, key, "120", minute))["commands"]
            status = await tick(o, key, "120", 8)
            cancels = await o.call(dict(type="commands"))
            assert len(cancels) == len(orders) and all(x["kind"] == "Cancel" for x in cancels)
            assert status["markets"][0]["mr_replace"] == "104"
            assert Decimal(status["markets"][0]["reserved_quote"]) > 0
            for n, cmd in enumerate(cancels):
                if not n and late_fill:
                    buy = next(x for x in orders if x["order_id"] == cmd["order_id"])
                    await o.call(
                        observation(
                            buy,
                            status="closed",
                            filled=buy["amount"],
                            trades=[fill(buy, "late", NOW + 8 * MINUTE)],
                        )
                    )
                else:
                    await gateway.dispatch(cmd["id"])
                if n < len(cancels) - 1:
                    assert not any(
                        x["kind"] == "PlaceLimit" and x["side"] == "buy"
                        for x in await o.call(dict(type="commands"))
                    )
            await tick(o, key, "120", 9)
            new = await o.call(dict(type="commands"))
            if late_fill:
                assert [x["side"] for x in new] == ["sell"]
            else:
                assert max(Decimal(x["price"]) for x in new) == Decimal("99.84")
        finally:
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize("trigger", ["*", "v00"])
def test_equity_hold_does_not_realise_a_profit(tmp_path: Path, trigger: str) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        if trigger == "v00":
            c["profile"]["configuration"]["global_tp_pct"] = "10"
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            orders = await o.call({"type": "commands"})
            gateway = OfflineGateway(o, SyntheticAccount())
            for entry in orders:
                await gateway.dispatch(entry["id"])
            first = max(orders, key=lambda row: Decimal(row["price"]))
            await o.call(
                observation(
                    first,
                    status="closed",
                    filled=first["amount"],
                    trades=[fill(first, "entry", NOW)],
                )
            )
            start_clock = await tick(o, key, "700", 1)
            assert start_clock["cycles"][trigger]["since"] == NOW + MINUTE
            assert (await tick(o, key, "100", 2))["cycles"][trigger]["since"] is None
            for minute in range(3, 18):
                interim = await tick(o, key, "700", minute)
                assert not any(cycle["signals"] for cycle in interim["cycles"].values())
            status = await tick(o, key, "700", 18)
            assert status["cycles"][trigger]["signals"] == 1
            assert status["cycles"][trigger]["since"] is None
            assert sum(cycle["signals"] for cycle in status["cycles"].values()) == 1
            # Conservative SELL fee includes at most 63 settlement rounding increments.
            expected = Decimal("10602.408") - 63 * Decimal("0.00000001")
            assert Decimal(status["cycles"][trigger]["reference"]) == expected
            row = status["markets"][0]
            assert row["global_exit"] == (trigger == "*")
            assert row["venue_exit"] == (trigger != "*")
            assert row["realized"] == "0" and Decimal(row["cost"]) == Decimal("96.192")
            await o.close()
            o = Owner(tmp_path / "state", c)
            assert (await o.call({"type": "status"}))["cycles"] == status["cycles"]
        finally:
            await o.close()

    asyncio.run(run())


def test_missing_last_minute_does_not_cancel_the_ladder(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            orders = await o.call({"type": "commands"})
            final = NOW + HOUR
            data = bars(key)
            data.update(rows=[[NOW + n * MINUTE] for n in range(59)], observed_ms=final)
            await o.call(data)
            boundary = await tick(o, key, "100", 60)
            assert boundary["markets"][0]["selected"]
            assert await o.call({"type": "commands"}) == orders
            await o.call(dict(data, rows=[[final - MINUTE]]))
            after = await tick(o, key, "100", 60)
            assert after["markets"][0]["minute_end"] == final
            assert after["markets"][0]["last_bar"] == NOW
            assert after["selection_epoch"] == 4 and after["markets"][0]["selected"]
        finally:
            await o.close()

    asyncio.run(run())


def test_insufficient_budget_preserves_old_ladder(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        c["venues"][0]["allocated_usdt"] = "1500"
        o = Owner(tmp_path / "state", c)
        try:
            m = market(c)
            m["rules"]["min_cost"] = "1"
            key = m["id"]
            await o.call({"type": "market", "market": m})
            await o.call(bars(key))
            await quote(o, key, "100", NOW)
            await start(cast(Any, o))
            orders = await o.call({"type": "commands"})
            assert orders
            gateway = OfflineGateway(o, SyntheticAccount())
            for entry in orders:
                await gateway.dispatch(entry["id"])
            before = await tick(o, key, "150", 1)
            # The absence of fresh decisions during a feed outage cannot
            # confirm a rise. A confirmed empty bar is a separate input.
            restarted = await tick(o, key, "150", 6)
            assert restarted["markets"][0]["mr_rise"]["since"] == NOW + 6 * MINUTE
            for minute in range(7, 12):
                after = await tick(o, key, "150", minute)
            assert after["markets"][0]["mr_rise"] is None
            assert after["markets"][0]["mr_replace"] is None
            assert before["funds"] == after["funds"] and after["working_orders"] == len(orders)
            assert not await o.call({"type": "commands"})
        finally:
            await o.close()

    asyncio.run(run())


def test_epoch_retires_old_prices_and_flags(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            m = market(c)
            key = m["id"]
            await o.call({"type": "market", "market": m})
            await o.call(bars(key, True))
            await quote(o, key, "100", NOW)
            next_epoch = bars(key)
            next_epoch.update(
                epoch="asset-2",
                reset=True,
                rows=[[NOW + n * MINUTE] for n in range(60)],
                observed_ms=NOW + HOUR,
            )
            await o.call(next_epoch)
            status = await o.call({"type": "rank", "now_ms": NOW + HOUR})
            assert not status["markets"][0]["selected"]
            assert status["markets"][0]["book_ms"] is None
            assert status["markets"][0]["last_bar"] == 0
            await o.close()
            o = Owner(tmp_path / "state", c)
            assert (await o.call({"type": "status"}))["markets"] == status["markets"]
        finally:
            await o.close()

    asyncio.run(run())


def test_delayed_complete_hour_restores_same_hour_ranking(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            m = market(c)
            key = m["id"]
            await o.call({"type": "market", "market": m})
            partial = bars(key)
            await o.call(dict(partial, rows=partial["rows"][:-1]))
            await quote(o, key, "100", NOW)
            await start(cast(Any, o))
            assert not await o.call({"type": "commands"})
            await o.call(dict(partial, rows=partial["rows"][-1:]))
            updated = await tick(o, key, "100", 1)
            assert updated["markets"][0]["selected"]
            assert updated["commands"]
        finally:
            await o.close()

    asyncio.run(run())


def test_wick_threshold_uses_the_historical_precision_and_strict_majority() -> None:
    rows = bars("A")["rows"]
    for x in rows[:2]:
        x[2] = "103.0000001"  # Exactly 103 in the stored binary32 history.

    def flags() -> int:
        h = Minutes("A", 30)
        h.append(rows, NOW)
        return h.flags

    assert flags() == 0
    for x in rows[:4]:
        x[2] = "104"
    rows[2][4] = rows[3][4] = "104"
    assert flags() == 0
    rows[2][4] = "103"
    assert flags() == 2
