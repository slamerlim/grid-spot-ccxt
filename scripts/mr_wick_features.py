"""Bind a read-only hourly wick cache to the exact MR roster and rule epochs."""

import json
import subprocess
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified


def prepare(base: dict[str, Any], dest: Path, abn_binary: Path) -> dict[str, str]:
    dest.mkdir(parents=True, exist_ok=True)
    plan = {key: base[key] for key in ("selection_features", "market_rules_v1")}
    source = dest / "plan.json"
    flags = dest / "flags.bin"
    receipt = dest / "receipt.json"
    if not receipt.exists():
        run.write_json(source, plan)
        output = subprocess.check_output([abn_binary, source, flags, "32", "--wicks"])
        run.write_json(receipt, json.loads(output))
    proof = run.read_json(receipt)
    require(
        run.read_json(source) == plan
        and proof["schema"] == "grid-wick-receipt-v1"
        and proof["path"] == str(flags)
        and proof["trade_count"] == len(base["sources"])
        and proof["counts"]
        and proof["scanned_records"] > 0,
        "invalid wick feature receipt",
    )
    verified(flags, proof["sha256"])
    return {"path": str(flags), "sha256": proof["sha256"]}
