"""Frozen parent inputs and pre-period ranking windows for the seven-wallet study."""

from __future__ import annotations

import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from scripts import market_rules
from scripts import research_feature_cache as cache_store
from scripts import research_sweep as run
from scripts.delist_calendar import START, payload
from scripts.delist_storage_gate import STUDY_SHA
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_delist_study import BATCH_SHA, PARENT, freeze
from scripts.run_market_rules import PARENT as DELIST
from scripts.shared_research_inputs import DIRECTORY as SHARED_INPUTS
from scripts.shared_research_inputs import source_path
from scripts.token_units import _features, token_events

Row = dict[str, Any]
RULES = Path("/opt/grid-runs/rules-20261218-r4")
FEATURE_CACHE = SHARED_INPUTS.parent / "selection-features-v1"
PRIOR_DAYS = 30
LOOKBACK = PRIOR_DAYS * 86_400_000
VENUES = ("bingx", "bitfinex", "gate", "htx", "kucoin", "okx", "xt")
CACHE_SHA = {
    "complete": "de9d6609c23cad59681e74fda849138343027e1447d650fad84ba6296ddf6638",
    "observed": "24d6a384a4cd38c31d0d5e7d58bfe33dbc2c27b3ef36aba7f7efed3af75f70b9",
    "original30": "596a4d2436538b9613fc7e6eac8cde69c1670f497c0a4dcdc7ddf56c13864edb",
}


def roster() -> Row:
    study = run.read_json(verified(DELIST / "study.json", STUDY_SHA))
    require(study["batches_sha256"] == BATCH_SHA, "different strategy universe")
    parent = run.read_json(verified(PARENT / "study.json", study["parent_sha256"]))
    sources = json.loads(
        verified(source_path(PARENT / "inputs.json"), parent["inputs_sha256"]).read_bytes()
    )
    calendar = run.read_json(source_path(DELIST / "calendar.json"))
    require(_digest(calendar) == study["calendar_sha256"], "changed event calendar")
    stops = payload(calendar, sources, "block_all")
    units = token_events(sources)
    require(
        len(sources) == 5212
        and sorted({s["venue"] for s in sources}) == list(VENUES)
        and _digest(stops) == study["modes_sha256"]["block_all"]
        and len(stops["events"]) == 583
        and len(units) == 314,
        "wrong venue or action coverage",
    )
    return dict(sources=sources, token_units_v1=units, delistings_v1=stops)


def feature_plan(root: Path, cache: str, inputs: Row) -> Row:
    prior = run.read_json(verified(PARENT / "features" / cache / "plan.json", CACHE_SHA[cache]))
    resets = sorted(
        (
            dict(id=x["id"], sha256=x["sha256"], at_ms=x["resume_ms"])
            for x in inputs["delistings_v1"]["events"]
            if x["resume_ms"] > x["stop_ms"]
        ),
        key=lambda x: (x["at_ms"], x["id"]),
    )
    require(
        len(resets) == 7 and prior["token_units_v1"] == inputs["token_units_v1"],
        "incorrect listing boundaries",
    )
    return dict(
        prior,
        start_ms=START - LOOKBACK,
        ticker_resets_v1=resets,
        output_file=str(root / "features" / cache / "features.bin"),
        **(
            {"asset_identity_v1": inputs["asset_identity_v1"]}
            if "asset_identity_v1" in inputs
            else {}
        ),
    )


def _prepare_one(root: Path, cache: str, inputs: Row, producer: str) -> None:
    d = root / "features" / cache
    plan = feature_plan(root, cache, inputs)
    plan_file, receipt = d / "plan.json", d / "receipt.json"
    if (not d.exists() or not any(d.iterdir())) and cache_store.restore_features(
        FEATURE_CACHE, d, plan, producer
    ):
        _features(dict(plan, sources=inputs["sources"]), plan_file, receipt)
        print("Reused verified selection", cache, flush=True)
        return
    d.mkdir(parents=True, exist_ok=True)
    freeze(plan_file, plan)
    if not receipt.exists():
        # A previous restore may share the storage with a published study.
        require(not any(d.glob("features.bin*")), "incomplete selection, use a fresh directory")
        require(shutil.disk_usage(root).free > 76 * 2**30, "feature disk headroom")
        binary = verified(root / "features_engine", producer)
        with (d / "stderr.log").open("ab") as errors:
            built = subprocess.check_output(
                [str(binary), "selection-features", str(plan_file)], stderr=errors
            )
        verified(binary, producer)
        freeze(receipt, json.loads(built))
    _features(dict(plan, sources=inputs["sources"]), plan_file, receipt)
    cache_store.import_features(
        FEATURE_CACHE,
        d,
        producer,
        plan_sha256=run.sha256(plan_file),
        receipt_sha256=run.sha256(receipt),
    )
    print("Verified selection", cache, flush=True)


