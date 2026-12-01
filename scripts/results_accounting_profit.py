"""Verified positive realized closures from historical or replayed engine frames."""

from __future__ import annotations

import argparse
import hashlib
import os
import tempfile
import zlib
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any, Self

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep_matrix as matrix
from scripts.research_sweep_binary import FRAME_HEADER
from scripts.results_accounting import Publication, _blocks, _shard, profit_metrics, verified
from scripts.results_viewer_jobs import DetailCatalog

DEFAULT_ROOT = Path("/opt/grid-runs/results-viewer-ssh/closure-profit")
MAGIC = b"GRIDCP1\n"


def profit_stamp(
    pub_sha: str, group: str, period: str, order: str, root: Path = DEFAULT_ROOT
) -> int:
    try:
        return (root / pub_sha / group / period / order).stat().st_mtime_ns
    except FileNotFoundError:
        return 0


def _identity(
    pub: Publication, group: str, period: str, order: str, part: dict[str, Any]
) -> list[Any]:
    return [
        pub.sha256,
        group,
        period,
        order,
        part["first"],
        part["end"],
        part["data_sha256"],
        ["total", *pub.manifest["venues"]],
    ]


def _read(path: Path, identity: list[Any]) -> list[list[Any]]:
    with path.open("rb") as stream:
        header = stream.read(len(MAGIC) + FRAME_HEADER.size)
        if len(header) != len(MAGIC) + FRAME_HEADER.size or not header.startswith(MAGIC):
            raise ValueError("Invalid closure-profit header")
        length, digest = FRAME_HEADER.unpack_from(header, len(MAGIC))
        if not 0 < length <= matrix.MAX_PAYLOAD_BYTES:
            raise ValueError("Invalid closure-profit size")
        payload = stream.read(length)
        if len(payload) != length or stream.read(1):
            raise ValueError("Truncated closure-profit shard or trailing data")
    raw = matrix._verified_payload_bytes(payload, digest)
    stored, records = msgpack.unpackb(raw, raw=False)
    if stored != identity or len(records) != identity[5] - identity[4]:
        raise ValueError("Closure-profit shard belongs to a different publication or scope")
    return list(records)


