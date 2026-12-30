"""Paired P12/Q10 report using exact, audited balance frames from one packet at a time."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime
from fractions import Fraction as F
from html import escape
from pathlib import Path
from typing import Any

from scripts.delist_storage import packet_files
from scripts.research_accounting_output import require
from scripts.research_sweep import read_json, write_json
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_viewer_jobs import _raw_frames

Row = dict[str, Any]
DATES = (
    "2025-01-04",
    "2025-02-11",
    "2025-03-19",
    "2025-04-13",
    "2025-06-04",
    "2025-06-29",
    "2025-08-22",
    "2025-10-07",
    "2025-10-28",
    "2026-02-17",
    "2026-04-11",
    "2026-07-28",
)
JULY = ("2025-07-03", "2025-07-04")
AUDIT_COUNTS = (
    "fills",
    "buys",
    "sells",
    "unverified_old_buy",
    "observed_minimum_buy",
    "assumed",
    "changed_before_fill",
    "partial_sells",
    "step_residue_rebuys",
)
DELTA_FIELDS = (
    "rp",
    "fees",
    "spent_peak",
    "rp_pct",
    "holding_days",
    "drawdown_pct",
    "max_drawdown",
    "daily_close_drawdown",
    "worst_day_rp",
    "quote_used_peak",
    "spent",
    "stuck_spent",
    "buy_count",
    "sell_count",
    "venue_tp_signals",
    "venue_tp_completed",
    "global_tp_signals",
    "global_tp_completed",
)


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, UTC).date().isoformat()


def _case(row: Row, frames: dict[int, Row], kucoin: dict[str, F]) -> Row:
    months, peak = row["months"], F(row["spent_peak"])
    start = int(datetime(2026 - months // 12, 11, 1, tzinfo=UTC).timestamp()) * 1000
    end = int(datetime(2026, 11, 1, tzinfo=UTC).timestamp()) * 1000
    require(peak > 0 and len(frames) == row["days"] == (end - start) // DAY, "day count")
    rp = high = drawdown = spent_peak = F()
    daily: dict[str, F] = {}
    quote: dict[str, F] = {}
    for ms in range(start, end, DAY):
        d = _day(ms)
        require(ms in frames, "missing portfolio day")
        bar = frames[ms]
        current = F(bar["rp"][3])
        daily[d] = current - rp
        rp = current
        equity = F(bar["equity"][3])
        high = max(high, equity)
        drawdown = max(drawdown, high - equity)
        quote[d] = F(bar["quote_used"][1])
        spent_peak = max(spent_peak, F(bar["spent"][1]))
    require(rp == F(row["rp"]) and peak == spent_peak, "unmatched totals")
    require(drawdown <= F(row["max_drawdown"]), "invalid equity drawdown")
    require(set(kucoin) == set(JULY).intersection(daily), "missing KuCoin quote balance")
    venue_months = {
        k: sum(v[k] for v in row["venues"].values()) for k in ("active_months", "available_months")
    }
    worst = min(daily, key=daily.__getitem__)
    most = max(quote, key=quote.__getitem__)
    return dict(
        row,
        **venue_months,
        rp_pct=str(rp * 100 / months / peak),
        drawdown_pct=str(F(row["max_drawdown"]) * 100 / peak),
        daily_close_drawdown=str(drawdown),
        quote_used_peak=str(quote[most]),
        quote_used_date=most,
        july={d: {"portfolio": str(quote[d]), "kucoin": str(value)} for d, value in kucoin.items()},
        worst_day=worst,
        worst_day_rp=str(daily[worst]),
        selected_days={
            d: {"rp": str(daily[d]), "pct": str(daily[d] * 100 / peak)} for d in DATES if d in daily
        },
    )


def _packet(root: Path, rows: list[Row]) -> list[Row]:
    ids = {r["config_id"] for r in rows}
    totals: dict[str, dict[int, Row]] = defaultdict(dict)
    kucoin: dict[str, dict[str, F]] = defaultdict(dict)
    shm: dict[str, list[Row]] = defaultdict(list)
    signals: dict[str, list[tuple[int, int]]] = defaultdict(list)
    start = int(datetime(2025, 7, 3, tzinfo=UTC).timestamp()) * 1000
    hashes = {r["series_sha256"] for r in rows}
    require(len(hashes) == 1 and len(ids) == len(rows), "ambiguous packet")
    with packet_files(root / "runs" / rows[0]["packet"]) as folder:
        for frame in _raw_frames(verified(folder / "engine/series.bin", hashes.pop())):
            cid = frame["config_id"]
            if cid not in ids:
                continue
            if frame["kind"] == "balance_tp_start_v1":
                signals[cid].append((frame["timestamp_ms"], frame["scope_index"]))
            if frame["kind"] == "portfolio_phase_v1" and start <= frame["at"] < start + 2 * DAY:
                for fill, obs in zip(frame["fills"], frame["audit"], strict=True):
                    if fill[0] == "kucoin:SHM/USDT" and fill[1]:
                        shm[cid].append(
                            dict(
                                at_ms=frame["at"],
                                price=fill[2],
                                quantity=str(F(obs[2]) * int(obs[3])),
                                reserved_before=obs[8] if obs[0] == "grid" else None,
                            )
                        )
            if frame["kind"] != "balance_day_v1":
                continue
            # The C++ output sink expands quiet UTC days before packing.
            require(frame.get("repeat_buckets", 1) == 1, "unexpanded daily frame")
            cid, ms = frame["config_id"], frame["day_ms"]
            if frame["scope"] == "all":
                require(ms not in totals[cid], "duplicate portfolio day")
                totals[cid][ms] = dict(zip(METRICS, frame["ohlc"], strict=True))
            elif frame["scope"] == "venue:kucoin" and _day(ms) in JULY:
                require(_day(ms) not in kucoin[cid], "duplicate KuCoin day")
                kucoin[cid][_day(ms)] = F(frame["ohlc"][METRICS.index("quote_used")][1])
    results = []
    for row in rows:
        cid = row["config_id"]
        case = _case(row, totals[cid], kucoin[cid])
        case["shm_july_buys"] = shm[cid]
        case["signals"] = signals[cid]
        for k, glob in (("venue", False), ("global", True)):
            require(
                sum((scope == 0) == glob for _, scope in signals[cid]) == row[k + "_tp_signals"],
                "TP scope mismatch",
            )
        results.append(case)
    return results


def _compare(case: Row, base: Row) -> Row:
    for field in ("config_id", "months", "order", "mode", "processed_records"):
        require(case[field] == base[field], f"unmatched {field}")
    require(
        {k: v["available_months"] for k, v in case["venues"].items()}
        == {k: v["available_months"] for k, v in base["venues"].items()},
        "coverage mismatch",
    )
    changes = {k: str(F(case[k]) - F(base[k])) for k in DELTA_FIELDS}
    changes["matched_tp"] = str((Counter(case["signals"]) & Counter(base["signals"])).total())
    return changes


def _fmt(value: Any) -> str:
    return f"{float(F(value)):,.3f}".replace(",", " ").replace(".", ",")


def _table(headers: str, rows: list[list[Any]]) -> str:
    head = "".join(f"<th>{escape(s)}</th>" for s in headers.split("|"))
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>" for row in rows
    )
    return f"<div><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def _html(data: Row) -> str:
    cases = data["cases"]
    intro = """<!doctype html><html lang="ru"><meta charset="utf-8">
