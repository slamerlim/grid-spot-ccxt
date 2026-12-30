"""Matched P12 BUY ladders with a fixed local SELL. Only verified GRID results."""

from __future__ import annotations

import json
import multiprocessing
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction as F
from functools import partial
from pathlib import Path

from scripts import minute_series as ms
from scripts import mr_buy_only as study
from scripts import mr_defense_report as defense
from scripts import mr_rank_report as rank
from scripts import research_sweep as run
from scripts.mr_isolation_report import PERIODS, Cases, Row
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, verified


def _risk(folder: Path, digest: str, row: Row) -> Row:
    """Exact minute-close Equity. Never infer high/low chronology from an OHLC bar."""
    doc = ms._select(folder, digest, row["config_id"], row["period"])
    if doc is None or doc["packet"] != row["packet"]:
        raise ValueError("missing minute packet")
    scope = doc["scopes"]["total"]
    start, end = scope["start_ms"], scope["end_ms"]
    path = folder / (doc["packet"] + ".bin.zst")
    require(
        not path.is_symlink()
        and path.stat().st_size == doc["bytes"]
        and F(scope["capital"]) == F(row["initial_capital"]) == 10000
        and end - start == row["days"] * DAY,
        "wrong minute account",
    )
    # The total account has a single exact scale. Delta coding restarts every day.
    den = peak = close = worst = longest = 0
    reference = 1
    now = last_high = high = low = start
    recovered: int | None = start
    with path.open("rb") as stream:
        for position in scope["positions"]:
            require(position[0] == now, "minute gap")
            scale, cols = ms._frame(stream, position, doc["config"], scope["scope"], position[1])
            if not den:
                den, peak = scale, scale * 10000
            require(den == scale, "minute account scale changed")
            close = 10000 * den
            for opening, change in zip(cols[0], cols[3], strict=True):
                now += ms.MINUTE
                close += opening + change
                if close >= peak:
                    if recovered is None:
                        recovered = now
                    peak, last_high = close, now
                else:
                    longest = max(longest, now - last_high)
                    if (peak - close) * reference > worst * peak:
                        reference, worst = peak, peak - close
                        high, low, recovered = last_high, now, None
    require(
        now == end and den > 0 and F(close, den) == F(row["ending_equity"]),
        "minute Equity mismatch",
    )
    return dict(
        dd_pct=str(F(100 * worst, reference)),
        peak_ms=high,
        trough_ms=low,
        recovered_ms=recovered,
        recovery_minutes=None if recovered is None else (recovered - high) // ms.MINUTE,
        longest_below_minutes=longest // ms.MINUTE,
    )


