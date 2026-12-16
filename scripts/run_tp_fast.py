"""Two-year matched LIMIT exits. Start and resume under the ordinary research worker lock."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_leaders
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS
from scripts.run_tp_exit_repricing import descriptor

Row = dict[str, Any]
MINUTE = run_tp_leaders.PARENT
MINUTE_SHA = run_tp_leaders.PUBLICATION
PARENT = Path("/opt/grid-runs/tp-leaders-15m-24m-20261208")
PARENT_SHA = "b745ed5543ab8e343dff33aadf04c47962b37006bde98dcc0b80aff6d619698c"
SCHEMA = "grid-observed-exit-results-v1"
ARMS = ["D-each/signal", "A-each/signal", "D-control/signal", "A-control/minute"]
BASES = {
    "A": "s10-t16-e12-g04+ps-k10-protected-fixed",
    "D10": "s10-t16-e08-g04+ps-k10-protected-fixed-venue-seats",
    "D12": "s10-t16-e08-g04+ps-k12-protected-fixed-venue-seats",
}


def prepare(root: Path) -> Row:
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    earlier = run.read_json(verified(MINUTE / "publication.json", MINUTE_SHA))
    prior = run.read_json(verified(PARENT / "study.json", pub["study_sha256"]))
    require(
        pub["status"] == earlier["status"] == "VERIFIED"
        and pub["parent"]["sha256"] == MINUTE_SHA
        and prior["window"] == list(WINDOWS["continuous"])
        and prior["records"] == EXPECTED["continuous"],
        "study does not extend the verified continuous two-year window",
    )
    evidence = run.read_json(root / "validation.json")
    binary = verified(root / "build/grid_backtest", evidence["binary_sha256"])
    require(evidence["status"] == "VERIFIED", "missing native validation")
    for name, sha in evidence["evidence"].items():
        verified(root / name, sha)
    configs: dict[str, list[Row]] = {key: [] for key in ARMS}
    refs: Row = {}
    controls: Row = {}
    common = None
    (root / "inputs").mkdir(exist_ok=True)
    for base, cid in BASES.items():
        family = base[0]
        control_policy = "minute" if family == "A" else "signal"
        refroot, previous = (PARENT, pub) if base == "D12" else (MINUTE, earlier)
        for order in ORDERS:
            key = f"{family}/{control_policy}/{order}"
            stamp = verified(refroot / "runs" / key / "verified.json", previous["groups"][key])
            receipt = run.read_json(stamp)
            ex = receipt["execution"]
            require(
                receipt["identity"]["study"] == previous["study_sha256"]
                and receipt["identity"]["scenario"] == key
                and receipt["records"] == prior["records"]
                and ex["exit_code"] == 0
                and not ex["resource_error"]
                and not ex["cancelled"]
                and ex["binary_sha256"] == prior["binary"]["sha256"],
                "unbound archived control",
            )
            plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
            (cfg,) = [c for c in plan["configurations"] if c["id"] == cid]
            top = 12 if base == "D12" else 10
            rule: Row = dict(top_k=top, score="protected", weight="fixed")
            if family == "D":
                rule["one_per_venue"] = True
            threshold = 6 if family == "A" else 4
            require(
                cfg
                == dict(
                    id=cid,
                    grid_depth_pct="60",
                    step_pct="5.0",
                    tp_pct="8.0",
                    global_tp_pct="2.0",
                    exchange_tp_pct=f"{threshold}.0",
                    portfolio_selection_v1=rule,
                ),
                "control parameters changed",
            )
            require(
                bool(plan.get("release_closed_pairs_on_venue_tp_v1")) == (family == "D")
                and plan["release_closed_pairs_on_global_tp_v1"]
                and plan["reprice_sell_on_scope_tp_v1"]
                and plan["record_tp_signals_v1"]
                and plan["record_tp_sell_wait_v1"]
                and plan["record_month_end_reserves_v1"]
                and plan["wide_control_risk_v1"]
                and plan["observed_bars_v1"]
                and plan["execution_model"] == "limit_orders_v1"
                and plan["intraminute_order_v1"] == order.upper()
                and plan.get("pending_sell_reprice_minutes_v1", 0) == int(family == "A")
                and not plan.get("hourly_pending_sell_reprice_v1")
                and len(plan["sources"]) == 5212
                and len({s["venue"] for s in plan["sources"]}) == 7
                and [plan["start_ms"], plan["end_ms"]] == prior["window"]
                and plan["runtime_limits"] == prior["limits"],
                "unmatched source, placement, observation or execution rules",
            )
            plan = {
                k: v
                for k, v in plan.items()
                if k
                not in {"pending_sell_reprice_minutes_v1", "configurations", "output_dir", "resume"}
            }
            digest = _digest(
                {
                    k: v
                    for k, v in plan.items()
                    if k not in {"intraminute_order_v1", "release_closed_pairs_on_venue_tp_v1"}
                }
            )
            require(common in (None, digest), "unmatched historical inputs")
            common = digest
            controls[f"{base}/{order}"] = dict(**descriptor(stamp), id=cid)
            for kind, policy in (("control", control_policy), ("each", "signal")):
                group = f"{family}-{kind}"
                path = root / "inputs" / f"{group}-{order}.json"
                template = dict(plan, record_exit_episodes_v1=True)
                if kind == "each":
                    template["reprice_on_each_observation_v1"] = True
                replay.freeze(path, template)
                refs[f"{group}/{order}"] = descriptor(path)
                if order == ORDERS[0]:
                    rows = configs[f"{group}/{policy}"]
                    rows.append(cfg)
                    if family == "D" and kind == "each":
                        rows.extend(
                            [
                                dict(
                                    cfg,
                                    id=cid + "-age30-tp4",
                                    holding_tp_cap_v1=dict(days=30, tp_half=8),
                                ),
                                dict(cfg, id=cid + "-d50", grid_depth_pct="50"),
                            ]
                        )
    return replay.freeze(
        root / "study.json",
        dict(
            schema="grid-observed-exit-study-v1",
            parent=descriptor(PARENT / "publication.json"),
            parent_report=descriptor(PARENT / "report-receipt.json"),
            archived_controls=controls,
            reused_controls={},
            configs=configs,
            references=refs,
            binary=descriptor(binary),
            validation=descriptor(root / "validation.json"),
            records=prior["records"],
            limits=prior["limits"],
            window=prior["window"],
            matched_inputs_sha256=common,
            runner_sha256=run.sha256(Path(__file__)),
            group_runner_sha256=run.sha256(Path(replay.__file__)),
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if args.action == "prepare":
        prepare(root)
    else:
        replay.run_groups(root, prepare, ARMS, SCHEMA, fresh=20, reused=0)
