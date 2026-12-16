"""Single-book comparisons. Only verified order pairs and panels may be joined."""

from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.stability_leaders import ARMS
from scripts.top_cadence_report import atomic_text

Row = dict[str, Any]
R9_SHA = "4c17da1edd1aecf39ab90d227eaa64e35966d0850990ec645800600d023f8f44"
CASES = [(n, o) for n in (12, 24) for o in ORDERS]
ANCHOR = "stability-r2/A-seats-skip"


def _record(r: Row, new: bool) -> Row:
    n, peak, rp = r["months"], F(r["peak"]), F(r["rp"])
    require(peak > 0 and r["order"] in ORDERS and n in (12, 24), "wrong single horizon")
    if new:
        venue = r["venues"]
        source = "stability-r10"
        sells = str(min(F(v["sell_days"], v["days"]) for v in venue.values() if v["days"]))
        signals = [len(r["tp"]["total"]), sum(len(r["tp"][v]) for v in venue)]
        best = F(r["best_day_rp"])
    else:
        venue = r["venue"]
        source = r["source"]
        sells = r["sell_floor"]
        signals = r["tp_total"]
        best = F(r["extremes"]["rp"]["best"][0])
        require(
            100 * rp / peak / n == F(r["rate"])
            and 100 * (rp - best) / peak / n == F(r["without_best"]),
            "archived return or best day changed",
        )
    return dict(
        legacy=source in ("archive", "stability-r1"),
        source=source,
        study=source if new else r["study"],
        label=r["id"] if new else r["label"],
        scenario=r["family"] if new else r["scenario"],
        trade_hash=r["trade_hash"] if new else r["identity"][0][0],
        months=n,
        order=r["order"],
        peak=str(peak),
        peak_sum=r["peak_sum"],
        rp=str(rp),
        rate=str(100 * rp / peak / n),
        without_best=str(100 * (rp - best) / peak / n),
        dd=str(100 * F(r["drawdown"]) / peak) if new else r["dd"],
        holding=r["exact_holding"] if new else r["holding"],
        active=r["active"],
        possible=r["available"] if new else r["possible"],
        sell_floor=sells,
        tp_total=signals,
        venues={
            name: {k: v[k] for k in ("buy", "sell", "active", "days", "sell_days")}
            for name, v in venue.items()
        },
    )


def _merge(old: Row, records: list[Row]) -> Row:
    previous = old["rows"]
    by = {u: _record(r, False) for u, r in previous.items() if len(r["identity"]) == 1}
    aliases = {k: v for k, v in old["aliases"].items() if v in by}
    pairs = {tuple(sorted(p, key=lambda u: by[u]["order"])) for p in old["pairs"] if p[0] in by}
    labels = {k: v for k, v in old["labels"].items() if v[0] in by}
    panel = {tuple(v): k for k, v in old["panel"].items() if v[0] in by}
    counts = dict(
        raw=len(old["aliases"]) + len(records),
        mixed_raw=len(old["aliases"]) - len(aliases),
        mixed_unique=len(previous) - len(by),
        before=len(by),
    )
    require(len(by) == 1103, "archive replay identities changed")
    roster = [(a.number, f"S{a.number:02d}", a.config()["id"]) for a in ARMS]
    return _append(
        dict(
            r9=R9_SHA,
            counts=counts,
            rows=by,
            aliases=aliases,
            labels=labels,
            pairs=pairs,
            panel={k: ids for ids, k in panel.items()},
        ),
        records,
        "stability-r10",
        roster,
    )


