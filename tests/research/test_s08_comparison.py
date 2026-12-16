from __future__ import annotations

import hashlib
import os
import struct
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts import run_s08_study as worker
from scripts import s08_comparison as s08
from scripts.results_accounting import _blocks, annual_rp_per_month
from scripts.results_viewer_jobs import DetailCatalog

from .test_research_sweep_gap_policy import START, source


def test_grid_and_exact_target() -> None:
    a, b = s08.configurations(), s08.configurations(True)
    assert (len(a), len(b), len({c["id"] for c in a + b})) == (45, 30, 75)
    assert {Fraction(c["tp_pct"]) for c in a + b} == {Fraction(t, 2) for t in range(16, 31)}
    assert {Fraction(c["step_pct"]) for c in a + b} == {Fraction(t, 2) for t in range(6, 11)}
    assert all(
        c["grid_depth_pct"] == "60"
        and c["global_tp_pct"] == "2.0"
        and c["exchange_tp_pct"] == "4.0"
        for c in a + b
    )

    def path(rp: str, peak: str = "100") -> dict[str, str]:
        return dict(rp=rp, spent_max=peak, total_pnl="9999999")

    results = {
        s08.CONTROL: dict(ohlc=path("240", "200"), olhc=path("119.99999999999999999")),
        "a": dict(ohlc=path("120"), olhc=path("126")),
        "b": dict(ohlc=path("126"), olhc=path("120")),
        "c": dict(ohlc=path("0", "0"), olhc=path("240")),
    }
    ranked = s08.compare_rows(results)
    assert [r["id"] for r in ranked] == ["a", "b", s08.CONTROL, "c"]
    assert [r["target"] for r in ranked] == [True, True, False, False]
    assert ranked[0]["deltas"][0] == 0 and ranked[-1]["worst"] is None
    assert annual_rp_per_month(path("-12")) == -1
    assert annual_rp_per_month(path("0", "0")) is None
    assert annual_rp_per_month(path("240", "200"), "usdt") == 20
    assert annual_rp_per_month(path("0", "0"), "usdt") == 0
    assert annual_rp_per_month(path("-1", "2"), "usdt") == -Fraction(1, 12)


def test_dependency_and_report_integrity(tmp_path: Path) -> None:
    runner.write_json(tmp_path / "study.json", {"arms": ["risk", "profile_risk"]})
    key = runner.sha256(tmp_path / "study.json")
    assert not worker.risk_ready(tmp_path, key)
    with pytest.raises(ValueError):
        worker.risk_ready(tmp_path, "0" * 64)
    receipt: dict[str, Any] = dict(
        schema="grid-matched-controls-risk-v1",
        status="VERIFIED",
        study_sha256=key,
        trajectories=14602,
        reports={},
        shards={},
    )
    for arm in ("profile", "risk", "profile_risk"):
        report = tmp_path / f"{arm}-comparison.md"
        report.write_text(arm)
        receipt["reports"][arm] = runner.sha256(report)
        for order in s08.ORDERS:
            receipt["shards"][f"{arm}/annual/{order}"] = [
                dict(first=0, end=101 if arm == "profile" else 3600)
            ]
    runner.write_json(tmp_path / "publication.json", dict(receipt, trajectories=14600))
    with pytest.raises(ValueError):
        worker.risk_ready(tmp_path, key)
    runner.write_json(tmp_path / "publication.json", receipt)
    assert worker.risk_ready(tmp_path, key)
    receipt["shards"]["profile_risk/annual/olhc"][0]["end"] -= 1
    runner.write_json(tmp_path / "publication.json", receipt)
    with pytest.raises(ValueError, match="Incomplete risk series"):
        worker.risk_ready(tmp_path, key)
    receipt["shards"]["profile_risk/annual/olhc"][0]["end"] += 1
    runner.write_json(tmp_path / "publication.json", receipt)
    (tmp_path / "risk-comparison.md").write_text("different")
    with pytest.raises(ValueError):
        worker.risk_ready(tmp_path, key)
    rows = {s08.CONTROL: {o: {"rp": "1/3", "spent_max": "2"} for o in s08.ORDERS}}
    runner.write_json(tmp_path / "current.json", dict(study_sha256=key))
    s08.write_report(tmp_path, key, rows, "first")
    head, restored = s08.read_report(tmp_path)
    assert restored == rows
    (tmp_path / f"comparison-{head['sha256']}.bin").write_bytes(b"other")
    with pytest.raises(ValueError):
        s08.read_report(tmp_path)


