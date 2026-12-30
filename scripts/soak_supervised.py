"""Observed, offline Python paper run. The smoke mode exercises both processes
and every fault with fast invented request pacing and no scheduled hour waits.
Neither mode reads credentials or contacts a venue. Run from a frozen checkout.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import multiprocessing as mp
import os
import resource
import shutil
import sys
import time
from collections import Counter
from contextlib import suppress
from fractions import Fraction
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import ccxt  # type: ignore[import-untyped]
import pytest_socket

from grid.live.config import load_configuration, number
from grid.live.owner import Owner, implementation_digest
from grid.live.runtime import HOUR
from grid.live.store import Store, decode, encode, identity, publish, read_snapshot, restore
from grid.live.supervisor import PaperSupervisor

type Row = dict[str, Any]
ROOT = Path(__file__).resolve().parents[1]
FUNDING = "1000000"
VENUES = ("okx", "htx", "gate", "xt", "bingx", "kucoin", "bitfinex")
GIB = 1 << 30
MAX_BYTES = 12 * GIB
MAX_FILE = 2 * GIB
MIN_FREE = 32 * GIB
MINUTE = 60_000
TICK = 22_000
DAY = 24 * HOUR


def require(ok: object, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def mono() -> int:
    return time.monotonic_ns() // 1_000_000


def utc() -> int:
    return time.time_ns() // 1_000_000


def configuration(directory: Path, smoke: bool) -> Row:
    research = ROOT / "research"
    cfg = load_configuration(research / "python_supervised.example.json")
    original = cfg["profile"]
    scaled = json.loads((research / "paper_profile_top200.json").read_bytes())
    policy = original["configuration"]["portfolio_selection_v1"]
    require(
        cfg["mode"] == "paper"
        and cfg["live_enabled"] is False
        and scaled["live_enabled"] is False
        and tuple(v["id"] for v in cfg["venues"]) == VENUES
        and scaled["strategy_plan_options"] == original["strategy_plan_options"]
        and scaled["configuration"]
        == {
            **original["configuration"],
            "id": "paper-P12-top200",
            "portfolio_selection_v1": {**policy, "top_k": 200},
        },
        "unexpected paper profile or venue roster",
    )
    cfg["profile"] = scaled
    for v in cfg["venues"]:
        v.update(
            account="invented-soak-" + identity([str(directory), v["id"]])[:20],
            allocated_usdt=FUNDING,
        )
        if smoke:
            v["requests_per_second"] = 100000
    # Full-copy backups at 12/36 hours and process boundaries, not hourly.
    cfg["supervision"]["backup_interval_ms"] = DAY
    return cfg


def build() -> str:
    return identity(
        [
            implementation_digest(),
            hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            *[
                hashlib.sha256((ROOT / "research" / name).read_bytes()).hexdigest()
                for name in (
                    "python_supervised.example.json",
                    "live_profile_p12.json",
                    "paper_profile_top200.json",
                    "asset_identity_v1.json",
                )
            ],
            ccxt.__version__,
            sys.version,
        ]
    )


def markets(cfg: Row, at: int) -> list[Row]:
    rows = []
    for i in range(201):
        v = cfg["venues"][i % len(VENUES)]
        base = "TEST" + str(i)
        symbol = base + "/USDT"
        rows.append(
            dict(
                id=v["id"] + ":" + symbol,
                venue=v["id"],
                account=v["account"],
                symbol=symbol,
                base=base,
                quote="USDT",
                asset=base,
                spot=True,
                leveraged=False,
                eligible=True,
                product_verified=True,
                observed_ms=at,
                rules=dict(
                    price_mode="tick",
                    price_tick="0.01",
                    amount_tick="1",
                    min_amount="1",
                    min_cost="85",
                ),
            )
        )
    return rows


def signature(status: Row) -> str:
    return identity(
        [
            status["run_id"],
            status["funds"],
            status["cycles"],
            status["working_orders"],
            [
                [r[k] for k in ("market", "owned", "cost", "reserved_quote", "realized")]
                for r in status["markets"]
            ],
        ]
    )


def check_accounts(s: PaperSupervisor, st: Row) -> Row:
    """Independently compare each venue's total to available plus reserved cash."""
    require(
        not st["live_enabled"]
        and not st["recovery_hold"]
        and not st["commands"]
        and not st["attempted_commands"]
        and st["reconciled_venues"] == sorted(VENUES),
        "incomplete financial evidence",
    )
    rows = {m["market"]: m for m in st["markets"]}
    require(
        len(rows) == 201 and st["selected_count"] == 200 and set(s.accounts) == set(VENUES),
        "incomplete selection or accounts",
    )
    counts: Counter[str] = Counter(working=0)
    for venue, account in s.accounts.items():
        cash = number(st["funds"][venue + ":" + account.account])
        require(cash >= 0, "negative available funds")
        cost = Fraction()
        symbols = set()
        for key, m in rows.items():
            if not key.startswith(venue + ":"):
                continue
            base = key.split(":")[1].split("/")[0]
            symbols.add(base)
            require(
                not m["reconcile_reason"]
                and number(m["reserved_quote"]) >= 0
                and number(m["owned"]) == account.total.get(base, 0),
                "inventory mismatch",
            )
            cash += number(m["reserved_quote"])
            cost += number(m["cost"]) - number(m["realized"])
        require(
            cash == account.total["USDT"]
            and cash + cost == number(FUNDING)
            and not account.total.keys() - symbols - {"USDT"},
            "venue cash or asset drift",
        )
        sells = set()
        for order in account.orders.values():
            require(order["type"] == "limit", "non-LIMIT order")
            if order["status"] == "open":
                counts["working"] += 1
                if order["side"] == "sell":
                    require(order["symbol"] not in sells, "overlapping aggregate sells")
                    sells.add(order["symbol"])
        counts["sells"] += len(sells)
        counts["fills"] += len(account.trades)
        counts["placements"] += account.calls["place"]
        counts["cancels"] += account.calls["cancel"]
    require(
        counts["working"] == st["working_orders"] == st["confirmed_open_orders"],
        "unconfirmed or missing order",
    )
    return dict(counts, sequence=st["sequence"], digest=signature(st), running=st["running"])


