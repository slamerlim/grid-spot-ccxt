"""Compare R14 against the original control books, retaining their real calendars."""

from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_families as panel
from scripts import stability_leader_archive as archive
from scripts import stability_top_leaders as r13
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import read_binary, save_binary
from scripts.stability_leader_report import _line, _num
from scripts.stability_minute_report import _fmt, _table, _wait_days, venue_tables
from scripts.top_cadence_report import atomic_text

Row = dict[str, Any]


def _prior(root: Path, parent: str) -> tuple[Row, list[Row], list[Row]]:
    """Append R13 exactly once. Its own archive is a subset of the full daily catalog."""
    controls: list[Row] = []
    summaries: list[Row] = []
    merged: Row = {}
    for version, stamp in ((12, r13.PARENT), (13, parent)):
        src = root.parent / f"stability-r{version}" / "verified"
        proof = run.read_json(verified(src / "verified.json", stamp))
        if version == 12:
            merged = read_binary(src / "archive.bin", proof["files"]["archive.bin"])
        board = read_binary(src / "ranking.bin", proof["files"]["ranking.bin"])
        cases = {(c["id"], c["months"], c["order"]): c for c in board["cases"]}
        records = []
        for name in proof["receipts"]:
            file = name + ".bin"
            for r in read_binary(src / file, proof["files"][file]):
                if version == 13:
                    records.append(r)
                if r["family"] not in panel.CONTROLS:
                    continue
                cfg = panel.CONTROLS[r["family"]].config()
                c = cases.pop((r["id"], r["months"], r["order"]))
                require(
                    cfg["id"] == r["id"]
                    and c["trade_hash"] == r["trade_hash"]
                    and all(F(c[k]) == F(r[k]) for k in ("peak", "rp", "peak_sum")),
                    "unverified R14 baseline",
                )
                wait = _wait_days(c["wait"])
                r["wait_days"] = float(F(wait)) if wait is not None else None
                controls.append(r)
                summaries.append(dict(c, family=r["family"]))
        if version == 13:
            merged = archive._append(
                merged,
                records,
                "stability-r13",
                [(a.number, a.family, a.config()["id"]) for a in r13.ARMS],
            )
    require(len(controls) == 16, "incomplete matched controls")
    return merged, controls, summaries


def compare_archive(
    data: Row, rows: list[Row], study: str, arms: tuple[Any, ...], out: Path
) -> None:
    data = archive._append(
        data, rows, study, [(a.number, a.family, a.config()["id"]) for a in arms]
    )
    archive._groups(data)
    save_binary(out / "archive.bin", data)
    counts = data["counts"]
    lines = [
        "# Все сохранённые одиночные стратегии с дневными данными",
        "",
        f"Уникальных траекторий {counts['unique']}, пар порядков {counts['pairs']}, "
        f"полных сравнений {counts['panels']}. "
        f"Одиночных порядков {counts['unpaired']}. "
        "Повторы по сроку, порядку и хешу сделок сверены. "
        "Смеси исключены. В архиве есть разные режимы выхода. "
        "Эффект настройки оценивается только внутри серии при одинаковом исполнении.",
    ]
    for legacy in (False, True):
        for key, n, label in (
            ("four", 0, "Четыре сценария"),
            ("both", 12, "Год"),
            ("both", 24, "Два года"),
        ):
            group = [r for r in data[key] if r["legacy"] == legacy and r["months"] == n]
            lines.extend(
                [
                    "",
                    f"## {label} · " + ("прежний BUY" if legacy else "исправленный BUY"),
                    "",
                    f"Всего {len(group)}, с полным охватом {sum(r['complete'] for r in group)}. "
                    f"Охват и 10% {sum(r['complete'] and F(r['floor']) >= 10 for r in group)}.",
                ]
            )
            _table(
                lines,
                "Стратегия",
                "Минимум RP, %",
                "Без лучшего дня, %",
                "Просадка, %",
                "Суток",
                "Дни SELL, %",
                "Полный охват",
            )
            for r in group:
                lines.append(
                    _line(
                        r["name"],
                        *(
                            _fmt(r[k]) if r[k] is not None else "—"
                            for k in ("floor", "stressed", "dd", "hold", "sales")
                        ),
                        "да" if r["complete"] else "нет",
                    )
                )
    lines.extend(["", "## Сохранён только один порядок", ""])
    _table(lines, "Стратегия", "Месяцев", "Порядок", "RP, %", "Полный охват")
    for r in data["one"]:
        x = data["rows"][r["ids"][0]]
        lines.append(
            _line(
                r["name"],
                x["months"],
                x["order"].upper(),
                _fmt(r["floor"]),
                "да" if r["complete"] else "нет",
            )
        )
    atomic_text(out / "ARCHIVE.md", "\n".join(lines) + "\n")


