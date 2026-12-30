"""Verified daily comparisons. Use only A and B to choose the XT sensitivity set."""

from __future__ import annotations

import json
import sys
from fractions import Fraction as F
from pathlib import Path

from scripts import research_sweep as run
from scripts.equity_variants import PROFILES
from scripts.mr_isolation_report import PERIODS, Cases, Row, daily_cases, fmt
from scripts.mr_study import listing_windows
from scripts.research_accounting_output import require
from scripts.results_accounting import verified


def load(root: Path, stage: str) -> Cases:
    status = run.read_json(root / "status.json")
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    meta = run.read_json(root / "adaptive.json")
    rows = json.loads((root / "results.json").read_bytes())
    expected = {
        "a": 80,
        "b": 80,
        "xt": 40,
        "windows": 72,
        "paired": 72,
        "abn": 48,
        "broader": 72,
        "reentry": 48,
        "rank90": 12,
        "age": len(PERIODS) * len(listing_windows(meta)) if stage == "age" else 0,
    }[stage]
    require(
        status["status"] == "COMPLETE"
        and run.read_json(root / "publication/status.json")["status"] == "PUBLISHED"
        and study["adaptive"] == meta
        and meta["stage"] == stage
        and status["completed"] == status["total"] == len(rows) == expected
        and {(c["id"], p) for c in study["catalogue"] for p in PERIODS}
        == {(r["config_id"], r["period"]) for r in rows},
        "incomplete adaptive study",
    )
    cases = daily_cases(root, rows, rolling_30=True, monthly=True)
    for row in rows:
        case = cases[row["config_id"], row["period"]]
        if stage in ("reentry", "age", "rank90"):
            case.update(tp_wait=row["tp_wait"], tp_exits=row["tp_exits"])
        if stage in ("age", "rank90"):
            case["listing_days_v1"] = row["listing_days_v1"]
        venues = row["venues"]
        require(
            len(venues) == 7
            and all(x["available_months"] > 0 for x in venues.values())
            and case["coverage"]
            == all(x["active_months"] == x["available_months"] for x in venues.values())
            and sum(x["buy_count"] for x in venues.values()) == row["buy_count"]
            and sum(x["sell_count"] for x in venues.values()) == row["sell_count"],
            "inconsistent venue activity",
        )
        case.update(
            {
                k: row[k]
                for k in (
                    "venues",
                    "funding",
                    "funding_refusals",
                    "spent_peak",
                    "stuck_spent",
                    "wicks",
                    "wick_share_local_pct",
                    "mr_v1",
                    "negative_realized_pnl_days",
                    "worst_realized_pnl_day",
                    "worst_realized_pnl_day_ms",
                )
            }
        )
        if not row["config_id"].endswith("-repeat"):
            case.update(
                {
                    k: row[k]
                    for k in (
                        "grid_uplifts_v1",
                        "cycle_step_counts",
                        "cycle_level_counts",
                        "peak_planned_ladders",
                    )
                }
            )
    return cases


def ranking(cases: Cases) -> list[Row]:
    scores = []
    for cid in sorted({cid for cid, _ in cases}):
        series = [cases[cid, p] for p in PERIODS]
        growth = min(F(r["growth"]) for r in series)
        coverage = all(r["coverage"] for r in series)
        scores.append(
            dict(
                config_id=cid,
                growth=str(growth),
                coverage=coverage,
                target=coverage and growth >= 10,
                dd=str(max(F(r["dd"]) for r in series)),
                days_below=max(r["days_below"] for r in series),
                hold=str(max(F(r["hold"]) for r in series)),
                worst_30d=str(min(F(r["worst_30d"]) for r in series)),
            )
        )
    return sorted(
        scores,
        key=lambda r: (
            not r["target"],
            not r["coverage"],
            F(r["dd"]),
            r["days_below"],
            F(r["hold"]),
            -F(r["growth"]),
            r["config_id"],
        ),
    )


def shortlist(scores: list[Row]) -> list[str]:
    result = []
    for profile in PROFILES:
        control = profile + "-mra-03"
        candidates = [
            r["config_id"]
            for r in scores
            if r["config_id"].startswith(profile + "-")
            and r["config_id"] not in (control, profile + "-mra-repeat")
        ]
        require(
            len(set(candidates)) == 18 and any(r["config_id"] == control for r in scores),
            "incomplete XT candidate set",
        )
        result += [control, *candidates[:4]]
    return result