def _append(old: Row, records: list[Row], source: str, roster: list[tuple[int, str, str]]) -> Row:
    """Extend a verified panel without joining by label or retroactively pairing singles."""
    by = old["rows"].copy()
    counts, labels, aliases = (old[k].copy() for k in ("counts", "labels", "aliases"))
    pairs = {tuple(x) for x in old["pairs"]}
    panel = {tuple(v): k for k, v in old["panel"].items()}
    index = {(r["months"], r["order"], r["trade_hash"]): k for k, r in by.items()}
    require(len(index) == len(by), "duplicate archive identity")
    counts.update(before=len(by), raw=len(aliases) + counts["mixed_raw"] + len(records))
    ordered = sorted(records, key=lambda r: (r["number"], r["months"], r["order"]))
    expected = [(arm, n, order) for arm in roster for n, order in CASES]
    for raw, ((number, family, cid), n, order) in zip(ordered, expected, strict=True):
        label = f"{source}/{family}"
        require(
            raw["weights"] == [1]
            and raw["id"] == cid
            and raw["cids"] == [cid]
            and raw["family"] == family
            and (raw["number"], raw["months"], raw["order"]) == (number, n, order),
            f"unexpected {source} trajectory",
        )
        r = _record(raw, True)
        r.update(source=source, study=source)
        uid = f"{label}/{n}/{order}"
        require(uid not in aliases, "repeated study label")
        key = index.setdefault((n, order, r["trade_hash"]), uid)
        if source == "stability-r10" and number == 1:
            require(key == aliases[f"{ANCHOR}/{n}/{order}"], "R2 replay hash mismatch")
        if uid != key:
            require(
                all(
                    r[k] == by[key][k]
                    for k in r
                    if k not in {"label", "source", "scenario", "study"}
                ),
                "replayed trade hash with different financial results",
            )
        aliases[uid] = key
        by.setdefault(key, r)
        labels.setdefault(label, []).append(key)
        if (n, order) == CASES[-1]:
            ids = tuple(labels[label])
            panel.setdefault(ids, label)
            pairs.update((ids[:2], ids[2:]))
    covered = {k for pair in pairs for k in pair}
    unpaired = sorted(by.keys() - covered)
    counts.update(
        unique=len(by),
        repeated=len(aliases) - len(by),
        added=len(by) - counts["before"],
        pairs=len(pairs),
        shared=2 * len(pairs) - len(covered),
        unpaired=len(unpaired),
        panels=len(panel),
    )
    return dict(
        r9=R9_SHA,
        counts=counts,
        rows=by,
        aliases=aliases,
        labels=labels,
        pairs=sorted(pairs),
        unpaired=unpaired,
        panel={k: ids for ids, k in panel.items()},
    )


def _summary(rows: Row, ids: tuple[str, ...], name: str) -> Row:
    group = [rows[k] for k in ids]
    n = group[0]["months"]
    legacy = group[0]["legacy"]
    if len(ids) >= 2:
        require(
            all(r["legacy"] == legacy for r in group)
            and [(r["months"], r["order"]) for r in group]
            == (CASES if len(ids) == 4 else [(n, o) for o in ORDERS]),
            "incompatible studies joined",
        )
    sales = [x["sell_floor"] for x in group]
    return dict(
        ids=ids,
        name=name,
        legacy=legacy,
        months=0 if len(ids) == 4 else n,
        floor=str(min(F(x["rate"]) for x in group)),
        stressed=str(min(F(x["without_best"]) for x in group)),
        hold=str(max(F(x["holding"]) for x in group)),
        dd=str(max(F(x["dd"]) for x in group)),
        sales=None if None in sales else str(100 * min(map(F, sales))),
        complete=all(x["active"] == x["possible"] for x in group),
    )


def _name(r: Row) -> str:
    if r["source"] == "archive":
        return f"{r['label']} · {r['scenario'].rsplit('/', 1)[0]}"
    if r["source"] in ("stability-r10", "stability-r11", "stability-r12"):
        return f"{r['source'].replace('stability-r', 'R')} · {r['scenario']}"
    return f"{r['source'].replace('stability-r', 'R')} · {r['label']}"


def _groups(d: Row) -> None:
    by = d["rows"]
    names: dict[tuple[str, ...], str] = {}
    full = []
    for key, raw in d["panel"].items():
        ids = tuple(raw)
        name = key.replace("stability-r", "R").replace("/", " · ")
        if key == ANCHOR:
            name += " = S01"
        full.append(_summary(by, ids, name))
        for p in (ids[:2], ids[2:]):
            names.setdefault(p, name)
    paired = [_summary(by, p, names.get(p, _name(by[p[0]]))) for p in d["pairs"]]
    single = [_summary(by, (u,), _name(by[u])) for u in d["unpaired"]]
    for key, table in (("four", full), ("both", paired), ("one", single)):
        d[key] = sorted(table, key=lambda x: (-F(x["floor"]), F(x["dd"]), x["ids"]))


