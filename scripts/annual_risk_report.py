"""Compare every risk policy to its own baseline over the twelve verified UTC months."""

from __future__ import annotations

import argparse
import os
import runpy
import tempfile
import time
import zipfile
import zlib
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from statistics import median
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import portfolio_risk_matrix as matrix
from scripts import research_sweep as runner
from scripts.portfolio_risk_priority_report import _calendar, _checked_scores
from scripts.research_accounting_output import require
from scripts.results_accounting import MONTH_FIELDS, _blocks, verified
from scripts.results_viewer_jobs import DetailCatalog

Json = dict[str, Any]
Key = tuple[str, str]
Lookup = dict[tuple[str, str, str], tuple[Path, int]]
Month = tuple[str, F, F, F, F]
Data = dict[Key, dict[str, Json]]
BASE = "baseline"
ORDERS = ("olhc", "ohlc")
MONTHS = 12
ORDER_NAMES = {"olhc": "O→L→H→C", "ohlc": "O→H→L→C", "both": "Худший из двух"}
BASES = {
    "peak": ("spent_max", "пик"),
    "mean": ("spent_mean", "среднее"),
    "median": ("spent_median", "медиана"),
}
CRITERIA = {
    "rp": "Средний месячный RP, USDT",
    "pct_peak": "Средний месячный RP / годовой пик spent, %",
    "pct_mean": "Средний месячный RP / средний spent, %",
    "pct_median": "Средний месячный RP / медианный spent, %",
    "monthly_pct": "Среднее из 12 месячных RP / пик spent своего месяца, %",
    "p": "Средний месячный P, USDT",
    "pnl": "Средний месячный PnL, USDT",
    "delta_rp": "Прирост среднего месячного RP к своей базе, USDT",
}
FIELDS = {
    "rp": "RP в месяц",
    "p": "P в месяц",
    "pnl": "PnL в месяц",
    "peak": "Пик spent",
    "mean": "Средний spent",
    "median": "Медианный spent",
    "ending": "Spent на конец",
    "pct_peak": "RP в месяц / пик spent, %",
    "pct_mean": "RP в месяц / средний spent, %",
    "pct_median": "RP в месяц / медиану spent, %",
    "monthly_pct": "Среднее 12 месячных RP / пик своего месяца, %",
    "rp30": "RP за 30 дней",
    "pos": "Месяцев с RP > 0",
    "hits": "Месяцев с RP > 10% пика spent",
}
MINUTES = 365 * 1440


def pct(amount: F, base: F | None) -> F | None:
    return amount * 100 / base if base else None


def delta(after: Any, before: Any) -> Any:
    return None if before is None or after is None else after - before


def lower(a: Any, b: Any) -> Any:
    return None if a is None or b is None else min(a, b)


def fin(raw: Any) -> F | None:
    return None if raw is None else F(raw)


def checked(table: Json, raw: list[list[Any]], risk: Json, calendar: list[int]) -> Json:
    # This independent checker matches the monthly signs, target masks, amounts,
    # calendar and annual peak to the exact native portfolio results.
    scores = _checked_scores(table, raw, risk, calendar)
    require(table["minutes"] == MINUTES, "unexpected annual minute denominator")
    rp, positive, pnl = (F(table[k]) for k in ("rp", "profit_closed", "total_pnl"))
    row: Json = {
        "rp": rp / MONTHS,
        "p": positive / MONTHS,
        "pnl": pnl / MONTHS,
        "rp30": rp * 43_200 / MINUTES,
        "ending": F(table["spent"]),
        "pos": scores[2][0].bit_count(),
        "hits": scores[2][1].bit_count(),
        "pos_mask": scores[2][0],
        "hit_mask": scores[2][1],
    }
    require(row["rp30"] == F(table["rp_30d"]), "30-day realized profit differs")
    require(
        positive * 43_200 / MINUTES == F(table["profit_30d"]), "30-day positive closures differ"
    )
    for name, (field, _) in BASES.items():
        base = fin(table[field])
        require(base is not None and base >= 0 and base <= F(table["spent_max"]), "invalid spent")
        row[name] = base
        row["pct_" + name] = pct(row["rp"], base)
        row["pct30_" + name] = pct(row["rp30"], base)
        suffix = "max" if name == "peak" else name
        require(
            row["pct30_" + name] == fin(table["rp_30d_pct_" + suffix]), "reported RP/spent differs"
        )
        require(
            pct(positive * 43_200 / MINUTES, base) == fin(table["profit_30d_pct_" + suffix]),
            "reported P/spent differs",
        )
    require(0 <= row["ending"] <= row["peak"], "end spent exceeds peak")
    pi = MONTH_FIELDS.index("peak_spent")
    ratios = [
        pct(F(c[2]), F(m[pi])) for m, c in zip(raw, risk["closed_by_month"]["total"], strict=True)
    ]
    available = [v for v in ratios if v is not None]
    row["ratio_months"] = len(available)
    row["monthly_pct"] = sum(available, F()) / MONTHS if len(available) == MONTHS else None
    return row


