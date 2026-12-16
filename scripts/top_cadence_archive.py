"""Inventory retained GRID studies and reconcile directly comparable wide-universe RP."""

from __future__ import annotations

import argparse
import csv
import os
import re
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from statistics import median
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as run
from scripts.global_tp_release_report import fmt
from scripts.research_accounting_output import require
from scripts.results_accounting import _blocks, verified
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_global_tp_release import (
    ANNUAL,
    ORDERS,
    PARENTS,
    RUNS,
    TARGETED,
    TWO,
    read_binary,
    save_binary,
)
from scripts.run_top_cadence import PARENT, PARENT_HASH, TOPS
from scripts.top_cadence_report import atomic_text

Row = dict[str, Any]


def compact_path(row: Row, n: int) -> Row:
    raw, peak = (
        F(row["rp"]),
        F(next(row[k] for k in ("spent_max", "annual_peak_spent", "peak_spent") if k in row)),
    )
    require(peak >= 0 and (peak > 0 or raw == 0), "invalid legacy denominator")
    return dict(
        rp=str(raw),
        peak=str(peak),
        pct=str(100 * raw / n / peak) if peak else None,
        trade_hash=row["trade_hash"],
    )


def wide_results() -> tuple[Row, Row]:
    pubs = {p: run.read_json(verified(p / "publication.json", h)) for p, h in PARENTS.items()}
    study = run.read_json(verified(TWO / "study.json", pubs[TWO]["study_sha256"]))
    selection = run.read_json(verified(TWO / "inputs/selection.json", study["selection_sha256"]))
    panel: Row = {}
    inputs: Row = {}

    def add(cohort: str, window: str, cid: str, o: str, v: Row, origin: Path) -> None:
        key = "/".join((cohort, window, cid))
        item = panel.setdefault(key, dict(paths={}, publications=[]))
        value = compact_path(v, 12 if window == "annual" else 24)
        require(item["paths"].setdefault(o, value) == value, "repeated result differs: " + key)
        if str(origin) not in item["publications"]:
            item["publications"].append(str(origin))

    def from_ref(item: Row) -> tuple[Path, Row]:
        file = verified(Path(item["path"]), item["sha256"])
        inputs[str(file)] = item["sha256"]
        return file, run.read_json(file)

    proof, desc = from_ref(selection["annual_base_proof"])
    rows = read_binary(proof.parent / "rates.bin", desc["rates_sha256"])
    for cid, p in rows.items():
        for o in ORDERS:
            add("standard", "annual", cid, o, p[o], proof)
    extra, desc = from_ref(selection["annual_tp_publication"])
    es = run.read_json(verified(extra.parent / "study.json", desc["study_sha256"]))
    h = desc["comparison_sha256"]
    additions = read_binary(Path(es["public"]) / f"comparison-{h}.bin", h)
    require(set(additions) & set(rows) == set(es["reused"]), "duplicate base mismatch")
    for cid, p in additions.items():
        for o in ORDERS:
            add("standard", "annual", cid, o, p[o], extra)
    require(len(panel) == selection["candidate_count"] == 1408, "incomplete annual bases")
    for arm in ("risk", "profile", "profile_risk"):
        pub = pubs[ANNUAL]
        verified(ANNUAL / (arm + "-comparison.md"), pub["reports"][arm])
        expected = {}
        binfile = ANNUAL / (arm + "-comparison.bin")
        packed = msgpack.unpackb(binfile.read_bytes(), raw=False)
        inputs[str(binfile)] = run.sha256(binfile)
        for p in packed["rows"]:
            expected[p["id"]] = p["result"]
        if arm == "profile":
            expected["rp-ad1cc008c1d34dc963b0"] = packed["control"]
        src = run.read_json(verified(ANNUAL / "study.json", pub["study_sha256"]))
        roster = msgpack.unpackb(
            verified(
                ANNUAL / "inputs" / (arm + ".bin"), src["arms"][arm]["roster_sha256"]
            ).read_bytes(),
            raw=False,
        )
        require(set(expected) == {c["id"] for c in roster}, "archived arm roster missing")
        for o in ORDERS:
            cursor = 0
            for part in pub["shards"][f"{arm}/annual/{o}"]:
                fd = ANNUAL / part["directory"]
                verified(fd / "details.bin", part["data_sha256"])
                verified(fd / "details.sqlite", part["index_sha256"])
                with closing(DetailCatalog(fd)) as cat:
                    require(
                        cat.metadata("complete") is True and part["first"] == cursor,
                        "unverified shard",
                    )
                    for page in _blocks(cat, "table", "total", part["first"], part["end"]):
                        for cells in page["rows"]:
                            v = dict(zip(page["fields"], cells, strict=True))
                            cid = v["config_id"]
                            require(
                                cid == roster[cursor]["id"]
                                and compact_path(v, 12) == compact_path(expected[cid][o], 12),
                                "archived ranking differs from source",
                            )
                            add(
                                "standard" if arm == "risk" else "rp-profile",
                                "annual",
                                cid,
                                o,
                                v,
                                ANNUAL / "publication.json",
                            )
                            cursor += 1
                    require(cursor == part["end"], "short shard")
            require(cursor == len(roster), "incomplete source tables")
    two = read_binary(TWO / "comparison.bin", pubs[TWO]["comparison_sha256"])
    require(two["months"] == 24 and len(two["rows"]) == 3700, "two-year coverage")
    for p in two["rows"]:
        for o in ORDERS:
            add("standard", "continuous", p["id"], o, p["paths"][o], TWO / "publication.json")
    targeted = read_binary(TARGETED / "comparison.bin", pubs[TARGETED]["comparison_sha256"])
    for key, p in targeted["paths"].items():
        w, o, cid = key.split("/")
        add(
            "standard",
            w,
            cid,
            o,
            dict(p["full"], trade_hash=p["trade_hash"]),
            TARGETED / "publication.json",
        )
    p = run.read_json(verified(PARENT / "publication.json", PARENT_HASH))
    release = read_binary(PARENT / "comparison.bin", p["comparison_sha256"])
    for family, cohort in (("controls", "standard"), ("release", "release")):
        for key, row in release[family].items():
            w, o, cid = key.split("/")
            add(cohort, w, cid, o, row, PARENT / "publication.json")
    for item in panel.values():
        require(set(item["paths"]) == set(ORDERS), "missing price ordering")
    return panel, inputs


