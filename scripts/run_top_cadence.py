"""Offline, matched top-size / ranking-frequency experiment on the wide LIMIT build."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO

from scripts import research_sweep as run
from scripts.research_accounting_output import financial_rows, require
from scripts.research_sweep_matrix import _verified_results, _window_records
from scripts.results_accounting import verified
from scripts.run_accounting_study import _interrupted_plan
from scripts.run_global_tp_release import (
    EXPECTED,
    ORDERS,
    TWO,
    WINDOWS,
    read_binary,
    save_binary,
    summarize,
)

PARENT = Path("/opt/grid-runs/global-tp-release-20261206-d1cm5ok6")
PARENT_HASH = "dc41de1953a6a1dc83ffe45a72761fc37d17dfb92ea16dd44a8bbc379d7f1647"
BASES = ("s08-t16-e22-g04", "s10-t16-e10-g04")
TOPS = (5, 10, 20, 40, 80, 92)
WEIGHTS = ("fixed", "sqrt")
SCHEDULES = ((60, 60), (120, 120), (240, 240), (30, 60), (30, 30), (15, 60), (15, 15))
CONTROL_IDS = {*BASES, BASES[0] + "+ps-k40-protected-fixed", BASES[1] + "+ps-k20-protected-sqrt"}
Row = dict[str, Any]


def rosters(parent: Row) -> tuple[list[Row], list[Row]]:
    bases = {c["id"]: c for c in parent["configs"] if c["id"] in BASES}
    rows = [
        dict(
            bases[base],
            id=f"{base}+ps-k{k}-protected-{weight}",
            portfolio_selection_v1=dict(score="protected", top_k=k, weight=weight),
        )
        for base in BASES
        for weight in WEIGHTS
        for k in TOPS
    ]
    controls = [c for c in [*bases.values(), *rows] if c["id"] in CONTROL_IDS]
    assert len(controls) == 4 and len(rows) == 24
    for c in controls:
        require(
            c == next(v for v in parent["configs"] if v["id"] == c["id"]),
            "changed control parameters",
        )
    return controls, rows


def groups(study: Row) -> list[tuple[str, int, int, str, str, list[Row]]]:
    result = []
    for phase, bar, review in [("control", 60, 60), *((f"b{b}-r{r}", b, r) for b, r in SCHEDULES)]:
        configs = study["control_configs"] if phase == "control" else study["risk_configs"]
        if phase == "b60-r60":
            configs = [c for c in configs if c["id"] not in CONTROL_IDS]
        for window in WINDOWS:
            for order in ORDERS:
                result.append((phase, bar, review, window, order, configs))
    return result


def prepare(root: Path) -> None:
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_HASH))
    parent = run.read_json(verified(PARENT / "study.json", pub["study_sha256"]))
    require(pub["status"] == "VERIFIED" and pub["new"] == 32, "unverified release control")
    controls, cases = rosters(parent)
    before = read_binary(PARENT / "comparison.bin", pub["comparison_sha256"])["release"]
    refs = {k: v for k, v in before.items() if k.split("/")[2] in CONTROL_IDS}
    require(len(refs) == 16, "missing hourly controls")
    save_binary(root / "controls.bin", refs)
    template = run.read_json(verified(Path(parent["template_path"]), parent["template_sha256"]))
    require(
        len({s["id"] for s in template["sources"]}) == len(template["sources"]) == 5212
        and len({s["venue"] for s in template["sources"]}) == 7
        and all(_window_records(template["sources"], v) == EXPECTED[k] for k, v in WINDOWS.items()),
        "archive coverage differs",
    )
    for k, h in pub["accounting_dependencies"].items():
        verified(Path(k), h)
    feature_plan = TWO / "feature-plan.json"
    f = run.read_json(feature_plan)
    h = run.sha256(TWO / "features.bin")
    require(
        h == parent["features"]["continuous"]["sha256"] and len(f["sources"]) == 7562,
        "wrong feature sources",
    )
    binary = root / "build/grid_backtest"
    study = dict(
        schema="grid-top-cadence-v1",
        parent_sha256=PARENT_HASH,
        accounting=pub["accounting_dependencies"],
        parent_study_sha256=pub["study_sha256"],
        controls_sha256=run.sha256(root / "controls.bin"),
        control_configs=controls,
        risk_configs=cases,
        schedules=SCHEDULES,
        windows=WINDOWS,
        orders=ORDERS,
        records=EXPECTED,
        trajectories=680,
        template_path=parent["template_path"],
        template_sha256=parent["template_sha256"],
        hourly=parent["features"],
        feature_plan=str(feature_plan),
        feature_plan_sha256=run.sha256(feature_plan),
        binary=str(binary),
        binary_sha256=run.sha256(binary),
        runner_sha256=run.sha256(Path(__file__)),
        native={
            str(f.relative_to(root / "native")): run.sha256(f)
            for f in sorted((root / "native").rglob("*"))
            if f.is_file()
        },
        limits=parent["limits"],
        ranking="minimum of four exact net RP/month over same path peak spent; all four >=10%",
    )
    require(sum(len(g[-1]) for g in groups(study)) == 680, "incomplete planned matrix")
    if (root / "study.json").exists():
        require(
            run.read_json(root / "study.json") == json.loads(json.dumps(study)),
            "different existing study",
        )
    else:
        run.write_json(root / "study.json", study)


def feature_set(root: Path, study: Row, bar: int, window: str, lock: BinaryIO) -> Row:
    if bar == 60:
        return dict(study["hourly"][window])
    stage = root / "features" / str(bar)
    stage.mkdir(parents=True, exist_ok=True)
    receipt_path = stage / "verified.json"
    if not receipt_path.is_file():
        work = Path(tempfile.mkdtemp(prefix="attempt-", dir=stage))
        base = run.read_json(verified(Path(study["feature_plan"]), study["feature_plan_sha256"]))
        plan = dict(
            base,
            schema="grid-portfolio-selection-features-v2",
            bar_minutes=bar,
            output_file=str(work / "features.bin"),
        )
        planfile = work / "plan.json"
        run.write_json(planfile, plan)
        started = time.monotonic()
        with (work / "stdout.json").open("xb") as out, (work / "stderr.log").open("xb") as err:
            child = subprocess.Popen(
                [study["binary"], "selection-features", str(planfile)],
                stdout=out,
                stderr=err,
                pass_fds=(lock.fileno(),),
            )
            try:
                while child.poll() is None:
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        run.check_resources(
                            run.resource_observation(root, child.pid), study["limits"]
                        )
                require(child.returncode == 0, f"feature preparation failed, see {work}")
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait()
        receipt = run.read_json(work / "stdout.json")
        require(
            receipt["source_manifest_sha256"] == plan["source_manifest_sha256"]
            and receipt["trade_count"] == 5212
            and receipt["scanned_records"] == sum(s["records"] for s in base["sources"])
            and receipt["frame_count"] * bar * 60000 == base["end_ms"] - base["start_ms"]
            and receipt["bar_minutes"] == bar,
            "incomplete feature generation",
        )
        for part in receipt["parts"]:
            verified(Path(part["path"]), part["sha256"])
        run.write_json(
            receipt_path,
            dict(
                study_sha256=run.sha256(root / "study.json"),
                wall_seconds=time.monotonic() - started,
                plan_sha256=run.sha256(planfile),
                receipt=receipt,
            ),
        )
    receipt = run.read_json(receipt_path)
    require(receipt["study_sha256"] == run.sha256(root / "study.json"), "feature study mismatch")
    return dict(parts=receipt["receipt"]["parts"])


def extract(frame: Row, cfg: Row, window: str) -> Row:
    table, months = financial_rows(frame)
    row = summarize(
        table["total"],
        months["total"],
        dict(config_id=cfg["id"], trade_hash=frame["trade_hash"], pairs=frame["pair_fingerprint"]),
        window,
    )
    for m, item in zip(row["monthly"], frame["performance"]["total"]["monthly"], strict=True):
        require(
            Fraction(m[1])
            == Fraction(item["net_profit_closed"]) - Fraction(item["net_loss_closed"]),
            "independent monthly realized P/L differs",
        )
    v = frame["total"]
    net = Fraction(v["realized_gross"]) - Fraction(v["fees"]) + Fraction(v["spent"]) / 500
    require(net == Fraction(row["rp"]), "net RP differs from lifetime realized after fees")
    cycle = frame["aggregate_cycles"]["global"]
    row.update(
        global_completions=cycle["completed_count"],
        original_pending=cycle["pending_original_positions"],
    )
    risk = frame.get("portfolio_selection", {})
    require(
        bool(risk) == ("portfolio_selection_v1" in cfg)
        and all(risk.get(k) == v for k, v in cfg.get("portfolio_selection_v1", {}).items()),
        "wrong risk model",
    )
    if risk:
        cost, outside = (
            Fraction(risk["inventory_cost_minutes"]),
            Fraction(risk["draining_cost_minutes"]),
        )
        require(0 <= outside <= cost, "outside-top exposure exceeds inventory")
        row["risk"] = dict(
            updates=risk["updates"],
            rotations=risk["rotations"],
            inventory_cost_minutes=str(cost),
            draining_cost_minutes=str(outside),
            peak_positions=risk["peak_open_positions"],
        )
    return row


def execute(root: Path, controls_only: bool = False) -> None:
    study = run.read_json(root / "study.json")
    digest = run.sha256(root / "study.json")
    binary = verified(Path(study["binary"]), study["binary_sha256"])
    require(study["runner_sha256"] == run.sha256(Path(__file__)), "study runner has changed")
    template = run.read_json(verified(Path(study["template_path"]), study["template_sha256"]))
    controls = read_binary(root / "controls.bin", study["controls_sha256"])
    run.LIMITS = study["limits"]
    run._ACTIVE_JOB_ROOT = root
    count = 0
    active = root / "active.json"
    with run.HeavyJobLock() as lock:
        for phase, bar, review, w, o, configs in groups(study):
            if controls_only and phase != "control":
                break
            stage = root / "runs" / phase / w / o
            stage.mkdir(parents=True, exist_ok=True)
            name = f"{phase}/{w}/{o}"
            stamp = stage / "verified.json"
            if stamp.exists():
                saved = run.read_json(stamp)
                require(
                    saved["study_sha256"] == digest and saved["scenario"] == name,
                    "incompatible receipt",
                )
                verified(stage / "results.bin", saved["results_sha256"])
                count += len(configs)
                continue
            run.write_json(
                root / "progress.json",
                dict(verified=count, total=680, status="PREPARING", scenario=name),
            )
            feature = feature_set(root, study, bar, w, lock)
            window = study["windows"][w]
            ident = dict(study=digest, scenario=name, first=0, end=len(configs))
            work = Path(tempfile.mkdtemp(prefix=".000000-", dir=stage))
            plan = dict(
                template,
                configurations=configs,
                start_ms=window[0],
                end_ms=window[1],
                intraminute_order_v1=o.upper(),
                release_closed_pairs_on_global_tp_v1=True,
                wide_control_risk_v1=True,
                selection_features=feature,
                selection_review_minutes=review,
                balance_statistics="summary",
                threads=32,
                scheduler="dynamic",
                trace=False,
                runtime_limits=run.LIMITS,
                output_dir=str(work / "engine"),
                resume=False,
            )
            prior = run.read_json(active) if active.is_file() else {}
            plan, copied = _interrupted_plan(prior, ident, plan, binary, work)
            run.write_json(
                active,
                dict(
                    **ident,
                    identity=ident,
                    workdir=str(work),
                    checkpoint_workdir=str(copied) if copied else None,
                ),
            )
            run.write_json(
                root / "progress.json",
                dict(
                    verified=count,
                    total=680,
                    status="RUNNING",
                    scenario=name,
                    records=EXPECTED[w],
                    progress=str(work / "progress.json"),
                ),
            )
            ex = run.engine_run(
                binary, plan, work, work / "progress.json", checkpoint_grace_seconds=None
            )
            summary = run.read_json(verified(work / "engine/summary.json", ex["summary_sha256"]))
            require(
                ex["exit_code"] == 0
                and not ex["cancelled"]
                and not ex["resource_error"]
                and summary["intraminute_order_v1"] == o.upper()
                and summary["release_closed_pairs_on_global_tp_v1"]
                and summary["execution_model"] == "limit_orders_v1"
                and summary["selection_bar_minutes"] == bar
                and summary["selection_review_minutes"] == review
                and not summary.get("duration_stopped")
                and summary["audit"]["source_sha256_verified"],
                "wrong replay conditions",
            )
            frames = _verified_results(
                dict(summary, statistics_calendar_scope="venue_own_observed_span_v1"),
                configs,
                template["sources"],
                full_history=False,
                expected_records=EXPECTED[w],
                binary_sha256=study["binary_sha256"],
                statistics_required=True,
                result_dir=work / "engine",
            )
            by_id = {c["id"]: c for c in configs}
            rows = {}
            for f in frames:
                cid = f["id"]
                require(cid not in rows, "duplicate configuration result")
                row = extract(f, by_id[cid], w)
                if phase == "control":
                    control = controls[f"{w}/{o}/{cid}"]
                    require(
                        {k: v for k, v in row.items() if k != "risk"} == control,
                        "archived hourly control differs: " + cid,
                    )
                rows[cid] = row
            require(rows.keys() == by_id.keys(), "group incomplete")
            save_binary(stage / "results.bin", rows)
            run.write_json(
                stamp,
                dict(
                    scenario=name,
                    study_sha256=digest,
                    execution=ex,
                    records=EXPECTED[w],
                    cases=len(rows),
                    results_sha256=run.sha256(stage / "results.bin"),
                ),
            )
            count += len(rows)
        require(count == (16 if controls_only else 680), "incomplete study")
        run.write_json(
            root / "progress.json",
            dict(
                status="CONTROLS_VERIFIED" if controls_only else "CALCULATIONS_VERIFIED",
                verified=count,
                total=680,
                study_sha256=digest,
            ),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "controls", "run"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.action == "prepare":
        prepare(root)
    else:
        execute(root, args.action == "controls")


if __name__ == "__main__":
    main()
