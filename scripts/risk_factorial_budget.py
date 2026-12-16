"""Frozen selections and verified completion for the two-wave GRID experiment."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.build_results_gallery import verify_comparison
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze

Row = dict[str, Any]
WAVE_SIZE = 256
PACKET_SIZE = 16
SELECTED_DIR = "selected-512"
TIMED_DIR = "budget-20h"
SELECTED_SCHEMA = "grid-risk-factorial-selected-v1"


class TimeBudgetReached(Exception):
    """No further complete packet fits in the active experiment."""


@dataclass(frozen=True)
class Selection:
    directory: Path
    starting_time: int
    packet_seconds: float
    wave_count: int = 2

    @property
    def configurations(self) -> int:
        return self.wave_count * WAVE_SIZE

    def progress_fields(self) -> Row:
        return dict(policy=str(self.directory / "policy.json"), time_limit_seconds=None)


@dataclass(frozen=True)
class Budget(Selection):
    @property
    def deadline(self) -> int:
        return self.starting_time + 20 * 3600

    @property
    def compute_deadline(self) -> int:
        return self.deadline - 2 * 3600

    def admit(self, samples: list[float], count: int, now: float) -> None:
        # The slower order determines completion. Leave room for observed packet variation.
        seconds = max(self.packet_seconds, sum(samples[-4:]) / len(samples[-4:]) if samples else 0)
        if now + seconds * 1.15 * count >= self.compute_deadline:
            raise TimeBudgetReached(f"insufficient time for {count} further paired packet(s)")

    def progress_fields(self) -> Row:
        return dict(
            deadline_unix=self.deadline,
            compute_deadline_unix=self.compute_deadline,
            policy=str(self.directory / "policy.json"),
        )


def prepare(root: Path, start: int | None, runner: str) -> Selection:
    timed = start is not None
    folder = root / (TIMED_DIR if timed else SELECTED_DIR)
    path = folder / "policy.json"
    if not path.exists():
        st = run.read_json(root / "study.json")
        prior = root / TIMED_DIR / "policy.json"
        timing_source: Row = {}
        if not timed and prior.is_file():
            # A resumed native packet's elapsed time only measures its last segment.
            # Retain the original throughput sample for ETA across the handover.
            load_selection(root, run.sha256(prior.parent / "runner.json"), timed=True)
            original = run.read_json(prior)
            observed = original["initial_measurements"]
            started = original["starting_time"]
            timing_source["throughput_source"] = descriptor(prior)
        else:
            started = start if start is not None else int(time.time())
            first = root / "wave-01" / "runs" / "r60-p01" / "once60"
            observed = {}
            for order in ORDERS:
                row = run.read_json(first / order / "progress.json")
                records, seconds = row["processed_records"], row["elapsed_seconds"]
                require(
                    0 < records <= st["records"] and math.isfinite(seconds) and seconds > 0,
                    "no measured throughput for initial packet",
                )
                observed[order] = dict(records=records, seconds=seconds)
        rate = max(st["records"] * o["seconds"] / o["records"] for o in observed.values())
        selection: Selection
        if start is not None:
            budget = Budget(folder, start, rate)
            require(start <= time.time() < budget.deadline, "expired or future experiment")
            timing_source.update(
                deadline_unix=budget.deadline,
                compute_deadline_unix=budget.compute_deadline,
                reserve_seconds=7200,
            )
            selection = budget
        else:
            selection = Selection(folder, started, rate)
            timing_source["time_limit_seconds"] = None
        freeze(
            path,
            dict(
                schema="grid-risk-factorial-wall-budget-v1" if timed else SELECTED_SCHEMA,
                parent=descriptor(root / "study.json"),
                runner_sha256=runner,
                starting_time=started,
                configurations=selection.configurations,
                wave_count=selection.wave_count,
                initial_paired_packet_seconds=rate,
                initial_measurements=observed,
                first_wave=descriptor(root / "wave-01" / "study.json"),
                selection="first two preregistered waves; wave two uses first-year reference paths",
                native_binary=st["binary"],
                first_year_cutoff="2025-11-01",
                checks={
                    name: run.sha256(folder / name)
                    for name in ("regressions.log", "ruff.log", "mypy.log")
                },
                records=st["records"],
                **timing_source,
            ),
        )
    sealed = load_selection(root, runner, timed=timed)
    require(start is None or sealed.starting_time == start, "original start time differs")
    return sealed


def load_selection(root: Path, runner: str, *, timed: bool = False) -> Selection:
    directory = root / (TIMED_DIR if timed else SELECTED_DIR)
    p = run.read_json(directory / "policy.json")
    policy = Budget if timed else Selection
    b = policy(directory, p["starting_time"], p["initial_paired_packet_seconds"])
    st = run.read_json(root / "study.json")
    if isinstance(b, Budget):
        require(
            p["schema"] == "grid-risk-factorial-wall-budget-v1"
            and p["deadline_unix"] == b.deadline
            and p["compute_deadline_unix"] == b.compute_deadline,
            "changed wall budget",
        )
    else:
        require(
            p["schema"] == SELECTED_SCHEMA
            and p["time_limit_seconds"] is None
            and not {"deadline_unix", "compute_deadline_unix", "reserve_seconds"}.intersection(p),
            "unexpected time limit in fixed selection",
        )
    require(
        p["runner_sha256"] == runner
        and p["parent"] == descriptor(root / "study.json")
        and p["first_wave"] == descriptor(root / "wave-01" / "study.json")
        and p["native_binary"] == st["binary"]
        and p["records"] == st["records"]
        and p["wave_count"] == b.wave_count
        and p["configurations"] == b.configurations
        and math.isfinite(b.packet_seconds)
        and b.packet_seconds > 0,
        "changed budget binding",
    )
    for name, sha in p["checks"].items():
        verified(directory / name, sha)
    return b


def collect(
    root: Path, budget: Selection, parent: Row
) -> tuple[list[Path], list[Any], list[Row], list[float]]:
    """Only fully published waves enter the financial comparison; keep other verified packets."""
    published: list[Path] = []
    ids: set[str] = set()
    retained_ids: set[str] = set()
    remaining = []
    timings = []
    for n in range(1, budget.wave_count + 1):
        wave = root / f"wave-{n:02d}"
        if not (wave / "study.json").is_file():
            continue
        meta = run.read_json(wave / "study.json")
        require(
            meta["study_sha256"] == run.sha256(root / "study.json")
            and meta["decision_sha256"] == run.sha256(wave / "decision.json")
            and meta["records"] == parent["records"]
            and meta["binary"] == parent["binary"],
            "wave belongs to another experiment",
        )
        ready = (wave / "streamlit-publication.json").is_file()
        wave_ids: set[str] = set()
        groups: Row = {}
        for arm in meta["arms"]:
            stamp = wave / "packets" / f"{arm}.json"
            if not stamp.exists():
                continue
            p = run.read_json(stamp)
            cfg = [c["id"] for c in meta["configs"][arm + "/once60"]]
            expected = {arm + "/once60/" + o for o in ORDERS}
            require(
                p["manifest"] == run.sha256(wave / "study.json")
                and cfg == p["cases"]
                and len(cfg) == len(set(cfg)) == PACKET_SIZE
                and p["records_per_trajectory"] == parent["records"]
                and set(p["groups"]) == expected
                and wave_ids.isdisjoint(cfg),
                "packet does not match the planned paired settings",
            )
            verified(Path(p["data"]["path"]), p["data"]["sha256"])
            for key, sha in p["groups"].items():
                verified(wave / "runs" / key / "verified.json", sha)
            wave_ids.update(cfg)
            groups.update(p["groups"])
            if p["clean_packet"]:
                timings.append(p["wall_seconds"])
            if not ready:
                remaining.append(
                    dict(receipt=descriptor(stamp), binary=p["data"], configurations=len(cfg))
                )
        require(retained_ids.isdisjoint(wave_ids), "duplicate across waves")
        retained_ids.update(wave_ids)
        if ready:
            publication = run.read_json(wave / "streamlit-publication.json")["publication"]
            require(
                publication == descriptor(wave / "publication.json") and len(wave_ids) == WAVE_SIZE,
                "partial published wave",
            )
            pub = run.read_json(wave / "publication.json")
            require(
                pub["groups"] == groups and pub["cases"] == 2 * WAVE_SIZE,
                "incomplete paired evidence",
            )
            verify_comparison(wave / "publication.json", pub)
            ids.update(wave_ids)
            published.append(wave)
    require(
        retained_ids <= {entry[-1] for entry in parent["design"]},
        "unregistered setting in a verified packet",
    )
    design = [entry for entry in parent["design"] if entry[-1] in ids]
    require(
        len(design) == len(ids) == len(published) * WAVE_SIZE,
        "unknown configuration in bounded wave",
    )
    return published, design, remaining, timings
