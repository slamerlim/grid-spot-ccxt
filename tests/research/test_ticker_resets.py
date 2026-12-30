"""A reused ticker must have the same ranking history as a fresh listing."""

import json
import subprocess
from pathlib import Path

import pytest

from scripts import research_sweep as runner
from tests.research.test_delist_execution import calendar
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_sweep_portfolio_selection import (
    decode_features,
    plan_for,
    prepare_feature_plan,
)
from tests.research.test_tp_fast_replay import engine as engine


@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize("resume", [60, 62])
def test_relisting_erases_old_asset_history(
    engine: Path, tmp_path: Path, observed: bool, resume: int
) -> None:
    prices = [10 + (i // 15) % 2 for i in range(60)]
    new = [1000 + (i // 15) % 2 for i in range(resume, 150)]
    a = source(tmp_path / "raw", "gate", "A", prices + new, [*range(60), *range(resume, 150)])
    b = source(tmp_path / "raw", "gate", "B", new, list(range(resume, 150)))
    c = source(tmp_path / "raw", "gate", "C", prices)  # No quotes since the relisting.
    markets = [a, b, c]
    path, out = prepare_feature_plan(tmp_path / "features", markets, 3)
    # C's delisting is announced before A's, but C reopens later.
    resets = [
        dict(id=m["id"], sha256=m["sha256"], at_ms=START + at * 60_000)
        for m, at in ((a, resume), (c, resume + 1))
    ]
    plan = dict(
        json.loads(path.read_bytes()),
        schema="grid-portfolio-selection-features-v2",
        bar_minutes=15,
        observed_bars_v1=observed,
        ticker_resets_v1=resets,
    )
    runner.write_json(path, plan)
    done = subprocess.run(
        [engine, "selection-features", path], capture_output=True, check=True, timeout=30
    )
    rows = decode_features(out)
    start = (resume + 14) // 15
    assert rows[a["id"]][start - 1][2] > 0
    assert rows[a["id"]][start:] == rows[b["id"]][start:]
    c_start = (resume + 1 + 14) // 15
    assert all(not any(r) for r in rows[c["id"]][c_start:])
    if observed:
        assert rows[a["id"]][7][3] == 15
    listing = calendar(c, block=57, stop=59, resume=resume + 1)
    listing["events"].extend(calendar(a, block=58, stop=59, resume=resume)["events"])
    directory = tmp_path / "full"
    replay = dict(
        plan_for(markets, directory, {"parts": json.loads(done.stdout)["parts"]}),
        selection_review_minutes=15,
        observed_bars_v1=observed,
        delistings_v1=listing,
    )
    runner.engine_run(engine, replay, directory)
    listing["events"][0]["resume_ms"] += 60_000
    bad = tmp_path / "mismatch"
    replay["output_dir"] = str(bad / "engine")
    assert "different relisting calendar" in run_failure(engine, replay, bad)


def test_unbound_or_duplicate_reset_is_rejected(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "raw", "gate", "A", [110, 90, 100])
    path, out = prepare_feature_plan(tmp_path / "features", [a], 1)
    plan = dict(
        json.loads(path.read_bytes()), schema="grid-portfolio-selection-features-v2", bar_minutes=15
    )
    reset = dict(id=a["id"], sha256=a["sha256"], at_ms=START + 60_000)
    for rows in [[dict(reset, sha256="0" * 64)], [reset, reset], [dict(reset, at_ms=START + 1)]]:
        runner.write_json(path, dict(plan, ticker_resets_v1=rows))
        done = subprocess.run([engine, "selection-features", path], capture_output=True, timeout=30)
        assert done.returncode != 0 and b"ticker reset" in done.stderr
        assert not out.exists()
