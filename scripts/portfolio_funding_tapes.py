"""Compact verified execution phases, preserving exact simultaneous spent and censored holding."""

from __future__ import annotations

import ctypes
import hashlib
import os
import struct
import tempfile
from array import array
from collections import defaultdict
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import numpy as np

from scripts import research_sweep as run
from scripts.portfolio_funding_design import PARENT, PARENT_SHA, PRIMARY
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.results_viewer_jobs import _raw_frames
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.sell_days_design import bound
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]
UNIT = 10**150
PACKED_UNIT = 10**30
DIVISOR = UNIT // PACKED_UNIT
MASK = (1 << 64) - 1


@lru_cache(maxsize=65536)
def units(value: str) -> int | F:
    n, _, d = value.partition("/")
    if "." in n or "e" in n.lower():
        out = F(value) * UNIT
        return out.numerator if out.denominator == 1 else out
    factor, remain = divmod(UNIT, int(d or 1))
    return int(n) * factor if not remain else F(value) * UNIT


def render(n: int | F) -> str:
    return str(F(n, UNIT))


def save_msgpack(path: Path, obj: Row) -> None:
    raw = msgpack.packb(obj, use_bin_type=True)
    if path.exists():
        require(path.read_bytes() == raw, "immutable peer observations differ")
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def primary_observations(root: Path, st: Row) -> dict[str, Row]:
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    a = dict()
    for o in ORDERS:
        plan = run.read_json(bound(st["references"]["120/" + o]))
        ids = [x["id"] for x in plan["sources"]]
        idx = {k: i for i, k in enumerate(ids)}
        data = get_parent_tape(pub, o)
        spans: list[list[list[int]]] = [[] for _ in ids]
        owned: dict[str, int | F] = {}
        start, end = st["window"]
        last = start - 1
        for row in _raw_frames(bound(data)):
            if row.get("kind") != "portfolio_phase_v1" or row["config_id"] != PRIMARY:
                continue
            t = row["at"]
            require(last < t < end, "invalid primary phases")
            last = t
            before: dict[str, int | F] = {}
            for k, buy, _, v in row["fills"]:
                before.setdefault(k, owned.get(k, 0))
                delta = units(v)
                old = owned.get(k, 0)
                require(
                    (delta > 0 if buy else old > 0 and old == -delta),
                    "invalid primary position delta",
                )
                if buy:
                    owned[k] = old + delta
                else:
                    del owned[k]
            for k, old in before.items():
                if not old and k in owned:
                    bucket = spans[idx[k]]
                    if bucket and bucket[-1][1] == t:
                        bucket[-1][1] = end
                    else:
                        bucket.append([t, end])
                elif old and k not in owned:
                    spans[idx[k]][-1][1] = t
        require(last >= start and sum(map(len, spans)) > 0, "empty primary observations")
        path = root / ("primary-" + o + ".bin")
        save_msgpack(
            path,
            dict(
                schema="grid-primary-positions-v1",
                id=PRIMARY,
                order=o.upper(),
                start_ms=start,
                end_ms=end,
                sources=ids,
                positions=spans,
                execution_tape_sha256=data["sha256"],
            ),
        )
        a[o] = dict(**descriptor(path), config_id=PRIMARY)
    return a


def get_parent_tape(pub: Row, order: str) -> Row:
    from scripts.risk_factorial_report import get_bin

    ref: Row = get_bin(pub["comparison"])["phase_audits"][order]["file"]
    return ref