def _controls(d: Row) -> list[Row]:
    by, labels = d["rows"], d["labels"]
    prior = {
        1: labels["stability-r1/A-seats-normal"],
        7: [
            d["aliases"][u]
            for u in ("a1c2f7bb01789cdf4ef91f0713faaaf6", "2daa7c32efb229f13b449fcbe47dc48a")
        ],
        14: labels["stability-r6/C-seats-skip-portfolio-venue2-restart"],
        15: labels["stability-r8/B-seats-skip-portfolio-venue2-k10-restart"],
    }
    for number in (2, 3, 4, 5, 6, 13):
        native = ARMS[number - 1].config()["id"].removesuffix("-v2-skip")
        (ref,) = [p for p in d["pairs"] if all(by[u]["label"] == native for u in p)]
        prior[number] = ref
    changes = []
    for number, ids in sorted(prior.items()):
        new = labels[f"stability-r10/S{number:02d}"]
        for i in range(0, len(ids), 2):
            before = ids[i : i + 2]
            n = by[before[0]]["months"]
            after = new[:2] if n == 12 else new[2:]
            require(
                tuple(before) in d["pairs"] and tuple(after) in d["pairs"],
                "control orders not confirmed",
            )
            changes.append(dict(number=number, months=n, before=before, after=after))
    return changes


def _f(x: Any) -> str:
    return "—" if x is None else f"{float(F(x)):.2f}".replace(".", ",")


