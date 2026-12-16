"""Run the matched pair-release experiment against the published LIMIT studies."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import zlib
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as run
from scripts.research_accounting_output import financial_rows, require
from scripts.research_sweep_matrix import _verified_results, _window_records
from scripts.results_accounting import MONTH_FIELDS, _blocks, verified
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_accounting_study import _interrupted_plan

RUNS = Path("/opt/grid-runs")
ANNUAL = RUNS / "top100-controls-risk-20261203.PILeNXoV"
TWO = RUNS / "top100-risk-24m-20261204-v8rgm_c3"
TARGETED = RUNS / "ps-k20-global-tp-20261205-7SiC3NQg"
PARENTS = {
    ANNUAL: "6ecaa4bda3053ae800e0bb92185eb2e5f643cf07219ab63d7809f334da72f8e7",
    TWO: "e20c5cc6fc1a51b6185162c9127f4ba8f8c2b8d424a77c182e123ab39a998285",
    TARGETED: "ead9ebf58ef2bf00f0e9a4eef07df53162aad4bd5a5ca4c2c88ffeb1a7e19f24",
}
PANEL = {
    "s10-t16-e10-g04": "ps-k20-protected-sqrt",
    "s02-t10-e04-g22": "ps-k20-protected-sqrt",
    "s06-t16-e08-g24-d55": "ps-k20-protected-fixed",
    "s08-t16-e22-g04": "ps-k40-protected-fixed",
}
ORDERS = ("ohlc", "olhc")
WINDOWS = {"annual": (1761955200000, 1793491200000), "continuous": (1730419200000, 1793491200000)}
EXPECTED = {"annual": 1721389079, "continuous": 2849453500}
Row = dict[str, Any]


def save_binary(path: Path, value: Any) -> None:
    packed = zlib.compress(msgpack.packb(value, use_bin_type=True), 3)
    if path.exists():
        require(path.read_bytes() == packed, f"verified output differs at {path}")
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(packed)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_binary(path: Path, checksum: str) -> Any:
    return msgpack.unpackb(zlib.decompress(verified(path, checksum).read_bytes()), raw=False)


def summarize(row: Row, months: list[list[Any]], binding: Row, window: str) -> Row:
    start, end = WINDOWS[window]
    prev = Fraction()
    monthly = []
    require([row["start_ms"], row["end_ms"]] == [start, end], "wrong portfolio window")
    for values in months:
        m = dict(zip(MONTH_FIELDS, values, strict=True))
        dt = datetime.fromtimestamp(start // 1000, UTC)
        start = (
            int(dt.replace(year=dt.year + (dt.month == 12), month=dt.month % 12 + 1).timestamp())
            * 1000
        )
        require(
            m["complete_month"] is True
            and (m["start_ms"], m["end_ms"]) == (int(dt.timestamp()) * 1000, start),
            "calendar gap",
        )
        spent = Fraction(m["spent"])
        rp = Fraction(m["realized_gross"]) - Fraction(m["fees"]) + (spent - prev) / 500
        require(
            0 <= spent <= Fraction(m["peak_spent"]) and (m["sell_count"] or rp == 0),
            "invalid monthly accounting",
        )
        monthly.append(
            [dt.strftime("%Y-%m"), str(rp), str(Fraction(m["peak_spent"])), m["sell_count"]]
        )
        prev = spent
    n = len(monthly)
    net = sum((Fraction(m[1]) for m in monthly), Fraction())
    peak = max(Fraction(m[2]) for m in monthly)
    require(
        start == end
        and n == (12 if window == "annual" else 24)
        and net == Fraction(row["rp"])
        and peak == Fraction(row["spent_max"])
        and prev == Fraction(row["spent"])
        and sum(m[3] for m in monthly) == row["sell_count"]
        and peak > 0,
        "control or result failed exact monthly reconciliation",
    )
    require(
        row["config_id"] == binding["config_id"]
        and row["trade_hash"] == binding["trade_hash"]
        and binding["pairs"]["rows"] == 5212,
        "financial rows do not match pair binding",
    )
    return dict(
        rp=str(net),
        mean_rp=str(net / n),
        peak_spent=str(peak),
        pct=str(100 * net / (n * peak)),
        months_with_sells=sum(m[3] > 0 for m in monthly),
        monthly=monthly,
        trade_hash=row["trade_hash"],
        pairs=binding["pairs"],
        buys=row["buy_count"],
        sells=row["sell_count"],
        exit_pending=row["exit_pending"],
        open_positions=row["open_positions"],
    )


def read_control(ref: Row, cid: str, window: str) -> Row:
    directory, i = Path(ref["directory"]), ref["ordinal"]
    verified(directory / "details.bin", ref["data_sha256"])
    verified(directory / "details.sqlite", ref["index_sha256"])
    receipt = run.read_json(verified(directory / "verified.json", ref["receipt_sha256"]))
    require(
        receipt["records"] == EXPECTED[window]
        and not receipt["execution"]["cancelled"]
        and receipt["data_sha256"] == ref["data_sha256"]
        and receipt["index_sha256"] == ref["index_sha256"],
        "unverified control",
    )
    with closing(DetailCatalog(directory)) as cat:
        require(
            cat.metadata("complete") is True
            and cat.metadata("identity") == receipt["identity"]
            and cat.metadata("committed_bytes") == (directory / "details.bin").stat().st_size,
            "incomplete control catalog",
        )
        (start,) = cat.connection.execute(
            "SELECT MAX(ordinal) FROM records WHERE kind='table' AND scope='total' AND ordinal<=?",
            (i,),
        ).fetchone()
        (page,) = _blocks(cat, "table", "total", start, start + 1)
        row = dict(zip(page["fields"], page["rows"][i - start], strict=True))
        (binding,) = _blocks(cat, "binding", "total", i, i + 1)
        (months,) = _blocks(cat, "months", "total", i, i + 1)
        require(
            row["config_id"] == cid and len(months["scopes"]) == 8,
            "wrong control ordinal or venue coverage",
        )
        return summarize(row, months["scopes"]["total"], binding, window)


def references() -> tuple[Row, list[Row], Row]:
    pubs = {p: run.read_json(verified(p / "publication.json", h)) for p, h in PARENTS.items()}
    studies = {
        p: run.read_json(verified(p / "study.json", j["study_sha256"])) for p, j in pubs.items()
    }
    source_study = studies[TARGETED]
    roster = run.read_json(
        verified(ANNUAL / "inputs/roster.json", studies[ANNUAL]["roster_sha256"])
    )
    target_refs = run.read_json(
        verified(TARGETED / "verified-cases.json", pubs[TARGETED]["verified_cases_sha256"])
    )["cases"]
    wanted = {cid for base, model in PANEL.items() for cid in (base, base + "+" + model)}
    refs: Row = {}
    configs: Row = {}

    def add(window: str, folder: Path, group: list[Row], order: str, shards: list[Row]) -> None:
        for i, cfg in enumerate(group):
            cid = cfg["id"]
            if cid not in wanted:
                continue
            require(configs.setdefault(cid, cfg) == cfg, "different parameters under one ID")
            (s,) = (x for x in shards if x["first"] <= i < x["end"])
            directory = folder / s["directory"]
            key = "/".join((window, order, cid))
            require(key not in refs, f"duplicate historical reference {key}")
            refs[key] = dict(
                directory=str(directory),
                ordinal=i,
                data_sha256=s["data_sha256"],
                index_sha256=s["index_sha256"],
                receipt_sha256=run.sha256(directory / "verified.json"),
            )

    for folder, window, arm in (
        (TWO, "continuous", "baseline"),
        (TWO, "continuous", "risk"),
        (ANNUAL, "annual", "risk"),
    ):
        desc = studies[folder]["arms"][arm]
        group = msgpack.unpackb(
            verified(
                folder / "inputs" / (arm + ".bin"), desc.get("sha256") or desc["roster_sha256"]
            ).read_bytes(),
            raw=False,
        )
        for order in ORDERS:
            scenario = f"{arm}/{order}" if folder == TWO else f"{arm}/annual/{order}"
            add(window, folder, group, order, pubs[folder]["shards"][scenario])
    for parent in roster["parent_publications"]:
        file = Path(parent["path"])
        p = run.read_json(verified(file, parent["sha256"]))
        require(
            p["matrix_template_sha256"] == source_study["template_sha256"]
            and p["execution_model"] == "limit_orders_v1"
            and not p["risk_management"]
            and p["window_utc_ms"]["overall"] == list(WINDOWS["annual"]),
            "parent history differs",
        )
        group = msgpack.unpackb(
            verified(file.parent / "matrix-parameters.bin", p["parameters_sha256"]).read_bytes(),
            raw=False,
        )
        for order in ORDERS:
            add("annual", file.parent, group, order, p["scenarios"]["matrix/overall/" + order])
    for cfg in source_study["configurations"]:
        cid = cfg["id"]
        if cid not in wanted:
            continue
        require(configs.setdefault(cid, cfg) == cfg, "targeted base changed")
        for w in WINDOWS:
            for o in ORDERS:
                k = f"{w}/{o}/{cid}"
                refs.setdefault(k, target_refs[k])
    require(
        set(configs) == wanted
        and set(refs) == {f"{w}/{o}/{c}" for w in WINDOWS for o in ORDERS for c in wanted},
        "incomplete control matrix",
    )
    return source_study, [configs[c] for b, m in PANEL.items() for c in (b, b + "+" + m)], refs


def prepare(root: Path, binary: Path) -> Row:
    old, cfgs, refs = references()
    template = run.read_json(verified(Path(old["template_path"]), old["template_sha256"]))
    require(
        len(template["sources"]) == len({s["id"] for s in template["sources"]}) == 5212
        and len({s["venue"] for s in template["sources"]}) == 7
        and all(
            _window_records(template["sources"], window) == EXPECTED[w]
            for w, window in WINDOWS.items()
        ),
        "input coverage differs",
    )
    for feature in old["features"].values():
        verified(Path(feature["path"]), feature["sha256"])
    controls = {
        k: read_control(ref, k.split("/")[2], k.split("/")[0]) for k, ref in sorted(refs.items())
    }
    save_binary(root / "controls.bin", controls)
    study = dict(
        schema="grid-global-pair-release-v1",
        configs=cfgs,
        records=EXPECTED,
        windows=WINDOWS,
        orders=ORDERS,
        references=refs,
        controls_sha256=run.sha256(root / "controls.bin"),
        template_path=old["template_path"],
        template_sha256=old["template_sha256"],
        features=old["features"],
        binary=str(binary),
        binary_sha256=run.sha256(binary),
        limits=old["limits"],
        runner_sha256=run.sha256(Path(__file__)),
        parent_publications={str(p): h for p, h in PARENTS.items()},
        native={p.name: run.sha256(p) for p in sorted((root / "native").glob("*")) if p.is_file()},
        acceptance="Weaker order holds in both windows, rises in one. Target: all four >=10%.",
    )
    if (root / "study.json").exists():
        require(
            run.read_json(root / "study.json") == json.loads(json.dumps(study)),
            "immutable study differs",
        )
    else:
        run.write_json(root / "study.json", study)
    return study


def execute(root: Path) -> None:
    study = run.read_json(root / "study.json")
    binary = verified(Path(study["binary"]), study["binary_sha256"])
    tpl = run.read_json(verified(Path(study["template_path"]), study["template_sha256"]))
    require(
        run.sha256(Path(__file__)) == study["runner_sha256"], "runner changed since preparation"
    )
    controls = read_binary(root / "controls.bin", study["controls_sha256"])
    study_sha = run.sha256(root / "study.json")
    run.LIMITS = study["limits"]
    run._ACTIVE_JOB_ROOT = root
    configs = study["configs"]
    active = root / "active.json"
    with run.HeavyJobLock():
        for w, window in WINDOWS.items():
            for o in ORDERS:
                scenario = f"{w}/{o}"
                stage = root / w / o
                stage.mkdir(exist_ok=True, parents=True)
                if (stage / "verified.json").is_file():
                    receipt = run.read_json(stage / "verified.json")
                    require(receipt["study_sha256"] == study_sha, "incompatible verified results")
                    verified(stage / "results.bin", receipt["results_sha256"])
                    continue
                identity = dict(study=study_sha, scenario=scenario, first=0, end=len(configs))
                work = Path(tempfile.mkdtemp(prefix=".000000-", dir=stage))
                plan = dict(
                    tpl,
                    configurations=configs,
                    start_ms=window[0],
                    end_ms=window[1],
                    intraminute_order_v1=o.upper(),
                    release_closed_pairs_on_global_tp_v1=True,
                    wide_control_risk_v1=True,
                    selection_features=study["features"][w],
                    balance_statistics="summary",
                    threads=32,
                    scheduler="dynamic",
                    trace=False,
                    runtime_limits=run.LIMITS,
                    output_dir=str(work / "engine"),
                    resume=False,
                )
                previous = run.read_json(active) if active.is_file() else {}
                plan, copied = _interrupted_plan(previous, identity, plan, binary, work)
                run.write_json(
                    active,
                    dict(
                        **identity,
                        identity=identity,
                        workdir=str(work),
                        checkpoint_workdir=str(copied) if copied else None,
                    ),
                )
                run.write_json(
                    root / "progress.json",
                    dict(
                        status="RUNNING",
                        scenario=scenario,
                        progress=str(work / "progress.json"),
                        verified=len(list(root.glob("*/*/verified.json"))) * len(configs),
                        total=32,
                    ),
                )
                execution = run.engine_run(
                    binary, plan, work, work / "progress.json", checkpoint_grace_seconds=None
                )
                summary = run.read_json(
                    verified(work / "engine/summary.json", execution["summary_sha256"])
                )
                require(
                    summary["release_closed_pairs_on_global_tp_v1"] is True
                    and summary["intraminute_order_v1"] == o.upper()
                    and summary["execution_model"] == "limit_orders_v1"
                    and not summary.get("duration_stopped"),
                    "incorrect replay policy",
                )
                frames = _verified_results(
                    dict(summary, statistics_calendar_scope="venue_own_observed_span_v1"),
                    configs,
                    tpl["sources"],
                    full_history=False,
                    expected_records=EXPECTED[w],
                    binary_sha256=study["binary_sha256"],
                    statistics_required=True,
                    result_dir=work / "engine",
                )
                results = {}
                for frame in frames:
                    cid = frame["id"]
                    rows, months = financial_rows(frame)
                    binding = dict(
                        config_id=cid,
                        trade_hash=frame["trade_hash"],
                        pairs=frame["pair_fingerprint"],
                    )
                    result = summarize(rows["total"], months["total"], binding, w)
                    cfg = next(c for c in configs if c["id"] == cid)
                    risk = frame.get("portfolio_selection", {})
                    require(
                        all(
                            risk.get(k) == v
                            for k, v in cfg.get("portfolio_selection_v1", {}).items()
                        )
                        and bool(risk) == ("portfolio_selection_v1" in cfg),
                        "risk model mismatch",
                    )
                    for m, item in zip(
                        result["monthly"], frame["performance"]["total"]["monthly"], strict=True
                    ):
                        require(
                            Fraction(m[1])
                            == Fraction(item["net_profit_closed"])
                            - Fraction(item["net_loss_closed"]),
                            "monthly RP differs from closed positions",
                        )
                    cycle = frame["aggregate_cycles"]["global"]
                    result["global_completions"] = cycle["completed_count"]
                    result["original_pending"] = cycle["pending_original_positions"]
                    if not cycle["completed_count"] and not cycle["exiting"]:
                        control = controls[scenario + "/" + cid]
                        require(
                            all(result[k] == v for k, v in control.items()),
                            "result changed without a global signal: " + cid,
                        )
                    results[cid] = result
                require(set(results) == {c["id"] for c in configs}, "incomplete group")
                save_binary(stage / "results.bin", results)
                run.write_json(
                    stage / "verified.json",
                    dict(
                        study_sha256=study_sha,
                        records=EXPECTED[w],
                        scenario=scenario,
                        cases=len(results),
                        results_sha256=run.sha256(stage / "results.bin"),
                        execution=execution,
                        summary_sha256=execution["summary_sha256"],
                    ),
                )
        run.write_json(
            root / "progress.json",
            dict(status="CALCULATIONS_VERIFIED", verified=32, total=32, study_sha256=study_sha),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.action == "prepare":
        prepare(root, root / "build/grid_backtest")
    else:
        execute(root)


if __name__ == "__main__":
    main()
