"""A trade-ledger oracle for monthly occupied cost, with a boundary, gap and resume."""

import os
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_sweep_limit_orders import plan_for, trades


def test_month_integral(tmp_path: Path) -> None:
    binary = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not binary:
        pytest.skip("requires research binary")
    engine = Path(binary)
    feb = 31 * 1440
    offsets = [feb - 2, feb - 1, feb, feb + 1, feb + 10]
    markets = [
        source(tmp_path / "data", "gate", "A", [100, 90, 80, 132, 115], offsets),
        source(tmp_path / "data", "okx", "B", [110, 110, 100, 104, 104], offsets),
    ]
    base = plan_for(markets, tmp_path)
    flags = dict(record_monthly_holding_v1=True)

    def play(name: str, observe: bool) -> dict[str, Any]:
        d = tmp_path / name
        row: dict[str, Any] = run.engine_run(
            engine, dict(base, **(flags if observe else {}), output_dir=str(d / "engine")), d
        )["summary"]["configurations"][0]
        return row

    old, new = play("old", False), play("new", True)
    monthly = new["aggregate_cycles"].pop("monthly_holding_v1")
    assert new == old and len(monthly) == 2
    events = trades(tmp_path / "new")
    for i, venue in enumerate(("gate", "okx")):
        spent = F(0)
        last = START + offsets[0] * 60000
        for edge, scopes in monthly:
            purchased, area = F(0), F(0)
            for e in events:
                t = e["timestamp_ms"]
                if e["source_id"].split(":")[0] != venue or not last <= t < edge:
                    continue
                area += spent * (t - last)
                last = t
                if e["side"] == "BUY":
                    spent += F(e["cost"])
                    purchased += F(e["cost"])
                else:
                    spent = F(0)
            area += spent * (edge - last)
            assert [purchased, area, spent] == list(map(F, scopes[i]))
            last = edge
    stop, restart = tmp_path / "stop", tmp_path / "restore"
    run.engine_run(
        engine,
        dict(base, **flags, stop_after_blocks=2, output_dir=str(stop / "engine")),
        stop,
        expected_codes=(3,),
    )
    restart.mkdir()
    resumed = run.engine_run(engine, run.copy_checkpoint(engine, stop, restart), restart)[
        "summary"
    ]["configurations"][0]
    assert monthly == resumed["aggregate_cycles"].pop("monthly_holding_v1") and resumed == old
