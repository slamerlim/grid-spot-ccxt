"""Independently verify, compare and publish the two rules on the matched panel."""

from __future__ import annotations

import argparse
import os
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.run_global_tp_release import (
    EXPECTED,
    ORDERS,
    TARGETED,
    WINDOWS,
    read_binary,
    read_control,
    save_binary,
)

Row = dict[str, Any]


def classify(before: list[Fraction], after: list[Fraction]) -> str:
    require(len(before) == len(after) == 4, "expected both orders and windows")
    deltas = [min(after[i : i + 2]) - min(before[i : i + 2]) for i in (0, 2)]
    if min(deltas) < 0:
        return "снижение"
    return "улучшение" if max(deltas) > 0 else "без изменения"


def verify_frames(stage: Path, receipt: Row, study: Row, window: str, order: str) -> Row:
    results: Row = read_binary(stage / "results.bin", receipt["results_sha256"])
    e = receipt["execution"]
    work = Path(e["result_dir"])
    require(
        work.is_relative_to(stage)
        and e["exit_code"] == 0
        and not e["cancelled"]
        and e["binary_sha256"] == study["binary_sha256"],
        "unexpected engine or output",
    )
    plan = run.read_json(verified(Path(e["command"][-1]), e["plan_sha256"]))
    features = study["features"][window]
    require(
        plan["configurations"] == study["configs"]
        and plan["release_closed_pairs_on_global_tp_v1"] is True
        and plan["selection_features"] == features
        and plan["intraminute_order_v1"] == order.upper()
        and [plan["start_ms"], plan["end_ms"]] == study["windows"][window],
        "engine received different conditions",
    )
    template = run.read_json(verified(Path(study["template_path"]), study["template_sha256"]))
    require(
        plan["sources"] == template["sources"] and plan["runtime_limits"] == study["limits"],
        "roster, rules or limits differ",
    )
    summary = run.read_json(verified(work / "summary.json", receipt["summary_sha256"]))
    require(
        receipt["records"] == summary["processed_records"] == EXPECTED[window]
        and summary["source_count"] == 5212
        and summary["audit"]["source_sha256_verified"] is True
        and summary["build_sha256"] == study["binary_sha256"]
        and not summary.get("duration_stopped"),
        "incomplete replay",
    )
    seen = set()
    for fr in engine_results(work, summary):
        cid = fr["id"]
        require(cid not in seen and cid in results, "missing or duplicate exact frame")
        seen.add(cid)
        value = results[cid]
        months = fr["performance"]["total"]["monthly"]
        net_months = [
            Fraction(m["net_profit_closed"]) - Fraction(m["net_loss_closed"]) for m in months
        ]
        n = len(months)
        net, peak = sum(net_months, Fraction()), Fraction(fr["total"]["peak_spent"])
        closed = (
            Fraction(fr["total"]["realized_gross"])
            - Fraction(fr["total"]["fees"])
            + Fraction(fr["total"]["spent"]) / 500
        )
        venue_net = sum(
            (
                Fraction(v["overall"]["net_profit_closed"])
                - Fraction(v["overall"]["net_loss_closed"])
                for v in fr["performance"]["venues"]
            ),
            Fraction(),
        )
        require(
            net == closed == venue_net == Fraction(value["rp"])
            and n == (12 if window == "annual" else 24)
            and Fraction(value["pct"]) == 100 * net / n / peak
            and Fraction(value["mean_rp"]) == net / n
            and Fraction(value["peak_spent"])
            == peak
            == max(Fraction(m["peak_spent"]) for m in months),
            "RP or simultaneous peak differs",
        )
        require(
            [Fraction(m[1]) for m in value["monthly"]] == net_months
            and [m[3] for m in value["monthly"]] == [m["sell_count"] for m in months]
            and value["months_with_sells"] == sum(m["sell_count"] > 0 for m in months),
            "monthly closing data differs",
        )
        cycle = fr["aggregate_cycles"]
        original = cycle["global"]["pending_original_positions"]
        require(
            original == sum(v["pending_original_positions"] for v in cycle["venues"])
            and all(
                0 <= v["pending_original_positions"] <= v["open_positions"] for v in cycle["venues"]
            )
            and cycle["global"]["exiting"] == (original > 0)
            and original == value["original_pending"]
            and fr["trade_hash"] == value["trade_hash"]
            and fr["pair_fingerprint"] == value["pairs"],
            "ownership or trade digest differs",
        )
    require(
        seen == {c["id"] for c in study["configs"]} == set(results),
        "incomplete configuration panel",
    )
    return results