def study_roster(root: Path) -> Row:
    inputs = roster()
    receipt = root / "identity-replay.json"
    if receipt.is_file():
        from scripts.asset_identity import calendar

        spec = run.read_json(receipt)
        feature_sha = (
            spec["feature_binary_sha256"]
            if spec.get("measure_venue_funding_v1")
            else spec["binary_sha256"]
        )
        verified(root / "features_engine", feature_sha)
        verified(root / "grid_backtest", spec["binary_sha256"])
        registry = verified(root / "registry.json", spec["registry_sha256"])
        inputs["asset_identity_v1"] = calendar(run.read_json(registry), inputs)
    else:
        require(not (root / "registry.json").exists(), "unbound asset registry")
    return inputs


def prepare_features(root: Path) -> None:
    inputs = study_roster(root)
    run.require_instrument_policy(root / "features_engine")
    producer = run.sha256(root / "features_engine")
    with run.HeavyJobLock(), ThreadPoolExecutor(max_workers=3) as pool:
        freeze(root / "feature-build.json", dict(sha256=producer, templates=CACHE_SHA))
        list(pool.map(lambda cache: _prepare_one(root, cache, inputs, producer), CACHE_SHA))


def prepare_rules(root: Path, inputs: Row) -> Row:
    """Recompile the P12 B1 terms against the all-BUY delisting policy."""
    path = root / "calendar.json"
    if not path.exists():
        calendar = market_rules.compile_calendar(
            inputs["sources"],
            inputs["token_units_v1"],
            inputs["delistings_v1"],
            RULES / "sources",
            root,
        )
        original = run.read_json(
            verified(
                source_path(RULES / "calendar.json"),
                "8e8241c25d6d968d45633db4384d50fff652ace179cbbcf9c83dd5f6a22aec2b",
            )
        )
        require(calendar["events"] == original["events"], "dated B1 inputs changed")
        freeze(path, calendar)
    calendar = run.read_json(path)
    coverage = run.read_json(verified(root / "rule-coverage.json", calendar["coverage_sha256"]))
    binding = coverage["inputs"]
    require(
        _digest(binding) == calendar["inputs_sha256"]
        and _digest(calendar["events"]) == coverage["events_sha256"]
        and _digest(inputs["sources"]) == binding["sources"]
        and _digest(inputs["token_units_v1"]) == binding["units"]
        and _digest(inputs["delistings_v1"]) == binding["delistings"],
        "unbound dated rules",
    )
    # No verified snapshots or conversions in the extra October 2024 interval.
    # Use only the frozen fallback there. Never backdate a November change.
    require(
        not any(START - LOOKBACK <= s["observed_ms"] < START for s in coverage["snapshots"])
        and not any(START - LOOKBACK <= u["at_ms"] < START for u in inputs["token_units_v1"]),
        "prior window requires additional terms",
    )
    warm = sorted(
        (
            dict(
                id=s["id"],
                sha256=s["sha256"],
                at_ms=START - LOOKBACK,
                rules=s["rules"],
                block_buy=False,
                cancel=False,
                assumed=sorted(market_rules.LIMITS.intersection(s["rules"])),
            )
            for s in inputs["sources"]
        ),
        key=lambda x: x["id"],
    )
    before = dict(
        calendar,
        start_ms=START - LOOKBACK,
        events=warm + calendar["events"],
        basis="B1 frozen assumptions for the preceding 30 days only",
        evaluation_calendar_sha256=run.sha256(path),
    )
    # The old coverage sidecar counts only the evaluated 24 and 12 months.
    freeze(root / "prior-calendar.json", before)
    return {
        k: dict(policy="B1", events=v["events"], sha256=run.sha256(root / k))
        for k, v in (("calendar.json", calendar), ("prior-calendar.json", before))
    }


if __name__ == "__main__":
    import sys

    prepare_features(Path(sys.argv[1]).resolve())
