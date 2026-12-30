"""Rebind a frozen research roster to a verified newer archive, without changing the archive."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import zipfile
from contextlib import suppress
from pathlib import Path
from typing import Any, BinaryIO

Row = dict[str, Any]
DATASETS = Path("/opt/datasets")
SHARED_INPUTS = Path("/opt/grid-runs/shared-research-inputs")
CALENDAR_NAMES = {"calendar.json", "prior-calendar.json"}
EVENT_FILES = frozenset(
    {
        "asset_identity_v1.json",
        "delistings_v1.json",
        "market_rules_notices_v1.json",
        "token_units_v1.json",
    }
)


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def link_calendar(path: Path, data: bytes) -> None:
    """Publish a calendar once. A new revision never changes another study's input."""
    store = SHARED_INPUTS / "calendars-v1"
    store.mkdir(parents=True, exist_ok=True)
    if store.resolve() != store:
        raise ValueError("redirected calendar store")
    target = store / (hashlib.sha256(data).hexdigest() + ".json")
    if not target.exists():
        with tempfile.NamedTemporaryFile(dir=store) as tmp:
            tmp.write(data)
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o444)
            os.fsync(tmp.fileno())
            with suppress(FileExistsError):
                os.link(tmp.name, target)
    if target.is_symlink() or target.read_bytes() != data:
        raise ValueError("shared calendar checksum mismatch")
    if path.is_symlink() and path.readlink() == target:
        return
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        link = Path(folder) / "calendar"
        link.symlink_to(target)
        link.replace(path)


