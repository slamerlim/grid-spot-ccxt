"""Fixed annual S08 neighbourhood and its exact, publication-bound comparison."""

from __future__ import annotations

import hashlib
import os
import zlib
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as runner
from scripts.results_accounting import annual_rp_per_month, verified

CONTROL = "s08-t16-e08-g04"
ORDERS = ("ohlc", "olhc")
WINDOW = [1761955200000, 1793491200000]
RECORDS = 1_721_389_079
PUBLIC = Path("/opt/grid-runs/results-viewer-ssh") / CONTROL


def configurations(extension: bool = False) -> list[dict[str, str]]:
    return [
        {
            "id": f"s{step:02d}-t{tp:02d}-e08-g04",
            "step_pct": str(step / 2),
            "tp_pct": str(tp / 2),
            "exchange_tp_pct": "4.0",
            "global_tp_pct": "2.0",
            "grid_depth_pct": "60",
        }
        for step in range(6, 11)
        for tp in (range(25, 31) if extension else range(16, 25))
    ]


def compare_rows(rows: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare the same annual RP statistic in both paths, before display rounding."""
    control = {order: annual_rp_per_month(rows[CONTROL][order]) for order in ORDERS}
    ranked = []
    for cid, paths in rows.items():
        rates = [annual_rp_per_month(paths[o]) for o in ORDERS]
        valid = [v for v in rates if v is not None]
        worst = min(valid) if len(valid) == 2 else None
        ranked.append(
            dict(
                id=cid,
                paths=paths,
                rates=rates,
                worst=worst,
                target=worst is not None and worst >= 10,
                deltas=[
                    v - ref if v is not None and ref is not None else None
                    for v, ref in zip(rates, control.values(), strict=True)
                ],
            )
        )
    return sorted(
        ranked,
        key=lambda r: (
            r["worst"] is None,
            -(r["worst"] or 0),
            -max((v for v in r["rates"] if v is not None), default=0),
            r["id"],
        ),
    )


def public_root() -> Path:
    return Path(os.environ.get("GRID_S08_ROOT", str(PUBLIC)))


def write_report(root: Path, study_sha: str, rows: dict[str, Any], phase: str) -> None:
    blob = zlib.compress(msgpack.packb(rows, use_bin_type=True), 3)
    digest = hashlib.sha256(blob).hexdigest()
    path = root / f"comparison-{digest}.bin"
    if not path.exists():
        tmp = path.with_suffix(".tmp")
        with tmp.open("wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    verified(path, digest)
    runner.write_json(
        root / "comparison.json",
        dict(study_sha256=study_sha, phase=phase, configurations=len(rows), sha256=digest),
    )


def read_report(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    head = runner.read_json(root / "comparison.json")
    if head["study_sha256"] != runner.read_json(root / "current.json")["study_sha256"]:
        raise ValueError("Comparison and control belong to different studies")
    digest = head["sha256"]
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Invalid comparison digest")
    rows = msgpack.unpackb(
        zlib.decompress(verified(root / f"comparison-{digest}.bin", digest).read_bytes()), raw=False
    )
    if len(rows) != head["configurations"] or CONTROL not in rows:
        raise ValueError("Incomplete comparison")
    return head, rows


def card_path(root: Path) -> tuple[Path, str]:
    head = runner.read_json(root / "current.json")
    if head["edition"] not in ("monthly", "hourly"):
        raise ValueError("Unknown control publication")
    path = verified(root / head["edition"] / "publication.json", head["sha256"])
    if runner.read_json(path).get("study_sha256") != head["study_sha256"]:
        raise ValueError("Control publication belongs to another study")
    return path, head["sha256"]
