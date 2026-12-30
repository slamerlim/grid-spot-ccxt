"""R10. Compare single LIMIT strategies on the original two market windows."""

from __future__ import annotations

import argparse
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_daily_balances import Batch, replay_plan
from scripts.run_global_tp_release import ORDERS, WINDOWS, save_binary
from scripts.run_stability import PARENTS, ROOT, current_plan, inputs, replay, status

Row = dict[str, Any]
BASE = ROOT / "top-cadence-20261206-7i1ek251"
ANNUAL = BASE / "runs/b15-r15/annual/ohlc/.000000-yuqid0lx/plan.json"
ANNUAL_SHA = "2c5858ffdda3ce24e2553ab0e05269c3378ed9db98684cd0e1e2089354b3e9b2"
COMPLETE = BASE / "features/15/verified.json"
COMPLETE_SHA = "2c8943172bdc10139b375c3e96f4d870a52dd4ea8abdf451c4454ac7d87a5f9c"
R2_SHA = "bc2967bc31190e0424aa92f5b6a19232bde1f4846f5e91b744b26cbf75628662"
GROUPS = ("standard", "complete", "observed")
READERS = 6  # Four standard packets x 7 plus two 15-minute packets x 2.


@dataclass(frozen=True)
class Arm:
    number: int
    step: int
    coin: int
    venue: int
    depth: int
    top: int
    review: int
    age: int
    lower: int = 0

    @property
    def group(self) -> str:
        return (
            "complete"
            if self.number in (7, 8)
            else "observed"
            if self.number in (9, 10)
            else "standard"
        )

    def config(self) -> Row:
        seats = self.number not in (7, 9)
        key = f"s{2 * self.step:02d}-t{2 * self.coin:02d}-e{2 * self.venue:02d}-g04"
        key += f"+ps-k{self.top}-protected-fixed"
        policy: Row = dict(score="protected", top_k=self.top, weight="fixed")
        if seats:
            key += "-venue-seats"
            policy["one_per_venue"] = True
        row: Row = dict(
            step_pct=f"{self.step}.0",
            tp_pct=f"{self.coin}.0",
            exchange_tp_pct=f"{self.venue}.0",
            global_tp_pct="2.0",
            grid_depth_pct=str(self.depth),
            portfolio_selection_v1=policy,
            record_portfolio_phases_v1=True,
        )
        if self.age:
            key += f"-d{self.depth}-a{self.age}-cancel-ranktp{self.lower}-ranked"
            row["addition_age_v1"] = dict(days=self.age, resting_buy="cancel")
            row["rank_exit_v1"] = dict(lower_tp_points=self.lower, resting_buy="ranked")
        else:
            key += f"-r15-{self.group}"
        if self.review == 120:
            key += "-r120"
            row["two_hour_review_v1"] = True
        if self.number == 15:
            key += "-out"
            row["rank_exit_v1"]["trigger"] = "confirmed_at_departure"
        key += "-v2-skip"
        if self.number in (14, 15):
            row.update(tp_freshness_v1="portfolio", global_minimum_restart_v1=True)
            key += "-portfolio-restart"
        return dict(row, id=key)


ARMS = (
    Arm(1, 5, 7, 5, 50, 16, 120, 30),
    Arm(2, 6, 8, 3, 60, 16, 60, 21, 1),
    Arm(3, 2, 5, 3, 45, 22, 120, 30),
    Arm(4, 5, 7, 4, 50, 16, 120, 30),
    Arm(5, 5, 8, 4, 55, 16, 60, 21, 1),
    Arm(6, 5, 8, 3, 55, 16, 60, 21, 1),
    *(Arm(i, 5, 8, 5, 60, 20, 15, 0) for i in range(7, 11)),
    Arm(11, 5, 7, 5, 50, 16, 120, 21),
    Arm(12, 6, 8, 3, 50, 16, 60, 21, 1),
    Arm(13, 5, 8, 3, 60, 16, 60, 21, 1),
    Arm(14, 6, 8, 2, 55, 14, 60, 21, 1),
    Arm(15, 2, 5, 3, 60, 10, 120, 30, 1),
)
BY_ID = {a.config()["id"]: a for a in ARMS}


def configurations(group: str) -> list[Row]:
    require(group in GROUPS, "unknown single strategy group")
    return [a.config() for a in ARMS if a.group == group]


