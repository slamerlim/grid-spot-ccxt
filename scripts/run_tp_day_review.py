"""One additional LIMIT review after a day, and separate 50% depth controls."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_fast import BASES, MINUTE, MINUTE_SHA

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/tp-fast-24m-20261208")
PARENT_SHA = "0c2a36a45421c8308067db959b1797b1505b9623f0eb736c3857eb11c94f3bbd"
ARMS = ["D/signal", "D-day/signal", "A/signal", "A-day/signal"]
SCHEMA = "grid-tp-one-day-review-results-v1"
FLAG = "review_pending_sell_once_after_day_v1"


def prepare(root: Path) -> Row:
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    old = run.read_json(verified(PARENT / "study.json", pub["study_sha256"]))
    earlier = run.read_json(verified(MINUTE / "publication.json", MINUTE_SHA))
    validation = run.read_json(root / "validation.json")
    binary = verified(root / "build/grid_backtest", validation["binary_sha256"])
    for name, sha in validation["evidence"].items():
        verified(root / name, sha)
    require(
        validation["status"] == pub["status"] == earlier["status"] == "VERIFIED"
        and old["window"] == list(WINDOWS["continuous"])
        and old["records"] == EXPECTED["continuous"],
        "unverified engine or historical window",
    )
    (root / "inputs").mkdir(exist_ok=True)
    configs: Row = {}
    refs: Row = {}
    controls: Row = {}
    for family in ("D", "A"):
        orig_group = family + ("-control/signal" if family == "D" else "-control/minute")
        originals = old["configs"][orig_group]
        expected = {v for k, v in BASES.items() if k.startswith(family)}
        require(
            {c["id"] for c in originals} == expected
            and all(c["grid_depth_pct"] == "60" for c in originals),
            "control parameters changed",
        )
        configs[family + "/signal"] = list(originals)
        if family == "D":
            configs["D/signal"] += [
                dict(c, id=c["id"] + "-d50", grid_depth_pct="50") for c in originals
            ]
        configs[family + "-day/signal"] = list(originals)
        for order in ORDERS:
            src = old["references"][f"{family}-control/{order}"]
            template = run.read_json(verified(Path(src["path"]), src["sha256"]))
            require(
                template["execution_model"] == "limit_orders_v1"
                and template["intraminute_order_v1"] == order.upper()
                and template["reprice_sell_on_scope_tp_v1"]
                and template["record_exit_episodes_v1"]
                and template["release_closed_pairs_on_global_tp_v1"]
                and bool(template.get("release_closed_pairs_on_venue_tp_v1")) == (family == "D")
                and not any(
                    template.get(k)
                    for k in (
                        FLAG,
                        "pending_sell_reprice_minutes_v1",
                        "hourly_pending_sell_reprice_v1",
                        "reprice_on_each_observation_v1",
                    )
                )
                and len(template["sources"]) == 5212
                and template["runtime_limits"] == old["limits"],
                "unexpected execution or repricing rules",
            )
            refs[family + "/" + order] = src
            path = root / "inputs" / f"{family}-day-{order}.json"
            replay.freeze(path, dict(template, **{FLAG: True}))
            refs[f"{family}-day/{order}"] = descriptor(path)
            source, parent, group = (
                (PARENT, pub, "D-control/signal")
                if family == "D"
                else (MINUTE, earlier, "A/signal")
            )
            key = group + "/" + order
            controls[f"{family}/{order}"] = descriptor(
                verified(source / "runs" / key / "verified.json", parent["groups"][key])
            )
    return replay.freeze(
        root / "study.json",
        dict(
            schema="grid-tp-one-day-review-study-v1",
            parent=descriptor(PARENT / "publication.json"),
            controls=controls,
            reused_controls={},
            references=refs,
            configs=configs,
            binary=descriptor(binary),
            validation=descriptor(root / "validation.json"),
            runner_sha256=run.sha256(Path(__file__)),
            group_runner_sha256=run.sha256(Path(replay.__file__)),
            limits=old["limits"],
            window=old["window"],
            records=old["records"],
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root.resolve(strict=True)
    replay.run_groups(root, prepare, ARMS, SCHEMA, fresh=16, reused=0)
