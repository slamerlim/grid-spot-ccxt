"""R13. Compare only the matched top-20/40 factorial and its four retained controls."""

from __future__ import annotations

import math
from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_leader_archive as archive
from scripts import stability_leader_stats as stats
from scripts import stability_minute_stats as minute
from scripts import stability_validation as sv
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.stability_top_leaders import ARMS, PARENT
from scripts.top_cadence_report import atomic_text

Row = dict[str, Any]
ROSTER = {a.family: (a.number, a.config()["id"]) for a in ARMS}
RETAINED = {k: minute.NEXT_ROSTER[k] for k in sorted({a.parent for a in ARMS})}
FACTORS = dict(
    top="Размер топа",
    review="Пересмотр, мин",
    observed=stats.FACTORS["observed"],
    seats=stats.FACTORS["seats"],
)


def _model(paths: sv.Paths) -> Row:
    design = {
        k: {f: minute.DESIGN[f"M{number:02d}"][f] for f in FACTORS}
        for k, (number, _) in RETAINED.items()
    }
    design.update(
        {
            a.family: dict(top=a.top, review=a.review, observed=int(a.observed), seats=int(a.seats))
            for a in ARMS
        }
    )
    require(
        design.keys() == paths.keys()
        and {tuple(cfg.values()) for cfg in design.values()}
        == set(product((20, 40), (15, 60), (0, 1), (0, 1)))
        and all(
            len({tuple(c[n, o]["monthly_available"]) for c in paths.values() for o in ORDERS}) == 1
            for n in (12, 24)
        ),
        "incomplete or incompatible R13 panel",
    )
    ranking = sv._rank(paths, include_wait=True)
    for r in ranking:
        for n, key in ((12, "annual"), (24, "continuous")):
            r[key] = str(min(sv._rate(paths[r["id"]][n, o]) for o in ORDERS))
    groups = {"Все": paths}
    for field, value, title in (
        ("top", 20, "Топ-20"),
        ("top", 40, "Топ-40"),
        ("review", 15, "15 мин"),
        ("review", 60, "60 мин"),
    ):
        groups[title] = {k: paths[k] for k, cfg in design.items() if cfg[field] == value}
    return dict(
        study="R13",
        r12=PARENT,
        settings=design,
        factors=FACTORS,
        ids={k: v[1] for k, v in {**RETAINED, **ROSTER}.items()},
        ranking=ranking,
        contrasts=stats._contrasts(paths, design, factors=FACTORS),
        cohorts=stats._cohorts(groups),
        experiment=stats._proposals(paths, ranking, design, [], probes={"top": 30, "review": 30}),
    )


def _report(data: Row, model: Row) -> str:
    lines = [
        "# R13 · Годовые лидеры и их варианты",
        "",
        "Все 16 одиночных настроек используют 15-минутные бары и независимые циклы TP. "
        "N03–N06 взяты из проверенного R12. Рейтинг упорядочен по меньшему из двух "
        "средних месячных RP за год. При равенстве выше двухлетний минимум. "
        "RP после комиссий делится на число месяцев и одновременный пик spent.",
        "",
        "| № | Топ | Пересмотр, мин | Бары | Резерв | Год, % | Два года, % | Идентификатор |",
        "|---|---:|---:|---|---|---:|---:|---|",
    ]
    rows = []
    for r in sorted(
        model["ranking"], key=lambda x: (-F(x["annual"]), -F(x["continuous"]), x["id"])
    ):
        k = r["id"]
        cfg = model["settings"][k]
        bars = "доступные" if cfg["observed"] else "полные"
        seats = "да" if cfg["seats"] else "нет"
        lines.append(
            f"| {k} | {cfg['top']} | {cfg['review']} | {bars} | {seats} | "
            f"{archive._f(r['annual'])} | {archive._f(r['continuous'])} | `{model['ids'][k]}` |"
        )
        for uid in data["labels"][f"stability-r{12 if k in RETAINED else 13}/{k}"]:
            scenario = data["rows"][uid]
            label = f"{k} · {scenario['months']} · {scenario['order'].upper()}"
            rows.append((label, scenario, data["leader_days"][uid]))
    return "\n".join([*lines, "", *minute._leader_tables(data, rows), ""])


def analyze_top(rows: list[Row], root: Path, out: Path, parent: str) -> None:
    require(parent == PARENT, "unexpected R12 evidence")
    current = stats._match(rows, ROSTER, study="R13")
    require(
        all(
            r["wait_days"] is None or math.isfinite(r["wait_days"]) and r["wait_days"] >= 0
            for r in rows
        ),
        "invalid R13 SELL waiting time",
    )
    folder = root.parent / "stability-r12/verified"
    stamp = run.read_json(verified(folder / "verified.json", parent))
    old = read_binary(folder / "archive.bin", stamp["files"]["archive.bin"])
    prior = minute._prior(folder, stamp, old)
    controls = {k: prior[k] for k in RETAINED}
    model = _model({**controls, **current})
    data = dict(
        rows={}, counts=dict(mixed_raw=0, mixed_unique=0), aliases={}, labels={}, pairs=[], panel={}
    )
    for study, roster, panel in (
        ("stability-r12", RETAINED, controls),
        ("stability-r13", ROSTER, current),
    ):
        records = [r for cases in panel.values() for r in cases.values()]
        data = archive._append(
            data, records, study, [(n, k, cid) for k, (n, cid) in roster.items()]
        )
    archive._groups(data)
    data.update(study="R13", r12=parent, venue_months=old["venue_months"], leaders=data["four"])
    minute._leader_days(data, out, {}, (folder / "checks.bin", stamp["files"]["checks.bin"]))
    save_binary(out / "archive.bin", data)
    save_binary(out / "model.bin", model)
    atomic_text(out / "ARCHIVE.md", _report(data, model))
    atomic_text(out / "MODEL.md", stats._report(model))
