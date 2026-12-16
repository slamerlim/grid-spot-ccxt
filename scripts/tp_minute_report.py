"""Reconcile the paired venue-TP thresholds and one-minute LIMIT repricing study."""

from __future__ import annotations

import argparse
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import financial_rows, require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.results_gallery import uid
from scripts.run_global_tp_release import (
    EXPECTED,
    ORDERS,
    WINDOWS,
    read_binary,
    save_binary,
    summarize,
)
from scripts.run_tp_exit_repricing import PARENTS, SEATS
from scripts.run_tp_minute import FAMILIES, PARENT_SHA, POLICIES, REVIEW_MINUTES
from scripts.run_venue_seats import PARENT as COVERAGE_ROOT
from scripts.top_cadence_report import atomic_text
from scripts.tp_exit_reprice_report import md_row
from scripts.venue_seats_report import VENUES, summarize_frame

Row = dict[str, Any]
Panel = dict[tuple[str, int, str, str], Row]
THRESHOLDS = (4, 5, 6)
MODES = {"signal": "На сигнале", "minute": "На сигнале и раз в минуту"}
COST_KEYS = ("filled_cost", "filled_cost_ms", "open_cost", "open_cost_ms")
COUNT_KEYS = ("filled_positions", "open_positions", "periodic_replacements")


def wait_metrics(raw: Row) -> dict[str, F | None]:
    require(set(raw) == set(COST_KEYS + COUNT_KEYS), "incomplete SELL waiting counters")
    require(all(type(raw[k]) is int and raw[k] >= 0 for k in COUNT_KEYS), "invalid SELL counts")
    require(all(F(raw[k]) >= 0 for k in COST_KEYS), "invalid waiting cost")
    out: dict[str, F | None] = {}
    for side in ("filled", "open"):
        cost, time = F(raw[side + "_cost"]), F(raw[side + "_cost_ms"])
        require(
            bool(cost) == bool(raw[side + "_positions"]) and (bool(cost) or not time),
            "SELL waiting time has no principal",
        )
        out[side + "_minutes"] = time / cost / 60_000 if cost else None
    total = F(raw["filled_cost"]) + F(raw["open_cost"])
    out["open_pct"] = F(raw["open_cost"]) * 100 / total if total else None
    return out


def coverage(daily: Row | None = None) -> Row:
    pub = run.read_json(verified(SEATS / "publication.json", PARENTS[SEATS]))
    s = run.read_json(verified(SEATS / "study.json", pub["files"]["study.json"]))
    c: Row = read_binary(COVERAGE_ROOT / "availability.bin", s["coverage"])
    require(
        set(c["venues"]) == set(VENUES)
        and len(c["months"]) == 24
        and sum(r[0] > 0 for seq in c["venues"].values() for r in seq) == 150,
        "incorrect study coverage",
    )
    if daily is not None:
        days = read_binary(Path(daily["path"]), daily["sha256"])
        require(
            days["months"] == c["months"] and set(days["records"]) == set(VENUES),
            "daily source coverage differs from the monthly archive",
        )
        masks = []
        for i, _ in enumerate(c["months"]):
            month = []
            for v in VENUES:
                counts = days["records"][v][i]
                require(
                    sum(counts) == c["venues"][v][i][0], "daily and monthly input counts differ"
                )
                month.append(sum(1 << d for d, n in enumerate(counts) if n))
            masks.append(month)
        c["observed_day_masks"] = masks
    return c


