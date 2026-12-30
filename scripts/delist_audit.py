"""Extend the frozen packet verifier with an independent delisting and capital audit."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from copy import copy
from dataclasses import dataclass
from fractions import Fraction as F
from importlib import import_module
from pathlib import Path
from typing import Any

from scripts.delist_storage import packet_files
from scripts.funding_audit import FREE, USED, FundingCheck
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import DAY
from scripts.stability_metrics import _cover
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]
GATE_SNAPSHOT = 1783264680000  # 2026-07-05 15:18:00 UTC
JULY5 = GATE_SNAPSHOT - GATE_SNAPSHOT % DAY


@dataclass(frozen=True)
class Calendar:
    mode: str
    windows: dict[str, list[tuple[int, int, int]]]
    stops: list[tuple[int, str]]


def _calendar(plan: Row, summary: Row) -> Calendar:
    table = plan["delistings_v1"]
    mode = table["mode"]
    rows = table["events"]
    require(mode in ("stop_only", "block_entries", "block_all"), "unknown delisting policy")
    require(
        summary["delistings_v1"]
        == dict(
            count=len(rows),
            mode=mode,
            calendar_sha256=table["calendar_sha256"],
            sha256=_digest(table),
        ),
        "delisting receipt mismatch",
    )
    sources = {s["id"]: s["sha256"] for s in plan["sources"]}
    windows: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    stops = []
    for event in rows:
        key = event["id"]
        block, stop, resume = (event[k] for k in ("block_ms", "stop_ms", "resume_ms"))
        require(
            sources[key] == event["sha256"]
            and 0 < block <= stop
            and (not resume or stop <= resume)
            and all(type(t) is int and t % 60_000 == 0 for t in (block, stop, resume)),
            "unbound or invalid delisting window",
        )
        previous = windows[key]
        require(not previous or 0 < previous[-1][2] <= block, "overlapping delistings")
        previous.append((block, stop, resume))
        # Equal times mean a withdrawn notice. A genuine halt can occur after
        # the last price and still before the portfolio's common end.
        if stop != resume and plan["start_ms"] <= stop < plan["end_ms"]:
            stops.append((stop, key))
    return Calendar(mode, dict(windows), sorted(stops))


def _venues(book: Any, masks: list[list[int]], *, extended: bool = False) -> Row:
    meta = book.meta
    require(tuple(meta.venues) == VENUES and len(masks) == meta.n, "activity roster mismatch")
    result: Row = {}
    for j, name in enumerate(meta.venues):
        seen = available = 0
        for mo, days in zip(meta.edges, masks, strict=True):
            buy, sell = book.traded[mo][j]
            require(not ((buy | sell) & ~days[j]), "fill outside observed market days")
            available += bool(days[j])
            seen += bool(buy | sell)
        result[name] = dict(
            buy_count=book.buys[j + 1],
            sell_count=book.sells[j + 1],
            active_months=seen,
            available_months=available,
        )
    require(
        sum(r["available_months"] for r in result.values())
        == ({12: 82, 24: 153} if extended else {12: 79, 24: 150})[meta.n],
        "incorrect available venue months",
    )
    return result


def _signals(cycles: Row, starts: Counter[tuple[str, int]]) -> Row:
    episodes = cycles["tp_exit_episodes_v1"]
    require(
        Counter((e["scope"], e["start_ms"]) for e in episodes) == starts, "TP signal timestamps"
    )
    finished: Counter[str] = Counter()
    for e in episodes:
        require(0 <= e["remaining"] <= e["original"] and e["original"] > 0, "empty TP episode")
        if not e["remaining"]:
            finished[e["scope"]] += 1
    # If a global exit takes over a venue SELL, both episodes may reach
    # zero, but only the final owner's cycle receives a completion.
    global_done = cycles["global"]["completed_count"]
    require(global_done == finished["total"], "global TP completion count")
    venue_done = 0
    for v in cycles["venues"]:
        count = v["completed_count"]
        require(0 <= count <= finished[v["venue"]], "venue TP completion count")
        venue_done += count
    global_n = sum(e["scope"] == "total" for e in episodes)
    return dict(
        global_tp_signals=global_n,
        global_tp_completed=global_done,
        venue_tp_signals=len(episodes) - global_n,
        venue_tp_completed=venue_done,
    )


class Restrictions:
    """Check against the inventory just *before* a fill, including same-phase closures."""

    def __init__(self, calendar: Calendar, gate: dict[str, bool] | None):
        self.calendar = calendar
        self.gate = gate
        self.snapshot: tuple[int, int] | None = None
        self.next_stop = 0
        self.frozen: dict[str, int] = {}
        self.frozen_at: dict[str, int] = {}

    def advance(self, book: Any, now: int) -> None:
        if self.gate and self.snapshot is None and now > GATE_SNAPSHOT:
            self.snapshot = (
                sum(book.basis.get(k, 0) for k in self.gate),
                sum(book.basis.get(k, 0) for k, v in self.gate.items() if v),
            )
        stops = self.calendar.stops
        while self.next_stop < len(stops) and stops[self.next_stop][0] <= now:
            at, key = stops[self.next_stop]
            self.next_stop += 1
            basis = book.basis.get(key, 0)
            if basis and key not in self.frozen:
                self.frozen[key] = basis
                self.frozen_at[key] = at
                # No fill has occurred since the preceding advance. Splits
                # preserve basis, and later conversions belong to a new token.
                if key in book.meta.halts:
                    book.meta.sequence = [
                        (t, k, e)
                        for t, k, e in book.meta.sequence
                        if e is None or k != key or t < at
                    ]

    def check_fills(self, book: Any, e: Row) -> None:
        t = e["at"]
        closed: set[str] = set()
        for key, buy, _, _ in e["fills"]:
            windows = self.calendar.windows.get(key)
            if not windows:
                continue
            require(key not in self.frozen, f"trade in frozen position {key} at {t}")
            for block, stop, resume in windows:
                require(
                    not (stop <= t and (not resume or t < resume)), f"fill after stop {key} at {t}"
                )
                if buy and block <= t < stop:
                    if self.calendar.mode == "block_all":
                        raise ValueError(f"BUY after notice {key} at {t}")
                    if self.calendar.mode == "block_entries":
                        require(
                            key not in closed
                            and book.qty.get(key, 0) > book.dust.get(key, (0, 0))[0],
                            f"new entry after notice {key} at {t}",
                        )
            if not buy:
                closed.add(key)


class RenameAudit:
    """Reconcile a move against the calendar, never as a fill or cash flow."""

    def __init__(self, plan: Row, summary: Row):
        table = plan["renames_v1"]
        events = table["events"]
        require(
            summary.get("renames_v1")
            == dict(
                count=len(events), calendar_sha256=table["calendar_sha256"], sha256=_digest(table)
            ),
            "rename receipt mismatch",
        )
        sources = {s["id"]: s for s in plan["sources"]}
        stops = {(s["id"], s["stop_ms"]): s for s in plan["delistings_v1"]["events"]}
        self.markets: set[str] = set()
        self.transitions: dict[str, tuple[str, int, int]] = {}
        self.halted: dict[str, Row] = {}
        self.transferred: set[str] = set()
        self.log: list[Row] = []
        for event in events:
            old, new = event["id"], event["to"]
            stop, resume = event["stop_ms"], event["resume_ms"]
            source, target = sources[old], sources.get(new)
            notice = stops[old, stop]
            first = target["first_ms"] if target and resume else 0
            require(
                old != new
                and old not in self.markets
                and new not in self.markets
                and event["sha256"] == source["sha256"]
                and event["to_sha256"] == (target["sha256"] if target else "")
                and old.endswith("/USDT")
                and new.endswith("/USDT")
                and new.startswith(source["venue"] + ":")
                and notice["block_ms"] == stop
                and notice["evidence_sha256"] == event["evidence_sha256"]
                and 0 < event["published_ms"] < stop
                and (not resume or resume > stop)
                and (not target or target["first_ms"] > stop and target["first_ms"] >= resume),
                "unbound or ambiguous rename",
            )
            self.markets.update((old, new))
            self.transitions[old] = (new, stop, first)

    def feed(self, book: Any, event: Row, amount: Any) -> None:
        old, at = event["source_id"], event["timestamp_ms"]
        new, stop, first = self.transitions[old]
        book.advance(at)
        qty, basis = book.qty[old], book.basis[old]
        require(
            event["config_id"] == book.cid
            and event["target_id"] == new
            and book.meta.start <= at < book.meta.end
            and book.prev <= at
            and qty == amount(event["quantity"]) > 0
            and basis == amount(event["spent"]) == book.audit.frozen.get(old, 0) > 0
            and (
                book.meta.start <= event["entry_ms"] < stop
                or (event["entry_ms"] == 0 and book.dust.get(old) == (qty, basis))
            ),
            "rename inventory mismatch",
        )
        if event["action"] == "halt":
            require(at == stop and old not in self.halted, "unexpected rename halt")
            self.halted[old] = event
        else:
            require(
                event["action"] == "transfer"
                and at == first
                and old in self.halted
                and self.halted[old]["entry_ms"] == event["entry_ms"]
                and old not in self.transferred
                and not book.qty[new]
                and not book.basis[new]
                and not book.layers[new]
                and new not in book.dust
                and new not in book.audit.frozen,
                "invalid rename destination or time",
            )
            book.qty[new], book.qty[old] = qty, 0
            book.basis[new], book.basis[old] = basis, 0
            book.layers[new], book.layers[old] = book.layers[old], []
            if old in book.dust:
                book.dust[new] = book.dust.pop(old)
            if book.terms is not None:
                book.terms.resting.pop(old, None)
                if old in book.terms.step_dust:
                    book.terms.step_dust[new] = book.terms.step_dust.pop(old)
            del book.audit.frozen[old]
            del book.audit.frozen_at[old]
            self.transferred.add(old)
        self.log.append(event)
        book.count["rename_v1"] += 1

    def finish(self, book: Any, result: Row) -> None:
        require(self.log == result["renames_v1"], "rename journal mismatch")
        for old, (_, stop, first) in self.transitions.items():
            if not book.meta.start <= stop < book.meta.end:
                continue
            require(
                old in self.halted or book.audit.frozen_at.get(old) != stop, "missing rename halt"
            )
            if old in self.halted:
                require(
                    (0 < first < book.meta.end) == (old in self.transferred),
                    "missing rename transfer",
                )


def verify(folder: Path, *, terms: Any = None) -> list[Row]:
    """Read each financial frame once using the study's immutable verifier and exact scale."""
    vp: Any = import_module("verify_packets")
    ledger = ledger_type(folder, terms)
    with packet_files(folder) as materialized:
        rows: list[Row] = vp.verify(materialized, ledger_type=ledger)
    return rows