def leaders(stage1: Path, stage2: Path) -> list[str]:
    a, b = load(stage1, "a"), load(stage2, "b")
    require(not a.keys() & b.keys(), "duplicate adaptive arm")
    result = shortlist(ranking(a | b))
    report = run.read_json(stage2 / "adaptive-report.json")
    require(
        report["xt_selection"] == result
        and report["results_sha256"] == run.sha256(stage2 / "results.json")
        and report["a_sha256"] == run.sha256(stage1 / "results.json"),
        "XT selection no longer matches verified A and B",
    )
    return result


def control_for(cid: str) -> str:
    profile, label = cid.split("-", 1)
    if label.endswith("-xt"):
        return cid.removesuffix("-xt")
    if label.startswith("mrb-") and "-rank-" in label:
        kind, side = label.removeprefix("mrb-").split("rank-")
        if kind:
            return profile + ("-mra-" if kind == "narrow-" else "-mrb-") + kind + side
    if label.startswith("mrb-medium-"):
        return profile + "-mra-medium"
    if label.startswith("mra-narrow-"):
        return profile + "-mra-narrow"
    if label == "mra-03":
        return profile + "-mra-repeat"
    return profile + "-mra-03"


def compare(cases: Cases, cid: str, period: str) -> Row:
    control = control_for(cid)
    current, ref = cases[cid, period], cases[control, period]
    require(current["funding"] == ref["funding"], "different starting wallets")
    paired = [
        F(x) - F(y)
        for x, y in zip(current["monthly_changes_pct"], ref["monthly_changes_pct"], strict=True)
    ]
    total = sum(paired)
    n = len(paired)
    require(
        n == int(period[:2]) and total / n == F(current["growth"]) - F(ref["growth"]),
        "month reconciliation",
    )
    # Calendar blocks of three consecutive months, starting at the experiment's first month.
    leave_out = [(total - sum(paired[i : i + 3])) / (n - 3) for i in range(0, n, 3)]
    return dict(
        control=control,
        change={
            k: str(F(current[k]) - F(ref[k]))
            for k in (
                "growth",
                "dd",
                "hold",
                "days_below",
                "worst_30d",
                "realized_pnl",
                "realized_profit",
                "spent_peak",
            )
        },
        months_ahead=sum(x > 0 for x in paired),
        omit_three_month_block=[str(min(leave_out)), str(max(leave_out))],
    )


def forward(cases: Cases) -> list[Row]:
    """Separate diagnostic. Only prior months enter the decision, never whole-run rankings."""
    output = []
    for profile in PROFILES:
        paths = {
            cid: [[F(m) for m in cases[cid, p]["monthly_changes_pct"]] for p in PERIODS[2:]]
            for cid, p in cases
            if p == PERIODS[2] and cid.startswith(profile + "-")
        }
        for end in (6, 12, 18):
            scores = {cid: min(sum(x[:end]) / end for x in series) for cid, series in paths.items()}
            best = min(scores, key=lambda cid: (-scores[cid], cid))
            output.append(
                dict(
                    profile=profile,
                    trained_months=end,
                    selected=best,
                    training=str(scores[best]),
                    next_six=str(min(sum(x[end : end + 6]) / 6 for x in paths[best])),
                )
            )
    return output


def diagnostics(rows: list[Row]) -> list[Row]:
    output = []
    for year in (False, True):
        for direction, bit in (("low_return", 1), ("high_return", 2)):
            for dimension in ("flags", "paths_0_1_2plus", "min_cost_band"):
                for value in range(2 if dimension == "flags" else 3):
                    selected = [
                        r
                        for r in rows
                        if r["last_365d"] == year
                        and (bool(r["flags"] & bit) if dimension == "flags" else r[dimension])
                        == value
                    ]
                    bars = sum(r["bars"] for r in selected)
                    events = sum(r[direction] for r in selected)
                    if bars:
                        output.append(
                            dict(
                                year=1 + year,
                                direction=direction,
                                group=dimension,
                                value=value,
                                bars=bars,
                                events=events,
                                per_10k=str(F(events * 10000, bars)),
                            )
                        )
    return output


