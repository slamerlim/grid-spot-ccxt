"""Replay the two-year leaders with a 15-minute SELL review, venue TP 3%, or top-12."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS, read_binary
from scripts.run_tp_exit_repricing import descriptor

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/tp-minute-24m-20261208")
PUBLICATION = "68e4942f5aa722c9ae2b589e3bc369cae5a9f649ae074ed0157c7eaafb57b5b5"
REPORT = "581d57d4f3ea04897768ffc85557731885e62c4d37eb10df24fc80732942e005"
ARMS = ["D/signal", "D/15min", "A/15min"]
CONTROL_TP = {"A": 6, "D": 4}
SCHEMA = "grid-tp-leaders-results-v1"


def configurations(controls: dict[str, Row]) -> dict[str, list[Row]]:
    a, d = controls["A"], controls["D"]
    for family, cfg in controls.items():
        model = dict(score="protected", weight="fixed", top_k=10)
        suffix = ""
        if family == "D":
            model["one_per_venue"] = True
            suffix = "-venue-seats"
        threshold = CONTROL_TP[family]
        require(
            cfg
            == dict(
                id=f"s10-t16-e{2 * threshold:02d}-g04+ps-k10-protected-fixed{suffix}",
                step_pct="5.0",
                tp_pct="8.0",
                exchange_tp_pct=f"{threshold}.0",
                global_tp_pct="2.0",
                grid_depth_pct="60",
                portfolio_selection_v1=model,
            ),
            "leader parameters differ from the agreed control",
        )
    tp3 = dict(d, id=d["id"].replace("-e08-", "-e06-"), exchange_tp_pct="3.0")
    top12 = dict(
        d,
        id=d["id"].replace("-k10-", "-k12-"),
        portfolio_selection_v1=dict(d["portfolio_selection_v1"], top_k=12),
    )
    return {"D/signal": [tp3, top12], "D/15min": [d], "A/15min": [a]}


def prepare(root: Path) -> Row:
    pub = run.read_json(verified(PARENT / "publication.json", PUBLICATION))
    report = run.read_json(verified(PARENT / "report-receipt.json", REPORT))
    prior = run.read_json(verified(PARENT / "study.json", pub["study_sha256"]))
    require(
        pub["status"] == report["status"] == "VERIFIED"
        and report["publication_sha256"] == PUBLICATION
        and prior["window"] == list(WINDOWS["continuous"])
        and prior["records"] == EXPECTED["continuous"],
        "wrong two-year publication",
    )
    previous = read_binary(PARENT / "comparison.bin", report["files"]["comparison.bin"])
    binary = prior["binary"]
    verified(Path(binary["path"]), binary["sha256"])
    check = prior["validation"]
    evidence = run.read_json(verified(Path(check["path"]), check["sha256"]))
    require(
        evidence["status"] == "VERIFIED" and evidence["binary_sha256"] == binary["sha256"],
        "validation belongs to another engine",
    )
    for name, sha in evidence["evidence"].items():
        verified(PARENT / name, sha)
    refs: Row = {}
    controls: Row = {}
    reused: Row = {}
    common = None
    for family, tp in CONTROL_TP.items():
        for policy in ("signal", "minute"):
            for order in ORDERS:
                key = f"{family}/{policy}/{order}"
                case_key = f"{family}/{tp}/{policy}/{order}"
                old = previous["rows"][case_key]
                stamp = verified(PARENT / "runs" / key / "verified.json", pub["groups"][key])
                receipt = run.read_json(stamp)
                ex = receipt["execution"]
                require(
                    receipt["identity"]["scenario"] == key
                    and receipt["identity"]["study"] == pub["study_sha256"]
                    and receipt["records"] == prior["records"]
                    and ex["exit_code"] == 0
                    and not ex["resource_error"]
                    and not ex["cancelled"]
                    and ex["binary_sha256"] == binary["sha256"],
                    "unbound leader control",
                )
                plan_path = verified(Path(ex["command"][-1]), ex["plan_sha256"])
                plan = run.read_json(plan_path)
                (cfg,) = [c for c in plan["configurations"] if c["id"] == old["id"]]
                require(
                    controls.setdefault(family, cfg) == cfg, "inconsistent price-order controls"
                )
                require(
                    plan["reprice_sell_on_scope_tp_v1"] is True
                    and plan["record_tp_sell_wait_v1"] is True
                    and plan["record_tp_signals_v1"] is True
                    and plan["release_closed_pairs_on_global_tp_v1"] is True
                    and bool(plan.get("release_closed_pairs_on_venue_tp_v1")) == (family == "D")
                    and plan.get("pending_sell_reprice_minutes_v1", 0) == int(policy == "minute")
                    and not plan.get("hourly_pending_sell_reprice_v1")
                    and plan["observed_bars_v1"] is True
                    and plan["wide_control_risk_v1"] is True
                    and plan["execution_model"] == "limit_orders_v1"
                    and plan["intraminute_order_v1"] == order.upper()
                    and [plan["start_ms"], plan["end_ms"]] == prior["window"]
                    and plan["runtime_limits"] == prior["limits"]
                    and len(plan["sources"]) == 5212
                    and len({s["venue"] for s in plan["sources"]}) == 7,
                    "source roster or execution settings differ",
                )
                ignored = {
                    "output_dir",
                    "resume",
                    "configurations",
                    "intraminute_order_v1",
                    "release_closed_pairs_on_venue_tp_v1",
                    "pending_sell_reprice_minutes_v1",
                }
                digest = _digest({k: v for k, v in plan.items() if k not in ignored})
                require(common in (None, digest), "unmatched common input between leader controls")
                common = digest
                compact = read_binary(stamp.parent / "results.bin", receipt["results_sha256"])[
                    cfg["id"]
                ]
                require(
                    compact["trade_hash"] == old["money"]["trade_hash"]
                    and compact["pairs"] == old["money"]["pairs"],
                    "control fingerprint differs",
                )
                if policy == "signal":
                    refs[f"{family}/{order}"] = descriptor(plan_path)
                reused[case_key] = dict(**descriptor(stamp), **compact)
    return replay.freeze(
        root / "study.json",
        dict(
            schema="grid-tp-leaders-study-v1",
            parent=descriptor(PARENT / "publication.json"),
            parent_report=descriptor(PARENT / "report-receipt.json"),
            binary=binary,
            validation=check,
            window=prior["window"],
            records=prior["records"],
            limits=prior["limits"],
            matched_inputs_sha256=common,
            references=refs,
            configs=configurations(controls),
            reused_controls=reused,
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
        replay.run_groups(root, prepare, ARMS, SCHEMA, fresh=8, reused=8)
