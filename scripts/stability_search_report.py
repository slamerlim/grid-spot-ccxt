"""A compact ledger of verified four-scenario observations for sequential selection."""

from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_families as panel
from scripts import stability_independent as r12
from scripts import stability_top_leaders as r13
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.stability_family_report import compare_archive, overview
from scripts.stability_leader_report import _line
from scripts.stability_minute_report import _fmt, _table, _wait_days
from scripts.stability_search import arms_for, identity, settings
from scripts.top_cadence_report import atomic_text

Row = dict[str, Any]
SCENARIOS = {(n, o) for n in (12, 24) for o in ORDERS}
KEEP = (
    "months",
    "order",
    "rp",
    "peak",
    "peak_sum",
    "monthly_rp",
    "monthly_peak",
    "monthly_active",
    "monthly_available",
    "active",
    "available",
    "hold_days",
    "dd_pct",
    "shock_pct",
    "best_day_rp",
    "best_day_pct",
    "sell_pct",
    "trade_hash",
)


def _extend(history: Row, rows: list[Row], cases: list[Row], arms: tuple[Any, ...]) -> None:
    book = {a.config()["id"]: a for a in arms}
    observations = {(r["id"], r["months"], r["order"]): r for r in cases}
    require(len(observations) == len(cases), "duplicate search summary")
    before = len(history)
    for r in rows:
        a = book.get(r["id"])
        if a is None:
            continue
        key = r["id"], r["months"], r["order"]
        require(key in observations, "missing or repeated search summary")
        c = observations.pop(key)
        require(
            c["trade_hash"] == r["trade_hash"]
            and c["rp"] == r["rp"]
            and c["peak"] == r["peak"]
            and c["peak_sum"] == r["peak_sum"]
            and r["family"] == a.family,
            "inconsistent model input",
        )
        if hasattr(a, "settings"):
            design = a.settings
        else:
            family = a.parent if isinstance(a, panel.FamilyArm) else a.family
            group = {"N01": 1, "N02": 2, "N06": 3, "P12": 4, "P04": 4, "P10": 3}.get(family, 2)
            design = settings(a.config(), a.review, 30 if a.group == "standard" else 15, group)
        item = history.setdefault(a.family, dict(settings=design, cases={}))
        wait = _wait_days(c["wait"])
        item["cases"][r["months"], r["order"]] = dict(
            {k: r[k] for k in KEEP},
            wait_days=float(F(wait)) if wait else None,
            day_loss_pct=str(max(F(), -100 * F(c["worst"]) / F(r["peak"]))),
        )
    require(
        len(history)
        == before + len(book)
        == len({identity(v["settings"]) for v in history.values()})
        and all(x["cases"].keys() == SCENARIOS for x in history.values()),
        "repeated or missing search input",
    )


def _save(out: Path, history: Row) -> None:
    save_binary(
        out / "history.bin",
        {k: dict(v, cases=list(v["cases"].values())) for k, v in history.items()},
    )


def base_history(root: Path, out: Path, rows: list[Row], cases: list[Row], parent: str) -> None:
    history: Row = {}
    for version, sha, arms in ((12, r13.PARENT, r12.ARMS), (13, parent, r13.ARMS)):
        src = root.parent / f"stability-r{version}" / "verified"
        stamp = run.read_json(verified(src / "verified.json", sha))
        board = read_binary(src / "ranking.bin", stamp["files"]["ranking.bin"])
        books = tuple(
            a for a in arms if a.group == "standard" or a.family in ("N06", "P04", "P10", "P12")
        )
        packets = [
            r
            for name in stamp["receipts"]
            if name.split("-")[-1] in {a.group for a in books}
            for r in read_binary(src / (name + ".bin"), stamp["files"][name + ".bin"])
        ]
        _extend(history, packets, board["cases"], books)
    _extend(history, rows, cases, panel.ARMS)
    _save(out, history)


def load_history(src: Path, receipt: Row) -> Row:
    data: Row = read_binary(src / "history.bin", receipt["files"]["history.bin"])
    for entry in data.values():
        cases = {(x["months"], x["order"]): x for x in entry["cases"]}
        require(
            cases.keys() == SCENARIOS and len(cases) == len(entry["cases"]),
            "missing or repeated search scenario",
        )
        entry["cases"] = cases
    return data