def render(document: Row) -> str:
    lines = [
        "# Шаг сетки и повторные проколы. " + document["stage"].upper(),
        "",
        "За 12 и 24 месяца до 31 октября 2026 года отдельно рассчитаны OHLC и OLHC. "
        "В рейтинге для каждой метрики показан худший из четырёх результатов. "
        "Рост за месяц равен изменению Equity, делённому на 10 000 USDT и число месяцев. "
        "Сначала идут варианты с ростом от 10% и сделками на всех биржах каждый доступный месяц. "
        "Далее учитываем полный охват, меньшую просадку по закрытиям суток UTC, дни ниже пика, "
        "удержание с весами по USDT и рост. Худшие 30 суток измерены относительно начального "
        "капитала.",
        "",
        "| Вариант | Рост, % | Просадка, % | Дней ниже пика | Удержание, дни | 30 суток, % | "
        "Охват | Цель |",
        "|---|---:|---:|---:|---:|---:|---|---|",
    ]
    if document["stage"] == "xt":
        lines[2:2] = [
            "**Проверка чувствительности.** Для 443 дополнительных пар XT использованы "
            "правила из снимка 25.12.2026. Минимум количества неизвестен. Количество округлено "
            "вверх "
            "до шага от требуемой суммы. Историческая применимость этих правил не подтверждена.",
            "",
        ]

    def yes(b: bool) -> str:
        return "да" if b else "нет"

    for r in document["ranking"]:
        lines.append(
            f"| {r['config_id']} | {fmt(F(r['growth']))} | {fmt(F(r['dd']))} | {r['days_below']} | "
            f"{fmt(F(r['hold']))} | {fmt(F(r['worst_30d']))} | {yes(r['coverage'])} | "
            f"{yes(r['target'])} |"
        )
    if document.get("xt_selection"):
        lines += [
            "",
            "Для проверки XT выбраны " + ", ".join(document["xt_selection"]) + ". "
            "Для каждого профиля оставлены контроль 3% и четыре лучших варианта. "
            "Попадание в проверку само по себе не означает достижения цели.",
        ]
    lines += [
        "",
        "## Повторяемость проколов",
        "",
        "В каждом часу пары сгруппированы по предыдущим 30 суткам. Считаем возвраты "
        "на 10 000 реальных минутных свечей следующего часа. Метка требует минимум двух "
        "возвратов и строгого большинства среди пересечений в данном направлении. "
        "Порог 3% от Open, возврат к границе считается. Пропуски не добавляют свечей. "
        "Часы смены инструмента или номинала исключены из этой статистики. Минимум суммы заявки "
        "показан отдельно как характеристика условий торговли. Он не измеряет доступный объём.",
        "",
        "| Год | Сторона | Группа | Свечи | Возвраты | На 10 000 |",
        "|---|---|---|---:|---:|---:|",
    ]
    groups = {
        "flags": ["без метки", "с меткой"],
        "paths_0_1_2plus": ["P=0", "P=1", "P≥2"],
        "min_cost_band": ["нет минимума суммы или неизвестен", "до 1 USDT", "свыше 1 USDT"],
    }
    for r in document["diagnostics"]:
        direction = "вниз" if r["direction"] == "low_return" else "вверх"
        lines.append(
            f"| {r['year']} | {direction} | {groups[r['group']][r['value']]} | "
            f"{r['bars']} | {r['events']} | {fmt(F(r['per_10k']))} |"
        )
    if document.get("forward"):
        lines += [
            "",
            "## Проверка по времени",
            "",
            "В непрерывном двухлетнем расчёте выбор сделан по меньшему "
            "росту двух путей только за прошедшие месяцы. Проверены следующие шесть месяцев "
            "выбранной "
            "траектории с сохранёнными позициями. Это ретроспективная диагностика на тех же "
            "данных. "
            "Варианты XT заранее отобраны по всему периоду, поэтому для них такой проверки нет.",
            "",
            "| Обучение, мес. | Вариант | Рост за месяц, % | Следующие 6 месяцев, % в месяц |",
            "|---:|---|---:|---:|",
        ]
        for f in document["forward"]:
            lines.append(
                f"| {f['trained_months']} | {f['selected']} | {fmt(F(f['training']))} | "
                f"{fmt(F(f['next_six']))} |"
            )
    lines += [
        "",
        "## Сценарии и сделки",
        "",
        "Разница роста дана в процентных пунктах к указанному контролю. Диапазон получен "
        "исключением "
        "по одному блоку из трёх месяцев из среднего парных разностей. Сделки не пересчитывались. "
        "RP суммирует положительные закрытия после комиссий. Реализованный PnL включает убытки. "
        "BUY в течение 5 минут после поднятия сетки показывает быстрый вход. Это не "
        "доказательство ложного сигнала.",
    ]
    for cid, periods in document["cases"].items():
        lines += [
            "",
            "### " + cid,
            "",
            "| Сценарий | Рост, % | Контроль | Разница | Без блока | RP, USDT | Реализованный "
            "PnL, USDT | Сигналы бирж / глобальные | Доля RP локальных TP на проколах, % |",
            "|---|---:|---|---:|---|---:|---:|---:|---:|",
        ]
        for p, r in periods.items():
            c = r["comparison"]
            limits = " … ".join(fmt(F(v), True) for v in c["omit_three_month_block"])
            share = (
                fmt(F(r["wick_share_local_pct"])) if r["wick_share_local_pct"] is not None else "—"
            )
            lines.append(
                f"| {p} | {fmt(F(r['growth']))} | {c['control']} | "
                f"{fmt(F(c['change']['growth']), True)} | {limits} | "
                f"{fmt(F(r['realized_profit']))} | {fmt(F(r['realized_pnl']))} | {r['venue_tp']} "
                f"/ {r['global_tp']} | {share} |"
            )
        if not cid.endswith("-repeat"):
            lines += [
                "",
                "| Сценарий | Шаг % → сетки / уровни | Пик стоимости планируемых сеток, USDT | "
                "Отказы по средствам | Поднято | BUY до 5 мин |",
                "|---|---|---:|---:|---:|---:|",
            ]
            for p, r in periods.items():
                steps = ", ".join(
                    f"{s} → {n} / {r['cycle_level_counts'][s]}"
                    for s, n in sorted(r["cycle_step_counts"].items(), key=lambda a: int(a[0]))
                )
                uplift = r["grid_uplifts_v1"]
                lines.append(
                    f"| {p} | {steps} | {fmt(F(r['peak_planned_ladders']))} | "
                    f"{sum(r['funding_refusals'].values())} | {uplift['raised']} | "
                    f"{uplift['first_buy_within_5m']} |"
                )
        venues = sorted(periods[PERIODS[0]]["venues"])
        lines += [
            "",
            "| BUY / SELL (месяцы со сделками / доступные) | " + " | ".join(venues) + " |",
            "|---|" + "---:|" * len(venues),
        ]
        for p, r in periods.items():
            lines.append(
                f"| {p} | "
                + " | ".join(
                    f"{v['buy_count']} / {v['sell_count']} "
                    f"({v['active_months']}/{v['available_months']})"
                    for v in (r["venues"][k] for k in venues)
                )
                + " |"
            )
    return "\n".join(lines) + "\n"


