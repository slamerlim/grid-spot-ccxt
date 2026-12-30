"""Paired P12 replay. Reuse the 30/7 inputs, changing one policy at a time."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from scripts import mr_windows as windows
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import snapshot_study, write
from scripts.mr_study import Row
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_delist_study import freeze

PROFILES = {"A": "narrow", "E": "medium"}
ARCHIVES = {
    "A": Path("/opt/grid-runs/equity-mr-narrow-20261229-a"),
    "E": Path("/opt/grid-runs/equity-mr-extended-20261229-e"),
}
FORMULAS = ("half", "step", "double", "recover")
PAIRED = Path("/opt/grid-runs/equity-mr-paired-20261229")
SCORES = ("protected", "abn10", "abn_eqb")


def variants(control: Row, profile: str, *, abn: bool = False) -> list[Row]:
    spacing = PROFILES[profile]
    cfg = windows.variant(control, spacing, 30, 7)
    require(
        cfg["mr_v1"]["wick_rank"] is True and cfg["mr_v1"]["wick_signal"] == "either",
        "unexpected 30/7 control",
    )
    changes: dict[str, Row] = {
        "rank": {},
        "none": dict(wick_rank=False),
        "widen": dict(wick_rank=False, spacing=spacing + "_wick"),
        "both": dict(spacing=spacing + "_wick"),
        **{formula: dict(local_tp=formula) for formula in FORMULAS},
        "mean": dict(venue_mean=True),
    }
    if abn:
        changes = {
            f"{score}-{label}": changes[label] | ({} if score == "protected" else {"score": score})
            for score in SCORES
            for label in ("rank", "none")
        }
    return [
        dict(cfg, id=f"P12-{profile}-{label}", mr_v1=cfg["mr_v1"] | change)
        for label, change in changes.items()
    ]


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    plans = {}
    for period, base, control in windows.packet_templates(root, meta):
        for profile in PROFILES:
            name = f"{period}-{profile}"
            plans[name] = dict(
                base,
                configurations=variants(control, profile, abn=meta["stage"] == "abn"),
                output_dir=str(root / "runs" / name / "engine"),
                runtime_limits=base["runtime_limits"].copy(),
            )
    return plans


def _reference(folder: Path, meta: Row, stage: str, spacing: str | None = None) -> list[Row]:
    handoff = run.read_json(folder / "handoff.json")
    status = run.read_json(verified(folder / "status.json", handoff["status_sha256"]))
    study = run.read_json(verified(folder / "study.json", status["study_sha256"]))
    original = study["adaptive"]
    require(
        status["status"] == "COMPLETE"
        and original["stage"] == stage
        and original.get("spacing") == spacing
        and original["templates"] == meta["templates"]
        and original["windows_features_v1"] == meta["windows_features_v1"],
        f"different inputs for {folder.name}",
    )
    results: list[Row] = json.loads(
        verified(folder / "results.json", status["results_sha256"]).read_bytes()
    )
    return results


def bind_controls(root: Path, meta: Row) -> str:
    """Wait until launch to collect the completed references. Keep copies for resuming."""
    target = root / "controls.json"
    if (root / "study.json").exists():
        digest: str = run.read_json(root / "study.json")["paired_controls_sha256"]
        verified(target, digest)
        return digest
    controls: Row = {}
    paired = None
    if meta.get("stage") == "abn" and (PAIRED / "handoff.json").is_file():
        paired = _reference(PAIRED, meta, "paired")
    for profile, spacing in PROFILES.items():
        results = _reference(ARCHIVES[profile], meta, "windows", spacing)
        for period in PERIODS:
            (old,) = [
                r
                for r in results
                if r["period"] == period and r["config_id"] == windows.config_id(spacing, 30, 7)
            ]
            controls[f"{period}-{profile}"] = old
            if paired is not None:
                (none,) = [
                    r
                    for r in paired
                    if r["period"] == period and r["config_id"] == f"P12-{profile}-none"
                ]
                controls[f"{period}-{profile}-none"] = none
    freeze(target, controls)
    return run.sha256(target)


def check_packet(
    root: Path, packet: str, rows: list[Row], digest: str, *, abn: bool = False
) -> None:
    controls = run.read_json(verified(root / "controls.json", digest))
    old = controls[packet]
    profile = packet.rsplit("-", 1)[1]
    expected = variants({"mr_v1": old["mr_v1"]}, profile, abn=abn)
    allowed = {str(p) for p in windows.STEPS[PROFILES[profile]]}
    for cfg, row in zip(expected, rows, strict=True):
        counts = row["cycle_step_counts"]
        require(
            row["config_id"] == cfg["id"]
            and row["mr_v1"] == cfg["mr_v1"]
            and row["funding"] == old["funding"]
            and counts.keys() == row["cycle_level_counts"].keys()
            and counts.keys() <= allowed
            and (bool(counts) or not row["buy_count"]),
            f"inconsistent paired policy, funding or grid steps in {cfg['id']}",
        )
    references = [(old, rows[0])]
    if abn and packet + "-none" in controls:
        references.append((controls[packet + "-none"], rows[1]))
    for reference, repeat in references:
        check_repeat(reference, repeat)


def check_repeat(reference: Row, repeat: Row, *, extra: set[str] | None = None) -> None:
    # The digest covers the entire packet, whose other participants change.
    identity = {"build_sha256", "series_sha256", "config_id", "label", "packet"}
    if extra:
        require(extra <= repeat.keys() and not extra & reference.keys(), "missing new diagnostics")
        identity.update(extra)
    diff = [
        k
        for k in (reference.keys() | repeat.keys()) - identity
        if k not in reference or k not in repeat or reference[k] != repeat[k]
    ]
    require(not diff, f"{repeat['config_id']} control changed: {sorted(diff)}")


def prepare(root: Path, binary: Path, stage: str = "paired") -> None:
    require(stage in ("paired", "abn"), "unknown paired study")
    meta = dict(windows.prepare_inputs(root), schema=f"grid-mr-{stage}-v1", stage=stage)
    if stage == "abn":
        template = root / "templates" / "24-ohlc.json"
        base = run.read_json(verified(template, meta["templates"]["24-ohlc"]))
        meta["abn_features_v1"] = base["abn_features_v1"]
    write(root / "adaptive.json", meta)
    matched_plans(root, meta)
    snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit("mr_paired NEW_ROOT GRID_BACKTEST [abn]")
    prepare(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(strict=True), *sys.argv[3:])
