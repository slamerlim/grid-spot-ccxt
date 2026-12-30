"""Prepare historical MR listing graphs. Only USDT markets may receive orders."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from bisect import bisect_left
from pathlib import Path

from grid.instruments import instrument_exclusion
from scripts import mr_windows
from scripts import research_sweep as run
from scripts.mr_adaptive import FEATURE_PLAN
from scripts.mr_inputs import canonical, timestamp, write
from scripts.mr_study import Row
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified

CACHE = Path("/opt/grid-runs/shared-research-inputs/mr-usdt-listings-v1")
CALENDAR = Path(__file__).resolve().parents[1] / "research/delistings_v1.json"
BACKUP = Path("/opt/datasets/backup-crypto_1m-20261225-1121")


def _prior_window(path: Path, sha256: str, stop: int, days: int) -> bytes:
    """Compare the entire membership window before a permanent stop."""
    with verified(path, sha256).open("rb") as stream:
        indexes = range(path.stat().st_size // 24)
        first = bisect_left(indexes, stop - days * 86_400_000, key=lambda i: timestamp(stream, i))
        last = bisect_left(indexes, stop, key=lambda i: timestamp(stream, i))
        require(first < last <= first + days * 1440, "invalid listing window in replacement source")
        stream.seek(first * 24)
        return stream.read((last - first) * 24)


def observation_stops(
    sources: list[Row], trading: Row, days: int = 30, *, calendar: Row | None = None
) -> list[Row]:
    if calendar is None:
        calendar = run.read_json(CALENDAR)
    require(_digest(calendar) == trading["calendar_sha256"], "different source delisting calendar")
    by_id = {s["id"]: s for s in sources if s["quote"] == "USDT"}
    observations, trades = [], []
    for event in calendar["events"]:
        source = by_id.get(event["id"])
        if not source:
            continue
        row = {k: event[k] for k in ("id", "block_ms", "stop_ms", "resume_ms", "evidence_sha256")}
        row["sha256"] = source["sha256"]
        if source["trade"]:
            trades.append(row)
            continue
        if event["sha256"] != source["sha256"]:
            # A repaired archive may differ before the relevant interval. Never
            # rebind by ticker alone or replace any candles in the current input.
            path, stop = Path(source["path"]), event["stop_ms"]
            require(
                not event["resume_ms"]
                and _prior_window(path, source["sha256"], stop, days)
                == _prior_window(BACKUP / path.name, event["sha256"], stop, days),
                f"unverified observation delisting for {source['id']}",
            )
            row["archive_sha256"] = event["sha256"]
        observations.append(row)
    require(trades == trading["events"], "different trading delisting calendar")
    return observations


def plan_for(original: Row, replay: Row, cache: Path, observations: list[Row]) -> Row:
    # Include observation-only USDT markets even when the archive has no
    # trading terms for them. A source without an order permission stays so.
    sources = [s for s in original["sources"] if s["quote"] == "USDT"]
    require(
        all(s["topology"] is True for s in sources)
        and {s["id"]: s["sha256"] for s in sources if s["trade"]}
        == {s["id"]: s["sha256"] for s in replay["sources"]}
        and original["asset_identity_v1"] == replay["asset_identity_v1"]
        and original["token_units_v1"] == replay["token_units_v1"]
        and original["observed_bars_v1"] is True
        and original["bar_minutes"] == 15
        and replay["selection_review_minutes"] == 60
        and replay["delistings_v1"]["mode"] == "block_all",
        "USDT listing inputs differ from the replay",
    )
    return dict(
        original,
        sources=sources,
        source_manifest_sha256=hashlib.sha256(canonical(sources)).hexdigest(),
        output_file=str(cache / "features.bin"),
        usdt_listings_v1=True,
        delistings_v1=replay["delistings_v1"],
        observation_delistings_v1=observations,
    )


def plan_digest(plan: Row) -> str:
    return hashlib.sha256(
        canonical({k: v for k, v in plan.items() if k != "output_file"})
    ).hexdigest()


def inputs(
    templates: dict[str, Row], cache: Path, *, listing_days: int = 30, all_quotes: bool = False
) -> Row:
    require(type(listing_days) is int and listing_days in (7, 30, 90), "invalid listing days")
    original = run.read_json(verified(mr_windows.BASELINE / "features/plan.json", FEATURE_PLAN))
    first = next(iter(templates.values()))
    observations = observation_stops(original["sources"], first["delistings_v1"], listing_days)
    plan = plan_for(original, first, cache, observations)
    for replay in templates.values():
        require(
            replay["market_rules_v1"] == first["market_rules_v1"]
            and plan_for(original, replay, cache, observations) == plan,
            "inconsistent USDT listing windows",
        )
    if listing_days != 30:
        plan["listing_days_v1"] = listing_days
    if all_quotes:
        # Restore observation edges only. Preserve the same trade source hashes,
        # identity epochs, USDT stop intervals and expiry as the matched control.
        require(
            all(
                s["quote"] == "USDT" or (s["topology"] and not s["trade"])
                for s in original["sources"]
            ),
            "non-USDT sources must be observation only",
        )
        del plan["usdt_listings_v1"]
        plan.update(
            all_quote_listings_v1=True,
            sources=original["sources"],
            source_manifest_sha256=original["source_manifest_sha256"],
        )
    return plan


def prepare(plan: Row, rules: Row, cache: Path, binary: Path) -> tuple[Row, Row]:
    """Create a new shared cache once, or verify every binding on reuse."""
    source = cache / "features.json"
    receipt = cache / "features-receipt.json"
    windows = cache / "plan.json"
    proof = cache / "receipt.json"
    output = cache / "windows.bin"
    fresh = not cache.exists()
    if fresh:
        cache.mkdir(mode=0o700)
        write(source, plan)
        write(receipt, json.loads(subprocess.check_output([binary, "selection-features", source])))
    require(run.read_json(source) == plan, "listing plan changed, use a new cache")
    features = run.read_json(receipt)
    digest = plan_digest(plan)
    require(
        sum(key in plan for key in ("usdt_listings_v1", "all_quote_listings_v1")) == 1
        and all(
            (features.get(key) is True and plan[key] is True)
            if key in plan
            else key not in features
            for key in ("usdt_listings_v1", "all_quote_listings_v1")
        )
        and features.get("listing_days_v1") == plan.get("listing_days_v1")
        and features["schema"] == "grid-portfolio-selection-feature-receipt-v2"
        and features["plan_sha256"] == digest
        and features["source_manifest_sha256"] == plan["source_manifest_sha256"]
        and features["trade_count"] == sum(s["trade"] for s in plan["sources"])
        and features["parts"]
        and all(part["plan_sha256"] == digest for part in features["parts"]),
        "invalid USDT listing feature receipt"
        if "usdt_listings_v1" in plan
        else "invalid all-quote listing feature receipt",
    )
    for part in features["parts"]:
        verified(Path(part["path"]), part["sha256"])
    selection = {"parts": features["parts"]}
    requested = dict(selection_features=selection, market_rules_v1=rules)
    if fresh:
        write(windows, requested)
        command: list[Path | str] = [
            binary.with_name("grid_abn"),
            windows,
            output,
            "32",
            "--windows",
        ]
        write(proof, json.loads(subprocess.check_output(command)))
    require(run.read_json(windows) == requested, "windows bound to different listing inputs")
    return selection, run.read_json(proof)


if __name__ == "__main__":
    if sys.argv[1:] != ["--check"]:
        sys.exit("mr_usdt --check")
    _, templates = mr_windows.baseline_templates()
    plan = inputs(templates, CACHE)
    available = []
    for s in plan["sources"]:
        path = Path(s["path"])
        require(
            path.is_file() and not path.is_symlink() and path.stat().st_size == 24 * s["records"],
            f"missing or changed source for {s['id']}",
        )
        if not s.get("leveraged") and not instrument_exclusion(s["venue"], s["base"]):
            available.append(s)
    print(
        json.dumps(
            dict(
                sources=len(plan["sources"]),
                trade_inputs=sum(s["trade"] for s in plan["sources"]),
                eligible_trade=sum(s["trade"] for s in available),
                eligible_observe_only=sum(not s["trade"] for s in available),
                trading_delistings=len(plan["delistings_v1"]["events"]),
                observation_delistings=len(plan["observation_delistings_v1"]),
                plan_sha256=plan_digest(plan),
            )
        )
    )
