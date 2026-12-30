"""Conservative Gate spot price limits, without guessing the average's weighting.

https://www.gate.com/help/trade/trade/17244/about-spot-trading
https://www.gate.com/docs/developers/apiv4/en/spot/
https://www.gate.com/docs/developers/apiv4/ws/en/
"""

from __future__ import annotations

import asyncio
import re
import time
from fractions import Fraction
from typing import TYPE_CHECKING, Any, NamedTuple

from grid.exchange.models import Failure, ReadError
from grid.live.config import money, number

if TYPE_CHECKING:
    from grid.exchange.market_stream import PublicMarketStream

type Row = dict[str, Any]
type Errors = tuple[type[Exception], ...]
_MINUTE = 60_000
GATE_MAX_AGE_MS = 5_000


class GateSnapshot(list[Any]):
    """Retain this response's public gateway time, never global last-response headers."""

    def __init__(self, rows: list[Any], out_time: str | None) -> None:
        super().__init__(rows)
        self.out_time = out_time


class _Candle(NamedTuple):
    start: int
    low: Fraction
    high: Fraction
    opening: Fraction
    close: Fraction
    base: Fraction
    quote: Fraction
    final: bool


def _candle(raw: Any) -> _Candle:
    if (
        not isinstance(raw, list)
        or len(raw) != 8
        or not isinstance(raw[0], str)
        or not re.fullmatch("[1-9][0-9]{9}", raw[0])
        or raw[7] not in ("true", "false")
        or not all(
            isinstance(v, str) and re.fullmatch(r"[0-9]{1,48}(?:\.[0-9]{1,48})?", v)
            for v in raw[1:7]
        )
    ):
        raise ReadError(Failure.MALFORMED)
    start = int(raw[0]) * 1000
    quote, close, high, low, opening, base = map(number, raw[1:7])
    final = raw[7] == "true"
    if (
        start % _MINUTE
        or not 0 < low <= min(opening, close) <= max(opening, close) <= high
        or not base * low <= quote <= base * high
        or (base == 0 and (not final or low != high))
    ):
        raise ReadError(Failure.MALFORMED)
    return _Candle(start, low, high, opening, close, base, quote, final)


