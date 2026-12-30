"""Match the five leaders' daily extrema to executions and the age of open lots."""

from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal as D
from decimal import Inexact, localcontext
from fractions import Fraction as F
from itertools import groupby
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_drivers as drivers
from scripts import stability_family_extremes as family
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_viewer_jobs import _raw_frames
from scripts.run_global_tp_release import save_binary
from scripts.stability_archive import DATES, SCOPES, day, money
from scripts.stability_leader_report import _line, _num, _observed
from scripts.top_cadence_report import atomic_text

Row = dict[str, Any]
Lots = dict[str, list[drivers.Fill]]
AGES = (30, 90, 180)


def _snapshot(lots: Lots, at: int, expected: D, sources: Row, order: str) -> Row:
    """Principal ages per BUY, even if a later addition refreshed the same pair."""
    ages = {n: D() for n in AGES}
    positions = {}
    occupied = cost = value = D()
    # Cutoff is exclusive. The last possible mark is the preceding minute's close.
    as_of = at if at < drivers.END else drivers.END - 57_000
    for symbol, fills in sorted(lots.items()):
        stamp, mark = drivers._mark(sources[symbol], as_of, order)
        amount = sum((f.delta for f in fills), D())
        qty = sum((f.qty for f in fills), D())
        positions[symbol] = dict(
            spent=str(amount),
            qty=str(qty),
            mark=str(mark),
            candle_ms=stamp,
            lots=[[f.at, str(f.delta), str(f.price)] for f in fills],
        )
        cost += amount
        value += qty * mark
        for fill in fills:
            age = at - fill.at
            occupied += fill.delta * age
            for n in AGES:
                if age > n * DAY:
                    ages[n] += fill.delta
    require(cost == expected, "unmatched age snapshot")
    return dict(
        at=at,
        spent=str(cost),
        positions=positions,
        cost_ms=str(occupied),
        open_result=str(value - cost * 501 / 500),
        days=str(F(occupied) / F(cost) / DAY) if cost else None,
        older_pct={
            str(n): str(100 * F(age) / F(cost)) if cost else None for n, age in ages.items()
        },
    )


def _ages(row: Row, book: drivers.Journal, sources: Row, order: str) -> Row:
    """Measure after the whole phase. Do not invent an intra-phase portfolio peak."""
    lots: Lots = defaultdict(list)
    paid = spent = closed_ms = D()
    peak = money(row["peak"])
    first = None
    repeats = 0
    burst: Row = {}
    for date in sorted(book.fills):
        for t, fills in groupby(book.fills[date], key=lambda f: f.at):
            buys: Counter[str] = Counter()
            for fill in fills:
                symbol = fill.pair
                spent += fill.delta
                if fill.delta > 0:
                    lots[symbol].append(fill)
                    paid += fill.delta
                    buys[symbol] += 1
                    count = buys[symbol]
                    if count > 1:
                        repeats += 1
                        if count > burst.get("count", 0):
                            burst = dict(pair=symbol, count=count, at=t)
                else:
                    opened = lots.pop(symbol)
                    require(sum(x.delta for x in opened) == -fill.delta, "unmatched closed lots")
                    closed_ms += sum((x.delta * (t - x.at) for x in opened), D())
            require(0 <= spent <= peak, "spent outside observed range")
            if spent == peak and first is None:
                first = _snapshot(lots, t, spent, sources, order)
    require(first is not None and paid > 0, "no positive peak")
    close = row["daily"]["total"][-1][1]
    end = _snapshot(lots, drivers.END, money(close[8][3]), sources, order)
    require(
        money(end["open_result"]) + money(row["rp"]) == money(close[0][3]),
        "unmatched ending equity",
    )
    held = (F(closed_ms) + F(end["cost_ms"])) / F(paid) / DAY
    require(held == F(row["exact_holding"]), "holding differs from daily study")
    return dict(
        peak=first,
        end=end,
        holding=str(held),
        closed_days=str(F(closed_ms) / F(paid - spent) / DAY) if paid > spent else None,
        extra_same_phase_buys=repeats,
        largest_burst=burst,
    )


def _aligned(driver: Row, start: int) -> Row:
    """The journal counts from each venue's first day. The report uses one UTC origin."""
    result: Row = {}
    for name, data in driver["scopes"].items():
        offset = (data["first_ms"] - start) // DAY
        result[name] = {
            metric: {
                field: [value, [[lo + offset, hi + offset] for lo, hi in runs]]
                for field, (value, runs) in hits.items()
            }
            for metric, hits in data["extremes"].items()
        }
    return result


