"""Rebuild a pinned, offline edition of the seven-venue calendar.

python -m scripts.review_delistings validates the facts, archive and existing outputs.
--publish NEW_DIR only materializes the reviewed edition. No calendar is overwritten.
The input facts are normalized extracts from the listed official announcements.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit

from scripts.delist_calendar import END, HOSTS, MINUTE, START, Row, block_minute, compile_calendar
from scripts.mr_inputs import link_calendar
from scripts.research_accounting_output import require
from scripts.research_sweep import sha256

ROOT = Path("/opt/grid-runs")
REVIEW = ROOT / "shared-research-inputs/notice-audit-20261230"
BASE = Path(__file__).resolve().parents[1] / "research"


def _ms(value: str) -> int:
    return int(datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=UTC).timestamp()) * 1000


def _url(value: str, venue: str) -> str:
    parsed = urlsplit(value)
    require(
        parsed.scheme == "https" and parsed.netloc == HOSTS[venue] and bool(parsed.path),
        "notice URL",
    )
    return parsed.path.rsplit("/", 1)[-1]


def _verified(folder: Path, digest: str) -> Path:
    require(len(digest) == 64 and all(c in "0123456789abcdef" for c in digest), "invalid digest")
    p = folder / f"{digest}.txt"
    require(p.is_file() and sha256(p) == digest, "changed notice evidence")
    return p


def _xt(fact: Row, digest: str, roster: dict[str, Row]) -> list[Row]:
    """XT omits zone on publication/update, but supplies UTC for removal."""
    require(fact["issuer"] == "XT" and fact["notice"] == "spot removal", "unreviewed event")
    _url(fact["url"], "xt")
    stop = _ms(fact["stop_utc"])
    latest = _ms(fact["displayed"]) + 12 * 60 * MINUTE
    block = block_minute(latest, stop)
    require(START <= block < END and fact["symbols"], "outside review window")
    rows = []
    for symbol in fact["symbols"]:
        key = "xt:" + symbol
        require(
            key in roster and roster[key]["venue"] == "xt" and symbol.endswith("/USDT"),
            "unknown market",
        )
        require(roster[key]["last_ms"] < stop, "review later candles before permanent stop")
        rows.append(
            dict(
                id=key,
                sha256=roster[key]["sha256"],
                block_ms=block,
                published_ms=None,
                notice_upper_bound_ms=latest,
                stop_ms=stop,
                resume_ms=0,
                url=fact["url"],
                evidence_sha256=digest,
            )
        )
    return rows


def _gate(
    fact: Row, digest: str, roster: dict[str, Row], archive: Path, legacy: Row, base: Row
) -> Row:
    require(
        fact["issuer"] == "Gate" and fact["ticker_only"] is True and fact["ratio"] == "1:1",
        "unexpected conversion",
    )
    key, target = fact["market"], fact["to"]
    require(
        key in roster
        and key != target
        and all(m.startswith("gate:") and m.endswith("/USDT") for m in (key, target)),
        "rename identity",
    )
    ref = _url(fact["source"], "gate")
    old = legacy.get(ref, {}).get("evidence_sha256")
    if old:
        _verified(archive / "evidence", old)
    published = _ms(fact["published_utc"])
    block = published + MINUTE
    stop = _ms(fact["spot_stop_utc"]) if fact["spot_stop_utc"] else None
    require(START <= block < END and (stop is None or stop >= block), "invalid rename schedule")
    if stop is None:
        require(fact["spot_stop_note"].startswith("Already suspended"), "missing stop time")
    resume_url = fact["completion_notice"]
    resume = notice = None
    if resume_url:
        _url(resume_url, "gate")
        resume = _ms(fact["reopen_utc"])
        notice = _ms(fact["completion_publication_utc"])
        require((stop or block) <= notice < resume, "invalid reopening schedule")
    else:
        require(
            not fact["reopen_utc"] and not fact["completion_publication_utc"],
            "missing resumption notice",
        )
    successor = roster.get(target, {})
    if successor.get("in_plan"):
        require(
            resume is not None and successor["first_ms"] >= resume,
            "missing or overlapping successor history",
        )
    reuse = next(
        (r["resume_ms"] for r in base["events"] if r["id"] == key and r["stop_ms"] == stop), None
    )
    return dict(
        id=key,
        to_id=target,
        ratio="1:1",
        published_ms=published,
        block_ms=block,
        stop_ms=stop,
        actionable_stop_ms=stop or block,
        resume_ms=resume,
        resume_notice_ms=notice,
        url=fact["source"],
        resume_url=resume_url,
        evidence_sha256=digest,
        archive_sha256=old,
        source_in_plan=roster[key]["in_plan"],
        target_in_plan=successor.get("in_plan", False),
        first_target_ms=successor.get("first_ms"),
        reuse_ms=reuse,
    )


def _merge(base: Row, extra: list[Row], roster: dict[str, Row]) -> Row:
    """This edition adds only new XT markets without a previous listing cycle."""
    result = deepcopy(base)
    keys = {r["id"] for r in extra}
    require(
        len(keys) == len(extra) and not keys.intersection(r["id"] for r in base["events"]),
        "overlapping listing windows",
    )
    info = result["coverage"]["xt"]
    info["notices"] += len({r["evidence_sha256"] for r in extra})
    info["events"] += len(extra)
    info["unknown_publication"] += len(extra)
    added = sum(roster[k]["in_plan"] for k in keys)
    info["admitted_events"] += added
    info["admitted_markets"] += added
    info["early_without_matching_notice"] = sorted(
        set(info["early_without_matching_notice"]) - keys
    )
    result["events"].extend(extra)
    result["events"].sort(key=lambda r: (r["block_ms"], r["id"], r["stop_ms"]))
    return result


def compile_review(
    manifest: Row, evidence: Path, sources: Path, archive: Path, baseline: Path
) -> dict[str, Row]:
    require(
        manifest["schema"] == "grid-reviewed-market-notices-v1"
        and sha256(baseline) == manifest["baseline_sha256"],
        "incompatible baseline",
    )
    with archive.open() as stream:
        roster = {r["id"]: r for r in map(json.loads, stream) if r["quote"] == "USDT"}
    base = compile_calendar(sources, archive, [r for r in roster.values() if r["in_plan"]])
    require(base == json.loads(baseline.read_bytes()), "archived calendar mismatch")
    gate = sources / "gate"
    legacy = json.loads((gate / "renames.json").read_bytes()) | json.loads(
        (gate / "identities.json").read_bytes()
    )
    renames = []
    for digest in manifest["renames"]:
        fact = json.loads(_verified(evidence, digest).read_bytes())
        renames.append(_gate(fact, digest, roster, gate, legacy, base))
    require(len(renames) == len({r["id"] for r in renames}), "duplicate rename")
    extra = []
    for digest in manifest["additional"]:
        fact = json.loads(_verified(evidence, digest).read_bytes())
        extra.extend(_xt(fact, digest, roster))
    extra.sort(key=lambda r: (r["block_ms"], r["id"], r["stop_ms"]))
    return {
        "renames.json": dict(
            schema="grid-reviewed-rename-notices-v1",
            ratio="1:1",
            start_ms=START,
            end_ms=END,
            events=renames,
        ),
        "additional.json": dict(schema="grid-reviewed-additional-stops-v1", events=extra),
        "delistings_v1.json": _merge(base, extra, roster),
    }


def verify_outputs(
    folder: Path, tables: dict[str, Row], expected: dict[str, str], *, publish: bool = False
) -> None:
    require(tables.keys() == expected.keys(), "incomplete edition")
    output = {}
    for name, table in tables.items():
        data = (json.dumps(table, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
        require(hashlib.sha256(data).hexdigest() == expected[name], "unreviewed edition")
        path = folder / name
        if path.exists() or path.is_symlink() or not publish:
            require(path.read_bytes() == data, "different edition already present")
        else:
            output[path] = data
    if output:
        folder.mkdir(parents=True, exist_ok=True)
        for path, data in output.items():
            link_calendar(path, data)


def audit_coverage(dataset: Path, archive: Path, calendar: Row) -> Row:
    """Measure gaps without using the end of a candle series to infer a trading stop."""
    np = import_module("numpy")
    with archive.open() as stream:
        markets = [r for r in map(json.loads, stream) if r["quote"] == "USDT"]
    require(calendar["archive_sha256"] == sha256(archive), "wrong archive")
    stops = {r["id"] for r in calendar["events"]}

    def inspect(row: Row) -> tuple[str, int, int, int]:
        path = dataset / row["file"]
        require(path.stat().st_size % 24 == 0, "truncated candle")
        t = np.memmap(path, dtype=[("ms", "<i8"), ("ohlc", "<f4", 4)], mode="r")["ms"]
        start, end = t.searchsorted([START, END])
        times = t[start:end]
        gaps = np.diff(times)
        require(bool(np.all(gaps > 0)), "unordered candles")
        return row["id"], len(times), int(t[-1]), int(gaps.max(initial=0))

    report: Row = {
        v: dict(in_window=0, gap_24h=0, gap_7d=0, early_without_notice=[]) for v in HOSTS
    }
    with ThreadPoolExecutor(max_workers=8) as workers:
        for key, count, last, gap in workers.map(inspect, markets):
            if not count:
                continue
            fields = report[key.split(":")[0]]
            fields["in_window"] += 1
            fields["gap_24h"] += int(gap >= 86_400_000)
            fields["gap_7d"] += int(gap >= 7 * 86_400_000)
            if last < END - MINUTE and key not in stops:
                fields["early_without_notice"].append(key)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review", type=Path, default=REVIEW)
    parser.add_argument("--publish", type=Path)
    parser.add_argument("--candles", type=Path, help="Optional read-only scan of crypto_1m")
    parser.add_argument("--sources", type=Path, default=ROOT / "delist-20261218/sources")
    parser.add_argument(
        "--archive", type=Path, default=ROOT / "unit-audit-20261218/scan/sources.jsonl"
    )
    args = parser.parse_args()
    manifest = json.loads((BASE / "notice_review_v1.json").read_bytes())
    tables = compile_review(
        manifest, args.review / "evidence", args.sources, args.archive, BASE / "delistings_v1.json"
    )
    verify_outputs(
        args.publish or args.review, tables, manifest["outputs"], publish=args.publish is not None
    )
    print(json.dumps({k: len(v["events"]) for k, v in tables.items()}, sort_keys=True))
    if args.candles:
        print(json.dumps(audit_coverage(args.candles, args.archive, tables["delistings_v1.json"])))


if __name__ == "__main__":
    main()