def load_rows(index: Json, study: Json, params: Json) -> tuple[Data, Lookup]:
    data: Data = {}
    lookup = {}
    groups: dict[int, list[tuple[int, str, str, str]]] = defaultdict(list)
    for order in ORDERS:
        for cid, arm, part, slot in index["rows"][order]:
            require(
                cid in params and (arm == BASE or arm in study["policies"]), "unknown annual case"
            )
            require(type(part) is int and 0 <= part < len(index["parts"]), "invalid annual part")
            groups[part].append((slot, cid, arm, order))
    calendar = _calendar()
    for part_no, rows in groups.items():
        part = index["parts"][part_no]
        root = Path(part["study_directory"])
        directory = matrix._audit_part(root, part)
        receipt = runner.read_json(verified(directory / "verified.json", part["receipt_sha256"]))
        identity = receipt["identity"]
        require(receipt["records"] == study["records"]["overall"], "year record count differs")
        with closing(DetailCatalog(directory)) as cat:
            require(
                cat.metadata("identity") == identity and len({r[0] for r in rows}) == len(rows),
                "catalog identity or ordinals differ",
            )
            pages = [
                x[0]
                for x in cat.connection.execute(
                    "SELECT ordinal FROM records WHERE kind='table' AND scope='total' "
                    "ORDER BY ordinal"
                )
            ]
            last_start, page = -1, {}
            for slot, cid, arm, order in sorted(rows):
                group = params[cid]["group"]
                require(
                    identity["scenario"].endswith(f"/overall/{order}/{group}")
                    and part["first"] <= slot < part["end"],
                    "mismatched annual scenario",
                )
                i = bisect_right(pages, slot) - 1
                require(i >= 0, "missing financial table page")
                start = pages[i]
                if start != last_start:
                    (page,) = _blocks(cat, "table", "total", start, start + 1)
                    last_start = start
                tab = dict(zip(page["fields"], page["rows"][slot - start], strict=True))
                binding, months, risk = [
                    next(_blocks(cat, k, "total", slot, slot + 1))
                    for k in ("binding", "months", "risk")
                ]
                native = cid if arm in (BASE, study["calibrated_policy"]) else f"{cid}+{arm}"
                require(
                    tab["config_id"] == binding["config_id"] == risk["id"] == native
                    and tab["trade_hash"] == binding["trade_hash"],
                    "different trade binding",
                )
                selection = risk["selection"]
                require(
                    selection is None
                    if arm == BASE
                    else selection is not None
                    and all(selection[k] == v for k, v in study["policies"][arm].items()),
                    "different risk policy",
                )
                cases = data.setdefault((cid, arm), {})
                require(order not in cases, "duplicate annual comparison")
                cases[order] = checked(tab, months["scopes"]["total"], risk, calendar)
                lookup[cid, arm, order] = directory, slot
    expected = {(cid, arm) for cid in params for arm in (BASE, *study["policies"])}
    require(
        set(data) == expected and all(set(orders) == set(ORDERS) for orders in data.values()),
        "paired matrix incomplete",
    )
    return data, lookup


def outcome(data: Data, key: Key, criterion: str, order: str) -> Any:
    if criterion == "delta_rp":
        return data[key][order]["rp"] - data[key[0], BASE][order]["rp"]
    return data[key][order][criterion]