def _changes(scope: Row, days: list[Any], trades: dict[int, list[drivers.Fill]]) -> Row:
    """Reconcile observed daily shocks, keeping realized and marked results separate."""
    origin = scope["first_ms"]
    chosen = {
        origin + i * DAY
        for x in scope["extremes"].values()
        for kind in ("worst", "best", "widest")
        if F(x[kind][0])
        for lo, hi in x[kind][1]
        for i in range(lo, hi + 1)
    }
    changes = {}
    for i, (t, bars) in enumerate(days):
        if t not in chosen:
            continue
        prev = [money(b[3]) for b in days[i - 1][1]] if i else [D()] * len(METRICS)
        delta = [money(b[3]) - p for b, p in zip(bars, prev, strict=True)]
        eq, rp, cash, free, used, base, idle, reserved, spent = delta
        fills = trades.get(t, [])
        paid = sum((f.delta for f in fills if f.delta > 0), D())
        released = -sum((f.delta for f in fills if f.delta < 0), D())
        require(
            spent == paid - released
            and rp == sum((f.rp for f in fills), D())
            and cash == rp - spent * 501 / 500 == free + used
            and base == reserved + idle
            and eq == cash + base,
            "unreconciled daily movement",
        )
        recovered = {}
        for j in (0, 1):
            if delta[j] < 0:
                recovered[METRICS[j]] = next(
                    (d for d, b in days[i + 1 :] if money(b[j][3]) >= prev[j]), None
                )
        changes[day(t)] = dict(
            delta=dict(zip(METRICS, map(str, delta), strict=True)),
            bought=str(paid),
            released=str(released),
            open_change=str(eq - rp),
            recovery_ms=recovered,
        )
    require(len(changes) == len(chosen), "missing extreme day")
    return changes


def _packet(rows: list[Row]) -> list[Row]:
    """Verify one immutable packet once, regardless of the number of requested leaders."""
    engine = Path(rows[0]["engine"])
    proof = run.read_json(engine.parent / "verified.json")
    plan = run.read_json(verified(engine.parent / "plan.json", proof["plan_sha256"]))
    summary = proof["summary"]
    order = plan["intraminute_order_v1"]
    checksum = summary["portfolio_phases_v1"]["sha256"]
    wanted = {r["config_id"]: r for r in rows}
    require(
        summary == run.read_json(engine / "summary.json")
        and checksum == summary["daily_balance_series_v1"]["sha256"]
        and summary["audit"]["source_sha256_verified"]
        and plan["execution_model"] == "limit_orders_v1"
        and plan["single_daily_v1"] is True
        and plan.get("delay_buy_1m_v1", False) is False
        and plan["grid_buy_policy_v2"] == "skip"
        and all(c["prepost_full_grid_v1"] is True for c in plan["configurations"])
        and plan["end_ms"] == drivers.END
        and len(wanted) == len(rows)
        and all(
            r["order"] == order.lower()
            and r["months"] in (12, 24)
            and DATES[r["months"]] == plan["start_ms"]
            and r["weights"] == [1]
            and r["cids"] == [r["config_id"]]
            for r in rows
        ),
        "wrong execution scenario",
    )
    sources = drivers._roster(plan)
    frames = {f["id"]: f for f in engine_results(engine, summary) if f["id"] in wanted}
    require(
        frames.keys() == wanted.keys()
        and all(
            f["prepost_full_grid_v1"] is True and f["resting_grid_buys_v1"] == 184
            for f in frames.values()
        ),
        "missing full grid execution frame",
    )
    masks = _observed()
    books = {cid: drivers.Journal(f) for cid, f in frames.items()}
    result = []
    with localcontext() as ctx:
        ctx.prec = 220
        ctx.traps[Inexact] = True
        for event in _raw_frames(verified(engine / "series.bin", checksum)):
            cid = event.get("config_id")
            if (
                event["kind"] != "portfolio_phase_v1"
                or not isinstance(cid, str)
                or cid not in books
            ):
                continue
            audit = event.get("audit", [])
            require(
                len(audit) == len(event["fills"]) > 0 and all(len(x) == 10 for x in audit),
                "missing full grid placement audit",
            )
            books[cid].feed(event)
        for cid, r in wanted.items():
            frame = frames[cid]
            book = books.pop(cid)
            driver = drivers._row(
                "leader", r["base"], frame, sources, order, r["daily"], r["tp"], book
            )
            saved = _aligned(driver, plan["start_ms"])
            record = family._record(r, r, saved, r["id"], driver, masks)
            ages = _ages(r, book, sources, order)
            require(ages["peak"]["at"] == frame["total"]["peak_spent_ms"], "wrong peak time")
            record.update(
                base=r["base"],
                stage=r["stage"],
                config_id=cid,
                ages=ages,
                series_sha256=checksum,
                plan_sha256=proof["plan_sha256"],
                drawdown=r["drawdown"],
                drawdown_ms=frame["total"]["max_drawdown_ms"],
            )
            trades: dict[str, dict[int, list[drivers.Fill]]] = {
                name: defaultdict(list) for name in SCOPES[1:]
            }
            for date, fills in book.fills.items():
                for fill in fills:
                    trades[fill.pair.partition(":")[0]][date].append(fill)
            trades["total"] = book.fills
            for name, scope in record["scopes"].items():
                days = [x for x in r["daily"][name] if name == "total" or x[0] in masks[name]]
                scope["changes"] = _changes(scope, days, trades[name])
                scope["tp"] = driver["scopes"][name]["tp"]
            result.append(record)
    return result