def analyze(
    frame: Row, cover: Row, arm: str, policy: str, *, fresh: bool, additional_review: bool = False
) -> Row:
    review_minutes = REVIEW_MINUTES[policy]
    totals, months = financial_rows(frame)
    binding = dict(
        config_id=frame["id"], trade_hash=frame["trade_hash"], pairs=frame["pair_fingerprint"]
    )
    money = summarize(totals["total"], months["total"], binding, "continuous")
    obs = summarize_frame(frame, money, cover, release=arm == "D")
    require(obs["possible"] == 150, "venue observations differ")
    cyc = frame["aggregate_cycles"]
    signals = cyc["monthly_tp_signals_v1"]
    starts = [x[0] for x in months["total"]]
    require(
        len(dict(signals)) == len(signals)
        and set(dict(signals)) <= set(starts)
        and all(
            len(counts) == 8 and all(type(n) is int and n >= 0 for n in counts)
            for _, counts in signals
        ),
        "unbound aggregate signals",
    )
    wait = cyc.get("tp_sell_wait_v1")
    require((wait is not None) == fresh, "unexpected waiting observation coverage")
    if fresh:
        require(
            wait is not None and set(wait["venues"]) == set(VENUES),
            "missing venue SELL waiting scope",
        )
        scopes = {"total": obs, **obs["venues"]}
        for k, raw in {"total": wait["total"], **wait["venues"]}.items():
            wait_metrics(raw)
            require(
                raw["open_positions"] <= scopes[k]["open"]
                and F(raw["open_cost"]) <= F(scopes[k]["spent"])
                and raw["filled_positions"]
                <= (money["sells"] if k == "total" else scopes[k]["sells"])
                and (additional_review or review_minutes > 0 or raw["periodic_replacements"] == 0),
                "waiting counters disagree with trading",
            )
        for field in COST_KEYS + COUNT_KEYS:
            require(
                sum(F(v[field]) for v in wait["venues"].values()) == F(wait["total"][field]),
                "portfolio wait differs from venues",
            )
    return dict(
        **obs,
        id=frame["id"],
        profit=frame["performance"]["total"]["overall"]["net_profit_closed"],
        pnl=frame["total"]["total_pnl"],
        signals=signals,
        wait=wait,
        global_tp=sum(x[0] for _, x in signals),
        venue_tp=sum(sum(x[1:]) for _, x in signals),
    )


