"""Compare each one-day SELL review and each separate depth change to its signal-only control."""

from __future__ import annotations

import argparse
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _verified_results
from scripts.results_accounting import verified
from scripts.results_gallery import uid
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_day_review import ARMS, FLAG, PARENT, PARENT_SHA, SCHEMA
from scripts.run_tp_fast import BASES
from scripts.run_tp_minute import freeze
from scripts.top_cadence_report import atomic_text
from scripts.tp_exit_reprice_report import md_row
from scripts.tp_fast_bayes import posterior
from scripts.tp_fast_metrics import episode_stats
from scripts.tp_fast_report import (
    BASE_NAMES,
    historical,
    original_frame,
    probability_percent,
    publish_gallery,
    signed_episodes,
    table,
)
from scripts.tp_leaders_report import ranking
from scripts.tp_minute_report import analyze, coverage, fmt
from scripts.venue_seats_report import VENUES

Row = dict[str, Any]
Panel = dict[str, dict[str, Row]]


def title(label: str) -> str:
    base, mode = label.split("/")
    return (
        BASE_NAMES[base]
        + " · "
        + {
            "signal": "только на сигнале, глубина 60%",
            "day": "одна проверка через сутки, глубина 60%",
            "depth": "только на сигнале, глубина 50%",
        }[mode]
    )


