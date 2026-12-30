"""Single Python financial owner; C++ is an offline conformance reference.

The public command contract deliberately matches the retained native owner.
Network operations never execute here. Every dispatch attempt and reservation
is committed before it can be returned to the transport.
"""

from __future__ import annotations

import base64
import copy
import fcntl
import hashlib
import os
import secrets
import stat
import struct
import threading
import time
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

from grid.exchange import htx_history, kucoin_history, pagination
from grid.instruments import instrument_exclusion
from grid.live import engine, mr, selection
from grid.live.config import factors, money, ranking_cost, validate_configuration
from grid.live.config import number as exact_number
from grid.live.history import prepare_history, verify_source
from grid.live.minute_history import conflict_prices
from grid.live.store import (
    RECORD_LIMIT,
    DetachedAccounts,
    PaperWorkspace,
    Store,
    _Backup,
    _BackupPrefix,
    decode,
    decode_account_sync,
    encode,
    identity,
    unpack_delivery,
)

MAX_TIMESTAMP_MS = 253402300740000
MAX_ORDER_BATCH = 256
MAX_SEND_SLOTS = MAX_ORDER_BATCH
MAX_PAPER_BATCH = 1024
PRIORITY_CONTROLS = ("pause", "pause_buys", "cancel_buys", "emergency_halt")
HOUR = 3_600_000
DAY = 86_400_000


class _SnapshotFallback(Exception):
    pass


def _command_priority(command: dict[str, Any]) -> int:
    return 0 if command["kind"] == "Cancel" else (1 if command["side"] == "sell" else 2)


def _copy_committed(value: Any) -> Any:
    """Detach an accepted wire snapshot; delegate other types to deepcopy."""
    memo: dict[int, Any] = {}

    def visit(item: Any) -> Any:
        kind = type(item)
        if kind is str or kind is int or kind is float or kind is bool or item is None:
            return item
        if kind is not dict and kind is not list:
            raise _SnapshotFallback
        identity_ = id(item)
        if identity_ in memo:
            return memo[identity_]
        if kind is dict:
            result: Any = {}
            memo[identity_] = result
            for key, member in item.items():
                if type(key) is not str:
                    raise _SnapshotFallback
                if (
                    member is None
                    or type(member) is str
                    or type(member) is int
                    or type(member) is bool
                    or type(member) is float
                ):
                    result[key] = member
                else:
                    result[key] = visit(member)
        else:
            result = []
            memo[identity_] = result
            # Unchanged journal rows are nulls. Detach every other child.
            for member in item:
                result.append(None if member is None else visit(member))
        return result

    try:
        return visit(value)
    except _SnapshotFallback:
        # No user hook ran during the abandoned fast path. Preserve stdlib
        # memo behavior and hook order by restarting on the complete original.
        return copy.deepcopy(value)
    finally:
        visit = cast(Any, None)


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _journal_rows(
    current: dict[str, Any],
    prior: dict[str, Any] | None,
    *,
    replay: bool = False,
    bulk: bool = False,
) -> dict[str, Any]:
    """V3 reuses unchanged list entries. V4 can also reuse complete mandatory fields."""

    def rows(values: list[Any], previous: list[Any]) -> list[Any]:
        if replay:
            restored = []
            for i, value in enumerate(values):
                if value is None:
                    require(i < len(previous), "missing prior allocation row")
                    value = previous[i]
                restored.append(value)
            return restored
        return [
            None if i < len(previous) and previous[i] == row else row
            for i, row in enumerate(values)
        ]

    result = dict(current)
    if bulk:
        if prior is None:
            raise ValueError("missing prior bulk allocation")
        # Only fields present in every snapshot can be elided. Optional MR
        # and history flags may disappear, and must never be inherited.
        if not replay:
            for field in ("market", "book", "bindings", "state"):
                if current[field] == prior[field]:
                    del result[field]
    if not bulk or "bindings" in result:
        result["bindings"] = rows(current["bindings"], prior["bindings"] if prior else [])
    if not bulk or "state" in result:
        state = result["state"] = dict(current["state"])
        for collection in ("orders", "fills"):
            state[collection] = rows(state[collection], prior["state"][collection] if prior else [])
    if bulk and replay:
        assert prior is not None
        for field in ("market", "book", "bindings", "state"):
            if field not in result:
                result[field] = prior[field]
    return result


def number(value: Any) -> Fraction:
    require(isinstance(value, str), "exact numeric string required")
    return exact_number(value)


type ExecutableMark = tuple[Fraction, Fraction]  # weighted price, fee-adjusted sell amount
type MarkInput = tuple[Fraction, Fraction | None, engine.Fee, Fraction]
type ScopedMark = tuple[str, MarkInput, str, str, str]
type MarkTotals = tuple[Fraction, Fraction, Fraction, Fraction]
type WorkingOrders = dict[str, list[dict[str, Any]]]


def _mark(
    quantity: Fraction, tick: Fraction | None, fee: engine.Fee, bid: Fraction
) -> tuple[Fraction, Fraction]:
    # A depth-checked quantity already includes base fees and lot rounding.
    amount = quantity if tick is None else engine.fee_adjusted_sell_amount(quantity, tick, fee)
    value = amount * bid
    fees = fee.quote_cost(fee.estimate(bid, amount), bid) if fee.currency != "BASE" else engine.ZERO
    return value, fees


def _basis(state: dict[str, Any]) -> tuple[Fraction, Fraction]:
    realized = number(state["realized_pnl"])
    cost = number(state["position_cost"])
    return (realized - cost if cost else realized), number(state["position_principal"])


def _liquidation(
    c: engine.Context, amount: Fraction, floor: Fraction, *, average: bool = False
) -> tuple[Fraction, Fraction] | None:
    """Exact proceeds or average price, and marginal LIMIT, for a complete bid-side sweep."""
    assert c.book is not None and c.rules is not None
    if amount <= 0:
        return None
    remaining, proceeds = amount, engine.ZERO
    for raw_price, raw_size in c.book.get("bids", ()):
        price = number(raw_price)
        if price < floor:
            break
        size = number(raw_size)
        if size >= remaining:
            try:
                c.validate_limit(price, amount, False)
            except ValueError:
                return None
            if average and proceeds is engine.ZERO:
                return price, price
            value = remaining * price
            total = value if proceeds is engine.ZERO else proceeds + value
            return (total / amount if average else total), price
        remaining -= size
        proceeds += size * price
    return None


def _mark_totals(jobs: Sequence[ScopedMark]) -> dict[str, MarkTotals]:
    """Round fees per position before combining exact monetary sums."""
    totals: dict[str, MarkTotals] = {}
    zero = (engine.ZERO, engine.ZERO, engine.ZERO, engine.ZERO)
    for scope, job, pnl, basis, principal in jobs:
        realized, cost, spent = number(pnl), number(basis), number(principal)
        value, fees = _mark(*job)
        cash, acquired, gross, charges = totals.get(scope, zero)
        totals[scope] = (cash + (realized - cost), acquired + spent, gross + value, charges + fees)
    return totals


def integer(value: Any, maximum: int = MAX_TIMESTAMP_MS) -> int:
    require(type(value) is int and 0 <= value <= maximum, "bounded nonnegative integer required")
    return int(value)


type FillTime = tuple[int, int | None]


def fill_time(trade: dict[str, Any]) -> FillTime:
    sub = trade.get("sub_ms_ns")
    return integer(trade["timestamp"]), None if sub is None else integer(sub, 999_999)


def fill_sort_key(stamp: FillTime) -> tuple[int, int]:
    ms, sub = stamp
    return ms, -1 if sub is None else sub


def follows_fill(stamp: FillTime, previous: FillTime) -> bool:
    ms, sub = stamp
    prior_ms, prior_sub = previous
    # A millisecond without finer evidence covers the whole interval.
    return ms > prior_ms or (
        ms == prior_ms and sub is not None and prior_sub is not None and sub > prior_sub
    )


def identifier(row: dict[str, Any], key: str) -> str:
    value = row[key]
    require(
        isinstance(value, str)
        and 0 < len(value.encode()) <= 256
        and not any(c in value for c in "\r\n\t\x00"),
        "invalid runtime identity",
    )
    return str(value)


def pool(market: dict[str, Any]) -> str:
    return f"{market['venue']}:{market['account']}"


def exclusion(market: dict[str, Any]) -> str:
    return instrument_exclusion(market["venue"], market["base"], market) or ""


def order(state: dict[str, Any], oid: int) -> dict[str, Any]:
    orders = state["orders"]
    index = oid - state.get("archived_order_id", 0) - 1
    if 0 <= index < len(orders) and orders[index]["id"] == oid:
        return dict(orders[index])
    for value in orders:
        if value["id"] == oid:
            return dict(value)
    raise ValueError("order not owned by this allocation")


def exposure(state: dict[str, Any], start: int = 0) -> bool:
    return engine.owned_base(state) > 0 or any(
        not engine.terminal(o) for o in engine._order_tail(state, start)
    )


def price_bits(value: Any) -> int:
    bits = integer(value, 2**32 - 1)
    # Positive finite IEEE binary32 encodings, including subnormal prices.
    require(0 < bits < 0x7F800000, "positive finite float32 history price required")
    return bits


@dataclass(slots=True)
class Allocation:
    market: dict[str, Any]
    context: engine.Context
    state: dict[str, Any]
    history: selection.ObservedStream = field(default_factory=selection.ObservedStream)
    review_feature: selection.Feature | None = None
    review_last_bar: int = 0
    last_bar: int = 0
    last_bits: int = 0
    last_fill_ms: int = 0
    last_fill_sub_ms_ns: int | None = None
    selected: bool = False
    global_exit: bool = False
    venue_exit: bool = False
    first_exit_ms: int = 0
    exit_floor: str = "0"
    retired: bool = False
    valuation_wait: str = ""
    last_exit_price_ms: int = 0
    exit_episode: int = 0
    wait: str = "history"
    buy_exclusion: str = ""
    bindings: dict[int, dict[str, Any]] = field(default_factory=dict)
    minutes: mr.Minutes | None = None
    hourly: selection.HourlyWindow | None = None
    history_conflict_ms: int | None = None
    mr_rank: int = 0
    # Catalogue presentation only. Never retain a response or a financial value.
    status_source: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    status_fields: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    order_start: int = field(default=0, init=False, repr=False, compare=False)
    mark_arithmetic: tuple[MarkInput, tuple[Fraction, Fraction]] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def advance_final_orders(self) -> None:
        # The owner appends in identity order. Only a contiguous prefix with
        # proven final quantities is immutable. Never jump over an unknown.
        orders = self.state["orders"]
        base = self.state.get("archived_order_id", 0)
        while self.order_start < len(orders):
            row = orders[self.order_start]
            if row["id"] != base + self.order_start + 1 or not engine.terminal(row):
                break
            binding = self.bindings[row["id"]]
            # A fill can be durable before the venue proves the order closed.
            # Keep the binding writable for the later finality receipt.
            if binding["cancel_attempted"] or (
                binding["attempted"]
                and (
                    binding["external_id"] is None
                    or (
                        self.market["venue"] in ("bitfinex", "kucoin") and "final_ms" not in binding
                    )
                )
            ):
                break
            self.order_start += 1

    def withdrawn_grid(self) -> bool:
        return all(
            o["cancel_requested"] or not self.bindings[o["id"]]["attempted"]
            for o in self.state["orders"]
            if o["side"] == "buy" and o["round_id"] == self.state["round_id"]
        )

    def order_tail(self) -> list[dict[str, Any]]:
        return engine._order_tail(self.state, self.order_start)

    def status_template(self, key: str) -> dict[str, Any]:
        market = self.market
        if self.status_source is not market:
            row: dict[str, Any] = dict.fromkeys(
                (
                    "market",
                    "selected",
                    "waiting",
                    "owned",
                    "cost",
                    "reserved_quote",
                    "eligible",
                    "valuation_wait",
                    "realized",
                    "global_exit",
                    "venue_exit",
                    "retired",
                    "reconcile_reason",
                    "book_ms",
                    "rules_ms",
                    "last_bar",
                    "exit_since_ms",
                    "exit_floor",
                )
            )
            row["market"] = key
            if "rules_lost_ms" in market:
                row["rules_lost_ms"] = market["rules_lost_ms"]
            if "readiness" in market:
                for field in (
                    "reference_kind",
                    "rules_change_ms",
                    "rules_effective_ms",
                    "window_start_ms",
                    "window_activity_ms",
                    "max_cost_usd",
                    "minimum_size_source",
                    "buy_price_max_ratio",
                    "sell_price_min_ratio",
                    "price_limit_rate",
                    "sell_max_amount",
                    "paper_min_amount_assumption",
                    "paper_min_cost_assumption",
                    "paper_max_cost_assumption",
                    "paper_order_assumption",
                    "invented_rule_evidence",
                ):
                    if field in market:
                        row[field] = market[field]
                if market.get("reference_kind") in ("xt_limit_reference", "htx_limit_reference"):
                    row["stream_price_tick"] = market["rules"]["price_tick"]
            if self.hourly is not None or self.minutes is not None:
                row["asset"] = market["asset"]
                row["raw_id"] = market.get("raw_id")
            self.status_source, self.status_fields = market, row
        return self.status_fields.copy()


def _mr_net_value(
    a: Allocation, owned: Fraction, amount: Fraction, price: Fraction, offer: bool
) -> Fraction:
    """Value a possible sale and the unofferable tail without consuming inventory."""
    c = a.context
    assert c.rules is not None
    cost = number(a.state["position_cost"])
    fee = c.sell_fee
    proceeds = amount * price
    estimate = fee.estimate(price, amount) if amount else engine.ZERO
    consumed = amount + (estimate if fee.currency == "BASE" else engine.ZERO)
    net = proceeds if fee.currency == "BASE" else proceeds - fee.quote_cost(estimate, price)
    tail = owned - consumed
    remainder = engine.ZERO
    if tail:
        offered_cost = (
            engine.mr_sale_basis(a.state, consumed, c.cost_quantum)[0] if consumed else engine.ZERO
        )
        # Keep the residual loss, but do not include a gain that cannot be sold.
        tail_value = tail * price - fee.quote_cost(fee.estimate(price, tail), price)
        remainder = min(tail_value, cost - offered_cost)
        cost = offered_cost
    if not offer or proceeds < c.rules.min_cost:
        net = min(net, cost)
    return net + remainder


@dataclass
class Cycle:
    peak: Fraction = Fraction(0)
    baseline: dict[str, Fraction] = field(default_factory=dict)
    signals: int = 0
    completed: int = 0
    superseded: int = 0
    episodes: dict[int, set[str]] = field(default_factory=dict)
    reference: Fraction = Fraction(0)
    since: int | None = None


@dataclass(slots=True)
class _BookValuation:
    """Only for consecutive quotes inside one supervised books call."""

    at: int = 0
    until: int = 0
    net: dict[str, Fraction] = field(default_factory=dict)
    totals: dict[str, dict[str, Any]] | None = None