def audit(root: Path) -> tuple[Panel, Row]:
    pub = run.read_json(root / "publication.json")
    study = run.read_json(verified(root / "study.json", pub["study_sha256"]))
    parent = Path(pub["parent"]["path"])
    old = run.read_json(verified(parent, PARENT_SHA))
    old_study = run.read_json(verified(parent.parent / "study.json", old["study_sha256"]))
    keys = {f"{a}/{p}/{o}" for a in FAMILIES for p in POLICIES for o in ORDERS}
    require(
        pub["schema"] == "grid-tp-minute-results-v1"
        and pub["status"] == old["status"] == "VERIFIED"
        and pub["cases"] == 20
        and pub["total_cases"] == 24
        and set(pub["groups"]) == keys
        and pub["parent"] == study["parent"]
        and pub["parent"]["sha256"] == PARENT_SHA
        and study["reused_controls"] == pub["reused_controls"]
        and set(pub["reused_controls"]) == {f"{a}/signal/{o}" for a in FAMILIES for o in ORDERS}
        and study["window"] == old_study["window"] == list(WINDOWS["continuous"]),
        "unverified experiment or incomplete paired roster",
    )
    cover = coverage()
    cases: Panel = {}
    for fresh in (False, True):
        for key in sorted(pub["groups"] if fresh else pub["reused_controls"]):
            a, p, order = key.split("/")
            oldkey = f"{FAMILIES[a]}/signal/{order}"
            source = root if fresh else parent.parent
            group = key if fresh else oldkey
            stamp = source / "runs" / group / "verified.json"
            checksum = pub["groups"][key] if fresh else old["groups"][oldkey]
            reused = pub["reused_controls"].get(key, {})
            if not fresh:
                require(
                    Path(reused["path"]) == stamp and reused["sha256"] == checksum, "wrong control"
                )
            received = run.read_json(verified(stamp, checksum))
            ex = received["execution"]
            bound = pub if fresh else old
            config = study if fresh else old_study
            require(
                received["identity"]["study"] == bound["study_sha256"]
                and received["identity"]["scenario"] == group
                and ex["exit_code"] == 0
                and not ex["cancelled"]
                and not ex["resource_error"],
                "unbound execution",
            )
            plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
            reference = study["references"][f"{a}/{order}"]
            template = run.read_json(verified(Path(reference["path"]), reference["sha256"]))
            allowed = {
                "output_dir",
                "resume",
                "configurations",
                "pending_sell_reprice_minutes_v1",
                "record_tp_sell_wait_v1",
            }
            require(
                {k: v for k, v in plan.items() if k not in allowed}
                == {k: v for k, v in template.items() if k not in allowed}
                and plan["configurations"]
                == (study["configs"][f"{a}/{p}"] if fresh else old_study["configs"][FAMILIES[a]])
                and len(plan["sources"]) == 5212
                and plan["intraminute_order_v1"] == order.upper()
                and bool(plan.get("release_closed_pairs_on_venue_tp_v1")) == (a == "D")
                and plan["reprice_sell_on_scope_tp_v1"] is True
                and not plan.get("hourly_pending_sell_reprice_v1")
                and bool(plan.get("record_tp_sell_wait_v1")) == fresh
                and (plan.get("pending_sell_reprice_minutes_v1") or 0) == int(p == "minute"),
                "trading settings or source roster differ",
            )
            directory = Path(ex["result_dir"])
            summary = run.read_json(verified(directory / "summary.json", ex["summary_sha256"]))
            require(
                summary["processed_records"] == received["records"] == EXPECTED["continuous"]
                and summary["build_sha256"] == ex["binary_sha256"] == config["binary"]["sha256"]
                and summary["audit"]["source_sha256_verified"]
                and summary["execution_model"] == "limit_orders_v1"
                and summary["intraminute_order_v1"] == order.upper(),
                "unverified history or executable",
            )
            data = read_binary(stamp.parent / "results.bin", received["results_sha256"])
            for cfg, frame in zip(
                plan["configurations"], engine_results(directory, summary), strict=True
            ):
                cid = frame["id"]
                require(cfg["id"] == cid, "frame ID differs from configuration")
                if not fresh and cid != reused["config_id"]:
                    continue
                tp = F(cfg["exchange_tp_pct"])
                require(
                    tp in THRESHOLDS
                    and F(frame["exchange_tp_pct"]) == tp
                    and bool(cfg["portfolio_selection_v1"].get("one_per_venue")) == (a == "D"),
                    "arm or threshold mismatch",
                )
                case = analyze(frame, cover, a, p, fresh=fresh)
                short = data[cid]
                require(
                    short["trade_hash"] == frame["trade_hash"]
                    and short["pairs"] == frame["pair_fingerprint"],
                    "compact/native identity mismatch",
                )
                if not fresh:
                    require(
                        tp == 5
                        and short["trade_hash"] == reused["trade_hash"]
                        and F(case["money"]["pct"]) == F(short["pct"])
                        and F(case["days"]) == F(short["days"])
                        and case["coverage"] == short["active"],
                        "original control failed reconciliation",
                    )
                case["record"] = uid(source.name, group, cid)
                idx = a, int(tp), p, order
                require(idx not in cases, "duplicate comparison")
                cases[idx] = case
    require(
        set(cases)
        == {(a, t, p, o) for a in FAMILIES for t in THRESHOLDS for p in POLICIES for o in ORDERS},
        "incomplete comparison matrix",
    )
    return cases, cover


def ranking(cases: Panel) -> list[Row]:
    rows = []
    for a in FAMILIES:
        for t in THRESHOLDS:
            for p in POLICIES:
                paths = [cases[a, t, p, o] for o in ORDERS]
                rp = min(F(v["money"]["pct"]) for v in paths)
                active = min(v["coverage"] for v in paths)
                days = max(F(v["days"]) for v in paths)
                rows.append(
                    dict(
                        arm=a,
                        tp=t,
                        policy=p,
                        rp=str(rp),
                        coverage=active,
                        days=str(days),
                        meets_goal=rp >= 10 and active == 150,
                    )
                )
    # Once both targets are met, prefer shorter holding. Otherwise report each criterion separately.
    return sorted(
        rows, key=lambda r: (not r["meets_goal"], -r["coverage"], F(r["days"]), -F(r["rp"]))
    )


def fmt(x: Any, digits: int = 2) -> str:
    return "—" if x is None else f"{float(F(x)):.{digits}f}".replace(".", ",")


def title(r: Row) -> str:
    return f"{r['arm']} · TP {r['tp']}% · {MODES[r['policy']]}"


