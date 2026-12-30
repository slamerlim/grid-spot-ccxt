"""Immutable, paged lookup of prepared historical configuration cards."""

from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import struct
import zlib
from bisect import bisect_right
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from fractions import Fraction
from functools import cached_property
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import minute_series
from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified

Row = dict[str, Any]
BUY_GRACE_SCHEMA = "grid-tp-buy-grace-results-v1"
BUY_GRACE_VIEW = "grid-tp-buy-grace-view-v1"
BUY_GRACE_INFO = "tp-buy-grace:"
GRAPH_FIELDS = (
    "pnl",
    "rp",
    "equity_change",
    "spent",
    "peak_spent",
    "quote_total",
    "quote_free",
    "quote_used",
    "base_cost_total",
    "buys",
    "sells",
    # Append only. A legacy frame's mask has no bits in either new position.
    "base_cost_used",
    "base_cost_free_max",
)
MONEY_FIELDS = tuple(k for k in GRAPH_FIELDS if k not in ("buys", "sells"))
DEFAULT = Path("/opt/grid-runs/results-viewer-ssh/catalog/current.json")
DRAWDOWN_FILE = "drawdown.msgpack.zst"
DRAWDOWN_FORMAT = "grid-equity-drawdown-v1"


def chart_parts(directory: Path) -> list[Path]:
    archived = sorted(directory.glob("cards-*.bin"))
    require(
        all(p.name == f"cards-{i:06d}.bin" for i, p in enumerate(archived)),
        "incomplete chart pack sequence",
    )
    return [*archived, directory / "cards.bin"]


INDEX = """
CREATE TABLE sources(study TEXT PRIMARY KEY, doc TEXT, sha TEXT, info TEXT);
CREATE TABLE blobs(id INTEGER PRIMARY KEY, sha BLOB UNIQUE NOT NULL,
    off INTEGER NOT NULL, size INTEGER NOT NULL);
CREATE TABLE cases(uid TEXT PRIMARY KEY, study TEXT NOT NULL, scenario TEXT NOT NULL,
    cid TEXT NOT NULL,
    period TEXT NOT NULL, price_order TEXT NOT NULL, pairs INTEGER,
    status TEXT NOT NULL CHECK(status='chart'),
    rp REAL, pnl REAL, card INTEGER NOT NULL, tp INTEGER,
    rp_usdt TEXT, pnl_usdt TEXT, rp_usdt_rank INTEGER, pnl_usdt_rank INTEGER);
"""
RANK = {
    "id": "c.cid COLLATE NOCASE",
    "rp": "c.rp",
    "worst": "gallery_rank(c.uid)",
    "drawdown": "gallery_rank(c.uid)",
    "holding": "gallery_rank(c.uid)",
    "pnl": "c.pnl",
    "venue_tp": "CASE WHEN c.tp IS NOT NULL THEN gallery_tp_count(c.tp) END",
    "global_tp": "CASE WHEN c.tp IS NOT NULL THEN gallery_tp_count(c.tp) END",
    "study": "c.study COLLATE NOCASE",
    "scenario": "c.scenario COLLATE NOCASE",
    "period": "c.period COLLATE NOCASE",
    "order": "c.price_order COLLATE NOCASE",
    "pairs": "c.pairs",
}


def uid(study: str, scenario: str, cid: str) -> str:
    return hashlib.blake2b(
        msgpack.packb([study, scenario, cid], use_bin_type=True), digest_size=16
    ).hexdigest()


def counterpart(row: Row) -> str | None:
    prefix, slash, suffix = row["scenario"].rpartition("/")
    if suffix != row["price_order"] or suffix not in ("ohlc", "olhc"):
        return None
    other = "olhc" if suffix == "ohlc" else "ohlc"
    return uid(row["study"], prefix + slash + other, row["cid"])


def lesser(a: Fraction | None, b: Fraction | None) -> Fraction | None:
    return min(a, b) if a is not None and b is not None else None


def ratio(value: Any, peak: Any) -> Fraction | None:
    if value is None or peak is None or not Fraction(peak):
        return None
    return 100 * Fraction(value) / Fraction(peak)