def winners(data: Data, policies: Json, params: Json) -> list[Json]:
    groups = {
        "all_risk": [key for key in data if key[1] != BASE],
        "baseline": [(cid, BASE) for cid in params],
    }
    result = []
    for group, keys in groups.items():
        for metric in CRITERIA:
            if group == "baseline" and metric == "delta_rp":
                continue
            for use in ("both", *ORDERS):
                best, tied, eligible = None, [], 0
                for key in keys:
                    a, b = (outcome(data, key, metric, o) for o in ORDERS)
                    value = lower(a, b) if use == "both" else (a if use == ORDERS[0] else b)
                    if value is None:
                        continue
                    eligible += 1
                    if best is None or value > best:
                        best, tied = value, [key]
                    elif value == best:
                        tied.append(key)
                if best is None:
                    continue
                tied.sort()
                cid, arm = tied[0]
                key = (cid, arm)
                order = (
                    min(ORDERS, key=lambda o: outcome(data, key, metric, o))
                    if use == "both"
                    else use
                )
                result.append(
                    {
                        "group": group,
                        "metric": metric,
                        "selection": use,
                        "value": best,
                        "eligible": eligible,
                        "ties": len(tied),
                        "tied_ids": tied,
                        "cid": cid,
                        "arm": arm,
                        "policy": policies.get(arm),
                        "parameters": params[cid]["parameters"],
                        "comparison_order": order,
                        "after": data[key],
                        "before": data[cid, BASE],
                    }
                )
    return result


def med(values: list[Any]) -> Any:
    valid = [x for x in values if x is not None]
    return median(valid) if valid else None


def classify(a: F, b: F) -> str:
    if a > 0 and b > 0:
        return "up"
    if a < 0 and b < 0:
        return "down"
    if a == b == 0:
        return "equal"
    return "mixed"


def model_rows(data: Data, policies: Json, ids: list[str]) -> list[Json]:
    result = []
    for arm, policy in policies.items():
        counts: Counter[str] = Counter()
        changes: dict[str, list[Any]] = defaultdict(list)
        levels: dict[str, list[Any]] = defaultdict(list)
        best_cid = ids[0]
        for cid in ids:
            after, before = data[cid, arm], data[cid, BASE]
            for metric in (
                "rp",
                "p",
                "pnl",
                "peak",
                "mean",
                "median",
                "pct_peak",
                "pct_mean",
                "pct_median",
                "pos",
                "hits",
            ):
                a, b = (after[o][metric] for o in ORDERS)
                da, db = (delta(after[o][metric], before[o][metric]) for o in ORDERS)
                changes[metric].append(lower(da, db))
                levels[metric].append(lower(a, b))
                if da is not None and db is not None:
                    counts[metric + "_" + classify(da, db)] += 1
                if a is not None and b is not None:
                    counts[metric + "_absneg"] += a < 0 and b < 0
                    counts[metric + "_abspos"] += a > 0 and b > 0
                    counts[metric + "_abs_anyneg"] += min(a, b) < 0
            if min(after[o]["rp"] for o in ORDERS) > min(
                data[best_cid, arm][o]["rp"] for o in ORDERS
            ):
                best_cid = cid
        require(
            sum(counts["rp_" + c] for c in ("up", "down", "equal", "mixed")) == len(ids),
            "RP comparison counts differ from roster",
        )
        result.append(
            {
                "arm": arm,
                "policy": policy,
                "cases": len(ids),
                "counts": dict(counts),
                "median_delta": {k: med(v) for k, v in changes.items()},
                "median_after": {k: med(v) for k, v in levels.items()},
                "defined_pair_ratios": {
                    k: sum(x is not None for x in v)
                    for k, v in changes.items()
                    if k.startswith("pct_")
                },
                "best_cid": best_cid,
                "max_rp": max(levels["rp"]),
            }
        )
    return result


