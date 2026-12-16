"""Independently verify combined funding peaks and assess chronological and selection risk."""

from __future__ import annotations

import hashlib
import itertools
import math
import os
import tempfile
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import numpy as np

from scripts import research_sweep as run
from scripts.portfolio_funding_design import ORDINARY, PRIMARY
from scripts.portfolio_funding_model import posterior
from scripts.portfolio_funding_results import Comparison, representatives, robust
from scripts.portfolio_funding_tapes import reference_peak
from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_tp_buy_grace import verify_inputs
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.sell_days_design import bound
from scripts.tp_adaptive_panel import VENUES
from scripts.tp_adaptive_validation import dsr

Row = dict[str, Any]
QUARTERS = tuple(itertools.combinations(range(8), 4))
number = lru_cache(maxsize=131072)(F)


class Trial:
    """Exact quarter RP and funding per unit, plus dates actually covered and traded."""

    def __init__(self, row: Row, books: Row) -> None:
        self.series = []
        self.quarters = []
        self.missing = 0
        signatures = []
        for o in ORDERS:
            a, b = (books[k]["monthly"][o] for k in row["books"])
            rp = [number(x["rp"]) + number(y["rp"]) for x, y in zip(a, b, strict=True)]
            p = [list(map(number, s)) for s in row["orders"][o]["peaks"]]
            missing = 0
            for i, (x, y) in enumerate(zip(a, b, strict=True)):
                require(
                    x["records"] == y["records"] and x["observed_days"] == y["observed_days"],
                    "different source coverage",
                )
                if any(
                    n and not (x["buys"][j] + x["sells"][j] + y["buys"][j] + y["sells"][j])
                    for j, n in enumerate(x["records"])
                ):
                    missing |= 1 << (i // 3)
            self.missing |= missing
            qs = [sum(rp[i : i + 3], F()) for i in range(0, 24, 3)]
            high = [[max(s[i : i + 3]) for i in range(0, 24, 3)] for s in p]
            unit = math.lcm(*(v.denominator for v in itertools.chain(qs, *high)))

            def integral(v: F, scale: int = unit) -> int:
                return v.numerator * (scale // v.denominator)

            self.quarters.append(
                ([integral(x) for x in qs], [[integral(v) for v in s] for s in high])
            )
            funding = sum(max(s) for s in p[:7])
            require(funding > 0, "undefined full-period funding")
            self.series.append([float(100 * x / funding) for x in rp])
            signatures.append([list(map(str, rp)), [list(map(str, s)) for s in high], missing])
        self.signature = hashlib.sha256(msgpack.packb(signatures)).hexdigest()

    def score(self, part: tuple[int, ...]) -> F | None:
        best = None
        for rp, h in self.quarters:
            highs = [max(s[j] for j in part) for s in h]
            net = sum(rp[j] for j in part)
            cap = max(sum(highs[:7]), highs[7]) if net >= 0 else min(sum(highs[:7]), highs[7])
            if cap == 0:
                return None
            v = F(net * 100, 3 * len(part) * cap)
            if best is None or v < best:
                best = v
        return best


def pareto(rows: Row, *, at_goal_only: bool = True) -> list[str]:
    scored = [
        (k, s)
        for k, r in rows.items()
        if (s := robust(r))["coverage"]
        and s["joint"] is not None
        and s["holding"] is not None
        and s["sells"] is not None
    ]
    at_goal = any(s["passed"] for _, s in scored)
    groups: dict[tuple[F, F, F], list[str]] = {}
    for k, s in scored:
        if not at_goal_only or not at_goal or s["passed"]:
            groups.setdefault((s["joint"], -s["holding"], s["sells"]), []).append(k)
    front: list[tuple[F, F, F]] = []
    for v in sorted(groups, reverse=True):
        if not any(f[1] >= v[1] and f[2] >= v[2] for f in front):
            front.append(v)
    return [k for v in front for k in sorted(groups[v])]


def trading_months(row: Row, books: Row) -> Row:
    out = {}
    for o in ORDERS:
        left, right = (books[k]["monthly"][o] for k in row["books"])
        out[o] = [
            dict(
                month=a["month"],
                venues={
                    v: dict(
                        buys=a["buys"][i] + b["buys"][i],
                        sells=a["sells"][i] + b["sells"][i],
                        sell_days=(a["trade_days"][i][1] | b["trade_days"][i][1]).bit_count(),
                        observed_days=a["observed_days"][i].bit_count(),
                        records=a["records"][i],
                    )
                    for i, v in enumerate(VENUES)
                },
            )
            for a, b in zip(left, right, strict=True)
        ]
    return out


def interval(cmp: Comparison, r: Row, a: int, b: int) -> Row:
    orders = {}
    for o in ORDERS:
        peaks = [list(map(number, s)) for s in r["orders"][o]["peaks"]]
        orders[o] = dict(summary=cmp.summary(r["books"][0], r["books"][1], o, peaks, a, b))
    return dict(books=r["books"], orders=orders)


def reference(cmp: Comparison, r: Row) -> int:
    count = 0
    for o in ORDERS:
        a, b = (cmp.series(k, o)[0] for k in r["books"])
        p = [reference_peak(x, y, cmp.peak.edges) for x, y in zip(a, b, strict=True)]
        require(
            [list(map(str, s)) for s in p] == r["orders"][o]["peaks"]
            and cmp.summary(r["books"][0], r["books"][1], o, p) == r["orders"][o]["summary"],
            "independent funding verification failed",
        )
        count += sum(map(len, p))
    return count


def bias_and_walk(cmp: Comparison, rows: Row, raw_trials: int) -> Row:
    unique: dict[str, str] = {}
    aliases = {}
    trials = {}
    for k, row in rows.items():
        t = Trial(row, cmp.books)
        trials[k] = t
        aliases[k] = unique.setdefault(t.signature, k)
        actual = robust(row)["joint"]
        require(t.score(tuple(range(8))) == actual, "independent RP or funding differs")
    names = sorted(set(aliases.values()))
    # Keep a common, covered cohort with defined funding on all 70 calendar splits.
    sums: dict[str, list[F]] = {}
    for k in names:
        if trials[k].missing:
            continue
        values = [q for p in QUARTERS if (q := trials[k].score(p)) is not None]
        if len(values) == len(QUARTERS):
            sums[k] = values
    stable = sorted(sums)
    folds = []
    mass = F()
    for j, part in enumerate(QUARTERS):
        rev = QUARTERS.index(tuple(i for i in range(8) if i not in part))
        if len(stable) < 2:
            break
        win = max(sums[k][j] for k in stable)
        winners = [k for k in stable if sums[k][j] == win]
        outside = [sums[k][rev] for k in stable]
        winner_values = [sums[k][rev] for k in winners]
        ranks = {
            v: F(sum(2 * int(x < v) + int(x == v) for x in outside), 2 * len(stable))
            for v in set(winner_values)
        }
        failure = F(
            sum(2 * int(ranks[v] < F(1, 2)) + int(ranks[v] == F(1, 2)) for v in winner_values),
            2 * len(winner_values),
        )
        mass += failure
        folds.append(
            dict(
                train=part,
                winners=winners,
                out_of_sample_ranks=[str(ranks[v]) for v in winner_values],
            )
        )
    ds = {}
    for i, o in enumerate(ORDERS):
        ds[o] = dsr(np.asarray([trials[k].series[i] for k in names]), names, raw_trials)
    wf: list[Row] = []
    for end in (12, 15, 18, 21):
        train = tuple(range(end // 3))
        mask = sum(1 << j for j in train)
        rates = {
            k: q
            for k, t in trials.items()
            if not (t.missing & mask) and (q := t.score(train)) is not None
        }
        if not rates:
            wf.append(dict(train=end, eligible=0))
            continue
        top = max(rates.values())
        shortlist = {
            k: interval(cmp, rows[k], 0, end) for k, q in rates.items() if q >= 10 or q == top
        }
        choices = representatives(shortlist)
        held = {}
        for k in dict.fromkeys([choices["best"], choices["shortest"], choices["sells"]]):
            if k is None:
                continue
            observed = interval(cmp, rows[k], end, end + 3)
            require(
                robust(observed)["joint"] == trials[k].score((end // 3,)),
                "held-out denominator differs",
            )
            held[k] = dict(train=shortlist[k], test=observed)
        wf.append(
            dict(
                train=end,
                test_months=[end, end + 3],
                eligible=len(rates),
                choices=choices,
                held=held,
            )
        )
    return dict(
        pbo=dict(
            defined=bool(folds),
            fraction=str(mass / len(folds)) if folds else None,
            folds=folds,
            eligible=len(stable),
        ),
        dsr=ds,
        aliases=aliases,
        raw_trials=raw_trials,
        unique_paths=len(names),
        walk_forward=wf,
        limitation=(
            "Chronological scores are conditional on the previously observed archive and "
            "full-period feasibility screen. Independent validation needs new observations."
        ),
    )


def percent(x: str | None) -> str:
    return format(float(F(x)), ".3f") if x is not None else "—"


def atomic_text(path: Path, content: str) -> None:
    if path.exists():
        require(path.read_text() == content, "different published report")
        return
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(
    root: Path, st: Row, cmp: Comparison, rows: Row, static: list[Row], dynamic: Row
) -> None:
    for ref in [*static, dynamic]:
        bound(ref)
    static_index = run.read_json(root / "static-index.json")
    partner_index = run.read_json(root / "partner-index.json")
    require(
        static_index["packets"] == static
        and partner_index["data"] == dynamic
        and st["screened"] == 1433971
        and len(rows) == 11357,
        "different final roster",
    )
    for r in partner_index["packets"]:
        bound(r["decision"])
        bound(r["receipt"])
    analyses = representatives(rows)
    front = pareto(rows)
    sets = [st["priority"][0], st["priority"][1], [PRIMARY, ORDINARY]]
    panels = list(
        dict.fromkeys(
            [
                *(k for k, r in rows.items() if any(set(r["books"]) == set(p) for p in sets)),
                *(analyses[k] for k in ("best", "shortest", "sells") if analyses[k]),
            ]
        )
    )
    by_policy: Row = {}
    for k, r in rows.items():
        if k.startswith("fund-"):
            baseline = k.split("-")[1]
            by_policy.setdefault(baseline, {})[k] = r
    partner_comparisons = {}
    for p, items in by_policy.items():
        label = f"fund-{p}-ordinary-offset0"
        base = robust(items[label])
        partner_comparisons[p] = {
            k: dict(
                books=r["books"],
                **{
                    m: str(robust(r)[m] - base[m])
                    if robust(r)[m] is not None and base[m] is not None
                    else None
                    for m in ("joint", "holding", "sells")
                },
                coverage=robust(r)["coverage"],
            )
            for k, r in items.items()
        }
        winners = representatives(items)
        panels.extend(
            [k for k in (label, winners["best"], winners["shortest"], winners["sells"]) if k]
        )
    panels = list(dict.fromkeys(panels))
    comparison = 0
    examples = {}
    for k in panels:
        r = rows[k]
        comparison += reference(cmp, r)
        examples[k] = dict(
            summary=r["orders"],
            books=r["books"],
            inference=posterior(cmp.books, r, st["seed"]),
            months=trading_months(r, cmp.books),
        )
    selection = bias_and_walk(cmp, rows, st["screened"] + 40)
    val = root / "validation.bin"
    save_binary(
        val,
        dict(
            selection=selection,
            pareto=front,
            representatives=analyses,
            featured=examples,
            within_partner_differences=partner_comparisons,
        ),
    )
    out = root / "final-inputs"
    out.mkdir(exist_ok=True)
    verify_inputs(out, run.read_json(bound(st["input_study"])))
    source = descriptor(out / "input-verification.json")
    require(
        source["sha256"] == st["input_evidence"]["sha256"], "raw inputs changed before publication"
    )
    lines = [
        "# Двухлетний GRID на семи биржах",
        "",
        "Ноябрь 2024 — октябрь 2026, 5 212 рынков. Две независимые стратегии торгуют в "
        "пропорции 1 к 1. Комиссии обеих сторон включены в реализованный RP.",
        "",
        f"Из {st['screened']:,} статических сочетаний точный совместный spent рассчитан для "
        f"{st['eligible']:,}. Дополнительно проверены 40 вариантов допуска первой покупки. "
        f"Оба порога 10% в месяц при полном календарном покрытии прошли {analyses['hits']} из "
        f"{len(rows)} строк. "
        "Удержание взвешено по сумме покупки. Для открытых остатков оно измерено до конца периода.",
        "",
        "| Критерий | Портфель | RP / общий пик, OHLC / OLHC | RP / сумму пиков бирж, OHLC / "
        "OLHC | Удержание, дней OHLC / OLHC |",
        "|---|---|---:|---:|---:|",
    ]
    for caption, field in (
        ("Максимальный RP", "best"),
        ("Самое короткое удержание при цели", "shortest"),
        ("Наибольшая доля дней с SELL при цели", "sells"),
    ):
        k = analyses[field]
        if k:
            s = [rows[k]["orders"][o]["summary"] for o in ORDERS]

            def display(m: str, summaries: list[Row] = s) -> str:
                return " / ".join(percent(x[m]) for x in summaries)

            lines.append(
                f"| {caption} | {k} | {display('pooled_pct')} | {display('funded_pct')} | "
                f"{display('holding_days')} |"
            )
    if not analyses["hits"]:
        lines.extend(
            [
                "",
                f"До целевых 10% лучшему полностью рассчитанному варианту "
                f"не хватило {percent(analyses['gap'])} п. п.",
            ]
        )
    lines.extend(
        [
            "",
            "## Состав портфелей",
            "",
            "| Портфель | Первая стратегия | Вторая стратегия |",
            "|---|---|---|",
        ]
    )
    for k in panels:
        left, right = rows[k]["books"]
        lines.append(f"| {k} | {left} | {right} |")
    lines.extend(
        [
            "",
            "## Изменение первого BUY относительно собственного контроля",
            "",
            "Для каждого партнёра показан вариант с наибольшим RP при полном покрытии. "
            "Разницы рассчитаны для худшего из двух порядков цен по каждому критерию.",
            "",
            "| Партнёр | Вариант | Δ RP, п. п. | Δ удержания, дней | Δ дней с SELL, п. п. |",
            "|---|---|---:|---:|---:|",
        ]
    )
    for group, variants in by_policy.items():
        top = representatives(variants)["best"]
        if top:
            difference = partner_comparisons[group][top]
            lines.append(
                f"| {group} | {top} | {percent(difference['joint'])} | "
                f"{percent(difference['holding'])} | "
                f"{percent(str(100 * F(difference['sells'])))} |"
            )
    lines.extend(
        [
            "",
            "Вариант ordinary сохраняет обычный первый BUY. Market учитывает совпадение "
            "рынка, asset — монеты на любой бирже. Inside ждёт, venue ищет следующую "
            "допустимую монету той же биржи. Offset задаёт сдвиг пересмотра в минутах.",
        ]
    )
    lines += [
        "",
        "## Сделки по биржам",
        "",
        "| Портфель | Биржа | BUY OHLC / OLHC | SELL OHLC / OLHC | Дни с SELL OHLC / OLHC | "
        "Дни с данными | Активные месяцы OHLC / OLHC |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for k in panels:
        lines += [
            "| "
            + k
            + " | "
            + v
            + " | "
            + " | ".join(
                " / ".join(str(s[f]) for s in scopes) if f != "observed_days" else str(scopes[0][f])
                for f in ("buys", "sells", "sell_days", "observed_days", "active_months")
            )
            + " |"
            for v in VENUES
            for scopes in [[rows[k]["orders"][o]["summary"]["venues"][v] for o in ORDERS]]
        ]
    lines += [
        "",
        "## Проверка выбора",
        "",
        f"CSCV использовал {len(selection['pbo']['folds'])} разбиений, PBO "
        f"{percent(selection['pbo']['fraction'])} (доля). "
        f"Для DSR сохранены оба сценария и поправка на {selection['raw_trials']:,} попыток.",
        "",
        "| Месяцы обучения | Месяцы проверки | Лидер по RP | RP в последующие три месяца от "
        "суммы пиков OHLC / OLHC, % |",
        "|---:|---:|---|---:|",
    ]
    for fold in selection["walk_forward"]:
        if fold.get("held"):
            k = fold["choices"]["best"]
            s = fold["held"][k]["test"]["orders"]
            lines.append(
                f"| {fold['train']} | {fold['train'] + 1}–{fold['train'] + 3} | {k} | "
                + " / ".join(percent(s[o]["summary"]["funded_pct"]) for o in ORDERS)
                + " |"
            )
    lines += [
        "",
        "Для предварительного отбора использованы оба года. Хронологические сравнения и PBO "
        "относятся к этому набору кандидатов. Независимое подтверждение требует новых наблюдений.",
        "",
        "Точные месячные пики, параметры и исходные конфигурации находятся в "
        "static-index.json и partner-index.json. Помесячные исполнения обоих компонентов "
        "связываются по идентификаторам книг. validation.bin содержит сделки по биржам и "
        "месяцам лидеров, проверки по блокам 3 и 6 месяцев, PBO, DSR, фронт Парето и "
        "результаты последовательных кварталов.",
        "",
    ]
    report = root / "RESULTS.md"
    atomic_text(report, "\n".join(lines))
    freeze(
        root / "publication.json",
        dict(
            status="VERIFIED",
            study=descriptor(root / "study.json"),
            plan=descriptor(root / "continuation/plan.json"),
            static_index=descriptor(root / "static-index.json"),
            partner_index=descriptor(root / "partner-index.json"),
            validation=descriptor(val),
            report=descriptor(report),
            source_verification=source,
            static_count=st["eligible"],
            partner_count=40,
            independent_monthly_peak_checks=comparison,
            archive_records_per_trajectory=st["records"],
            winners=analyses,
        ),
    )
