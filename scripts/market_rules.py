"""Compile dated spot LIMIT terms over the frozen seven-venue research roster.

An observation supplies only fields it actually documents. Missing fields retain the
original declared assumption, never the prior denomination's observed terms. The
optional old-denomination BUY mask is retrospective and is NOT a tradable signal.
"""

from __future__ import annotations

import hashlib
import json
import re
from base64 import b32encode
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scripts.backtest_usdt import BAR, Records
from scripts.delist_calendar import END, HOSTS, MINUTE, START
from scripts.mr_inputs import write_calendar_json
from scripts.research_accounting_output import require
from scripts.research_sweep import sha256, write_json
from scripts.research_sweep_matrix import _digest
from scripts.research_sweep_sources import _decimal
from scripts.shared_research_inputs import source_path

Row = dict[str, Any]
ARCHIVE = Path("/opt/grid-runs/full-archive-risk-rules-20261202.0BTAyWjg")
YEAR = 1761955200000
BUY = {"amount_tick", "min_amount", "min_cost"}
CORE = BUY | {"price_tick"}
LIMITS = CORE | {"max_amount", "max_cost"}
RECEIPTS = {
    "gate": "8844e3c5e24c88bda088442e6fea22bf16cbcb92d9c1bd162af3a372313705f5",
    "bitfinex": "b58eb78d4389853380fd3ad284dcfca4e6e6904639f2c33c4bcd31069e63acd3",
}