def make_inputs(binary: Path, root: Path, observed: Path) -> dict[str, Row]:
    standard, legs = inputs()
    require(
        len(BY_ID) == 15 and ARMS[0].config() == dict(legs[0], id=legs[0]["id"] + "-v2-skip"),
        "changed R2 anchor",
    )
    annual = run.read_json(verified(ANNUAL, ANNUAL_SHA))
    original = next(
        c for c in annual["configurations"] if c["id"] == "s10-t16-e10-g04+ps-k20-protected-fixed"
    )
    require(
        annual["sources"] == standard["sources"]
        and annual["selection_review_minutes"] == 15
        and ARMS[6].config()
        == dict(original, record_portfolio_phases_v1=True, id=ARMS[6].config()["id"]),
        "different 15-minute control",
    )
    complete = run.read_json(verified(COMPLETE, COMPLETE_SHA))["receipt"]
    proof = run.read_json(observed)
    partial = proof["receipt"]
    require(
        proof["status"] == "VERIFIED"
        and proof["audit"]["observed"] is True
        and proof["audit"]["cells"] == 5212 * 70752
        and proof["plan_sha256"] == run.sha256(observed.with_name("plan.json"))
        and partial["plan_sha256"]
        == "ce497e700d60a9074a022196276d3977b106b537d73f5375a0e4d39e7eeb4b3b"
        and all(p["plan_sha256"] == partial["plan_sha256"] for p in partial["parts"])
        and complete["parts"] == annual["selection_features"]["parts"]
        and all(
            partial[k] == complete[k]
            for k in (
                "trade_count",
                "bar_minutes",
                "frame_count",
                "source_manifest_sha256",
                "scanned_records",
            )
        )
        and len(partial["parts"]) == len(complete["parts"]) == 4
        and {p["sha256"] for p in partial["parts"]}.isdisjoint(
            p["sha256"] for p in complete["parts"]
        ),
        "incorrect feature universe or coverage",
    )
    for key, value in standard.items():
        if key.startswith("record_") or key == "buy_age_tp_study_v1":
            annual[key] = value
    groups = dict(
        standard=standard,
        complete=annual,
        observed=dict(
            annual, observed_bars_v1=True, selection_features=dict(parts=partial["parts"])
        ),
    )
    plans = {}
    for group, base in groups.items():
        for n in (24, 12):
            start, end = WINDOWS["annual" if n == 12 else "continuous"]
            for order in ORDERS:
                name = f"{n}-{order}-{group}"
                cfg = dict(
                    current_plan(base),
                    start_ms=start,
                    end_ms=end,
                    configurations=configurations(group),
                    single_daily_v1=True,
                    balance_statistics="daily",
                    grid_buy_policy_v2="skip",
                    intraminute_order_v1=order.upper(),
                    checkpoint_seconds=300,
                )
                slots = 7 if group == "standard" else 2
                plans[name] = replay_plan(Batch(binary, cfg), root / name, slots, READERS)
    return plans


def control(folder: Path, rows: list[Row]) -> None:
    from scripts.run_global_tp_release import read_binary

    results = folder.parent.parent / "stability-r2/verified"
    reference = run.read_json(verified(results / "verified.json", R2_SHA))
    name = folder.name.replace("-standard", "-skip") + ".bin"
    baseline = read_binary(results / name, reference["files"][name])
    (first,) = [r for r in rows if r["number"] == 1]
    (old,) = [r for r in baseline if r["cids"] == first["cids"]]
    for key in (
        "daily",
        "tp",
        "monthly_rp",
        "monthly_peak",
        "peak",
        "rp",
        "drawdown",
        "exact_holding",
        "trade_hash",
        "capital",
        "venues",
    ):
        require(first[key] == old[key], f"R2 control differs in {key}")


def collect_one(folder: Path, output: Path) -> int:
    from scripts.stability_metrics import collect

    n, order, group = folder.name.split("-")
    rows = collect(folder, int(n), order, "skip")
    require(
        [r["cids"] for r in rows] == [[c["id"]] for c in configurations(group)],
        "incomplete single packet",
    )
    if group == "standard" and rows[0]["delay"]:
        # Only the archived cooldown study has the same execution model as R2.
        control(folder, rows)
    save_binary(output / (folder.name + ".bin"), rows)
    return len(rows)


def publish(root: Path, plans: dict[str, Row]) -> None:
    out = Path(tempfile.mkdtemp(prefix=".analysis-", dir=root))
    status(root, "VERIFYING", verified_rows=0)
    count = 0
    with ProcessPoolExecutor(max_workers=5) as pool:
        for name, job in [(k, pool.submit(collect_one, root / k, out)) for k in plans]:
            count += job.result()
            status(root, "VERIFYING", verified_rows=count, last=name)
    require(count == 60, "missing single strategy scenarios")
    status(root, "AUDITING", verified_rows=count)
    from scripts.stability_leader_report import report

    report(root, out, plans)
    run.write_json(
        out / "verified.json",
        dict(
            trajectories=count,
            study=run.sha256(root / "study.json"),
            files={f.name: run.sha256(f) for f in out.iterdir() if f.is_file()},
            receipts={k: run.sha256(root / k / "verified.json") for k in plans},
            analysis={f.name: run.sha256(f) for f in Path(__file__).parent.glob("stability_*.py")},
        ),
    )
    out.rename(root / "verified")
    status(
        root, "COMPLETE", verified_rows=count, receipt=run.sha256(root / "verified/verified.json")
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--observed", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    root, binary, observed = (
        args.root.resolve(),
        args.binary.resolve(strict=True),
        args.observed.resolve(strict=True),
    )
    plans = make_inputs(binary, root, observed)
    manifest = dict(
        schema="grid-stability-v10",
        binary=run.sha256(binary),
        parents=[list(p) for p in PARENTS],
        annual=ANNUAL_SHA,
        features=[COMPLETE_SHA, run.sha256(observed)],
        r2=R2_SHA,
        packets=list(plans),
        windows={k: list(v) for k, v in WINDOWS.items()},
        assumptions="historical_LIMIT_simulation",
        threads=32,
        configurations=[a.config() for a in ARMS],
        weights=[1],
        readers=READERS,
        grid_policies=["skip"],
    )
    if args.resume:
        require(
            run.read_json(root / "study.json") == manifest and not (root / "verified").exists(),
            "changed or already published study",
        )
    else:
        root.mkdir(parents=True)
        run.write_json(root / "study.json", manifest)
    try:
        replay(root, binary, plans, readers=READERS)
        publish(root, plans)
    except Exception as exc:
        status(
            root,
            "INTERRUPTED" if isinstance(exc, InterruptedError) else "FAILED",
            error=str(exc),
            completed=[n for n in plans if (root / n / "verified.json").exists()],
        )
        raise


if __name__ == "__main__":
    main()