def _report(model: Row, history: Row) -> str:
    bias = model["bias"]
    pbo = bias["pbo"]
    lines = [
        "# Последовательное сравнение одиночных стратегий",
        "",
        f"При одинаковых правилах исполнения проверено вариантов — {len(history)}. "
        "Рейтинг учитывает минимум по двум периодам и двум порядкам, покрытие и слои Парето.",
        "",
        "Интервалы 5–95% используют общие веса кварталов и наблюдаемые пики spent. "
        "DSR рассчитан по закрытиям с поправкой на число проверенных настроек. "
        "Эти показатели не дают гарантии будущей доходности.",
        "",
        f"PBO по восьми кварталам {_fmt(100 * pbo['pbo'])}%."
        if pbo
        else "Для PBO недостаточно разных траекторий с определёнными пиками spent.",
    ]
    _table(
        lines,
        "№",
        "RP, %",
        "Интервал",
        "Охват, %",
        "Убыток дня, %",
        "Просадка, %",
        "Суток",
        "Дни SELL, %",
        "Слой",
        "DSR OHLC / OLHC, %",
    )
    for r in model["ranking"]:
        dsr = []
        for o in ("ohlc", "olhc"):
            v = bias["dsr"][o]["rows"].get(bias["aliases"][r["id"]], {}).get("raw")
            dsr.append(_fmt(100 * v) if v is not None else "—")
        lines.append(
            _line(
                r["id"],
                _fmt(r["worst_rp"]),
                f"{_fmt(r['lower'])} … {_fmt(r['upper'])}",
                _fmt(100 * F(r["coverage"])),
                _fmt(r["day_loss_pct"]),
                _fmt(r["dd"]),
                _fmt(r["hold"]),
                _fmt(r["sell"]),
                r["pareto"],
                " / ".join(dsr),
            )
        )
    lines.extend(
        [
            "",
            "## Проверка следующего квартала",
            "",
            "Варианты ранее выбирались на этой же истории. Это ретроспективная проверка.",
        ]
    )
    _table(lines, "Обучение, мес.", "Выбор", "От пика квартала, %", "От пика двух лет, %")
    for f in model["walk"]:
        name = f["choice"]
        lines.append(
            _line(
                f["train"],
                name or "—",
                _fmt(f["held_scores"][name]["rp"]) if name else "—",
                _fmt(f.get("fixed_peak_rp")),
            )
        )
    return "\n".join(lines) + "\n"


def analyze_search(
    root: Path, out: Path, rows: list[Row], cases: list[Row], ranking: list[Row], parent: str
) -> str:
    from scripts.stability_family_extremes import analyze_search_extremes
    from scripts.stability_search_stats import diagnostics

    study = run.read_json(root / "study.json")
    arms = arms_for(study)
    src = root.parent / study["previous"] / "verified"
    proof = run.read_json(verified(src / "verified.json", parent))
    history = load_history(src, proof)
    controls = tuple(a for a in arms if a.control)
    if study["iteration"] == 1:
        require(
            len(controls) == 4 and {a.parent for a in controls} == panel.CONTROLS.keys(),
            "missing executable controls",
        )
        repeated: Row = {}
        _extend(repeated, rows, cases, controls)
        for a in controls:
            require(repeated[a.family] == history[a.parent], f"control changed {a.parent}")
    _extend(history, rows, cases, tuple(a for a in arms if not a.control))
    _save(out, history)
    model = diagnostics(history)
    save_binary(out / "model.bin", model)
    atomic_text(out / "MODEL.md", _report(model, history))
    archive = read_binary(src / "archive.bin", proof["files"]["archive.bin"])
    compare_archive(archive, rows, root.name, arms, out)
    analyze_search_extremes(root, out)
    text = overview(f"Поиск · I{study['iteration']:02d}", rows, cases, ranking, arms)
    lines = [
        "",
        "## Изменения относительно родителя",
        "",
        "Для архивных лидеров сохранены исходные параметры. Изменились правила исполнения. "
        "Для остальных приведены изменения среднего RP в процентных пунктах.",
    ]
    _table(lines, "№", "Родитель", "Настройка", "12 OHLC", "12 OLHC", "24 OHLC", "24 OLHC")
    for a in arms:
        if a.control:
            lines.append(_line(a.family, a.parent, "Контроль сверен", "0", "0", "0", "0"))
            continue
        if a.parent not in history:
            lines.append(_line(a.family, a.parent, "Архивный лидер", "—", "—", "—", "—"))
            continue
        base = history[a.parent]
        (field,) = [k for k, v in a.settings.items() if base["settings"][k] != v]
        change = f"{field} {base['settings'][field]} → {a.settings[field]}"
        if field == "first_only":
            change = "Только первый BUY" if a.settings[field] else "Сетка BUY"
        diff = []
        for h, x in sorted(history[a.family]["cases"].items()):
            ref = base["cases"][h]
            diff.append(
                _fmt(100 * (F(x["rp"]) / F(x["peak"]) - F(ref["rp"]) / F(ref["peak"])) / h[0])
            )
        lines.append(_line(a.family, a.parent, change, *diff))
    return text + "\n".join(lines) + "\n"