def overview(
    title: str, rows: list[Row], cases: list[Row], ranking: list[Row], arms: tuple[Any, ...]
) -> str:
    leaders = [r for r in ranking if r["passes"]]
    lines = [
        f"# {title}",
        "",
        f"Новых стратегий {len(arms)}. Цель и полное покрытие выполнили {len(leaders)}. "
        "Результаты приведены в порядке OHLC / OLHC. "
        "Чистый RP после обеих комиссий делится на число месяцев и на одновременный пик spent. "
        "Окна с пустого старта 1 ноября 2025 или 2024 года до 31 октября 2026 UTC, 5 212 пар. "
        "Просадка Equity рассчитывается после обработки торговой точки. "
        "Внутридневной размах включает переоценку перед исполнением.",
        "",
        "Непрерывные циклы TP и пересмотр лимитных SELL при новой минутной цене. "
        "Модель полного исполнения при строгом пересечении не измеряет доступный объём и "
        "очерёдность в стакане. "
        "Правила лота взяты из снимка, фактические исторические минимумы могут отличаться.",
    ]
    _table(
        lines,
        "№",
        "Родитель",
        "12 мес., %",
        "24 мес., %",
        "Минимум, %",
        "Убыток RP за день, %",
        "Просадка, %",
        "Суток",
        "Дни SELL, %",
        "Без дня, %",
        "Охват",
    )
    for r in ranking:
        a = arms[r["number"] - 1]
        rates = list(map(_fmt, r["rates"]))
        lines.append(
            _line(
                a.family,
                a.parent,
                " / ".join(rates[:2]),
                " / ".join(rates[2:]),
                _num(r["minimum"], 3),
                *(
                    _fmt(r[k])
                    for k in ("day_loss_pct", "dd", "hold", "sell_days_pct", "without_best")
                ),
                f"{min(r['coverage'][:2])}/79 · {min(r['coverage'][2:])}/150",
            )
        )
    lines.extend(
        [
            "",
            "## Исполнения и капитал",
            "",
            "Сигналы биржевого и глобального TP учитываются раздельно. "
            "Удержание взвешено по стоимости BUY с учётом открытых остатков до конца истории. "
            "Каждая покупка после первого входа и до полного SELL считается докупкой по сетке.",
        ]
    )
    _table(
        lines,
        "№",
        "Мес.",
        "Порядок",
        "RP / мес.",
        "Общий пик",
        "Сумма пиков",
        "Первые BUY",
        "Докупки",
        "Худший день RP",
        "RP дня",
        "Биржевые TP",
        "Глобальные TP",
        "SELL в ожидании",
    )
    for c in cases:
        lines.append(
            _line(
                c.get("family") or arms[c["number"] - 1].family,
                c["months"],
                c["order"].upper(),
                _fmt(F(c["rp"]) / c["months"]),
                _fmt(c["peak"]),
                _fmt(c["peak_sum"]),
                c.get("first_buys", "—"),
                c.get("grid_additions", "—"),
                c["worst_day"],
                _fmt(c["worst"]),
                c["venue"]["signals"],
                c["global_tp"]["signals"],
                c["wait"]["open_positions"],
            )
        )
    venue_tables(lines, rows)
    return "\n".join(lines) + "\n"


def analyze(
    root: Path, out: Path, rows: list[Row], cases: list[Row], ranking: list[Row], parent: str
) -> str:
    from scripts.stability_family_extremes import analyze_extremes
    from scripts.stability_family_stats import analyze_families
    from scripts.stability_search_report import base_history

    data, controls, refs = _prior(root, parent)
    paths: dict[str, dict[tuple[int, str], Row]] = {}
    for r in controls + rows:
        paths.setdefault(r["family"], {})[r["months"], r["order"]] = r
    analyze_families(paths, out)
    base_history(root, out, rows, cases, parent)
    compare_archive(data, rows, "stability-r14", panel.ARMS, out)
    analyze_extremes(root, out)
    return overview(
        "R14 · Три изменения для каждого из четырёх лидеров",
        rows + controls,
        cases + refs,
        ranking,
        panel.ARMS,
    )