def fmt(value: str | Fraction) -> str:
    return f"{float(Fraction(value)):,.2f}".replace(",", " ").replace(".", ",")


def format_orders(values: list[str], offset: int) -> str:
    return " / ".join(fmt(v) for v in values[offset : offset + 2])


def publish(root: Path) -> None:
    study = run.read_json(root / "study.json")
    study_digest = run.sha256(root / "study.json")
    require(run.read_json(root / "progress.json")["verified"] == 32, "full panel unfinished")
    parent = run.read_json(
        verified(TARGETED / "publication.json", study["parent_publications"][str(TARGETED)])
    )
    parent_study = run.read_json(verified(TARGETED / "study.json", parent["study_sha256"]))
    for name, digest in parent_study["python_dependencies"].items():
        verified(Path(name), digest)
    for feature in study["features"].values():
        verified(Path(feature["path"]), feature["sha256"])
    before = read_binary(root / "controls.bin", study["controls_sha256"])
    require(
        set(study["references"]) == set(before) and len(before) == 32, "incomplete control panel"
    )
    for k, ref in study["references"].items():
        w, _, cid = k.split("/")
        require(
            read_control(ref, cid, w) == before[k], "archived evidence differs from frozen control"
        )
    after, receipts = {}, {}
    wall_seconds = 0.0
    peak_rss = 0
    for w in WINDOWS:
        for o in ORDERS:
            stage = root / w / o
            receipt = run.read_json(stage / "verified.json")
            require(
                receipt["study_sha256"] == study_digest and receipt["scenario"] == f"{w}/{o}",
                "wrong group receipt",
            )
            verified_rows = verify_frames(stage, receipt, study, w, o)
            wall_seconds += receipt["execution"]["wall_seconds"]
            peak_rss = max(peak_rss, receipt["execution"]["observed_peak_rss_bytes"])
            after.update({f"{w}/{o}/{cid}": v for cid, v in verified_rows.items()})
            receipts[f"{w}/{o}"] = run.sha256(stage / "verified.json")
    require(before.keys() == after.keys(), "unpaired output")
    no_signal = [
        k for k, v in after.items() if not v["global_completions"] and not v["exit_pending"]
    ]
    for k in no_signal:
        require(
            all(after[k][field] == value for field, value in before[k].items()),
            "archived trajectory differs before any global trigger",
        )
    scores: dict[str, Row] = {}
    for cfg in study["configs"]:
        cid = cfg["id"]
        keys = [f"{w}/{o}/{cid}" for w in WINDOWS for o in ORDERS]
        old = [Fraction(before[k]["pct"]) for k in keys]
        new = [Fraction(after[k]["pct"]) for k in keys]
        scores[cid] = dict(
            decision=classify(old, new),
            target=min(new) >= 10,
            worst=str(min(new)),
            before=[str(x) for x in old],
            after=[str(x) for x in new],
            annual_delta=str(min(new[:2]) - min(old[:2])),
            two_year_delta=str(min(new[2:]) - min(old[2:])),
        )
    by_floor = sorted(scores, key=lambda cid: (-Fraction(scores[cid]["worst"]), cid))
    chosen = [cid for cid in by_floor if scores[cid]["decision"] == "улучшение"]
    target = [cid for cid in by_floor if scores[cid]["target"]]
    rows = [
        "# Освобождение пар при глобальном TP",
        "",
        "5 212 спотовых пар семи бирж. Закрывшаяся пара может торговать, пока остальные "
        "первоначальные LIMIT SELL ждут исполнения. Биржа возобновляет свой TP после "
        "закрытия своих первоначальных позиций.",
        "",
        "Ноябрь 2025 — октябрь 2026 и ноябрь 2024 — октябрь 2026 UTC. Каждый прогон "
        "начинается с пустого портфеля. В двухлетнем варианте позиции переходят через "
        "ноябрь 2025. Чистый результат всех закрытий после обеих комиссий делится на 12 "
        "или 24 месяца и на максимальный одновременный spent за тот же период.",
        "",
        f"Цель 10% во всех четырёх расчётах достигнута у {len(target)} из 8 сочетаний. "
        f"Критерий улучшения прошли {len(chosen)}. Худший порядок цен должен улучшиться "
        "хотя бы на одном периоде и сохраниться или улучшиться на другом.",
        "",
        "В каждой паре чисел первым идёт O→H→L→C, вторым O→L→H→C. "
        "Рейтинг рассчитан до округления для показа.",
        "",
        "| База | Риск | Год, контроль, % | Год, новое, % | "
        "Два года, контроль, % | Два года, новое, % | Оценка |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for cid in by_floor:
        score = scores[cid]
        base, _, model = cid.partition("+")

        rates = [format_orders(score[f], i) for i in (0, 2) for f in ("before", "after")]
        rows.append(" | ".join([f"| `{base}`", model or "выкл.", *rates, score["decision"] + " |"]))
    for w, title in (("annual", "Год"), ("continuous", "Два года")):
        rows.extend(
            [
                "",
                f"## {title}. Закрытая прибыль и вложения",
                "",
                "В каждой ячейке показаны контроль → новое правило. Суммы — в USDT.",
                "",
                "| База и риск | Порядок | Средний месячный RP | Пик spent | "
                "Месяцы с закрытиями | Открытые позиции в конце |",
                "|---|---|---:|---:|---:|---:|",
            ]
        )
        for cid in by_floor:
            for o in ORDERS:
                k = f"{w}/{o}/{cid}"
                a, b = before[k], after[k]
                rows.append(
                    f"| `{cid}` | {o.upper()} | {fmt(a['mean_rp'])} → {fmt(b['mean_rp'])} | "
                    f"{fmt(a['peak_spent'])} → {fmt(b['peak_spent'])} | "
                    f"{a['months_with_sells']} → {b['months_with_sells']} | "
                    f"{a['open_positions']} → {b['open_positions']} |"
                )
    rows.extend(
        [
            "",
            "## Воспроизводимость",
            "",
            f"Проверены {len(after)} новые траектории и {len(before)} архивные. Для каждого "
            f"порядка год содержит {EXPECTED['annual']:,} записей, два года — "
            f"{EXPECTED['continuous']:,}. Сумма месячных чистых закрытий совпала с отдельным "
            "расчётом по валовому результату закрытий, комиссиям и себестоимости остатка.",
            f"Траекторий без глобального сигнала — {len(no_signal)}. Для каждой совпали хеши "
            "сделок и пар, число BUY и SELL, месячные закрытия, RP и spent.",
            "",
            "Точные доли, помесячные суммы, пиковый spent, число сделок и хеши доступны "
            "в comparison.bin. Состав, правила, контрольные данные и сборка указаны в study.json.",
        ]
    )
    report = root / "RESULTS.md"
    body = ("\n".join(rows) + "\n").encode()
    if report.exists():
        require(report.read_bytes() == body, "previous report differs")
    else:
        temp = root / ".RESULTS.md.tmp"
        with temp.open("wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, report)
    archive = root / "comparison.bin"
    save_binary(archive, dict(controls=before, release=after, scores=scores))
    publication = dict(
        schema="grid-global-pair-release-publication-v1",
        status="VERIFIED",
        study_sha256=study_digest,
        analysis_sha256=run.sha256(Path(__file__)),
        accounting_dependencies=parent_study["python_dependencies"],
        groups=receipts,
        controls=32,
        new=32,
        identical_without_global_signal=len(no_signal),
        engine_wall_seconds=wall_seconds,
        max_observed_rss_bytes=peak_rss,
        report_sha256=run.sha256(report),
        comparison_sha256=run.sha256(archive),
        leader=by_floor[0],
        improved=chosen,
        target=target,
    )
    path = root / "publication.json"
    provenance = root / "build-provenance.json"
    if provenance.exists():
        build = run.read_json(provenance)
        require(
            build["binary_sha256"] == study["binary_sha256"]
            and build["study_sha256"] == study_digest,
            "wrong experiment build",
        )
        publication["build_provenance_sha256"] = run.sha256(provenance)
    if path.is_file():
        require(publication == run.read_json(path), "prior publication differs")
    else:
        run.write_json(path, publication)
    run.write_json(
        root / "progress.json",
        dict(status="VERIFIED", verified=32, total=32, publication_sha256=run.sha256(path)),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    publish(parser.parse_args().root.resolve())