@dataclass(frozen=True, slots=True)
class Comparison:
    pair: str | None
    worst_pct: Fraction | None
    worst_usdt: Fraction | None
    drawdown_pct: Fraction | None
    drawdown_usdt: Fraction | None
    spent_events: bool = False
    holding_days: Fraction | None = None
    sampled: bool = False

    def value(self, field: str, units: str) -> Fraction | None:
        if field == "holding":
            return self.holding_days
        if field == "worst":
            return self.worst_pct if units == "pct" else self.worst_usdt
        return self.drawdown_pct if units == "pct" else self.drawdown_usdt


def pct(value: Any, peak: Any) -> float | None:
    result = ratio(value, peak)
    return float(result) if result is not None else None


def encode_curve(rows: list[tuple[int, list[float | None]]]) -> bytes:
    # UTC bucket starts and binary64 display values; the bit mask distinguishes unknown from zero.
    out = bytearray()
    last = -1
    for stamp, points in rows:
        require(stamp > last and len(points) == len(GRAPH_FIELDS), "bad graph calendar")
        mask = sum(1 << i for i, v in enumerate(points) if v is not None)
        finite = [v for v in points if v is not None]
        require(all(math.isfinite(v) for v in finite), "nonfinite graph observation")
        out.extend(struct.pack("<qH", stamp, mask))
        out.extend(struct.pack("<" + "d" * len(finite), *finite))
        last = stamp
    return bytes(out)


def decode_curve(buf: bytes) -> list[Row]:
    result = []
    p = 0
    while p < len(buf):
        stamp, mask = struct.unpack_from("<qH", buf, p)
        p += 10
        require(mask < 1 << len(GRAPH_FIELDS), "unknown graph field")
        nums = iter(struct.unpack_from("<" + "d" * mask.bit_count(), buf, p))
        p += 8 * mask.bit_count()
        result.append(
            {
                "ms": stamp,
                **{k: next(nums) if mask & (1 << i) else None for i, k in enumerate(GRAPH_FIELDS)},
            }
        )
    return result