def labels(raw: Any) -> list[str]:
    if not isinstance(raw, dict):
        return []
    return list(raw)


def inventory(root: Path) -> tuple[list[Row], Row]:
    legacy = run.read_json(
        RUNS / "grid-tp-only-forward-two-20261127/complete-comparison-inventory.json"
    )
    all_docs = []
    for at, dirs, files in os.walk(RUNS, followlinks=False):
        d = Path(at)
        dirs[:] = [n for n in dirs if not (d / n).is_symlink() and d / n != root]
        main_names = {"publication.json", "final-publication.json", "annual-publication.json"}
        for name in files:
            if name in main_names or (d.parent == RUNS and name == "receipt.json"):
                all_docs.append(d / name)
    all_docs.extend(
        [
            RUNS / "grid-tp-only-forward-two-20261127/complete-comparison-inventory.json",
            RUNS / "s08-annual-factor-check-20261203.lq8u6AeB/verification.json",
            RUNS / "grid-risk-36-net-fees-20261201-HHMDp7Cu/annual-net-rp-over-peak/receipt.json",
        ]
    )
    catalog = []
    by_hash: dict[str, str] = {}
    for file in sorted(set(all_docs)):
        d = file.parent
        j = run.read_json(file)
        study = {}
        if (d / "study.json").exists() and isinstance(j.get("study_sha256"), str):
            study = run.read_json(verified(d / "study.json", j["study_sha256"]))
        aux = {}
        summary = d / "summary.json"
        if summary.is_file() and summary.stat().st_size < 10 * 1024**2:
            aux = run.read_json(summary)

        def field(*names: str, sources: tuple[Row, ...] = (j, study, aux)) -> Any:
            return next((s[n] for s in sources for n in names if n in s and s[n] is not None), None)

        fixtures = any("fixture" in x for x in d.parts)
        keys = [*labels(j.get("runs")), *labels(j.get("scenarios")), *labels(j.get("shards"))]
        count = field("source_count", "eligible_markets", "verified_sources")
        if type(count) is not int:
            count = None
        if count is None and isinstance(field("roster"), list):
            count = len(field("roster"))
        if count is None and d in (ANNUAL, TWO, TARGETED, PARENT):
            count = 5212
        benchmark = d.name in legacy["monthly_artifacts"]
        window = field("window_utc_ms", "window_ms", "window", "windows", "period", "report_window")
        if not window and benchmark:
            window = {"fresh": [1761955200000, 1793491200000]}
        tags = [
            tag
            for tag in ("fresh", "carry", "history", "overall", "annual", "continuous")
            if any(tag in s.lower() for s in keys)
        ]
        if d in (ANNUAL, TWO, TARGETED, PARENT):
            start = "пустой старт каждого периода, в непрерывном — перенос"
        elif "fresh" in tags or "carry" in tags:
            start = ", ".join(t for t in tags if t in ("fresh", "carry"))
        else:
            start = field("initial_state", "empty_start")
        cfg = field(
            "expected_configurations",
            "configuration_count",
            "new_configuration_count",
            "configurations",
            "case_count",
            "cases",
            "all_cases",
        )
        if isinstance(cfg, list):
            cfg = len(cfg)
        orders = field("orders") or [o for o in ORDERS if any(o in v.lower() for v in keys)]
        exe = field("execution_model")
        if d in (ANNUAL, TWO, TARGETED, PARENT):
            exe = "limit_orders_v1"
        if (
            not exe
            and isinstance(field("matrix_template_sha256"), str)
            and (d / "matrix-template.json").is_file()
        ):
            exe = run.read_json(
                verified(d / "matrix-template.json", field("matrix_template_sha256"))
            ).get("execution_model")
        fis: list[Row] = []
        hashes: Row = {}
        for attr in ("output_sha256", "artifact_sha256", "files_sha256", "files", "sha256"):
            dic = j.get(attr)
            if isinstance(dic, dict):
                hashes.update(
                    {str(k): v for k, v in dic.items() if isinstance(v, str) and len(v) == 64}
                )
        for p in sorted(d.glob("*.csv")):
            if p.stat().st_size and p.stat().st_size < 128 * 1024**2:
                with p.open(newline="") as stream:
                    cols = next(csv.reader(stream), [])
                fis.append(
                    dict(
                        file=p.name,
                        fields=cols,
                        sha256=run.sha256(p),
                        published=hashes.get(str(p), hashes.get(p.name)) == run.sha256(p),
                    )
                )
        present = [
            n
            for n in (
                "comparison.bin",
                "results.bin",
                "details.bin",
                "rates.bin",
                "catalog-overall.bin",
            )
            if (d / n).is_file()
        ]
        shard_paths = [
            d / t["directory"] / "details.bin"
            for runs in (j.get("scenarios"), j.get("shards"))
            if isinstance(runs, dict)
            for sh in runs.values()
            if isinstance(sh, list)
            for t in sh
            if isinstance(t, dict) and "directory" in t
        ]
        rr = field(
            "roster_sha256",
            "source_selection_sha256",
            "source_manifest_sha256",
            "template_sha256",
            "matrix_template_sha256",
            "selection_sha256",
        )
        columns = {c.lower() for f in fis for c in f["fields"]}
        has_rp = any(c == "rp" or c.startswith("rp_") or c.endswith("_rp") for c in columns)
        if fixtures:
            avail = "тестовая фикстура"
        elif (
            d in (ANNUAL, TWO, TARGETED, PARENT)
            or file.name == "verification.json"
            or d.name == "s08-annual-neighbourhood-20261203"
        ):
            avail = "RP двух порядков сверен"
        elif d.name.startswith("annual-matrix-") and count == 5212:
            avail = "в годовом сравнении 1 408 баз"
        elif benchmark:
            avail = "сохранились итоги PnL" if fis else "опубликованы итоги PnL"
        elif has_rp:
            avail = "поля RP в архивной таблице"
        elif field("formula") or any("rp" in k.lower() for k in (*aux.keys(), *j.keys())):
            avail = "архивная сводка RP"
        elif present or any(p.is_file() for p in shard_paths):
            avail = "сохранились бинарные результаты"
        else:
            avail = "только сводка или диагностика"
        h = run.sha256(file)
        desc = dict(
            path=str(file),
            sha256=h,
            status=field("status", "verified"),
            schema=j.get("schema"),
            same_publication_as=by_hash.get(h),
            pairs=count,
            roster=rr,
            venues=field("venues", "pairs_by_venue", "coverage"),
            window=window,
            start=start,
            execution=exe,
            orders=orders,
            run_labels=tags,
            configurations=cfg,
            formula=field("formula", "evaluation"),
            available=avail,
            csv_sources=fis,
            retained_binary=present,
            required_shards=len(shard_paths),
            retained_shards=sum(p.is_file() for p in shard_paths),
        )
        by_hash.setdefault(h, str(file))
        catalog.append(desc)
    represented = {Path(s["path"]).relative_to(RUNS).parts[0] for s in catalog}
    other = {
        p.name: sorted(
            f.name
            for f in p.iterdir()
            if f.is_file() and f.suffix in (".md", ".json", ".html", ".csv")
        )
        for p in sorted(RUNS.iterdir())
        if p.is_dir() and not p.is_symlink() and p != root and p.name not in represented
    }
    return catalog, other