def main(root: Path) -> None:
    meta = run.read_json(root / "adaptive.json")
    stage = meta["stage"]
    queue = Path(meta["queue"])
    a, b = (queue.with_name(queue.name + "-" + suffix) for suffix in ("a", "b"))
    current = load(root, stage)
    cases = current.copy()
    if stage != "a":
        cases.update(load(a, "a"))
    if stage == "xt":
        cases.update(load(b, "b"))
        require(meta["leaders"] == leaders(a, b), "incorrect XT controls")
    flags = meta["wick_features_v1"]
    receipt = run.read_json(Path(flags["path"]).with_name("receipt.json"))
    require(receipt["sha256"] == flags["sha256"], "wrong wick diagnostic cache")
    ranked = ranking(current if stage == "xt" else cases)
    document = dict(
        schema="grid-mr-adaptive-report-v1",
        stage=stage,
        results_sha256=run.sha256(root / "results.json"),
        a_sha256=run.sha256(a / "results.json"),
        diagnostics=diagnostics(receipt["counts"]),
        ranking=ranked,
        forward=forward(cases) if stage != "xt" else [],
        xt_selection=shortlist(ranked) if stage == "b" else [],
        cases={
            cid: {p: dict(current[cid, p], comparison=compare(cases, cid, p)) for p in PERIODS}
            for cid in sorted({cid for cid, _ in current})
        },
    )
    tmp = root / "adaptive-report.md.tmp"
    tmp.write_text(render(document))
    tmp.replace(root / "adaptive-report.md")
    run.write_json(root / "adaptive-report.json", document)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