def capacity(directory: Path, extra: int = 0) -> int:
    used = sum(p.stat().st_size for p in directory.rglob("*") if p.is_file())
    require(
        used + extra < MAX_BYTES and shutil.disk_usage(directory).free >= MIN_FREE + extra,
        "storage budget exhausted",
    )
    return used


def restore_checked(directory: Path, backup: Path, label: str) -> Row:
    capacity(directory, (backup / "transactions.bin").stat().st_size)
    target = directory / label
    proof = restore(backup, target)
    require(proof["backup_verified"] and not proof["activated"], "unverified restore")
    with (
        (target / "transactions.bin").open("rb") as copy,
        (directory / "state" / "transactions.bin").open("rb") as source,
    ):
        while block := copy.read(1 << 20):
            require(block == source.read(len(block)), "backup differs from journal prefix")
        require(copy.tell() == proof["bytes"], "restore length mismatch")
    return proof


class Trial:
    def __init__(self, directory: Path, smoke: bool, pipe: Connection, parent: int) -> None:
        self.root, self.smoke, self.pipe, self.parent = directory, smoke, pipe, parent
        self.cfg = configuration(directory, smoke)
        self.start = self.start_utc = 0
        self.rules = self.books = self.hour = 0
        self.price = 100
        self.steps = 0
        self.s: PaperSupervisor

    def emit(self, kind: str, **data: Any) -> None:
        require(os.getppid() == self.parent, "observer gone")
        self.pipe.send_bytes(
            encode(
                dict(
                    kind=kind,
                    mono=mono(),
                    utc_ms=utc(),
                    steps=self.steps,
                    peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                    **data,
                )
            )
        )

    async def refresh(self, force: bool = False) -> None:
        at = utc()
        rows = markets(self.cfg, at)
        if not self.rules or at - self.rules >= 12 * HOUR:

            async def install(venue: str) -> None:
                await self.s.feed(
                    [dict(type="market", market=m) for m in rows if m["venue"] == venue]
                )

            await asyncio.gather(*(install(v) for v in VENUES))
            self.rules = at
        hour = utc() // HOUR * HOUR
        if self.hour < hour:
            first = self.hour or hour - 30 * DAY
            require(0 < hour - first <= 30 * DAY, "history coverage gap")
            page = []
            for stamp in range(first, hour, HOUR):
                value = "102" if not self.hour and stamp == hour - 2 * HOUR else str(self.price)
                page.append([stamp, value, value, value, value])
            await self.s.history(
                [], [dict(type="ohlcv", market=m["id"], observed_ms=utc(), rows=page) for m in rows]
            )
            self.hour = hour
        # P12 marks expire at UTC minute end even before the quote age limit.
        now = utc()
        if force or now - self.books >= TICK or now // MINUTE != self.books // MINUTE:
            self.books = now
            bid = str(self.price) if self.steps % 4 < 2 else str(self.price - 1) + ".99"
            await self.s.feed(
                [
                    dict(
                        type="book",
                        market=m["id"],
                        observed_ms=self.books,
                        bid=bid,
                        ask=str(self.price) + ".01",
                        bids=[[bid, "100"]],
                    )
                    for m in rows
                ]
            )

    async def drain(self, *, emergency: bool = False) -> Row:
        for _ in range(32):
            require(os.getppid() == self.parent, "observer gone")
            await self.refresh()
            st = await self.s.step()
            self.steps += 1
            require(
                st["running"] is not emergency
                and not st["recovery_hold"]
                and st["emergency"] is emergency,
                "unexpected order or recovery hold",
            )
            now = utc()
            if self.hour < now // HOUR * HOUR or self.books // MINUTE < now // MINUTE:
                # A wave can cross a minute. Record the hold and require a new
                # quote (and any newly closed hour) before accepting the tick.
                self.emit("rollover", book_ms=self.books, alerts=self.s.alerts)
                continue
            if not st["commands"]:
                expected = {"emergency_halt": 1} if emergency else {}
                require(self.s.alerts == expected, "unexpected supervision alert")
                return check_accounts(self.s, st)
            self.emit("wave", working=st["working_orders"], pending=len(st["commands"]))
        raise RuntimeError("order drain bound")

    async def until(self, hour: int) -> None:
        deadline = self.start + hour * HOUR
        while True:
            if self.smoke:
                await self.refresh(force=True)
            data = await self.drain()
            require(data["sells"] == 200, "aggregate SELL lost")
            remaining = max(deadline - mono(), self.start_utc + hour * HOUR - utc())
            if self.smoke or remaining <= 0:
                self.emit("checkpoint", hour=hour, **data)
                return
            self.emit("tick", **data)
            await asyncio.sleep(min(TICK, remaining, MINUTE - utc() % MINUTE) / 1000)

    async def resume(self, reason: str) -> None:
        await self.refresh(force=True)
        await self.s.control("resume", "offline-test", reason, confirmed=True)

    async def pause_fault(self) -> None:
        deadline = mono() + (100 if self.smoke else 60000)
        while (remaining := deadline - mono()) > 0:
            self.emit("fault_wait", remaining_ms=remaining)
            await asyncio.sleep(min(TICK, remaining) / 1000)

    async def backup(self, label: str) -> None:
        self.emit("backup_begin", label=label)
        capacity(self.root, 2 * (self.root / "state/transactions.bin").stat().st_size)
        await self.s.backup()
        path = self.s.backup_path
        if path is None:
            raise RuntimeError("missing backup")
        self.emit("backup_verified", label=label)
        proof = await asyncio.to_thread(restore_checked, self.root, path, label)
        self.emit("restore", label=label, receipt=proof)

    def fill(self, price: str) -> None:
        count = 0
        for account in self.s.accounts.values():
            for cid, order in list(account.orders.items()):
                if order["status"] == "open" and order["side"] == "buy" and order["price"] == price:
                    account.match(cid, utc())
                    count += 1
        require(count == 200, "unexpected grid levels")

    async def first(self) -> None:
        await self.resume("fresh paper roster")
        opened = await self.drain()
        require(opened["working"] == opened["placements"] == 3600, "incomplete BUY grids")
        self.emit("open", **opened)
        self.fill("100")
        first = await self.drain()
        require(first["fills"] == first["sells"] == 200, "missing aggregate TP")
        self.emit("initial_fills", **first)
        await self.until(1)
        await self.until(6)
        self.price = 95
        await self.refresh(force=True)
        missing = self.s.accounts["htx"]
        missing.disconnect()
        self.fill("95")
        # An invented late execution must strictly follow the previous BUY.
        await asyncio.sleep(0.005)
        for a in self.s.accounts.values():
            cid = next(k for k, order in a.orders.items() if order["side"] == "sell")
            a.on_cancel[cid] = dict(timestamp=utc(), amount="0.25")
            if a.venue == "okx":
                a.lose_reply.add(cid)
        held = await self.s.step()
        require(
            held["recovery_hold"]
            and not held["running"]
            and set(held["reconciled_venues"]) == set(VENUES) - {"htx"},
            "outage not isolated",
        )
        self.emit("disconnect", venue="htx", healthy=held["reconciled_venues"])
        await self.pause_fault()
        missing.reconnect()
        await self.resume("HTX reconnected after invented outage")
        settled = await self.drain()
        require(
            settled["fills"] == 407
            and settled["working"] == 3400
            and settled["sells"] == 200
            and not self.s.accounts["okx"].lose_reply,
            "lost cancellation reply or late fill not reconciled",
        )
        self.emit("recovered", races=7, lost_replies=1, **settled)
        await self.until(12)
        a = self.s.accounts["okx"]
        # Corrupt only one delivered mock response, never the durable ledger.
        a.trades[-1]["fee"] = {"cost": "999", "currency": "USDT"}
        a._changed()
        try:
            bad = await self.s.gateway.synchronize()
            require(
                bad["recovery_hold"]
                and not bad["running"]
                and set(bad["reconciled_venues"]) == set(VENUES) - {"okx"},
                "conflicting fee not isolated",
            )
            self.emit("rejected_fee", venue="okx")
        finally:
            del a.trades[-1]["fee"]
            a._changed()
        clean = await self.s.gateway.synchronize()
        require(not clean["recovery_hold"] and not clean["running"], "fee recovery failed")
        check_accounts(self.s, clean)
        await self.backup("restored-12")
        await self.resume("restored independent fee evidence")
        await self.until(24)

    async def second(self, previous: Row) -> None:
        self.price = 95
        state = self.s.status
        require(
            not state["running"]
            and signature(state) == previous["digest"]
            and not any(a.calls["place"] or a.calls["cancel"] for a in self.s.accounts.values()),
            "unexpected restart economics or sends",
        )
        check_accounts(self.s, state)
        self.hour = min(m["last_bar"] for m in state["markets"])
        self.emit("reopened", digest=signature(state))
        await self.resume("verified fresh-interpreter recovery")
        await self.until(36)
        await self.s.control("pause", "offline-test", "synthetic 429")
        a = self.s.accounts["gate"]
        a.throttle(100 if self.smoke else 60000)
        try:
            await asyncio.wait_for(a.pace("account"), 0.025)
        except TimeoutError:
            self.emit("throttled", venue=a.venue)
        else:
            raise RuntimeError("Retry-After not enforced")
        await self.pause_fault()
        await self.backup("restored-36")
        await self.resume("synthetic Retry-After elapsed")
        await self.until(48)
        # Deliver the audited stop through the supervisor's real binary control path.
        publish(
            self.s.workspace,
            "input.bin",
            dict(
                session=self.s.session,
                sequence=1,
                events=[],
                control=dict(
                    action="emergency_halt",
                    actor="offline-test",
                    reason="end of observation",
                    confirmed=True,
                ),
            ),
        )
        stopped = await self.drain(emergency=True)
        require(
            stopped["working"] == stopped["sells"] == 0
            and stopped["fills"] == 407
            and stopped["placements"] == 0
            and stopped["cancels"] == 3400,
            "emergency withdrawal not final",
        )
        self.emit("emergency", **stopped)

    async def run(self, previous: Row) -> None:
        self.emit("boot")
        owner = Owner(self.root / "state", self.cfg)
        self.s = PaperSupervisor(owner, self.root / "work")
        try:
            await self.s.start()
            if previous:
                self.start = previous["started"]
                self.start_utc = previous["start_utc"]
                await self.second(previous)
            else:
                self.start, self.start_utc = mono(), utc()
                self.emit(
                    "started",
                    started=self.start,
                    start_utc=self.start_utc,
                    run_id=self.s.status["run_id"],
                )
                await self.first()
            digest = signature(self.s.status)
            self.emit("closing")
        finally:
            await self.s.close()
        path = self.s.backup_path
        if path is None:
            raise RuntimeError("backup failed")
        self.emit("backup_verified", label="final" if previous else "restart")
        if previous:
            proof = restore_checked(self.root, path, "restored-final")
            self.emit("restored_final", receipt=proof)
            recovered = Owner(self.root / "restored-final", self.cfg)
            try:
                restored = await recovered.call(dict(type="status"))
                require(
                    restored["recovery_hold"]
                    and not restored["running"]
                    and signature(restored) == digest,
                    "restore replay drift",
                )
            finally:
                await recovered.close()
            self.emit("finished", started=self.start, digest=digest, receipt=proof)
        else:
            self.emit("restart", started=self.start, start_utc=self.start_utc, digest=digest)