<title>GRID · Исторические правила</title>
<style>body{max-width:1320px;margin:2em auto;padding:0 1rem;font:16px system-ui;color:#173249}
div{overflow:auto}table{border-collapse:collapse;width:100%;font-size:.9rem}
td,th{padding:.5rem;text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
tr:nth-child(even){background:#eef5f7}th{background:#163d56;color:white}
summary{cursor:pointer;padding:.7rem;background:#dcefed;margin:.6em 0}</style>
<h1>GRID · Исторические правила для P12 и Q10</h1>
<p>P12 и Q10 рассчитаны отдельно. У каждой стратегии свои позиции, заявки, RP и пик spent.
B1 и B2 обозначают режимы учёта правил биржи.</p>
<p>Контроль воспроизводит опубликованные результаты с запретом новых входов при делистинге.
B1 учитывает датированные правила, до первого свидетельства сохраняет исходное допущение.
B2 дополнительно пропускает новые BUY в старом номинале с неподтверждённым минимумом.
Уже купленные монеты остаются в расчёте. B2 использует сведения о будущих обменах,
поэтому служит для проверки чувствительности результата. При торговле заранее знать
все будущие смены номинала невозможно. Оба периода заканчиваются 31 октября 2026 года UTC
и начинаются с пустого портфеля. Суммы указаны в USDT.</p>
<p>Средний месячный RP равен чистому результату закрытий после комиссий, делённому на число
месяцев и на одновременный пик spent за период. Изменение в процентных пунктах рассчитано
относительно контроля при том же порядке цен. Просадка Equity учитывает внутридневные точки.</p>"""
    parts = [
        intro,
        "<p>В обоих вариантах шаг сетки 5%, TP позиции 8%, биржи 5%, портфеля 2%. "
        "Глубина сетки P12 составляет 60%, Q10 — 50%. Рейтинг на 40 мест обновляется "
        "раз в час с резервом места для каждой биржи. Все 5 212 пар доступны на входе.</p>",
    ]
    if not data["final"]:
        parts.append("<p>Промежуточные результаты.</p>")
    for months in (24, 12):
        batch = [r for r in cases if r["months"] == months]
        if not batch:
            continue
        parts.append(f"<h2>{months} мес. с ноября {2026 - months // 12} года</h2>")
        parts.append(
            _table(
                "Стратегия|Порядок|Режим|RP|Пик spent|RP/мес., %|Δ, п. п.|"
                "Просадка, %|Удержание, дн.|Бирже-месяцы",
                [
                    [
                        r["label"],
                        r["order"],
                        r["policy"],
                        _fmt(r["rp"]),
                        _fmt(r["spent_peak"]),
                        _fmt(r["rp_pct"]),
                        _fmt(r["vs_control"]["rp_pct"]),
                        _fmt(r["drawdown_pct"]),
                        _fmt(r["holding_days"]),
                        f"{r['active_months']}/{r['available_months']}",
                    ]
                    for r in batch
                ],
            )
        )
        if data["final"]:
            changes = [r for r in batch if r["policy"] == "B2"]
            parts.append(
                "<h3>Эффект пропуска BUY в старом номинале</h3>"
                "<p>Изменения приведены для B2 относительно B1. Число BUY "
                "показывает исполнения в B1 при неподтверждённом старом минимуме. "
                "Разница итогов учитывает и последующие изменения торгового цикла.</p>"
            )
            parts.append(
                _table(
                    "Стратегия|Порядок|BUY в B1|Δ RP|Δ пик spent|"
                    "Δ доходность, п. п.|Δ удержание, дн.",
                    [
                        [
                            r["label"],
                            r["order"],
                            r["old_buys_b1"],
                            *[
                                _fmt(r["vs_b1"][key])
                                for key in ("rp", "spent_peak", "rp_pct", "holding_days")
                            ],
                        ]
                        for r in changes
                    ],
                )
            )
        parts.append(
            "<details><summary>Аудит исполнений B1 и B2</summary>"
            "<p>Старый BUY означает покупку в прежнем номинале с неподтверждённым "
            "минимумом. Минимум установлен, если известны шаг количества, минимальное "
            "количество и сумма. Допущение означает хотя бы одно неподтверждённое поле. "
            "Смена версии означает, что между выставлением и исполнением ордера "
            "обновлялись правила пары. Если шаг количества вырос, новый SELL включает "
            "все допустимые целые шаги. Остаток остаётся на балансе, его себестоимость "
            "входит в spent. Последний столбец показывает, сколько раз этот остаток "
            "вошёл в позицию при следующей покупке.</p>"
        )
        parts.append(
            _table(
                "Стратегия|Порядок|Режим|Исполнено|BUY|SELL|Старый BUY|"
                "BUY с известным минимумом|С допущением|Смена версии|"
                "SELL с остатком|BUY с остатком",
                [
                    [
                        r["label"],
                        r["order"],
                        r["policy"],
                        *[r["market_rules"].get(key, 0) for key in AUDIT_COUNTS],
                    ]
                    for r in batch
                    if "market_rules" in r
                ],
            )
        )
        parts.append("</details>")
        if months == 24:
            parts.append(
                "<h3>Пиковый резерв по BUY 3 и 4 июля 2025 года</h3>"
                "<p>quote_used отражает действующие заявки. Пики портфеля и KuCoin "
                "могут приходиться на разные минуты. Они включают все пары, включая "
                "SHM при наличии его заявок. Минимум в старом номинале SHM не подтверждён. "
                "Последние две колонки показывают количество исполненных BUY по SHM за эти "
                "два дня и наибольший зафиксированный резерв его сетки перед исполнением уровня. "
                "Без исполнения значение резерва по этой паре из журнала сделок не выводится.</p>"
                '<p>KuCoin подтвердил <a href="https://www.kucoin.com/announcement/'
                'en-kucoin-has-completed-the-token-split-of-shardeum-shm">обмен 1 к 240</a> '
                'в ноябре 2025 года. В <a href="https://www.kucoin.com/announcement/'
                'en-kucoin-will-adjust-the-tick-size-for-certain-spot-trading-pairs-20260605">'
                'объявлении за июнь 2026 года</a> '
                "указан минимум 1 000 SHM, применимый к новому номиналу.</p>"
            )
            parts.append(
                _table(
                    "Стратегия|Порядок|Режим|03.07 все|03.07 KuCoin|04.07 все|04.07 KuCoin|"
                    "BUY SHM|Резерв SHM",
                    [
                        [
                            r["label"],
                            r["order"],
                            r["policy"],
                            *[_fmt(r["july"][d][v]) for d in JULY for v in ("portfolio", "kucoin")],
                            len(r["shm_july_buys"]),
                            _fmt(
                                max(
                                    F(o["reserved_before"])
                                    for o in r["shm_july_buys"]
                                    if o["reserved_before"]
                                )
                            )
                            if any(o["reserved_before"] for o in r["shm_july_buys"])
                            else "—",
                        ]
                        for r in batch
                    ],
                )
            )
        for label, order in sorted({(r["label"], r["order"]) for r in batch}):
            group = [r for r in batch if (r["label"], r["order"]) == (label, order)]
            parts.append(
                f"<details><summary>{escape(label)} · {escape(order)} · "
                "Просадки, TP, сделки и дневной RP</summary>"
            )
            parts.append(
                _table(
                    "Режим|Худший день|RP за день|Просадка Equity|По закрытиям дней|"
                    "Пик quote_used|Дата пика|Биржевые TP¹|Глобальные TP¹|"
                    "Совпали время и область сигнала с контролем|Комиссии",
                    [
                        [
                            r["policy"],
                            r["worst_day"],
                            _fmt(r["worst_day_rp"]),
                            _fmt(r["max_drawdown"]),
                            _fmt(r["daily_close_drawdown"]),
                            _fmt(r["quote_used_peak"]),
                            r["quote_used_date"],
                            *[
                                f"{r[k + '_tp_completed']}/{r[k + '_tp_signals']}"
                                for k in ("venue", "global")
                            ],
                            r["vs_control"]["matched_tp"],
                            _fmt(r["fees"]),
                        ]
                        for r in group
                    ],
                )
            )
            parts.append(
                "<p>¹ Завершённые выходы / сигналы TP. "
                "Активный месяц содержит хотя бы одну сделку.</p>"
            )
            parts.append(
                _table(
                    "Биржа|Режим|BUY|SELL|Активные месяцы|Месяцы с данными",
                    [
                        [
                            v,
                            r["policy"],
                            *(
                                r["venues"][v][key]
                                for key in (
                                    "buy_count",
                                    "sell_count",
                                    "active_months",
                                    "available_months",
                                )
                            ),
                        ]
                        for v in sorted(group[0]["venues"])
                        for r in group
                    ],
                )
            )
            parts.append(
                _table(
                    "День UTC|" + "|".join(f"{r['policy']} RP|% пика spent" for r in group),
                    [
                        [d, *[_fmt(r["selected_days"][d][k]) for r in group for k in ("rp", "pct")]]
                        for d in group[0]["selected_days"]
                    ],
                )
            )
            parts.append("</details>")
    parts.append(
        "<h2>Покрытие правил</h2><p>Датированные поля применяются внутри одного номинала. "
        "Для объявленных диапазонов времени использована верхняя граница окна. "
        "История правил неполная. Минуты посчитаны отдельно по каждой паре. "
        "Наличие датированного поля у пары не означает, что известны все три "
        "условия минимального BUY на каждую дату.</p>"
    )
    parts.append(
        _table(
            "Биржа|Мес.|Пар|Есть данные|Есть датированные поля|"
            "Минут с допущением о минимуме|Всего минут|Минут запрета B2",
            [
                [
                    v,
                    n,
                    *(
                        f"{c[k]:,}".replace(",", " ")
                        for k in (
                            "pairs",
                            "pairs_with_rows",
                            "pairs_with_dated_terms",
                            "rows_with_assumed_minimum",
                            "rows",
                            "rows_blocked_b2",
                        )
                    ),
                ]
                for v, periods in sorted(data["coverage"].items())
                for n, c in periods.items()
            ],
        )
    )
    return "\n".join(parts) + "</html>\n"


def report(root: Path, results: list[Row], final: bool = True) -> None:
    from scripts.run_market_rules import PARENT, POLICIES, controls

    reference = controls()
    expected = {(p, label, m) for p, label in reference for m in POLICIES}
    actual = {(r["period"], r["label"], r["policy"]) for r in results}
    require(
        len(actual) == len(results) and actual <= expected and (not final or expected == actual),
        "missing or duplicate rules comparison",
    )
    grouped: dict[str, list[Row]] = defaultdict(list)
    for period, label in sorted({(p, label) for p, label, _ in actual}):
        row = reference[period, label]
        grouped[row["packet"]].append(dict(row, policy="Контроль"))
    for row in results:
        grouped[row["packet"]].append(row)
    cases = []
    for rows in grouped.values():
        cases.extend(_packet(PARENT if rows[0]["policy"] == "Контроль" else root, rows))
    prior = {(r["period"], r["label"]): r for r in cases if r["policy"] == "Контроль"}
    b1 = {(r["period"], r["label"]): r for r in cases if r["policy"] == "B1"}
    for r in cases:
        r["vs_control"] = _compare(r, prior[r["period"], r["label"]])
        if r["policy"] == "B2" and (r["period"], r["label"]) in b1:
            other = b1[r["period"], r["label"]]
            r["vs_b1"] = _compare(r, other)
            r["old_buys_b1"] = other["market_rules"].get("unverified_old_buy", 0)
    cases.sort(
        key=lambda r: (-r["months"], r["label"], r["order"], r["policy"] != "Контроль", r["policy"])
    )
    for case in cases:
        del case["signals"]
    calendar = read_json(root / "calendar.json")
    audit = read_json(verified(root / "rule-coverage.json", calendar["coverage_sha256"]))
    data = dict(
        final=final,
        cases=cases,
        coverage=audit["coverage"],
        notices=audit["notices"],
        coverage_sha256=calendar["coverage_sha256"],
    )
    html = _html(data)
    write_json(root / "comparison.json", data)
    tmp = root / "report.html.tmp"
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(root / "report.html")