def _render(rows: Row) -> str:
    lines = [
        family._render(rows),
        "## Из чего сложился худший день RP",
        "",
        "Дневная прибыль по закрытиям и изменение оценки открытых позиций после комиссии "
        "BUY в сумме дают изменение Equity. Для RP показан первый день возврата "
        "к уровню до убытка по закрытию дня. Прочерк означает, что возврата до конца "
        "периода не было или убытка не возникло.",
        "",
        "Для каждого ненулевого максимального изменения и размаха раздел changes "
        "в extremes.bin хранит изменения всех девяти балансов, стоимость покупок, "
        "высвобождённую себестоимость и даты восстановления RP и Equity. "
        "Внутридневные пики могут приходиться на разные моменты.",
        "",
        "| Вариант | Мес. | Порядок | Дата | ΔRP | Δ открытых | ΔEquity | BUY | "
        "Высвобождено | Восстановление RP |",
        "|---|---:|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for row in rows.values():
        total = row["scopes"]["total"]
        low, dates = total["extremes"]["rp"]["worst"]
        if F(low) >= 0:
            continue
        date = day(total["first_ms"] + dates[0][0] * DAY)
        change = total["changes"][date]
        recovery = change["recovery_ms"]["rp"]
        lines.append(
            _line(
                row["label"],
                row["months"],
                row["order"].upper(),
                date,
                _num(low),
                _num(change["open_change"]),
                _num(change["delta"]["equity"]),
                _num(change["bought"]),
                _num(change["released"]),
                day(recovery) if recovery else "—",
            )
        )
    lines += [
        "",
        "## Возраст капитала и сетка BUY",
        "",
        "На первом одновременном пике spent и на конец периода показана доля открытой "
        "себестоимости старше 30 / 90 / 180 суток в процентах. Для каждой покупки срок "
        "идёт от её исполнения до SELL или конца периода, включая дни без свечей. "
        "Среднее взвешено по стоимости покупок. Прочерк в долях означает пустой остаток.",
        "",
        "Дополнительные BUY — исполнения по одной паре в одной точке цены сверх первой "
        "покупки в этой точке. Цена может пересечь сразу несколько заранее выставленных "
        "уровней. На каждый из них до исполнения резервируется сумма покупки. "
        "В extremes.bin раздел ages хранит также состав позиций, цену каждой покупки, "
        "последнюю оценку, время свечи и наибольшую серию таких повторов.",
        "",
        "| Вариант | Мес. | Порядок | Среднее, сут. | Пик UTC | spent на пике | "
        "Доли на пике | spent в конце | Доли в конце | Дополнительные BUY |",
        "|---|---:|---|---:|---|---:|---|---:|---|---:|",
    ]
    for row in rows.values():
        ages = row["ages"]
        peak, end = ages["peak"], ages["end"]
        fields = []
        for x in (peak, end):
            fractions = x["older_pct"].values()
            fields.extend([_num(x["spent"]), " / ".join(_num(p) if p else "—" for p in fractions)])
        lines.append(
            _line(
                row["label"],
                row["months"],
                row["order"].upper(),
                _num(ages["holding"]),
                day(peak["at"]),
                *fields,
                ages["extra_same_phase_buys"],
            )
        )
    return "\n".join(lines) + "\n"


def analyze(rows: list[dict[str, Any]], destination: Path) -> None:
    expected = {(b, "prepost", m, o) for b in "ABCDE" for m in (12, 24) for o in ("ohlc", "olhc")}
    require(
        len(rows) == len(expected)
        and {(r["base"], r["stage"], r["months"], r["order"]) for r in rows} == expected,
        "incomplete full grid trajectories",
    )
    groups: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        groups[row["engine"]].append(row)
    with ProcessPoolExecutor(max_workers=min(4, len(groups))) as pool:
        evidence = {
            f"{r['id']}/{r['months']}/{r['order']}": r
            for records in pool.map(_packet, groups.values())
            for r in records
        }
    require(len(evidence) == len(rows), "duplicate scenario")
    ordered = dict(sorted(evidence.items()))
    save_binary(
        destination / "extremes.bin", dict(schema="grid-leader-execution-extremes-v1", rows=ordered)
    )
    atomic_text(destination / "EXTREMES.md", _render(ordered))