def worker(
    directory: Path, smoke: bool, pipe: Connection, expected: str, previous: Row, parent: int
) -> None:
    pytest_socket.disable_socket(allow_unix_socket=True)
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE, MAX_FILE))
        resource.setrlimit(resource.RLIMIT_AS, (2 * GIB, 2 * GIB))
        require(build() == expected, "implementation changed before launch")
        asyncio.run(Trial(directory, smoke, pipe, parent).run(previous))
    finally:
        pipe.close()


def check_clock(last: int, prior_utc: int, now: int, wall: int) -> None:
    # Coordinator heartbeats are at most 10s apart even while an owner is replaying.
    elapsed = now - last
    require(
        0 <= elapsed <= 30_000 and wall >= prior_utc and abs((wall - prior_utc) - elapsed) <= 2_000,
        "observation clock gap",
    )


def supervise(directory: Path, smoke: bool) -> Row:
    require(
        directory.is_absolute()
        and directory.resolve() == directory
        and not directory.is_relative_to(ROOT)
        and not any(
            directory.is_relative_to(p)
            for p in ("/opt/datasets", "/opt/module1_n", "/opt/module_1_multi")
        ),
        "new absolute run directory required",
    )
    directory.mkdir(mode=0o700)
    capacity(directory)
    start = mono()
    deadline = start + (600000 if smoke else 49 * HOUR)
    expected = build()
    cfg = configuration(directory, smoke)
    ctx = mp.get_context("spawn")
    previous: Row = {}
    state: Row = dict(
        smoke=smoke,
        complete=False,
        observed_48h=False,
        build=expected,
        started_utc=utc(),
        coordinator=os.getpid(),
        private_access=False,
        live_enabled=False,
    )
    with Store(directory / "observer") as journal:
        journal.replay(lambda _: None)

        last_beat, last_wall = start, state["started_utc"]

        def log(event: Row) -> None:
            nonlocal last_beat, last_wall
            used = capacity(directory)
            now, wall = mono(), utc()
            if event["kind"] != "failed":
                check_clock(last_beat, last_wall, now, wall)
                require(now <= deadline, "observation exceeded deadline")
            last_beat, last_wall = now, wall
            journal.append(dict(event=event, observed_ms=now, utc_ms=wall, bytes=used))
            state.update(
                elapsed_ms=now - start,
                bytes=used,
                latest=event,
                sequence=journal.sequence,
                heartbeat_utc=wall,
            )
            publish(directory, "monitor.bin", state)

        log(
            dict(
                kind="coordinator",
                config=cfg,
                ccxt=ccxt.__version__,
                python=sys.version,
                implementation=implementation_digest(),
                max_bytes=MAX_BYTES,
                min_free=MIN_FREE,
            )
        )
        checkpoints: list[int] = []
        stop = 0
        try:
            for stage in (1, 2):
                reader, writer = ctx.Pipe(duplex=False)
                child = ctx.Process(
                    target=worker, args=(directory, smoke, writer, expected, previous, os.getpid())
                )
                last = mono()
                allowed = 120_000
                child.start()
                writer.close()
                end: Row = {}
                try:
                    while True:
                        if reader.poll(10):
                            try:
                                event = decode(reader.recv_bytes(128 * 1024))
                            except EOFError:
                                break
                            require(
                                not end
                                and last <= event["mono"] <= mono()
                                and event["mono"] - last <= allowed,
                                "invalid observation order",
                            )
                            last = event["mono"]
                            kind = event["kind"]
                            slow = kind in (
                                "boot",
                                "closing",
                                "backup_begin",
                                "backup_verified",
                                "restored_final",
                            )
                            allowed = 1_200_000 if slow else 120_000
                            if kind in ("restart", "finished"):
                                end = event
                            elif kind == "started":
                                state["run_id"] = event["run_id"]
                                state["start_utc"] = event["start_utc"]
                            elif kind == "checkpoint":
                                checkpoints.append(event["hour"])
                                state.update(
                                    checkpoint=event["hour"],
                                    wall_ms=event["utc_ms"] - state["start_utc"],
                                )
                                stop = event["mono"]
                            state.update(
                                activity=kind,
                                peak_kib=max(state.get("peak_kib", 0), event["peak_kib"]),
                            )
                            log(dict(stage=stage, pid=child.pid, **event))
                        else:
                            require(
                                child.is_alive() and mono() - last < allowed, "lost worker progress"
                            )
                            log(
                                dict(
                                    kind="observing",
                                    stage=stage,
                                    pid=child.pid,
                                    age_ms=mono() - last,
                                )
                            )
                    child.join(10)
                    require(
                        child.exitcode == 0
                        and end.get("kind") == ("restart" if stage == 1 else "finished"),
                        "worker did not complete its phase",
                    )
                    previous = end
                finally:
                    reader.close()
                    if child.is_alive():
                        child.terminate()
                        child.join(10)
                    if child.is_alive():
                        child.kill()
                        child.join(5)
                    child.close()
            observed = stop - previous["started"]
            require(
                checkpoints == [1, 6, 12, 24, 36, 48]
                and (smoke or min(observed, state["wall_ms"]) >= 2 * DAY),
                "incomplete observation window",
            )
            require(build() == expected, "implementation changed during observation")
            final = dict(
                kind="complete",
                observed_ms=observed,
                receipt=previous["receipt"],
                digest=previous["digest"],
                observed_48h=not smoke,
            )
            log(final)
            proof = Store.verify(directory / "observer")
            require(proof["sequence"] == journal.sequence, "observation journal mismatch")
            state.update(complete=True, observed_ms=observed, observed_48h=not smoke, journal=proof)
            publish(directory, "monitor.bin", state)
        except BaseException as exc:
            state.update(complete=False, observed_48h=False, error=type(exc).__name__)
            with suppress(Exception):
                log(dict(kind="failed", error=type(exc).__name__))
            raise
    return state


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--smoke", action="store_true")
    action.add_argument("--observe-48h", action="store_true")
    action.add_argument("--status", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    result = (
        read_snapshot(args.directory, "monitor.bin")
        if args.status
        else supervise(args.directory, args.smoke)
    )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
