"""Reconcile occupied principal by age after the first collective TP, from verified tapes."""

from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.asset_identity_metrics import _frames, _series
from scripts.delist_storage import _locked
from scripts.mr_inputs import write
from scripts.mr_isolation_report import fmt
from scripts.portfolio_funding_tapes import render, units
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, verified

Row = dict[str, Any]
DAYS = (1, 7, 30)
KINDS = (b"portfolio_phase_v1", b"balance_tp_start_v1", b"token_units_v1")


class Wait:
    def __init__(self, end: int):
        self.end = end
        self.cost: dict[str, int | F] = {}
        self.qty: dict[str, int | F] = {}
        self.parked: dict[str, int | F] = {}
        self.claim: dict[str, int] = {}
        self.signals = [0, 0]
        self.filled = 0
        self.amounts: dict[str, int | F] = dict.fromkeys(
            ("filled_cost", "filled_cost_ms", "open_cost", "open_cost_ms"), 0
        )
        self.ages: dict[int, dict[str, int | F]] = {
            n: {"observed": 0, "remaining": 0, "censored": 0} for n in DAYS
        }

    def count(self, start: int, at: int, cost: int | F, kind: str) -> None:
        require(start < at <= self.end and cost > 0, "invalid TP cost or time")
        self.amounts[kind] += cost
        self.amounts[kind + "_ms"] += cost * (at - start)
        for days, age in self.ages.items():
            cutoff = start + days * DAY
            if cutoff >= self.end:
                age["censored"] += cost
            else:
                age["observed"] += cost
                if at > cutoff:
                    age["remaining"] += cost

    def observe(self, e: Row) -> None:
        if e["kind"] == "balance_tp_start_v1":
            venue = e["scope"].split(":")[-1]
            self.signals[int(venue != "all")] += 1
            for key in self.qty:
                if venue == "all" or key.startswith(venue + ":"):
                    # A global takeover does not restart the waiting clock.
                    self.claim.setdefault(key, e["timestamp_ms"])
        elif e["kind"] == "token_units_v1":
            key = e["source_id"]
            # Conversion dust is accounted for in spent. Only whole units
            # and rejoined step residues belong to the next sellable lot.
            self.parked.pop(key, None)
            qty = units(e["orderable_quantity"])
            if key in self.qty or qty:
                self.qty[key] = qty
                self.cost[key] = units(e["spent"])
        elif e["kind"] == "portfolio_phase_v1":
            for (key, buy, _, delta), audit in zip(e["fills"], e["audit"], strict=True):
                movement = units(delta)
                step = units(audit[2])
                qty = step * int(audit[3])
                self.cost[key] = self.cost.get(key, 0) + movement
                current = self.qty.get(key, 0)
                if buy:
                    current += self.parked.pop(key, 0)
                self.qty[key] = current + (qty if buy else -qty)
                require(self.qty[key] >= 0 and self.cost[key] >= 0, "negative inventory")
                if key in self.claim:
                    require(not buy, "new BUY on pending exit")
                    self.count(self.claim[key], e["at"], -movement, "filled_cost")
                # A complete execution can leave a smaller quantity than
                # the accepted SELL tick. Rejoin that residue on the next BUY.
                if not buy and self.qty[key] < step:
                    rest = self.qty.pop(key)
                    if rest:
                        self.parked[key] = rest
                    if self.cost[key] == 0:
                        del self.cost[key]
                    if self.claim.pop(key, None) is not None:
                        self.filled += 1

    def finish(self, result: Row) -> Row:
        w = result["tp_wait"]
        for key, start in self.claim.items():
            self.count(start, self.end, self.cost[key], "open_cost")
        require(
            self.signals == [result["global_tp_signals"], result["venue_tp_signals"]]
            and self.filled == w["filled_positions"]
            and len(self.claim) == w["open_positions"]
            and all(units(w[k]) == v for k, v in self.amounts.items()),
            f"TP wait mismatch for {result['config_id']}",
        )
        return dict(
            config_id=result["config_id"],
            period=result["period"],
            tp_wait=w,
            ages={str(n): {k: render(v) for k, v in age.items()} for n, age in self.ages.items()},
        )


def packet(folder: Path, rows: list[Row]) -> list[Row]:
    with _locked(folder):
        receipt = run.read_json(folder / "verified.json")
        plan = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
        summary = run.read_json(verified(folder / "engine/summary.json", receipt["summary_sha256"]))
        tape = summary["portfolio_phases_v1"]
        waits = {r["config_id"]: Wait(plan["end_ms"]) for r in rows}
        require(
            len(waits) == len(rows) and all(r["series_sha256"] == tape["sha256"] for r in rows),
            "different TP tape",
        )
        with _series(folder, summary) as stream:
            for e in _frames(stream, tape, KINDS):
                if e["config_id"] in waits:
                    waits[e["config_id"]].observe(e)
        return [waits[r["config_id"]].finish(r) for r in rows]


def table(records: list[Row]) -> str:
    lines = [
        "# Сколько spent оставалось после первого биржевого или глобального TP",
        "",
        "Для каждого срока показаны оставшийся spent в USDT и его доля от исходной суммы "
        "по выходам с полным сроком наблюдения. Каждый проданный лот освобождает свою "
        "часть spent. При переходе с биржевого TP на глобальный отсчёт продолжается.",
        "Сумма по многим выходам за весь период может превышать бюджет. "
        "Время взвешено по spent, у открытых позиций оно измерено до конца периода.",
        "",
        "| Вариант | Сценарий | 1 день | 7 дней | 30 дней | "
        "Продано, ожидание в днях | Осталось, ожидание в днях |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in sorted(records, key=lambda x: (x["config_id"], x["period"])):
        cols = [r["config_id"], r["period"]]
        for n in DAYS:
            age = r["ages"][str(n)]
            left, obs = F(age["remaining"]), F(age["observed"])
            cols.append(f"{fmt(left)} ({fmt(100 * left / obs)}%)" if obs else "—")
        for k in ("filled_cost", "open_cost"):
            cost = F(r["tp_wait"][k])
            cols.append(fmt(F(r["tp_wait"][k + "_ms"]) / cost / DAY) if cost else "—")
        lines.append("| " + " | ".join(cols) + " |")
    return "\n".join(lines) + "\n"


def main(root: Path) -> None:
    handoff = run.read_json(root / "handoff.json")
    status = run.read_json(verified(root / "status.json", handoff["status_sha256"]))
    rows: list[Row] = json.loads(
        verified(root / "results.json", status["results_sha256"]).read_bytes()
    )
    names = sorted(status["packet_hashes"])
    require(
        status["status"] == "COMPLETE"
        and len(rows) == status["total"] == 48
        and len(names) == 8
        and {r["packet"] for r in rows} == set(names)
        and all(
            r["series_sha256"] == status["packet_hashes"][r["packet"]]["series.bin"] for r in rows
        )
        and all(Path(n).name == n and n not in (".", "..", "") for n in names),
        "incomplete cases",
    )
    with ProcessPoolExecutor(max_workers=4) as pool:
        jobs = [
            pool.submit(packet, root / "runs" / n, [r for r in rows if r["packet"] == n])
            for n in names
        ]
        results = [r for job in jobs for r in job.result()]
    require(len(results) == len(rows), "missing TP cases")
    write(root / "tp-age.json", dict(results_sha256=status["results_sha256"], scenarios=results))
    (root / "tp-age.md").write_text(table(results), encoding="utf8")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