def publish(root: Path) -> None:
    cases, cover = audit(root)
    ranked = ranking(cases)
    leaders = [r for r in ranked if r["meets_goal"]]
    lines = [
        "# Минутная переоценка SELL и биржевой TP",
        "",
        "1 ноября 2024 — 31 октября 2026 UTC. Пустой старт, 5 212 пар, семь бирж, 24 месяца. "
        "Каждая траектория включает 2 849 453 500 записей. Четыре исходные "
        "траектории при TP 5% сверены с оригиналом.",
        "",
        "Средний месячный RP, % = 100 × чистый результат всех закрытий после обеих комиссий / 24 / "
        "максимальный одновременный spent за два года. Каждая пара чисел дана в "
        "порядке O→H→L→C / O→L→H→C.",
        "",
        "A использует общий топ-10. D выделяет места биржам внутри топ-10 и "
        "разрешает досрочно возобновлять BUY "
        "после биржевого TP. Оба варианта используют шаг 5%, TP монеты 8%, "
        "глобальный TP 2% и глубину сетки 60%.",
        "",
    ]
    if leaders:
        lines.append(
            f"**Обе цели выполнили {len(leaders)} из 12 вариантов.** Среди них "
            "кратчайшее удержание "
            f"у {title(leaders[0])}."
        )
    else:
        lines.append(
            "**Ни один вариант не достиг одновременно 10% в месяц и торговли во всех 150 доступных "
            "бирже-месяцах в обоих порядках цен.**"
        )
    best_rp = max(ranked, key=lambda r: F(r["rp"]))
    max_coverage = max(r["coverage"] for r in ranked)
    fastest_covered = min(
        (r for r in ranked if r["coverage"] == max_coverage), key=lambda r: F(r["days"])
    )
    lines.extend(
        [
            "",
            f"Максимум по худшему из двух RP — {title(best_rp)}, {fmt(best_rp['rp'])}% в месяц. "
            f"Активность {best_rp['coverage']}/150, удержание до {fmt(best_rp['days'])} суток. "
            f"Лучший охват — {max_coverage}/150. Среди этих вариантов кратчайшее удержание "
            f"у {title(fastest_covered)}, до {fmt(fastest_covered['days'])} суток.",
            "",
            "| Основа | TP биржи | Переоценка SELL | Средний RP, % | Δ к сигналу "
            "при том же TP, п. п. | "
            "Удержание, сут. | Активных из 150 | Биржевые TP | Глобальные TP | Карточки |",
            "|---|---:|---|---:|---:|---:|---:|---:|---:|---|",
        ]
    )
    activity = [
        "# Торговля по биржам",
        "",
        "Доступный месяц содержит исходные котировки биржи. BUY или SELL "
        "делает месяц активным. Суммарно покрыто 150 из 168 бирже-месяцев.",
        "",
        "| Основа / TP | Правило | Порядок | Биржа | BUY | SELL | Активных / доступных месяцев | "
        "Удержание, сут. | Доля времени × вложений, % |",
        "|---|---|---|---|---:|---:|---:|---:|---:|",
    ]
    waits = [
        "",
        "## Ожидание исполнения SELL",
        "",
        "Время от первого общего сигнала до исполнения взвешено по стоимости "
        "позиции. Для открытого остатка "
        "время считается до конца наблюдения. Доля остатка — его стоимость "
        "относительно суммарной стоимости "
        "всех позиций, получивших сигнал. Перестановка означает изменение цены "
        "открытого LIMIT SELL. В исходных "
        "контролях TP 5% данные ожидания отсутствуют.",
        "",
        "| Основа / TP | Правило | Порядок | Закрыто позиций | Открыто на конец после сигнала | "
        "До исполнения, мин | Остаток ждёт, мин | Доля остатка, % | Перестановок по таймеру |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    finances = [
        "",
        "## Закрытия и вложения",
        "",
        "Суммы приведены в валюте котировки. P учитывает прибыльные закрытия, RP учитывает "
        "все закрытия после комиссий. Чистый PnL включает переоценку открытого остатка. "
        "Удержание взвешено по стоимости всех покупок. В конце периода открытые позиции "
        "учтены до последней минуты исследования. Отдельно показаны открытые позиции, "
        "для которых цена на последней минуте отсутствовала.",
        "",
        "| Основа / TP | Правило | Порядок | P | RP | RP / 24 | PnL | Пик spent | "
        "spent на конец | Открыто | Со старой ценой | Их spent | Стоимость закрытых после TP | "
        "Стоимость ожидающих SELL |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    per_month = [
        "",
        "## BUY / SELL по каждому месяцу",
        "",
        "Прочерк обозначает отсутствие рыночных данных. "
        "0/0 означает, что данные были, а сделок за месяц не было.",
        "",
        md_row("Основа / TP", "Правило", "Порядок", "Месяц", *VENUES.values()),
        md_row(*(["---"] * 11)),
    ]
    exact = {}
    for a in FAMILIES:
        for t in THRESHOLDS:
            for p in POLICIES:
                values = [cases[a, t, p, o] for o in ORDERS]
                fields = [
                    [fmt(v["money"]["pct"]) for v in values],
                    [
                        fmt(F(v["money"]["pct"]) - F(cases[a, t, "signal", o]["money"]["pct"]))
                        for v, o in zip(values, ORDERS, strict=True)
                    ],
                    [fmt(v["days"]) for v in values],
                    *[[str(v[k]) for v in values] for k in ("coverage", "venue_tp", "global_tp")],
                    [
                        f"[{o.upper()}](http://127.0.0.1:8888/module1/backtesting/?record={v['record']})"
                        for v, o in zip(values, ORDERS, strict=True)
                    ],
                ]
                lines.append(md_row(a, t, MODES[p], *(" / ".join(s) for s in fields)))
                for o, v in zip(ORDERS, values, strict=True):
                    prefix = [f"{a} / {t}%", MODES[p], o.upper()]
                    exact[f"{a}/{t}/{p}/{o}"] = v
                    w = v["wait"]
                    if w is None:
                        waits.append(md_row(*prefix, *(["—"] * 6)))
                    else:
                        raw = w["total"]
                        wm = wait_metrics(raw)
                        waits.append(
                            md_row(
                                *prefix,
                                raw["filled_positions"],
                                raw["open_positions"],
                                fmt(wm["filled_minutes"]),
                                fmt(wm["open_minutes"]),
                                fmt(wm["open_pct"]),
                                raw["periodic_replacements"],
                            )
                        )
                    money = v["money"]
                    finances.append(
                        md_row(
                            *prefix,
                            fmt(v["profit"]),
                            fmt(money["rp"]),
                            fmt(money["mean_rp"]),
                            fmt(v["pnl"]),
                            fmt(money["peak_spent"]),
                            fmt(v["spent"]),
                            v["open"],
                            v["stale"],
                            fmt(v["stale_cost"]),
                            fmt(w["total"]["filled_cost"]) if w else "—",
                            fmt(w["total"]["open_cost"]) if w else "—",
                        )
                    )
                    for venue, name in VENUES.items():
                        s = v["venues"][venue]
                        activity.append(
                            md_row(
                                *prefix,
                                name,
                                s["buys"],
                                s["sells"],
                                f"{s['active']}/{s['available']}",
                                fmt(s["days"]),
                                fmt(s["share"]),
                            )
                        )
                    for i, m in enumerate(cover["months"]):
                        counts = [v["venues"][x]["months"][i] for x in VENUES]
                        per_month.append(
                            md_row(*prefix, m, *(f"{b}/{s}" if n else "—" for n, b, s, _ in counts))
                        )
    lines += waits + finances + ["", "[Сделки по каждой бирже и месяцу](EXCHANGE_TRADES.md)", ""]
    atomic_text(root / "RESULTS.md", "\n".join(lines))
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(activity + per_month + [""]))
    save_binary(root / "comparison.bin", dict(rows=exact, ranking=ranked, months=cover["months"]))
    receipt = dict(
        status="VERIFIED",
        trajectories=24,
        fresh=20,
        reused=4,
        publication_sha256=run.sha256(root / "publication.json"),
        files={
            n: run.sha256(root / n) for n in ("RESULTS.md", "EXCHANGE_TRADES.md", "comparison.bin")
        },
    )
    path = root / "report-receipt.json"
    if path.exists():
        require(run.read_json(path) == receipt, "verified report receipt changed")
    else:
        run.write_json(path, receipt)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    publish(parser.parse_args().root)