def window_name(raw: Any) -> str:
    if (
        isinstance(raw, list)
        and len(raw) == 2
        and all(type(n) is int and 946684800000 < n < 4102444800000 for n in raw)
    ):
        return "…".join(datetime.fromtimestamp(n // 1000, UTC).strftime("%Y-%m-%d") for n in raw)
    if isinstance(raw, dict):
        return ", ".join(f"{k} {window_name(v)}" for k, v in raw.items())[:135]
    return str(raw)[:100] if raw else "—"


def matched_top_sizes(panel: Row) -> Row:
    sets: dict[tuple[str, str, str, str, str], dict[int, F]] = defaultdict(dict)
    for key, record in panel.items():
        rules, window, cid = key.split("/")
        model = re.fullmatch(r"(.+)\+ps-k(\d+)-(protected|sigma)-(fixed|sqrt|raw)", cid)
        rates = [p["pct"] for p in record["paths"].values()]
        if model and all(r is not None for r in rates):
            base, k, score, weight = model.groups()
            sets[rules, window, base, score, weight][int(k)] = min(map(F, rates))
    out: Row = {}
    for rules, window in (
        ("standard", "annual"),
        ("standard", "continuous"),
        ("rp-profile", "annual"),
    ):
        matched = [
            v for key, v in sets.items() if key[:2] == (rules, window) and set(v) == set(TOPS)
        ]
        require(len(matched) == 600, "earlier matched top-size panel incomplete")
        values = {}
        for k in TOPS:
            deltas = [v[k] - v[40] for v in matched]
            values[str(k)] = dict(
                sets=len(matched),
                above=sum(x > 0 for x in deltas),
                below=sum(x < 0 for x in deltas),
                equal=deltas.count(F()),
                median_pp=str(median(deltas)),
                median_rate=str(median(v[k] for v in matched)),
            )
        out[rules + "/" + window] = values
    return out


def publish(root: Path, *, output: Path | None = None) -> None:
    output = output or root
    panel, inputs = wide_results()
    catalog, other = inventory(root)
    matched = matched_top_sizes(panel)
    historical = {}
    for pattern in ("grid-risk-36-net*/annual-net-rp-over-peak", "grid-hourly-selection-pure-rp-*"):
        (directory,) = RUNS.glob(pattern)
        receipt = run.read_json(directory / "receipt.json")
        digest = receipt["files"]["summary.json"]
        summary = run.read_json(verified(directory / "summary.json", digest))
        inputs[str(directory / "summary.json")] = digest
        if "all_policies" in summary:
            cid, model = summary["top_risk"]
            best = summary["all_policies"][model]
            require(
                best["id"] == cid and "fees accounted exactly once" in summary["formula"],
                "legacy return convention differs",
            )
            historical["original"] = dict(
                cases=summary["all_cases"],
                cid=cid + "|" + model,
                rates=best["scores"],
                target=summary["cases_at_target_both"],
            )
        else:
            cid, rates = summary["top"][0]
            require(
                min(map(F, rates)) == F(receipt["annual_path_worst_top_percent_exact"]),
                "legacy leader mismatch",
            )
            historical["expanded"] = dict(
                cases=receipt["risk_enabled_combinations"],
                cid=cid,
                rates=rates,
                target=0 if receipt["above_10_either"] == 0 else None,
            )
    book: dict[tuple[str, str, str], list[tuple[F, str, list[str]]]] = defaultdict(list)
    for key, item in panel.items():
        cohort, w, cid = key.split("/")
        rates = [p["pct"] for p in (item["paths"][o] for o in ORDERS)]
        if all(r is not None for r in rates):
            book[cohort, w, "risk" if "+ps-" in cid else "base"].append(
                (min(map(F, rates)), cid, rates)
            )
    lines = [
        "# Архив сравнений GRID",
        "",
        "Для 5 212 пар семи бирж показатель рассчитан заново из чистого RP и пика spent "
        "соответствующего порядка цен. RP за год делится на 12, за два года — на 24. "
        "Показатели за 30 суток из старого рейтинга пересчитаны в календарный среднемесячный RP. "
        "Каждая строка группируется по исходным правилам, окну и переключателю риска. "
        "Повторные расчёты одной конфигурации в тех же условиях сверены по RP, spent и хешу "
        "сделок обоих порядков. Среди равных результатов показан первый идентификатор по алфавиту.",
        "",
        "| Правила | Период | Риск | Определены | ≥10% в обоих порядках | Лидер | OHLC | OLHC |",
        "|---|---|---|---:|---:|---|---:|---:|",
    ]
    for (cohort, w, arm), data in sorted(book.items()):
        best = sorted(data, key=lambda x: (-x[0], x[1]))[0]
        lines.append(
            f"| {cohort} | {w} | {arm} | {len(data)} | {sum(x[0] >= 10 for x in data)} | "
            f"`{best[1]}` | {fmt(best[2][0])}% | {fmt(best[2][1])}% |"
        )
    lines += [
        "",
        "standard — исходные правила, rp-profile — дополнительные правила докупок, "
        "release — пара возвращается к торговле после исполнения её части глобального выхода.",
        "",
        "## Лучший прежний результат по размеру топа",
        "",
        "Исходные 36 моделей. Сравниваются меньшие из двух порядков в своём годовом или "
        "двухлетнем наборе. Состав топ-100 баз для двух лет пересматривался по годовому периоду.",
        "",
        "| Монет | Год | Два года |",
        "|---:|---:|---:|",
    ]
    for k in TOPS:
        values = [
            max(s for s, cid, _ in book["standard", w, "risk"] if f"+ps-k{k}-" in cid)
            for w in ("annual", "continuous")
        ]
        lines.append(f"| {k} | {fmt(values[0])}% | {fmt(values[1])}% |")
    lines += [
        "",
        "## Как часто изменение размера топа помогало",
        "",
        "В каждой колонке 600 парных сравнений с топ-40. База, оценка монет, "
        "способ распределения и период внутри сравнения совпадают. "
        "Берётся меньший RP двух порядков. В ячейке указаны число улучшений и "
        "медиана изменения в процентных пунктах.",
        "",
        "| Топ | Год, исходные правила | Два года, исходные правила | Год, правила докупок rp |",
        "|---:|---:|---:|---:|",
    ]
    for k in TOPS:
        vals = [
            matched[group][str(k)]
            for group in ("standard/annual", "standard/continuous", "rp-profile/annual")
        ]
        lines.append(
            f"| {k} | "
            + " | ".join(f"{v['above']}/600, {fmt(v['median_pp'])}" for v in vals)
            + " |"
        )
    lines += [
        "",
        "## Ранние сравнения на меньшем наборе",
        "",
        "Сводки с проверенными SHA-256 используют чистый RP за 12 месяцев и "
        "одновременный пик spent. На этом наборе более узкий топ иногда давал более высокий "
        "годовой процент. Лучшие результаты указаны в порядке OHLC / OLHC.",
        "",
        "| Сравнение | Сочетаний | Лидер | Средний месячный RP |",
        "|---|---:|---|---:|",
    ]
    for label, key in (
        ("734 базы, 36 моделей и контроль", "original"),
        ("Расширенная проверка часового отбора", "expanded"),
    ):
        old = historical[key]
        lines.append(
            f"| {label} | {old['cases']} | `{old['cid']}` | "
            + " / ".join(fmt(v) + "%" for v in old["rates"])
            + " |"
        )
    total = len(catalog)
    dup = sum(v["same_publication_as"] is not None for v in catalog)
    lines += [
        "",
        "## Реестр сохранённых публикаций",
        "",
        f"Найдено {total} итоговых документов и отдельных исследовательских квитанций, "
        f"из них {dup} имеют одинаковый SHA-256 с более ранней записью реестра. "
        "Тире означает, что поле не подтверждено сохранившимся документом. "
        "Правая граница периода исключена. В бинарном реестре указаны исходные даты, "
        "биржи при наличии, режим, формулу, хеши и наличие исходных таблиц.",
        "",
        "Ранее 110 исследований на меньшем наборе дали 1 295 вариантов с повторами и "
        "1 082 различные пары траекторий PnL. Матрица на 109 парах содержала 59 367 баз и "
        "10 специальных конфигураций. Доходность по изменению оценки открытых позиций и архивные "
        "проценты с другим знаменателем сопоставляются внутри исходного исследования.",
        "",
        "| Документ | Пар | Период | Старт | Исполнение | Данные |",
        "|---|---:|---|---|---|---|",
    ]
    for v in catalog:
        f = Path(v["path"])
        lines.append(
            f"| [{f.relative_to(RUNS)}]({f}) | {v['pairs'] or '—'} | {window_name(v['window'])} | "
            f"{v['start'] or '—'} | {v['execution'] or '—'} | {v['available']} |"
        )
    lines += [
        "",
        "В archive.bin также перечислены остальные каталоги архива и сохранившиеся в них отчёты. "
        "Для очищенных прогонов доступен объём сведений, сохранённый в их отчётах.",
        "",
    ]
    save_binary(
        output / "archive.bin",
        dict(
            publications=catalog,
            other_directories=other,
            wide=panel,
            matched_top_sizes=matched,
            smaller_universe=historical,
            inputs=inputs,
        ),
    )
    atomic_text(output / "ARCHIVE.md", "\n".join(lines))
    result = dict(
        schema="grid-rp-archive-inventory-v1",
        study_sha256=run.sha256(root / "study.json"),
        analysis_sha256=run.sha256(Path(__file__)),
        archive_sha256=run.sha256(output / "archive.bin"),
        report_sha256=run.sha256(output / "ARCHIVE.md"),
        wide_paired_cases=len(panel),
        source_documents=total,
        duplicate_documents=dup,
        states=dict(Counter(row["available"] for row in catalog)),
    )
    if (output / "archive-publication.json").exists():
        require(
            run.read_json(output / "archive-publication.json") == result, "frozen archive changed"
        )
    else:
        run.write_json(output / "archive-publication.json", result)


if __name__ == "__main__":
    cmd = argparse.ArgumentParser(description=__doc__)
    cmd.add_argument("root", type=Path)
    publish(cmd.parse_args().root.resolve())