class Runtime:
    """Synchronous owner, called only by Owner's single bounded worker."""

    def __init__(self, directory: Path, configuration: dict[str, Any]) -> None:
        self.config = validate_configuration(copy.deepcopy(configuration))
        self.limits = self.config.get("supervision")
        self._exit_floor_factor = (
            1 - number(self.limits["max_exit_deviation"]) if self.limits else engine.ZERO
        )
        self.buy_paused = False
        self.fixture_venues: set[str] = set()
        self._fixture_rosters: dict[str, dict[str, str]] = {}
        # Process-local sender and its independently attached reader roster.
        self._fixture_senders: dict[str, dict[str, str]] = {}
        self._fixture_scope_epochs: dict[str, int] = {}
        self.paper_rollovers: list[dict[str, Any]] = []
        self.paper_archives: dict[str, str] = {}
        self._archives_checked = False
        self._offline = True
        self.withdraw_buys = False
        self.emergency = False
        self.restart_armed = False
        self._last_operator_resume = 0
        self._boot_resume_enabled = False
        self.account_checked_ms: int | None = None
        self.cancel_evidence: dict[str, int] = {}
        # Per-attempt only. A fresh open page cannot clear an account hold,
        # settle a fill, authorize placement, or survive a process restart.
        self._emergency_evidence: dict[str, int] = {}
        self.account_revisions: dict[str, int] = {}
        self._last_venue: str | None = None
        self._buy_deadline: int | None = None
        self._marks: dict[str, tuple[Fraction, ExecutableMark | None]] = {}
        self.hold_reason: str | None = "startup reconciliation"
        self.profile = self.config["profile"]
        self.review_width = (
            self.profile["strategy_plan_options"]["selection_review_minutes"] * 60000
        )
        self.config_hash = identity(self.config)
        self.allocations: dict[str, Allocation] = {}
        self._ordered_keys: tuple[str, ...] = ()
        self._ordered_items: tuple[tuple[str, Allocation], ...] = ()
        self.external_orders: dict[tuple[str, str, str], tuple[str, int]] = {}
        self.funds: dict[str, Fraction] = {}
        self.cycles: dict[str, Cycle] = {}
        self.commands: dict[str, dict[str, Any]] = {}
        self._by_order: dict[tuple[str, int], set[str]] = {}
        self.committed_allocations: dict[str, dict[str, Any]] = {}
        self.changed_commands: set[str] = set()
        self._ack_changes: set[str] | None = None
        self._ack_portfolio_items: tuple[tuple[str, Allocation], ...] | None = None
        self.active_allocations: set[str] = set()
        # Each working BUY can need a cancellation. Keep its slot through
        # acknowledgement and reserve one aggregate SELL per active market.
        self._working_buys: set[tuple[str, int]] = set()
        # The finite paper account retains submitted orders after cancellation.
        # Also charge queued placements and one future SELL for uncovered grids.
        self._venue_orders = {v["id"]: 0 for v in self.config["venues"]}
        self._pending_sells: dict[str, set[str]] = {v: set() for v in self._venue_orders}
        self.feature_queries: list[str] = []
        self.observed: set[tuple[str, int]] = set()
        self.account_locks: list[tuple[Path, int]] = []
        self._paper_workspace: PaperWorkspace | None = None
        self.now = 0
        self._clock_anchor: int | None = None
        self.selection_epoch = -1
        self.command_counter = 0
        self.running = False
        self.recovery = True
        self.failed = False
        self.run_id = ""
        self._lock = threading.Lock()
        self._closed = False
        self._market_calculations = selection.MarketCalculations()
        sell_fee = self.config["paper_sell_fee"]
        self._parallel_mark_minimum = (
            40 if sell_fee["currency"] == "BASE" and number(sell_fee["rate"]) > 0 else 256
        )
        row = self.profile["configuration"]
        self.mr = row.get("mr_v1")
        self._mr_releases: dict[str, int] = {}
        self.listing_hour: int | None = None
        self.listing_paths: dict[str, int] = {}
        self.listing_assets: dict[str, str] = {}
        self.initial = {v["id"]: number(v["allocated_usdt"]) for v in self.config["venues"]}
        self.initial["*"] = sum(self.initial.values(), Fraction(0))
        self.venue_target = (
            number(row["exchange_tp_pct"]) / 100
            if row.get("exchange_tp_pct") is not None
            else Fraction(0)
        )
        self.global_target = (
            number(row["global_tp_pct"]) / 100
            if row.get("global_tp_pct") is not None
            else Fraction(0)
        )
        self.store = Store(directory)
        try:
            for venue in self.config["venues"]:
                name, account = venue["id"], venue["account"]
                self.funds[f"{name}:{account}"] = number(venue["allocated_usdt"])
                # Identical account namespace to the retained C++ owner: a new
                # implementation must not create a second financial controller.
                lock_path = Path("/tmp") / (
                    "grid-paper-account-" + identity([os.getuid(), name, account]) + ".lock"
                )
                fd = os.open(
                    lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600
                )
                try:
                    require(
                        stat.S_ISREG(os.fstat(fd).st_mode), "account lock must be a regular file"
                    )
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BaseException:
                    os.close(fd)
                    raise
                self.account_locks.append((lock_path, fd))
                self.cycles[name] = Cycle()
            self.cycles["*"] = Cycle()
            if self.mr:
                for name, cycle in self.cycles.items():
                    cycle.reference = self.initial[name]
            self._guard_accounts()
            self.store.replay(self._restore)
            # A restored copy needs its own observed operator admission before
            # activation. On later boots only an arm after that anchor counts.
            restored = self.store.backup_sequence
            if restored is not None and self._last_operator_resume <= restored:
                self.restart_armed = False
            for key, a in self.allocations.items():
                a.advance_final_orders()
                if self.limits:
                    self._venue_orders[a.market["venue"]] += sum(
                        a.bindings[o["id"]]["attempted"] or not engine.terminal(o)
                        for o in a.state["orders"]
                    )
                    self._reserve_sell(key, a)
            self._working_buys.update(
                (key, o["id"])
                for key in self.active_allocations
                for o in self.allocations[key].order_tail()
                if o["side"] == "buy" and not engine.terminal(o)
            )
            for cid, command in self.commands.items():
                self._by_order.setdefault((command["market"], command["order_id"]), set()).add(cid)
            self._guard_owner()
            ranks: set[int] = set()
            for a in self.allocations.values():
                sell = engine._active_sell(a.state, a.order_start)
                if (
                    sell
                    and sell["role"] == "take_profit"
                    and number(sell["price"]) <= engine.highest_buy(a.state, a.order_start)
                ):
                    # Recover a pre-guard journal through ordinary cancel/replace
                    # after the owner has reconciled every outstanding order.
                    a.state["sell_dirty"] = True
                if self.mr:
                    engine.validate_mr_inventory(a.state)
                    if self.mr["spacing"] == "ranked":
                        for field in ("mr_cycle", "mr_next"):
                            if field in a.state:
                                mr.validate_ranked_cycle(
                                    self.mr, a.state[field], row["portfolio_selection_v1"]["top_k"]
                                )
                        require(
                            not a.selected or a.state.get("mr_next", {}).get("rank") == a.mr_rank,
                            "missing or conflicting MR step rank",
                        )
                    if "listing_study_v1" in self.mr:
                        for field in ("mr_cycle", "mr_next"):
                            if field in a.state:
                                mr.validate_eqb_cycle(a.state[field])
                        require(not a.selected or "mr_next" in a.state, "missing EQB BUY step")
                    if a.selected:
                        require(
                            0 < a.mr_rank <= row["portfolio_selection_v1"]["top_k"]
                            and a.mr_rank not in ranks,
                            "missing or conflicting MR funding rank",
                        )
                        ranks.add(a.mr_rank)
                a.buy_exclusion = exclusion(a.market)
                if a.buy_exclusion:
                    a.selected = False
                    a.context.allow_new_exposure = False
                    a.wait = a.buy_exclusion
            if not self.store.sequence:
                self.run_id = secrets.token_hex(32)
                self._commit({"type": "initialize"}, [])
            # Inspection cursors are local to this owner and never survive reopen.
            self._inspection_sequence = self.store.sequence
            # No persisted flag or public observation can clear this hold.
            self.recovery = True
            if self.limits:
                self.running = False
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._market_calculations.close()
        finally:
            try:
                self.store.close()
            finally:
                for _, fd in self.account_locks:
                    os.close(fd)
                self.account_locks.clear()

    def _guard_accounts(self) -> None:
        for path, fd in self.account_locks:
            held = os.fstat(fd)
            current = os.stat(path, follow_symlinks=False)
            require(
                stat.S_ISREG(held.st_mode)
                and stat.S_ISREG(current.st_mode)
                and held.st_nlink == current.st_nlink == 1
                and (held.st_dev, held.st_ino) == (current.st_dev, current.st_ino),
                "account lock ownership changed",
            )

    def _guard_owner(self) -> None:
        try:
            if self._paper_workspace is not None:
                self._paper_workspace.check()
            self.store.guard()
            self._guard_accounts()
        except BaseException:
            self.failed = True
            raise

    def _keys(self) -> tuple[str, ...]:
        # Retired allocations stay in the roster. Cache ordering and Allocation
        # references, never financial/risk values; replay invalidates replacements.
        if len(self._ordered_keys) != len(self.allocations):
            self._ordered_keys = tuple(sorted(self.allocations))
            self._ordered_items = tuple((key, self.allocations[key]) for key in self._ordered_keys)
        return self._ordered_keys

    def _items(self) -> tuple[tuple[str, Allocation], ...]:
        self._keys()
        return self._ordered_items

    def _allocation(
        self,
        a: Allocation,
        *,
        prior: dict[str, Any] | None = None,
        unchanged_orders: bool = False,
        binding_updates: Sequence[int] = (),
    ) -> dict[str, Any]:
        state = a.state
        start = a.order_start
        base = state.get("archived_order_id", 0)
        if (
            (unchanged_orders or binding_updates)
            and prior is not None
            and len(state["orders"])
            == len(a.bindings)
            == len(prior["state"]["orders"])
            == len(prior["bindings"])
            and all(
                0 <= oid - base - 1 < len(prior["bindings"])
                and prior["bindings"][oid - base - 1][0] == oid
                for oid in binding_updates
            )
        ):
            # Only the journal image shares these rows. The live orders stay detached.
            state = dict(state, orders=prior["state"]["orders"])
            bindings = prior["bindings"]
            if binding_updates:
                bindings = bindings.copy()
                for oid in binding_updates:
                    bindings[oid - base - 1] = [oid, a.bindings[oid]]
        elif (
            prior is not None
            and start
            and state["next_id"] - base - 1 == len(state["orders"]) == len(a.bindings)
        ):
            # Only rows already final at the previous durable append can be
            # reused. The live allocation never receives a journal row.
            tail = a.order_tail()
            orders = prior["state"]["orders"]
            if tail != orders[start:]:
                orders = orders[:start] + tail
            state = dict(state, orders=orders)
            bindings = prior["bindings"]
            current = [[oid, a.bindings[oid]] for oid in range(base + start + 1, state["next_id"])]
            if current != bindings[start:]:
                bindings = bindings[:start] + current
        else:
            bindings = [[oid, value] for oid, value in sorted(a.bindings.items())]
        return {
            "market": a.market,
            "state": state,
            "bindings": bindings,
            "book": a.context.book,
            "selected": a.selected,
            **({"mr_rank": a.mr_rank} if a.selected and a.mr_rank else {}),
            "global_exit": a.global_exit,
            "venue_exit": a.venue_exit,
            "first_exit_ms": a.first_exit_ms,
            "exit_floor": a.exit_floor,
            "retired": a.retired,
            "last_exit_price_ms": a.last_exit_price_ms,
            "exit_episode": a.exit_episode,
            "last_fill_ms": a.last_fill_ms,
            **(
                {"last_fill_sub_ms_ns": a.last_fill_sub_ms_ns}
                if a.last_fill_sub_ms_ns is not None
                else {}
            ),
            "wait": a.wait,
            **(
                {"history_conflict_ms": a.history_conflict_ms}
                if a.history_conflict_ms is not None
                else {}
            ),
        }

    def _snapshot(self, include_commands: bool = True) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "run_id": self.run_id,
            "now_ms": self.now,
            "selection_epoch": self.selection_epoch,
            "counter": self.command_counter,
            "running": self.running,
            **({"restart_armed": True} if self.restart_armed else {}),
            "buy_paused": self.buy_paused,
            **({"fixture_venues": sorted(self.fixture_venues)} if self.fixture_venues else {}),
            **({"withdraw_buys": True} if self.withdraw_buys else {}),
            "emergency": self.emergency,
            "funds": {k: money(v) for k, v in sorted(self.funds.items())},
            **({"mr_releases": self._mr_releases.copy()} if self._mr_releases else {}),
            "cycles": {
                k: {
                    **({"reference": money(c.reference), "since": c.since} if self.mr else {}),
                    "peak": money(c.peak),
                    "baseline": {s: money(b) for s, b in sorted(c.baseline.items())},
                    "signals": c.signals,
                    "completed": c.completed,
                    "superseded": c.superseded,
                    "episodes": [[n, sorted(m)] for n, m in sorted(c.episodes.items())],
                }
                for k, c in sorted(self.cycles.items())
            },
            # Commands have only immutable scalar wire fields. Detach their
            # rows here; every other snapshot container is newly constructed.
            "commands": {k: dict(v) for k, v in sorted(self.commands.items())}
            if include_commands
            else {},
        }

    def _commit(
        self,
        request: dict[str, Any],
        changed: Sequence[str],
        key: str = "",
        *,
        fill_receipts: dict[str, Any] | None = None,
        checked_orders: WorkingOrders | None = None,
        changed_bindings: dict[str, list[int]] | None = None,
    ) -> None:
        if self._ack_changes is not None:
            require(
                not key and request["type"] in {"observation", "advance_after_observation"},
                "only zero-fill OPEN acknowledgements can share a commit",
            )
            self._ack_changes.update(changed)
            return
        # Acknowledgement can replace a placement with a cancellation in
        # the same observation. Check the final queue after that handoff.
        require(len(self.commands) <= self.config["max_pending_commands"], "command queue full")
        # Tick checks and account reconciliation can prove that orders and
        # bindings still match the last commit. New or withdrawn commands
        # take the full path even when another allocation has a proof.
        checked = checked_orders if self.limits and not self.changed_commands else None
        rows = {}
        for symbol in dict.fromkeys(changed):
            a, prior = self.allocations[symbol], self.committed_allocations.get(symbol)
            # Use the shortcut only to prove a no-op. Every changed
            # allocation still takes the ordinary journal path.
            if (
                checked
                and symbol in checked
                and prior == self._allocation(a, prior=prior, unchanged_orders=True)
            ):
                continue
            if self.limits and changed_bindings and symbol in changed_bindings:
                current = self._allocation(a, prior=prior, binding_updates=changed_bindings[symbol])
            elif self.limits and a.order_start:
                current = self._allocation(a, prior=prior)
            else:
                current = self._allocation(a)
            if prior != current:
                rows[symbol] = current
        globals_ = self._snapshot(False)
        globals_.pop("commands")
        # A batch reuses the preceding verified allocation image. New
        # allocations and isolated fills keep their original record shape.
        bulk = bool(
            self.limits
            and (len(rows) > 1 or (changed_bindings and rows))
            and self.committed_allocations.keys() >= rows.keys()
        )
        record: dict[str, Any] = {
            "version": 4 if bulk else 3 if self.limits else 2,
            "input": request,
            "runtime": globals_,
            "allocations": {
                name: _journal_rows(row, self.committed_allocations.get(name), bulk=bulk)
                for name, row in rows.items()
            }
            if self.limits
            else rows,
            "command_changes": {k: self.commands.get(k) for k in sorted(self.changed_commands)},
            "feature_queries": list(self.feature_queries),
        }
        if key:
            record["key"] = key
        if fill_receipts:
            record["fill_receipts"] = fill_receipts
        self.store.append(record)
        # A read-only inspection may span quotes and idle valuation passes.
        # Everything else, including a selection review, fences the read.
        # Settlement and operator commands still use the actual journal head.
        quote = request["type"] in ("book", "books")
        idle_tick = request["type"] == "tick" and checked_orders is not None and not rows
        if (
            not (quote or idle_tick)
            or self.changed_commands
            or self.feature_queries
            or key
            or fill_receipts
        ):
            self._inspection_sequence = self.store.sequence
        # Advance disposable comparison caches only after the durable append.
        for symbol, current in rows.items():
            if self.limits:
                # Only changed wire rows need detaching. Unchanged rows already
                # belong to the private committed copy, never the live state.
                self.committed_allocations[symbol] = _journal_rows(
                    _copy_committed(record["allocations"][symbol]),
                    self.committed_allocations.get(symbol),
                    replay=True,
                    bulk=bulk,
                )
            else:
                self.committed_allocations[symbol] = _copy_committed(current)
            self.allocations[symbol].advance_final_orders()
        self.changed_commands.clear()
        self.feature_queries.clear()

    def _restore(self, record: dict[str, Any]) -> None:
        require(record["version"] in (1, 2, 3, 4), "unsupported Python transaction")
        if "refusal" in record:
            require(
                record["config_hash"] == self.config_hash, "audit configuration identity mismatch"
            )
            return
        saved = record["runtime"]
        require(saved["config_hash"] == self.config_hash, "Python configuration identity mismatch")
        self.run_id = saved["run_id"]
        self.now = int(saved["now_ms"])
        self.selection_epoch = saved["selection_epoch"]
        self.command_counter = saved["counter"]
        self.running = saved["running"]
        self.restart_armed = saved.get("restart_armed") is True
        self.buy_paused = saved.get("buy_paused", False)
        self.fixture_venues.update(saved.get("fixture_venues", ()))
        self.withdraw_buys = saved.get("withdraw_buys", False)
        self.emergency = saved.get("emergency", False)
        self.funds = {k: number(v) for k, v in saved["funds"].items()}
        self._mr_releases = saved.get("mr_releases", {})
        self.cycles = {
            k: Cycle(
                number(c["peak"]),
                {s: number(b) for s, b in c["baseline"].items()},
                c["signals"],
                c["completed"],
                c["superseded"],
                {int(n): set(m) for n, m in c["episodes"]},
                number(c["reference"]) if self.mr else Fraction(0),
                c.get("since"),
            )
            for k, c in saved["cycles"].items()
        }
        if record["version"] == 1:
            self.commands = saved["commands"]
        else:
            for key, value in record["command_changes"].items():
                if value is None:
                    self.commands.pop(key, None)
                else:
                    self.commands[key] = value
        for key, value in record["allocations"].items():
            if record["version"] in (3, 4):
                value = _journal_rows(
                    value,
                    self.committed_allocations.get(key),
                    replay=True,
                    bulk=record["version"] == 4,
                )
            context = engine.make_context(value["market"], self.config)
            context.set_book(value["book"])
            previous = self.allocations.get(key)
            a = Allocation(value["market"], context, value["state"])
            a.mr_rank = integer(value.get("mr_rank", 0), 220)
            a.history_conflict_ms = value.get("history_conflict_ms")
            if self.limits and not self.mr:
                a.hourly = previous.hourly if previous else selection.HourlyWindow()
            a.retired = value.get("retired", False)
            a.exit_floor = value.get("exit_floor", "0")
            if previous is not None:
                a.minutes = previous.minutes
                a.history, a.last_bar, a.last_bits = (
                    previous.history,
                    previous.last_bar,
                    previous.last_bits,
                )
                a.review_feature = previous.review_feature
                a.review_last_bar = previous.review_last_bar
            for name in (
                "selected",
                "global_exit",
                "venue_exit",
                "first_exit_ms",
                "last_exit_price_ms",
                "exit_episode",
                "last_fill_ms",
                "wait",
            ):
                setattr(a, name, value[name])
            if "last_fill_sub_ms_ns" in value:
                require(
                    a.market["venue"] == "gate" and a.last_fill_ms > 0,
                    "invalid fractional fill watermark",
                )
                a.last_fill_sub_ms_ns = integer(value["last_fill_sub_ms_ns"], 999_999)
            a.bindings = {int(oid): binding for oid, binding in value["bindings"]}
            for oid, binding in a.bindings.items():
                external = binding["external_id"]
                if external is not None:
                    self._bind_external(a, oid, external)
            self.allocations[key] = a
            self._ordered_keys = ()
            self._ordered_items = ()
            if exposure(a.state):
                self.active_allocations.add(key)
            else:
                self.active_allocations.discard(key)
            self.committed_allocations[key] = copy.deepcopy(value)
        request = record["input"]
        if request["type"] in ("paper_roster_bind", "paper_roster_expand"):
            venue, account = request["venue"], request["account"]
            require(
                venue in self.fixture_venues and f"{venue}:{account}" in self.funds,
                "misbound durable paper roster",
            )
            known = self._fixture_rosters.get(venue, {})
            if request["type"] == "paper_roster_bind":
                markets = request["markets"]
                require(known.items() <= markets.items(), "durable paper roster changed")
                self._fixture_rosters[venue] = markets
            else:
                added = request["added"]
                require(not known.keys() & added.keys(), "durable paper expansion overlaps")
                self._fixture_rosters[venue] = known | added
        if request["type"] == "resume" and request.get("confirmed") is True:
            self._last_operator_resume = self.store.sequence + 1
        if request["type"] == "paper_rollover":
            from grid.live.paper_rollover import apply_rollover

            apply_rollover(self, request)
        if request["type"] == "books":
            self._apply_books(request["events"], replay=True)
        if request["type"] == "bars":
            a = self.allocations[request["market"]]
            self._close_bars(a, request["bars"])
        if request["type"] == "mr_minutes":
            self._minutes(request)
        if request["type"] == "mr_minute_batch":
            for page in request["pages"]:
                self._minutes(page)
        if request["type"] == "mr_listings":
            self._listings(request)
        for key in record["feature_queries"]:
            self._review_feature(
                self.allocations[key], self.now // self.review_width * self.review_width
            )

    def _listings(self, request: dict[str, Any]) -> None:
        require(self.mr is not None, "MR profile required")
        paths = mr.listing_counts(
            request,
            self.initial.keys() - {"*"},
            usdt_only=self.profile["strategy_plan_options"].get("usdt_listings_v1", False),
        )
        hour = request["as_of_ms"]
        require(
            self.listing_hour is None or hour > self.listing_hour,
            "MR listing hour repeated or regressed",
        )
        require(hour >= self.now // self.review_width * self.review_width, "expired MR listings")
        # Other quotes can affect mixed-quote ranking only. They never create
        # an allocation or a cash balance.
        eqb = "listing_study_v1" in self.mr
        self.listing_assets = {
            f"{v}:{symbol}": base
            for v, symbol, base, quote, end in request["rows"]
            if quote == "USDT"
            and end > hour - 30 * DAY
            and (not eqb or not instrument_exclusion(v, symbol.split("/", 1)[0]))
        }
        self.listing_paths = paths
        self.listing_hour = hour

    def _minutes(self, request: dict[str, Any]) -> None:
        require(self.mr is not None, "MR profile required")
        a = self.allocations[identifier(request, "market")]
        require(a.history_conflict_ms is None, "MR history conflict requires review")
        observed = integer(request["observed_ms"])
        epoch = identifier(request, "epoch")
        if a.market["venue"] == "bingx" and "window_start_ms" in a.market:
            first = request["begin_ms"] if "candles" in request else request["rows"][0][0]
            require(first >= a.market["window_start_ms"], "minute precedes current trading window")
        if a.minutes is None or a.minutes.epoch != epoch:
            if a.minutes is not None:
                require(
                    not exposure(a.state)
                    and not a.state["reconcile_reason"]
                    and not a.global_exit
                    and not a.venue_exit
                    and not a.selected
                    and request.get("reset") is True
                    and a.market["observed_ms"] >= request["rows"][0][0] >= a.minutes.end,
                    "MR epoch change requires fresh rules and empty retired ownership",
                )
                a.context.set_book(None)
                for field in (
                    "mr_next",
                    "mr_cycle",
                    "mr_rise",
                    "mr_replace",
                    "mr_withdrawn",
                    "mr_cap_pending",
                    "mr_unfunded",
                    "mr_open_lift",
                    "mr_sell_origin",
                    "mr_partial_sell",
                    "planned_buy_head",
                ):
                    a.state.pop(field, None)
                a.state["last_executed_sell_price"] = None
                a.state["sweep_reseed"] = True
                a.state["sweep_full_grid_placed"] = False
            a.minutes = mr.Minutes(
                epoch, self.mr.get("wick_days", 0), sigma_days=self.mr["sigma_days"]
            )
            a.history = a.minutes.closes
            a.review_feature = None
            a.review_last_bar = 0
        before = a.minutes.end
        if "candles" in request:
            a.minutes.append_block(
                request["candles"], request["begin_ms"], request["end_ms"], observed
            )
        else:
            a.minutes.append(request["rows"], observed)
        a.last_bar = a.minutes.last_close
        frame = self.now // self.review_width * self.review_width
        if before < frame <= a.minutes.end:
            # A final minute can arrive after the first tick of the new hour.
            # The last actual trade can be older even with complete evidence.
            a.review_feature = None
            self.selection_epoch = -1

    def _close_bars(self, a: Allocation, bars: list[list[int]]) -> None:
        if not bars:
            return
        if a.hourly is not None:
            a.hourly.add(bars, self.review_width)
            if bars[0][0] <= a.last_bar:
                # A short startup seed can be completed by older pages. Rebuild
                # the rolling statistics once, in chronological order, from the
                # retained window. Normal forward appends stay incremental.
                bars = a.hourly.rows()
                a.history = selection.ObservedStream()
                a.last_bar = a.last_bits = a.review_last_bar = 0
                a.review_feature = None
        frame = max(self.now, bars[-1][0]) // self.review_width * self.review_width
        for at, bits in bars:
            if at > frame and a.last_bar <= frame:
                # Preserve the completed review before newer hourly closes
                # enter the rolling stream (120/240-minute reviews).
                a.review_feature = a.history.at(frame)
                a.review_last_bar = a.last_bar
            a.history.close(at, bits)
            a.last_bar, a.last_bits = at, bits
        if (
            self.limits
            and a.last_bar == frame
            and not a.selected
            and self.selection_epoch == frame // self.review_width
        ):
            self.selection_epoch = -1
        if a.last_bar <= frame:
            a.review_feature = a.history.at(frame)
            a.review_last_bar = a.last_bar

    def _review_feature(self, a: Allocation, frame: int) -> selection.Feature:
        if a.review_feature is None or a.review_feature.available_ms < frame:
            a.review_feature = a.history.at(frame)
            a.review_last_bar = a.last_bar
        require(a.review_feature.available_ms == frame, "streaming feature lookahead")
        return a.review_feature

    def _event(self, a: Allocation, type_: str, **values: Any) -> dict[str, Any]:
        return {"type": type_, "scope": a.state["scope"], **values}

    def _reserve_sell(self, key: str, a: Allocation) -> None:
        pending = self._pending_sells[a.market["venue"]]
        if key in self.active_allocations:
            sell = engine._active_sell(a.state, a.order_start) if a.state["lots"] else None
            latest = a.state["orders"][-1]
            # A filled or externally closed TP consumed this grid's claim.
            # Only a requested replacement or local withdrawal carries it over.
            if (sell is not None and sell["cancel_requested"]) or (
                sell is None
                and (
                    latest["side"] == "buy"
                    or not a.bindings[latest["id"]]["attempted"]
                    or (
                        latest["cancel_requested"]
                        and not engine._same_quantity(latest["filled"], latest["amount"])
                    )
                )
            ):
                pending.add(key)
                return
        pending.discard(key)

    def _set_order_limit(self, a: Allocation) -> None:
        if self.limits:
            venue = a.market["venue"]
            pending = self._pending_sells[venue]
            # An allocation can spend its own SELL reservation, never a peer's.
            room = pagination.MAX_ORDERS - self._venue_orders[venue] - len(pending)
            a.context.venue_order_limit = (
                len(a.state["orders"]) + room + (a.market["id"] in pending)
            )

    def _transition(
        self, key: str, transition: engine.Transition, borrowed: Fraction = engine.ZERO
    ) -> Fraction:
        a = self.allocations[key]
        a.state = transition.state
        if self.mr and (
            a.state["reconcile_reason"]
            or a.global_exit
            or a.venue_exit
            or not a.selected
            or (a.state["lots"] and not a.context.profile.lift_open_grid)
        ):
            a.state.pop("mr_replace", None)
            a.state.pop("mr_rise", None)
            a.state.pop("mr_open_lift", None)
            if (
                not a.selected
                and a.context.profile.cap_reentry
                and not a.state["lots"]
                and a.state["phase"] in ("draining", "inactive")
                and a.state["last_executed_sell_price"] is not None
            ):
                # A local TP filled outside the roster. On return, a lower
                # quote can set the new anchor just as after a scope exit.
                a.state["mr_cap_pending"] = True
        elif self.mr and a.state["lots"]:
            a.state.pop("mr_replace", None)
        a.wait = transition.notices[0] if transition.notices else ""
        if transition.checked_working or exposure(a.state, a.order_start):
            self.active_allocations.add(key)
        else:
            self.active_allocations.discard(key)
        if self.limits and (transition.commands or transition.checked_working is None):
            self._reserve_sell(key, a)
        retained = transition.checked_quote_reserve
        if retained is None and a.order_start:
            retained = engine.reserved(a.state, a.context, "QUOTE", start=a.order_start)
        elif retained is None:
            retained = engine.reserved(a.state, a.context, "QUOTE")
        release = number(a.state["quote_cash"]) - retained
        require(release >= 0, "shared pool reservation shortfall")
        account = pool(a.market)
        # Evaluations borrow the venue surplus. Controls and grouped
        # settlements can also release funds into a nonempty account.
        balance = self.funds[account]
        self.funds[account] = release if balance is engine.ZERO else balance + release
        if self.mr and release > borrowed:
            # Only newly free cash wakes refused grids. Returning the same
            # unspent pool at the end of an evaluation is not a release.
            self._mr_releases[account] = self._mr_releases.get(account, 0) + 1
        a.state["quote_cash"] = money(retained)
        for command in transition.commands:
            kind, value = command["type"], command["value"]
            if kind == "Reconcile":
                a.wait = value["reason"]
                continue
            oid = value["order"]["id"] if "order" in value else value["order_id"]
            owned = order(a.state, oid)
            self.command_counter += 1
            command_id = str(self.command_counter)
            if oid not in a.bindings:
                if self.limits:
                    self._venue_orders[a.market["venue"]] += 1
                internal = identity([self.run_id, key, oid])
                client_id = "g" + internal[:26]
                if a.market["venue"] == "xt":
                    # XT allows 22 characters. Keep all 104 external ID bits
                    # and the original full digest in the durable binding.
                    client_id = "g" + base64.b32encode(
                        bytes.fromhex(internal[:26])
                    ).decode().rstrip("=")
                elif self.limits and a.market["venue"] == "bitfinex":
                    # Bind the full internal identity to the durable creation
                    # sequence. Cancels keep the same CID across restarts.
                    require(self.command_counter < 1 << 44, "Bitfinex client ID exhausted")
                    client_id = command_id
                a.bindings[oid] = {
                    "internal_id": internal,
                    "client_id": client_id,
                    "external_id": None,
                    "attempted": False,
                    "cancel_attempted": False,
                }
            binding = a.bindings[oid]
            self.commands[command_id] = {
                "id": command_id,
                "market": key,
                "venue": a.market["venue"],
                "account": a.market["account"],
                "symbol": a.market["symbol"],
                "kind": kind,
                "order_id": oid,
                "order_type": "limit",
                "side": owned["side"],
                "price": owned["price"],
                "amount": owned["amount"],
                "client_id": binding["client_id"],
                "external_id": binding["external_id"],
                "status": "queued",
                "generation": owned["market_generation"],
            }
            if self.limits and "raw_id" in a.market:
                self.commands[command_id]["raw_id"] = identifier(a.market, "raw_id")
            if a.market["venue"] == "xt":
                self.commands[command_id]["paper_origin"] = True
            if self.limits and kind == "PlaceLimit" and a.market.get("rules"):
                for field in ("price_tick", "price_digits", "amount_tick"):
                    if field in a.market["rules"]:
                        self.commands[command_id][field] = a.market["rules"][field]
            self._by_order.setdefault((key, oid), set()).add(command_id)
            if kind == "PlaceLimit" and owned["side"] == "buy":
                self._working_buys.add((key, oid))
            self.changed_commands.add(command_id)
        return retained

    def _executable_mark(
        self,
        a: Allocation,
        owned: Fraction,
        *,
        observation_ms: int | None = None,
        amount: Fraction | None = None,
    ) -> ExecutableMark | None:
        c = a.context
        at = self.now if observation_ms is None else observation_ms
        if (
            not c.book
            or c.rules is None
            or a.retired
            or (self.limits and not a.market["eligible"])
            or at >= c.rules_change_ms
            or not 0 <= at - a.market["observed_ms"] <= self.config["rules_age_ms"]
        ):
            return None
        if amount is None:
            amount = engine.fee_adjusted_sell_amount(owned, c.rules.amount_tick, c.sell_fee)
        floor = number(c.book["bid"]) * self._exit_floor_factor if self.limits else engine.ZERO
        if (
            c.reference_kind is not None
            and c.now_ms != at
            and (self.mr or observation_ms is not None)
        ):
            # A portfolio check can precede the held market's evaluation this tick.
            # Check its price-protection reference at the decision timestamp.
            c = copy.copy(c)
            c.now_ms = at
        sweep = _liquidation(c, amount, floor, average=True)
        return None if sweep is None else (sweep[0], amount)

    def _current_mark(self, key: str, a: Allocation, owned: Fraction) -> ExecutableMark | None:
        # Only one exclusive owner call, with immutable quotes and rules.
        cached = self._marks.get(key)
        if cached is not None and cached[0] == owned:
            return cached[1]
        value = self._executable_mark(a, owned)
        self._marks[key] = (owned, value)
        return value

    def _book_deadline(self, c: engine.Context, stamp: int) -> int:
        # MR receives asynchronous executable bids. UTC minute boundaries govern
        # candles and exit repricing, never the lifetime of an observed bid.
        end = stamp + c.max_source_age_ms
        if c.reference_kind is not None and (self.mr or self.limits):
            # A new bid cannot bridge a gap in the required protection band.
            end = min(end, c.reference_deadline) if c.limit_reference_ms else -1
        return end if self.mr else min(end, (stamp // mr.MINUTE + 1) * mr.MINUTE - 1)

    def _mark_deadline(self, a: Allocation) -> int:
        c = a.context
        assert c.book is not None
        rules_end: int = a.market["observed_ms"] + self.config["rules_age_ms"]
        return min(
            self._book_deadline(c, c.book["observed_ms"]),
            rules_end,
            c.rules_change_ms - 1,
        )

    def _can_buy(self, at: int) -> bool:
        if self.mr and at // self.review_width != self.selection_epoch:
            return False
        if not self.limits:
            return True
        if self._buy_deadline is None:
            # Recheck the whole portfolio once per decision / dispatch wave.
            # Expiration is inclusive, even for members of the same wave.
            until = (self.selection_epoch + 1) * self.review_width - 1
            for key in self.active_allocations:
                a = self.allocations[key]
                if a.state["reconcile_reason"]:
                    until = -1
                    break
                if not a.state["lots"]:
                    continue
                c = a.context
                if (
                    not c.book
                    or c.book["observed_ms"] > self.now
                    or self._current_mark(key, a, engine.owned_base(a.state)) is None
                ):
                    until = -1
                    break
                until = min(until, self._mark_deadline(a))
            self._buy_deadline = until
        return at <= self._buy_deadline

    @staticmethod
    def _improves_tail(a: Allocation, bid: Fraction, buys: list[dict[str, Any]]) -> bool:
        c, s = a.context, a.state
        if not buys or not c.rules or bid <= number(s["anchor"]):
            return False
        head = min(buys, key=lambda o: o["level"])
        ratio = c.profile.with_step(s["mr_cycle"]["step"]).ratio
        return c.rules.round(bid * factors(ratio)[head["level"]]) > number(head["price"])

    def _trail_open(self, key: str, a: Allocation, ranked_tick: bool) -> bool:
        """Keep the confirmed local SELL until the old BUY tail is proven final."""
        c, s = a.context, a.state
        assert c.book and c.rules
        sell = engine._active_sell(s, a.order_start)
        bid = number(c.book["bid"])
        pending = s.get("mr_open_lift")
        if "mr_open_lift" not in s and s["anchor"] is not None and bid <= number(s["anchor"]):
            # A new lift must improve the existing anchor. An already
            # admitted lift still needs every cancellation and SELL check.
            s.pop("mr_rise", None)
            return False
        active = [o for o in a.order_tail() if not engine.terminal(o)]
        buys = [o for o in active if o["side"] == "buy"]
        if (
            s["sell_dirty"]
            or s.get("mr_partial_sell")
            or not sell
            or sell["role"] != "take_profit"
            or c.sell_fee.currency not in {"BASE", "QUOTE"}
            or bid >= number(sell["price"])
            or number(sell["amount"]) != engine.owned_base(s)
            or s["replacements"] >= c.max_replacements
            or any(
                not o["acknowledged"]
                or o["unknown"]
                or o["terminal_amount"] is not None
                or number(o["filled"])
                or o["round_id"] != s["round_id"]
                or o["cancel_requested"] != bool(pending and o["side"] == "buy")
                for o in active
            )
            or (not pending and (not buys or "mr_withdrawn" in s))
            or (pending and (sell["id"] != pending["sell"] or bid < number(pending["anchor"])))
        ):
            s.pop("mr_rise", None)
            s.pop("mr_open_lift", None)
            return False
        if pending:
            if buys or not ranked_tick:
                return False
            anchor = pending["anchor"]
            withdrawn = s["mr_withdrawn"]
        else:
            improved = self._improves_tail(a, bid, buys)
            anchor = mr.trail_anchor(s, c.book["bid"], c.book["observed_ms"], improved)
            if not anchor:
                return False
            withdrawn = [o["id"] for o in buys]

        # Preflight at the confirmed minimum, then recheck the whole tail
        # against this venue's actual free cash after all final reports.
        account = pool(a.market)
        borrowed = self.funds[account]
        trial = dict(
            s,
            quote_cash=money(number(s["quote_cash"]) + borrowed),
            anchor=anchor,
            mr_withdrawn=withdrawn,
            mr_sell_origin=s.get("mr_sell_origin", dict(anchor=s["anchor"], price=sell["price"])),
        )
        if pending:
            s.pop("mr_open_lift")
            trial.pop("mr_open_lift")
        else:
            # Only the detached estimate omits the outstanding BUYs. Keep all
            # real orders and their reservations until each cancel is final.
            trial["orders"] = [o for o in s["orders"] if o["side"] == "sell" or engine.terminal(o)]
        remaining = set(withdrawn)
        levels = [o["level"] for o in s["orders"] if o["id"] in remaining]
        try:
            price, amount, required, _ = engine._take_profit(trial, c)
            if (
                amount != number(sell["amount"])
                or amount != required
                or price <= number(sell["price"])
                or len(s["orders"]) + len(withdrawn) + 1 > c.order_limit
                or len(self.commands) + len(withdrawn) + 1 > self.config["max_pending_commands"]
            ):
                return False
            c.validate_limit(price, amount, False)
            placements = engine._full_grid(trial, c, lift_levels=levels, replacing_buys=len(buys))
        except ValueError:
            return False
        if len(placements) != len(withdrawn) or not placements:
            return False
        if not pending:
            s["mr_withdrawn"] = withdrawn
            s["mr_open_lift"] = dict(anchor=anchor, sell=sell["id"])
            self._withdraw_buys(key)
        else:
            # The ordinary reducer in _evaluate requests the old SELL's
            # cancellation and waits for finality before placing its successor.
            trial["sell_dirty"] = True
            self.funds[account] = engine.ZERO
            self._transition(key, engine.Transition(trial, placements), borrowed)
        return True

    def _trail(self, key: str, a: Allocation, ranked_tick: bool) -> bool:
        """Preflight the whole ladder, then use the normal cancellation path."""
        c, s = a.context, a.state
        eligible = (
            c.profile.lift_open_grid and s["phase"] == "accumulating" and s["mode"] == "active"
            if s["lots"]
            else s["phase"] == "grid_pending"
        )
        if (
            not eligible
            or s["reconcile_reason"]
            or not c.allow_new_exposure
            or not c.book
            or not c.rules
            or not c.book["observed_ms"]
            <= c.now_ms
            <= self._book_deadline(c, c.book["observed_ms"])
            or not c.fresh(c.rules_observed_ms)
            or "mr_cycle" not in s
        ):
            s.pop("mr_rise", None)
            s.pop("mr_open_lift", None)
            return False
        if s["lots"]:
            return self._trail_open(key, a, ranked_tick)
        bid = number(c.book["bid"])
        replacing = "mr_replace" in s
        active = []
        new_head = None
        for o in a.order_tail():
            if engine.terminal(o):
                continue
            if replacing:
                return False  # Existing cancellations still need final proof.
            if o["side"] != "buy" or o["unknown"] or not o["acknowledged"] or o["cancel_requested"]:
                s.pop("mr_rise", None)
                return False
            if new_head is None:
                step = s["mr_cycle"]["step"]
                new_head = c.rules.round(bid * c.profile.with_step(step).ratio)
            # A flat lift must improve the highest working BUY. One order
            # at or above the proposed head is enough to end the rise.
            if new_head <= number(o["price"]):
                s.pop("mr_rise", None)
                return False
            active.append(o)
        if not active:
            # Final acknowledgements only. The new ladder must pass the
            # budget checks again with the funds then available.
            if replacing and bid < number(s["mr_replace"]):
                s.pop("mr_replace", None)
                s["sweep_reseed"] = True
            return False
        anchor = mr.trail_anchor(s, c.book["bid"], c.book["observed_ms"], True)
        if not anchor:
            return False
        trial = dict(
            s,
            orders=[o for o in s["orders"] if engine.terminal(o)],
            quote_cash=money(number(s["quote_cash"]) + self.funds[pool(a.market)]),
            mr_replace=anchor,
        )
        try:
            commands = engine._full_grid(trial, c, replacing_buys=len(active))
        except ValueError:
            return False
        if (
            len(s["orders"]) + len(commands) > c.order_limit
            or len(self.commands) + max(len(commands), len(active))
            > self.config["max_pending_commands"]
        ):
            return False
        s["mr_replace"] = anchor
        self._withdraw_buys(key)
        return True

    def _evaluate(
        self,
        key: str,
        checked_quote_reserve: Fraction | None = None,
        *,
        ranked_tick: bool = False,
        working: WorkingOrders | None = None,
    ) -> Fraction | None:
        a = self.allocations[key]
        if self.emergency or a.retired:
            a.wait = "retired" if a.retired else "emergency_halt"
            return None
        c = a.context
        c.now_ms = self.now
        if not self._fixture_market(a.market):
            if a.selected:
                self.selection_epoch = -1
            a.selected = c.allow_new_exposure = False
            self._withdraw_buys(key)
            a.wait = "private_market_scope"
            return None
        if c.rules is None:
            a.wait = "market_rules_unknown"
            return None
        if self.now >= c.rules_change_ms or (self.limits and not a.market["eligible"]):
            a.selected = c.allow_new_exposure = False
            self._withdraw_buys(key)
            a.wait = "market_rules_stale" if a.market["eligible"] else "ineligible"
            return None
        if self.mr:
            if not a.selected and key in self.active_allocations:
                # An old placement may only now have received its first ACK.
                self._withdraw_buys(key)
                checked_quote_reserve = None
            elif (
                a.selected
                and key not in self.active_allocations
                and any(
                    self.allocations[other].market["asset"] == a.market["asset"]
                    for other in self.active_allocations
                )
            ):
                # Rank by inventory, admit by actual ownership. A late fill on
                # the departing market must still block the selected winner.
                c.allow_new_exposure = False
                a.wait = "owned_on_other_venue"
                return None
        if a.state["sell_dirty"]:
            for oid in [
                o["id"]
                for o in a.order_tail()
                if o["side"] == "sell"
                and not engine.terminal(o)
                and not a.bindings[o["id"]]["attempted"]
            ]:
                checked_quote_reserve = None
                self._cancel(key, oid)
        if (
            len(self.active_allocations) >= self.config["max_active_allocations"]
            and key not in self.active_allocations
        ):
            a.wait = "allocation_capacity"
            return None
        c.fees_observed_ms = self.now  # Configured paper fees only.
        c.rules_observed_ms = a.market["observed_ms"]
        if (
            c.rules_observed_ms <= self.now
            and self.now - c.rules_observed_ms <= self.config["rules_age_ms"]
        ):
            c.rules_observed_ms = self.now
        c.allow_new_exposure = bool(
            self.running
            and not self.recovery
            and a.selected
            and not self.buy_paused
            and not a.retired
            and not a.buy_exclusion
            and not a.global_exit
            and not a.venue_exit
            and self._can_buy(self.now)
        )
        c.buy_slots = (
            self.config["max_pending_commands"]
            - len(self._working_buys)
            - len(self.active_allocations)
            - (key not in self.active_allocations)
        )
        self._set_order_limit(a)
        if self.mr and self._trail(key, a, ranked_tick):
            checked_quote_reserve = None
        if (
            (self.limits or self.mr)
            and c.allow_new_exposure
            and a.state["sweep_full_grid_placed"]
            and not a.state["reconcile_reason"]
            and a.state["phase"] == "grid_pending"
            and key not in self.active_allocations
            and a.withdrawn_grid()
        ):
            # Re-arm only after the owner's withdrawal was proven final.
            a.state["sweep_full_grid_placed"] = False
            if self.mr and "mr_replace" not in a.state:
                a.state.pop("mr_withdrawn", None)
                a.state["sweep_reseed"] = True
        account = pool(a.market)
        if self.mr:
            c.mr_funding = self.selection_epoch, self._mr_releases.get(account, 0)
        borrowed = self.funds[account]
        a.state["quote_cash"] = money(number(a.state["quote_cash"]) + borrowed)
        self.funds[account] = engine.ZERO
        if not a.state["reconcile_reason"]:
            # The owner exclusively holds this state and detached durable snapshots.
            # Keep public reducers pure; this internal evaluation needs no outer clone.
            event = self._event(
                a,
                "reconciled",
                config_revision=c.config_revision,
                generation=c.generation,
                expected_reason=None,
                revision=a.state["reconcile_revision"],
            )
            # A fill or final cancel can release quote. The next decision
            # tick must offer it to all eligible ladders in score order.
            # The reducer still supervises SELL and cancellation immediately.
            result = engine._reduce_owned(
                a.state,
                event,
                c,
                owner_working_scan=checked_quote_reserve is None,
                order_start=a.order_start,
                checked_quote_reserve=checked_quote_reserve,
                defer_grid=bool(self.mr and not ranked_tick),
            )
        else:
            result = engine.Transition(a.state, [], [], True)
        if working is not None and result.checked_working is not None:
            working[key] = result.checked_working
        return self._transition(key, result, borrowed)

    def _tick_working_keys(
        self, idle: dict[str, dict[str, Any]] | None = None
    ) -> tuple[list[str], list[tuple[str, Allocation]]]:
        keys = []
        portfolio = []
        for item in self._items():
            key, a = item
            a.context.now_ms = self.now
            if (
                a.selected
                or key in self.active_allocations
                or a.global_exit
                or a.venue_exit
                or a.state["reconcile_reason"]
                or a.state["phase"] == "draining"
            ):
                keys.append(key)
            elif self._empty_basis(key, a):
                # Only these rows are outside both evaluation and valuation.
                # Collect their alert inputs while the allocation is in hand.
                if idle is not None and not a.retired and a.state["quote_cash"] == "0":
                    idle[key] = self._idle_status(key, a)
                continue
            # Only the evaluated keys can acquire new orders before this
            # tick's valuation. Include every other nonzero or uncertain
            # basis too, in canonical order even when MR reorders decisions.
            portfolio.append(item)
        if self.mr:
            # Unselected orders still require supervision, but cannot buy.
            keys.sort(
                key=lambda k: self.allocations[k].mr_rank if self.allocations[k].selected else 0
            )
        return keys, portfolio

    def _empty_basis(self, key: str, a: Allocation) -> bool:
        s = a.state
        return (
            not s["orders"]
            and not s["lots"]
            and not s["reconcile_reason"]
            and s["realized_pnl"] == s["position_cost"] == s["position_principal"] == "0"
            and not self.cycles["*"].baseline.get(key)
            and not self.cycles[a.market["venue"]].baseline.get(key)
        )

    def _cancel(self, key: str, oid: int) -> None:
        a = self.allocations[key]
        if not a.bindings[oid]["attempted"]:
            safe = copy.copy(a.context)
            safe.book, safe.allow_new_exposure = None, False
            self._transition(
                key,
                engine._reduce_owned(
                    a.state,
                    self._event(
                        a,
                        "report",
                        order_id=oid,
                        status="rejected",
                        cumulative="0",
                        reconciled=True,
                    ),
                    safe,
                    order_start=a.order_start,
                ),
            )
            self._remove_commands(key, oid, final=True)
            if self.limits:
                # Only a local withdrawal before submission frees a venue row.
                self._venue_orders[a.market["venue"]] -= 1
        else:
            self._transition(key, engine._request_cancel_owned(a.state, oid))

    def _remove_commands(
        self, key: str, oid: int, *, final: bool, verified_final: str | None = None
    ) -> None:
        if final:
            self._working_buys.discard((key, oid))
            a = self.allocations[key]
            binding = a.bindings[oid]
            binding["cancel_attempted"] = False
            venue = a.market["venue"]
            if verified_final is not None and venue in ("bitfinex", "htx", "kucoin"):
                binding.setdefault("final_ms", self.now)
                if venue == "kucoin":
                    require(
                        binding.setdefault("final_status", verified_final) == verified_final,
                        "conflicting KuCoin final order status",
                    )
        ids = self._by_order.get((key, oid))
        if not ids:
            return
        for cid in tuple(ids):
            command = self.commands[cid]
            if not final and (command["status"] != "attempted" or command["kind"] != "PlaceLimit"):
                continue
            self.changed_commands.add(cid)
            del self.commands[cid]
            ids.remove(cid)
        if not ids:
            del self._by_order[key, oid]

    def _withdraw_buys(self, key: str) -> None:
        self._withdraw_all(key, buys_only=True)

    def _eqb_review(
        self, frame: int, paths: dict[str, int]
    ) -> tuple[dict[str, selection.Feature], dict[int, dict[str, int]]]:
        if not paths:
            return {}, {}
        observed_usdt = set(self.listing_assets.values())
        flags = (
            selection.anchor_valid
            | selection.sigma_valid
            | selection.trend_valid
            | selection.drawdown_valid
        )
        features: dict[str, selection.Feature] = {}
        assets: dict[str, int] = {}
        # Preserve the observed cross-section before trading permissions,
        # ownership, ladder feasibility and venue seats narrow the ranking.
        for key, a in self._items():
            asset = a.market["asset"]
            if (
                asset not in observed_usdt
                or not paths.get(asset)
                or a.buy_exclusion
                or a.history_conflict_ms is not None
                or a.minutes is None
                or not frame <= a.minutes.end <= self.now
            ):
                continue
            feature = self._review_feature(a, frame)
            self.feature_queries.append(key)
            if feature.flags & flags == flags:
                features[key] = feature
                assets[asset] = paths[asset]
        return features, mr.eqb_cycle_points(assets.values())

    def _select(self, manage_orders: bool = True) -> None:
        frame = self.now // self.review_width * self.review_width
        # New listing profiles need a complete snapshot even in an offline replay.
        # A small set of configured trading pairs is not a listing catalogue.
        use_listings = self.mr is not None and (
            "wick_rank" not in self.mr or self.limits is not None or self.listing_hour is not None
        )
        locked: dict[str, str] = {}
        paths: dict[str, int] = {}
        for key in self._keys():
            a = self.allocations[key]
            asset = a.market["asset"]
            if a.state["lots"] or (not self.mr and exposure(a.state)):
                require(asset not in locked, "two allocations own the same asset")
                locked[asset] = key
            if use_listings:
                continue
            if a.hourly is not None and a.hourly.coverage(frame)[2] != frame:
                continue
            last_bar = a.last_bar if a.last_bar <= frame else a.review_last_bar
            if self.mr and (a.minutes is None or a.minutes.end < frame or a.minutes.end > self.now):
                continue
            if (
                not a.buy_exclusion
                and not a.retired
                and self.now < a.context.rules_change_ms
                and last_bar > frame - 30 * DAY
                and (
                    not self.mr
                    or (
                        a.market["eligible"]
                        and 0 < last_bar <= frame
                        and 0 <= self.now - a.market["observed_ms"] <= self.config["rules_age_ms"]
                    )
                )
                and (
                    not self.limits
                    or (
                        a.market["eligible"]
                        and a.market.get("product_verified") is True
                        and last_bar == frame
                    )
                )
            ):
                paths[asset] = paths.get(asset, 0) + 1
        if use_listings:
            paths = self.listing_paths if self.listing_hour == frame else {}
        eqb_features, eqb_points = (
            self._eqb_review(frame, paths)
            if self.mr and "listing_study_v1" in self.mr
            else (None, {})
        )
        policy = self.profile["configuration"]["portfolio_selection_v1"]
        jobs: dict[tuple[object, ...], selection.CostInput] = {}
        scored: list[tuple[str, str, float, tuple[object, ...]]] = []
        ranked_anchors: dict[str, Fraction] = {}
        for key in self._keys():
            a = self.allocations[key]
            a.selected = False
            if self.mr:
                a.mr_rank = 0
                a.state.pop("mr_next", None)
            if a.retired:
                a.wait = "retired"
                continue
            if a.history_conflict_ms is not None:
                a.wait = "history_conflict"
                continue
            if a.buy_exclusion:
                a.wait = a.buy_exclusion
                continue
            if not self._fixture_market(a.market):
                a.wait = "private_market_scope"
                continue
            if not a.market["eligible"] or (
                self.limits and a.market.get("product_verified") is not True
            ):
                a.wait = "ineligible"
                continue
            rules_at = a.market["observed_ms"]
            if (
                rules_at > self.now
                or self.now - rules_at > self.config["rules_age_ms"]
                or self.now >= a.context.rules_change_ms
            ):
                a.wait = "market_rules_future" if rules_at > self.now else "market_rules_stale"
                continue
            asset = a.market["asset"]
            if asset in locked and locked[asset] != key:
                a.wait = "owned_on_other_venue"
                continue
            if (use_listings or asset != a.market["base"]) and (
                not paths.get(asset) or self.listing_assets.get(key) != asset
            ):
                a.wait = "listings"
                continue
            if a.hourly is not None and a.hourly.coverage(frame)[2] != frame:
                a.wait = "history"
                continue
            if self.mr and (a.minutes is None or a.minutes.end < frame or a.minutes.end > self.now):
                a.wait = "history"
                continue
            if eqb_features is None:
                feature = self._review_feature(a, frame)
                self.feature_queries.append(key)
                flags = selection.anchor_valid | selection.sigma_valid
                if policy["score"] == "protected":
                    flags |= selection.trend_valid | selection.drawdown_valid
                if feature.flags & flags != flags or not paths.get(asset):
                    a.wait = "history"
                    continue
            elif key in eqb_features:
                feature = eqb_features[key]
            else:
                a.wait = "history"
                continue
            rules = a.context.rules
            assert rules is not None
            anchor = selection.exact_price(feature.anchor_bits)
            policy_for_cost = a.context.profile
            if self.mr and self.mr["spacing"] == "ranked":
                # As in portfolio_selection.inc, compare the base grid before
                # the final venue seats and winner count determine the step.
                ranked_anchors[key] = anchor
            elif self.mr:
                assert a.minutes is not None
                evidence = (
                    dict(eqb_points[paths[asset]])
                    if eqb_features is not None
                    else mr.cycle_inputs(self.mr, paths[asset], a.minutes.flags)
                )
                a.state["mr_next"] = evidence
                policy_for_cost = policy_for_cost.with_step(evidence["step"])
            else:
                anchor = rules.round(anchor)
            if anchor <= 0:
                a.wait = "invalid_grid"
                continue
            cost_key = selection.cost_key(policy_for_cost, rules, anchor)
            jobs.setdefault(cost_key, (policy_for_cost, rules, anchor))
            sigma = feature.sigma7
            if self.mr and a.minutes and a.minutes.volatility is not None:
                sigma = a.minutes.volatility.at(frame).sigma7
            score = (
                sigma
                if policy["score"] == "sigma"
                else selection.protected_score(feature, sigma=sigma)
            )
            if (
                self.mr
                and self.mr.get("wick_rank")
                and a.minutes
                and mr.wick_detected(self.mr, a.minutes.flags)
            ):
                score /= 2
            scored.append((key, asset, -score, cost_key))
        costs = self._market_calculations.calculate(jobs)
        best: dict[str, tuple[float, Fraction, str, str]] = {}
        for key, asset, score, cost_key in scored:
            a = self.allocations[key]
            cost = costs[cost_key]
            if cost <= 0:
                a.wait = "invalid_grid"
                continue
            # score is already negated, including any legacy penalty. A stable
            # digest breaks exact MR ties at both asset and portfolio levels.
            tie = hashlib.sha256(key.encode()).hexdigest() if self.mr else key
            candidate = (score, cost, tie, key)
            if asset not in best or candidate < best[asset]:
                best[asset] = candidate
            a.wait = "outside_top"
        candidates = selection.rank_and_limit(
            best.values(),
            policy["top_k"],
            policy.get("one_per_venue", False),
            lambda row: (row[0], row[1], row[2]),
            lambda row: self.allocations[row[3]].market["venue"],
        )
        admitted: list[str] = []
        for rank, candidate_row in enumerate(candidates, 1):
            key = candidate_row[3]
            a = self.allocations[key]
            if self.mr and ranked_anchors:
                assert a.minutes is not None and a.context.rules is not None
                evidence = mr.cycle_inputs(
                    self.mr,
                    paths[a.market["asset"]],
                    a.minutes.flags,
                    rank=rank,
                    count=len(candidates),
                )
                policy_for_cost = a.context.profile.with_step(evidence["step"])
                if ranking_cost(policy_for_cost, a.context.rules, ranked_anchors[key]) <= 0:
                    a.wait = "invalid_grid"
                    continue
                a.state["mr_next"] = evidence
            admitted.append(key)
            a.selected, a.wait = True, "selected"
            if self.mr:
                a.mr_rank = rank
        if manage_orders:
            for key in self._keys():
                a = self.allocations[key]
                if not a.selected:
                    a.state.pop("planned_buy_head", None)
                    if self.mr:
                        a.state.pop("mr_rise", None)
                        a.state.pop("mr_replace", None)
                        a.state.pop("mr_open_lift", None)
                        a.state.pop("mr_unfunded", None)
                        if key in self.active_allocations and not (a.venue_exit or a.global_exit):
                            buys = [
                                o["id"]
                                for o in a.state["orders"]
                                if o["side"] == "buy" and not engine.terminal(o)
                            ]
                            if buys:
                                # Remember only the withdrawn tail, including
                                # BUYs that can still fill during cancellation.
                                a.state.setdefault("mr_withdrawn", buys)
                    self._withdraw_buys(key)
            if not self.mr:
                admitted.sort()  # Preserve the legacy non-MR admission convention.
            self._evaluate_ranked(admitted)

    def _evaluate_ranked(self, keys: list[str], working: WorkingOrders | None = None) -> None:
        """Price independent opening ladders together. Reserve serially in policy order."""
        jobs: dict[str, tuple[Any, ...]] = {}
        if not self.mr and len(keys) >= 32 and self._market_calculations.warm:
            for key in keys:
                a = self.allocations[key]
                c = a.context
                if (
                    a.selected
                    and not a.state["orders"]
                    and "archived_order_id" not in a.state
                    and not a.state["lots"]
                    and not a.state["sweep_full_grid_placed"]
                    and not a.state["reconcile_reason"]
                    and c.book
                    and not c.seed_at_ask
                    and c._grid_floor is None
                    and c.rules is not None
                    and c.buy_fee.currency == "QUOTE"
                ):
                    jobs[key] = (c.profile, c.rules, number(c.book["bid"]), c.buy_fee)
        prepared: dict[str, engine.PricedGrid | None] = {}
        if len(jobs) >= 32:
            quotes = self._market_calculations.parallel(engine.price_grid, list(jobs.values()))
            prepared = dict(zip(jobs, quotes, strict=True))
        for key in keys:
            quote = prepared.get(key)
            if quote is None:
                self._evaluate(key, ranked_tick=True, working=working)
                continue
            context = self.allocations[key].context
            context._priced_grid = quote
            try:
                self._evaluate(key, ranked_tick=True, working=working)
            finally:
                context._priced_grid = None

    def _exit(self, scope: str) -> None:
        self.cycles[scope].signals += 1
        for key in self._keys():
            a = self.allocations[key]
            venue = a.market["venue"]
            if (
                (scope != "*" and scope != venue)
                or a.global_exit
                or (scope != "*" and a.venue_exit)
            ):
                continue
            if not exposure(a.state):
                continue
            # A flat grid still owns its BUYs until cancellation is final.
            # Only inventory present at the signal belongs to its TP episode.
            member = not self.mr or bool(a.state["lots"])
            # Supervision also needs a deadline and floor for a late BUY fill.
            if (member or self.limits) and not a.first_exit_ms:
                a.first_exit_ms = self.now
                if self.limits and a.context.book:
                    a.exit_floor = money(number(a.context.book["bid"]) * self._exit_floor_factor)
            if a.venue_exit and a.exit_episode:
                old = self.cycles[venue]
                old.episodes[a.exit_episode].remove(key)
                if not old.episodes[a.exit_episode]:
                    del old.episodes[a.exit_episode]
                    old.superseded += 1
            a.exit_episode = self.cycles[scope].signals if member else 0
            if member:
                self.cycles[scope].episodes.setdefault(a.exit_episode, set()).add(key)
            a.global_exit, a.venue_exit = scope == "*", scope != "*"
            a.state.pop("planned_buy_head", None)
            for oid in [
                o["id"]
                for o in a.order_tail()
                if not engine.terminal(o) and not a.bindings[o["id"]]["attempted"]
            ]:
                self._cancel(key, oid)
            self._transition(
                key,
                engine.reduce(
                    a.state,
                    self._event(
                        a,
                        "control",
                        revision=a.state["control_revision"] + 1,
                        mode="portfolio_exit",
                    ),
                    a.context,
                ),
            )
            # Keep a working SELL when no exit order can be recorded.
            # Mandatory withdrawals and the exit deadline still take priority.
            if not self._exit_capacity(a):
                continue
            for o in a.order_tail():
                if o["side"] == "sell" and not engine.terminal(o):
                    self._cancel(key, o["id"])
        for name, cycle in self.cycles.items():
            if name != scope and scope != "*":
                continue
            cycle.peak = Fraction(0)
            for key, a in self.allocations.items():
                if name == "*" or name == a.market["venue"]:
                    realized = number(a.state["realized_pnl"])
                    if realized or key in cycle.baseline:
                        cycle.baseline[key] = realized

    def _exit_capacity(self, a: Allocation) -> bool:
        self._set_order_limit(a)
        if len(a.state["orders"]) >= a.context.order_limit:
            a.wait = engine.ORDER_HISTORY_FULL
        elif a.state["replacements"] >= a.context.max_replacements:
            a.wait = "exit_replacement_bound"
        else:
            return True
        return False

    def _exit_order(self, key: str) -> None:
        a = self.allocations[key]
        if a.retired or (not a.global_exit and not a.venue_exit):
            return
        c = a.context
        c.now_ms = self.now
        if a.state["reconcile_reason"]:
            return
        if not exposure(a.state):
            realized = number(a.state["realized_pnl"])
            self.cycles[a.market["venue"]].baseline[key] = realized
            if a.global_exit:
                self.cycles["*"].baseline[key] = realized
            if a.exit_episode:
                cycle = self.cycles["*" if a.global_exit else a.market["venue"]]
                cycle.episodes[a.exit_episode].remove(key)
                if not cycle.episodes[a.exit_episode]:
                    del cycle.episodes[a.exit_episode]
                    cycle.completed += 1
            a.exit_episode = a.first_exit_ms = 0
            a.exit_floor = "0"
            a.global_exit = a.venue_exit = False
            a.state["sweep_reseed"] = True
            a.state["sweep_full_grid_placed"] = False
            safe = copy.copy(c)
            safe.allow_new_exposure = False
            self._transition(
                key,
                engine.reduce(
                    a.state,
                    self._event(
                        a,
                        "control",
                        revision=a.state["control_revision"] + 1,
                        mode="active",
                    ),
                    safe,
                ),
            )
            return
        if self.limits and self.now - a.first_exit_ms >= self.limits["exit_timeout_ms"]:
            for o in list(a.order_tail()):
                if not engine.terminal(o) and not o["cancel_requested"] and not o["unknown"]:
                    self._cancel(key, o["id"])
            a.wait = "exit_deadline"
            return
        if not self._fixture_market(a.market):
            a.wait = "private_market_scope"
            return
        if self.now >= c.rules_change_ms or (self.limits and not a.market["eligible"]):
            a.wait = "market_rules_stale"
            return
        if not c.book or not c.fresh(c.book["observed_ms"]):
            a.wait = "exit_waiting_for_fresh_book"
            return
        rules = c.rules
        assert rules is not None
        owned = engine.owned_base(a.state)
        if owned <= 0:
            return
        amount = engine.fee_adjusted_sell_amount(owned, rules.amount_tick, c.sell_fee)
        if amount <= 0:
            a.wait = "owned_dust"
            return
        if self.limits or "bids" in c.book:
            if amount < rules.min_amount or number(c.book["bid"]) * amount < rules.min_cost:
                a.wait = "owned_dust"
                return
            if self.limits and a.exit_floor == "0":
                a.wait = "exit_missing_reference"
                return
            sweep = _liquidation(c, amount, number(a.exit_floor))
            if sweep is None:
                a.wait = "exit_depth_or_price_limit"
                return
            _, price = sweep
        else:
            price = rules.round(max(number(c.book["bid"]), rules.min_cost / amount), up=True)
        if not rules.fits(price, amount, max_amount=c.sell_max_amount):
            a.wait = "owned_dust"
            return
        if not self._exit_capacity(a):
            return
        working = [o for o in a.order_tail() if not engine.terminal(o)]
        for o in working:
            if (
                o["side"] == "sell"
                and self.now // 60000 > a.last_exit_price_ms // 60000
                and (
                    number(o["price"]) != price
                    or number(o["amount"]) - number(o["filled"]) != amount
                )
            ):
                self._cancel(key, o["id"])
        if working:
            return
        self._transition(key, engine._place_exit_owned(a.state, c, price, amount))
        a.state["replacements"] += 1
        a.last_exit_price_ms = self.now

    def _portfolio_values(
        self,
        items: Sequence[tuple[str, Allocation]],
        capture: list[tuple[str, Allocation]] | None,
        batch_marks: bool,
        *,
        observation_ms: int | None = None,
        working: WorkingOrders | None = None,
        book_batch: _BookValuation | None = None,
    ) -> dict[str, dict[str, Any]]:
        pending_marks: list[ScopedMark] | None = [] if batch_marks else None
        at = self.now if observation_ms is None else observation_ms
        totals: dict[str, dict[str, Any]] = {
            name: {
                "spent": engine.ZERO,
                "cash": engine.ZERO,
                "value": engine.ZERO,
                "fees": engine.ZERO,
                "complete": True,
                "certain": True,
                "positions": 0,
            }
            for name in self.cycles
        }
        global_baseline = self.cycles["*"].baseline
        global_adjustment = engine.ZERO
        venue_adjustments: dict[str, Fraction] = {}
        for key, a in items:
            if a.global_exit and not self.mr:
                if capture is not None:
                    capture.append((key, a))
                continue
            c, s = a.context, a.state
            if self._empty_basis(key, a):
                # A never-funded allocation contributes exact zero and no
                # uncertainty. Dormant PnL, baselines and order histories still
                # take the complete valuation path; no financial fact is cached.
                if capture is not None and a.venue_exit:
                    capture.append((key, a))
                continue
            if capture is not None:
                capture.append((key, a))
            if pending_marks is None and not self.mr:
                cash_change, principal = _basis(s)
            checked = working.get(key) if working else None
            certain = not s["reconcile_reason"] and all(
                (checked is None and engine.terminal(o))
                or (
                    not o["unknown"] and (not a.bindings[o["id"]]["attempted"] or o["acknowledged"])
                )
                for o in (a.order_tail() if checked is None else checked)
            )
            lots = s["lots"]
            owned = (
                exact_number(lots[0]["quantity"])
                if len(lots) == 1 and type(lots[0]["quantity"]) is str
                else engine.owned_base(s)
            )
            has_position = owned > 0
            marked = bool(
                has_position
                and c.book
                and at < c.rules_change_ms
                and c.book["observed_ms"] <= at <= self._book_deadline(c, c.book["observed_ms"])
            )
            price = engine.ZERO
            amount = None
            dust = False
            if marked:
                assert c.book is not None and c.rules is not None
                price = number(c.book["bid"])
                if self.mr and "bids" in c.book and not self.limits:
                    amount = engine.fee_adjusted_sell_amount(owned, c.rules.amount_tick, c.sell_fee)
                    dust = (
                        not amount
                        or amount < c.rules.min_amount
                        or (amount * c.rules.round(price) < c.rules.min_cost)
                    )
                if self.limits or ("bids" in c.book and not dust):
                    # Several quotes for one market can occur in one batch.
                    # Share the depth result only for this exact observation.
                    mark = (
                        self._current_mark(key, a, owned)
                        if self.limits and observation_ms is None
                        else self._executable_mark(
                            a, owned, observation_ms=observation_ms, amount=amount
                        )
                    )
                    marked = mark is not None
                    if mark is not None:
                        price, amount = mark
            if self.limits:
                a.valuation_wait = "" if marked or not has_position else "valuation_unavailable"
            scope = "*" if a.venue_exit and not self.mr else a.market["venue"]
            # Group common values once per venue. The global cycle also includes
            # positions already exiting their venue and has its own baseline.
            total = totals[scope]
            total["certain"] = bool(total["certain"] and certain)
            if self.mr:
                # Absolute equity includes inventory in older exits exactly
                # once. Only an eligible new member can start another exit.
                cash, principal = _basis(s)
                total["cash"] += cash
                # A pending venue SELL is still eligible for global takeover.
                # Neither old exit can establish the next peak in its own scope.
                active = totals["*" if a.venue_exit else scope]
                if not a.global_exit:
                    active["spent"] += principal
                if not has_position:
                    continue
                if (
                    not marked
                    or not c.rules
                    or not 0 <= at - a.market["observed_ms"] <= self.config["rules_age_ms"]
                ):
                    total["complete"] = False
                    continue
                if amount is None:
                    amount = engine.fee_adjusted_sell_amount(owned, c.rules.amount_tick, c.sell_fee)
                offer = bool(amount and not a.retired and a.market["eligible"])
                if offer and c.book and "bids" in c.book:
                    # The executable depth path already validated the actual
                    # marginal LIMIT. An unpriced remainder cannot qualify.
                    offer = not dust
                elif offer:
                    limit = c.rules.round(max(price, c.rules.min_cost / amount), up=True)
                    offer = c.rules.fits(limit, amount, max_amount=c.sell_max_amount)
                if offer and not a.global_exit:
                    active["positions"] += 1
                net = _mr_net_value(a, owned, amount, price, offer)
                total["value"] += net
                if book_batch is not None:
                    book_batch.net[key] = net
                    book_batch.until = min(book_batch.until, self._mark_deadline(a))
                continue
            baseline = global_baseline.get(key)
            if baseline:
                global_adjustment -= baseline
            if scope != "*":
                baseline = self.cycles[scope].baseline.get(key)
                if baseline:
                    venue_adjustments[scope] = venue_adjustments.get(scope, engine.ZERO) - baseline
            if has_position:
                total["positions"] += 1
                if not marked:
                    total["complete"] = False
            if marked:
                assert c.book is not None and c.rules is not None
                job: MarkInput = (
                    (owned, c.rules.amount_tick, c.sell_fee, price)
                    if amount is None
                    else (amount, None, c.sell_fee, price)
                )
                if pending_marks is not None:
                    pending_marks.append(
                        (scope, job, s["realized_pnl"], s["position_cost"], s["position_principal"])
                    )
                    continue
                # Cache only the arithmetic for these exact inputs. Quote and
                # depth checks above still use the current observation.
                prior_mark = a.mark_arithmetic
                if prior_mark is None or prior_mark[0] != job:
                    prior_mark = job, _mark(*job)
                    a.mark_arithmetic = prior_mark
                value, fees = prior_mark[1]
                if value:
                    total["value"] += value
                if fees:
                    total["fees"] += fees
            if pending_marks is not None:
                # Unmarked positions still contribute principal and current cash.
                cash_change, principal = _basis(s)
            if cash_change:
                total["cash"] += cash_change
            if principal:
                total["spent"] += principal
        if pending_marks:
            if len(pending_marks) >= self._parallel_mark_minimum:
                width = (len(pending_marks) + 15) // 16
                chunks = [
                    (pending_marks[i : i + width],) for i in range(0, len(pending_marks), width)
                ]
                parts = self._market_calculations.parallel(_mark_totals, chunks)
                require(len(parts) == len(chunks), "incomplete portfolio mark batches")
            else:
                parts = [_mark_totals(pending_marks)]
            for part in parts:
                for scope, (cash, spent, value, fees) in part.items():
                    totals[scope]["cash"] += cash
                    totals[scope]["spent"] += spent
                    totals[scope]["value"] += value
                    totals[scope]["fees"] += fees
        global_total = totals["*"]
        for scope, total in totals.items():
            if scope == "*":
                continue
            for measure in ("spent", "cash", "value", "fees", "positions"):
                if total[measure]:
                    global_total[measure] += total[measure]
            global_total["certain"] = global_total["certain"] and total["certain"]
            global_total["complete"] = global_total["complete"] and total["complete"]
            if scope in venue_adjustments and not self.mr:
                total["cash"] += venue_adjustments[scope]
        if global_adjustment and not self.mr:
            global_total["cash"] += global_adjustment
        return totals

    def _mr_target(self, name: str, total: dict[str, Any]) -> bool:
        cycle = self.cycles[name]
        target = self.global_target if name == "*" else self.venue_target
        equity = self.initial[name] + total["cash"] + total["value"] - total["fees"]
        total["equity"] = equity
        return bool(
            total["certain"]
            and total["complete"]
            and total["positions"]
            and cycle.reference > 0
            and equity >= cycle.reference * (1 + target)
        )

    def _confirmation_values(
        self, a: Allocation, at: int, batch: _BookValuation | None
    ) -> dict[str, dict[str, Any]]:
        # Every intermediate bid can veto a pending TP. Inside one books call,
        # holdings, rules, order certainty and scope membership cannot change.
        # A complete supervised mark always covers the same sellable quantity.
        key = a.market["id"]
        if (
            batch is not None
            and batch.totals is not None
            and at <= batch.until
            and key in batch.net
        ):
            batch.at = max(at, batch.at)
            old = batch.net[key]
            current = self._portfolio_values(
                ((key, a),), None, False, observation_ms=batch.at, book_batch=batch
            )
            if current["*"]["complete"]:
                delta = batch.net[key] - old
                for scope in ("*", a.market["venue"]):
                    batch.totals[scope]["value"] += delta
                return batch.totals

        # Quotes across markets can arrive out of order. Value only received
        # books at the latest observed time, including after any expiry.
        at = max(at, self.now)
        for held_key in self.active_allocations:
            held = self.allocations[held_key]
            if held.state["lots"] and held.context.book:
                at = max(at, held.context.book["observed_ms"])
        if batch is not None:
            batch.at, batch.until = at, MAX_TIMESTAMP_MS
            batch.net.clear()
        totals = self._portfolio_values(
            self._items(), None, False, observation_ms=at, book_batch=batch
        )
        if batch is not None:
            batch.totals = totals if totals["*"]["complete"] else None
        return totals

    def _observe_mr_book(
        self, a: Allocation, bid: Fraction, at: int, batch: _BookValuation | None
    ) -> None:
        """An intervening quote can lower or interrupt a hold, never send an order."""
        s, c = a.state, a.context
        rise = s.get("mr_rise")
        pending = s.get("mr_open_lift")
        if s["lots"] and (rise or pending):
            sell = engine._active_sell(s, a.order_start)
            if (
                not sell
                or bid >= number(sell["price"])
                or (pending and bid < number(pending["anchor"]))
            ):
                s.pop("mr_rise", None)
                s.pop("mr_open_lift", None)
            elif rise and bid < number(rise["low"]):
                buys = [o for o in a.order_tail() if o["side"] == "buy" and not engine.terminal(o)]
                if self._improves_tail(a, bid, buys):
                    rise["low"] = money(bid)
                else:
                    s.pop("mr_rise")
        elif rise and bid < number(rise["low"]):
            head = max(
                (number(o["price"]) for o in a.order_tail() if not engine.terminal(o)),
                default=None,
            )
            ratio = c.profile.with_step(s["mr_cycle"]["step"]).ratio
            if head is None or not c.rules or c.rules.round(bid * ratio) <= head:
                s.pop("mr_rise")
            else:
                rise["low"] = money(bid)
        if not s["lots"]:
            return
        scopes = ("*", a.market["venue"])
        if not any(self.cycles[name].since is not None for name in scopes):
            if batch is not None:
                batch.totals = None
            return
        totals = self._confirmation_values(a, at, batch)
        for name in scopes:
            cycle = self.cycles[name]
            if cycle.since is not None and not self._mr_target(name, totals[name]):
                cycle.since = None

    def _portfolio(
        self,
        tick_items: Sequence[tuple[str, Allocation]] | None = None,
        working: WorkingOrders | None = None,
    ) -> list[str]:
        if self.emergency:
            return []
        if self._ack_changes is not None and self._ack_portfolio_items == ():
            return []
        items = tick_items if tick_items is not None else self._ack_portfolio_items
        if items is None:
            items = self._items()
        capture: list[tuple[str, Allocation]] | None = (
            [] if self._ack_changes is not None and self._ack_portfolio_items is None else None
        )
        # The writer owns this timestamp and all observations through valuation.
        batch_marks = (
            self._market_calculations.warm
            and len(self.active_allocations) >= self._parallel_mark_minimum
        )
        try:
            totals = self._portfolio_values(items, capture, batch_marks, working=working)
        except (ArithmeticError, AssertionError, KeyError, TypeError, ValueError):
            if batch_marks:
                # Neither path changes the ledger. Recover the first refusal in
                # market order if deferred validation surfaced a later error.
                self._portfolio_values(items, None, False)
            raise
        reached = []
        pending_threshold = False
        for name, cycle in sorted(self.cycles.items()):
            total = totals[name]
            cycle.peak = max(cycle.peak, total["spent"])
            if self.mr:
                if self._mr_target(name, total):
                    if cycle.since is None:
                        cycle.since = self.now
                    if self.now - cycle.since >= self.mr["confirm_minutes"] * mr.MINUTE:
                        reached.append(name)
                else:
                    cycle.since = None
                continue
            target = self.global_target if name == "*" else self.venue_target
            # Live valuation needs all owned marks. A simulator's missing mark
            # cannot become an implicit zero-price live liquidation estimate.
            if (
                (total["certain"] or self._ack_changes is not None)
                and total["complete"]
                and total["positions"]
                and target > 0
                and cycle.peak > 0
                and total["cash"] + total["value"] - total["fees"] >= cycle.peak * target
            ):
                if total["certain"]:
                    reached.append(name)
                else:
                    pending_threshold = True
        for name in ["*"] if "*" in reached else reached:
            if self.mr:
                for scope, clock in self.cycles.items():
                    if name == "*" or name == scope:
                        clock.reference = totals[scope]["equity"]
                        clock.since = None
            self._exit(name)
        changed = []
        for key, allocation in items:
            if allocation.global_exit or allocation.venue_exit:
                # Include the row before completion can clear its exit flags.
                changed.append(key)
                self._exit_order(key)
        if (
            not self.mr
            and self._ack_changes is not None
            and not changed
            and not reached
            and not pending_threshold
        ):
            # In this exclusive zero-fill group only order certainty can
            # change the trigger. Books, time, lots, PnL and updated peaks
            # stay fixed. Skip only if even full certainty could not trigger
            # a TP and no existing exit needs supervision.
            self._ack_portfolio_items = ()
        elif capture is not None:
            # Only references survive within this exclusive OPEN group. Every
            # included financial value/check is recomputed after every report.
            self._ack_portfolio_items = tuple(capture)
        return changed

    def _advance_clock(self, at: int) -> None:
        require(at >= self.now, "runtime clock regression")
        if self.mr and at - self.now > self.config["book_age_ms"]:
            # A gap in the decision feed is not a confirmed empty minute.
            for cycle in self.cycles.values():
                cycle.since = None
            for key in self.active_allocations:
                self.allocations[key].state.pop("mr_rise", None)
                self.allocations[key].state.pop("mr_open_lift", None)
        # A duplicate or slow tick must never extend the lifetime of a quote.
        offset = at - time.monotonic_ns() // 1_000_000
        if self._clock_anchor is None or offset > self._clock_anchor:
            self._clock_anchor = offset
        self.now = at

    def _dispatch_time(self) -> int:
        require(self._clock_anchor is not None, "fresh tick required after restart")
        assert self._clock_anchor is not None
        return max(self.now, self._clock_anchor + time.monotonic_ns() // 1_000_000)

    def _checked_dispatch(
        self,
        cid: str,
        *,
        attempted: bool = False,
        emergency_at: int | None = None,
        include_deadline: bool = False,
    ) -> tuple[dict[str, Any], int]:
        deadline_ms: int | None = None
        if self.recovery:
            require(
                bool(self.limits) and cid in self.commands,
                "dispatch requires running reconciled runtime",
            )
            pending = self.commands[cid]
            if attempted:
                emergency_at = self._emergency_evidence.get(cid)
            at = self.cancel_evidence.get(pending["venue"])
            if self.emergency and emergency_at is not None:
                at = emergency_at
            elif (pending["market"], pending["order_id"]) not in self.observed:
                at = None
            require(
                pending["kind"] == "Cancel"
                and at is not None
                and 0 <= self._dispatch_time() - at <= self.config["supervision"]["account_age_ms"],
                "fresh independent cancellation proof required",
            )
            if include_deadline:
                assert at is not None
                deadline_ms = at + self.config["supervision"]["account_age_ms"]
        command = self.commands[cid]
        require(
            command["venue"] not in self.fixture_venues
            or command["venue"] in self._fixture_senders,
            "read-only response fixture",
        )
        require(
            (self.running or (self.limits is not None and command["kind"] == "Cancel")),
            "dispatch requires running reconciled runtime",
        )
        require(
            command["status"] == ("attempted" if attempted else "queued"),
            "attempt already recorded; reconcile instead of resending",
        )
        a = self.allocations[command["market"]]
        owned = order(a.state, command["order_id"])
        binding = a.bindings[owned["id"]]
        require(
            not engine.terminal(owned)
            and not owned["unknown"]
            and owned["market_generation"] == command["generation"],
            "stale or uncertain order command",
        )
        if command["kind"] == "PlaceLimit":
            require(self._fixture_market(command), "market outside private account scope")
            require(
                binding["attempted"] is attempted and not a.state["reconcile_reason"],
                "placement is already attempted or held",
            )
            if owned["side"] == "buy":
                sell = engine._active_sell(a.state, a.order_start)
                require(
                    not sell or number(owned["price"]) < number(sell["price"]),
                    "awaiting replacement of own SELL",
                )
            else:
                require(
                    (owned["role"] != "take_profit" or not a.state["sell_dirty"])
                    and engine.highest_buy(a.state, a.order_start) < number(owned["price"]),
                    "SELL requires repricing before send",
                )
            rules_at = a.market["observed_ms"]
            send_at = self._dispatch_time()
            require(not self.emergency and not a.retired, "placement suspended")
            if self.limits:
                require(
                    self.account_checked_ms is not None
                    and 0 <= send_at - self.account_checked_ms <= self.limits["account_age_ms"],
                    "fresh account reconciliation required",
                )
                require(a.market.get("product_verified") is True, "unverified product")
                if owned["side"] == "buy":
                    require(self._can_buy(send_at), "portfolio valuation or selection incomplete")
            require(
                a.market["eligible"]
                and not command.get("expired_rules")
                and send_at < a.context.rules_change_ms
                and rules_at <= self.now
                and send_at - rules_at <= self.config["rules_age_ms"],
                "fresh market rules required before send",
            )
            require(
                owned["side"] != "buy"
                or (
                    a.selected
                    and (not self.mr or self._can_buy(send_at))
                    and not self.buy_paused
                    and not a.buy_exclusion
                    and not a.global_exit
                    and not a.venue_exit
                ),
                "BUY selection was revoked",
            )
            a.context.now_ms = self.now
            if a.market.get("reference_kind"):
                require(
                    0 < a.context.limit_reference_ms <= send_at <= a.context.reference_deadline,
                    "expired price reference",
                )
            a.context.validate_limit(
                number(owned["price"]), number(owned["amount"]), owned["side"] == "buy"
            )
            require(
                bool(
                    a.context.book
                    and a.context.fresh(a.context.book["observed_ms"])
                    and send_at - a.context.book["observed_ms"] <= a.context.max_source_age_ms
                ),
                "fresh book required before send",
            )
            if owned["side"] == "buy":
                assert a.context.book is not None
                bid, ask = number(a.context.book["bid"]), number(a.context.book["ask"])
                require(
                    engine.spread_ok(bid, ask, a.context.max_spread),
                    "BUY spread exceeds configured limit before send",
                )
                require(
                    not self.mr or number(owned["price"]) < bid,
                    "MR BUY must remain below the bid before send",
                )
            elif self.limits and owned["role"] == "portfolio_exit":
                require(send_at - a.first_exit_ms < self.limits["exit_timeout_ms"], "exit deadline")
                price = number(owned["price"])
                require(
                    price >= number(a.exit_floor)
                    and _liquidation(a.context, number(owned["amount"]), price) is not None,
                    "exit depth or price limit",
                )
            if include_deadline:
                assert a.context.book is not None
                deadline_ms = min(
                    rules_at + self.config["rules_age_ms"],
                    a.context.rules_change_ms - 1,
                    a.context.book["observed_ms"] + a.context.max_source_age_ms,
                )
                if a.market.get("reference_kind"):
                    deadline_ms = min(deadline_ms, a.context.reference_deadline)
                if self.limits:
                    assert self.account_checked_ms is not None
                    deadline_ms = min(
                        deadline_ms, self.account_checked_ms + self.limits["account_age_ms"]
                    )
                    if owned["role"] == "portfolio_exit" and owned["side"] == "sell":
                        deadline_ms = min(
                            deadline_ms, a.first_exit_ms + self.limits["exit_timeout_ms"] - 1
                        )
                if owned["side"] == "buy":
                    if self._buy_deadline is not None:
                        deadline_ms = min(deadline_ms, self._buy_deadline)
                    elif self.mr:
                        deadline_ms = min(
                            deadline_ms, (self.selection_epoch + 1) * self.review_width - 1
                        )
        else:
            require(
                binding["external_id"] is not None and binding["cancel_attempted"] is attempted,
                "cancellation identity missing or already attempted",
            )
            if command["venue"] in self._fixture_senders and not self.recovery:
                at = self.cancel_evidence.get(command["venue"])
                require(
                    self.limits is not None
                    and at is not None
                    and (command["market"], command["order_id"]) in self.observed
                    and 0 <= self._dispatch_time() - at <= self.limits["account_age_ms"],
                    "fresh private cancellation proof required",
                )
                if include_deadline:
                    assert at is not None and self.limits is not None
                    deadline_ms = at + self.limits["account_age_ms"]
        if deadline_ms is None:
            return command, 2**63 - 1
        # _dispatch_time uses whole milliseconds and inclusive freshness.
        # Send only before the first monotonic nanosecond of the expired ms.
        assert self._clock_anchor is not None
        return command, (deadline_ms - self._clock_anchor + 1) * 1_000_000

    def _mark_attempted(self, command: dict[str, Any]) -> None:
        binding = self.allocations[command["market"]].bindings[command["order_id"]]
        if command["kind"] == "PlaceLimit":
            binding["attempted"] = True
        else:
            binding["cancel_attempted"] = True
            command["external_id"] = binding["external_id"]
        command["status"] = "attempted"
        self.changed_commands.add(command["id"])

    def _commit_attempts(self, request: dict[str, Any], commands: Sequence[dict[str, Any]]) -> None:
        # Admission changes binding flags and command status. Order terms and
        # financial rows remain as durably committed before the attempt.
        bindings: dict[str, list[int]] = {}
        for command in commands:
            self._mark_attempted(command)
            bindings.setdefault(command["market"], []).append(command["order_id"])
        self._commit(request, list(bindings), changed_bindings=bindings)

    def _dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        command, _ = self._checked_dispatch(identifier(request, "id"))
        self._commit_attempts(request, [command])
        return dict(command)

    def _emergency_open(self, page: dict[str, Any], ids: list[str]) -> int:
        """Check only already-bound open orders against a fresh invented venue page."""
        from grid.exchange.pagination import PAGE_SIZE
        from grid.live.paper import wire_id

        rows = page["rows"]
        require(
            self.limits is not None
            and self.emergency
            and self.recovery
            and not self.running
            and page["source"] == "synthetic_account"
            and page["venue"] not in self.fixture_venues
            and isinstance(rows, list)
            and 0 < len(rows) <= PAGE_SIZE,
            "emergency withdrawal requires an independent open page",
        )
        by_id = {identifier(row, "id"): row for row in rows}
        require(
            len(by_id) == len(rows) == len({identifier(row, "clientOrderId") for row in rows}),
            "ambiguous emergency order identity",
        )
        for cid in ids:
            cmd = self.commands[cid]
            key, oid = cmd["market"], cmd["order_id"]
            a = self.allocations[key]
            binding = a.bindings[oid]
            owned = order(a.state, oid)
            external = binding["external_id"]
            row = by_id[external]
            client = wire_id(cmd["venue"], binding["client_id"])
            filled, amount = number(row["filled"]), number(owned["amount"])
            require(
                cmd["kind"] == "Cancel"
                and owned["acknowledged"]
                and owned["cancel_requested"]
                and binding["attempted"]
                and self._external_owner(a, external) == (key, oid)
                and (page["venue"], page["account"]) == (cmd["venue"], cmd["account"])
                and cmd["external_id"] == external
                and row["clientOrderId"] == client
                and row.get("client_id") in (None, client)
                and row["status"] == "open"
                and row["symbol"] == cmd["symbol"]
                and row.get("raw_id", "") == cmd.get("raw_id", "")
                and row["side"] == owned["side"]
                and row["type"] == "limit"
                and row.get("order_type") in (None, "limit")
                and number(row["price"]) == number(owned["price"])
                and number(row["amount"]) == amount
                and number(owned["filled"]) <= filled < amount
                and (row.get("remaining") is None or number(row["remaining"]) == amount - filled),
                "emergency order evidence mismatch",
            )
        return integer(page["observed_ms"])

    def _dispatch_batch(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        ids = request["ids"]
        require(
            isinstance(ids, list)
            and 1 <= len(ids) <= (MAX_PAPER_BATCH if self.limits else MAX_ORDER_BATCH),
            "bounded order batch required",
        )
        ids = [identifier({"id": cid}, "id") for cid in ids]
        require(len(ids) == len(set(ids)), "duplicate order command in batch")
        try:
            emergency_at = (
                self._emergency_open(request["emergency_open"], ids)
                if "emergency_open" in request
                else None
            )
            commands = [self._checked_dispatch(cid, emergency_at=emergency_at)[0] for cid in ids]
        except (KeyError, ValueError, TypeError, ArithmeticError):
            if not self.limits:
                raise
            if self.emergency or "emergency_open" in request:
                # The withdrawal was refused before an attempt. Keep the
                # independent evidence already held for healthy venues.
                return []
            # Markets or controls can move while the guarded SDK formats a batch.
            self._hold("batch eligibility changed before admission")
            return []
        require(
            type(request.get("zero_fill_only", False)) is bool, "invalid batch fill restriction"
        )
        if request.get("zero_fill_only", False):
            require(
                all(
                    number(order(self.allocations[c["market"]].state, c["order_id"])["filled"]) == 0
                    for c in commands
                ),
                "offline batch requires zero committed fills",
            )
        require(
            len({(c["market"], c["order_id"]) for c in commands}) == len(commands),
            "conflicting commands for one order",
        )
        # Every member passes the same dispatch checks before any attempt is
        # marked. A single durable commit precedes all transport side effects.
        self._commit_attempts(request, commands)
        if emergency_at is not None:
            self._emergency_evidence.update(dict.fromkeys(ids, emergency_at))
        if self.limits:
            self._last_venue = commands[-1]["venue"]
        return [dict(c) for c in commands]

    def _trade_key(self, market: dict[str, Any], trade: str) -> str:
        return identity(["fill", market["venue"], market["account"], market["symbol"], trade])

    def _external_owner(self, a: Allocation, external: str) -> tuple[str, int] | None:
        return self.external_orders.get((a.market["venue"], a.market["account"], external))

    def _past_order_history(self, a: Allocation, oid: int, at: int) -> bool:
        # Use the later durable finality time rather than order creation.
        # HTX stamps only complete native cancellation results.
        venue = a.market["venue"]
        binding = a.bindings[oid]
        retention: int | None
        if venue == "bitfinex":
            retention = 14 * DAY
        elif venue == "htx":
            retention = htx_history.CANCEL_RETENTION_MS
        elif venue == "kucoin":
            retention = kucoin_history.TERMINAL_RETENTION_MS.get(binding.get("final_status", ""))
        else:
            return False
        if retention is None:
            return False
        closed = binding.get("final_ms")
        return (
            type(closed) is int
            and 0 < closed < at - retention
            and binding["attempted"] is True
            and binding["external_id"] is not None
            and not binding["cancel_attempted"]
            and (a.market["id"], oid) not in self._by_order
        )

    def _bind_external(self, a: Allocation, oid: int, external: str) -> None:
        owner = (a.market["id"], oid)
        require(
            self._external_owner(a, external) in (None, owner), "duplicate external order claim"
        )
        # Exact immutable bindings persist after terminal orders. This index is
        # rebuilt from those bindings on replay; it holds no order status/money.
        self.external_orders[(a.market["venue"], a.market["account"], external)] = owner

    def _observations(
        self,
        request: dict[str, Any],
        *,
        prior_quote_reserve: Fraction | None = None,
        settlement: dict[str, Any] | None = None,
        account_preflight: bool = False,
    ) -> Fraction | None:
        grouped = settlement is not None
        account_preflight = grouped or account_preflight
        if account_preflight:
            require(self.recovery and self.limits is not None, "account preflight required")
        key = identifier(request, "market")
        a = self.allocations[key]
        c = a.context
        c.now_ms = self.now
        oid = integer(request["order_id"])
        owned = order(a.state, oid)
        binding = a.bindings[oid]
        require(binding["attempted"] is True, "observation cannot adopt an unattempted order")
        if request.get("client_id") is not None:
            require(
                request["client_id"] == binding["client_id"], "unknown supplied client identity"
            )
        else:
            require(
                binding["external_id"] is not None,
                "first binding requires exact returned client identity",
            )
        external = identifier(request, "external_id")
        require(binding["external_id"] in (None, external), "external order identity conflict")
        require(
            self._external_owner(a, external) in (None, (key, oid)),
            "duplicate external order claim",
        )
        for field_, expected in {
            "symbol": a.market["symbol"],
            "side": owned["side"],
            "order_type": "limit",
        }.items():
            if request.get(field_) is not None:
                require(request[field_] == expected, "observed immutable order terms conflict")
        for field_ in ("amount", "price"):
            if field_ in request:
                require(
                    number(request[field_]) == number(owned[field_]), f"observed {field_} conflicts"
                )
        cumulative = number(request["filled"])
        require(
            number(owned["filled"]) <= cumulative <= number(owned["amount"]),
            "invalid or regressing cumulative quantity",
        )
        status = request["status"]
        require(
            status in ("open", "closed", "canceled", "expired", "rejected"), "unknown order status"
        )
        require(type(request["complete"]) is bool, "explicit reconciliation completeness required")
        if engine.terminal(owned):
            require(
                status != "open" and cumulative == number(owned["filled"]),
                "current snapshot contradicts terminal order",
            )
        trades = request["trades"]
        require(
            isinstance(trades, list) and len(trades) <= 1000, "bounded trade observation required"
        )
        fresh: list[tuple[dict[str, Any], dict[str, Any]]] = []
        ids: set[str] = set()
        added = Fraction(0)
        order_ms = binding.get("position", 0)
        watermark: FillTime = (
            (order_ms, None)
            if order_ms > a.last_fill_ms
            else (a.last_fill_ms, a.last_fill_sub_ms_ns)
        )
        for trade in trades:
            tid = identifier(trade, "id")
            require(tid not in ids, "duplicate trade in observation")
            ids.add(tid)
            require(
                trade["order"] == external and trade["symbol"] == a.market["symbol"],
                "unowned trade observation",
            )
            for field_, expected in {
                "side": owned["side"],
                "type": "limit",
                "order_type": "limit",
            }.items():
                if trade.get(field_) is not None:
                    require(trade[field_] == expected, "observed trade terms conflict")
            canonical = dict(trade)
            canonical.pop("received_ms", None)
            if not grouped:
                saved = self.store.lookup(self._trade_key(a.market, tid))
                if saved is not None:
                    require(saved["input"]["trade"] == canonical, "conflicting durable trade")
                    continue
            at, sub = stamp = fill_time(trade)
            require(
                "sub_ms_ns" not in trade
                or (sub is not None and account_preflight and a.market["venue"] == "gate"),
                "unproven fractional fill time",
            )
            require(
                at <= self.now and follows_fill(stamp, watermark),
                "missing, tied or regressing fill ordering",
            )
            amount, price = number(trade["amount"]), number(trade["price"])
            if "cost" in trade:
                require(number(trade["cost"]) == amount * price, "trade cost conflicts")
            require(
                isinstance(trade["fees"], list) and 0 < len(trade["fees"]) <= 16,
                "actual fee settlement required",
            )
            fees = []
            for raw in trade["fees"]:
                currency = identifier(raw, "currency")
                currency = (
                    "BASE"
                    if currency == a.market["base"]
                    else ("QUOTE" if currency == "USDT" else currency)
                )
                fees.append(
                    {
                        "currency": currency,
                        "amount": money(number(raw["cost"])),
                        "quote_value": money(number(raw["quote_value"]))
                        if "quote_value" in raw
                        else None,
                    }
                )
            event = self._event(
                a,
                "fill",
                trade_id=tid,
                order_id=oid,
                amount=money(amount),
                price=money(price),
                fees=fees,
            )
            added += amount
            fresh.append((canonical, event))
        require(
            number(owned["filled"]) + added == cumulative,
            "identified trades do not explain cumulative fill",
        )
        if len(fresh) > 1:
            fresh.sort(key=lambda item: fill_sort_key(fill_time(item[0])))
            previous = fill_time(fresh[0][0])
            for raw, _ in fresh[1:]:
                stamp = fill_time(raw)
                require(follows_fill(stamp, previous), "tied fill ordering")
                previous = stamp
        if (
            owned["side"] == "sell"
            and not engine.terminal(owned)
            and cumulative == number(owned["amount"])
        ):
            for buy_id in [
                o["id"]
                for o in a.order_tail()
                if o["side"] == "buy"
                and not engine.terminal(o)
                and not a.bindings[o["id"]]["attempted"]
            ]:
                self._cancel(key, buy_id)
        account = pool(a.market)
        borrowed = self.funds[account]
        a.state["quote_cash"] = money(number(a.state["quote_cash"]) + borrowed)
        self.funds[account] = engine.ZERO
        safe = copy.copy(c)
        safe.allow_new_exposure, safe.book = False, None
        # Individually durable fills need preflight of the entire observation
        # before publishing its first prefix. A complete account group instead
        # has a single commit point after all reducers have accepted.
        candidate = a.state
        if fresh and not grouped:
            candidate = _copy_committed(a.state)
            for _, event in fresh:
                result = engine._reduce_owned(candidate, event, safe, order_start=a.order_start)
                require(result.accepted, "fill validation refused")
                candidate = result.state
        normalized = (
            "filled" if status == "closed" else ("canceled" if status == "expired" else status)
        )
        report = self._event(
            a,
            "report",
            order_id=oid,
            status=normalized,
            cumulative=money(cumulative),
            reconciled=request["complete"],
        )
        fill_reserve = None
        if settlement is not None:
            for raw, event in fresh:
                trade_key = self._trade_key(a.market, event["trade_id"])
                require(trade_key not in settlement, "duplicate settlement receipt")
                result = engine._reduce_owned(a.state, event, safe, order_start=a.order_start)
                require(result.accepted, "fill validation refused")
                fill_reserve = self._transition(key, result, borrowed)
                borrowed = engine.ZERO
                a.last_fill_ms, a.last_fill_sub_ms_ns = fill_time(raw)
                binding["position"] = a.last_fill_ms
                settlement[trade_key] = {"type": "fill", "market": key, "trade": raw}
            candidate = a.state
        if grouped or fresh or self._ack_changes is not None:
            validated_report = engine._reduce_owned(
                candidate,
                report,
                safe,
                order_start=a.order_start,
                checked_quote_reserve=fill_reserve,
            )
        else:
            validated_report = engine.reduce(candidate, report, safe)
        require(validated_report.accepted, "order report validation refused")
        if prior_quote_reserve is not None and validated_report.state is a.state:
            # Adjacent complete zero-fill OPEN reports change only acknowledgement
            # flags; their bookless planning cannot change reserved quantities.
            require(self._ack_changes is not None, "group-local reservation proof required")
            validated_report.checked_quote_reserve = prior_quote_reserve
        binding["external_id"] = external
        self._bind_external(a, oid, external)
        verified_final = status if request["complete"] and status != "open" else None
        if a.market["venue"] == "htx" and (
            verified_final != "canceled" or cumulative >= number(owned["amount"])
        ):
            verified_final = None
        if fresh and not grouped:
            for raw, event in fresh:
                borrowed += self.funds[account]
                a.state["quote_cash"] = money(number(a.state["quote_cash"]) + self.funds[account])
                self.funds[account] = engine.ZERO
                self._transition(
                    key,
                    engine._reduce_owned(a.state, event, safe, order_start=a.order_start),
                    borrowed,
                )
                borrowed = engine.ZERO
                a.last_fill_ms, a.last_fill_sub_ms_ns = fill_time(raw)
                binding["position"] = a.last_fill_ms
                # A crash after this receipt must not leave a full fill
                # with an outstanding placement or cancellation command.
                if engine.terminal(engine._order(a.state, oid)):
                    self._remove_commands(key, oid, final=True, verified_final=verified_final)
                self._commit(
                    {"type": "fill", "market": key, "trade": raw},
                    [key],
                    self._trade_key(a.market, event["trade_id"]),
                )
            # Each prior fill released cash, so use the actual post-fill state.
            validated_report = engine._reduce_owned(
                a.state, report, safe, order_start=a.order_start
            )
        checked_quote_reserve: Fraction | None = self._transition(key, validated_report, borrowed)
        final = engine.terminal(engine._order(a.state, oid))
        self._remove_commands(key, oid, final=final, verified_final=verified_final)
        if not grouped:
            self._commit(request, [key])
        self.observed.add((key, oid))
        if self.recovery and self._ack_changes is not None:
            # Bookless OPEN acknowledgements cannot change any reservation.
            return checked_quote_reserve
        if not self.recovery:
            if self._ack_changes is None:
                self._evaluate(key)
            else:
                # This exclusive group admits only zero-fill OPEN reports.
                # Reuse the current reserve until evaluation changes orders.
                checked_quote_reserve = self._evaluate(
                    key, checked_quote_reserve=checked_quote_reserve
                )
            evaluated_state = a.state
            changed = self._portfolio()
            self._commit({"type": "advance_after_observation"}, [key, *changed])
            if self._ack_changes is not None and key not in changed and a.state is evaluated_state:
                return checked_quote_reserve
        return None

    def _settle_reports(self, reports: list[dict[str, Any]]) -> None:
        """Publish ordered, preflighted account changes under the recovery hold."""
        # Keep the original single-fill crash boundary for isolated observations.
        if len(reports) == 1 and reports[0]["trades"]:
            self._observations(reports[0], account_preflight=True)
            return
        receipts: dict[str, Any] = {}
        for report in reports:
            # plan() emits one report per new execution, in proven order.
            require(len(report["trades"]) <= 1, "invalid settlement report")
            self._observations(report, settlement=receipts)
        self._commit(
            {"type": "account_reports", "reports": reports},
            [report["market"] for report in reports],
            fill_receipts=receipts,
        )

    def _open_acknowledgements(self, request: dict[str, Any]) -> dict[str, Any]:
        reports = request["reports"]
        require(
            isinstance(reports, list) and 1 <= len(reports) <= MAX_ORDER_BATCH,
            "bounded OPEN acknowledgement batch required",
        )
        owned: set[tuple[str, int]] = set()
        for report in reports:
            require(
                isinstance(report, dict)
                and report.get("type") == "observation"
                and report.get("status") == "open"
                and report.get("complete") is True
                and report.get("response") in (None, "receipt")
                and report.get("trades") == []
                and number(report["filled"]) == 0,
                "only complete zero-fill OPEN acknowledgements can be grouped",
            )
            key, oid = identifier(report, "market"), integer(report["order_id"])
            require((key, oid) not in owned, "duplicate OPEN acknowledgement")
            owned.add((key, oid))
            require(
                number(order(self.allocations[key].state, oid)["filled"]) == 0,
                "OPEN batch cannot cover committed fills",
            )
        require(self._ack_changes is None, "nested acknowledgement batch")
        self._ack_changes = set()
        try:
            # Preserve every report/reducer step in declared order. Portfolio
            # work may stop after its complete no-trigger/no-exit proof. The
            # transaction-local proof is always discarded below.
            previous: tuple[str, dict[str, Any], Fraction] | None = None
            for report in reports:
                key = report["market"]
                state = self.allocations[key].state
                prior = (
                    previous[2]
                    if previous is not None and previous[0] == key and previous[1] is state
                    else None
                )
                retained = self._observations(report, prior_quote_reserve=prior)
                previous = (
                    (key, self.allocations[key].state, retained) if retained is not None else None
                )
            changed = sorted(self._ack_changes)
        except BaseException:
            # Nothing from this group is durable yet. The in-memory candidate
            # cannot be used after refusal; reopen retains the original attempts.
            self.failed = True
            raise
        finally:
            self._ack_portfolio_items = None
            self._ack_changes = None
        self._commit(request, changed)
        return {"accepted": True, "count": len(reports), "sequence": self.store.sequence}

    def _fixture_market(self, market: dict[str, Any]) -> bool:
        roster = self._fixture_senders.get(market["venue"])
        if roster is None:
            return True
        raw_id = roster.get(market["symbol"])
        return raw_id is not None and raw_id == market.get("raw_id")

    def _eligible(self, a: Allocation) -> bool:
        market = a.market
        return (
            not a.retired
            and market["eligible"]
            and (not self._fixture_senders or self._fixture_market(market))
            and self.now < a.context.rules_change_ms
            and (not self.limits or market.get("product_verified") is True)
        )

    def _idle_status(self, key: str, a: Allocation) -> dict[str, Any]:
        market = a.market
        summary = {
            "market": key,
            "selected": False,
            "retired": False,
            "reconcile_reason": None,
            "owned": "0",
            "reserved_quote": "0",
            "eligible": self._eligible(a),
            "rules_ms": market["observed_ms"],
            "valuation_wait": a.valuation_wait,
            "waiting": a.wait,
            "last_bar": a.last_bar,
        }
        if self.mr:
            summary["minute_end"] = a.minutes.end if a.minutes else None
        if "rules_lost_ms" in market:
            summary["rules_lost_ms"] = market["rules_lost_ms"]
        if "rules_change_ms" in market:
            summary["rules_change_ms"] = market["rules_change_ms"]
        if "paper_order_assumption" in market:
            summary["paper_order_assumption"] = market["paper_order_assumption"]
        return summary

    def status(
        self,
        *,
        monitor_only: bool = False,
        idle: dict[str, dict[str, Any]] | None = None,
        order_counts: tuple[int, int] | None = None,
        tick_orders: WorkingOrders | None = None,
    ) -> dict[str, Any]:
        rows = []
        selected = history_waiting = 0
        working, confirmed = order_counts or (0, 0)
        for key, a in self._items():
            if idle and (summary := idle.get(key)) is not None:
                rows.append(summary)
                if summary["waiting"] == "history":
                    history_waiting += 1
                continue
            state = a.state
            if order_counts is None and state["orders"]:
                checked = tick_orders.get(key) if tick_orders else None
                for o in a.order_tail() if checked is None else checked:
                    if checked is not None or not engine.terminal(o):
                        working += 1
                        if (
                            self.limits
                            and (key, o["id"]) in self.observed
                            and o["acknowledged"]
                            and not o["unknown"]
                        ):
                            confirmed += 1
            if a.selected:
                selected += 1
            if a.wait == "history":
                history_waiting += 1
            if (
                monitor_only
                and not a.selected
                and not a.retired
                and not state["reconcile_reason"]
                and not state["lots"]
                and state["quote_cash"] == "0"
            ):
                rows.append(self._idle_status(key, a))
                continue
            market = a.market
            book = a.context.book
            row = a.status_template(key)
            row["selected"] = a.selected
            row["waiting"] = a.wait
            row["owned"] = money(engine.owned_base(state)) if state["lots"] else "0"
            row["cost"] = state["position_cost"]
            row["reserved_quote"] = state["quote_cash"]
            row["eligible"] = self._eligible(a)
            row["valuation_wait"] = a.valuation_wait
            row["realized"] = state["realized_pnl"]
            row["global_exit"] = a.global_exit
            row["venue_exit"] = a.venue_exit
            row["retired"] = a.retired
            row["reconcile_reason"] = state["reconcile_reason"]
            row["book_ms"] = book["observed_ms"] if book else None
            row["rules_ms"] = market["observed_ms"]
            row["last_bar"] = a.last_bar
            row["exit_since_ms"] = a.first_exit_ms
            row["exit_floor"] = a.exit_floor
            if "readiness" in market:
                row["rule_readiness"] = (
                    "incomplete rules"
                    if not market["eligible"] and market.get("rules")
                    else market["readiness"]
                )
                if "missing_limits" in market:
                    row["missing_limits"] = list(market["missing_limits"])
                if self.now >= a.context.rules_change_ms:
                    row["rule_readiness"] = "scheduled refresh required"
                if a.retired:
                    row["rule_readiness"] = "retired"
                if "reference_kind" in market:
                    row["reference_ms"] = a.context.limit_reference_ms or None
            if a.hourly is not None:
                frame = max(self.now, a.last_bar, market["observed_ms"]) // HOUR * HOUR
                hours, needed, since = a.hourly.coverage(frame)
                row["history_hours"] = hours
                row["history_required"] = needed
                row["history_since_ms"] = since
                if "stream_ids" in market:
                    row["stream_ids"] = list(market["stream_ids"])
            if self.mr:
                row.update(
                    {
                        "mr_cost_method": engine.mr_cost_method(state),
                        "mr_rank": a.mr_rank if a.selected and a.mr_rank else None,
                        "spent": state["position_principal"],
                        "mr_next": copy.copy(state.get("mr_next")),
                        "mr_cycle": copy.copy(state.get("mr_cycle")),
                        "mr_rise": copy.copy(state.get("mr_rise")),
                        "mr_replace": state.get("mr_replace"),
                        "minute_end": a.minutes.end if a.minutes else None,
                        "minute_epoch": a.minutes.epoch if a.minutes else None,
                        "minute_observed_ms": a.minutes.observed_end if a.minutes else 0,
                        "asset": market["asset"],
                        "raw_id": market.get("raw_id"),
                        "history_conflict_ms": a.history_conflict_ms,
                    }
                )
            rows.append(row)
        missing_senders = self.fixture_venues - self._fixture_senders.keys()
        return {
            **self._snapshot(),
            "implementation": "python",
            **({"paper_archives": self.paper_archives.copy()} if self.paper_archives else {}),
            **({"listing_hour": self.listing_hour} if self.mr else {}),
            "mode": "paper",
            "live_enabled": False,
            "recovery_hold": self.recovery,
            "hold_reason": self.hold_reason if self.recovery and self.limits else None,
            "account_checked_ms": self.account_checked_ms,
            "reconciled_venues": sorted(self.cancel_evidence),
            **({"missing_fixture_senders": sorted(missing_senders)} if missing_senders else {}),
            **(
                {"pending_fixture_rosters": sorted(self._fixture_scope_epochs)}
                if self._fixture_scope_epochs
                else {}
            ),
            "sequence": self.store.sequence,
            "markets": rows,
            "market_count": len(rows),
            "selected_count": selected,
            "history_waiting": history_waiting,
            "working_orders": working,
            **(
                {
                    "confirmed_open_orders": confirmed,
                    "queued_placements": sum(
                        c["kind"] == "PlaceLimit" and c["status"] == "queued"
                        for c in self.commands.values()
                    ),
                    "attempted_commands": sum(
                        c["status"] == "attempted" for c in self.commands.values()
                    ),
                }
                if self.limits
                else {}
            ),
        }

    def call(self, request: dict[str, Any] | bytes | DetachedAccounts) -> Any:
        # Compute audit receipts from the detached request's canonical GRID
        # encoding, never from caller-supplied hashes or transient SDK bytes.
        hashes: list[str] | None = None
        if isinstance(request, DetachedAccounts):
            decoded, hashes = request.unpack()
        elif isinstance(request, bytes):
            hashes = []
            reader = decode_account_sync if len(request) > RECORD_LIMIT else decode
            decoded = reader(request, hash_items=("snapshots", hashes))
        else:
            decoded = request
        with self._lock:
            return self._call_locked(decoded, hashes)

    def _bind_fixture_sender(self, venue: str, account: str, markets: dict[str, str]) -> bool:
        """Reattach only a sender that covers the durable private roster."""
        with self._lock:
            self._guard_owner()
            require(
                not self._closed
                and not self.failed
                and self.store.healthy
                and self.limits is not None
                and self.recovery
                and not self.running
                and venue in self.fixture_venues
                and venue not in self._fixture_senders
                and f"{venue}:{account}" in self.funds,
                "held invented account required",
            )
            known = self._fixture_rosters.get(venue, {})
            if not known.items() <= markets.items():
                return False
            roster = dict(markets)
            if known != roster:
                request = dict(
                    type="paper_roster_bind", venue=venue, account=account, markets=roster
                )
                with self._checked_call(request):
                    self._commit(request, [])
                self._fixture_rosters[venue] = roster
            self._fixture_senders[venue] = roster
            return True

    def _expand_fixture_scope(
        self, venue: str, account: str, markets: dict[str, str], epoch: int
    ) -> dict[str, Any]:
        with self._lock:
            self._guard_owner()
            current = self._fixture_senders.get(venue)
            name = f"{venue}:{account}"
            require(
                not self._closed
                and not self.failed
                and self.store.healthy
                and self.limits is not None
                and name in self.funds
                and current is not None
                and current.items() < markets.items()
                and venue not in self._fixture_scope_epochs
                and type(epoch) is int
                and epoch > 1,
                "current paired paper account and expanding roster required",
            )
            assert current is not None
            added = {symbol: markets[symbol] for symbol in markets.keys() - current.keys()}
            request = dict(
                type="paper_roster_expand",
                venue=venue,
                account=account,
                added=added,
                stream_epoch=epoch,
            )
            roster = dict(markets)
            # Preserve exposure and the existing operator decision. Any failed
            # account proof still takes the normal durable hold path.
            with self._checked_call(request):
                self.recovery = True
                self.account_checked_ms = None
                self.cancel_evidence.pop(venue, None)
                self.account_revisions.pop(name, None)
                for cid in tuple(self._emergency_evidence):
                    if self.commands.get(cid, {}).get("venue") == venue:
                        del self._emergency_evidence[cid]
                self._fixture_scope_epochs[venue] = epoch
                self._commit(request, [])
            self._fixture_rosters[venue] = self._fixture_senders[venue] = roster
            return self.status()

    def _bind_paper_workspace(self, workspace: PaperWorkspace) -> None:
        with self._lock:
            require(
                self.limits is not None
                and not self.failed
                and not self._closed
                and self._paper_workspace is None,
                "supervised workspace owner required",
            )
            workspace.check()
            self._paper_workspace = workspace

    def _order_lookups(
        self, venues: list[str], lookup_at: int
    ) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
        """A long downtime can cross the history horizon without advancing the owner clock."""
        lookups: dict[str, dict[str, str]] = {v: {} for v in venues}
        archived: dict[str, dict[str, str]] = {}
        for (venue, account, external), (key, oid) in self.external_orders.items():
            if venue in lookups:
                allocation = self.allocations[key]
                market = allocation.market
                require(
                    (venue, account) == (market["venue"], market["account"]),
                    "misbound exchange order",
                )
                if oid <= allocation.state.get("archived_order_id", 0):
                    continue
                if venue in ("bitfinex", "htx", "kucoin") and self._past_order_history(
                    allocation, oid, lookup_at
                ):
                    archived.setdefault(venue, {})[external] = market["symbol"]
                else:
                    lookups[venue][external] = market["symbol"]
        return lookups, archived

    def inspect_private(
        self,
        venue: str,
        account: str,
        now_ms: int,
        inspection_sequence: int | None,
        packed: bytes | None,
        read_scope: tuple[int, tuple[str, ...]] | None = None,
    ) -> dict[str, Any]:
        """Read-only worker entry. Never send account data to the journal refusal path."""
        from grid.live.reconciliation import inspect_private

        with self._lock:
            require(
                not self._closed
                and self.store.healthy
                and not self.failed
                and self.limits is not None,
                "supervised financial owner required",
            )
            self._guard_owner()
            try:
                assert self.limits is not None
                scope = f"{venue}:{account}"
                require(
                    scope in self.funds
                    and integer(now_ms) >= self.now
                    and any(
                        (v["id"], v["account"]) == (venue, account) for v in self.config["venues"]
                    ),
                    "account or clock mismatch",
                )
                if packed is None:
                    require(
                        inspection_sequence is None and read_scope is None,
                        "missing private observation",
                    )
                    known, archived = self._order_lookups([venue], now_ms)
                    return {
                        "inspection_sequence": self._inspection_sequence,
                        # Symbol-scoped history must also cover idle markets.
                        "markets": {
                            a.market["symbol"]: a.market.get("raw_id")
                            for a in self.allocations.values()
                            if pool(a.market) == scope
                        },
                        "known": known[venue],
                        "archived": archived.get(venue, {}),
                        "max_age_ms": self.limits["account_age_ms"],
                    }
                require(
                    integer(inspection_sequence) == self._inspection_sequence,
                    "obsolete account read",
                )
                snapshot = unpack_delivery(packed)
                started = integer(snapshot["stream_observed_ms"])
                require(
                    (snapshot["venue"], snapshot["account"]) == (venue, account)
                    and 0 <= now_ms - started <= self.limits["account_age_ms"],
                    "misbound or stale private observation",
                )
                allocations = [
                    (key, a)
                    for key, a in self._items()
                    if pool(a.market) == scope
                    and (a.state["orders"] or a.state["lots"] or a.state["quote_cash"] != "0")
                ]
                result = inspect_private(self, snapshot, allocations, now_ms, read_scope)
                if self._clock_anchor is not None:
                    require(
                        self._dispatch_time() - started <= self.limits["account_age_ms"],
                        "stale account",
                    )
                return result
            finally:
                self._guard_owner()

    def _call_locked(self, request: dict[str, Any], hashes: list[str] | None = None) -> Any:
        with self._checked_call(request):
            return self._process(request, hashes)

    def _capture_backup(self, request: dict[str, Any]) -> _BackupPrefix:
        with self._lock, self._checked_call(request):
            self._offline = False
            destination = Path(request["directory"])
            workspace = self._paper_workspace
            if workspace is not None and not destination.is_relative_to(workspace.path):
                workspace = None
            return self.store._capture_backup(destination, workspace=workspace)

    def _confirm_backup(
        self, request: dict[str, Any], backup: _Backup | None, result: dict[str, Any] | Exception
    ) -> dict[str, Any]:
        with self._lock, self._checked_call(request):
            if isinstance(result, Exception):
                raise result
            assert backup is not None
            backup.check()
            self._commit(request, [])
            return result

    @contextmanager
    def _checked_call(self, request: dict[str, Any]) -> Iterator[None]:
        require(
            not self._closed and self.store.healthy and not self.failed,
            "runtime requires reopen and reconciliation after failure",
        )
        try:
            self._guard_owner()
            # Responses own their containers; reducer and committed-state
            # copies remain independent of callers and transport tasks.
            # A mark proof may be shared only inside this exclusive owner call.
            self._buy_deadline = None
            yield
            self._marks.clear()
            self._guard_owner()
        except BaseException as error:
            self.failed = True
            if isinstance(error, Exception) and self.store.healthy:
                with suppress(Exception):
                    self.store.append(
                        {
                            "version": 1,
                            "config_hash": self.config_hash,
                            "refusal": {"request": request, "error": str(error)},
                        }
                    )
            raise

    def admit_histories(
        self, prepared: list[dict[str, Any]], cursors: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Admit verified CPU results under the sole writer's current state.

        A stale preparation commits nothing and does not poison the owner.
        Storage failure during admission retains the committed prefix, just as
        separate ordinary bars calls do; reopening must replay that prefix.
        """
        with self._lock:
            require(
                not self._closed and self.store.healthy and not self.failed,
                "runtime requires reopen and reconciliation after failure",
            )
            self._guard_owner()
            require(0 < len(prepared) == len(cursors) <= 64, "history batch size mismatch")
            require(not self.mr, "MR requires closed-minute history")
            require(
                len({row["market"] for row in prepared}) == len(prepared),
                "duplicate prepared history market",
            )
            requests = []
            for row, cursor in zip(prepared, cursors, strict=True):
                require(row["market"] == cursor["market"], "history job binding mismatch")
                a = self.allocations[row["market"]]
                require(
                    (a.last_bar, a.last_bits) == (cursor["last_bar"], cursor["last_bits"])
                    and (a.hourly is None or cursor["revision"] == a.hourly.revision),
                    "history advanced during preparation; prepare again",
                )
                requests.append(self._prepared_bars(a, row))
            return [self._call_locked(request) for request in requests]

    def _prepared_bars(self, a: Allocation, prepared: dict[str, Any]) -> dict[str, Any]:
        require(
            prepared["type"] == "bars" and prepared["market"] == a.market["id"],
            "prepared history allocation binding mismatch",
        )
        verify_source(prepared)
        previous, observed = 0, integer(prepared["observed_ms"])
        bars = []
        require(
            isinstance(prepared["bars"], list) and len(prepared["bars"]) <= 1000,
            "bounded prepared bars required",
        )
        for at, bits in prepared["bars"]:
            integer(at)
            price_bits(bits)
            require(previous < at <= observed and at % HOUR == 0, "invalid prepared history")
            previous = at
            if a.hourly is not None:
                if a.hourly.new(at, bits):
                    bars.append([at, bits])
                continue
            if at == a.last_bar:
                require(bits == a.last_bits, "changed last closed observation")
            if at > a.last_bar:
                bars.append([at, bits])
        return {**prepared, "bars": bars}

    def _apply_books(self, events: list[dict[str, Any]], *, replay: bool = False) -> list[int]:
        # A quote cannot change money or bindings. Replay the exact input as
        # for bars, without copying every resting order into every quote record.
        dropped = []
        batch = _BookValuation() if self.mr and len(events) > 1 else None
        for index, event in enumerate(events):
            require(event["type"] == "book", "book event required")
            if self._book(event, batch) is None:
                dropped.append(index)
        if not replay:
            self._commit({"type": "books", "events": events}, [])
        for event in events:
            key = event["market"]
            self.committed_allocations[key]["book"] = _copy_committed(
                self.allocations[key].context.book
            )

        return dropped

    def _book(self, request: dict[str, Any], batch: _BookValuation | None = None) -> str | None:
        key = identifier(request, "market")
        a = self.allocations[key]
        bid, ask, at = (
            number(request["bid"]),
            number(request["ask"]),
            integer(request["observed_ms"]),
        )
        if "rules_effective_ms" in a.market:
            effective = a.market["rules_effective_ms"]
            reference = request.get("reference", {})
            if at < effective or (
                isinstance(reference, dict)
                and (
                    integer(reference.get("timestamp", at)) < effective
                    or integer(reference.get("index_ms", at)) < effective
                )
            ):
                return None
        require(
            bid > 0 and ask >= bid and (not a.context.book or at >= a.context.book["observed_ms"]),
            "invalid or regressing book",
        )
        book: dict[str, Any] = {
            "bid": money(bid),
            "ask": money(ask),
            "observed_ms": at,
            "generation": a.context.generation,
        }
        if "bids" in request:
            depth = request["bids"]
            require(isinstance(depth, list) and 1 <= len(depth) <= 100, "invalid bid depth")
            previous_price = None
            for level in depth:
                require(isinstance(level, list) and len(level) == 2, "invalid bid level")
                price, size = number(level[0]), number(level[1])
                require(
                    price > 0
                    and size > 0
                    and (price == bid if previous_price is None else price < previous_price),
                    "invalid bid price or size",
                )
                previous_price = price
            book["bids"] = depth
            if "asks" in request:
                offers = request["asks"]
                require(
                    isinstance(offers, list) and 1 <= len(offers) <= 100 and ask > bid,
                    "invalid ask depth",
                )
                previous_price = None
                for level in offers:
                    require(isinstance(level, list) and len(level) == 2, "invalid ask level")
                    price, size = number(level[0]), number(level[1])
                    require(
                        size > 0
                        and (price == ask if previous_price is None else price > previous_price),
                        "invalid ask price or size",
                    )
                    previous_price = price
                book["asks"] = offers
        elif self.limits:
            raise ValueError("supervised book requires executable bid depth")
        previous = a.context.book
        absolute = a.context.reference_kind in engine.ABSOLUTE_LIMITS
        if previous and absolute:
            # A missing or conflicting snapshot must not reset the last
            # observed exchange time. Persist the floor with the book.
            prior_band = previous.get("reference")
            book["blocked_through_ms"] = (
                prior_band["timestamp"] if prior_band else previous.get("blocked_through_ms", 0)
            )
        if "reference" in request:
            ref = request["reference"]
            fields: tuple[str, ...] = ("buy_max", "sell_min") if absolute else ("price",)
            convert_usd = a.context.max_cost_usd is not None
            if convert_usd:
                fields += ("usd_per_usdt", "index_ms")
            require(
                isinstance(ref, dict)
                and set(ref) == {"kind", "timestamp", *fields}
                and ref["kind"] == a.context.reference_kind
                and ref["kind"]
                and 0 < integer(ref["timestamp"]) <= at
                and (
                    not convert_usd
                    or (0 < integer(ref["index_ms"]) <= at and number(ref["usd_per_usdt"]) > 0)
                )
                and (
                    0 < number(ref["sell_min"]) <= number(ref["buy_max"])
                    if absolute
                    else number(ref["price"]) > 0
                ),
                "invalid price reference",
            )
            # A book can remain useful when its price band expires. Drop
            # the permission, including a previous band, without losing depth.
            prior = (previous or {}).get("reference")
            stamp = ref["timestamp"]
            last = prior["timestamp"] if prior else book.get("blocked_through_ms", 0)
            repeated = (
                prior
                and stamp == last
                and all(
                    number(ref[f]) == number(prior[f])
                    for f in fields
                    if f not in ("index_ms", "usd_per_usdt")
                )
            )
            valid_index = not convert_usd or (
                at - ref["index_ms"] <= a.context.max_source_age_ms
                and (
                    not prior
                    or ref["index_ms"] > prior["index_ms"]
                    or (
                        ref["index_ms"] == prior["index_ms"]
                        and number(ref["usd_per_usdt"]) == number(prior["usd_per_usdt"])
                    )
                )
            )
            if (
                valid_index
                and (stamp > last or repeated)
                and at - stamp <= a.context.max_source_age_ms
            ):
                book["reference"] = dict(ref)
                book.pop("blocked_through_ms", None)
        if self.mr and previous and at > self._book_deadline(a.context, previous["observed_ms"]):
            # A new quote may arrive between ticks after its predecessor expired.
            # It cannot certify the missing interval, even if its price is unchanged.
            a.state.pop("mr_rise", None)
            a.state.pop("mr_open_lift", None)
            if a.state["lots"]:
                self.cycles[a.market["venue"]].since = self.cycles["*"].since = None
        a.context.set_book(book)
        if self.mr:
            self._observe_mr_book(a, bid, at, batch)
        return key

    def _ready_commands(
        self,
        limit: int,
        cancellations_only: bool,
        budgets: dict[str, int],
        placement_budgets: dict[str, int] | None = None,
        *,
        expand_buy_tail: bool = False,
    ) -> list[dict[str, Any]]:
        """Round-robin eligible venue FIFOs within cancel, SELL and BUY priorities."""
        if not limit:
            return []
        # These states categorically prohibit every placement. Cancellations
        # still go through the same individual ownership and freshness proof.
        cancellations_only |= self.recovery or not self.running or self.emergency
        ready: list[dict[str, Any]] = []
        lanes: list[dict[str, deque[str]]] = [{}, {}, {}]
        for command in self.commands.values():
            if command["status"] == "queued" and (
                not cancellations_only or command["kind"] == "Cancel"
            ):
                priority = _command_priority(command)
                lanes[priority].setdefault(command["venue"], deque()).append(command["id"])
        if (
            expand_buy_tail
            and placement_budgets
            and len(budgets) > 1
            and not (lanes[0] or lanes[1])
            and len(lanes[2]) == 1
        ):
            venue = next(iter(lanes[2]))
            if venue in placement_budgets:
                # One remaining BUY lane shares a settlement read across a
                # larger wave. Dispatch still charges each request at venue pace.
                placement_budgets[venue] += placement_budgets[venue] // 2
        for priority, lane in enumerate(lanes[:1] if cancellations_only else lanes):
            placement_room = placement_budgets if priority else None
            turns = deque(lane)
            if self._last_venue is not None and self._last_venue in turns:
                turns.rotate(-turns.index(self._last_venue) - 1)
            while turns and len(ready) < limit:
                venue = turns.popleft()
                if budgets.get(venue) == 0 or (
                    placement_room is not None and placement_room.get(venue) == 0
                ):
                    continue
                queue = lane[venue]
                while queue:
                    cid = queue.popleft()
                    with suppress(ValueError):
                        ready.append(dict(self._checked_dispatch(cid)[0]))
                        if venue in budgets:
                            budgets[venue] -= 1
                        if placement_room is not None and venue in placement_room:
                            placement_room[venue] -= 1
                        break
                if queue:
                    turns.append(venue)
        return ready

    def _process(self, request: dict[str, Any], hashes: list[str] | None = None) -> Any:
        type_ = identifier(request, "type")
        if type_ == "status":
            return self.status(monitor_only=request.get("response") == "monitor")
        if type_ in ("resume_after_reboot", "supervisor_park"):
            require(
                self.limits is not None
                and self._boot_resume_enabled
                and request.get("run_id") == self.run_id,
                "current supervised owner required",
            )
            assert self.limits is not None
            if type_ == "resume_after_reboot" and (
                request.get("expected_sequence") != self.store.sequence
                or not self.restart_armed
                or self.recovery
                or self.buy_paused
                or self.withdraw_buys
                or self.emergency
                or not self.fixture_venues.issubset(self._fixture_senders)
                or self.account_checked_ms is None
                or self._dispatch_time() - self.account_checked_ms > self.limits["account_age_ms"]
                or any(c["kind"] == "Cancel" for c in self.commands.values())
            ):
                return self.status()
            self.running = type_ == "resume_after_reboot"
            self._commit(request, [])
            return self.status()
        if type_ == "supervisor_priority":
            # Bind a supervisor stop to the head inside this exclusive write.
            # Replay and direct operator requests still require their own revision.
            require(
                self.limits is not None
                and request.keys()
                == {"type", "run_id", "action", "actor", "reason", "confirmed", "market"}
                and request["run_id"] == self.run_id
                and request["action"] in PRIORITY_CONTROLS
                and type(request["confirmed"]) is bool
                and request["market"] is None,
                "invalid supervisor stop",
            )
            previous = self.store.sequence
            action = "pause" if request["action"] == "pause" else "control"
            command = dict(request, type=action, expected_sequence=previous)
            del command["run_id"]
            return previous, self._process(command)
        offline, self._offline = self._offline, False
        if type_ in ("roll_paper_history", "supervisor_start"):
            from grid.live.paper_rollover import rollover, verify_archives

            require(
                self.limits is not None and not self.running and self.recovery,
                "stopped paper owner required",
            )
            workspace = Path(request["workspace"])
            if type_ == "roll_paper_history":
                require(offline, "exclusive offline rollover required")
                return rollover(self, workspace, request)
            require(
                self._paper_workspace is not None and workspace == self._paper_workspace.path,
                "supervisor workspace lease required",
            )
            if self.paper_rollovers:
                verify_archives(self, workspace)
                self._archives_checked = True
            self._boot_resume_enabled = request.get("resume_after_reboot") is True
            return self.status()
        if type_ in (
            "account_sync",
            "account_hold",
            "cursor",
            "bind_fixtures",
            "ready_commands",
            "control",
        ):
            require(self.limits is not None, "supervised paper operation only")
            if type_ == "account_sync":
                return self._sync_accounts(request, hashes)
            if type_ == "account_hold":
                stale_venues = request.get("changed")
                if (
                    type(stale_venues) is list
                    and stale_venues
                    and all(type(v) is str and v in self.cancel_evidence for v in stale_venues)
                    and not request.get("sdk_refused")
                ):
                    for venue in stale_venues:
                        self.cancel_evidence.pop(venue, None)
                    self.account_revisions = {
                        name: rev
                        for name, rev in self.account_revisions.items()
                        if name.partition(":")[0] not in stale_venues
                    }
                    return self._hold("account transport unavailable", partial=True)
                return self._hold(
                    "SDK preflight refused"
                    if request.get("sdk_refused") is True
                    else "account transport unavailable"
                )
            if type_ == "control":
                return self._control(request)
            if type_ in ("cursor", "bind_fixtures"):
                if type_ == "bind_fixtures":
                    # Bind before the first SDK call, even when it fails. The
                    # separate venue image may predate this irreversible change.
                    venues = request["venues"]
                    require(
                        isinstance(venues, list)
                        and bool(venues)
                        and len(venues) <= len(self.initial) - 1
                        and all(type(v) is str and v != "*" and v in self.initial for v in venues),
                        "invalid fixture roster",
                    )
                    require(
                        not self.paper_archives.keys() & set(venues),
                        "rolled paper account cannot use private fixtures",
                    )
                    if not self.fixture_venues.issuperset(venues):
                        self.fixture_venues.update(venues)
                        self._commit(request, [])
                # Expose only immutable exchange IDs already bound by this writer.
                # The response is detached from the durable ownership index.
                lookups: dict[str, dict[str, str]] = {}
                archived: dict[str, dict[str, str]] = {}
                if type_ == "bind_fixtures" and request.get("lookup_orders") is True:
                    lookups, archived = self._order_lookups(
                        venues, integer(request.get("lookup_ms", self.now))
                    )
                return {
                    "sequence": self.store.sequence,
                    "now_ms": self.now,
                    **({"lookup_orders": lookups, "running": self.running} if lookups else {}),
                    **({"archived_orders": archived} if archived else {}),
                    **(
                        {"fixture_venues": sorted(self.fixture_venues)}
                        if self.fixture_venues
                        else {}
                    ),
                }
            limit = integer(request.get("limit", len(self.commands)))
            budgets = {k: integer(v) for k, v in request.get("venue_limits", {}).items()}
            placement_budgets = request.get("placement_limits")
            if placement_budgets is not None:
                placement_budgets = {k: integer(v) for k, v in placement_budgets.items()}
            return self._ready_commands(
                limit,
                request.get("cancellations_only") is True,
                budgets,
                placement_budgets,
                expand_buy_tail=request.get("expand_buy_tail") is True,
            )
        if type_ == "audit":
            require(len(encode(request)) <= 65536, "audit record bound")
            self._commit(request, [])
            return {"sequence": self.store.sequence}
        if type_ == "commands":
            if "ids" in request:
                ids = request["ids"]
                require(
                    isinstance(ids, list) and len(ids) <= MAX_PAPER_BATCH, "invalid preflight batch"
                )
                return [
                    dict(self.commands[cid])
                    for cid in ids
                    if cid in self.commands and self.commands[cid]["status"] == "queued"
                ]
            if self.mr:
                queued = (dict(c) for c in self.commands.values() if c["status"] == "queued")
                return sorted(queued, key=lambda c: (_command_priority(c), int(c["id"])))
            return [dict(c) for _, c in sorted(self.commands.items()) if c["status"] == "queued"]
        if type_ == "attempt":
            return self._dispatch(request)
        if type_ == "attempt_batch":
            return self._dispatch_batch(request)
        if type_ == "unsent_batch":
            # A successful slot check is required before invoking the transport.
            # Only the retained gateway can attest it never made the call. A
            # missing order in a venue snapshot can never take this path.
            ids = request["ids"]
            require(
                self.limits is not None
                and isinstance(ids, list)
                and 0 < len(ids) <= MAX_PAPER_BATCH
                and len(set(ids)) == len(ids),
                "invalid unsent command group",
            )
            deferred_bindings: dict[str, list[int]] = {}
            for cid in ids:
                command = self.commands[cid]
                a = self.allocations[command["market"]]
                oid = command["order_id"]
                owned = order(a.state, oid)
                binding = a.bindings[oid]
                placing = command["kind"] == "PlaceLimit"
                flag = "attempted" if placing else "cancel_attempted"
                require(
                    command["status"] == "attempted"
                    and binding[flag] is True
                    and not owned["unknown"]
                    and not engine.terminal(owned)
                    and (not placing or (not self.recovery and binding["external_id"] is None)),
                    "uncertain submission cannot be deferred",
                )
                binding[flag] = False
                self._emergency_evidence.pop(cid, None)
                command["status"] = "queued"
                self.changed_commands.add(cid)
                deferred_bindings.setdefault(command["market"], []).append(oid)
            # A market refresh only defers uninvoked placements. Keep any
            # previous stop latched and require a new account proof either way.
            if request.get("refresh_only") is not True:
                self.running = False
            self.recovery = True
            self.account_checked_ms = None
            self._commit(request, list(deferred_bindings), changed_bindings=deferred_bindings)
            return {"sequence": self.store.sequence}
        if type_ == "send_check":
            # Batch members can wait behind venue limits. Recheck current risk
            # when each slot becomes available; a pause never authorizes an old
            # queued send. Refusal retains its already-durable attempt/ownership.
            try:
                self._checked_dispatch(identifier(request, "id"), attempted=True)
            except (KeyError, ValueError):
                return {"allowed": False}
            return {"allowed": True}
        if type_ == "send_check_batch":
            ids = request["ids"]
            require(
                isinstance(ids, list) and 1 <= len(ids) <= MAX_SEND_SLOTS,
                "bounded send check required",
            )
            response = request.get("response")
            require(response in (None, "deadline"), "unsupported send check response")
            include_deadline = response == "deadline"
            allowed: dict[str, bool | int] = {}
            for raw in ids:
                cid = identifier({"id": raw}, "id")
                require(cid not in allowed, "duplicate order command in send check")
                try:
                    _, deadline = self._checked_dispatch(
                        cid, attempted=True, include_deadline=include_deadline
                    )
                except (KeyError, ValueError):
                    allowed[cid] = False
                else:
                    allowed[cid] = deadline if include_deadline else True
            return allowed
        if type_ == "observation":
            require(not self.limits, "complete supervised account snapshot required")
            require(
                request.get("response") in (None, "receipt"), "unsupported observation response"
            )
            self._observations(request)
            if request.get("response") == "receipt":
                return {
                    "accepted": True,
                    "sequence": self.store.sequence,
                    "market": request["market"],
                }
            return self.status()
        if type_ == "open_acknowledgements":
            require(not self.limits, "complete supervised account snapshot required")
            return self._open_acknowledgements(request)
        if type_ == "verify_backup":
            return Store.verify(Path(request["directory"]), True)
        if type_ == "backup":
            receipt = self.store.backup(Path(request["directory"]))
            self._commit(request, [])
            return receipt
        if type_ == "checkpoint":
            self.store.checkpoint(
                {
                    **self._snapshot(),
                    "allocations": {k: self._allocation(a) for k, a in self.allocations.items()},
                }
            )
            return {"sequence": self.store.sequence}
        if type_ in ("pause", "resume"):
            identifier(request, "actor")
            identifier(request, "reason")
            require(
                integer(request["expected_sequence"]) == self.store.sequence,
                "stale operator revision",
            )
            if type_ == "resume":
                require(
                    request["confirmed"] is True and not self.recovery,
                    "resume requires confirmation and complete reconciliation",
                )
                if self.limits:
                    if (
                        self.account_checked_ms is None
                        or self._dispatch_time() - self.account_checked_ms
                        > self.limits["account_age_ms"]
                        or any(c["kind"] == "Cancel" for c in self.commands.values())
                    ):
                        return self._hold(
                            "resume requires fresh account and resolved cancellations"
                        )
                    self.withdraw_buys = self.buy_paused = self.emergency = False
            self.running = type_ == "resume"
            self.restart_armed = self.limits is not None and self.running
            self._commit(request, [])
            return self.status()
        if type_ == "market":
            return self._market(request)
        if type_ == "mr_history_conflict":
            require(
                self.mr is not None and self.limits is not None, "supervised MR history required"
            )
            key = identifier(request, "market")
            a = self.allocations[key]
            epoch = identifier(request, "epoch")
            at = integer(request["at_ms"])
            digest = identifier(request, "local_source_sha256")
            require(
                (a.minutes is None or a.minutes.epoch == epoch)
                and at % mr.MINUTE == 0
                and at + mr.MINUTE <= integer(request["observed_ms"])
                and len(digest) == 64
                and all(c in "0123456789abcdef" for c in digest)
                and conflict_prices(at, request["local"])
                != conflict_prices(at, request["exchange"]),
                "invalid MR history conflict",
            )
            a.history_conflict_ms = at
            a.wait = "history_conflict"
            a.selected = a.context.allow_new_exposure = False
            a.state.pop("mr_next", None)
            self.selection_epoch = -1
            self._withdraw_buys(key)
            self._commit(request, [key])
            return {"accepted": False, "reason": "history_conflict"}
        if type_ == "mr_minute_batch":
            pages = request["pages"]
            require(
                self.limits is not None
                and self.mr is not None
                and 1 <= len(pages) <= 128
                and all(
                    p["type"] == "mr_minutes"
                    and "reset" not in p
                    and "rows" not in p
                    and 0 < p["end_ms"] - p["begin_ms"] <= 1000 * mr.MINUTE
                    for p in pages
                )
                and sum(p["end_ms"] - p["begin_ms"] for p in pages) <= 4000 * mr.MINUTE,
                "invalid automatic minute batch",
            )
            for page in pages:
                self._minutes(page)
            self._commit(request, [])
            return {"accepted": True}
        if type_ == "mr_listings":
            self._listings(request)
            if self.listing_hour == self.selection_epoch * self.review_width:
                self.selection_epoch = -1
            self._commit(request, [])
            return {"accepted": True, "as_of_ms": self.listing_hour}
        if type_ == "mr_minutes":
            require("candles" not in request, "use automatic minute batches for binary data")
            self._minutes(request)
            self._commit(request, [request["market"]] if request.get("reset") else [])
            return {"accepted": True, "last_bar": self.allocations[request["market"]].last_bar}
        if self.mr and type_ in ("bars", "ohlcv", "import_history", "history_cursors"):
            raise ValueError("MR requires closed-minute history")
        if type_ == "import_history":
            return self._import_history(request)
        if type_ == "history_cursors":
            markets = request["markets"]
            require(isinstance(markets, list) and 0 < len(markets) <= 64, "history batch bound")
            require(len(markets) == len(set(markets)), "duplicate history market")
            return [
                {
                    "market": key,
                    "last_bar": self.allocations[key].last_bar,
                    "last_bits": self.allocations[key].last_bits,
                    "revision": window.revision if (window := self.allocations[key].hourly) else 0,
                }
                for key in markets
            ]
        if type_ == "ohlcv":
            a = self.allocations[identifier(request, "market")]
            observed = integer(request["observed_ms"])
            require(
                isinstance(request["rows"], list) and len(request["rows"]) <= 1000,
                "OHLCV page bound",
            )
            bars = []
            previous = -1
            for row in request["rows"]:
                require(isinstance(row, list) and len(row) >= 5, "invalid unified OHLCV row")
                start = integer(row[0])
                require(start % HOUR == 0 and start > previous, "OHLCV timestamp ordering")
                previous = start
                end = start + HOUR
                if end > observed:
                    continue
                price = number(row[4])
                require(price > 0, "invalid OHLCV close")
                bits = price_bits(struct.unpack("<I", struct.pack("<f", float(price)))[0])
                if end == a.last_bar:
                    require(bits == a.last_bits, "changed last closed observation")
                if end > a.last_bar or a.hourly is not None:
                    bars.append([end, bits])
            result = self._process(
                {"type": "bars", "market": a.market["id"], "bars": bars, "observed_ms": observed}
            )
            if a.hourly is not None:
                result["history_since_ms"] = a.hourly.coverage(observed // HOUR * HOUR)[2]
            return result
        if type_ == "bars":
            a = self.allocations[identifier(request, "market")]
            require(
                isinstance(request["bars"], list) and len(request["bars"]) <= 1000,
                "bounded closed bars required",
            )
            previous, observed = (
                0 if a.hourly is not None else a.last_bar,
                integer(request["observed_ms"]),
            )
            for bar in request["bars"]:
                require(isinstance(bar, list) and len(bar) == 2, "invalid closed bar")
                at, _ = integer(bar[0]), price_bits(bar[1])
                require(
                    previous < at <= observed and at % HOUR == 0, "invalid closed bar or lookahead"
                )
                previous = at
            if a.market["venue"] == "bingx" and "window_start_ms" in a.market:
                bars = [b for b in request["bars"] if b[0] - HOUR >= a.market["window_start_ms"]]
                request = dict(request, bars=bars)
            if a.hourly is not None:
                bars = [bar for bar in request["bars"] if a.hourly.new(*bar)]
                request = dict(request, bars=bars)
            self._commit(request, [])
            self._close_bars(a, request["bars"])
            return {"accepted": True, "last_bar": a.last_bar}
        if type_ == "books":
            events = request["events"]
            require(
                self.limits is not None and isinstance(events, list) and 1 <= len(events) <= 64,
                "invalid supervised book batch",
            )
            previous = self.store.sequence
            dropped = self._apply_books(events)
            return {
                "accepted": True,
                **({"dropped": dropped} if dropped else {}),
                **(
                    {"previous_sequence": previous, "sequence": self.store.sequence}
                    if request.get("response") == "cursor"
                    else {}
                ),
            }
        if type_ == "book":
            book_key = self._book(request)
            if book_key is None:
                self._commit(request, [])
                return {"accepted": False, "reason": "book or reference predates effective rules"}
            self._commit(request, [book_key])
            return {"accepted": True}
        if type_ == "unknown":
            require(request.get("response") in (None, "receipt"), "unsupported unknown response")
            key, oid = identifier(request, "market"), integer(request["order_id"])
            a = self.allocations[key]
            require(a.bindings[oid]["attempted"] is True, "unattempted order cannot become unknown")
            self._transition(
                key, engine.reduce(a.state, self._event(a, "unknown", order_id=oid), a.context)
            )
            self._commit(request, [key])
            if request.get("response") == "receipt":
                return {"accepted": True, "sequence": self.store.sequence, "market": key}
            return self.status()
        if type_ == "reconcile":
            require(not self.limits, "independent account snapshots required")
            if self._clock_anchor is None:
                self._advance_clock(self.now)
            return self._reconcile(request)
        if type_ in ("rank", "tick"):
            selection_epoch = self.selection_epoch
            changed: Sequence[str]
            working: WorkingOrders = {}
            monitor = type_ == "tick" and request.get("response") == "monitor"
            idle: dict[str, dict[str, Any]] | None = {} if monitor else None
            at = integer(request["now_ms"])
            self._advance_clock(at)
            if (
                self.limits
                and self.running
                and not self.recovery
                and (
                    self.account_checked_ms is None
                    or self._dispatch_time() - self.account_checked_ms
                    > self.limits["account_age_ms"]
                )
            ):
                return self._hold("account proof expired")
            if type_ == "rank":
                require(
                    not self.running
                    and not any(exposure(a.state) for a in self.allocations.values()),
                    "read-only ranking requires paused empty allocations",
                )
                self._select(False)
                changed = self._keys()
            else:
                changed, portfolio = self._tick_working_keys(idle)
                if self.running and not self.recovery:
                    epoch = self.now // self.review_width
                    # The closing minute and the listing snapshot can arrive separately.
                    # Hold BUY admission during a bounded wait, keep supervising inventory.
                    frame = epoch * self.review_width
                    pending = bool(
                        (self.limits or self.mr)
                        and epoch != self.selection_epoch
                        and self.now - frame < min(60000, self.config["book_age_ms"])
                        and any(
                            a.selected
                            and (
                                (
                                    a.minutes is None
                                    or a.minutes.end < frame
                                    or (
                                        (self.limits is not None or self.listing_hour is not None)
                                        and self.listing_hour != frame
                                    )
                                )
                                if self.mr
                                else a.last_bar < frame
                            )
                            for a in (self.allocations[k] for k in changed)
                        )
                    )
                    if epoch != self.selection_epoch and not pending:
                        self.selection_epoch = epoch
                        idle = None  # Selection revisits the entire roster.
                        self._select()
                        changed = self._keys()
                        self._portfolio()
                    else:
                        # The owner cannot receive a new observation between
                        # reconciliation and valuation. A portfolio exit can
                        # change orders, so discard the scan before reporting.
                        self._evaluate_ranked(changed, working)
                        if self._portfolio(portfolio, working):
                            working.clear()
            self._commit(
                request,
                changed,
                checked_orders=working
                if type_ == "tick" and selection_epoch == self.selection_epoch
                else None,
            )
            return self.status(
                monitor_only=monitor,
                idle=idle,
                tick_orders=working,
            )
        raise ValueError("unknown Python runtime operation")

    def _scheduled_refresh(
        self, key: str, market: dict[str, Any], request: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Roll only announced OKX terms. Other changes follow the normal identity checks."""
        a = self.allocations[key]
        previous = a.market
        if (
            a.retired
            or not previous.get("rules")
            or not market["eligible"]
            or previous.get("raw_id") != market.get("raw_id")
            or previous.get("product_verified") != market.get("product_verified")
        ):
            return None
        schedule = {"observed_ms", "rules_change_ms", "rules_change", "rules_lost_ms"}
        old = {k: v for k, v in previous.items() if k not in schedule}
        new = {k: v for k, v in market.items() if k not in schedule}
        due = previous.get("rules_change_ms")
        at = market["observed_ms"]
        if due and at >= due:
            old["eligible"] = True
        if due is None or at < due:
            if old != new:
                return None
            # A delayed or incomplete response cannot erase a nearer deadline.
            if due and market.get("rules_change_ms", due + 1) > due:
                market.update(rules_change_ms=due, rules_change=previous["rules_change"])
            if (
                due
                and market.get("rules_change_ms") == due
                and market.get("rules_change") != previous["rules_change"]
            ):
                self._commit(request, [])
                return {"accepted": False, "reason": "conflicting scheduled rules"}
            refreshed = engine.make_context(market, self.config)
            a.context.rules_change_ms = refreshed.rules_change_ms
            a.context.rules_observed_ms = at
            a.market = market
            self._commit(request, [key])
            return {"accepted": True}

        # Never synthesize a new tick or minimum from the announcement. A new
        # catalogue must confirm the change on the same spot product.
        old["rules"] = dict(old["rules"])
        for name, expected in previous["rules_change"].items():
            field_name = {"minSz": "min_amount", "tickSz": "price_tick"}[name]
            actual = new["rules"].get(field_name)
            if actual is None or number(actual) != number(expected):
                self._commit(request, [])
                return {"accepted": False, "reason": "scheduled rules not confirmed"}
            old["rules"][field_name] = actual
        if old != new:
            return None
        market["rules_effective_ms"] = due
        refreshed = engine.make_context(market, self.config)
        a.selected = a.context.allow_new_exposure = False
        self._withdraw_buys(key)
        for o in list(a.order_tail()):
            if (
                o["side"] == "sell"
                and not engine.terminal(o)
                and not a.bindings[o["id"]]["attempted"]
            ):
                self._cancel(key, o["id"])
        # Attempts still own their funds until reconciliation. A send check
        # racing this refresh must not authorize them against the new rules.
        for cid, command in self.commands.items():
            if command["market"] == key and command["kind"] == "PlaceLimit":
                command["expired_rules"] = True
                self.changed_commands.add(cid)
        a.market, a.context = market, refreshed
        a.context.allow_new_exposure = False
        if self.mr and "mr_unfunded" in a.state:
            # Reprice this plan under the new rules at its original anchor.
            a.state["mr_unfunded"].pop("release", None)
        if a.state["lots"]:
            a.state["sell_dirty"] = True
        self.selection_epoch = -1
        self._commit(request, [key])
        return {"accepted": True}

    def _market(self, request: dict[str, Any]) -> dict[str, Any]:
        market = copy.deepcopy(request["market"])
        require("rules_lost_ms" not in market, "unexpected internal rule timestamp")
        key = identifier(market, "id")
        integer(market["observed_ms"])
        if "paper_order_assumption" in market:
            require(
                market["venue"] == "xt"
                and market["paper_order_assumption"] == "xt_limit_gtc"
                and any(
                    v["id"] == "xt" and v.get("paper_assume_limit_gtc") is True
                    for v in self.config["venues"]
                ),
                "unconfigured paper order assumption",
            )
        require(
            market["spot"] is True
            and market["quote"] == "USDT"
            and type(market["leveraged"]) is bool,
            "spot USDT market and leverage flag required",
        )
        require(
            type(market["eligible"]) is bool
            and (not market["eligible"] or isinstance(market.get("rules"), dict)),
            "eligible market requires executable rules",
        )
        require(
            key == identifier(market, "venue") + ":" + identifier(market, "symbol")
            and market["symbol"] == identifier(market, "base") + "/USDT"
            and (identifier(market, "asset") == market["base"] or self.mr is not None),
            "market identity mismatch",
        )
        if market["asset"] != market["base"]:
            asset = market["asset"]
            require(
                len(asset.encode()) <= 128
                and asset.isprintable()
                and " " not in asset
                and "/" not in asset
                and asset != "USDT",
                "invalid MR asset identity",
            )
        require(
            any(
                v["id"] == market["venue"] and v["account"] == market["account"]
                for v in self.config["venues"]
            ),
            "market account is not allocated",
        )
        reason = exclusion(market)
        if key in self.allocations:
            a = self.allocations[key]
            require(market["asset"] == a.market["asset"], "market asset identity changed")
            if "rules_effective_ms" in a.market:
                market["rules_effective_ms"] = a.market["rules_effective_ms"]
            old, refreshed = dict(a.market), dict(market)
            # Switching between explicit and assumed XT permissions changes
            # provenance only. A lost permission still changes eligibility.
            for field in ("observed_ms", "window_activity_ms", "paper_order_assumption"):
                old.pop(field, None)
                refreshed.pop(field, None)
            lost_at = old.pop("rules_lost_ms", None)
            if lost_at is not None and market["observed_ms"] < lost_at:
                self._commit(request, [])
                return {"accepted": False, "reason": "obsolete rule observation"}
            require(
                market["observed_ms"] >= a.market["observed_ms"], "market observation regressed"
            )
            if self.limits and a.retired:
                self._commit(request, [])
                return {"accepted": False, "reason": "retired"}
            if not reason and ("rules_change_ms" in old or "rules_change_ms" in refreshed):
                if (
                    "rules_change_ms" in old
                    and market["observed_ms"] >= old["rules_change_ms"]
                    and market.get("readiness") == "expired OKX rule change"
                    and old.get("raw_id") == refreshed.get("raw_id")
                ):
                    self._commit(request, [])
                    return {"accepted": False, "reason": "scheduled rules not confirmed"}
                update = self._scheduled_refresh(key, market, request)
                if update is not None:
                    return update
            same_window = (
                "window_start_ms" in old
                and old["window_start_ms"] == refreshed.get("window_start_ms")
                and old.get("window_delay_ms") == refreshed.get("window_delay_ms")
            )
            if (
                self.limits
                and a.market["venue"] == "bingx"
                and a.last_bar
                and old.get("window_start_ms") != refreshed.get("window_start_ms")
            ):
                self._retire(key)
                self._commit(request, [key])
                return {"accepted": False, "reason": "trading window changed"}
            missing_number = (
                market.get("incomplete_limits") is True
                and market.get("product_verified") is True
                and old.get("product_verified") is True
                and bool(old.get("raw_id"))
                and old.get("stream_ids") == refreshed.get("stream_ids")
            )
            if (
                self.limits
                and (
                    self.mr
                    or same_window
                    or a.market["venue"] == "xt"
                    or missing_number
                    or (lost_at is not None and market["eligible"])
                )
                and not reason
                and old.get("raw_id") == refreshed.get("raw_id")
            ):
                # A temporary loss of rule evidence is not a delisting.
                # Keep the previous terms for outstanding orders, never
                # extend their validity or retire a protective SELL.
                if not market["eligible"] and old.get("rules"):
                    a.market = dict(a.market, eligible=False, rules_lost_ms=market["observed_ms"])
                    a.selected = a.context.allow_new_exposure = False
                    a.wait = "ineligible"
                    if self.mr:
                        a.state.pop("mr_rise", None)
                        a.state.pop("mr_open_lift", None)
                        if a.state["lots"]:
                            self.cycles[a.market["venue"]].since = self.cycles["*"].since = None
                    self._withdraw_buys(key)
                    self._commit(request, [key])
                    return {"accepted": False, "reason": "incomplete rules"}
                if not old["eligible"] and old.get("rules") and market["eligible"]:
                    old["eligible"] = True
                    self.selection_epoch = -1
            if self.limits and old != refreshed:
                if not exposure(a.state) and not a.retired and not reason and market["eligible"]:
                    a.market, a.context = market, engine.make_context(market, self.config)
                    a.selected = False
                    self.selection_epoch = -1
                    self._commit(request, [key])
                    return {"accepted": True}
                self._retire(key)
                self._commit(request, [key])
                return {"accepted": False, "reason": "retired"}
            if reason or a.buy_exclusion:
                old.pop("leveraged")
                refreshed.pop("leveraged")
                if old == refreshed:
                    a.market["observed_ms"] = market["observed_ms"]
                if market["leveraged"]:
                    a.market["leveraged"] = True
                a.buy_exclusion = exclusion(a.market)
                a.selected, a.context.allow_new_exposure = False, False
                if not self.recovery:
                    self._withdraw_buys(key)
                a.wait = a.buy_exclusion
                self._commit(request, [key])
                return {"accepted": False, "reason": a.buy_exclusion}
            require(
                old == refreshed,
                "market rule/identity changes require explicit retirement/reconciliation",
            )
            a.market, a.context.rules_observed_ms = market, market["observed_ms"]
            self._commit(request, [key])
            return {"accepted": True}
        if reason:
            self._commit(request, [])
            return {"accepted": False, "reason": reason}
        require(
            len(self.allocations) < self.config["max_markets"], "market roster capacity reached"
        )
        context = engine.make_context(market, self.config)
        scope = {
            "venue": market["venue"],
            "account": market["account"],
            "symbol": market["symbol"],
            "allocation": key,
            "strategy": self.profile["configuration"]["id"],
            "cycle": self.run_id,
        }
        self.allocations[key] = Allocation(market, context, engine.initial_state(scope, context))
        if self.limits and not self.mr:
            self.allocations[key].hourly = selection.HourlyWindow()
        self._commit(request, [key])
        return {"accepted": True}

    def _hold(self, reason: str, *, partial: bool = False) -> dict[str, Any]:
        self._emergency_evidence.clear()
        if not partial:
            self.cancel_evidence.clear()
        self.running = False
        self.recovery = True
        self.account_checked_ms = None
        if self.hold_reason != reason:
            self.hold_reason = reason
            self._commit({"type": "account_hold", "reason": reason}, [])
        return self.status()

    def _withdraw_all(self, key: str, *, buys_only: bool = False) -> None:
        a = self.allocations[key]
        # On an acknowledged order a cancellation request only sets a flag
        # and queues an intent. Check the identical reservation once per group
        # on this exclusive state. Unsent withdrawals can release money, so
        # flush before each and keep their individual reducer checks.
        pending = engine.Transition(a.state)
        for o in list(a.order_tail()):
            if (
                (buys_only and o["side"] != "buy")
                or engine.terminal(o)
                or o["cancel_requested"]
                or o["unknown"]
                or (a.bindings[o["id"]]["attempted"] and not o["acknowledged"])
            ):
                continue
            if a.bindings[o["id"]]["attempted"]:
                engine._cancel(a.state, o["id"], pending.commands)
            else:
                if pending.commands:
                    self._transition(key, pending)
                self._cancel(key, o["id"])
                pending = engine.Transition(a.state)
        if pending.commands:
            self._transition(key, pending)

    def _retire(self, key: str) -> None:
        a = self.allocations[key]
        a.retired = True
        a.selected = a.context.allow_new_exposure = False
        a.wait = "retired"
        self._withdraw_all(key)

    def _control(self, request: dict[str, Any]) -> dict[str, Any]:
        identifier(request, "actor")
        identifier(request, "reason")
        action = identifier(request, "action")
        require(
            request["expected_sequence"] == self.store.sequence and request["confirmed"] is True,
            "current confirmed control required",
        )
        require(
            action in ("retire", "pause_buys", "cancel_buys", "emergency_halt"), "unknown control"
        )
        changed = []
        if action == "retire":
            key = identifier(request, "market")
            self._retire(key)
            changed.append(key)
        else:
            self.restart_armed = False
            self.buy_paused = True
            if action == "emergency_halt":
                self.emergency = True
                self.running = False
            if action != "pause_buys":
                self.withdraw_buys = True
                for key in self._keys():
                    if self.emergency:
                        self._withdraw_all(key)
                    else:
                        self._withdraw_buys(key)
                    changed.append(key)
        self._commit(request, changed)
        return self.status()

    def _sync_accounts(self, request: dict[str, Any], hashes: list[str] | None) -> dict[str, Any]:
        from grid.exchange.models import ReadError
        from grid.exchange.spot import PENDING_INVENTORY_FIELDS
        from grid.live.reconciliation import plan

        assert self.limits is not None
        require(
            not self.paper_rollovers or self._archives_checked,
            "verify archived paper history first",
        )
        self.cancel_evidence.clear()
        self._emergency_evidence.clear()
        try:
            self._advance_clock(integer(request["now_ms"]))
            at = integer(request["observed_ms"])
            require(
                request["expected_sequence"] == self.store.sequence
                and at <= self.now
                and self._dispatch_time() - at <= self.limits["account_age_ms"],
                "stale account",
            )
            snapshots = request["snapshots"]
            names = [pool(item) for item in snapshots]
            continuations = request.get("continuations", {})
            require(
                isinstance(snapshots, list)
                and (hashes is None or len(hashes) == len(names))
                and len(names) == len(set(names))
                and set(names) <= self.funds.keys(),
                "account roster mismatch",
            )
            require(
                type(continuations) is dict
                and all(
                    name not in names
                    and name.partition(":")[0] in self.fixture_venues
                    and name.partition(":")[0] in request["recovering"]
                    and integer(rev) == self.account_revisions.get(name)
                    for name, rev in continuations.items()
                ),
                "invalid account continuation",
            )
        except (
            ValueError,
            KeyError,
            TypeError,
            ArithmeticError,
            ReadError,
            IndexError,
            AttributeError,
        ):
            return self._hold("account coverage, identity, chronology or balance mismatch")
        # Each independently funded venue has its own balance and coverage proof.
        # Missing or invalid evidence anywhere keeps all placements disabled.
        reports: list[dict[str, Any]] = []
        proof: dict[str, Any] = {
            "type": "reconcile",
            "source": "synthetic_account",
            "complete": True,
            "quote_balances": {},
            "base_balances": {},
            "open_clients": [],
            "unowned_orders": [],
            "snapshot_hashes": [],
        }
        groups: dict[str, list[tuple[str, Allocation]]] = {name: [] for name in self.funds}
        # Freeze membership only for this exclusive read. Reports can change
        # existing orders, never create a position on a previously empty pair.
        tracked = []
        for key, a in self._items():
            if a.state["orders"] or a.state["lots"] or a.state["quote_cash"] != "0":
                groups[pool(a.market)].append((key, a))
            elif not (a.state["reconcile_reason"] or a.buy_exclusion):
                continue
            tracked.append((key, a))
        degraded_fixture = False
        stale_model = False
        for i, (snapshot, name) in enumerate(zip(snapshots, names, strict=True)):
            try:
                minimum_epoch = self._fixture_scope_epochs.get(snapshot["venue"])
                if minimum_epoch is not None:
                    require(
                        integer(snapshot.get("stream_epoch", 0)) >= minimum_epoch
                        and "since" not in snapshot
                        and "read_symbols" not in snapshot,
                        "expanded paper roster needs a new complete account proof",
                    )
                require(
                    snapshot.get("source") != "private_rest"
                    and snapshot.get("paper_archive") == self.paper_archives.get(snapshot["venue"])
                    and snapshot.get("ccxt_fixture", False)
                    is (snapshot["venue"] in self.fixture_venues),
                    "account evidence source changed",
                )
                observed = at
                if "stream_epoch" in snapshot:
                    started = integer(snapshot["stream_observed_ms"])
                    require(
                        snapshot.get("ccxt_fixture") is True
                        and integer(snapshot["stream_epoch"]) > 0
                        and type(snapshot["stream_degraded"]) is bool
                        and started <= self.now
                        and self._dispatch_time() - started <= self.limits["account_age_ms"],
                        "stale private account read",
                    )
                    observed = min(at, started)
                else:
                    require(
                        "read_symbols" not in snapshot
                        and snapshot["venue"] not in self._fixture_senders,
                        "private scope without stream",
                    )
                if snapshot["venue"] in self._fixture_senders:
                    require(
                        type(snapshot.get("paper_model_agrees")) is bool,
                        "missing paired venue image check",
                    )
                rows, part = plan(self, snapshot, groups[name])
            except (
                ValueError,
                KeyError,
                TypeError,
                ArithmeticError,
                ReadError,
                IndexError,
                AttributeError,
            ):
                continue
            for part_key in ("quote_balances", "base_balances"):
                proof[part_key].update(part[part_key])
            proof["open_clients"].extend(part["open_clients"])
            proof["snapshot_hashes"].append(hashes[i] if hashes is not None else identity(snapshot))
            if "stream_epoch" in snapshot:
                proof.setdefault("private_reads", []).append(
                    dict(
                        venue=snapshot["venue"],
                        epoch=snapshot["stream_epoch"],
                        revision=snapshot["revision"],
                        degraded=snapshot["stream_degraded"],
                        observed_ms=observed,
                        since=snapshot.get("since"),
                        symbols=snapshot.get("read_symbols"),
                        **{
                            field: True
                            for field in PENDING_INVENTORY_FIELDS.values()
                            if field in snapshot
                        },
                        **(
                            {"paper_model_agrees": snapshot["paper_model_agrees"]}
                            if snapshot["venue"] in self._fixture_senders
                            else {}
                        ),
                    )
                )
            reports.extend(rows)
            paired = snapshot["venue"] in self._fixture_senders
            disagrees = paired and not snapshot["paper_model_agrees"]
            interrupted_stream = paired and snapshot["stream_degraded"]
            stale_model |= disagrees
            degraded_fixture |= interrupted_stream
            if not disagrees and not interrupted_stream:
                self.cancel_evidence[snapshot["venue"]] = observed
                if minimum_epoch is not None:
                    del self._fixture_scope_epochs[snapshot["venue"]]
        self.recovery = True
        self.observed.clear()
        batch: list[dict[str, Any]] = []
        changes: list[dict[str, Any]] = []
        for report in reports:
            if report["status"] == "open" and report["filled"] == "0":
                batch.append(report)
                if len(batch) == MAX_ORDER_BATCH:
                    if changes:
                        self._settle_reports(changes)
                        changes = []
                    self._open_acknowledgements({"type": "open_acknowledgements", "reports": batch})
                    batch = []
            else:
                changes.append(report)
                if len(changes) == MAX_ORDER_BATCH:
                    self._settle_reports(changes)
                    changes = []
        if changes:
            self._settle_reports(changes)
        if batch:
            self._open_acknowledgements({"type": "open_acknowledgements", "reports": batch})
        blocked = None
        scheduled = set()
        if simulation := self.config.get("simulation"):
            cancel_deadline = self.now + simulation["cancel_delay_ms"]
            scheduled = {
                (item["venue"], row["id"])
                for item in snapshots
                if item["venue"] in self.cancel_evidence
                for row in item["open"]
                if type(row.get("cancel_ms")) is int
                and self.now < row["cancel_ms"] <= cancel_deadline
            }
        waiting = False
        # In this exclusive read, share the current terminal scan with the
        # balance and coverage check. Withdrawals can change active orders.
        working: WorkingOrders = {}
        covered_clients: set[str] | None = set()
        for key, a in tracked:
            if a.market["venue"] not in self.cancel_evidence:
                continue
            if a.state["reconcile_reason"] not in (
                None,
                "submission outcome unknown",
                "cancel_requires_order_reconciliation",
                "terminal report requires reconciled trades",
            ):
                blocked = "explicit unresolved accounting hold"
            active = [o for o in a.order_tail() if not engine.terminal(o)]
            for o in active:
                binding = a.bindings[o["id"]]
                if binding["attempted"]:
                    if binding["cancel_attempted"]:
                        if (a.market["venue"], binding["external_id"]) in scheduled:
                            waiting = True
                        else:
                            blocked = "awaiting final cancellation evidence"
                        continue
                    self.observed.add((key, o["id"]))
                    if covered_clients is not None:
                        if o["acknowledged"] and not o["unknown"] and o["terminal_amount"] is None:
                            covered_clients.add(binding["client_id"])
                        else:
                            covered_clients = None
                elif binding["cancel_attempted"]:
                    covered_clients = None
            if self.emergency or a.retired:
                if any(not o["cancel_requested"] for o in active):
                    self._withdraw_all(key)
                    continue
                # Every live order already carries its cancellation request.
                # There is no state change, so reuse the terminal scan below.
            elif self.withdraw_buys or not a.market["eligible"]:
                self._withdraw_buys(key)
                continue
            working[key] = active
        at = min(self.cancel_evidence.values(), default=at)
        if self._dispatch_time() - at > self.limits["account_age_ms"]:
            return self._hold("account proof expired")
        # A successful venue read establishes only its own cursor. Even
        # during a peer outage or a pending cancellation, keep that progress
        # separate from placement authority. Reopen always starts without it.
        self.account_revisions = continuations | {
            pool(s): s["revision"] for s in snapshots if s["venue"] in self.cancel_evidence
        }
        if len(self.cancel_evidence) != len(self.funds):
            blocked = (
                "account recovery in progress"
                if request.get("recovering")
                else "paper venue image disagrees with private evidence"
                if stale_model
                else "private account stream unavailable"
                if degraded_fixture
                else "account transport unavailable"
                if len(snapshots) != len(self.funds)
                else "account coverage, identity, chronology or balance mismatch"
            )
        audit = {"private_reads": proof["private_reads"]} if "private_reads" in proof else {}
        if blocked:
            if self.cancel_evidence or degraded_fixture or stale_model:
                self._commit(
                    {
                        "type": "partial_account_sync",
                        "observed_ms": at,
                        "receipts": proof["snapshot_hashes"],
                        **audit,
                    },
                    [k for k, a in tracked if a.state["orders"]],
                )
            return self._hold(blocked, partial=True)
        if waiting:
            self.account_checked_ms = None
            self.hold_reason = "scheduled paper cancellation pending"
            self._commit(
                {"type": "pending_cancel", "receipts": proof["snapshot_hashes"], **audit},
                list(self.active_allocations),
            )
            return self.status()
        proof.update(expected_sequence=self.store.sequence, observed_ms=at)
        self.account_checked_ms = at
        self.hold_reason = None
        return self._reconcile(
            proof,
            tracked=tracked,
            working=working,
            covered_clients=covered_clients if len(working) == len(tracked) else None,
            receipt=request.get("response") == "receipt",
        )

    def _reconcile(
        self,
        request: dict[str, Any],
        *,
        tracked: list[tuple[str, Allocation]] | None = None,
        working: WorkingOrders | None = None,
        covered_clients: set[str] | None = None,
        receipt: bool = False,
    ) -> dict[str, Any]:
        require(
            request["source"] == "synthetic_account" and request["complete"] is True,
            "complete synthetic account proof required",
        )
        require(
            integer(request["expected_sequence"]) == self.store.sequence,
            "stale reconciliation proof",
        )
        expected = dict(self.funds)
        base: dict[str, Fraction] = {}
        open_clients = set() if covered_clients is None else covered_clients
        resolving = []
        changed = []
        count = 0
        for key, a in self._items() if tracked is None else tracked:
            active = working.get(key) if working is not None else None
            # Reports already journaled their allocations. Only withdrawals
            # (no shared scan), resolutions and MR clock resets can still
            # change them here. Always reconcile the current balances.
            if a.state["reconcile_reason"] or a.buy_exclusion:
                resolving.append((key, a))
                changed.append(key)
            elif active is None or self.mr:
                changed.append(key)
            if active is None:
                active = [o for o in a.order_tail() if not engine.terminal(o)]
            count += len(active)
            # Only the exclusive account sync can supply complete current
            # order coverage, and only when no withdrawal changed its scan.
            if covered_clients is None:
                for owned in active:
                    b = a.bindings[owned["id"]]
                    require(
                        not b["attempted"]
                        or (
                            (key, owned["id"]) in self.observed
                            and owned["acknowledged"]
                            and not owned["unknown"]
                            and owned["terminal_amount"] is None
                        ),
                        "unresolved attempted order",
                    )
                    require(not b["cancel_attempted"], "unresolved cancellation")
                    if b["attempted"]:
                        open_clients.add(b["client_id"])
            if a.state["quote_cash"] != "0":
                expected[pool(a.market)] += number(a.state["quote_cash"])
            if not a.state["lots"]:
                continue
            owned_base = engine.owned_base(a.state)
            if owned_base > 0:
                name = pool(a.market) + ":" + a.market["base"]
                base[name] = base.get(name, Fraction(0)) + owned_base
        require(
            request["quote_balances"] == {k: money(v) for k, v in expected.items()},
            "allocated account balance mismatch",
        )
        require(
            request["base_balances"] == {k: money(v) for k, v in base.items()},
            "allocated inventory balance mismatch",
        )
        require(
            isinstance(request["open_clients"], list)
            and set(request["open_clients"]) == open_clients
            and len(request["open_clients"]) == len(open_clients),
            "account open-order coverage mismatch",
        )
        require(request["unowned_orders"] == [], "unowned orders block reconciliation")
        # Resolve only after verifying all balances and open orders. Neither
        # bookless reconciliation nor withdrawals can introduce new orders.
        for key, a in resolving:
            if working is not None:
                working.pop(key, None)
            reason = a.state["reconcile_reason"]
            if reason:
                require(
                    reason
                    in (
                        "submission outcome unknown",
                        "cancel_requires_order_reconciliation",
                        "terminal report requires reconciled trades",
                    ),
                    "explicit unresolved accounting hold",
                )
                safe = copy.copy(a.context)
                safe.book, safe.allow_new_exposure = None, False
                self._transition(
                    key,
                    engine.reduce(
                        a.state,
                        self._event(
                            a,
                            "reconciled",
                            config_revision=safe.config_revision,
                            generation=safe.generation,
                            expected_reason=reason,
                            revision=a.state["reconcile_revision"],
                        ),
                        safe,
                    ),
                )
            if a.buy_exclusion:
                self._withdraw_buys(key)
        self.recovery = False
        self._commit(request, changed, checked_orders=working)
        if receipt and not self.emergency:
            # Dispatch consumes only account acceptance. Keep the full status
            # on all holds and emergency paths for withdrawal decisions.
            return dict(
                reconciled_venues=sorted(self.cancel_evidence), recovery_hold=False, emergency=False
            )
        # Resolution can withdraw orders. With no resolution, each attempted
        # working order has just been proved acknowledged, observed and unique.
        counts = (count, len(open_clients)) if tracked is not None and not resolving else None
        return self.status(order_counts=counts)

    def _import_history(self, request: dict[str, Any]) -> Any:
        a = self.allocations[identifier(request, "market")]
        return self._process(self._prepared_bars(a, prepare_history(request)))