def comparison_rows(data: Data, policies: Json, ids: list[str], params: Json) -> Iterator[Json]:
    for cid in ids:
        c = params[cid]["parameters"]
        for arm, policy in policies.items():
            for order in ORDERS:
                before, after = data[cid, BASE][order], data[cid, arm][order]
                row = {
                    "Конфигурация": cid,
                    "Модель": arm,
                    "Порядок цен": ORDER_NAMES[order],
                    "K": policy["top_k"],
                    "Оценка": policy["score"],
                    "Вес": policy["weight"],
                    "Шаг, %": F(c["step_pct"]),
                    "TP монеты, %": F(c["tp_pct"]),
                    "TP биржи, %": F(c["exchange_tp_pct"]),
                    "Глобальный TP, %": F(c["global_tp_pct"]),
                    "Глубина BUY, %": F(c["grid_depth_pct"]),
                }
                for field, heading in FIELDS.items():
                    row[heading + " до"], row[heading + " после"] = before[field], after[field]
                    row[heading + " изменение"] = delta(after[field], before[field])
                for k, title in (("rp", "Годовой RP"), ("p", "Годовой P"), ("pnl", "Годовой PnL")):
                    row[title + " до"] = MONTHS * before[k]
                    row[title + " после"] = MONTHS * after[k]
                    row[title + " изменение"] = MONTHS * (after[k] - before[k])
                for key in BASES:
                    heading = f"RP за 30 дней / {BASES[key][1]} spent, %"
                    row[heading + " до"], row[heading + " после"] = (
                        before["pct30_" + key],
                        after["pct30_" + key],
                    )
                row["Месяцев с определённым RP / spent до"] = before["ratio_months"]
                row["Месяцев с определённым RP / spent после"] = after["ratio_months"]
                yield row


