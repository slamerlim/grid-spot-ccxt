"""Read audited funding tapes once, including compressed packets, without extracting them."""

from __future__ import annotations

import hashlib
import statistics
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from fractions import Fraction as F
from pathlib import Path
from typing import IO, Any

import msgpack  # type: ignore[import-untyped]

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import FRAME_HEADER, MAX_FRAME_BYTES
from scripts.results_accounting import DAY, METRICS, verified

Row = dict[str, Any]
SPENT, USED, RP = (METRICS.index(k) for k in ("spent", "quote_used", "rp"))


@contextmanager
def _series(folder: Path, summary: Row) -> Iterator[IO[bytes]]:
    packed = folder / "packed"
    if not packed.exists():
        raw = folder / "engine/series.bin"
        require(storage._size(raw) == summary["portfolio_phases_v1"]["bytes"], "series size")
        with raw.open("rb") as stream:
            yield stream
        return
    expected = {
        summary[k]["file"]: summary[k]["sha256"]
        for k in ("portfolio_phases_v1", "binary_configurations")
    }
    info = storage._manifest(folder, expected)["series.bin"]
    archive = packed / "series.bin.zst"
    require(storage._size(archive) == info["packed_bytes"], "packed series size")
    with subprocess.Popen(["zstd", "-qdc", "--", archive], stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None
        with proc.stdout:
            yield proc.stdout
        require(proc.wait() == 0, "cannot decode packed series")


def _frames(
    stream: IO[bytes],
    tape: Row,
    kinds: tuple[bytes, ...] = (b"balance_day_v1", b"portfolio_phase_v1"),
) -> Iterator[Row]:
    digest = hashlib.sha256()
    remaining = tape["bytes"]
    while header := stream.read(FRAME_HEADER.size):
        require(len(header) == FRAME_HEADER.size, "truncated frame header")
        size, checksum = FRAME_HEADER.unpack(header)
        remaining -= FRAME_HEADER.size + size
        require(remaining >= 0 and 0 < size <= MAX_FRAME_BYTES, "invalid series frame size")
        raw = stream.read(size)
        require(len(raw) == size and hashlib.sha256(raw).digest() == checksum, "bad series frame")
        digest.update(header)
        digest.update(raw)
        if any(kind in raw for kind in kinds):
            yield msgpack.unpackb(raw, raw=False)
    require(remaining == 0 and digest.hexdigest() == tape["sha256"], "series checksum")


def _rates(rp: F, peak: F, values: list[F]) -> Row:
    rp30 = rp * 30 / len(values)

    def percent(amount: F) -> float | None:
        return float(100 * rp30 / amount) if amount else None

    out = dict(rp30=str(rp30), rp30_peak_pct=percent(peak))
    for key, amount in (
        ("peak", max(values)),
        ("mean", sum(values, F()) / len(values)),
        ("median", statistics.median(values)),
    ):
        out[f"occupied_{key}"] = str(amount)
        suffix = "" if key == "peak" else "_" + key
        out[f"rp30_occupied{suffix}_pct"] = percent(amount)
    return out


def daily_metrics(folder: Path, rows: list[Row], events: list[Row]) -> dict[str, Row]:
    """Count fills on every venue sharing an affected ticker, even in the control run."""
    with storage._locked(folder):
        receipt = run.read_json(folder / "verified.json")
        plan = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
        summary = run.read_json(verified(folder / "engine/summary.json", receipt["summary_sha256"]))
        tape = summary["portfolio_phases_v1"]
        start, end = plan["start_ms"], plan["end_ms"]
        days = (end - start) // DAY
        configs = {r["config_id"]: r for r in rows}
        require(
            0 < days <= 730
            and start % DAY == end % DAY == 0
            and tape["file"] == "series.bin"
            and len(configs) == len(rows) > 0
            and configs.keys() <= {c["id"] for c in plan["configurations"]}
            and all(
                r["days"] == days
                and r["series_sha256"] == tape["sha256"]
                and r.get("packet", folder.name) == folder.name
                for r in rows
            ),
            "inconsistent dates, strategies or packet hashes",
        )
        tickers = {e["ticker"] for e in events}
        affected = [s["id"] for s in plan["sources"] if s["symbol"].split("/")[0] in tickers]
        markets = {cid: {k: dict(buy=0, sell=0) for k in affected} for cid in configs}
        total = {cid: [0, 0] for cid in configs}
        closes: dict[str, list[F]] = {cid: [] for cid in configs}
        closing_rp: dict[str, F] = {}
        with _series(folder, summary) as stream:
            for e in _frames(stream, tape):
                cid = e["config_id"]
                if cid not in configs:
                    continue
                if e["kind"] == "portfolio_phase_v1":
                    for key, buy, _, _ in e["fills"]:
                        require(type(buy) is bool, "invalid fill side")
                        total[cid][int(not buy)] += 1
                        if key in markets[cid]:
                            markets[cid][key]["buy" if buy else "sell"] += 1
                elif e["kind"] == "balance_day_v1" and e["scope_index"] == 0:
                    values = closes[cid]
                    repeat = e.get("repeat_buckets", 1)
                    require(
                        e["scope"] == "all"
                        and e["day_ms"] == start + len(values) * DAY
                        and type(repeat) is int
                        and 1 <= repeat <= days - len(values),
                        "invalid or missing UTC day",
                    )
                    # Both balances refer to the same close. Intraday highs may not coincide.
                    bars = e["ohlc"]
                    spent, used = F(bars[SPENT][3]), F(bars[USED][3])
                    require(min(spent, used) >= 0, "negative occupied capital")
                    values.extend([spent + used] * repeat)
                    closing_rp[cid] = F(bars[RP][3])
    result = {}
    for cid, row in configs.items():
        require(len(closes[cid]) == days and closing_rp[cid] == F(row["rp"]), "daily RP mismatch")
        require(total[cid] == [row["buy_count"], row["sell_count"]], "fill counts mismatch")
        rates = _rates(closing_rp[cid], F(row["spent_peak"]), closes[cid])
        result[cid] = dict(rates, markets=markets[cid])
    return result
