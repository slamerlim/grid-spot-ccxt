"""Verify the dated project registry against the immutable seven-venue inputs."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.run_delist_study import freeze
from scripts.venue_funding_inputs import _prepare_one, roster

Row = dict[str, Any]
REGISTRY = Path(__file__).resolve().parents[1] / "research/asset_identity_v1.json"
FIELDS = ("venue", "ticker", "at_ms", "asset_id")


def calendar(registry: Row, data: Row) -> list[Row]:
    """Use only an evidenced first listing or a verified ticker reset."""
    require(registry.get("schema") == "grid-asset-identity-v1", "wrong asset registry")
    first = {s["id"]: s["first_ms"] for s in data["sources"]}
    resets = {
        (r["id"], r["resume_ms"])
        for r in data["delistings_v1"]["events"]
        if r["resume_ms"] > r["stop_ms"]
    }
    rows = registry["events"]
    require(isinstance(rows, list) and bool(rows), "empty asset registry")
    result = []
    previous = (0, "", "")
    for event in rows:
        venue, ticker, at, name = (event[k] for k in FIELDS)
        source = f"{venue}:{ticker}/USDT"
        # A replacement symbol can inherit the original ownership key during
        # the published suspension. This does not move the original position.
        rename = type(at) is int and any(
            row["id"] == f"{venue}:{name}/USDT" and row["stop_ms"] <= at < row["resume_ms"]
            for row in data["delistings_v1"]["events"]
        )
        require(
            type(at) is int
            and at > 0
            and at % 60_000 == 0
            and (at, venue, ticker) > previous
            and source in first
            and (at == first[source] or (source, at) in resets)
            and isinstance(name, str)
            and (rename or (name.startswith(ticker + ":") and bool(name.partition(":")[2])))
            and all(
                isinstance(event[k], str) and event[k].strip() for k in ("project", "url", "note")
            )
            and event["url"].startswith("https://"),
            f"unverified or unordered asset identity {source} at {at}",
        )
        previous = (at, venue, ticker)
        result.append({k: event[k] for k in FIELDS})
    return result


def prepare(root: Path, registry: Path) -> None:
    data = roster()
    evidence = run.read_json(registry)
    data["asset_identity_v1"] = calendar(evidence, data)
    freeze(root / "registry.json", evidence)
    producer = run.sha256(root / "features_engine")
    freeze(
        root / "feature-build.json",
        dict(sha256=producer, registry_sha256=run.sha256(root / "registry.json")),
    )
    with run.HeavyJobLock():
        _prepare_one(root, "observed", data, producer)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("--registry", type=Path, default=REGISTRY)
    args = cli.parse_args()
    prepare(args.root.resolve(), args.registry)