def monthly(lookup: Lookup, cid: str, arm: str, order: str) -> list[Month]:
    path, pos = lookup[cid, arm, order]
    with closing(DetailCatalog(path)) as cat:
        (months,) = _blocks(cat, "months", "total", pos, pos + 1)
        (risk,) = _blocks(cat, "risk", "total", pos, pos + 1)
    rows = []
    for m, c in zip(months["scopes"]["total"], risk["closed_by_month"]["total"], strict=True):
        v = dict(zip(MONTH_FIELDS, m, strict=True))
        rows.append(
            (
                datetime.fromtimestamp(c[0] // 1000, UTC).strftime("%Y-%m"),
                F(c[2]),
                F(c[1]),
                F(v["peak_spent"]),
                F(v["total_pnl"]),
            )
        )
    return rows


def leader_months(leader_rows: list[Json], lookup: Lookup) -> Iterator[Json]:
    keys = sorted({(r["cid"], r["arm"]) for r in leader_rows})
    for cid, arm in keys:
        for order in ORDERS:
            rows = monthly(lookup, cid, arm, order)
            base = rows if arm == BASE else monthly(lookup, cid, BASE, order)
            for b, a in zip(base, rows, strict=True):
                require(a[0] == b[0], "mismatched month in leader report")
                row = {
                    "Конфигурация": cid,
                    "Модель": arm,
                    "Порядок цен": ORDER_NAMES[order],
                    "Месяц UTC": a[0],
                }
                for label, before, after in zip(
                    ("RP", "P", "Пик spent", "PnL"), b[1:], a[1:], strict=True
                ):
                    row[label + " до"] = before
                    row[label + " после"] = after
                    row[label + " изменение"] = after - before
                row["RP / пик spent месяца до, %"] = pct(b[1], b[3])
                row["RP / пик spent месяца после, %"] = pct(a[1], a[3])
                yield row


def model_sheet(items: list[Json]) -> Iterator[Json]:
    for m in sorted(items, key=lambda x: (-x["median_delta"]["rp"], x["arm"])):
        c = m["counts"]
        p = m["policy"]
        r = {
            "Модель": m["arm"],
            "K": p["top_k"],
            "Оценка": p["score"],
            "Вес": p["weight"],
            "Конфигураций": m["cases"],
            "RP выше в обоих порядках": c.get("rp_up", 0),
            "RP ниже в обоих порядках": c.get("rp_down", 0),
            "RP без изменений в обоих": c.get("rp_equal", 0),
            "Остальные сочетания изменений RP": c.get("rp_mixed", 0),
            "Отрицательный годовой RP в обоих": c.get("rp_absneg", 0),
            "Положительный годовой RP в обоих": c.get("rp_abspos", 0),
            "RP отрицательный хотя бы в одном": c.get("rp_abs_anyneg", 0),
            "Убыточный PnL в обоих": c.get("pnl_absneg", 0),
            "PnL выше в обоих": c.get("pnl_up", 0),
            "PnL ниже в обоих": c.get("pnl_down", 0),
            "Пик spent ниже в обоих": c.get("peak_down", 0),
            "RP / пик spent выше в обоих": c.get("pct_peak_up", 0),
            "Максимум по меньшему RP в месяц": m["max_rp"],
            "Конфигурация максимума": m["best_cid"],
        }
        for k in (
            "rp",
            "p",
            "peak",
            "mean",
            "median",
            "pct_peak",
            "pct_mean",
            "pct_median",
            "pnl",
            "pos",
            "hits",
        ):
            r["Медиана изменения — " + FIELDS[k]] = m["median_delta"][k]
        yield r


def encoded(value: Any) -> Any:
    if isinstance(value, F):
        return str(value)
    if isinstance(value, dict):
        return {k: encoded(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [encoded(x) for x in value]
    return value


def fmt(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):,.3f}".replace(",", " ").replace(".", ",")


def notes(n: int) -> list[tuple[str, str]]:
    return [
        (
            "Охват",
            "Ноябрь 2025 — октябрь 2026 включительно, пустой старт, портфель из 109 "
            f"пар на пяти биржах. {n} базовых конфигураций, 36 моделей на каждую, два "
            "порядка цен в минуте.",
        ),
        (
            "Как читать",
            "«За год» содержит результаты до и после риска для одной конфигурации, "
            "одного порядка цен и одинакового календаря. Денежные суммы в USDT. "
            "«Охват» сопоставляет все 36 моделей. «По месяцам» раскрывает лидеров по "
            "указанным в отчёте критериям и соответствующий контроль.",
        ),
        (
            "Прибыль закрытий",
            "RP — чистая сумма всех закрытий после комиссий. P — сумма только "
            "прибыльных закрытий после комиссий. Изменение Equity (PnL) также "
            "учитывает открытые остатки. Ухудшение RP относительно контроля может "
            "оставить RP положительным.",
        ),
        (
            "Средний месяц",
            "Сумма за 12 полных календарных месяцев, делённая на 12. Отдельно для "
            "эквивалента за 30 дней годовая сумма умножается на 30/365.",
        ),
        (
            "Spent",
            "Закупочная стоимость открытых позиций. Пик учитывает события внутри "
            "года. Среднее и медиана взяты по закрытиям всех минут, включая нулевые. "
            "Процент считается на собственной базе каждого варианта. Нулевой "
            "знаменатель даёт пустую ячейку.",
        ),
        (
            "Проценты",
            "В отдельной колонке приведено среднее 12 процентов. В каждом месяце RP "
            "делится на пик spent того же месяца. Для этого сравнения необходимы все "
            "12 определённых значений. Разность процентов читается в процентных "
            "пунктах.",
        ),
        (
            "Лидеры",
            "В основном рейтинге сначала берётся меньшее из двух значений одной и "
            "той же комбинации при O→H→L→C и O→L→H→C, затем выбирается максимум. "
            "Денежные суммы, spent и контроль в строке лидера относятся к указанному "
            "сценарию. Результаты обоих сценариев представлены отдельно.",
        ),
        (
            "Эффект модели",
            "Сначала вычитается исходный результат для той же конфигурации и порядка "
            "цен. Для сводной медианы берётся меньшее из двух изменений, затем "
            "медиана по 734 конфигурациям. Категория «остальные» включает разные "
            "знаки или изменение только в одном сценарии.",
        ),
        (
            "Точность",
            "Проверки сумм по месяцам, выбор максимума и распознавание равенств "
            "сделаны на точных дробях. Excel использует числа с плавающей точкой для "
            "просмотра. Исходные точные значения сохранены в бинарном каталоге.",
        ),
    ]


def markdown(leader_rows: list[Json], models: list[Json], counts: Json) -> str:
    text = [
        "# Годовой GRID-бэктест с риск-менеджментом",
        "",
        f"Ноябрь 2025 — октябрь 2026, UTC. Проверено {counts['trajectories']:,} "
        f"траекторий. Каждая из {counts['configurations']} конфигураций прошла 36 "
        "моделей риска и контроль без риска при двух порядках цен.",
        "",
        "## Максимумы",
        "",
        "В графе «Худший из двух» взято меньшее значение критерия у одной "
        "комбинации. Показанные RP, P, spent, PnL и контроль принадлежат одному "
        "сценарию. При точном равенстве приведён первый идентификатор в "
        "лексикографическом порядке. Разделитель дробной части — запятая.",
        "",
        "| Набор | Критерий | Выбор | Максимум | Равных | Конфигурация / модель | "
        "Сценарий сравнения | RP/мес. до → после | P/мес. после | Пик spent после | "
        "RP/мес. от пика после, % | PnL за год после |",
        "|---|---|---|---:|---:|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in leader_rows:
        o = r["comparison_order"]
        a, b = r["after"][o], r["before"][o]
        text.append(
            "| "
            + " | ".join(
                map(
                    str,
                    [
                        "С риском" if r["group"] == "all_risk" else "Без риска",
                        CRITERIA[r["metric"]],
                        ORDER_NAMES[r["selection"]],
                        fmt(r["value"]),
                        r["ties"],
                        f"`{r['cid']}` / `{r['arm']}`",
                        ORDER_NAMES[o],
                        fmt(b["rp"]) + " → " + fmt(a["rp"]),
                        fmt(a["p"]),
                        fmt(a["peak"]),
                        fmt(a["pct_peak"]),
                        fmt(12 * a["pnl"]),
                    ],
                )
            )
            + " |"
        )
    text.extend(
        [
            "",
            "## Все модели",
            "",
            "Каждая модель сравнивается с 734 собственными контролями. Медианы "
            "изменений рассчитаны по меньшей из двух парных разностей каждой "
            "конфигурации.",
            "",
            "| Модель | RP выше в обоих | RP ниже в обоих | Равно в обоих | "
            "Остальные | Медиана изменения RP/мес. | Медиана изменения P/мес. | "
            "Медиана изменения пика spent | Медиана изменения RP/пик, п.п. | Медиана "
            "изменения PnL/мес. | RP < 0 в обоих | PnL < 0 в обоих |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for r in sorted(models, key=lambda x: (-x["median_delta"]["rp"], x["arm"])):
        c = r["counts"]
        d = r["median_delta"]
        vals = [
            r["arm"],
            *(c.get("rp_" + n, 0) for n in ("up", "down", "equal", "mixed")),
            *(fmt(d[n]) for n in ("rp", "p", "peak", "pct_peak", "pnl")),
            c.get("rp_absneg", 0),
            c.get("pnl_absneg", 0),
        ]
        text.append("| " + " | ".join(map(str, vals)) + " |")
    text.extend(["", "## Определения", ""])
    text.extend("- **" + name + "**. " + value for name, value in notes(counts["configurations"]))
    return "\n".join(text) + "\n"


def publish(root: Path, destination: Path, workbook_helper: Path) -> Json:
    runner.check_resources(runner.resource_observation(root, os.getpid()), runner.LIMITS)
    progress = runner.read_json(root / "progress.json")
    require(progress["status"] == "VERIFIED_ANNUAL", "annual run is not yet verified")
    captured = verified(root / "annual-publication.json", progress["publication_sha256"])
    pub = runner.read_json(captured)
    require(
        pub["status"] == "VERIFIED"
        and set(pub["periods"]) == {"overall"}
        and pub["deferred_periods"] == ["history"],
        "different publication scope",
    )
    scope = runner.read_json(verified(root / "execution-scope.json", pub["scope_sha256"]))
    study = runner.read_json(verified(root / "study.json", pub["study_sha256"]))
    proposal = runner.read_json(
        verified(root / "selection-proposal.json", study["selection_proposal_sha256"])
    )
    annual = pub["periods"]["overall"]
    require(
        annual
        == {
            k: v
            for k, v in runner.read_json(root / "verified-overall.json").items()
            if k != "study_sha256"
        }
        and pub["verified_trajectories"]
        == annual["verified_trajectories"]
        == scope["expected_trajectories"]
        == 54316,
        "annual coverage receipt changed",
    )
    require(
        scope["study_sha256"] == pub["study_sha256"] and scope["periods"] == ["overall"],
        "scope study differs",
    )
    artifact = annual["catalog"]
    index = msgpack.unpackb(
        zlib.decompress(verified(root / artifact["path"], artifact["sha256"]).read_bytes()),
        raw=False,
    )
    require(
        index["study_sha256"] == pub["study_sha256"] and index["period"] == "overall",
        "wrong catalog",
    )
    params = {row["parameters"]["id"]: row for row in proposal["configurations"]}
    policies = study["policies"]
    require(
        len(params) == 734 and len(policies) == 36 and set(index["rows"]) == set(ORDERS),
        "wrong roster",
    )
    data, lookup = load_rows(index, study, params)
    ids = sorted(params)
    leaders = winners(data, policies, params)
    models = model_rows(data, policies, ids)
    counts = {
        "configurations": len(ids),
        "models": len(policies),
        "trajectories": 2 * len(data),
        "matched_rows": len(ids) * len(policies) * 2,
    }
    require(counts["trajectories"] == annual["verified_trajectories"], "unexpected decoded size")
    destination.parent.mkdir(parents=True, exist_ok=True)
    require(not destination.exists(), "analysis output already exists")
    stage = Path(tempfile.mkdtemp(dir=destination.parent, prefix="." + destination.name + "-"))
    exact = matrix._save_binary(
        stage / "summary.bin",
        encoded(
            {
                "counts": counts,
                "annual_publication_sha256": progress["publication_sha256"],
                "leaders": leaders,
                "models": models,
            }
        ),
    )
    report = stage / "RESULTS.md"
    report.write_text(markdown(leaders, models, counts), encoding="utf-8")
    write_book = runpy.run_path(str(workbook_helper))["write_workbook"]
    book = stage / "annual-risk.xlsx"
    write_book(
        book,
        comparison_rows(data, policies, ids, params),
        leader_months(leaders, lookup),
        model_sheet(models),
        notes(len(ids)),
    )
    with zipfile.ZipFile(book) as archive:
        require(archive.testzip() is None, "damaged workbook")
    runner.check_resources(runner.resource_observation(root, os.getpid()), runner.LIMITS)
    for path in (book, report):
        with path.open("rb") as handle:
            os.fsync(handle.fileno())
    receipt = {
        "status": "VERIFIED",
        "scope": "annual",
        "counts": counts,
        "annual_publication_sha256": progress["publication_sha256"],
        "controller_sha256": runner.sha256(Path(__file__)),
        "xlsx_writer_sha256": runner.sha256(workbook_helper),
        "summary_sha256": exact,
        "workbook_sha256": runner.sha256(book),
        "report_sha256": runner.sha256(report),
    }
    runner.write_json(stage / "receipt.json", receipt)
    os.rename(stage, destination)
    matrix._sync(destination.parent)
    return receipt


def await_annual(root: Path, state_file: Path) -> None:
    """Observe durable progress; only a verified annual publication unlocks the report."""
    previous = None
    while True:
        status = runner.read_json(root / "progress.json")
        if status["status"] == "VERIFIED_ANNUAL":
            return
        stopped = root / "last-stop.json"
        if stopped.exists():
            raise RuntimeError(f"annual controller stopped: {runner.read_json(stopped)}")
        pid = int((root / "controller.pid").read_text())
        cmdline = Path("/proc", str(pid), "cmdline")
        require(
            cmdline.is_file() and os.fsencode(root) in cmdline.read_bytes().split(b"\x00"),
            "annual controller ended before publication",
        )
        count = status["verified_trajectories"]
        if previous != count:
            runner.write_json(
                state_file,
                {
                    "status": "WAITING_FOR_ANNUAL",
                    "verified": count,
                    "expected": status["expected_matrix_trajectories"],
                },
            )
            previous = count
        time.sleep(30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workbook-helper", type=Path, required=True)
    parser.add_argument("--wait", action="store_true")
    args = parser.parse_args()
    root = args.directory.resolve()
    state = root / "annual-analysis-progress.json"
    try:
        if args.wait:
            await_annual(root, state)
        runner.write_json(state, {"status": "COMPARING_ALL_VERIFIED_RESULTS"})
        receipt = publish(root, args.output.resolve(), args.workbook_helper.resolve())
        runner.write_json(
            state,
            {
                "status": "VERIFIED",
                "receipt": str(args.output / "receipt.json"),
                "receipt_sha256": runner.sha256(args.output / "receipt.json"),
            },
        )
    except (KeyboardInterrupt, Exception) as exc:
        runner.write_json(
            state, {"status": "STOPPED", "type": type(exc).__name__, "error": str(exc)}
        )
        raise
