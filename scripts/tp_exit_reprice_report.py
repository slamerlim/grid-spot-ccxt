"""Reconcile the repricing experiment against the retained two-year controls."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.run_global_tp_release import EXPECTED, ORDERS, read_binary
from scripts.run_tp_exit_repricing import FAMILIES, PARENTS, POLICIES, SEATS
from scripts.run_venue_seats import PARENT as COVERAGE_ROOT
from scripts.top_cadence_report import atomic_text
from scripts.venue_seats_report import VENUES, principal_and_time

Row = dict[str, Any]
NAMES = (
    "A · общий топ-10",
    "B · места бирж в топ-10",
    "C · общий топ-10, возврат к BUY",
    "D · места бирж, возврат к BUY",
    "E · прежний лидер RP",
    "F · широкий охват без рейтинга",
)
POLICY = {"control": "Контроль", "signal": "По сигналу", "hourly": "По сигналу и каждый час"}


def fmt(x: Any, digits: int = 2) -> str:
    return f"{float(F(x)):.{digits}f}".replace(".", ",")


Panel = dict[tuple[str, str, str], Row]


def audit(root: Path) -> tuple[Panel, Row]:
    pub = run.read_json(root / "publication.json")
    s = run.read_json(verified(root / "study.json", pub["study_sha256"]))
    sets = {f"{f}/{p}/{o}" for f in FAMILIES for p in POLICIES for o in ORDERS}
    require(
        pub["status"] == "VERIFIED" and pub["cases"] == 36 and set(pub["groups"]) == sets,
        "incomplete panel",
    )
    if "launcher_revision_sha256" in pub:
        verified(root / "launcher-revision.json", pub["launcher_revision_sha256"])
    old = run.read_json(verified(SEATS / "publication.json", PARENTS[SEATS]))
    seat = run.read_json(verified(SEATS / "study.json", old["files"]["study.json"]))
    cover = read_binary(COVERAGE_ROOT / "availability.bin", seat["coverage"])
    eligible = sum(m[0] > 0 for seq in cover["venues"].values() for m in seq)
    require(
        eligible == 150 and len(cover["months"]) == 24 and len(cover["venues"]) == 7,
        "wrong source coverage",
    )
    rows: Panel = {}
    for key, sha in pub["groups"].items():
        family, policy, order = key.split("/")
        d = root / "runs" / key
        v = run.read_json(verified(d / "verified.json", sha))
        ex = v["execution"]
        plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
        require(
            plan["configurations"] == s["configs"][family]
            and len(plan["sources"]) == 5212
            and bool(plan.get("reprice_sell_on_scope_tp_v1")) == (policy != "control")
            and bool(plan.get("hourly_pending_sell_reprice_v1")) == (policy == "hourly")
            and [plan["start_ms"], plan["end_ms"]] == s["window"],
            "scenario scope changed",
        )
        data = read_binary(d / "results.bin", v["results_sha256"])
        engine = Path(ex["result_dir"])
        sm = run.read_json(verified(engine / "summary.json", ex["summary_sha256"]))
        require(
            v["records"] == sm["processed_records"] == EXPECTED["continuous"]
            and sm["audit"]["source_sha256_verified"]
            and sm["build_sha256"] == s["binary"]["sha256"],
            "incomplete observed history",
        )
        for frame in engine_results(engine, sm):
            cid = frame["id"]
            short = data[cid]
            m = frame["total"]
            b = frame["balances"]["total"]
            principal, occupied = principal_and_time(m, b)
            holding = (
                F(frame.get("portfolio_selection", {}).get("inventory_cost_minutes", occupied))
                / principal
                / 1440
            )
            perf = frame["performance"]["total"]
            net = F(perf["overall"]["net_profit_closed"]) - F(perf["overall"]["net_loss_closed"])
            monthly = sum(
                (F(x["net_profit_closed"]) - F(x["net_loss_closed"]) for x in perf["monthly"]), F()
            )
            rate = 100 * net / (24 * F(b["spent_max"]))
            require(
                net == monthly == F(short["rp"]) == F(b["rp_total"])
                and rate == F(short["pct"])
                and holding == F(short["days"])
                and short["trade_hash"] == frame["trade_hash"],
                "financial, trade or holding mismatch",
            )
            activity = {}
            check = 0
            for venue, seq in short["by_venue"].items():
                view = {
                    datetime.fromtimestamp(t // 1000, UTC).strftime("%Y-%m"): (buys, sells)
                    for t, buys, sells in seq
                }
                require(set(view) <= set(cover["months"]), "unexpected trade calendar")
                counts = [view.get(label, (0, 0)) for label in cover["months"]]
                require(
                    all(
                        src[0] or num == (0, 0)
                        for src, num in zip(cover["venues"][venue], counts, strict=True)
                    ),
                    "trade outside observed exchange coverage",
                )
                n = sum(bool(x + y) for x, y in counts)
                activity[venue] = dict(
                    buys=sum(v[0] for v in counts),
                    sells=sum(v[1] for v in counts),
                    active=n,
                    available=sum(x[0] > 0 for x in cover["venues"][venue]),
                    monthly=counts,
                )
                check += n
            require(
                check == short["active"]
                and sum(v["buys"] for v in activity.values()) == m["buy_count"]
                and sum(v["sells"] for v in activity.values()) == m["sell_count"],
                "venue totals differ",
            )
            signals = frame["aggregate_cycles"]["monthly_tp_signals_v1"]
            require(
                sum(c[0] for _, c in signals) == short["global_tp"]
                and sum(sum(c[1:]) for _, c in signals) == short["venue_tp"],
                "signal counts differ",
            )
            if family == "ordinary":
                arm = "B" if "venue-seats" in cid else "A"
            elif family == "release":
                arm = "D" if "venue-seats" in cid else "C"
            else:
                arm = "E" if family == "dense" else "F"
            rows[arm, policy, order] = dict(
                id=cid,
                rate=rate,
                net=net,
                peak=F(b["spent_max"]),
                days=holding,
                active=check,
                venues=activity,
                trade_hash=short["trade_hash"],
                signals=signals,
                buy=m["buy_count"],
                sell=m["sell_count"],
                global_tp=short["global_tp"],
                venue_tp=short["venue_tp"],
                open=short["open_positions"],
                profit=F(perf["overall"]["net_profit_closed"]),
                pnl=F(m["total_pnl"]),
            )
    require(len(rows) == 36, "missing result")
    return rows, cover


def md_row(*values: Any) -> str:
    return "| " + " | ".join(map(str, values)) + " |"


def pair(cases: list[Row], field: str, digits: int = 2) -> str:
    return " / ".join(fmt(case[field], digits) for case in cases)


def publish(root: Path) -> None:
    rows, coverage = audit(root)
    lines = [
        "# Переоценка LIMIT SELL после общего TP",
        "",
        "1 ноября 2024 — 31 октября 2026 UTC. Пустой старт, 5 212 пар семи бирж, 2 849 453 500 "
        "минутных записей на траекторию.",
        "Средний месячный RP равен чистому результату закрытий после обеих комиссий, делённому "
        "на 24 и на максимальный одновременный spent за весь период. Время удержания взвешено "
        "по стоимости покупок. В архиве есть цены в 150 из 168 сочетаний биржи и месяца.",
        "",
        "Порядок чисел в каждой ячейке — O→H→L→C / O→L→H→C. Сигнал считается в месяц начала "
        "общего выхода.",
        "",
        "| Основа | Перестановка SELL | Средний RP в месяц, % | Изменение к контролю, п. п. | "
        "Удержание, сут. | Активность из 150 | Биржевые TP | Глобальные TP |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    activity = [
        "# Сделки по биржам",
        "",
        "Во всех строках период и состав входных пар одинаковы. Доступный месяц содержит хотя "
        "бы одну исходную запись биржи. Активный месяц содержит хотя бы одну BUY или SELL.",
        "",
        "| Основа | Режим | Порядок | Биржа | BUY | SELL | Активных / доступных месяцев |",
        "|---|---|---|---|---:|---:|---:|",
    ]
    financial = [
        "# Финансовая сверка",
        "",
        "Денежные значения в валюте котировки. P — сумма прибыльных закрытий, RP — подписанная "
        "сумма всех закрытий, PnL также включает переоценку открытых позиций.",
        "",
        "| Основа | Режим | Порядок | P | RP | Чистый PnL | Пик spent | BUY | SELL | Открыты "
        "на конец | Хеш сделок совпал с контролем |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for name in NAMES:
        arm = name[0]
        for policy in POLICIES:
            a = [rows[arm, policy, o] for o in ORDERS]

            deltas = [
                v["rate"] - rows[arm, "control", o]["rate"] for v, o in zip(a, ORDERS, strict=True)
            ]
            lines.append(
                md_row(
                    name,
                    POLICY[policy],
                    pair(a, "rate"),
                    " / ".join(fmt(v) for v in deltas),
                    pair(a, "days"),
                    pair(a, "active", 0),
                    pair(a, "venue_tp", 0),
                    pair(a, "global_tp", 0),
                )
            )
            for x, o in zip(a, ORDERS, strict=True):
                same = x["trade_hash"] == rows[arm, "control", o]["trade_hash"]
                financial.append(
                    md_row(
                        arm,
                        POLICY[policy],
                        o.upper(),
                        fmt(x["profit"]),
                        fmt(x["net"]),
                        fmt(x["pnl"]),
                        fmt(x["peak"]),
                        x["buy"],
                        x["sell"],
                        x["open"],
                        "да" if same else "нет",
                    )
                )
                for v, k in x["venues"].items():
                    activity.append(
                        md_row(
                            arm,
                            POLICY[policy],
                            o.upper(),
                            VENUES[v],
                            k["buys"],
                            k["sells"],
                            f"{k['active']} / {k['available']}",
                        )
                    )
    lines.extend(
        [
            "",
            "## Настройки",
            "",
            "Контроль держит выставленную цену. Второй режим при переходе биржевого выхода в "
            "глобальный перевыставляет SELL по наблюдаемой цене. Третий также пересматривает "
            "оставшиеся SELL через час при появлении свежей цены. Уже пересечённый старый "
            "LIMIT исполняется первым. Равенство не даёт исполнения.",
            "",
            *[f"- {n}. `{rows[n[0], 'control', 'ohlc']['id']}`." for n in NAMES],
        ]
    )
    activity.extend(
        [
            "",
            "## Сделки за каждый месяц UTC",
            "",
            "В каждой ячейке указаны покупки и продажи в порядке BUY / SELL. "
            "Прочерк означает, что за этот месяц в архиве нет цен этой биржи. "
            "При наличии цен месяц без сделок показан как 0 / 0.",
        ]
    )
    for name in NAMES:
        for policy in POLICIES:
            activity.extend(
                [
                    "",
                    f"### {name}, {POLICY[policy].lower()}",
                    "",
                    md_row("Месяц", "Порядок", *[VENUES[v] for v in VENUES]),
                    md_row("---", "---", *(["---:"] * len(VENUES))),
                ]
            )
            for i, month in enumerate(coverage["months"]):
                for order in ORDERS:
                    by_venue = rows[name[0], policy, order]["venues"]
                    counts = []
                    for venue in VENUES:
                        buys, sells = by_venue[venue]["monthly"][i]
                        counts.append(
                            f"{buys} / {sells}" if coverage["venues"][venue][i][0] else "—"
                        )
                    activity.append(md_row(month, order.upper(), *counts))
    for name, body in (
        ("RESULTS.md", lines),
        ("EXCHANGE_TRADES.md", activity),
        ("FINANCES.md", financial),
    ):
        atomic_text(root / name, "\n".join(body) + "\n")
    data = dict(
        status="VERIFIED",
        publication_sha256=run.sha256(root / "publication.json"),
        trajectories=len(rows),
        coverage_months=len(coverage["months"]),
        files={
            n: run.sha256(root / n) for n in ("RESULTS.md", "FINANCES.md", "EXCHANGE_TRADES.md")
        },
    )
    run.write_json(root / "report-receipt.json", data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    publish(parser.parse_args().root)
