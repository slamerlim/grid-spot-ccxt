"""Five single-change experiments around the verified hourly top-10 LIMIT control."""

from __future__ import annotations

import argparse
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.global_tp_release_report import fmt, verify_frames
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _verified_results
from scripts.results_accounting import verified
from scripts.run_accounting_study import _interrupted_plan
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS, read_binary, save_binary
from scripts.run_top_cadence import extract
from scripts.top_cadence_report import atomic_text, audit_group

PARENT = Path("/opt/grid-runs/top-cadence-20261206-7i1ek251")
PARENT_SHA = "d3aeb60bd8977bc45bfd70c51d740cd16d75462caac32a73301a019589cff428"
CONTROL = "s10-t16-e10-g04+ps-k10-protected-fixed"
Row = dict[str, Any]


def configurations(control: Row) -> list[Row]:
    risk = control["portfolio_selection_v1"]
    require(
        control["id"] == CONTROL
        and risk == dict(top_k=10, score="protected", weight="fixed")
        and [
            Fraction(control[k])
            for k in ("step_pct", "tp_pct", "exchange_tp_pct", "global_tp_pct", "grid_depth_pct")
        ]
        == [5, 8, 5, 2, 60],
        "wrong parent control",
    )
    return [
        control,
        *(
            dict(
                control,
                id=CONTROL.replace("-k10-", f"-k{k}-"),
                portfolio_selection_v1=dict(risk, top_k=k),
            )
            for k in (8, 12)
        ),
        dict(
            control,
            id=CONTROL + "-confirm2",
            portfolio_selection_v1=dict(risk, first_buy_confirm_reviews=2),
        ),
        *(
            dict(control, id=CONTROL.replace("-t16-", f"-t{2 * tp:02d}-"), tp_pct=str(tp))
            for tp in (7, 9)
        ),
    ]


def prepare(root: Path) -> None:
    parent = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    old = run.read_json(verified(PARENT / "study.json", parent["study_sha256"]))
    require(
        parent["status"] == "VERIFIED" and parent["leader"] == CONTROL + "/30-60",
        "parent comparison is not the selected verified control",
    )
    panel = read_binary(PARENT / "comparison.bin", parent["result_sha256"])
    reference = panel["paths"][CONTROL + "/30-60"]
    configs = configurations(next(row for row in old["risk_configs"] if row["id"] == CONTROL))
    template = run.read_json(verified(Path(old["template_path"]), old["template_sha256"]))
    require(
        len(template["sources"]) == 5212 and len({s["venue"] for s in template["sources"]}) == 7,
        "wrong source roster",
    )
    plans = {}
    for window in WINDOWS:
        for order in ORDERS:
            name = f"{window}/{order}"
            stage = "b30-r60/" + name
            receipt = run.read_json(
                verified(PARENT / "runs" / stage / "verified.json", parent["groups"][stage])
            )
            ex = receipt["execution"]
            path = verified(Path(ex["command"][-1]), ex["plan_sha256"])
            plan = run.read_json(path)
            require(
                receipt["records"] == EXPECTED[window]
                and plan["sources"] == template["sources"]
                and configs[0] in plan["configurations"]
                and plan["selection_review_minutes"] == 60
                and plan["release_closed_pairs_on_global_tp_v1"] is True
                and plan["execution_model"] == "limit_orders_v1"
                and (plan["start_ms"], plan["end_ms"]) == WINDOWS[window]
                and plan["intraminute_order_v1"] == order.upper()
                and plan["runtime_limits"] == old["limits"]
                and not plan["resume"],
                "unexpected parent replay settings",
            )
            plans[name] = dict(path=str(path), sha256=ex["plan_sha256"])
    require(set(plans) == set(reference), "incomplete archived controls")
    control_plan = run.read_json(Path(plans["annual/ohlc"]["path"]))
    for part in control_plan["selection_features"]["parts"]:
        verified(Path(part["path"]), part["sha256"])
    native = {
        str(f.relative_to(root / "native")): run.sha256(f)
        for f in sorted((root / "native").rglob("*"))
        if f.is_file()
    }
    require(
        native.keys() == old["native"].keys()
        and {k for k in native if native[k] != old["native"][k]}
        == {"sweep.cpp", "portfolio_selection.inc"},
        "unexpected native build changes",
    )
    deps = dict(old["accounting"])
    for fn, sha in (
        (extract, old["runner_sha256"]),
        (audit_group, parent["analysis_sha256"]),
        (verify_frames, parent["financial_verifier_sha256"]),
    ):
        deps[str(Path(fn.__code__.co_filename).resolve())] = sha
    for helper in (save_binary, _interrupted_plan):
        f = Path(helper.__code__.co_filename).resolve()
        deps.setdefault(str(f), run.sha256(f))
    for filename, sha in deps.items():
        verified(Path(filename), sha)
    save_binary(root / "controls.bin", reference)
    binary = root / "build/grid_backtest"
    study = dict(
        schema="grid-top10-refinement-v1",
        parent_sha256=PARENT_SHA,
        parent_result_sha256=parent["result_sha256"],
        control=CONTROL,
        controls_sha256=run.sha256(root / "controls.bin"),
        configs=configs,
        windows=old["windows"],
        orders=list(ORDERS),
        records=EXPECTED,
        template_path=old["template_path"],
        template_sha256=old["template_sha256"],
        plans=plans,
        binary=str(binary),
        binary_sha256=run.sha256(binary),
        runner_sha256=run.sha256(Path(__file__)),
        dependencies=deps,
        native=native,
        limits=old["limits"],
        paths=24,
        ranking="minimum of four signed net RP/month over path peak spent; control wins ties",
    )
    if (root / "study.json").exists():
        require(run.read_json(root / "study.json") == study, "immutable manifest differs")
    else:
        run.write_json(root / "study.json", study)