def _packed_int(value: int) -> int | bytes:
    if -(1 << 63) <= value < (1 << 63):
        return value
    return value.to_bytes((value.bit_length() + 8) // 8, "little", signed=True)


def _unpacked_int(value: int | bytes) -> int:
    if type(value) is int:
        return value
    if not isinstance(value, bytes) or not value:
        raise ValueError("invalid exact monetary integer")
    return int.from_bytes(value, "little", signed=True)


def encode_money_curve(rows: list[tuple[int, list[Fraction | None]]]) -> Row | None:
    """Sparse exact amounts with a shared denominator table for each curve."""
    scales: dict[int, int] = {}
    packed = []
    previous = -1
    for stamp, values in rows:
        require(stamp > previous and len(values) == len(MONEY_FIELDS), "invalid monetary calendar")
        previous = stamp
        mask = 0
        nums: list[Any] = [stamp, 0]
        for i, v in enumerate(values):
            if v is None:
                continue
            mask |= 1 << i
            nums.extend((scales.setdefault(v.denominator, len(scales)), _packed_int(v.numerator)))
        nums[1] = mask
        packed.append(nums)
    if not scales:
        return None
    return {"money_v1": [_packed_int(n) for n in scales], "rows": packed}


def decode_money_curve(value: Row) -> list[Row]:
    scales = [_unpacked_int(n) for n in value["money_v1"]]
    require(
        bool(scales) and len(scales) == len(set(scales)) and min(scales) > 0,
        "invalid exact monetary scales",
    )
    result: list[Row] = []
    previous = -1
    for raw in value["rows"]:
        stamp, mask = raw[:2]
        require(
            type(stamp) is int
            and stamp > previous
            and type(mask) is int
            and 0 <= mask < 1 << len(MONEY_FIELDS)
            and len(raw) == 2 + mask.bit_count() * 2,
            "invalid monetary observation",
        )
        row: Row = dict.fromkeys(GRAPH_FIELDS)
        row["ms"] = previous = stamp
        i = 2
        for bit, field in enumerate(MONEY_FIELDS):
            if mask & (1 << bit):
                index, num = raw[i : i + 2]
                require(type(index) is int and 0 <= index < len(scales), "unknown monetary scale")
                n, d = _unpacked_int(num), scales[index]
                row[field] = str(n) if d == 1 else f"{n}/{d}"
                i += 2
        result.append(row)
    require(bool(result), "empty exact monetary curve")
    return result


class Writer:
    def __init__(self, directory: Path, *, append: bool = False):
        self.directory = directory
        self.db = sqlite3.connect(directory / "index.sqlite")
        if not append:
            self.db.executescript(INDEX)
        if append and "rp_usdt" not in {r[1] for r in self.db.execute("pragma table_info(cases)")}:
            for name, kind in (
                ("rp_usdt", "TEXT"),
                ("pnl_usdt", "TEXT"),
                ("rp_usdt_rank", "INTEGER"),
                ("pnl_usdt_rank", "INTEGER"),
            ):
                self.db.execute(f"alter table cases add column {name} {kind}")
            self.db.commit()
        self.out = (directory / "cards.bin").open("ab" if append else "xb")
        self.base = sum(p.stat().st_size for p in chart_parts(directory)[:-1])
        self.n = self.db.execute("select count(*) from cases").fetchone()[0]
        if append:
            boundary = self.db.execute("select coalesce(max(off+size),0) from blobs").fetchone()[0]
            require(self.base <= boundary <= self.base + self.out.tell(), "truncated staging data")
            if self.base + self.out.tell() != boundary:
                self.out.truncate(boundary - self.base)
                self.out.seek(boundary - self.base)

    def blob(self, value: Any) -> int:
        raw = msgpack.packb(value, use_bin_type=True)
        digest = hashlib.sha256(raw).digest()
        row = self.db.execute("select id from blobs where sha=?", (digest,)).fetchone()
        if row:
            return int(row[0])
        packed = zlib.compress(raw, 3)
        off = self.base + self.out.tell()
        self.out.write(packed)
        return int(
            self.db.execute(
                "insert into blobs(sha,off,size) values(?,?,?)", (digest, off, len(packed))
            ).lastrowid
            or 0
        )

    def money_curve(self, rows: list[tuple[int, list[Fraction | None]]]) -> int | None:
        payload = encode_money_curve(rows)
        return self.blob(payload) if payload is not None else None

    def source(self, study: str, doc: Path, info: str = "") -> None:
        self.db.execute(
            "insert or ignore into sources values(?,?,?,?)",
            (study, str(doc), run.sha256(doc), info),
        )

    def add(
        self,
        study: str,
        scenario: str,
        cid: str,
        period: str,
        order: str,
        pairs: int | None,
        card: Row,
        signals: Row | None = None,
        rp: float | None = None,
        pnl: float | None = None,
    ) -> None:
        require(
            bool(cid)
            and bool(scenario)
            and bool(card.get("scopes", {}).get("total", {}).get("curve")),
            "a recoverable portfolio series is required",
        )
        k = uid(study, scenario, cid)
        stats = card["scopes"]["total"].get("stats", {})
        self.db.execute(
            "insert into cases(uid,study,scenario,cid,period,price_order,pairs,status,rp,pnl,"
            "card,tp,rp_usdt,pnl_usdt) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                k,
                study,
                scenario,
                cid,
                period,
                order,
                pairs,
                "chart",
                rp,
                pnl,
                self.blob(card),
                self.blob(signals) if signals is not None else None,
                stats.get("monthly_rp_usdt"),
                stats.get("total_pnl"),
            ),
        )
        self.n += 1
        if self.n % 10000 == 0:
            self.budget()

    def budget(self) -> None:
        self.out.flush()
        s = os.statvfs(self.directory)
        require(
            s.f_bavail * s.f_frsize >= 32 * (1 << 30)
            and sum(p.stat().st_size for p in self.directory.iterdir() if p.is_file())
            < 250 * (1 << 30),
            "catalog storage limit",
        )

    def flush(self) -> None:
        self.budget()
        self.out.flush()
        os.fsync(self.out.fileno())
        self.db.commit()

    def close(self) -> None:
        self.flush()
        self.out.close()
        self.db.close()

    def finish(self) -> None:
        self.flush()
        self.out.close()
        # SQLite REAL cannot distinguish close large fractions. Rank the exact values
        # once so either direction can be paged using an ordinary, portable SQLite index.
        for amount in ("rp_usdt", "pnl_usdt"):
            vals = [
                (Fraction(v), rid)
                for rid, v in self.db.execute(
                    f"select rowid,{amount} from cases where {amount} is not null"
                )
            ]
            vals.sort()
            rank = 0
            prior = None
            updates = []
            for value, rid in vals:
                if value != prior:
                    rank += 1
                    prior = value
                updates.append((rank, rid))
            self.db.executemany(f"update cases set {amount}_rank=? where rowid=?", updates)
            self.db.execute(
                f"create index if not exists by_{amount} on cases({amount}_rank,cid,uid)"
            )
        self.db.executescript(
            "CREATE INDEX IF NOT EXISTS by_rp ON cases(rp DESC,cid,uid);"
            "CREATE INDEX IF NOT EXISTS by_cid ON cases(cid);"
            "CREATE INDEX IF NOT EXISTS by_study ON cases(study,status);"
        )
        require(
            self.db.execute("pragma integrity_check").fetchone() == ("ok",), "invalid gallery index"
        )
        self.db.commit()
        self.db.close()


