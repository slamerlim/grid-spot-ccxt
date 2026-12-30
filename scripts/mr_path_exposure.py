"""Count actual BUY fills by frozen step and posted level in V, L and T studies."""

from __future__ import annotations

import json
import sys
from collections import Counter
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.mr_listing_study import policy_steps
from scripts.mr_path_design import step as path_step
from scripts.mr_path_design import top_step
from scripts.research_accounting_output import require
from scripts.results_viewer_jobs import _raw_frames

Row = dict[str, Any]


class EntryCohorts:
    """Attribute realized flows by the first BUY since flat, including cross-market renames."""

    def __init__(self) -> None:
        self.open: dict[str, tuple[int, int, F]] = {}
        self.sells: Counter[int] = Counter()
        self.pnl: dict[int, F] = {}
        self.rp: dict[int, F] = {}
        self.changed = 0

    def add(self, fill: list[Any], audit: list[Any]) -> None:
        market, buy, price, movement = fill
        amount = F(movement)
        if buy is True:
            require(amount > 0, "invalid BUY principal")
            cohort = audit[14][0] if len(audit) == 15 else audit[11]
            group, step, spent = self.open.get(market, (cohort, audit[11], F()))
            if len(audit) == 15:
                require(group == cohort, "listing count changed within a position")
            self.changed += int(step != audit[11])
            self.open[market] = group, step, spent + amount
            return
        group, step, spent = self.open.pop(market)
        require(buy is False and 0 < -amount <= spent, "invalid SELL principal")
        if spent + amount:
            self.open[market] = group, step, spent + amount
        # Same quote fees as the verified market tape. Check both totals below.
        net = (499 * F(price) * F(audit[2]) * int(audit[3]) + 501 * amount) / 500
        self.sells[group] += 1
        self.pnl[group] = self.pnl.get(group, F()) + net
        self.rp[group] = self.rp.get(group, F()) + max(F(), net)

    def transfer(self, event: Row) -> None:
        target = event["target_id"]
        group, step, cost = self.open.pop(event["source_id"])
        require(target not in self.open and cost == F(event["spent"]), "rename basis")
        self.open[target] = group, step, cost

    def finish(self, row: Row) -> Row:
        remaining: dict[int, F] = {}
        for group, _, cost in self.open.values():
            remaining[group] = remaining.get(group, F()) + cost
        require(
            sum(self.pnl.values()) == F(row["realized_pnl"])
            and sum(self.rp.values()) == F(row["realized_profit"])
            and sum(remaining.values()) == F(row["spent"])
            and sum(self.sells.values()) == row["sell_count"],
            "entry cohort accounting mismatch",
        )
        return dict(
            changed_step_buys=self.changed,
            by_entry_step={
                step: dict(
                    sells=self.sells[step],
                    pnl=str(self.pnl.get(step, 0)),
                    rp=str(self.rp.get(step, 0)),
                    remaining=str(remaining.get(step, 0)),
                )
                for step in sorted(self.sells.keys() | remaining.keys())
            },
        )


def possible_steps(profile: Row) -> set[int]:
    """Evaluate each distinct integer step through the guaranteed floor."""
    if "top_rank_v1" in profile:
        return set(policy_steps(profile))
    if spec := profile.get("path_power_v1"):
        cap, power = spec["max_pct"], spec["exponent"]
        return {path_step(cap, power, q) for q in range(1, 2 * cap + 1)}
    width = profile["split_v1"]["buy_increment"]
    return set(range(max(3, width), 51, width))


def measure(root: Path) -> list[Row]:
    status = run.read_json(root / "status.json")
    require(
        status["status"] == "COMPLETE"
        and run.sha256(root / "results.json") == status["results_sha256"],
        "incomplete study",
    )
    data = {
        (row["config_id"], row["packet"]): row
        for row in json.loads((root / "results.json").read_bytes())
    }
    result: list[Row] = []
    for packet, hashes in status["packet_hashes"].items():
        tally: dict[str, Counter[tuple[int, int]]] = {}
        by_q: dict[str, Counter[str]] = {}
        cohorts = {cid: EntryCohorts() for cid, name in data if name == packet}
        with storage.packet_files(root / "runs" / packet, scratch=Path("/dev/shm")) as current:
            series = current / "engine/series.bin"
            require(run.sha256(series) == hashes["series.bin"], "unverified orders")
            for frame in _raw_frames(series):
                if frame["kind"] == "rename_v1" and frame["action"] == "transfer":
                    cohorts[frame["config_id"]].transfer(frame)
                if frame["kind"] != "portfolio_phase_v1" or not frame["fills"]:
                    continue
                cid = frame["config_id"]
                if cid not in tally:
                    tally[cid] = Counter()
                    by_q[cid] = Counter()
                policy = data[cid, packet]["mr_v1"]["listing_study_v1"].get("top_rank_v1")
                for fill, obs in zip(frame["fills"], frame["audit"], strict=True):
                    if fill[1] is True:
                        require(
                            len(obs) == (15 if policy else 14) and obs[13] >= 1,
                            "missing funded BUY level",
                        )
                        if policy:
                            require(top_step(policy["curve"], *obs[14]) == obs[11], "wrong top BUY")
                            by_q[cid][f"{obs[14][0]}:{obs[11]}"] += 1
                        tally[cid][obs[11], obs[13]] += 1
                    cohorts[cid].add(fill, obs)
        for (cid, name), row in data.items():
            if name != packet:
                continue
            counts = tally.get(cid, Counter())
            valid = possible_steps(row["mr_v1"]["listing_study_v1"])
            require(
                sum(counts.values()) == row["buy_count"]
                and {x for x, k in counts} <= valid
                and {int(x) for x in row["cycle_step_counts"]} <= valid
                and {int(x) for x in row["selected_by_step"]} <= valid,
                "inconsistent BUY step or count",
            )
            detail = cohorts[cid].finish(row)
            if "top_rank_v1" in row["mr_v1"]["listing_study_v1"]:
                detail["by_q_step"] = by_q.get(cid, Counter())
                detail["by_entry_q"] = detail.pop("by_entry_step")
            result.append(
                dict(
                    config=cid,
                    period=row["period"],
                    by_step_level=sorted((s, k, n) for (s, k), n in counts.items()),
                    buys=row["buy_count"],
                    first_level=sum(n for (s, k), n in counts.items() if k == 1),
                    maximum_step_buys=sum(n for (s, k), n in counts.items() if s == max(valid)),
                    cycles=sum(row["cycle_step_counts"].values()),
                    levels=sum(row["cycle_level_counts"].values()),
                    **detail,
                )
            )
    require(len(result) == status["total"], "missing cases")
    return result


if __name__ == "__main__":
    rows = [r for folder in sys.argv[2:] for r in measure(Path(folder))]
    with Path(sys.argv[1]).open("x") as out:
        json.dump(rows, out, allow_nan=False)
    print(len(rows), "scenarios", sum(x["buys"] for x in rows), "BUY")