def _risks(root: Path, digest: str, data: Cases) -> list[Row]:
    folder = ms._folder(root, digest)
    proof = run.read_json(root / "minutes-verified.json")
    require(
        proof["results_sha256"] == digest
        and proof["study_sha256"] == run.sha256(root / "study.json")
        and proof["cases"] == len(data),
        "wrong minute publication",
    )
    verified(folder / "catalog.msgpack.zst", proof["index_sha256"])
    workers = min(32, len(os.sched_getaffinity(0)), len(data))
    with ProcessPoolExecutor(
        max_workers=workers, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        return list(pool.map(partial(_risk, folder, digest), data.values()))


def _read(root: Path, reuse: bool) -> tuple[str, int, list[Row], Cases]:
    digest, manifest, data = defense._read(root, 12)
    meta = manifest["adaptive"]
    matrix = study.load_matrix(root, meta)
    batch = meta["batch"]
    catalogue = sorted(manifest["catalogue"], key=lambda c: c["id"])
    configs = {c["id"]: c for c in catalogue}
    for case in matrix["scenarios"]:
        if case["batch"] != batch:
            continue
        cfg = case["proposed_config"]
        cid, period = cfg["id"], case["scenario"]
        require(
            dict(configs[cid], venue_funding_v1=data[cid, period]["funding"]) == cfg
            and cfg["mr_v1"]["local_tp"] == "fixed",
            "unmatched BUY-only configuration",
        )
    if reuse:
        handoff = run.read_json(root / "handoff.json")
        verified(root / "status.json", handoff["status_sha256"])
        report = run.read_json(verified(root / "buy_only-report.json", handoff["report_sha256"]))
        require(report["results_sha256"] == digest, "unmatched BUY-only report")
        risks = [report["cases"][c][p]["minute"] for c, p in data]
    else:
        risks = _risks(root, digest, data)
    for row, minute in zip(data.values(), risks, strict=True):
        dd = F(minute["dd_pct"])
        require(dd >= row["dd"], "minute drawdown smaller than daily drawdown")
        row.update(minute=minute, daily_dd=row["dd"], dd=dd)
    return digest, batch, catalogue, data


def analyze(catalogue: list[Row], data: Cases) -> Row:
    """Compare matched settings only. The long-window GP uses F05–F12 exclusively."""
    ids = [c["id"] for c in catalogue]
    lift = catalogue[0]["mr_v1"].get("lift_open_grid") is True
    require(
        all(c["mr_v1"].get("lift_open_grid", False) is lift for c in catalogue),
        "mixed grid lift policies",
    )
    keys = {int(c.split("-")[1][1:]): c for c in ids}
    start, stop = min(keys), max(keys)
    require(
        (start, stop) in ((1, 12), (13, 24), (1, 24))
        and list(keys) == list(range(start, stop + 1))
        and len(keys) == len(ids),
        "wrong BUY-only design",
    )
    scores = rank._metrics(ids, data)
    if lift:
        scores["lift_open_grid"] = True
    contrasts: dict[str, list[tuple[int, int]]] = {}
    if start == 1:
        widths = {
            (c["mr_v1"]["max_step_pct"], c["mr_v1"]["wick_signal"]): c["id"]
            for c in catalogue[4:12]
        }
        require(
            set(widths) == {(k, s) for k in rank.CAPS for s in rank.SIGNALS},
            "wrong BUY-only width comparison",
        )
        scores["gp"] = rank._gp(widths, scores["worst"])
        contrasts.update(
            half_minus_top=[(1, 2), (3, 4)],
            long_minus_short=[(1, 3), (2, 4)],
            up_minus_either=[(i, i + 4) for i in range(5, 9)],
            wide_ranked_minus_narrow_listing=[(3, i) for i in range(5, 9)],
        )
    if stop == 24:
        contrasts.update(
            sell6_minus_sell4=[(13, 14), (15, 16)],
            half_minus_top_tp4_tp6=[(13, 15), (14, 16)],
            ranked_half_minus_top=[(i, i + 4) for i in range(17, 21)],
        )
        if start == 1:
            contrasts.update(
                sell8_minus_sell4=[(13, 1), (15, 2)],
                sell8_minus_sell6=[(14, 1), (16, 2)],
                ranked_minus_listing_cap4=[(1, 17), (2, 21)],
                ranked_top_minus_F01=[(1, i) for i in range(17, 21)],
                ranked_half_minus_F02=[(2, i) for i in range(21, 25)],
            )
    for (cid, period), r in data.items():
        case = scores["cases"][cid][period]
        if lift:
            case["grid_uplifts_v1"] = r["grid_uplifts_v1"]
        case.update(
            minute=r["minute"],
            daily_dd=float(r["daily_dd"]),
            negative_days=r["negative_realized_pnl_days"],
            rp_flat_days=r["rp_flat"],
            **{
                k: r[k]
                for k in (
                    "venue_tp_signals",
                    "global_tp_signals",
                    "buy_count",
                    "sell_count",
                    "wicks",
                    "cycle_step_counts",
                    "cycle_level_counts",
                )
            },
        )
    scores["paired"] = {
        name: rank._paired(scores["cases"], [(keys[a], keys[b]) for a, b in pairs])
        for name, pairs in contrasts.items()
    }
    return scores


def render(report: Row) -> str:
    lift = report.get("lift_open_grid")
    lines = [
        "# P12 · подтягивание оставшихся BUY и локального SELL"
        if lift
        else "# P12 · динамическая сетка BUY и фиксированный локальный TP",
        "",
        "Equity, реализованный PnL и RP приведены в среднем за календарный месяц в процентах "
        "от 10 000 USDT. RP суммирует прибыльные закрытия после комиссий. "
        "Просадка считается от предшествующего пика Equity по минутным закрытиям. "
        "Охват показывает число бирже-месяцев со сделками среди доступных.",
        "",
        "| Конфигурация | Период | Equity % | PnL % | RP % | Просадка % | Удержание, ч | Охват | "
        "BUY на тенях, % | Прибыль локальных SELL на тенях, % | TP бирж / глобальные |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if lift:
        lines[-2] += " Подъёмы с локальным SELL / все подъёмы |"
        lines[-1] += "---:|"
    for cid, cases in report["cases"].items():
        for period in PERIODS:
            row = cases[period]
            values = " | ".join(rank._fmt(row[k]) for k in ("growth", "pnl", "rp", "dd", "hours"))
            lines.append(
                f"| {cid} | {period} | {values} | {row['active']}/{row['available']} | "
                f"{rank._fmt(row['buy'])} | {rank._fmt(row['sell'])} | "
                f"{row['venue_tp_signals']} / {row['global_tp_signals']} |"
            )
            if lift:
                counts = row["grid_uplifts_v1"]
                lines[-1] += f" {counts['raised_with_sell']} / {counts['raised']} |"
    choice = report["robust"]["choice"]
    lines.extend(
        [
            "",
            "При полном охвате и среднемесячном росте Equity от 10% во всех четырёх сценариях "
            "учитываются худшие показатели роста, PnL, просадки, удержания, разброса месячного "
            "PnL и потерь в худшие 5% дней.",
            f"Победитель по этим критериям — {choice}."
            if choice
            else "Ни один вариант не прошёл оба условия.",
            "",
            "Для парных сравнений, PBO, DSR и последовательной проверки используем непрерывные "
            "24 месяца. Год с отдельного старта перекрывает второй год. Историческая симуляция.",
        ]
    )
    return "\n".join(lines) + "\n"


def write_report(root: Path, second: Path | None = None) -> None:
    digest, batch, catalogue, data = _read(root, second is not None)
    output, name = root, "buy_only-report"
    hashes = [digest]
    if second is not None:
        other, index, configs, extra = _read(second, True)
        require((batch, index) == (1, 2), "expected first and second BUY-only batches")
        hashes.append(other)
        catalogue.extend(configs)
        data.update(extra)
        output, name = second, "buy_only-combined"
    report = dict(results_sha256=hashes if second else digest, **analyze(catalogue, data))
    json.dumps(report, allow_nan=False)
    content = render(report)
    run.write_json(output / f"{name}.json", report)
    (output / f"{name}.md").write_text(content, encoding="utf-8")


if __name__ == "__main__":
    write_report(*(Path(arg) for arg in sys.argv[1:]))