@pytest.mark.parametrize("order", s08.ORDERS)
def test_native_shards_and_replay(tmp_path: Path, order: str) -> None:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the original matrix executable")
    prices = [100] * 62
    data = source(tmp_path / "inputs", "gate", "A", prices)
    raw = b"".join(
        struct.pack("<qffff", START + i * 60000, 100, 120, 82, 102) for i in range(len(prices))
    )
    Path(data["path"]).write_bytes(raw)
    data["sha256"] = hashlib.sha256(raw).hexdigest()
    template = dict(
        runner.make_plan([data], tmp_path / "ignored", "validation"),
        result_output="framed_msgpack_v1",
        chart_mode="on_demand",
        matrix_kind="aggregate_tp_v1",
        statistics_mode="monthly_v1",
        execution_model="limit_orders_v1",
    )
    configs = s08.configurations() + s08.configurations(True)
    params: dict[str, Any] = dict(records=len(prices), window=[START, START + 60000 * len(prices)])
    folder = worker.run_batch(
        tmp_path, tmp_path, "fixture", template, Path(value), "first", order, configs, **params
    )
    rows: dict[str, Any] = {}
    worker.add_batch(rows, folder, configs, order)
    assert len(rows) == 75 and len(rows[s08.CONTROL][order]["trade_hash"]) == 64
    idx = next(i for i, c in enumerate(configs) if c["id"] == s08.CONTROL)
    with closing(DetailCatalog(folder)) as cat:
        (months,) = _blocks(cat, "months", "total", idx, idx + 1)
        (binding,) = _blocks(cat, "binding", "total", idx, idx + 1)
        summaries = {}
        for scope in ("total", "gate"):
            (page,) = _blocks(cat, "table", scope, 0, 1)
            summaries[scope] = dict(zip(page["fields"], page["rows"][idx], strict=True))
    assert summaries["total"]["buy_count"] > 0 and summaries["total"]["sell_count"] > 0
    ref = (summaries, months, binding)
    detail = worker.run_batch(
        tmp_path,
        tmp_path,
        "fixture",
        template,
        Path(value),
        "hourly",
        order,
        [configs[idx]],
        ref,
        **params,
    )
    assert (
        worker.run_batch(
            tmp_path,
            tmp_path,
            "fixture",
            template,
            Path(value),
            "hourly",
            order,
            [configs[idx]],
            ref,
            **params,
        )
        == detail
    )
    with closing(DetailCatalog(detail)) as cat:
        assert list(cat.rows("hours", "total"))
    (detail / "details.bin").write_bytes(b"truncated")
    with pytest.raises(ValueError):
        worker.run_batch(
            tmp_path,
            tmp_path,
            "fixture",
            template,
            Path(value),
            "hourly",
            order,
            [configs[idx]],
            ref,
            **params,
        )


def test_native_entry_and_aggregate_reentry(tmp_path: Path) -> None:
    from scripts.results_shortlist_strategy import strategy_rules

    from .test_sweep_limit_orders import plan_for, trades

    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the original matrix executable")
    cfg = next(c for c in s08.configurations() if c["id"] == s08.CONTROL)
    prices = source(tmp_path / "inputs", "gate", "A", [100, 104, 105, 105])
    job = tmp_path / "run"
    runner.engine_run(Path(value), dict(plan_for([prices], job), configurations=[cfg]), job)
    fills = [(x["side"], Fraction(x["price"]), x.get("exit_scope")) for x in trades(job)]
    assert fills[:3] == [
        ("BUY", Fraction(100), None),
        ("SELL", Fraction(104), "global"),
        ("BUY", Fraction(105), None),
    ]
    rules = dict(strategy_rules(cfg, limit_orders=True, immediate_seed=True))
    assert "покупается сразу" in rules["Сетка BUY"]
    assert "следующей доступной точке цены" in rules["Новый цикл и конец периода"]