def audit(root: Path) -> tuple[Panel, Row]:
    pub = run.read_json(root / "publication.json")
    st = run.read_json(verified(root / "study.json", pub["study_sha256"]))
    evidence = run.read_json(verified(Path(st["validation"]["path"]), st["validation"]["sha256"]))
    require(
        pub["status"] == evidence["status"] == "VERIFIED"
        and pub["schema"] == SCHEMA
        and pub["parent"] == st["parent"]
        and pub["parent"]["sha256"] == PARENT_SHA
        and pub["cases"] == pub["total_cases"] == 16
        and not pub["reused_controls"]
        and st["binary"]["sha256"] == evidence["binary_sha256"]
        and set(pub["groups"]) == {f"{arm}/{o}" for arm in ARMS for o in ORDERS},
        "incomplete one-day review study",
    )
    cases: Panel = {}
    cover = coverage()
    matched = 0
    for key, sha in sorted(pub["groups"].items()):
        family, policy, order = key.split("/")
        day = family.endswith("-day")
        stage = root / "runs" / key
        stamp = run.read_json(verified(stage / "verified.json", sha))
        cfgs = st["configs"][family + "/" + policy]
        ex = stamp["execution"]
        require(
            stamp["identity"]
            == dict(study=pub["study_sha256"], scenario=key, first=0, end=len(cfgs))
            and stamp["records"] == st["records"]
            and stamp["cases"] == len(cfgs)
            and ex["binary_sha256"] == st["binary"]["sha256"]
            and ex["exit_code"] == 0
            and not ex["cancelled"]
            and not ex["resource_error"],
            "incorrect execution identity",
        )
        engine = Path(ex["result_dir"])
        plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
        ref = st["references"][family + "/" + order]
        expected = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
        require(
            type(plan["resume"]) is bool
            and plan
            == dict(expected, configurations=cfgs, output_dir=str(engine), resume=plan["resume"]),
            "group plan differs from the frozen experiment",
        )
        sm = run.read_json(verified(engine / "summary.json", ex["summary_sha256"]))
        require(
            sm["intraminute_order_v1"] == order.upper()
            and sm.get(FLAG, False) == day
            and sm["reprice_sell_on_scope_tp_v1"]
            and sm["record_exit_episodes_v1"]
            and sm["execution_model"] == "limit_orders_v1"
            and sm["audit"]["source_sha256_verified"]
            and not any(
                sm.get(k)
                for k in (
                    "pending_sell_reprice_minutes_v1",
                    "hourly_pending_sell_reprice_v1",
                    "reprice_on_each_observation_v1",
                )
            ),
            "wrong native SELL policy",
        )
        bindings = read_binary(stage / "results.bin", stamp["results_sha256"])
        frames = _verified_results(
            dict(sm, statistics_calendar_scope="venue_own_observed_span_v1"),
            cfgs,
            plan["sources"],
            full_history=False,
            expected_records=st["records"],
            statistics_required=True,
            binary_sha256=ex["binary_sha256"],
            result_dir=engine,
        )
        for cfg, frame in zip(cfgs, frames, strict=True):
            cid = cfg["id"]
            base = next(k for k, v in BASES.items() if cid.removesuffix("-d50") == v)
            depth = cfg["grid_depth_pct"] == "50"
            require(
                bindings[cid]
                == dict(
                    config_id=cid, trade_hash=frame["trade_hash"], pairs=frame["pair_fingerprint"]
                )
                and (not depth or not day)
                and F(frame["grid_depth_pct"]) == (50 if depth else 60)
                and frame["portfolio_selection"]["top_k"] == cfg["portfolio_selection_v1"]["top_k"]
                and bool(frame["portfolio_selection"].get("one_per_venue")) == (family[0] == "D"),
                "different configuration or financial binding",
            )
            mode = "day" if day else "depth" if depth else "signal"
            if mode == "signal":
                parent = st["controls"][family + "/" + order]
                before = original_frame(Path(parent["path"]), parent["sha256"], cid)
                financial = dict(frame, aggregate_cycles=dict(frame["aggregate_cycles"]))
                if "tp_exit_episodes_v1" not in before["aggregate_cycles"]:
                    del financial["aggregate_cycles"]["tp_exit_episodes_v1"]
                require(financial == before, f"archived control differs for {base}/{order}")
                matched += 1
            events, by_scope = signed_episodes(frame, sm["venue_order"], *st["window"])
            row = analyze(frame, cover, family[0], policy, fresh=True, additional_review=day)
            wait = row["wait"]["total"]
            if day:
                # Each original position can use at most one review per scope signal.
                # A takeover is a new signal, even when it inherits a resting SELL.
                eligible = sum(
                    e["original"]
                    for e in events
                    if e["original"]
                    and (st["window"][1] if e["remaining"] else e["last_fill_ms"]) - e["start_ms"]
                    >= 86_400_000
                )
                require(
                    wait["periodic_replacements"] <= eligible,
                    "more one-day replacements than eligible signalled positions",
                )
            waiting_ms = F(wait["filled_cost_ms"]) + F(wait["open_cost_ms"])
            occupied_ms = F(row["event_principal_minutes"]) * 60_000
            require(
                0 <= waiting_ms <= occupied_ms and occupied_ms > 0,
                "pending exits exceed total inventory holding time",
            )
            # Only the trailing gap after the position's last observed minute is identified.
            end_minute = st["window"][1] // 60_000
            end_positions = frame["portfolio_selection"]["end_positions"]
            trailing_minutes = sum(
                (
                    F(p["cost"]) * (end_minute - 1 - p["last_mark_ms"] // 60_000)
                    for p in end_positions
                ),
                F(),
            )
            require(
                0 <= trailing_minutes * 60_000 <= occupied_ms,
                "unobserved ending interval exceeds holding time",
            )
            row.update(
                record=uid(root.name, key, cid),
                exit_wait_share_pct=str(100 * waiting_ms / occupied_ms),
                trailing_gap_holding_days=str(trailing_minutes / F(row["principal"]) / 1440),
                episodes=events,
                episode_stats=by_scope,
                venue_episodes=episode_stats([e for e in events if e["scope"] != "total"]),
            )
            dest = cases.setdefault(base + "/" + mode, {})
            require(order not in dest, "duplicate trajectory")
            dest[order] = row
    require(
        matched == 6 and len(cases) == 8 and all(set(p) == set(ORDERS) for p in cases.values()),
        "incomplete matched experiment",
    )
    return cases, cover


def reports(root: Path, cases: Panel, cover: Row) -> None:
    archive, full = historical(root, parent=PARENT, parent_sha=PARENT_SHA)
    history = archive["paired_two_year"]
    ranks = ranking(cases)
    parents = {k: (None if k.endswith("/signal") else k.split("/")[0] + "/signal") for k in cases}
    bayes = {str(n): posterior(cases, cover["months"], n, references=parents) for n in (3, 6)}
    lines = [
        "# LIMIT SELL после общего TP",
        "",
        "1 ноября 2024 — 31 октября 2026 UTC. Пустой старт, 5 212 спотовых пар семи бирж. "
        "Каждая траектория обработала 2 849 453 500 записей. В парных результатах первым идёт "
        "O→H→L→C, вторым O→L→H→C. Средний месячный RP равен 100 × суммарный чистый результат "
        "закрытий / 24 / пик одновременного spent за весь период. В RP учтены обе комиссии.",
        "",
        "На сигнале TP отменяются покупки и выставляется LIMIT SELL по свежей цене с учётом "
        "правил пары. В суточном варианте только у оставшейся позиции первая свежая котировка "
        "спустя 24 часа сначала проверяет старый SELL. При необходимости меняем его цену один раз. "
        "Новый глобальный TP начинает отсчёт заново. Совпадение с лимитом сделку не создаёт. "
        "Каждое изменение глубины проверено отдельно при выходе только на сигнале.",
        "",
        f"До эксперимента в архиве {archive['trajectories']} траекторий из {archive['studies']} "
        f"исследований. Сопоставимы {len(history)} двухлетних пар сценариев на том же составе. "
        f"В {len(full)} из них сделки шли во все 150 доступных бирже-месяцев. Повторные контроли "
        "входят в число сравнений. Шесть текущих контрольных траекторий совпали с исходными "
        "финансовыми полями, помесячными результатами и хешами сделок.",
        "",
    ] + table(
        "Вариант",
        "Средний RP в месяц, %",
        "Удержание на вложенную единицу, сутки",
        "Активных бирже-месяцев из 150",
        "Наибольшая доля средств × время, %",
        "Карточки",
    )
    for ranked in ranks:
        label = ranked["label"]
        a, b = (cases[label][o] for o in ORDERS)
        links = " / ".join(
            f"[{o.upper()}](http://127.0.0.1:8888/module1/backtesting/?record={cases[label][o]['record']})"
            for o in ORDERS
        )
        lines.append(
            md_row(
                title(label),
                f"{fmt(a['money']['pct'])} / {fmt(b['money']['pct'])}",
                f"{fmt(a['days'])} / {fmt(b['days'])}",
                f"{a['coverage']} / {b['coverage']}",
                " / ".join(f"{VENUES[r['largest']]} {fmt(r['largest_share'])}" for r in (a, b)),
                links,
            )
        )
    lines += ["", "## Эффект одного изменения", ""] + table(
        "Изменение",
        "Δ RP, п.п.",
        "Δ удержания, сутки",
        "Доля выборок с ростом RP в обоих порядках, % (3 / 6 мес.)",
        "95% интервал меньшего парного изменения, п.п. (3 / 6 мес.)",
    )
    for key, parent in parents.items():
        if parent is None:
            continue
        d = [(cases[key][o], cases[parent][o]) for o in ORDERS]
        sims = [bayes[str(n)]["rows"][key] for n in (3, 6)]
        lines.append(
            md_row(
                title(key),
                " / ".join(fmt(F(x["money"]["pct"]) - F(y["money"]["pct"])) for x, y in d),
                " / ".join(fmt(F(x["days"]) - F(y["days"])) for x, y in d),
                " / ".join(
                    fmt(100 * s["improvement_draws"] / bayes[str(n)]["draws"], 1)
                    for s, n in zip(sims, (3, 6), strict=True)
                ),
                " / ".join(
                    f"[{fmt(s['delta_interval_pp'][0])}, {fmt(s['delta_interval_pp'][2])}]"
                    for s in sims
                ),
            )
        )
    lines += ["", "## Цель 10% при разных весах периодов", ""] + table(
        "Вариант",
        "Доля выборок с RP ≥10% в обоих порядках, % (3 / 6 мес.)",
        "95% интервал меньшего RP, % (3 / 6 мес.)",
    )
    for label in sorted(cases):
        sims = [bayes[str(n)] for n in (3, 6)]
        lines.append(
            md_row(
                title(label),
                " / ".join(
                    probability_percent(sim["rows"][label]["target_draws"], sim["draws"])
                    for sim in sims
                ),
                " / ".join(
                    f"[{fmt(sim['rows'][label]['rp_interval_pct'][0])}, "
                    f"{fmt(sim['rows'][label]['rp_interval_pct'][2])}]"
                    for sim in sims
                ),
            )
        )
    lines += [
        "",
        "Для байесовского бутстрэпа сохраняется общий порядок месяцев в блоках по три "
        "или шесть месяцев. Одни веса Дирихле применяются к обоим порядкам цен и их парным "
        "контролям. Каждый вариант использует свой фактический двухлетний пик spent. Результат "
        "описывает чувствительность к весу наблюдавшихся периодов. Отдельной будущей выборки нет.",
        "",
        "## Сигналы, исполнения и остатки",
        "",
    ] + table(
        "Вариант",
        "Порядок",
        "Биржевые / глобальные сигналы",
        "Суточные замены SELL",
        "Доля средств × время после сигнала TP, %",
        "Завершённые биржевые выходы",
        "Из них ≥24 часов",
        "Открытые биржевые выходы на конец",
        "RP / 24",
        "Пик spent",
        "spent на конец",
        "Из открытых без цены в последнюю минуту",
        "Сутки удержания на вложенную единицу после последней минуты с ценой",
    )
    for label, paths in sorted(cases.items()):
        for o in ORDERS:
            row = paths[o]
            completed = [
                e
                for e in row["episodes"]
                if e["scope"] != "total" and e["original"] and not e["remaining"]
            ]
            lines.append(
                md_row(
                    title(label),
                    o.upper(),
                    f"{row['venue_tp']} / {row['global_tp']}",
                    row["wait"]["total"]["periodic_replacements"],
                    fmt(row["exit_wait_share_pct"]),
                    len(completed),
                    sum(e["last_fill_ms"] - e["start_ms"] >= 86_400_000 for e in completed),
                    row["venue_episodes"]["unfinished"],
                    fmt(row["money"]["mean_rp"]),
                    fmt(row["money"]["peak_spent"]),
                    fmt(row["spent"]),
                    f"{row['stale']} / {row['open']}",
                    fmt(row["trailing_gap_holding_days"]),
                )
            )
    lines += [
        "",
        "Доля после сигнала учитывает время с первого биржевого или глобального TP "
        "до исполнения SELL либо конца истории, взвешенное по себестоимости. При переходе "
        "от биржевого к глобальному TP одна позиция учитывается один раз.",
        "",
        "## Устойчивость по годам",
        "",
    ] + table(
        "Вариант",
        "Порядок",
        "Ноябрь 2024 — октябрь 2025, % в месяц",
        "Ноябрь 2025 — октябрь 2026, % в месяц",
    )
    for label, paths in sorted(cases.items()):
        for o in ORDERS:
            money = paths[o]["money"]
            amounts = [F(m[1]) for m in money["monthly"]]
            halves = [
                100 * sum(amounts[i : i + 12], F()) / (12 * F(money["peak_spent"])) for i in (0, 12)
            ]
            require(sum(halves) / 2 == F(money["pct"]), "year contributions do not match period RP")
            lines.append(md_row(title(label), o.upper(), *(fmt(x) for x in halves)))
    lines += [
        "",
        "Оба года используют один и тот же двухлетний пик spent. Позиции переносятся "
        "между годами без повторного старта.",
    ]
    lines += [
        "",
        "## Сравнение опубликованных исследований",
        "",
        "Для разных периодов и составов приведён лучший результат по меньшему из двух порядков. "
        "В двухлетний выбор лидеров вошли только сопоставимые результаты.",
        "",
    ] + table(
        "Период и число пар",
        "Исследование",
        "Сценарий",
        "Конфигурация",
        "Средний RP, % (OHLC / OLHC)",
    )
    for cohort, h in sorted(archive["best_by_window_roster"].items()):
        lines.append(
            md_row(
                cohort,
                h["study"],
                h["scenario"],
                h["id"],
                " / ".join(fmt(h["orders"][o]["rp_pct"]) for o in ORDERS),
            )
        )
    crossed = [h for h in history if any(F(v["rp_pct"]) >= 10 for v in h["orders"].values())]
    if crossed:
        lines += [
            "",
            "### Прежние двухлетние результаты с RP ≥10% хотя бы в одном порядке",
            "",
        ] + table(
            "Сценарий",
            "Конфигурация",
            "Средний RP, % (OHLC / OLHC)",
            "Активные бирже-месяцы (OHLC / OLHC)",
        )
        for h in crossed:
            lines.append(
                md_row(
                    h["scenario"],
                    h["id"],
                    " / ".join(fmt(h["orders"][o]["rp_pct"]) for o in ORDERS),
                    " / ".join(str(h["orders"][o]["active"]) for o in ORDERS),
                )
            )
    lines += ["", "## Двухлетние результаты с полным покрытием бирж до этого опыта", ""] + table(
        "Исследование",
        "Сценарий",
        "Конфигурация",
        "Средний RP, % (OHLC / OLHC)",
        "Удержание, сутки (OHLC / OLHC)",
    )
    for h in full:
        lines.append(
            md_row(
                h["study"],
                h["scenario"],
                h["id"],
                " / ".join(fmt(h["orders"][o]["rp_pct"]) for o in ORDERS),
                " / ".join(fmt(h["days"][o]) for o in ORDERS),
            )
        )
    eligible = [item for item in ranks if item["active"] == 150]
    best_holding = eligible[0]
    best_rp = max(eligible, key=lambda r: F(r["rp"]))
    lines += [
        "",
        "## Выбор по двум годам",
        "",
        f"Среди восьми проверенных вариантов по согласованному порядку выбора первым идёт "
        f"«{title(best_holding['label'])}». Средства заняты до {fmt(best_holding['days'])} суток "
        f"в среднем по стоимости в худшем из порядков цен. Сделки есть во всех 150 доступных "
        f"бирже-месяцах. Наибольший меньший RP при таком покрытии у варианта "
        f"«{title(best_rp['label'])}» — {fmt(best_rp['rp'])}% в месяц.",
        "",
        f"Цели по RP сразу в двух порядках достигли {sum(F(h['rp_floor']) >= 10 for h in history)} "
        f"сопоставимых архивных сравнений и {sum(F(r['rp']) >= 10 for r in ranks)} "
        "вариантов этой проверки.",
        "",
        "Следующая отдельная проверка для модели с местами биржам — снизить исходный TP монеты "
        "с 8% до 7%. Это меняет длительность ожидания индивидуальных закрытий до общего сигнала. "
        "Сравнивать следует чистый RP на двухлетний пик spent, время удержания с открытыми "
        "остатками и активность всех бирж в те же месяцы.",
    ]
    venue_lines = [
        "# Сделки по биржам",
        "",
        "Критерий активности — хотя бы один BUY или SELL в месяце с данными этой биржи. "
        "Удержание портфеля включает фактическое время открытых остатков до конца истории. "
        "Биржевые разрезы времени рассчитаны по календарным минутам.",
        "",
    ] + table(
        "Вариант",
        "Порядок",
        "Биржа",
        "Месяцы со сделкой / с данными",
        "BUY",
        "SELL",
        "RP",
        "Удержание вложенных средств, сутки",
        "Доля средств × время, %",
    )
    monthly = ["", "## По месяцам", ""] + table(
        "Вариант", "Порядок", "Биржа", "Месяц UTC", "Число записей", "BUY", "SELL", "Чистый RP"
    )
    for key, paths in sorted(cases.items()):
        for o in ORDERS:
            for v, s in sorted(paths[o]["venues"].items()):
                venue_lines.append(
                    md_row(
                        title(key),
                        o.upper(),
                        VENUES[v],
                        f"{s['active']} / {s['available']}",
                        s["buys"],
                        s["sells"],
                        fmt(s["rp"]),
                        fmt(s["days"]),
                        fmt(s["share"]),
                    )
                )
                for m, (records, b, sells, rp) in zip(cover["months"], s["months"], strict=True):
                    monthly.append(
                        md_row(title(key), o.upper(), VENUES[v], m, records, b, sells, fmt(rp))
                    )
    atomic_text(root / "RESULTS.md", "\n".join(lines + [""]))
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(venue_lines + monthly + [""]))
    save_binary(
        root / "comparison.bin",
        dict(
            rows=cases,
            ranking=ranks,
            months=cover["months"],
            archive=run.read_json(root / "historical-comparison.json"),
            historical_full_coverage=full,
            bayesian_block_bootstrap=bayes,
            control_matches=6,
        ),
    )
    freeze(
        root / "report-receipt.json",
        dict(
            status="VERIFIED",
            trajectories=16,
            fresh=16,
            reused=0,
            publication_sha256=run.sha256(root / "publication.json"),
            files={
                n: run.sha256(root / n)
                for n in ("RESULTS.md", "EXCHANGE_TRADES.md", "comparison.bin")
            },
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--publish-gallery", action="store_true")
    args = parser.parse_args()
    panel, cover = audit(args.root)
    reports(args.root, panel, cover)
    if args.publish_gallery:
        publish_gallery(args.root, panel)