class BookTape:
    def __init__(self, edges: list[int], months: list[Row], fund: list[Any]) -> None:
        self.edges, self.months, self.fund = edges, months, fund
        self.i = 0
        self.at = edges[0] - 1
        self.t = [array("I") for _ in range(8)]
        self.packed = [bytearray() for _ in range(8)]
        self.exceptions: list[list[list[Any]]] = [[] for _ in range(8)]
        self.spent: list[Any] = [0] * 8
        self.positions: dict[str, tuple[Any, Any]] = {}
        self.weighted_open: list[Any] = [0] * 7
        self.ages: list[Row] = []
        self.reset()

    def reset(self) -> None:
        self.peak = self.spent.copy()
        self.mark = [self.edges[self.i]] * 8
        self.area: list[Any] = [0] * 8
        self.buy = [0] * 7
        self.sell = [0] * 7
        self.buydays = [0] * 7
        self.selldays = [0] * 7
        self.purchases: list[Any] = [0] * 7
        self.closed: list[Any] = [0] * 7
        self.closedage: list[Any] = [0] * 7

    def month_end(self) -> None:
        i = self.i
        end = self.edges[i + 1]
        m = self.months[i]
        vp, vc = self.fund
        for v in range(8):
            self.area[v] += self.spent[v] * (end - self.mark[v])
            require(
                self.peak[v] == units(m["peak"] if v == 7 else vp[v][i]),
                "native monthly peak differs",
            )
            if v < 7:
                require(
                    self.spent[v] == units(vc[v][i]) == units(m["closing"][v])
                    and self.area[v] == units(m["cost_ms"][v])
                    and self.purchases[v] == units(m["purchases"][v])
                    and (self.buy[v], self.sell[v]) == (m["buys"][v], m["sells"][v])
                    and (self.buydays[v], self.selldays[v]) == tuple(m["trade_days"][v]),
                    "native venue accounting or fill masks differ",
                )
        require(self.area[7] == sum(self.area[:7]), "inconsistent portfolio exposure integral")
        opened = [self.spent[v] * end - self.weighted_open[v] for v in range(7)]
        self.ages.append(
            dict(
                open_age=list(map(render, opened)),
                closed_age=list(map(render, self.closedage)),
                closed_principal=list(map(render, self.closed)),
            )
        )
        self.i += 1
        if self.i < len(self.months):
            self.reset()

    def feed(self, row: Row) -> None:
        at = row["at"]
        start, end = self.edges[0], self.edges[-1]
        require(
            start <= at < end and at > self.at and (at - start) % 1000 == 0,
            "invalid book phase order",
        )
        self.at = at
        while at >= self.edges[self.i + 1]:
            self.month_end()
        day = 1 << ((at - self.edges[self.i]) // 86400000)
        changes: dict[int, Any] = defaultdict(int)
        for market, buy, _, value in row["fills"]:
            v = VENUES.index(market.partition(":")[0])
            delta = units(value)
            principal, weighted = self.positions.get(market, (0, 0))
            if buy:
                require(delta > 0, "nonpositive BUY")
                self.positions[market] = principal + delta, weighted + delta * at
                self.weighted_open[v] += delta * at
                self.buy[v] += 1
                self.buydays[v] |= day
                self.purchases[v] += delta
            else:
                require(
                    principal > 0 and delta == -principal, "SELL cost disagrees with position basis"
                )
                self.closed[v] += principal
                self.closedage[v] += at * principal - weighted
                self.weighted_open[v] -= weighted
                del self.positions[market]
                self.sell[v] += 1
                self.selldays[v] |= day
            changes[v] += delta
        changes[7] = sum(changes.values())
        for v, d in changes.items():
            if not d:
                continue
            self.area[v] += self.spent[v] * (at - self.mark[v])
            self.mark[v] = at
            s = self.spent[v] + d
            require(s >= 0, "negative spent")
            self.spent[v] = s
            self.peak[v] = max(s, self.peak[v])
            word, rem = divmod(s, DIVISOR)
            if rem or word >= 1 << 128:
                self.exceptions[v].append([len(self.t[v]), str(F(s, DIVISOR))])
                word = 0
            self.t[v].append((at - start) // 1000)
            self.packed[v].extend(struct.pack("<QQ", int(word) & MASK, int(word) >> 64))
        require(self.spent[7] == units(row["spent"]), "recorded portfolio spent differs")

    def finish(self) -> Row:
        while self.i < len(self.months):
            self.month_end()
        return dict(
            schema="grid-exact-spent-events-v1",
            edges=self.edges,
            scale=str(PACKED_UNIT),
            age=self.ages,
            scopes=[
                [np.asarray(t, dtype="<u4").tobytes(), bytes(v), e]
                for t, v, e in zip(self.t, self.packed, self.exceptions, strict=True)
            ],
        )


def write_books(root: Path, ref: Row, order: str, books: Row, edges: list[int]) -> Row:
    output = root / "compact"
    output.mkdir(exist_ok=True)
    token = hashlib.sha256((ref["sha256"] + order + "|".join(sorted(books))).encode()).hexdigest()
    receipt = output / (token + ".json")
    if receipt.exists():
        old = run.read_json(receipt)
        require(old["source"] == ref and set(old["books"]) == set(books), "wrong compact receipt")
        for desc in old["books"].values():
            bound(desc)
        books_ref: Row = old["books"]
        return books_ref
    states = {
        k: BookTape(edges, b["monthly"][order], b["venue_spent"][order]) for k, b in books.items()
    }
    for r in _raw_frames(bound(ref)):
        if r.get("kind") == "portfolio_phase_v1" and r["config_id"] in states:
            states[r["config_id"]].feed(r)
    out = {}
    for k, state in states.items():
        data = state.finish()
        data.update(config_id=k, order=order, source_sha256=ref["sha256"])
        path = output / (token[:16] + "-" + hashlib.sha256(k.encode()).hexdigest()[:20] + ".bin")
        save_binary(path, data)
        out[k] = descriptor(path)
    freeze(receipt, dict(source=ref, books=out))
    return out


def load_scopes(doc: Row) -> list[tuple[np.ndarray, np.ndarray, dict[int, F]]]:
    require(
        doc["schema"] == "grid-exact-spent-events-v1" and doc["scale"] == str(PACKED_UNIT),
        "incompatible event tape",
    )
    out = []
    for t, v, e in doc["scopes"]:
        ts = np.frombuffer(t, dtype="<u4")
        vs = np.frombuffer(v, dtype="<u8").reshape((-1, 2))
        require(len(ts) == len(vs) and bool(np.all(ts[1:] > ts[:-1])), "invalid compact timestamps")
        out.append((ts, vs, {i: F(value) for i, value in e}))
    require(len(out) == 8, "missing portfolio or exchange stream")
    return out


def reference_peak(a: Any, b: Any, edges: np.ndarray) -> list[F]:
    ta, va, ea = a
    tb, vb, eb = b
    i = j = 0
    x = y = F()
    peaks = []

    def exact(v: Any, e: dict[int, F], n: int) -> F:
        return e[n] if n in e else F(int(v[n, 0]) + (int(v[n, 1]) << 64))

    for first, last in zip(edges[:-1], edges[1:], strict=True):
        largest = x + y
        while i < len(ta) or j < len(tb):
            sa = int(ta[i]) if i < len(ta) else 2**32
            sb = int(tb[j]) if j < len(tb) else 2**32
            t = min(sa, sb)
            if t >= last:
                break
            require(t >= first, "nonchronological compact tape")
            if sa == t:
                x = exact(va, ea, i)
                i += 1
            if sb == t:
                y = exact(vb, eb, j)
                j += 1
            largest = max(largest, x + y)
        peaks.append(largest / PACKED_UNIT)
    require(i == len(ta) and j == len(tb), "late compact timestamp")
    return peaks


class Peaks:
    def __init__(self, binary: Path, edges: list[int]) -> None:
        ns = np.ctypeslib.ndpointer
        self.lib: Any = ctypes.CDLL(str(binary)).grid_joint_peaks
        signature: list[Any] = [
            ns(dtype=np.uint32, ndim=1),
            ns(dtype=np.uint64, ndim=2),
            ctypes.c_size_t,
        ] * 2 + [ns(dtype=np.uint32, ndim=1), ctypes.c_size_t, ns(dtype=np.uint64, ndim=2)]
        self.lib.argtypes = signature
        self.lib.restype = ctypes.c_int
        require(
            all(
                (t - edges[0]) % 1000 == 0 and 0 <= (t - edges[0]) // 1000 < 2**32 - 1
                for t in edges
            ),
            "invalid month edges",
        )
        self.edges = np.asarray([(t - edges[0]) // 1000 for t in edges], dtype=np.uint32)

    def __call__(self, a: Any, b: Any) -> list[F]:
        ta, va, ea = a
        tb, vb, eb = b
        if ea or eb:
            return reference_peak(a, b, self.edges)
        out = np.empty((len(self.edges) - 1, 2), dtype=np.uint64)
        code = self.lib(ta, va, len(ta), tb, vb, len(tb), self.edges, len(out), out)
        if code == 1:
            return reference_peak(a, b, self.edges)
        require(code == 0, "compact streams outside historical window")
        return [F(int(lo) + (int(hi) << 64), PACKED_UNIT) for lo, hi in out]