def _report(d: Row) -> str:
    c, by = d["counts"], d["rows"]
    study = d.get("study", "R10")
    lines = [
        "# Одиночные стратегии · архив и " + study,
        "",
        f"Из {c['raw']} исходных строк исключены {c['mixed_raw']} строк смесей "
        f"({c['mixed_unique']} разных траекторий). После сверки {c['repeated']} повторов "
        f"осталось **{c['unique']} одиночных траекторий**. До {study} было {c['before']}, "
        f"добавилось {c['added']}. Все четыре результата S01 повторяют R2 A-seats-skip. "
        "В R9 x1 повторяет один BUY из R8. Две или три заранее размещённые заявки "
        "обозначены x2 и x3 и рассматриваются отдельно.",
        "",
        f"Подтверждено {c['pairs']} сравнений OHLC и OLHC за одинаковый срок. "
        f"Общих траекторий в этих сравнениях — {c['shared']}. "
        f"Ещё {c['unpaired']} траекторий имеют только один порядок. "
        "Одинаковое название при разных режимах не даёт основания соединять результаты.",
        "",
        "Периоды начинаются 1 ноября 2025 и 2024 года с пустого портфеля и "
        "заканчиваются 31 октября 2026 года. Средний RP = чистый результат всех закрытий "
        "после комиссий / число месяцев / одновременный пик spent × 100%. "
        "Порядок в таблицах определяется меньшим RP. При равенстве выше меньшая просадка.",
        "",
        "В каждом столбце показан худший сценарий. «Без дня» исключает лучший день RP "
        "при неизменном пике. Просадка Equity дана в процентах от пика spent. "
        "Удержание взвешено суммой покупок до продажи или конца периода. "
        "SELL — минимальная доля дней с продажами среди дней с данными на бирже. "
        "Прочерк означает отсутствие дневного учёта продаж. "
        "Охват требует BUY или SELL в каждом доступном бирже-месяце.",
        "",
    ]

    def show(title: str, group: list[Row], limit: int) -> None:
        eligible = [x for x in group if x["complete"]]
        hits = [x for x in group if F(x["floor"]) >= 10]
        lines.extend(
            [
                "### " + title,
                "",
                f"Всего {len(group)}, с полным охватом {len(eligible)}, от 10% {len(hits)}, "
                f"оба условия {sum(x['complete'] for x in hits)}.",
                "",
                "| № | Вариант | RP, % | Без дня, % | Просадка, % | Суток | SELL, % | Охват |",
                "|---:|---|---:|---:|---:|---:|---:|---|",
            ]
        )
        chosen = group[:limit]
        if study in ("R11", "R12") and chosen:
            chosen.extend(x for x in group[limit:] if F(x["floor"]) == F(chosen[-1]["floor"]))
        if eligible and eligible[0] not in chosen:
            chosen.append(eligible[0])
        for x in chosen:
            actual = [by[k] for k in x["ids"]]
            coverage = " · ".join(
                f"{min(t['active'] for t in actual if t['months'] == n)}/"
                f"{next(t['possible'] for t in actual if t['months'] == n)}"
                for n in sorted({t["months"] for t in actual})
            )
            lines.append(
                f"| {group.index(x) + 1} | {x['name']} | {_f(x['floor'])} | "
                f"{_f(x['stressed'])} | {_f(x['dd'])} | {_f(x['hold'])} | "
                f"{_f(x['sales'])} | {coverage} |"
            )
        lines.append("")

    for legacy, title in [
        (False, f"R2–{study} · уточнённое исполнение BUY"),
        (True, "До R2 · прежнее исполнение BUY"),
    ]:
        lines.extend(
            [
                "## " + title,
                "",
                "Если лидер с полным охватом ниже показанных мест, он добавлен со своим номером.",
                "",
            ]
        )
        limit = len(d["four"]) if study in ("R11", "R12") and not legacy else 5
        show("Оба срока и оба порядка", [x for x in d["four"] if x["legacy"] == legacy], limit)
        for n in (12, 24):
            show(
                f"{n} месяцев · оба порядка",
                [x for x in d["both"] if x["legacy"] == legacy and x["months"] == n],
                3,
            )
    lines.extend(
        [
            "## Что изменилось у прежних лидеров",
            "",
            "Сравниваем одинаковые сроки. В каждой ячейке сначала OHLC, затем OLHC. "
            + (
                "Для S01–S07 и S13 изменено исполнение BUY. Контроль S14 меняет срок докупок "
                "у C с 30 до 21 суток, S15 меняет биржевой TP у B с 2 до 3%."
                if study == "R10"
                else "У N01–N10 новый цикл расчёта TP начинается с сигнала. Прежние SELL "
                "остаются в работе, деньги заняты до исполнения. В контролях M01–M10 "
                "расчёт цели ждёт завершения предыдущего выхода."
                if study == "R12"
                else "В R11 у M01, M02 и M07 меняется пересмотр SELL. В группе M03–M06 "
                "меняется и допуск BUY. Его отдельный эффект даёт сравнение M11–M14 "
                "с M03–M06. У M08–M10 одна настройка изменена относительно M07."
            ),
            "",
            "| Вариант | Мес. | RP раньше, % | RP сейчас, % | Пик spent раньше | Пик сейчас |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for change in d["controls"]:
        label = change["label"] if "label" in change else f"S{change['number']:02}"
        lines.append(
            f"| {label} | {change['months']} | "
            + " | ".join(
                " / ".join(_f(by[k][field]) for k in change[period])
                for field in ("rate", "peak")
                for period in ("before", "after")
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "## Есть только один порядок",
            "",
            "Эти старые результаты не входят в парные рейтинги. "
            "Здесь нет проверки устойчивости к другому порядку цен.",
            "",
        ]
    )
    for n, o in CASES:
        show(
            f"{n} месяцев · {o.upper()}",
            [x for x in d["one"] if x["months"] == n and by[x["ids"][0]]["order"] == o],
            1,
        )
    return "\n".join(lines)


def compare(rows: list[Row], root: Path, out: Path) -> None:
    data = _merge(read_binary(root.parent / "r9-evidence/evidence.bin", R9_SHA), rows)
    _groups(data)
    data["controls"] = _controls(data)
    report = _report(data)
    save_binary(out / "archive.bin", data)
    atomic_text(out / "ARCHIVE.md", report)