def rank(paths: Row) -> tuple[list[str], Row]:
    rates: Row = {}
    for cid, rows in paths.items():
        require(set(rows) == {f"{w}/{o}" for w in WINDOWS for o in ORDERS}, "unpaired result")
        values = [Fraction(rows[f"{w}/{o}"]["pct"]) for w in WINDOWS for o in ORDERS]
        rates[cid] = dict(worst=str(min(values)), target=min(values) >= 10)
    order = sorted(rates, key=lambda cid: (-Fraction(rates[cid]["worst"]), cid != CONTROL, cid))
    return order, rates


def report(paths: Row, ranking: list[str], stats: Row) -> str:
    lines = [
        "# Проверка топ-8, топ-12, подтверждения входа и индивидуального TP",
        "",
        "5 212 пар семи бирж, 30-минутные данные, часовой пересмотр. Каждый период "
        "стартует с пустого портфеля. Год охватывает ноябрь 2025 — октябрь 2026, "
        "два года — ноябрь 2024 — октябрь 2026. Процент равен чистому RP всех закрытий "
        "после обеих комиссий, делённому на число месяцев и одновременный пик spent за период.",
        "",
        "| Вариант | Год OHLC | Год OLHC | Два года OHLC | Два года OLHC | Минимум |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for cid in ranking:
        values = [fmt(paths[cid][f"{w}/{o}"]["pct"]) + "%" for w in WINDOWS for o in ORDERS]
        lines.append(f"| `{cid}` | " + " | ".join(values + [fmt(stats[cid]["worst"]) + "%"]) + " |")
    lines.extend(
        [
            "",
            "Порог 10% на всех четырёх траекториях достигнут у "
            f"{sum(s['target'] for s in stats.values())} "
            f"из {len(ranking)} вариантов. Лидер по минимуму — `{ranking[0]}`.",
            "",
            "## Закрытая прибыль и использованные средства",
            "",
            "| Вариант | Период и порядок | Средний месячный RP, USDT | Пик spent, USDT | "
            "Закрытия | Месяцы с положительным RP | Доля стоимости позиций вне топа "
            "с учётом времени |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
    )
    for cid in ranking:
        for name, v in paths[cid].items():
            share = v["risk"]["outside_pct"]
            lines.append(
                f"| `{cid}` | {name} | {fmt(v['mean_rp'])} | {fmt(v['peak_spent'])} | "
                f"{v['sells']} | {v['positive_rp_months']}/{len(v['monthly'])} | "
                f"{fmt(share) + '%' if share is not None else '—'} |"
            )
    lines.extend(
        [
            "",
            "Точные месячные значения, суммы, хеши сделок и отпечатки пар сохранены "
            "в comparison.bin. Два периода перекрываются.",
            "",
        ]
    )
    return "\n".join(lines)


def execute(root: Path) -> None:
    study = run.read_json(root / "study.json")
    digest = run.sha256(root / "study.json")
    verified(Path(__file__), study["runner_sha256"])
    verified(PARENT / "publication.json", PARENT_SHA)
    binary = verified(Path(study["binary"]), study["binary_sha256"])
    template = run.read_json(verified(Path(study["template_path"]), study["template_sha256"]))
    for name, h in study["dependencies"].items():
        verified(Path(name), h)
    for name, h in study["native"].items():
        verified(root / "native" / name, h)
    reference = read_binary(root / "controls.bin", study["controls_sha256"])
    configs = study["configs"]
    require(configs == configurations(configs[0]), "refinement roster changed")
    paths: Row = {c["id"]: {} for c in configs}
    receipts: Row = {}
    run.LIMITS = study["limits"]
    run._ACTIVE_JOB_ROOT = root
    active = root / "active.json"
    with run.HeavyJobLock():
        for window in WINDOWS:
            for order in ORDERS:
                name = f"{window}/{order}"
                stage = root / "runs" / name
                stage.mkdir(parents=True, exist_ok=True)
                original = study["plans"][name]
                original_plan = run.read_json(verified(Path(original["path"]), original["sha256"]))
                features = original_plan["selection_features"]
                receipt = stage / "verified.json"
                if not receipt.exists():
                    work = Path(tempfile.mkdtemp(prefix=".000000-", dir=stage))
                    requested = dict(
                        original_plan, configurations=configs, output_dir=str(work / "engine")
                    )
                    identity = dict(study=digest, scenario=name, first=0, end=len(configs))
                    prior = run.read_json(active) if active.is_file() else {}
                    plan, resumed = _interrupted_plan(prior, identity, requested, binary, work)
                    run.write_json(
                        active,
                        dict(
                            **identity,
                            identity=identity,
                            workdir=str(work),
                            checkpoint_workdir=str(resumed) if resumed else None,
                        ),
                    )
                    run.write_json(
                        root / "progress.json",
                        dict(
                            status="RUNNING",
                            total=24,
                            verified=len(receipts) * len(configs),
                            scenario=name,
                            records=EXPECTED[window],
                            progress=str(work / "progress.json"),
                        ),
                    )
                    ex = run.engine_run(
                        binary, plan, work, work / "progress.json", checkpoint_grace_seconds=None
                    )
                    summary = run.read_json(
                        verified(work / "engine/summary.json", ex["summary_sha256"])
                    )
                    frames = _verified_results(
                        dict(summary, statistics_calendar_scope="venue_own_observed_span_v1"),
                        configs,
                        template["sources"],
                        full_history=False,
                        expected_records=EXPECTED[window],
                        binary_sha256=study["binary_sha256"],
                        statistics_required=True,
                        result_dir=work / "engine",
                    )
                    rows = {
                        c["id"]: extract(f, c, window)
                        for f, c in zip(frames, configs, strict=True)
                        if f["id"] == c["id"]
                    }
                    require(rows.keys() == paths.keys(), "missing or reordered native frame")
                    save_binary(stage / "results.bin", rows)
                    rc = dict(
                        study_sha256=digest,
                        scenario=name,
                        records=EXPECTED[window],
                        cases=len(rows),
                        execution=ex,
                        results_sha256=run.sha256(stage / "results.bin"),
                    )
                else:
                    rc = run.read_json(receipt)
                require(
                    rc["study_sha256"] == digest and rc["scenario"] == name, "incompatible group"
                )
                audited = audit_group(stage, rc, study, configs, features, 30, 60, window, order)
                require(audited[CONTROL] == reference[name], "archived control differs: " + name)
                if not receipt.exists():
                    run.write_json(receipt, rc)
                receipts[name] = run.sha256(receipt)
                for cid, v in audited.items():
                    paths[cid][name] = v
        ranking, stats = rank(paths)
        require(len(receipts) == 4 and len(ranking) == 6, "incomplete research panel")
        save_binary(root / "comparison.bin", dict(paths=paths, order=ranking, metrics=stats))
        atomic_text(root / "RESULTS.md", report(paths, ranking, stats))
        pub = dict(
            status="VERIFIED",
            study_sha256=digest,
            parent_sha256=PARENT_SHA,
            paths=24,
            new_paths=20,
            controls=4,
            leader=ranking[0],
            targets=sum(s["target"] for s in stats.values()),
            groups=receipts,
            comparison_sha256=run.sha256(root / "comparison.bin"),
            report_sha256=run.sha256(root / "RESULTS.md"),
        )
        dest = root / "publication.json"
        if dest.exists():
            require(run.read_json(dest) == pub, "publication changed")
        else:
            run.write_json(dest, pub)
        run.write_json(
            root / "progress.json",
            dict(status="VERIFIED", total=24, verified=24, publication_sha256=run.sha256(dest)),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    (prepare if args.action == "prepare" else execute)(args.root.resolve())
