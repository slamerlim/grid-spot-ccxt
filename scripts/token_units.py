"""Bind reviewed corporate actions to exact raw source versions for offline replay."""

from __future__ import annotations

import argparse
import json
import re
import stat
import warnings
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scripts.module1_selection.audit import RECORD, write_json
from scripts.research_sweep import read_json
from scripts.research_sweep_matrix import _digest

CALENDAR = Path(__file__).resolve().parents[1] / "research" / "token_units_v1.json"
FEATURE_SCHEMA = "grid-portfolio-selection-features-v2"
_DOMAINS = {
    "gate": "www.gate.com",
    "xt": "support.xt.com",
    "kucoin": "www.kucoin.com",
    "bitfinex": "www.bitfinex.com",
}
_TIMES = ("before_ms", "at_ms", "suspension_ms")
_UNITS = ("old_units", "new_units")
_KEYS = {"id", "sha256", "url", *_TIMES, *_UNITS}


def _with_bounds(source: dict[str, Any]) -> dict[str, Any]:
    """Feature sources omit the endpoints. Preserve the original manifest bytes."""
    path = Path(source["path"])
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != source["records"] * RECORD.size:
        raise ValueError(f"Invalid feature input {path}")
    with path.open("rb") as f:
        first = RECORD.unpack(f.read(RECORD.size))[0]
        f.seek(-RECORD.size, 2)
        last = RECORD.unpack(f.read(RECORD.size))[0]
    return dict(source, first_ms=first, last_ms=last)