def ledger_type(folder: Path, terms: Any) -> type[Any]:
    """Use the same calendar and exact ledger for serial and per-configuration checks."""
    vp: Any = import_module("verify_packets")

    plan = json.loads((folder / "plan.json").read_bytes())
    summary = json.loads((folder / "engine" / "summary.json").read_bytes())
    calendar = _calendar(plan, summary)
    configs = {c["id"]: c for c in plan["configurations"]}
    require(
        ("market_rules_v1" in plan) == (terms is not None), "incorrect verifier for dated terms"
    )
    from scripts.mr_xt import SOURCE_COUNT, coverage, source_count

    count = source_count(plan)
    masks = coverage(
        _cover(vp.WINDOWS[plan["start_ms"]][0])["observed_day_masks"], count, folder.parent.parent
    )
    gate: dict[str, bool] | None = None
    if (
        plan["start_ms"] <= JULY5
        and plan["intraminute_order_v1"] == "OLHC"
        and any(c["id"] == "full-P10" for c in plan["configurations"])
    ):
        gate = json.loads((folder.parent.parent / "gate59.json").read_bytes())
        require(
            gate is not None
            and len(gate) == 59
            and sum(gate.values()) == 56
            and all(type(v) is bool for v in gate.values())
            and set(gate) <= {s["id"] for s in plan["sources"] if s["venue"] == "gate"},
            "invalid Gate event roster",
        )

    class Ledger(vp.Ledger):  # type: ignore[misc]
        def __init__(self, meta: Any, cid: str):
            super().__init__(copy(meta), cid)
            self.audit = Restrictions(calendar, gate if cid == "full-P10" else None)
            self.started: Counter[tuple[str, int]] = Counter()
            self.invested = self.occupied = 0
            self.renames = RenameAudit(plan, summary) if "renames_v1" in plan else None
            rules = terms
            if self.renames is not None:
                require(terms is not None, "missing rename rules")
                rules = copy(terms)
                rules.changing_steps = terms.changing_steps | (
                    self.renames.markets & terms.times.keys()
                )
            cfg = configs[cid]
            listing = cfg.get("mr_v1", {}).get("listing_study_v1", {})
            split = listing.get("split_v1")
            if split is not None:
                require(rules is not None and calendar.mode == "block_all", "missing split terms")
            self.terms = rules.ledger(self.meta, cid, split=split) if rules is not None else None
            if "top_rank_v1" in listing:
                from scripts.mr_listing_study import FAST_CURVES, MIN4_CURVES, TOP_CURVES

                if self.terms is None:
                    raise ValueError("missing top BUY terms")
                profile = listing["top_rank_v1"]
                limit = cfg.get("portfolio_selection_v1", {}).get("top_k")
                require(
                    split is not None
                    and split["buy_increment"] == 1
                    and split["av_tenths"] == -1
                    and isinstance(profile, dict)
                    and set(profile) == {"curve"}
                    and profile["curve"] in (*TOP_CURVES, *FAST_CURVES, *MIN4_CURVES)
                    and type(limit) is int
                    and limit > 0,
                    "invalid top BUY policy",
                )
                self.terms.top_curve = profile["curve"]
                self.terms.top_limit = limit
            self.measured = cfg.get("measure_venue_funding_v1") is True
            self.cash_floor: dict[str, F] = {}
            self.funding = (
                FundingCheck(cfg["venue_funding_v1"]) if "venue_funding_v1" in cfg else None
            )
            if self.funding is not None:
                self.opening = [0] + [vp.amount(self.funding.funding[v]) for v in meta.venues]

        def advance(self, now: int) -> None:
            self.audit.advance(self, now)
            if self.terms is not None:
                # The FIFO verifier uses the step at conversion, including
                # when multiple conversions occurred between consecutive fills.
                while (
                    self.cursor < len(self.meta.sequence)
                    and self.meta.sequence[self.cursor][0] <= now
                ):
                    at = self.meta.sequence[self.cursor][0]
                    self.terms.convert(self.meta, self.cursor, at, self)
                    super().advance(at)
            super().advance(now)

        def feed(self, e: Row) -> None:
            if e["kind"] == "rename_v1":
                if self.renames is None:
                    raise ValueError("unexpected rename")
                self.renames.feed(self, e, vp.amount)
                return
            if e["kind"] == "balance_tp_start_v1":
                i = e["scope_index"]
                self.started["total" if i == 0 else self.meta.venues[i - 1], e["timestamp_ms"]] += 1
            super().feed(e)
            if self.funding is not None and e["kind"] == "balance_day_v1":
                self.funding.observe_day(e)
            if self.measured and e["kind"] == "balance_day_v1" and e["scope_index"]:
                venue = self.meta.venues[e["scope_index"] - 1]
                free, used = e["ohlc"][FREE], e["ohlc"][USED]
                # Only opens and closes are synchronous. Intraday extrema need not coincide.
                self.cash_floor[venue] = min(
                    self.cash_floor.get(venue, F()),
                    F(free[2]),
                    *(F(free[i]) - F(used[i]) / 500 for i in (0, 3)),
                )

        def fill_phase(self, e: Row) -> None:
            at = e["at"]
            self.advance(at)
            self.audit.check_fills(self, e)
            checked = e
            parked = {}
            if self.terms is not None:
                self.terms.check(self.meta, e, self)
                if self.terms.split is not None:
                    require(bool(e["fills"]), "empty split phase")
                    checked = dict(e, fills=self.terms.split_fills(self, e))
                else:
                    parked = self.terms.inventory(self, e)
            self.occupied += self.spent[0] * (at - self.prev)
            self.invested += sum(vp.amount(delta) for _, buy, _, delta in e["fills"] if buy)
            super().fill_phase(checked)
            if self.funding is not None:
                # Closed RP includes both fees. Only open BUYs need their fee added.
                for j in {self.meta.venue[k] for k, buy, _, _ in e["fills"] if buy}:
                    require(
                        (self.opening[j] + self.rp[j]) * 500 >= self.spent[j] * 501,
                        f"unfunded BUY on {self.meta.venues[j - 1]} at {at}",
                    )
            if self.terms is not None and parked:
                self.terms.restore_dust(self, parked)

        def finish(self, c: Row) -> Row:
            result: Row = super().finish(c)
            if self.renames is not None:
                self.renames.finish(self, c)
            self.occupied += self.spent[0] * (self.meta.end - self.prev)
            cycles = c["aggregate_cycles"]
            months = cycles["monthly_holding_v1"]
            require(
                [t for t, _ in months] == self.meta.edges[1:] + [self.meta.end],
                "holding calendar mismatch",
            )
            require(
                self.invested > 0
                and all(
                    value == sum(vp.amount(v[i]) for _, venues in months for v in venues)
                    for i, value in enumerate((self.invested, self.occupied))
                ),
                "holding integral differs from exact fills",
            )
            require(
                all(self.basis[k] == cost for k, cost in self.audit.frozen.items()),
                "released frozen inventory",
            )
            result.update(
                mode=calendar.mode,
                stuck_spent=vp.show(sum(self.audit.frozen.values())),
                holding_days=str(F(self.occupied, self.invested * DAY)),
                max_drawdown=str(F(c["total"]["max_drawdown"])),
                venues=_venues(self, masks, extended=count == SOURCE_COUNT),
                **_signals(cycles, self.started),
            )
            if self.terms is not None:
                result["market_rules"] = self.terms.finish(result)
            if self.funding is not None:
                result.update(self.funding.finish(c, result))
            if self.measured:
                require(
                    self.funding is None
                    and "venue_funding_v1" not in c
                    and c.get("measure_venue_funding_v1") is True,
                    "unexpected wallet limit",
                )
                amounts = {b["venue"]: b["capital"] for b in c["balances"]["venues"]}
                capital = sum(map(F, amounts.values()), F())
                require(
                    amounts.keys() == self.cash_floor.keys() == set(VENUES)
                    and all(F(q) >= -self.cash_floor[v] for v, q in amounts.items())
                    and capital == F(c["balances"]["total"]["capital"]) > 0,
                    "inconsistent measured demand",
                )
                result.update(
                    required_by_venue=amounts,
                    required_capital=str(capital),
                    monthly_rp_on_required_pct=float(
                        100 * F(result["rp"]) / result["months"] / capital
                    ),
                )
            if self.funding is not None or self.measured:
                # After selling the last whole lot the FIFO ledger can still
                # own a fraction, including one left by an amount-step change.
                result["ending_residues"] = {
                    key: dict(quantity=vp.show(qty), spent=vp.show(cost))
                    for key, (qty, cost) in self.dust.items()
                    if qty and (self.qty[key], self.basis[key]) == (qty, cost)
                }
                # A stop never transfers old inventory to the new user of a ticker.
                result["frozen_on_relisting"] = {
                    k: vp.show(amount)
                    for k, amount in self.audit.frozen.items()
                    if any(resume > stop for _, stop, resume in calendar.windows[k])
                }
            if self.audit.snapshot is not None:
                a, b = self.audit.snapshot
                result["july5"] = dict(
                    rp=vp.show(self.days[0, JULY5][0]),
                    gate59_spent=vp.show(a),
                    gate56_spent=vp.show(b),
                )
            return result

    return Ledger