def display_row(value: sqlite3.Row) -> Row:
    row = dict(value)
    for k in ("rp_usdt", "pnl_usdt"):
        n = row.get(k)
        row[k] = float(Fraction(n)) if n is not None else None
    return row


def _comparison_data(card: Row) -> Row:
    # Preserve exact rational strings, missing fields and the holding method.
    stats = card["scopes"]["total"].get("stats", {})
    fields = (
        "monthly_rp_pct",
        "monthly_rp_usdt",
        "max_drawdown",
        "spent_max",
        "holding_days",
        "holding_method",
    )
    return {k: stats[k] for k in fields if k in stats} | {"spent_events": "spent_events" in card}


def _comparison_index(db: sqlite3.Connection) -> dict[int, bytes] | None:
    if not db.execute(
        "select 1 from sqlite_master where type='table' and name='comparison_v1'"
    ).fetchone():
        return None
    return dict(db.execute("select card,data from comparison_v1"))


class Gallery:
    def __init__(self, pointer: Path, *, edition: str | None = None):
        token = run.read_json(pointer)["edition"] if edition is None else edition
        require(
            isinstance(token, str)
            and len(token) == 64
            and all(c in "0123456789abcdef" for c in token),
            "invalid catalog edition",
        )
        self.directory: Path = pointer.parent / token
        self.manifest = run.read_json(verified(self.directory / "manifest.json", token))
        require(self.manifest["status"] == "VERIFIED", "unpublished gallery")
        self.parts = chart_parts(self.directory)
        self.starts = []
        offset = 0
        for part in self.parts:
            self.starts.append(offset)
            offset += part.stat().st_size
        names = {"index.sqlite", *(p.name for p in self.parts)}
        require(set(self.manifest["files"]) == names, "incomplete catalog packs")
        for name in names:
            verified(self.directory / name, self.manifest["files"][name])

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(
            (self.directory / "index.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True
        )
        db.row_factory = sqlite3.Row
        return db

    def blob(self, db: sqlite3.Connection, key: int) -> Any:
        record = db.execute("select off,size,sha from blobs where id=?", (key,)).fetchone()
        require(record is not None, "unknown card data")
        index = bisect_right(self.starts, record["off"]) - 1
        with self.parts[index].open("rb") as f:
            f.seek(record["off"] - self.starts[index])
            raw = zlib.decompress(f.read(record["size"]))
        require(
            hashlib.sha256(raw).digest() == record["sha"], "configuration chart checksum mismatch"
        )
        return msgpack.unpackb(raw, raw=False)

    @cached_property
    def _drawdowns(self) -> Row:
        path = self.directory.parents[1] / DRAWDOWN_FILE
        if not path.exists():
            return {}
        doc = minute_series._index(path, DRAWDOWN_FORMAT)
        cases = doc.get("cases")
        if not isinstance(cases, dict):
            raise ValueError("invalid drawdown publication")
        return cases

    def display_card(self, db: sqlite3.Connection, row: Row) -> Row:
        """Overlay verified Equity extrema only on the freshly decoded display copy."""
        card: Row = self.blob(db, row["card"])
        correction = self._drawdowns.get(row["uid"])
        if correction is None:
            return card
        source = db.execute("select sha from sources where study=?", (row["study"],)).fetchone()
        if not source or not source[0] or correction["source"] != source[0]:
            return card
        require(
            bool(card.get("trade_hash")) and correction["trade_hash"] == card["trade_hash"],
            "drawdown trades differ from card",
        )
        first, last = map(date.fromisoformat, row["period"].split(" — "))
        for scope, values in correction["scopes"].items():
            amount, ms = values["max_drawdown"], values["drawdown_ms"]
            require(scope in card["scopes"], "unknown drawdown scope")
            group = card["scopes"][scope]
            require(
                isinstance(amount, str)
                and Fraction(amount) >= Fraction(group["stats"]["max_drawdown"]) >= 0
                and type(ms) is int
                and ms % 60_000 in (0, 1000, 2000, 3000)
                and first <= datetime.fromtimestamp(ms // 1000, UTC).date() <= last,
                "invalid drawdown observation",
            )
            group["stats"]["max_drawdown"] = amount
            group.setdefault("observations", {})["drawdown_ms"] = ms
        return card

    def options(self, db: sqlite3.Connection, column: str) -> list[str]:
        require(column in {"study", "period", "price_order", "status"}, "unknown catalog column")
        return [r[0] for r in db.execute(f"select distinct {column} from cases order by 1")]

    def matching_orders(self, db: sqlite3.Connection, row: Row) -> dict[str, Row]:
        order = row["price_order"]
        siblings = {order: row}
        token = counterpart(row)
        if token is None:
            return siblings
        other = "olhc" if order == "ohlc" else "ohlc"
        peer = db.execute(
            "select * from cases where uid=? and period=? and pairs is ?",
            (token, row["period"], row["pairs"]),
        ).fetchone()
        if peer is not None and peer["price_order"] == other:
            siblings[other] = display_row(peer)
        return dict(sorted(siblings.items()))

    @cached_property
    def comparisons(self) -> dict[str, Comparison]:
        """Read each verified summary once per edition. Never unpack chart series here."""
        amounts: dict[str, Row] = {}
        with closing(self.connect()) as db:
            index = _comparison_index(db)
            for record in db.execute("select * from cases order by card"):
                r = dict(record)
                # The compact legacy index lacks the trade hash needed to bind a correction.
                fixes = self._drawdowns.get(r["uid"], {}).get("scopes", {})
                stats = (
                    _comparison_data(self.display_card(db, r))
                    if index is None or "total" in fixes
                    else msgpack.unpackb(index[r["card"]], raw=False)
                )
                monthly = stats.get("monthly_rp_pct", r["rp"])
                money = stats.get("monthly_rp_usdt", r.get("rp_usdt"))
                drawdown = stats.get("max_drawdown")
                duration = stats.get("holding_days")
                amounts[r["uid"]] = dict(
                    spent_events=stats["spent_events"],
                    peer=counterpart(r),
                    period=r["period"],
                    pairs=r["pairs"],
                    pct=Fraction(monthly) if monthly is not None else None,
                    usdt=Fraction(money) if money is not None else None,
                    duration=Fraction(duration) if duration is not None else None,
                    sampled=stats.get("holding_method") == "minute_bound_3s",
                    dd_pct=ratio(drawdown, stats.get("spent_max")),
                    dd_usdt=Fraction(drawdown) if drawdown is not None else None,
                )
        result = {}
        for key, item in amounts.items():
            peer = amounts.get(item["peer"])
            if not (
                peer
                and peer["peer"] == key
                and item["period"] == peer["period"]
                and item["pairs"] is not None
                and item["pairs"] == peer["pairs"]
            ):
                peer = None
            result[key] = Comparison(
                min(key, item["peer"]) if peer else None,
                lesser(item["pct"], peer["pct"]) if peer else None,
                lesser(item["usdt"], peer["usdt"]) if peer else None,
                item["dd_pct"],
                item["dd_usdt"],
                item["spent_events"],
                item["duration"],
                item["sampled"],
            )
        return result

    @cached_property
    def _ranks(self) -> dict[tuple[str, str], dict[str, int]]:
        # Keep exact ties for SQLite pagination.
        return {}

    def comparison_ranks(self, field: str, units: str) -> dict[str, int]:
        key = field, "days" if field == "holding" else units
        if key not in self._ranks:
            values = {
                token: v
                for token, c in self.comparisons.items()
                if (v := c.value(field, units)) is not None
            }
            ranks = {v: i for i, v in enumerate(sorted(set(values.values())))}
            self._ranks[key] = {token: ranks[v] for token, v in values.items()}
        return self._ranks[key]

    @cached_property
    def _tp_counts(self) -> dict[int, tuple[int, int]]:
        # Signal calendars are shared immutable blobs. Decode each only once per edition.
        counts = {}
        with closing(self.connect()) as db:
            for (key,) in db.execute("SELECT DISTINCT tp FROM cases WHERE tp IS NOT NULL"):
                signal = self.blob(db, key)
                counts[key] = (sum(map(sum, signal["venues"].values())), sum(signal["global_tp"]))
        return counts

    def _where(
        self, db: sqlite3.Connection, search: str, filters: dict[str, str]
    ) -> tuple[str, list[str]]:
        clauses = []
        args: list[str] = []
        if search:
            # Equivalent top-100 strategies share one card. Preserve lookup by
            # every original configuration ID without adding duplicate rows.
            clauses.append(
                "(instr(lower(c.cid),lower(?))>0 or "
                "(c.scenario like 'Топ-100% · также %' and "
                "instr(lower(substr(c.scenario, instr(c.scenario,' · также ') + 9, "
                "instr(c.scenario,'/') - instr(c.scenario,' · также ') - 9)),lower(?))>0))"
            )
            args.extend((search, search))
        for k, v in filters.items():
            if k == "has_spent_events" and v in ("yes", ""):
                if v:
                    db.create_function(
                        "has_spent_events",
                        1,
                        lambda uid: self.comparisons[uid].spent_events,
                        deterministic=True,
                    )
                    clauses.append("has_spent_events(c.uid)")
                continue
            if k == "has_signals" and v in ("yes", ""):
                if v:
                    clauses.append("c.tp is not null")
                continue
            require(k in {"study", "period", "price_order", "status"}, "unknown catalog filter")
            if v:
                clauses.append(f"c.{k}=?")
                args.append(v)
        return (" where " + " and ".join(clauses) if clauses else ""), args

    def summary(
        self, db: sqlite3.Connection, search: str, filters: dict[str, str], units: str
    ) -> tuple[int, Fraction | None]:
        where, args = self._where(db, search, filters)
        pairs: dict[str, Comparison] = {}
        for (token,) in db.execute("select uid from cases c" + where, args):
            c = self.comparisons[token]
            if c.pair and c.value("worst", units) is not None:
                pairs[c.pair] = c
        best = max(
            (v for c in pairs.values() if (v := c.value("worst", units)) is not None),
            default=None,
        )
        return len(pairs), best

    def page(
        self,
        db: sqlite3.Connection,
        search: str,
        filters: dict[str, str],
        sort: str,
        offset: int = 0,
        limit: int = 100,
        *,
        descending: bool | None = None,
        units: str = "pct",
    ) -> tuple[int, list[Row]]:
        require(
            sort in RANK and units in ("pct", "usdt") and 0 < limit <= 500 and offset >= 0,
            "invalid page",
        )
        if descending is None:
            descending = sort in {
                "rp",
                "worst",
                "drawdown",
                "pnl",
                "venue_tp",
                "global_tp",
                "pairs",
            }
        where, args = self._where(db, search, filters)
        total = db.execute("select count(*) from cases c" + where, args).fetchone()[0]
        if offset >= total:
            return int(total), []
        if sort in {"venue_tp", "global_tp"}:
            counts = self._tp_counts
            index = 0 if sort == "venue_tp" else 1
            db.create_function(
                "gallery_tp_count", 1, lambda key: counts[key][index], deterministic=True
            )
        rank = RANK[sort]
        if sort in ("worst", "drawdown", "holding"):
            ranks = self.comparison_ranks(sort, units)
            db.create_function("gallery_rank", 1, ranks.get, deterministic=True)
        if units == "usdt" and sort in ("rp", "pnl"):
            columns = {r[1] for r in db.execute("pragma table_info(cases)")}
            rank = f"c.{sort}_usdt_rank" if f"{sort}_usdt_rank" in columns else "NULL"
        query = (
            "select c.* from cases c"
            + where
            + " order by "
            + rank
            + (" DESC" if descending else " ASC")
            + " NULLS LAST, c.cid, c.uid limit ? offset ?"
        )
        return int(total), [display_row(r) for r in db.execute(query, (*args, limit, offset))]


def _verified_frames(directory: Path, db: sqlite3.Connection) -> Iterator[tuple[int, Any]]:
    cursor = iter(db.execute("select id,sha,off,size from blobs order by off"))
    offset = 0
    for part in chart_parts(directory):
        end = offset + part.stat().st_size
        with part.open("rb") as handle:
            while offset < end:
                entry = next(cursor, None)
                if entry is None:
                    raise ValueError("unindexed chart tail")
                blob, sha, off, size = entry
                require(off == offset and 0 < size <= end - offset, "invalid chart frame extent")
                raw = zlib.decompress(handle.read(size))
                require(hashlib.sha256(raw).digest() == sha, "damaged graph payload")
                yield blob, msgpack.unpackb(raw, raw=False)
                offset += size
    require(next(cursor, None) is None, "truncated chart pack")


def validate(directory: Path, *, index_staging: bool = False) -> Row:
    if index_staging:
        require(not (directory / "manifest.json").exists(), "cannot reindex a published gallery")
    mode = "rw" if index_staging else "ro"
    db = sqlite3.connect((directory / "index.sqlite").as_uri() + f"?mode={mode}", uri=True)
    try:
        require(db.execute("pragma integrity_check").fetchone() == ("ok",), "damaged index")
        frames = 0
        calendars: dict[int, tuple[int, ...]] = {}
        money_calendars: dict[int, tuple[int, ...]] = {}
        timeline_cache: dict[tuple[int, ...], tuple[int, ...]] = {}
        cards: dict[int, int] = {}
        summaries: dict[int, bytes] = {}
        tapes: dict[int, tuple[str, str, str, tuple[int, ...]]] = {}
        linked: dict[int, tuple[str, str]] = {}
        signals: dict[int, tuple[int, ...]] = {}
        comparison_blobs: set[int] = set()
        for blob, value in _verified_frames(directory, db):
            if isinstance(value, bytes):
                points = decode_curve(value)
                times = tuple(p["ms"] for p in points)
                require(
                    bool(times)
                    and times == tuple(sorted(set(times)))
                    and all(any(p[k] is not None for k in GRAPH_FIELDS) for p in points)
                    and all(
                        math.isfinite(p[k])
                        for p in points
                        for k in GRAPH_FIELDS
                        if p[k] is not None
                    ),
                    "invalid financial series",
                )
                calendars[blob] = timeline_cache.setdefault(times, times)
            elif "money_v1" in value:
                times = tuple(p["ms"] for p in decode_money_curve(value))
                money_calendars[blob] = timeline_cache.setdefault(times, times)
            elif value.get("schema") == "grid-exact-spent-events-v1":
                from scripts.portfolio_funding_tapes import load_scopes

                edges = value["edges"]
                require(len(edges) > 1 and edges == sorted(set(edges)), "invalid spent calendar")
                for seconds, _, exceptions in load_scopes(value):
                    require(
                        (not len(seconds) or int(seconds[-1]) * 1000 < edges[-1] - edges[0])
                        and not ((seconds % 60) > 3).any()
                        and all(0 <= i < len(seconds) for i in exceptions),
                        "invalid spent observation",
                    )
                tapes[blob] = (
                    value["config_id"],
                    value["order"],
                    value["trade_hash"],
                    tuple(edges[:-1]),
                )
            elif "scopes" in value:
                scopes = value["scopes"]
                require(
                    "total" in scopes
                    and scopes["total"]["curve"] in calendars
                    and all(s["curve"] is None or s["curve"] in calendars for s in scopes.values())
                    and all(
                        "observed_equity" not in s or s["observed_equity"] in calendars
                        for s in scopes.values()
                    ),
                    "unrecoverable portfolio chart",
                )
                for scope in scopes.values():
                    for nominal, relative in (
                        ("money_curve", "curve"),
                        ("observed_equity_money", "observed_equity"),
                    ):
                        if scope.get(nominal) is not None:
                            require(
                                scope[nominal] in money_calendars
                                and scope.get(relative) in calendars
                                and money_calendars[scope[nominal]] == calendars[scope[relative]],
                                "exact and displayed chart calendars differ",
                            )
                cards[blob] = scopes["total"]["curve"]
                summaries[blob] = msgpack.packb(_comparison_data(value), use_bin_type=True)
                if "spent_events" in value:
                    cid, order, trades, months = tapes[value["spent_events"]]
                    require(
                        trades == value["trade_hash"] and months == calendars[cards[blob]],
                        "spent events do not match trades or months",
                    )
                    linked[blob] = cid, order
            elif value.get("schema") == BUY_GRACE_VIEW:
                cases = value["cases"]
                require(
                    len({c["id"] for c in cases}) == len(cases) == 4
                    and value["control"] in {c["id"] for c in cases}
                    and all(set(c["orders"]) == {"ohlc", "olhc"} for c in cases),
                    "incomplete paired TP comparison",
                )
                for c in cases:
                    for order, row in c["orders"].items():
                        binding = db.execute(
                            "select cid,price_order,card from cases where uid=?", (row["record"],)
                        ).fetchone()
                        require(
                            binding is not None and binding[:2] == (c["id"], order),
                            "comparison links to a different configuration or order",
                        )
                comparison_blobs.add(blob)
            else:
                times = tuple(value["months"])
                require(
                    bool(value["venues"])
                    and all(
                        len(seq) == len(times) and all(type(n) is int and n >= 0 for n in seq)
                        for seq in (value["global_tp"], *value["venues"].values())
                    ),
                    "invalid TP signal series",
                )
                signals[blob] = times
            frames += 1
        for cid, tp, status, name, order in db.execute(
            "select card,tp,status,cid,price_order from cases"
        ):
            require(
                status == "chart"
                and cid in cards
                and (cid not in linked or linked[cid] == (name, order))
                and (tp is None or (tp in signals and signals[tp] == calendars[cards[cid]])),
                "card and TP series differ",
            )
        indexed = db.execute("select info from sources where info like ?", (BUY_GRACE_INFO + "%",))
        require(
            {int(info.removeprefix(BUY_GRACE_INFO)) for (info,) in indexed} == comparison_blobs,
            "incomplete comparison index",
        )
        counts = dict(db.execute("select status,count(*) from cases group by status"))
        require(
            db.execute(
                "select count(*) from cases c left join sources s using(study) "
                "where s.study is null"
            ).fetchone()
            == (0,),
            "missing publication identity",
        )
        require(
            db.execute(
                "select count(*) from cases c left join blobs b on c.card=b.id "
                "left join blobs t on c.tp=t.id where (c.card is not null and b.id is null)"
                " or (c.tp is not null and t.id is null)"
            ).fetchone()
            == (0,),
            "missing card",
        )
        # Reuse the publication verification pass. The home page then needs
        # only the hashed SQLite index, even with many concurrent browser tabs.
        if index_staging:
            db.execute(
                "create table if not exists comparison_v1"
                "(card integer primary key,data blob not null)"
            )
            db.execute("delete from comparison_v1")
            db.executemany("insert into comparison_v1 values(?,?)", summaries.items())
            db.commit()
        index = _comparison_index(db)
        require(index is None or index == summaries, "comparison index differs from verified cards")
        return dict(
            status="VERIFIED",
            schema="grid-results-gallery-v1",
            rows=sum(counts.values()),
            counts=counts,
            distinct_ids=db.execute("select count(distinct cid) from cases").fetchone()[0],
            frames=frames,
            studies=db.execute("select count(*) from sources").fetchone()[0],
            tp_rows=db.execute("select count(*) from cases where tp is not null").fetchone()[0],
            files={
                p.name: run.sha256(p) for p in [*chart_parts(directory), directory / "index.sqlite"]
            },
        )
    finally:
        db.close()