def _time(ms: int) -> int:
    require(type(ms) is int and ms > 0, "invalid market rules timestamp")
    return ((ms + MINUTE - 1) // MINUTE) * MINUTE


def _gate_rules(row: Row) -> Row:
    """The market_order_max_* limits do not apply to the simulated LIMITs."""
    changes = {"min_amount": row["min_base_amount"], "min_cost": row["min_quote_amount"]}
    for field, key in (("amount_tick", "amount_precision"), ("price_tick", "precision")):
        n = row[key]
        require(type(n) is int and 0 <= n <= 30, "invalid Gate precision")
        changes[field] = format(Decimal(1).scaleb(-n), "f")
    for field, key in (("max_amount", "max_base_amount"), ("max_cost", "max_quote_amount")):
        if key in row:
            changes[field] = row[key]
    return changes


def _catalogues(roster: dict[str, Row], audit: list[Row]) -> list[Row]:
    """Validate archived bytes against both the stored SHA-256 and the CDX digest."""
    observations = []
    for venue, pinned in RECEIPTS.items():
        folder = ARCHIVE / (venue + "-archived-catalogues")
        raw = source_path(folder / "receipt.json").read_bytes()
        require(hashlib.sha256(raw).hexdigest() == pinned, "archive receipt changed")
        for entry in json.loads(raw):
            date = datetime.strptime(entry["timestamp"], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
            observed = int(date.timestamp()) * 1000
            at = _time(observed)
            item = dict(
                venue=venue,
                observed_ms=observed,
                at_ms=at,
                url=entry["archive_url"],
                sha256=entry["sha256"],
                path=entry["path"],
            )
            audit.append(item)
            if observed < START or at >= END:
                item["excluded"] = "outside_window"
                continue
            path = Path(entry["path"])
            require(path.resolve().parent == folder.resolve(), "archive path changed")
            data = source_path(path).read_bytes()
            require(hashlib.sha256(data).hexdigest() == entry["sha256"], "catalogue changed")
            digest = b32encode(hashlib.sha1(data, usedforsecurity=False).digest()).decode()
            match = digest == entry["digest"]
            require(entry["archive_digest_matches"] is match, "CDX verification changed")
            if not match:
                item["excluded"] = "archive_digest_mismatch"
                continue
            # No verified in-window Bitfinex archive in the pinned receipts.
            require(venue == "gate" and entry["http_status"] == 200, "unsupported catalogue")
            markets = json.loads(data)
            require(len(markets) == entry["records"], "catalogue record count changed")
            seen = set()
            for row in markets:
                if row["quote"] != "USDT" or row["trade_status"] != "tradable":
                    continue
                key = "gate:" + row["base"] + "/USDT"
                s = roster.get(key)
                if not s or not s["first_ms"] <= observed <= s["last_ms"]:
                    continue
                require(row["id"] == row["base"] + "_USDT" and key not in seen, key)
                seen.add(key)
                observations.append(
                    dict(
                        id=key,
                        at_ms=at,
                        observed_ms=observed,
                        changes=_gate_rules(row),
                        evidence_sha256=entry["sha256"],
                        kind="snapshot",
                    )
                )
            item["matched"] = len(seen)
    return observations


def _notices(directory: Path, roster: dict[str, Row]) -> tuple[list[Row], str]:
    raw = source_path(directory / "notices.json").read_bytes()
    notices = json.loads(raw)
    require(isinstance(notices, list), "expected a list of spot notices")
    result = []
    hashes: dict[Path, str] = {}
    for n in notices:
        key = n["id"]
        require(key in roster, f"unknown notice market {key}")
        url = urlsplit(n["url"])
        host = HOSTS[roster[key]["venue"]]
        require(url.scheme == "https" and url.netloc == host and bool(url.path), "notice URL")
        require(not Path(n["evidence_path"]).is_absolute(), "relative evidence path required")
        path = directory / n["evidence_path"]
        require(
            path.resolve().is_relative_to(directory.resolve()), "notice outside evidence folder"
        )
        if path not in hashes:
            hashes[path] = sha256(source_path(path))
        require(hashes[path] == n["evidence_sha256"], "notice evidence changed")
        at = _time(n["effective_ms"])
        require(START <= n["effective_ms"] <= at < END, "invalid notice date")
        cancel, off_tick = n["cancel"], n.get("cancel_off_tick", False)
        require(
            type(cancel) is bool
            and type(off_tick) is bool
            and not (cancel and off_tick)
            and (not off_tick or "price_tick" in n["changes"]),
            "invalid cancellation instruction",
        )
        # A notice may quote the old value but cannot prove when that value began.
        result.append(dict(n, at_ms=at, kind="notice"))
    return result, hashlib.sha256(raw).hexdigest()


def _versions(
    s: Row, units: list[Row], listings: list[Row], observations: list[Row]
) -> tuple[list[Row], list[Row]]:
    key, fallback = s["id"], s["rules"]
    require(fallback.keys() >= CORE, f"incomplete frozen rules {key}")
    for u in units:
        require(
            _time(u["suspension_ms"]) == u["suspension_ms"] <= u["at_ms"] == _time(u["at_ms"]),
            "invalid token timestamp",
        )
    for d in listings:
        require(
            _time(d["stop_ms"]) == d["stop_ms"]
            and (not d["resume_ms"] or d["stop_ms"] <= d["resume_ms"] == _time(d["resume_ms"])),
            "invalid delisting timestamp",
        )
    conversions = {u["at_ms"] for u in units if START < u["at_ms"] < END}
    relistings = {
        d["resume_ms"] for d in listings if max(START, d["stop_ms"]) < d["resume_ms"] < END
    }
    pauses = [(u["suspension_ms"], u["at_ms"]) for u in units]
    pauses += [(d["stop_ms"], d["resume_ms"] or END) for d in listings]
    boundaries = sorted({START, *conversions, *relistings, END})
    by_time: dict[int, list[Row]] = defaultdict(list)
    for obs in observations:
        at = obs["at_ms"]
        if obs["kind"] == "snapshot" and (
            (at in boundaries and obs["observed_ms"] < at)
            or any(lo <= at < hi or lo <= obs["observed_ms"] < hi for lo, hi in pauses)
        ):
            continue
        by_time[at].append(obs)
    versions, segments = [], []
    for left, right in pairwise(boundaries):
        # No inference across denomination changes or re-use of a ticker.
        rules = fallback.copy()
        observed: set[str] = set()
        old = right in conversions
        times = sorted({left, *(t for t in by_time if left <= t < right)})
        for at, until in zip(times, [*times[1:], right], strict=True):
            before = rules.copy(), observed.copy()
            cancel = off_tick = False
            official: dict[str, str] = {}
            references = []
            # An official effective time overrides a snapshot in the same minute.
            for obs in sorted(by_time[at], key=lambda o: o["kind"] == "notice"):
                changes = obs["changes"]
                require(bool(changes) and changes.keys() <= LIMITS, "invalid rule changes")
                for field, value in changes.items():
                    text = format(_decimal(value, field, positive=True), "f")
                    if obs["kind"] == "notice":
                        require(
                            field not in official or Decimal(official[field]) == Decimal(text),
                            f"conflicting official notices {key} {at} {field}",
                        )
                        official[field] = text
                    rules[field] = text
                    observed.add(field)
                references.append(obs["evidence_sha256"])
                cancel |= obs.get("cancel", False)
                off_tick |= obs.get("cancel_off_tick", False)
            for field in ("amount", "cost"):
                maximum = rules.get("max_" + field)
                if maximum is not None:
                    require(
                        Decimal(maximum) >= Decimal(rules["min_" + field]),
                        f"inconsistent market rules {key}",
                    )
            assumed = sorted((rules.keys() & LIMITS) - observed)
            blocked = old and bool(BUY - observed)
            if at == left or before != (rules, observed) or cancel or off_tick:
                event = dict(
                    id=key,
                    sha256=s["sha256"],
                    at_ms=at,
                    rules=rules.copy(),
                    block_buy=blocked,
                    assumed=assumed,
                    cancel=cancel,
                )
                if off_tick and not cancel:
                    event["cancel_off_tick"] = True
                versions.append(event)
            segments.append(
                dict(
                    from_ms=at,
                    until_ms=until,
                    epoch_ms=left,
                    old_denomination=old,
                    assumed=assumed,
                    unknown_maxima=sorted((LIMITS - CORE) - rules.keys()),
                    block_buy=blocked,
                    evidence=references,
                    rule_at_ms=versions[-1]["at_ms"],
                )
            )
    return versions, segments


def _coverage(s: Row, segments: list[Row], counts: dict[str, Counter[str]]) -> None:
    """Count source rows within each interval, excluding missing minutes."""
    with closing(Records(Path(s["path"]), BAR)) as bars:
        require(
            list(bars.before) == s["identity"] and bars.count == s["records"],
            f"source changed {s['id']}",
        )
        left = bars.before_time(START - 1)
        year = bars.before_time(YEAR - 1)
        for segment in segments:
            right = bars.before_time(segment["until_ms"] - 1)
            segment["rows"] = right - left
            segment["annual_rows"] = max(0, right - max(left, year))
            left = right
        bars.unchanged()
    for period, field in (("24", "rows"), ("12", "annual_rows")):
        c = counts[period]
        c["pairs"] += 1
        c["pairs_with_rows"] += any(v[field] for v in segments)
        c["pairs_with_dated_terms"] += any(
            v[field] and CORE.difference(v["assumed"]) for v in segments
        )
        c["pairs_with_observed_minimum"] += any(
            v[field] and not BUY.intersection(v["assumed"]) for v in segments
        )
        c["pairs_b2_affected"] += any(v[field] and v["block_buy"] for v in segments)
        for v in segments:
            n = v[field]
            c["rows"] += n
            c["rows_with_all_core_terms"] += n if not CORE.intersection(v["assumed"]) else 0
            c["rows_with_assumed_minimum"] += n if BUY.intersection(v["assumed"]) else 0
            c["rows_old_denomination"] += n if v["old_denomination"] else 0
            c["rows_blocked_b2"] += n if v["block_buy"] else 0


def compile_calendar(
    sources: list[Row], units: list[Row], delistings: Row, evidence: Path, output: Path
) -> Row:
    """Write the audit sidecar and return a compact, immutable replay calendar."""
    roster = {s["id"]: s for s in sources}
    require(bool(roster) and len(roster) == len(sources), "duplicate or empty rule roster")
    files: dict[Path, str] = {}
    for key, s in roster.items():
        require(
            s["venue"] in HOSTS
            and key == s["venue"] + ":" + s["symbol"]
            and s["symbol"].endswith("/USDT")
            and bool(re.fullmatch("[a-f0-9]{64}", s["sha256"])),
            "market identity mismatch",
        )
        ref = s["rules_snapshot"]
        path = Path(ref.get("path") or ref["snapshot_path"])
        if path not in files:
            files[path] = sha256(source_path(path))
        require(files[path] == (ref.get("sha256") or ref["snapshot_sha256"]), "snapshot changed")
    snapshots: list[Row] = []
    notices, digest = _notices(evidence, roster)
    observations: dict[str, list[Row]] = defaultdict(list)
    for row in [*_catalogues(roster, snapshots), *notices]:
        observations[row["id"]].append(row)
    swaps: dict[str, list[Row]] = defaultdict(list)
    listings: dict[str, list[Row]] = defaultdict(list)
    for actions, target in ((units, swaps), (delistings["events"], listings)):
        for action in actions:
            key = action["id"]
            require(key in roster and action["sha256"] == roster[key]["sha256"], "source mismatch")
            target[key].append(action)
    coverage: dict[str, dict[str, Counter[str]]] = {}
    events = []
    pairs = {}
    for key, s in sorted(roster.items()):
        versions, segments = _versions(s, swaps[key], listings[key], observations[key])
        counts = coverage.setdefault(s["venue"], {"12": Counter(), "24": Counter()})
        _coverage(s, segments, counts)
        pairs[key] = dict(segments=segments, fallback=s["rules_snapshot"])
        events.extend(versions)
    events.sort(key=lambda row: (row["at_ms"], row["id"]))
    inputs = dict(
        units=_digest(units),
        delistings=_digest(delistings),
        notices=digest,
        sources=_digest(sources),
        receipts=RECEIPTS,
    )
    path = output / "rule-coverage.json"
    write_json(
        path,
        dict(
            schema="market_rules_coverage_v1",
            inputs=inputs,
            coverage=coverage,
            pairs=pairs,
            snapshots=snapshots,
            notices=len(notices),
            events_sha256=_digest(events),
            interpretation="Dated terms apply within a denomination. Counts refer to bars. "
            "Undated fields use frozen assumptions. B2 is a retrospective sensitivity.",
        ),
    )
    return dict(
        schema="market_rules_v1",
        start_ms=START,
        end_ms=END,
        events=events,
        inputs_sha256=_digest(inputs),
        coverage_sha256=sha256(path),
        roster_sha256=_digest({k: s["sha256"] for k, s in roster.items()}),
        coverage=coverage,
    )


def main() -> None:
    """Freeze a new replay directory from reviewed facts and pinned local inputs."""
    import argparse

    from scripts.collect_market_rules import SOURCE, collect
    from scripts.research_sweep import read_json
    from scripts.results_accounting import verified
    from scripts.run_market_rules import PARENT, PLANS, SUFFIX

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    require(root.parent == PARENT.parent and root.name.startswith("rules-"), "invalid output")
    reference = PARENT / "runs" / ("24-olhc" + SUFFIX) / "plan.json"
    plan = read_json(verified(reference, PLANS["24-olhc"]))
    root.mkdir(mode=0o700, exist_ok=False)
    collect(SOURCE, reference, root / "sources")
    frozen = compile_calendar(
        plan["sources"], plan["token_units_v1"], plan["delistings_v1"], root / "sources", root
    )
    write_calendar_json(root / "calendar.json", frozen)
    print(sha256(root / "calendar.json"))


if __name__ == "__main__":
    main()
