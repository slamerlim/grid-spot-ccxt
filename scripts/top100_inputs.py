"""Bind the previous identity study to immutable base and extension files."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.mr_inputs import CALENDAR_NAMES, write_calendar_json
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.token_units import _features

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/venue-funding-identity-20261220-tp-fast")
EXT = Path("/opt/datasets_codex/grid-20261216-1445Z")
CACHES = ("observed", "complete", "original30")


def utc(y: int, m: int, d: int, h: int = 0, minute: int = 0) -> int:
    return int(datetime(y, m, d, h, minute, tzinfo=UTC).timestamp()) * 1000


WINDOWS = {
    "full": (utc(2018, 1, 1), utc(2026, 12, 16, 14, 45)),
    "24": (utc(2024, 12, 1), utc(2026, 12, 1)),
    "12": (utc(2025, 12, 1), utc(2026, 12, 1)),
}


def freeze(path: Path, data: Row) -> None:
    if path.is_file():
        require(run.read_json(path) == data, f"study input changed {path}")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.name in CALENDAR_NAMES:
            write_calendar_json(path, data)
        else:
            run.write_json(path, data)


def extended(s: Row) -> Row:
    base = Path(s["path"])
    tail = EXT / "crypto_1m" / base.name
    if not tail.exists():
        return s
    rec = run.read_json(EXT / "all" / "receipts" / (tail.name + ".json"))
    st = base.stat()
    require(
        rec["filename"] == base.name
        and rec["source"][:3] == [st.st_ino, st.st_size, st.st_mtime_ns]
        and rec["n"] * 24 == tail.stat().st_size
        and rec["n"] > 0
        and rec["last_ms"] < rec["first_new_ms"] <= rec["last_new_ms"] < WINDOWS["full"][1]
        and s.get("last_ms", rec["last_ms"]) == rec["last_ms"],
        f"unbound extension {base}",
    )
    return dict(
        s,
        tail_v1=dict(
            path=str(tail),
            sha256=rec["sha256"],
            records=rec["n"],
            first_ms=rec["first_new_ms"],
            last_ms=rec["last_new_ms"],
        ),
    )


def feature_plan(root: Path, cache: str) -> Row:
    require(cache in CACHES, "unknown feature cadence")
    old = PARENT / "features" / cache
    plan = run.read_json(old / "plan.json")
    receipt = run.read_json(old / "receipt.json")
    require(
        _digest(plan["sources"])
        == receipt["source_manifest_sha256"]
        == plan["source_manifest_sha256"]
        and _digest({k: v for k, v in plan.items() if k != "output_file"})
        == receipt["plan_sha256"],
        "unverified parent feature plan",
    )
    sources = [extended(s) for s in plan["sources"]]
    start, end = WINDOWS["full"]
    width = plan["bar_minutes"] * 60000
    folder = root / "features" / cache
    return dict(
        plan,
        start_ms=start,
        end_ms=end + (-end % width),
        sources=sources,
        source_manifest_sha256=_digest(sources),
        output_file=str(folder / "features.bin"),
    )


def generate(root: Path, cache: str, lock: int, binary_sha: str) -> None:
    folder = root / "features" / cache
    path, receipt = folder / "plan.json", folder / "receipt.json"
    plan = feature_plan(root, cache)
    freeze(path, plan)
    if not receipt.exists():
        binary = verified(root / "grid_backtest", binary_sha)
        print(
            "Generating selection",
            cache,
            len(plan["sources"]),
            sum("tail_v1" in s for s in plan["sources"]),
            flush=True,
        )
        with (folder / "stderr.log").open("ab") as err:
            out = subprocess.check_output(
                [str(binary), "selection-features", str(path)], stderr=err, pass_fds=(lock,)
            )
        verified(binary, binary_sha)
        freeze(receipt, json.loads(out))
    _features(dict(plan, sources=[s for s in plan["sources"] if s["trade"]]), path, receipt)
    print("Verified selection", cache, flush=True)


def normalize(config: Row) -> Row:
    """Numerically equivalent decimal spellings must share the same replay."""
    from decimal import Decimal

    result = dict(config)
    for k in ("step_pct", "tp_pct", "exchange_tp_pct", "global_tp_pct", "grid_depth_pct"):
        if result.get(k) is not None:
            result[k] = format(Decimal(result[k]).normalize(), "f")
    return dict(result, portfolio_selection_v1=dict(config["portfolio_selection_v1"], top_k=100))


def roster() -> tuple[Row, Row, Row]:
    from grid.instruments import instrument_exclusion
    from scripts.market_rules import LIMITS

    parent = run.read_json(PARENT / "study.json")
    inputs: Row = {}
    unique: Row = {}
    parents: Row = {}
    aliases: set[str] = set()
    for path in sorted((PARENT / "runs").glob("24-ohlc-*/plan.json")):
        proof = run.read_json(path.parent / "verified.json")
        doc = run.read_json(verified(path, proof["plan_sha256"]))
        require(
            proof["binary_sha256"] == parent["binary_sha256"]
            and proof["summary"]["status"] == "COMPLETE_DIAGNOSTIC",
            "unfinished parent",
        )
        parents[path.parent.name] = proof["plan_sha256"]
        configs = doc.pop("configurations")
        review = doc.pop("selection_review_minutes")
        for k in (
            "selection_features",
            "output_dir",
            "threads",
            "runtime_limits",
            "audit_threads",
            "observed_bars_v1",
        ):
            doc.pop(k, None)
        if not inputs:
            inputs = doc
        require(inputs == doc, f"nonuniform parent controls {path}")
        cache = path.parent.name.split("-")[2]
        for original in configs:
            require(
                original["id"] not in aliases
                and original["measure_venue_funding_v1"]
                and "venue_funding_v1" not in original
                and cache in CACHES,
                "duplicate ID or unexpected wallet",
            )
            aliases.add(original["id"])
            cfg = normalize(original)
            ident = _digest([cache, review, {k: v for k, v in cfg.items() if k != "id"}])
            entry = unique.setdefault(
                ident, dict(cache=cache, review=review, configuration=cfg, aliases=[])
            )
            entry["aliases"].append(original["id"])
    require(
        len(aliases) == 84
        and len(inputs["sources"]) == 5212
        and inputs["delistings_v1"]["mode"] == "block_all",
        "unexpected parent roster",
    )
    sources = [extended(s) for s in inputs["sources"]]
    eligible = [
        s for s in sources if not instrument_exclusion(s["venue"], s["symbol"].split("/")[0], s)
    ]
    require(len(eligible) == 4744, "unverified spot eligibility count")
    inputs["sources"] = sources
    initial = [
        dict(
            id=s["id"],
            sha256=s["sha256"],
            at_ms=WINDOWS["full"][0],
            rules=s["rules"],
            block_buy=False,
            cancel=False,
            assumed=sorted(LIMITS.intersection(s["rules"])),
        )
        for s in sorted(sources, key=lambda x: x["id"])
    ]
    rules = inputs.pop("market_rules_v1")
    calendar = run.read_json(verified(PARENT / "calendar.json", rules["sha256"]))
    require(
        rules["policy"] == "B1"
        and calendar["events"] == rules["events"]
        and min(e["at_ms"] for e in rules["events"]) > WINDOWS["full"][0],
        "unbound B1 rules",
    )
    expanded = dict(
        schema="grid-extended-b1-v1",
        parent_sha256=rules["sha256"],
        start_ms=WINDOWS["full"][0],
        end_ms=WINDOWS["full"][1],
        basis=(
            "Frozen B1 rules before dated observations. "
            "Event coverage outside original window is incomplete."
        ),
        events=initial + rules["events"],
    )
    details = dict(
        parent_plan_hashes=parents,
        strategies=unique,
        source_hash=_digest(sources),
        input_count=len(sources),
        extension_count=sum("tail_v1" in s for s in sources),
        eligible_by_venue={
            v: sum(s["venue"] == v for s in eligible)
            for v in sorted({s["venue"] for s in eligible})
        },
    )
    return inputs, expanded, details


def prepare(root: Path) -> Row:
    from scripts.research_sweep_matrix import _window_records

    inputs, calendar, details = roster()
    freeze(root / "calendar.json", calendar)
    inputs["market_rules_v1"] = dict(
        policy="B1", events=calendar["events"], sha256=run.sha256(root / "calendar.json")
    )
    freeze(root / "template.json", inputs)
    files = inputs["sources"] + [s["tail_v1"] for s in inputs["sources"] if "tail_v1" in s]
    expected = {k: _window_records(files, w) for k, w in WINDOWS.items()}
    require(
        expected["full"] == sum(s["records"] for s in files)
        and min(s["first_ms"] for s in files) == WINDOWS["full"][0]
        and max(s["last_ms"] for s in files) == WINDOWS["full"][1] - 60_000,
        "history endpoints changed",
    )
    study = dict(
        details,
        schema="grid-top100-history-v1",
        binary_sha256=run.sha256(root / "grid_backtest"),
        template_sha256=run.sha256(root / "template.json"),
        parent=str(PARENT),
        windows={k: list(w) for k, w in WINDOWS.items()},
        expected_records=expected,
        orders=["OHLC", "OLHC"],
        scenarios=len(details["strategies"]) * len(WINDOWS) * 2,
    )
    freeze(root / "study.json", study)
    return study


if __name__ == "__main__":
    import sys

    root = Path(sys.argv[1]).resolve()
    with run.HeavyJobLock() as lock:
        generate(root, CACHES[0], lock.fileno(), run.sha256(root / "grid_backtest"))