def _snapshot(reply: Any) -> tuple[int, list[_Candle]]:
    if (
        not isinstance(reply, GateSnapshot)
        or len(reply) != 3
        or not isinstance(reply.out_time, str)
        or not re.fullmatch("[1-9][0-9]{15}", reply.out_time)
    ):
        raise ReadError(Failure.INCOMPLETE)
    stamp = int(reply.out_time) // 1000
    bars = [_candle(raw) for raw in reply]
    for i, bar in enumerate(bars):
        if bar.start != (stamp // _MINUTE - 2 + i) * _MINUTE or bar.final != (i < 2):
            raise ReadError(Failure.INCOMPLETE)
    return stamp, bars


class GateLimits:
    """Use CCXT's existing public 1m subscription and bounded three-row recovery."""

    def __init__(
        self,
        stream: PublicMarketStream,
        recoverable: Errors = (ReadError, ValueError, TimeoutError, ConnectionError),
        refusals: Errors = (),
    ) -> None:
        self.stream = stream
        self._recoverable = recoverable
        self._refusals = refusals
        self._bars: dict[str, dict[int, _Candle]] = {}
        self._stamp: dict[str, int] = {}
        self._latest: dict[str, Row] = {}
        self._rates: dict[str, tuple[str, str]] = {}
        self._pending: dict[str, asyncio.Task[Any]] = {}
        self._retry: dict[str, float] = {}
        symbols = {"1m_" + m.raw_id: s for s, m in stream.markets.items()}
        original = stream._client.handle_ohlcv

        def route(client: Any, message: Row) -> None:
            # The unified row drops both the source clock and the quote volume.
            if message.get("channel") == "spot.candlesticks" and message.get("event") == "update":
                rows = message.get("result")
                for raw in rows if isinstance(rows, list) else [rows]:
                    if not isinstance(raw, dict):
                        continue
                    name = raw.get("n")
                    symbol = symbols.get(name) if isinstance(name, str) else None
                    if symbol and symbol in stream.reference_rates:
                        try:
                            self._push(symbol, message, raw)
                        except ReadError:
                            self._latest.pop(symbol, None)
                            stream.calls["ws_spot_limits_unavailable"] += 1
            original(client, message)

        stream._client.handle_ohlcv = route

    def _push(self, symbol: str, message: Row, raw: Row) -> None:
        stamp = message.get("time_ms")
        if (
            type(stamp) is not int
            or type(message.get("time")) is not int
            or stamp // 1000 != message["time"]
            or type(raw.get("w")) is not bool
        ):
            raise ReadError(Failure.MALFORMED)
        # Gate WS v is quote volume and a is base volume for spot.
        fields = [raw.get(k) for k in ("t", "v", "c", "h", "l", "o", "a")]
        bar = _candle([*fields, "true" if raw["w"] else "false"])
        if bar.start != (stamp // _MINUTE - int(bar.final)) * _MINUTE:
            raise ReadError(Failure.STALE)
        self._save(symbol, stamp, [bar])

    def _save(self, symbol: str, stamp: int, updates: list[_Candle]) -> None:
        prior = self._stamp.get(symbol, 0)
        if (
            not 0 <= self.stream.clock() - stamp <= GATE_MAX_AGE_MS
            or stamp < prior
            or (
                stamp == prior
                and symbol not in self._latest
                and updates[-1].start in self._bars[symbol]
            )
        ):
            raise ReadError(Failure.STALE)
        start = stamp // _MINUTE * _MINUTE
        bars = {t: b for t, b in self._bars.get(symbol, {}).items() if t >= start - 2 * _MINUTE}
        for bar in updates:
            old = bars.get(bar.start)
            if old and old != bar:
                new_base, new_quote = bar.base - old.base, bar.quote - old.quote
                if (
                    old.final
                    or stamp == prior
                    or old.opening != bar.opening
                    or bar.low > old.low
                    or bar.high < old.high
                    or new_base < 0
                    or not bar.low * new_base <= new_quote <= bar.high * new_base
                    or (new_base == 0 and old._replace(final=bar.final) != bar)
                ):
                    raise ReadError(Failure.MALFORMED)
            bars[bar.start] = bar
        self._stamp[symbol] = stamp
        self._bars[symbol] = bars
        self._latest.pop(symbol, None)
        # Finalizing an old bucket must not refresh the current bucket's clock.
        if (
            updates[-1].final
            or len(bars) != 3
            or any(b.final != (t < start) for t, b in bars.items())
        ):
            return
        # The entire trailing 120s lies in these buckets. For any average
        # within their extrema, the tighter BUY uses the low, SELL the high.
        try:
            rates = self.stream.reference_rates[symbol]
            buy, sell = map(number, rates)
        except (KeyError, TypeError, ValueError):
            raise ReadError(Failure.MALFORMED) from None
        ceiling = min(b.low for b in bars.values()) * buy
        floor = max(b.high for b in bars.values()) * sell
        if not 0 < sell <= 1 <= buy or floor > ceiling:
            raise ReadError(Failure.INCOMPLETE)
        self._rates[symbol] = rates
        self._latest[symbol] = dict(
            kind="gate_spot_limits", timestamp=stamp, buy_max=money(ceiling), sell_min=money(floor)
        )

    async def _recover(self, symbol: str) -> None:
        stream = self.stream
        before = self._stamp.get(symbol)
        try:
            stream._guard()
            stream.calls["resync_spot_limits"] += 1
            reply = await stream._client.publicSpotGetCandlesticks(
                dict(currency_pair=stream.markets[symbol].raw_id, interval="1m", limit=3)
            )
            stamp, bars = _snapshot(reply)
            if stamp >= self._stamp.get(symbol, 0):
                self._save(symbol, stamp, bars)
        except self._recoverable:
            if self._stamp.get(symbol) == before:
                self._latest.pop(symbol, None)
            stream.calls["spot_limits_unavailable"] += 1
        finally:
            self._pending.pop("get:" + symbol, None)

    def _fresh(self, symbol: str, age: int) -> Row | None:
        ref = self._latest.get(symbol)
        if ref and self._rates[symbol] == self.stream.reference_rates.get(symbol):
            now, stamp = self.stream.clock(), ref["timestamp"]
            if now // _MINUTE == stamp // _MINUTE and 0 <= now - stamp <= age:
                return ref
        return None

    async def reference(self, symbol: str, book_ms: int, age: int) -> Row | None:
        stream = self.stream
        stream._guard()
        if (
            stream.venue != "gate"
            or type(book_ms) is not int
            or type(age) is not int
            or min(book_ms, age) <= 0
            or symbol not in stream.markets
            or stream._client.markets.get(symbol, {}).get("id") != stream.markets[symbol].raw_id
        ):
            raise ReadError(Failure.POLICY)
        if symbol not in stream.reference_rates:
            return None
        age = min(age, stream.age, GATE_MAX_AGE_MS)
        watch = self._pending.get(symbol)
        if watch is None:
            stream.calls["ws_spot_limits"] += 1
            watch = asyncio.create_task(stream._client.watch_ohlcv(symbol, "1m"))
            self._pending[symbol] = watch
        # Subsequent books must not each wait another WS deadline while the
        # same quiet subscription is already being recovered.
        if self._fresh(symbol, age) is None and time.monotonic() >= self._retry.get(symbol, 0):
            await asyncio.wait((watch,), timeout=stream.ws_timeout)
        if stream._closed:
            return None
        if watch.done():
            retiring = self._pending.get(symbol) is watch
            if retiring:
                del self._pending[symbol]
            # A concurrent history timeout can cancel the shared CCXT 1m
            # future. It must not cancel the independent book reader.
            error = None if watch.cancelled() else watch.exception()
            if isinstance(error, self._refusals) or (
                isinstance(error, ReadError)
                and error.failure
                in (Failure.POLICY, Failure.BUDGET, Failure.AUTH, Failure.RATE_LIMIT)
            ):
                self._latest.pop(symbol, None)
                if retiring:
                    stream.calls["ws_spot_limits_refused"] += 1
                return None
            if error and not isinstance(error, self._recoverable):
                raise error
            if error and retiring:
                self._latest.pop(symbol, None)
                stream.calls["ws_spot_limits_unavailable"] += 1
        ref = self._fresh(symbol, age)
        if ref:
            return dict(ref) if ref["timestamp"] <= book_ms <= stream.clock() else None
        job = "get:" + symbol
        now = time.monotonic()
        if job not in self._pending and now >= self._retry.get(symbol, 0):
            self._retry[symbol] = now + 2
            self._pending[job] = asyncio.create_task(self._recover(symbol))
        return None

    def changed(self, symbol: str, previous: Row | None) -> bool:
        current = self._fresh(symbol, min(GATE_MAX_AGE_MS, self.stream.age))
        return (
            not current
            or not previous
            or any(current[k] != previous.get(k) for k in ("kind", "buy_max", "sell_min"))
        )

    async def close(self) -> None:
        tasks = list(self._pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