def write_calendar_json(path: Path, value: Row) -> None:
    """Match research_sweep.write_json bytes for the older study formats."""
    link_calendar(
        path, (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    )


def copy_study_input(src: str | Path, dst: str | Path) -> str:
    """Keep market calendars outside the lifecycle of runs and code snapshots."""
    path = Path(dst)
    if path.name in CALENDAR_NAMES or (path.parent.name == "research" and path.name in EVENT_FILES):
        link_calendar(path, Path(src).read_bytes())
    else:
        shutil.copy2(src, dst)
    return str(dst)


def input_set(root: Path, plans: dict[str, Row]) -> Row:
    """Check effective replay paths, including the plan selected on restart."""
    from scripts.research_accounting_output import require

    root = root.resolve(strict=True)
    first = next(iter(plans.values()))
    sources = first["sources"]
    require(bool(sources), "empty study roster")
    tables: dict[str, str] = {}
    calendars: dict[str, str] = {}
    if "market_rules_v1" in first:
        digest = first["market_rules_v1"]["sha256"]
        calendar = root / "calendar.json"
        require(
            calendar.resolve(strict=True) == SHARED_INPUTS / "calendars-v1" / (digest + ".json"),
            "expected shared market calendar",
        )
        data = calendar.read_bytes()
        require(hashlib.sha256(data).hexdigest() == digest, "market calendar checksum mismatch")
        require(
            first["market_rules_v1"].get("events") == json.loads(data).get("events"),
            "plan events differ from shared calendar",
        )
        calendars["market_rules_v1"] = digest
    event_keys = (
        "asset_identity_v1",
        "token_units_v1",
        "delistings_v1",
        "observation_delistings_v1",
        "renames_v1",
        "price_anomalies_v1",
    )
    for key in event_keys:
        if key in first:
            calendars[key] = hashlib.sha256(canonical(first[key])).hexdigest()
    if "price_anomalies_v1" in first:
        from scripts.price_anomalies import validate_inputs

        validate_inputs(first)
        calendars["price_anomalies_v1"] = first["price_anomalies_v1"]["calendar_sha256"]

    def check(raw: str, shared: Path) -> None:
        p = Path(raw)
        require(
            (p.is_relative_to(shared) or p.is_relative_to(root))
            and not p.is_relative_to(root / "runs")
            and p.resolve() == p
            and p.is_file(),
            f"missing or foreign study input: {p}",
        )

    for source in sources:
        check(source["path"], DATASETS)
        if "tail_v1" in source:
            check(source["tail_v1"]["path"], DATASETS)
    for name, plan in plans.items():
        output = root / "runs" / name / "engine"
        require(
            Path(name).name == name and output.resolve() == output == Path(plan["output_dir"]),
            f"foreign study output: {name}",
        )
        require(plan["sources"] == sources, f"different study roster: {name}")
        require(
            all(plan.get(key) == first.get(key) for key in ("market_rules_v1", *event_keys)),
            f"different market events: {name}",
        )
        features = plan.get("selection_features", {})
        inputs = list(features.get("parts", []))
        if "path" in features:
            inputs.append(features)
        for key in (
            "abn_features_v1",
            "wick_features_v1",
            "windows_features_v1",
            "wick_density_v1",
            "shadow_flags_v1",
            "usdt_counts_v1",
        ):
            if key in plan:
                inputs.append(plan[key])
        for item in inputs:
            path, sha = item["path"], item["sha256"]
            if path not in tables:
                check(path, SHARED_INPUTS)
                tables[path] = sha
            require(tables[path] == sha, f"conflicting input versions: {path}")
    return dict(
        schema="grid-study-inputs-v1",
        sources=len(sources),
        sources_sha256=hashlib.sha256(canonical(sources)).hexdigest(),
        calendars=calendars,
        tables=tables,
    )


def write(path: Path, value: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(canonical(value))
    tmp.replace(path)


def timestamp(stream: BinaryIO, index: int) -> int:
    stream.seek(24 * index)
    return int(struct.unpack("<q", stream.read(8))[0])


def bind_event(event: Row, source: Row) -> None:
    event["sha256"] = source["sha256"]
    if "before_ms" not in event:
        return
    with open(source["path"], "rb") as stream:
        lo, hi = 0, source["records"]
        while lo < hi:
            mid = (lo + hi) // 2
            if timestamp(stream, mid) < event["at_ms"]:
                lo = mid + 1
            else:
                hi = mid
        if not 0 < lo < source["records"] or timestamp(stream, lo - 1) != event["before_ms"]:
            raise ValueError(f"Unverified unit boundary for {event['id']}")
        event["at_ms"] = timestamp(stream, lo)


def prepare(plan_path: Path, fingerprints: Path, output: Path) -> None:
    plan = json.loads(plan_path.read_bytes())
    with zipfile.ZipFile(fingerprints) as z:
        rows = csv.DictReader(io.TextIOWrapper(z.open("fingerprints.csv")))
        manifest = {r["path"]: r for r in rows}
    changes = []
    sources = {}
    for s in plan["sources"]:
        p = Path(s["path"])
        row = manifest[str(p)]
        size = p.stat().st_size
        if size != int(row["bytes"]) or size % 24 or "tail" in s:
            raise ValueError(f"Archive mismatch for {p}")
        sources[s["id"]] = s
        s.update(records=size // 24, sha256=row["sha256"])
    for key in ("token_units_v1", "ticker_resets_v1"):
        for event in plan.get(key, []):
            old = event["at_ms"]
            bind_event(event, sources[event["id"]])
            if old != event["at_ms"]:
                changes.append({"before": old, "after": event["at_ms"], "id": event["id"]})
        if key in plan:
            plan[key].sort(key=lambda event: (event["at_ms"], event["id"]))
    plan["source_manifest_sha256"] = hashlib.sha256(canonical(plan["sources"])).hexdigest()
    plan["output_file"] = str(output.resolve() / "features.bin")
    output.mkdir(parents=True, exist_ok=True)
    write(output / "boundaries.json", changes)
    write(output / "plan.json", plan)
    print(len(sources), sum(s["records"] for s in sources.values()), changes)


def bind_replay(parent: Path, root: Path) -> None:
    from scripts.research_sweep_matrix import _digest, _window_records
    from scripts.run_global_tp_release import WINDOWS

    target = root / "templates"
    target.mkdir(exist_ok=True)
    features = json.loads((root / "features/plan.json").read_bytes())
    current = {s["id"]: s for s in features["sources"] if s["trade"]}
    calendar = json.loads((parent / "calendar.json").read_bytes())
    for e in calendar["events"]:
        e["sha256"] = current[e["id"]]["sha256"]
    rules = dict(
        schema="grid-mr-B1-v1",
        events=calendar["events"],
        parent_sha256=hashlib.sha256((parent / "calendar.json").read_bytes()).hexdigest(),
    )
    link_calendar(root / "calendar.json", canonical(rules))
    counts = {}
    sources = None
    for n, window in ((12, "annual"), (24, "continuous")):
        for order in ("ohlc", "olhc"):
            name = f"{n}-{order}.json"
            plan = json.loads((parent / "templates" / name).read_bytes())
            if (plan["start_ms"], plan["end_ms"]) != WINDOWS[window]:
                raise ValueError("wrong period")
            if plan["intraminute_order_v1"] != order.upper():
                raise ValueError("wrong path")
            if {s["id"] for s in plan["sources"]} != current.keys() or len(current) != 5212:
                raise ValueError("selection and replay rosters differ")
            if sources is None:
                sources = []
                for old in plan["sources"]:
                    fresh = current[old["id"]]
                    if fresh["path"] != old["path"]:
                        raise ValueError("unexpected archive path")
                    s = {k: old[k] for k in ("id", "path", "venue", "symbol", "rules")}
                    with open(s["path"], "rb") as stream:
                        s.update(
                            first_ms=timestamp(stream, 0),
                            last_ms=timestamp(stream, fresh["records"] - 1),
                            records=fresh["records"],
                            sha256=fresh["sha256"],
                            bytes=fresh["records"] * 24,
                        )
                    sources.append(s)
            if [s["id"] for s in plan["sources"]] != [s["id"] for s in sources]:
                raise ValueError("template source ordering differs")
            plan["sources"] = sources
            plan["token_units_v1"] = features["token_units_v1"]
            for e in plan["delistings_v1"]["events"]:
                e["sha256"] = current[e["id"]]["sha256"]
            for e in plan["market_rules_v1"]["events"]:
                e["sha256"] = current[e["id"]]["sha256"]
            if (
                plan["market_rules_v1"]["events"] != rules["events"]
                or plan["market_rules_v1"]["policy"] != "B1"
            ):
                raise ValueError("dated rules differ from reference")
            plan["market_rules_v1"]["sha256"] = _digest(rules)
            del plan["selection_features"], plan["output_dir"]
            write(target / name, plan)
        counts[window] = _window_records(sources, WINDOWS[window])
    write(root / "records.json", counts)
    print(counts)


def reviewed_events(sources: list[Row]) -> list[Row]:
    """Start with the independently pinned splits. Only update file and adjacency evidence."""
    from scripts.token_units import CALENDAR

    roster = {s["id"]: s for s in sources}
    rows = json.loads(CALENDAR.read_bytes())["events"]
    events = [e for e in rows if e["id"] in roster]
    for event in events:
        bind_event(event, roster[event["id"]])
    return sorted(events, key=lambda e: (e["at_ms"], e["id"]))


def prepare_ledger(parent: Path, root: Path) -> None:
    """Make a study-local copy of the hash-pinned accounting check for a new archive."""
    from scripts.research_sweep_matrix import _digest
    from scripts.results_accounting import verified
    from scripts.run_equity_tp import LEDGER_SHA
    from scripts.run_global_tp_release import EXPECTED

    plan = json.loads((root / "templates/24-ohlc.json").read_bytes())
    counts = json.loads((root / "records.json").read_bytes())
    if reviewed_events(plan["sources"]) != plan["token_units_v1"]:
        raise ValueError("conversion events differ from the reviewed calendar")
    before = json.loads((parent / "templates/24-ohlc.json").read_bytes())

    def inventory(data: Row) -> str:
        return _digest(sorted((s["id"], s["sha256"]) for s in data["sources"]))

    # Leave every monetary, trade, inventory, time and fee assertion in the
    # existing verifier intact. Bind its old inventory constants to this study.
    text = verified(parent / "tools/verify_packets.py", LEDGER_SHA).read_text()
    bindings = {
        inventory(before): inventory(plan),
        "from scripts.token_units import token_events": (
            "from scripts.mr_inputs import reviewed_events as token_events"
        ),
        **{str(n): str(counts[key]) for key, n in EXPECTED.items()},
    }
    for old, new in bindings.items():
        if text.count(old) != 1:
            raise ValueError("unrecognised ledger version")
        text = text.replace(old, new)
    (root / "tools").mkdir(exist_ok=True)
    (root / "tools/verify_packets.py").write_text(text)
    write(root / "tools/bindings.json", bindings)


def bind_study(parent: Path, root: Path) -> None:
    """Bind a fresh study directory after selection-features has finished."""
    if (root / "study.json").exists() or (root / "runs").exists():
        raise ValueError("cannot rebind an existing study")
    inputs = json.loads((root / "features/plan.json").read_bytes())
    receipt = json.loads((root / "features/receipt.json").read_bytes())
    if (
        receipt["source_manifest_sha256"] != inputs["source_manifest_sha256"]
        or receipt["trade_count"] != sum(s["trade"] for s in inputs["sources"])
        or not receipt["parts"]
    ):
        raise ValueError("selection features do not match the study")
    bind_replay(parent, root)
    prepare_ledger(parent, root)
    plan = json.loads((root / "templates/24-ohlc.json").read_bytes())
    (root / "abn").mkdir(exist_ok=True)
    write(
        root / "abn/plan.json",
        dict(
            schema="grid-abn-preparation-v1",
            selection_features={"parts": receipt["parts"]},
            market_rules_v1=plan["market_rules_v1"],
        ),
    )


def wick_ledger(text: str) -> str:
    """Use the same split-basis convention on conversion as on later executions."""
    line = "cost = exact(c * take, q)"
    if text.count(line) != 1:
        raise ValueError("unrecognised FIFO verifier")
    return text.replace(
        line,
        "cost = (self.terms.released_basis(k, c, take, q) "
        'if n > d and getattr(self, "terms", None) else exact(c * take, q))',
    )


def prepare_wicks(parent: Path, root: Path, binary: Path) -> None:
    """Prepare a new immutable study, reusing only the named parent's frozen inputs."""
    from scripts.mr_study import PARENT_SHA, plans_for
    from scripts.results_accounting import verified

    parent = parent.resolve(strict=True)
    binary = binary.resolve(strict=True)
    original = verified(parent / "study.json", PARENT_SHA)
    pins = verified(
        parent / "pinned.sha256",
        "84df208eea74485a3552348ca8cb056636ad160cd99a59a4796dc0de4d128436",
    )
    root.mkdir(mode=0o700)
    shutil.copyfile(original, root / "parent-study.json")
    for line in pins.read_text().splitlines():
        digest, name = line.split("  ", 1)
        if name.startswith("snapshot/") or name == "grid_backtest":
            continue
        target = root / name
        target.parent.mkdir(exist_ok=True)
        source = verified(parent / name, digest)
        if name == "tools/verify_packets.py":
            shutil.copyfile(source, target.with_name("parent_ledger.py"))
            target.write_text(wick_ledger(source.read_text()))
        else:
            copy_study_input(source, target)
    # Receipts reference the original feature parts and ABN file by absolute
    # path. The engine checks every part against its SHA-256 before use.
    plans_for(root)
    snapshot_study(root, binary)


def snapshot_study(
    root: Path, binary: Path, *, isolation: bool = False, resilience: bool = False
) -> None:
    """Pin the offline executable, sources and launch commands in the new study."""
    from scripts.research_sweep import sha256

    shutil.copy(binary, root / "grid_backtest")
    project = Path(__file__).resolve().parents[1]
    for folder in ("cpp/backtest", "scripts", "src/grid", "research"):
        shutil.copytree(
            project / folder,
            root / "snapshot" / folder,
            copy_function=copy_study_input,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    launch = root / "launch"
    commands = """#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
root=$PWD
date -u
sha256sum --quiet -c pinned.sha256
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1
cd snapshot
export PYTHONPATH="$PWD:$PWD/src"
python=/opt/grid-tools/results-viewer/bin/python
"$python" -uB -m scripts.run_mr_study "$root"
"""
    if (root / "listing-queue.json").exists():
        commands = commands.replace("scripts.run_mr_study", "scripts.mr_listing_study --run")
    elif (root / "queue.json").exists():
        commands = commands.replace("scripts.run_mr_study", "scripts.mr_adaptive --run")
    elif (root / "adaptive.json").exists():
        # The adaptive runner also finalizes the study-specific report.
        pass
    elif (root / "steps-parent-study.json").exists():
        commands += 'exec "$python" -uB -m scripts.mr_step_report "$root"\n'
    elif resilience:
        commands += 'exec "$python" -uB -m scripts.mr_resilience_report "$root"\n'
    elif isolation:
        commands += 'exec "$python" -uB -m scripts.mr_isolation_report "$root"\n'
    launch.write_text(commands)
    launch.chmod(0o700)
    files = [p for p in sorted(root.rglob("*")) if p.is_file()]
    digest_file = root / "pinned.sha256.tmp"
    digest_file.write_text("".join(f"{sha256(p)}  {p.relative_to(root)}\n" for p in files))
    digest_file.replace(root / "pinned.sha256")
    print(launch.resolve())


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--wicks":
        prepare_wicks(*map(Path, sys.argv[2:]))
        sys.exit()
    if len(sys.argv) != 4:
        sys.exit(
            "mr_inputs PLAN FINGERPRINTS FEATURES_DIR | --bind PARENT STUDY_DIR "
            "| --wicks PARENT NEW_ROOT BINARY"
        )
    if sys.argv[1] == "--bind":
        bind_study(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        prepare(*map(Path, sys.argv[1:]))