class ProfitArchive:
    """Look up at most one compact verified shard at a time, in published ordinal order."""

    def __init__(
        self, pub: Publication, group: str, period: str, order: str, *, root: Path = DEFAULT_ROOT
    ) -> None:
        self.pub, self.group, self.period, self.order = pub, group, period, order
        self.directory = root / pub.sha256 / group / period / order
        self.parts = pub._parts(group, period, order) if self.directory.is_dir() else []
        self.firsts = [p["first"] for p in self.parts]
        self.scope_index = {name: i for i, name in enumerate(("total", *pub.manifest["venues"]))}
        self.loaded_first = -1
        self.loaded: list[list[Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.loaded = []
        self.loaded_first = -1

    def enrich(self, row: dict[str, Any], scope: str) -> dict[str, Any]:
        if "profit_closed" in row or not self.parts:
            return row
        ordinal = self.pub.ordinals[self.group][row["config_id"]]
        i = bisect_right(self.firsts, ordinal) - 1
        if i < 0 or ordinal >= self.parts[i]["end"]:
            raise ValueError("Missing accounting ordinal for closure-profit projection")
        part = self.parts[i]
        first = part["first"]
        if first != self.loaded_first:
            try:
                self.loaded = _read(
                    self.directory / f"{first:06}.bin",
                    _identity(self.pub, self.group, self.period, self.order, part),
                )
            except FileNotFoundError:
                self.loaded = []
            self.loaded_first = first
        if not self.loaded:
            return row
        cid, trade_digest, amounts = self.loaded[ordinal - first]
        if cid != row["config_id"] or trade_digest.hex() != row["trade_hash"]:
            raise ValueError("Closure-profit configuration or trades differ")
        profit, signed = amounts[self.scope_index[scope]]
        if Fraction(signed) != Fraction(row["rp"]):
            raise ValueError("Closure-profit signed net differs from the published scope")
        return {**row, **profit_metrics(Fraction(profit), row)}


def _summary_rows(cat: DetailCatalog, scope: str, first: int, end: int) -> Iterator[dict[str, Any]]:
    for page in _blocks(cat, "table", scope, first, end):
        for values in page["rows"]:
            yield dict(zip(page["fields"], values, strict=True))


def write_profit_shard(
    pub: Publication,
    group: str,
    period: str,
    order: str,
    first: int,
    frames: Iterable[dict[str, Any]],
    *,
    root: Path = DEFAULT_ROOT,
) -> Path:
    """Publish one complete immutable shard, only after exhausting and validating its input."""
    part = next((p for p in pub._parts(group, period, order) if p["first"] == first), None)
    if part is None:
        raise ValueError("Unknown closure-profit shard")
    end = part["end"]
    identity = _identity(pub, group, period, order, part)
    scopes = identity[-1]
    records = []
    with closing(DetailCatalog(_shard(pub.root, part))) as catalog:
        tables = [_summary_rows(catalog, scope, first, end) for scope in scopes]
        for ordinal, frame, *rows in zip(range(first, end), frames, *tables, strict=True):
            cid = frame["id"]
            trade_hash = frame["trade_hash"]
            if pub.ordinals[group].get(cid) != ordinal:
                raise ValueError("Closure-profit frame ID or ordinal differs")
            perf = frame["performance"]
            by_venue = {v["venue"]: v["overall"] for v in perf["venues"]}
            if len(by_venue) != len(perf["venues"]) or set(by_venue) != set(scopes[1:]):
                raise ValueError("Closure-profit venue roster differs")
            by_venue["total"] = perf["total"]["overall"]
            amounts = []
            profits = []
            for scope, row in zip(scopes, rows, strict=True):
                stats = by_venue[scope]
                profit, loss = (
                    Fraction(stats["net_profit_closed"]),
                    Fraction(stats["net_loss_closed"]),
                )
                signed = Fraction(row["rp"])
                if (
                    row["config_id"] != cid
                    or row["trade_hash"] != trade_hash
                    or row["start_ms"] != stats["start_ms"]
                    or row["end_ms"] != stats["end_ms"]
                    or min(profit, loss) < 0
                    or profit - loss != signed
                ):
                    raise ValueError(f"Closure-profit verification failed for {cid}/{scope}")
                amounts.append([str(profit), str(signed)])
                profits.append(profit)
            if profits[0] != sum(profits[1:]):
                raise ValueError("Portfolio closure profit does not match venues")
            records.append([cid, bytes.fromhex(trade_hash), amounts])

    raw = msgpack.packb([identity, records], use_bin_type=True)
    compressed = zlib.compress(raw, 3)
    if max(len(raw), len(compressed)) > matrix.MAX_PAYLOAD_BYTES:
        raise ValueError("Closure-profit shard too large")
    destination = root / pub.sha256 / group / period / order / f"{first:06}.bin"
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = MAGIC + FRAME_HEADER.pack(len(compressed), hashlib.sha256(raw).digest()) + compressed
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
            try:
                os.link(temporary, destination)
            except FileExistsError:
                if destination.read_bytes() != encoded:
                    raise ValueError("Conflicting existing closure-profit shard") from None
        finally:
            temporary.unlink(missing_ok=True)
    directory = os.open(destination.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return destination


def _matrix_original(directory: Path, first: int, end: int) -> Iterator[dict[str, Any]]:
    # Decode the overall statistics once for all venues. Monthly statistics have
    # already been validated by the archive and are irrelevant to this projection.
    with (
        closing(matrix._readonly(directory / "results.sqlite")) as db,
        (directory / "results.bin").open("rb") as data,
    ):
        for offset, size, sha in db.execute(
            "SELECT offset,size,sha256 FROM configurations "
            "WHERE ordinal>=? AND ordinal<? ORDER BY ordinal",
            (first, end),
        ):
            payload = matrix._read_payload(data, offset, size, sha)
            record = msgpack.unpackb(matrix._verified_payload_bytes(payload, sha), raw=False)
            if len(record) != len(matrix.RESULT_FIELDS) + 1:
                raise ValueError("Invalid matrix result layout")
            extra = record[-1]["performance"]
            if set(extra) not in ({"binary_monthly_v1"}, {"binary_monthly_v2"}):
                raise ValueError("Unsupported archive statistics")
            (scopes,) = extra.values()
            total, venues = scopes
            for scope in (total, *venues):
                scope[3] = []
            yield {
                "id": record[0],
                "trade_hash": record[7].hex(),
                "performance": matrix._unpack_performance(extra),
            }


def from_originals(pub: Publication, root: Path, groups: list[str]) -> None:
    """Only the historical publication has matching original frames for these scenarios."""
    from scripts import run_accounting_study as study
    from scripts.research_sweep import read_json
    from scripts.results_shortlist import load

    if pub.sha256 != study.BASE_PUBLICATION_SHA:
        raise ValueError("Historical original frames are only bound to the original publication")
    if "shortlist" in groups:
        annual = load(study.VIEW / "monthly-target.bin", pub.manifest["shortlist_sha256"])
        history = load(study.VIEW / "continuous-history-v1.bin", pub.manifest["history_sha256"])
        inputs = dict(
            shortlist=annual,
            history=history,
            publication=read_json(
                verified(study.TOP / "publication.json", history["history_publication_sha256"])
            ),
            template=read_json(
                verified(pub.root / "matrix-template.json", pub.manifest["matrix_template_sha256"])
            ),
        )
        for period in ("overall", "history"):
            for order in ("olhc", "ohlc"):
                for part in pub._parts("shortlist", period, order):
                    first = part["first"]
                    frames = (
                        study._input_short(inputs, idx, period, order)[2]
                        for idx in range(first, part["end"])
                    )
                    write_profit_shard(pub, "shortlist", period, order, first, frames, root=root)
    if "matrix" in groups:
        for period, directory in (("overall", study.FRESH), ("history", study.ORIGINAL)):
            # The publication pins the whole archive, each indexed frame has its own checksum,
            # and we match each decoded configuration and its per-scope amounts to this replay.
            verified(directory / "results.bin", pub.manifest["archives_sha256"][period])
            proof_path = (
                study.FRESH.parent / "fresh-analysis/receipt.json"
                if period == "overall"
                else study.ARCHIVE
                / "results-viewer-ssh/depth-matrix-20261122-nc93lrj3/final-publication.json"
            )
            proof = read_json(proof_path)
            if proof["binary_sha256"] != pub.manifest["archives_sha256"][period]:
                raise ValueError("Matrix source receipt differs from pinned publication")
            verified(directory / "results.sqlite", proof["index_sha256"])
            for part in pub._parts("matrix", period, "ohlc"):
                first = part["first"]
                source = _matrix_original(directory, first, part["end"])
                write_profit_shard(pub, "matrix", period, "ohlc", first, source, root=root)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("publication", type=Path)
    parser.add_argument("--output", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--group", choices=["shortlist", "matrix"], action="append")
    args = parser.parse_args()
    from_originals(
        Publication(args.publication), args.output, args.group or ["shortlist", "matrix"]
    )


if __name__ == "__main__":
    main()