def token_events(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Include full-history events even when a replay window starts after the swap.

    This matches the audit hashes. The replay reader independently checks the
    raw file digest and both adjacent candles before using the conversion.
    """
    calendar = json.loads(CALENDAR.read_bytes())
    if (
        calendar.get("schema") != "grid-token-units-v1"
        or not isinstance(calendar.get("events"), list)
        or not 0 < len(calendar["events"]) <= 100_000
    ):
        raise ValueError("Invalid token unit calendar")
    roster = {row["id"]: row for row in sources}
    if len(roster) != len(sources):
        raise ValueError("Duplicate token unit source")
    previous: dict[str, int] = {}
    last = (0, "")
    result = []
    for row in calendar["events"]:
        if (
            not isinstance(row, dict)
            or row.keys() != _KEYS
            or not all(isinstance(row[k], str) for k in ("id", "sha256", "url"))
            or not re.fullmatch("[0-9a-f]{64}", row["sha256"])
            or not all(type(row[k]) is int and row[k] > 0 for k in (*_TIMES, *_UNITS))
            or any(row[k] % 60_000 for k in _TIMES)
            or max(row[k] for k in _UNITS) > 10**12
            or row["old_units"] == row["new_units"]
        ):
            raise ValueError("Invalid token unit event")
        key = row["id"]
        venue, _, symbol = key.partition(":")
        url = urlsplit(row["url"])
        before, at, halt = (row[k] for k in _TIMES)
        prior = previous.get(key, 0)
        # Some sources include old prices after the exchange announced a halt.
        if (
            not re.fullmatch(r"[^:/\s]+/[^:/\s]+", symbol)
            or url.scheme != "https"
            or url.netloc != _DOMAINS.get(venue)
            or not url.path.strip("/")
            or not prior <= before < at
            or not prior < halt <= at
            or (at, key) <= last
        ):
            raise ValueError(f"Invalid token unit chronology or evidence for {key}")
        last = (at, key)
        previous[key] = at
        if key not in roster:
            continue
        source = roster[key]
        if source.get("trade") is True and "first_ms" not in source and "last_ms" not in source:
            source = roster[key] = _with_bounds(source)
        if (
            source.get("venue", venue) != venue
            or source.get("symbol", symbol) != symbol
            or source.get("sha256") != row["sha256"]
            or type(source.get("first_ms")) is not int
            or type(source.get("last_ms")) is not int
            or not source["first_ms"] <= before < at <= source["last_ms"]
        ):
            raise ValueError(f"Token unit event does not match source {key}")
        result.append(row)
    return result


def _traded(plan: dict[str, Any]) -> list[dict[str, Any]]:
    if (
        plan["schema"] != FEATURE_SCHEMA
        or _digest(plan["sources"]) != plan["source_manifest_sha256"]
    ):
        raise ValueError("Expected a verified v2 selection feature manifest")
    return [s for s in plan["sources"] if s["trade"] is True]


def _features(plan: dict[str, Any], template: Path, receipt: Path) -> dict[str, Any]:
    feature, result = read_json(template), read_json(receipt)
    sources = _traded(feature)
    identity = _digest({k: v for k, v in feature.items() if k != "output_file"})
    parts = result.get("parts", [])
    cadence = feature.get("bar_minutes", 60)
    review = plan.get("selection_review_minutes", 60)
    if (
        feature.get("token_units_v1") != plan["token_units_v1"]
        or feature.get("asset_identity_v1") != plan.get("asset_identity_v1")
        or feature.get("observed_bars_v1", False) != plan.get("observed_bars_v1", False)
        or cadence not in (15, 30, 60, 120, 240)
        or review <= 0
        or review % cadence
        or feature["start_ms"] > plan["start_ms"] - plan["start_ms"] % (review * 60_000)
        or feature["end_ms"] < plan["end_ms"]
        or sorted((s["id"], s["sha256"], s.get("tail_v1")) for s in sources)
        != sorted((s["id"], s["sha256"], s.get("tail_v1")) for s in plan["sources"])
        or result.get("schema") != "grid-portfolio-selection-feature-receipt-v2"
        or result.get("source_manifest_sha256") != feature["source_manifest_sha256"]
        or result.get("plan_sha256") != identity
        or result.get("trade_count") != len(sources)
        or result.get("bar_minutes") != cadence
        or result.get("frame_count", 0) * cadence * 60_000
        != feature["end_ms"] - feature["start_ms"]
        or result.get("scanned_records")
        != sum(s["records"] + s.get("tail_v1", {}).get("records", 0) for s in feature["sources"])
        or not 0 < len(parts) <= 64
        or any(
            p.get("plan_sha256") != identity
            or not re.fullmatch("[0-9a-f]{64}", p.get("sha256", ""))
            or not Path(p["path"]).is_file()
            for p in parts
        )
    ):
        raise ValueError("Stale or incompatible token unit features")
    # The engine checks each part's SHA-256, internal calendar and frame coverage.
    return {"parts": parts}


def prepare_plan(template: Path, output: Path, features: list[Path] | None = None) -> Path:
    """Create a fresh feature or LIMIT plan. Never continue an older checkpoint."""
    output = output.resolve()
    if any(
        output.is_relative_to(p) for p in ("/opt/datasets", "/opt/module1_n", "/opt/module_1_multi")
    ):
        raise ValueError("Cannot write into an immutable input tree")
    plan = read_json(template)
    selection = plan["schema"] == FEATURE_SCHEMA
    if not selection and (
        plan["schema"] != "grid-research-sweep-plan-v1"
        or plan["execution_model"] != "limit_orders_v1"
    ):
        raise ValueError("Expected v2 features or a LIMIT research sweep")
    events = token_events(_traded(plan) if selection else plan["sources"])
    if not events or plan.get("token_units_v1", events) != events:
        raise ValueError("Missing or conflicting token unit calendar")
    plan["token_units_v1"] = events
    if selection:
        plan["output_file"] = str(output / "features.bin")
    else:
        for event in events:
            if not plan["start_ms"] < event["suspension_ms"] <= event["at_ms"] < plan["end_ms"]:
                continue
            # Allocating cost to sub-lot residue divides by the conversion multiplier.
            ratio = Fraction(event["new_units"], event["old_units"])
            divisor = ratio.numerator
            for prime in (2, 5):
                while divisor % prime == 0:
                    divisor //= prime
            if ratio.denominator > 1 and divisor > 1:
                warnings.warn(
                    f"{event['id']} at {event['at_ms']} can leave a fractional lot with "
                    "non-decimal cost. Replay stops if that cost cannot be represented exactly.",
                    RuntimeWarning,
                    stacklevel=2,
                )
        for scope in [plan, *plan["configurations"]]:
            if scope.pop("delay_buy_1m_v1", False) is not False:
                raise ValueError("Retired BUY delay in template")
        plan.update(output_dir=str(output / "engine"), resume=False)
    if bool(features) != ("selection_features" in plan and not selection):
        raise ValueError("Ranked replay requires --features PLAN RECEIPT")
    if features:
        plan["selection_features"] = _features(plan, *features)
    output.mkdir(mode=0o700, parents=True)
    path = output / "plan.json"
    write_json(path, plan)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", type=Path)
    parser.add_argument("output", type=Path, help="New directory outside historical data")
    parser.add_argument("--features", type=Path, nargs=2, metavar=("PLAN", "RECEIPT"))
    args = parser.parse_args()
    print(prepare_plan(args.template, args.output, args.features))
