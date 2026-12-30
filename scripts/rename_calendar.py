"""Bind verified 1:1 symbol changes separately from sales on permanent removals."""

from __future__ import annotations

from pathlib import Path

from scripts import mr_inputs, mr_usdt
from scripts import research_sweep as run
from scripts.mr_study import Row
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified

ROOT = mr_inputs.SHARED_INPUTS
OLD = ROOT / "mr-eqb-listings-v1"
CACHE = ROOT / "mr-eqb-listings-rename-v1"
OLD_FEATURES = "e56a5beb7902a4bd5c550baf7948e01e242403325552a2d48161857bd0621f65"
OLD_PLAN = "f91346eb7a88250ffff3bc39aa3f1734dc2b7ce2efdbbad1ae04ec4920984251"
DELIST = "ba5c7b4ec361fb3de5d94e2c987df61e4998d36682f46657e38654b8abbdf846"
RENAMES = "2ab51b79df77728a492e23c50321aa0916343899d16f7ed105a65f1ae883cd57"


def read_calendar(digest: str) -> Row:
    return run.read_json(verified(ROOT / "calendars-v1" / (digest + ".json"), digest))


def bind(sources: list[Row], previous: Row, changes: Row) -> tuple[Row, Row]:
    require(previous["mode"] == "block_all" and changes["ratio"] == "1:1", "unknown event policy")
    roster = {s["id"]: s for s in sources if s.get("trade", True)}
    stops = {(e["id"], e["stop_ms"]): e for e in previous["events"]}
    events: list[Row] = []
    seen: set[str] = set()
    for row in changes["events"]:
        old, new = row["id"], row["to_id"]
        if old not in roster:
            continue
        at = row["actionable_stop_ms"]
        resume = row["resume_ms"] or 0
        reuse = row["reuse_ms"] or 0
        require(
            row["ratio"] == "1:1"
            and old != new
            and old not in seen
            and new not in seen
            and old.partition(":")[0] == new.partition(":")[0]
            and old.endswith("/USDT")
            and new.endswith("/USDT")
            and 0 < row["published_ms"] < at
            and (row["stop_ms"] == at or (not row["stop_ms"] and at == row["published_ms"] + 60000))
            and (not resume or at < resume and row["resume_notice_ms"] < resume)
            and (not reuse or reuse > at),
            "ambiguous or undated rename",
        )
        seen.update([old, new])
        prior = stops.get((old, at))
        require((prior["resume_ms"] if prior else 0) == reuse, "changed ticker reuse")
        # There is no emergency SELL for a ticker-only change. Keep the actual
        # stop in the listing history, plus the old ticker's independent reuse.
        stops[old, at] = dict(
            id=old,
            sha256=roster[old]["sha256"],
            block_ms=at,
            stop_ms=at,
            resume_ms=reuse,
            evidence_sha256=row["evidence_sha256"],
        )
        events.append(
            dict(
                id=old,
                sha256=roster[old]["sha256"],
                to=new,
                to_sha256=roster[new]["sha256"] if new in roster else "",
                published_ms=row["published_ms"],
                stop_ms=at,
                resume_ms=resume,
                evidence_sha256=row["evidence_sha256"],
            )
        )
    ordered = sorted(stops.values(), key=lambda e: (e["block_ms"], e["id"], e["stop_ms"]))
    digest = _digest(changes)
    return (
        dict(
            previous, calendar_sha256=_digest([previous["calendar_sha256"], digest]), events=ordered
        ),
        dict(calendar_sha256=digest, events=events),
    )


def revision() -> tuple[Row, Row]:
    original = run.read_json(verified(OLD / "features.json", OLD_FEATURES))
    calendar = read_calendar(DELIST)
    base = dict(original["delistings_v1"], calendar_sha256=_digest(calendar))
    observations = mr_usdt.observation_stops(original["sources"], base, calendar=calendar)
    trading, renames = bind(original["sources"], base, read_calendar(RENAMES))
    features = dict(
        original,
        delistings_v1=trading,
        observation_delistings_v1=observations,
        output_file=str(CACHE / "features.bin"),
    )
    return features, renames


def prepare(binary: Path) -> tuple[Row, Row]:
    features, _ = revision()
    rules = run.read_json(verified(OLD / "plan.json", OLD_PLAN))["market_rules_v1"]
    return mr_usdt.prepare(features, rules, CACHE, binary)
