"""Import retained financial month series in earlier report formats, without replay."""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.results_gallery import GRAPH_FIELDS, MONEY_FIELDS, Writer, encode_curve, pct

Row = dict[str, Any]
YEAR = [f"2025-{m:02}" for m in (11, 12)] + [f"2026-{m:02}" for m in range(1, 11)]


def utc(month: str) -> int:
    return int(datetime.strptime(month, "%Y-%m").replace(tzinfo=UTC).timestamp()) * 1000


def next_month(stamp: int) -> int:
    dt = datetime.fromtimestamp(stamp // 1000, UTC)
    return (
        int(dt.replace(year=dt.year + (dt.month == 12), month=dt.month % 12 + 1, day=1).timestamp())
        * 1000
    )


def archived(
    w: Writer,
    source: Path,
    base: Path,
    scenario: str,
    cid: str,
    order: str,
    pairs: int | None,
    rows: list[Row],
    *,
    stats: Row | None = None,
    params: Row | None = None,
    notes: str = "",
    axis: str | None = None,
    end: int | None = None,
    start: int | None = None,
    trade: str | None = None,
) -> None:
    if not rows:
        return
    rows = sorted(rows, key=lambda r: r["ms"])
    require(
        len({r["ms"] for r in rows}) == len(rows)
        and all(next_month(a["ms"]) == b["ms"] for a, b in zip(rows, rows[1:], strict=False)),
        "incomplete archive calendar",
    )
    stats = dict(stats or {})
    if all(r.get("high") is not None for r in rows):
        highest = max(F(r["high"]) for r in rows)
        require("spent_max" not in stats or F(stats["spent_max"]) == highest, "period peak differs")
        stats["spent_max"] = str(highest)
    peak = stats.get("spent_max")
    sums: dict[str, F] = {}
    graph = []
    money = []
    known = {k: True for k in ("rp", "pnl")}
    for r in rows:
        vals = {}
        actual: dict[str, F | None] = {}
        for k, target in (("pnl", "equity_change"), ("rp", "rp")):
            known[k] = known[k] and r.get(k) is not None
            if known[k]:
                sums[k] = sums.get(k, F()) + F(r[k])
                vals[target] = pct(sums[k], peak)
                actual[target] = sums[k]
        for name, key in (("pnl", "pnl"), ("spent", "spent"), ("peak_spent", "high")):
            if r.get(key) is not None:
                actual[name] = F(r[key])
        if r.get("printed_pnl") is not None:
            actual["pnl"] = F(r["printed_pnl"])
        vals["pnl"] = (
            float(F(r["pnl_pct"]))
            if r.get("pnl_pct") is not None
            else pct(r.get("pnl"), r.get("high"))
        )
        vals.update(
            peak_spent=pct(r.get("high"), peak),
            spent=pct(r.get("spent"), peak),
            buys=r.get("buys"),
            sells=r.get("sells"),
        )
        if any(v is not None for v in vals.values()):
            graph.append((r["ms"], [vals.get(k) for k in GRAPH_FIELDS]))
            money.append((r["ms"], [actual.get(k) for k in MONEY_FIELDS]))
    if len(graph) != len(rows):
        return
    for key, stat in (("rp", "rp"), ("pnl", "total_pnl")):
        if key in sums and all(r.get(key) is not None for r in rows):
            require(stat not in stats or F(stats[stat]) == sums[key], "archived net sum differs")
            stats[stat] = str(sums[key])
    rp = None
    if "rp" in stats and end is None and start in (None, rows[0]["ms"]):
        monthly = F(stats["rp"]) / len(rows)
        stats["monthly_rp_usdt"] = str(monthly)
        if peak is not None and F(peak):
            stats["monthly_rp_pct"] = str(100 * monthly / F(peak))
            rp = float(F(stats["monthly_rp_pct"]))
    calendar_end = end or next_month(rows[-1]["ms"])
    period = " — ".join(
        datetime.fromtimestamp(m // 1000, UTC).strftime("%Y-%m-%d")
        for m in (start or rows[0]["ms"], calendar_end - 1)
    )
    study = str(source.parent.relative_to(base))
    w.source(study, source)
    card = dict(
        scopes={
            "total": dict(
                stats=stats, curve=w.blob(encode_curve(graph)), money_curve=w.money_curve(money)
            )
        },
        parameters=params or {},
        notes=notes,
        trade_hash=trade,
        granularity="Показаны финансовые ряды, сохранившиеся в отчёте за этот период.",
    )
    if axis:
        card["pnl_axis"] = axis
    w.add(
        study,
        scenario,
        cid,
        period,
        order,
        pairs,
        card,
        rp=rp,
        pnl=pct(stats.get("total_pnl"), peak),
    )


def embedded(w: Writer, p: Path, root: Path) -> None:
    j = run.read_json(p)
    if j.get("status") != "VERIFIED":
        return
    for order, values in j.get("runs", {}).items():
        if order not in ("ohlc", "olhc") or not isinstance(values, dict):
            continue
        candidates = [values] if "metrics" in values else values.values()
        for v in candidates:
            if not isinstance(v, dict):
                continue
            data = v.get("scores") or v.get("metrics") or {}
            months = data.get("monthly") if isinstance(data, dict) else None
            cid = v.get("id") or v.get("config_id")
            if not months or not cid:
                continue
            rows = [
                dict(
                    ms=m["start_ms"],
                    pnl=m.get("pnl_usdt", m.get("net_usdt")),
                    high=m["peak_spent_usdt"],
                )
                for m in months
            ]
            metrics = {
                k: data[s]
                for k, s in (("max_drawdown", "max_drawdown_usdt"), ("total_pnl", "net_pnl_usdt"))
                if s in data
            }
            archived(
                w,
                p,
                root,
                order,
                cid,
                order,
                j.get("source_count"),
                rows,
                stats=metrics,
                trade=v.get("trade_hash"),
            )


def csv_cases(w: Writer, p: Path, root: Path) -> None:
    j = run.read_json(p)
    by_case: dict[tuple[str, str, str], list[Row]] = defaultdict(list)
    for name in ("period-comparison.csv", "target-month-comparison.csv"):
        f = p.parent / name
        if not f.is_file():
            continue
        hashes = j["output_sha256"]
        receipt = run.read_json(p.parent / "report-receipt.json")
        if parent_digest := receipt.get(str(p), receipt.get(p.name)):
            verified(p, parent_digest)
        verified(f, hashes.get(str(f)) or hashes.get(name) or receipt.get(str(f)) or receipt[name])
        with f.open(newline="") as stream:
            for r in csv.DictReader(stream):
                cases = (
                    [("", r["arm"])]
                    if "arm" in r
                    else [("control_", "control180"), ("candidate_", "first105")]
                )
                for prefix, cid in cases:
                    value = r[prefix + "net_usdt"]
                    peak = r[prefix + "peak_spent_usdt"]
                    by_case[r["state"], r["order"], cid].append(
                        dict(ms=utc(r["month"]), pnl=value, high=peak)
                    )
    for (state, order, cid), rows in by_case.items():
        require(len(rows) == 12, "incomplete saved CSV trajectory")
        desc = j["runs"].get(f"runs/{state}-{order}/{cid}")
        # Secondary report columns can repeat a control from a different publication.
        if desc:
            archived(
                w,
                p,
                root,
                f"{state}/{order}",
                cid,
                order,
                j["source_count"],
                rows,
                trade=desc.get("trade_hash"),
            )


def closed_profit(w: Writer, p: Path, root: Path) -> None:
    j = run.read_json(p)
    hashes = j.get("files") or j.get("sha256", {})
    if "summary.json" not in hashes:
        return
    f = p.parent / "summary.json"
    if not f.is_file():
        return
    a = run.read_json(verified(f, hashes["summary.json"]))
    if "leaders_detailed" in a and isinstance(a["leaders_detailed"], dict):
        for cid, x in a["leaders_detailed"].items():
            for order, v in x.items():
                if order not in ("ohlc", "olhc") or not v.get("monthly_rp"):
                    continue
                if a.get("period") != [utc(YEAR[0]), next_month(utc(YEAR[-1]))]:
                    continue
                _, rp, hi, fees, buys, sells, trade = v["values"]
                rows = [dict(ms=utc(s), rp=n) for s, n in zip(YEAR, v["monthly_rp"], strict=True)]
                archived(
                    w,
                    p,
                    root,
                    order,
                    cid,
                    order,
                    None,
                    rows,
                    stats=dict(rp=rp, spent_max=hi, fees=fees, buy_count=buys, sell_count=sells),
                    trade=trade,
                )
    seen = set()
    for order, group in (
        a.get("scenarios", {}).items() if isinstance(a.get("scenarios"), dict) else []
    ):
        if order not in ("ohlc", "olhc") or not isinstance(group, dict):
            continue
        for v in group.values():
            if not isinstance(v, dict) or not v.get("monthly_rp"):
                continue
            cid = v["id"] + " / " + v["model"]
            if (cid, order) in seen:
                continue
            seen.add((cid, order))
            rows = [
                dict(ms=utc(s), rp=n, high=h)
                for s, n, h in zip(YEAR, v["monthly_rp"], v["monthly_spent_max"], strict=True)
            ]
            stats = {
                k: v[s]
                for k, s in (
                    ("rp", "rp"),
                    ("total_pnl", "pnl"),
                    ("spent_max", "peak"),
                    ("profit_closed", "p"),
                    ("buy_count", "buy_count"),
                    ("sell_count", "sell_count"),
                )
            }
            archived(
                w, p, root, order, cid, order, None, rows, stats=stats, trade=v["trade_sha256"]
            )


def archived_text(w: Writer, root: Path) -> None:
    # These published tables have complete financial series but only report display precision.
    def add(
        path: Path,
        heading: str,
        names: list[tuple[str, str]],
        scenario: str,
        pairs: int | None,
        notes: str,
        axis: str,
        reported: dict[str, Row] | None = None,
    ) -> None:
        lines = path.read_text().splitlines()
        top = next(i for i, s in enumerate(lines) if s.startswith(heading))
        table = []
        for line in lines[top + 2 :]:
            if not line.startswith("|"):
                break
            cells = [c.strip() for c in line.strip("|").split("|")]
            if re.fullmatch(r"20\d{2}-\d\d", cells[0]):
                table.append(cells)
        require([r[0] for r in table] == YEAR, "partial published month table")
        for i, (order, id_) in enumerate(names):
            if not id_:
                continue
            rows = [
                dict(
                    ms=utc(r[0]),
                    pnl_pct=r[i + 1].replace(",", "."),
                    printed_pnl=r[i].replace(",", ".") if reported is not None else None,
                )
                for r in table
            ]
            archived(
                w,
                path,
                root,
                scenario + "/" + order,
                id_,
                order,
                pairs,
                rows,
                notes=notes + " Значения в точности отображения исходного отчёта.",
                axis=axis,
                stats=reported[id_] if reported is not None else None,
            )

    for path in root.glob("grid-three-models-*/capped-series/comparison.md"):
        model_names = [
            "Контроль",
            "Тренд",
            "Отскок",
            "Объём",
            "Тренд + отскок",
            "Тренд + объём",
            "Отскок + объём",
            "Все три",
        ]
        add(
            path,
            "| Месяц UTC |",
            [("исходный сценарий", x) for x in model_names],
            "s20-t04-e22-g08-d45",
            109,
            "Эксперимент трёх правил для s20-t04-e22-g08-d45.",
            "% от пика spent месяца",
        )
    for path in root.glob("grid-monthly-guard-*/report.md"):
        j = run.read_json(path.parent / "publication.json")
        require(list(j["scenario_gates"]) == ["fresh-olhc"], "ambiguous report order")
        if "report.md" in j["artifact_sha256"]:
            verified(path, j["artifact_sha256"]["report.md"])
        names = [("olhc", id_) for id_ in ("", "Контроль", "", "Пауза", "", "Оба правила")]
        summary = verified(path.parent / "comparison.csv", j["artifact_sha256"]["comparison.csv"])
        policy_names = {"control": "Контроль", "flat_pause": "Пауза", "both": "Оба правила"}
        with summary.open() as inp:
            reported = {
                policy_names[r["policy"]]: dict(
                    total_pnl=r["net_usdt"],
                    spent_max=r["peak_spent_usdt"],
                    max_drawdown=r["replay_max_drawdown_usdt"],
                )
                for r in csv.DictReader(inp)
                if r["scenario"] == "fresh-olhc"
            }
        add(
            path,
            "| Месяц | Контроль, USDT",
            names,
            "fresh",
            109,
            "Шаг 10%, TP монеты 2%, биржи 11%, портфеля 4%.",
            "% от пика spent месяца",
            reported=reported,
        )
    for path in root.glob("pair-exclusion-walkforward-*/REPORT.md"):
        # The table labels percentages of net PnL per month.
        names = [
            (o, c)
            for o in ("ohlc", "olhc")
            for c in ("Контроль", "Убыток в деньгах", "Убыток в процентах")
        ]
        add(
            path,
            "| Месяц | OHLC контроль",
            names,
            "год",
            None,
            "Квартальный пересмотр допуска пар.",
            "% от пика spent по отчёту",
        )


def forecasts(w: Writer, root: Path) -> None:
    for p in root.glob("grid-tp-neighbors-*/receipt.json"):
        a = run.read_json(p)
        f = verified(p.parent / "comparison.csv", a["comparison_sha256"])
        with f.open() as file:
            for v in csv.DictReader(file):
                if not all(m in v for m in YEAR):
                    continue
                archived(
                    w,
                    p,
                    root,
                    v["mode"],
                    v["id"],
                    "исходный сценарий",
                    a["checked_source_files"],
                    [dict(ms=utc(m), pnl_pct=v[m]) for m in YEAR],
                    stats=dict(total_pnl=v["net"], spent_max=v["peak"]),
                )
    for p in root.glob("window-review-*/fresh-analysis/summary.json"):
        a = run.read_json(p)
        if a.get("window") != YEAR:
            continue
        rr = run.read_json(p.parent / "receipt.json")
        verified(p, rr["outputs"]["summary.json"])
        candidates = [
            *a["leaders"].values(),
            *a["old_slice_leaders_under_fresh"].values(),
            *(r for group in a.get("leader_top_10", {}).values() for r in group),
        ]
        seen = set()
        for v in candidates:
            if v["id"] in seen or len(v.get("monthly_pct", [])) != 12:
                continue
            seen.add(v["id"])
            archived(
                w,
                p,
                root,
                "fresh",
                v["id"],
                "исходный сценарий",
                None,
                [
                    dict(ms=utc(m), pnl_pct=str(q))
                    for m, q in zip(YEAR, v["monthly_pct"], strict=True)
                ],
                stats=dict(
                    total_pnl=str(v["net"]),
                    spent_max=str(v["peak_spent"]),
                    max_drawdown=str(v["dd"]),
                ),
                params={
                    k: str(v[s])
                    for k, s in (
                        ("step_pct", "step"),
                        ("tp_pct", "coin_tp"),
                        ("exchange_tp_pct", "exchange_tp"),
                        ("global_tp_pct", "global_tp"),
                        ("buy_floor_pct", "depth"),
                    )
                },
                notes="Проценты сохранены с точностью исходной аналитической таблицы.",
            )


def add_archives(w: Writer, root: Path) -> None:
    for f in sorted(
        [*root.glob("grid-*/publication.json"), *root.glob("grid-*/*/publication.json")]
    ):
        embedded(w, f, root)
        if (f.parent / "period-comparison.csv").is_file() or (
            f.parent / "target-month-comparison.csv"
        ).is_file():
            csv_cases(w, f, root)
    # The alternate year-wide ranking is an analysis of the same underlying trade paths.
    for f in sorted(root.glob("grid-risk-*/receipt.json")):
        closed_profit(w, f, root)
    forecasts(w, root)
    archived_text(w, root)
    from scripts.results_gallery_funded import add_funded

    add_funded(w, root)
