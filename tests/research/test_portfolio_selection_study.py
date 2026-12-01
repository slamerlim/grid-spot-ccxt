"""Ownership and immutable experimental boundaries of the selection launcher."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, cast

import pytest

from scripts import portfolio_selection_study as study
from scripts.results_accounting import Publication as RealPublication
from scripts.run_accounting_study import WINDOWS


def control() -> dict[str, Any]:
    return {
        "id": "frozen-control",
        "step_pct": "10",
        "tp_pct": "2.5",
        "grid_depth_pct": "50",
        "mature_global_tp_v1": {"days": 180, "tp_pct": "7.375"},
    }


def test_declared_matrix_preserves_control_and_all_strategy_parameters() -> None:
    original = control()
    before = copy.deepcopy(original)
    rows = study.configurations(original)
    assert rows[0] == before and original == before
    assert len(rows) * 2 * 2 == 148
    assert {r["portfolio_selection_v1"]["top_k"] for r in rows[1:]} == {5, 10, 20, 40, 80, 92}
    for row in rows[1:]:
        assert {k: v for k, v in row.items() if k not in ("id", "portfolio_selection_v1")} == {
            k: v for k, v in before.items() if k != "id"
        }
    rows[1]["mature_global_tp_v1"]["days"] = 1
    assert original == before and rows[2]["mature_global_tp_v1"]["days"] == 180


def test_inventory_counts_quote_side_without_admitting_non_usdt_trading(tmp_path: Path) -> None:
    for name in (
        "okx_USDT_BTC.bin",
        "gate_BTC_OTHER.bin",
        "htx_USDT_OTHER.bin",
        "unlisted_USDT_BTC.bin",
    ):
        (tmp_path / name).write_bytes(b"x" * 24)
    sources = [
        {
            "id": "okx:BTC/USDT",
            "venue": "okx",
            "symbol": "BTC/USDT",
            "path": str(tmp_path / "okx_USDT_BTC.bin"),
            "bytes": 24,
            "sha256": "a" * 64,
        }
    ]
    rows = study.inventory(tmp_path, sources)
    assert [r["id"] for r in rows] == ["gate:OTHER/BTC", "okx:BTC/USDT"]
    assert rows[0]["trade"] is False and rows[0]["sha256"] is None
    assert rows[1]["trade"] is True and rows[1]["sha256"] == "a" * 64
    # Preparation only freezes metadata. Invalid candle bytes are left for the
    # bounded C++ validator, never silently accepted as executable market data.
    assert rows[0]["records"] == 1


def test_inventory_rejects_changed_trade_file_and_partial_record(tmp_path: Path) -> None:
    path = tmp_path / "okx_USDT_BTC.bin"
    path.write_bytes(b"x" * 25)
    sources = [
        {
            "id": "okx:BTC/USDT",
            "symbol": "BTC/USDT",
            "path": str(path),
            "bytes": 24,
            "sha256": "a" * 64,
        }
    ]
    with pytest.raises(ValueError, match="archive length"):
        study.inventory(tmp_path, sources)
    path.write_bytes(b"x" * 48)
    with pytest.raises(ValueError, match="size changed"):
        study.inventory(tmp_path, sources)


@pytest.mark.parametrize("status", ["RESTORING", "REPLAYING", "FAILED", "AUDITING"])
def test_current_job_is_never_interrupted_or_competed_with(tmp_path: Path, status: str) -> None:
    progress = tmp_path / "current.json"
    progress.write_text(json.dumps({"status": status}))
    output = tmp_path / "new-study"
    with (
        pytest.raises(ValueError, match="must finish first"),
        study.owned(output, {"closure_progress": str(progress)}),
    ):
        pytest.fail("busy closure job allowed the new launcher to acquire its lock")
    assert not output.exists()
    assert json.loads(progress.read_text()) == {"status": status}


def test_scenario_plans_keep_controls_separate_and_bind_selection_cache() -> None:
    inputs: dict[str, Any] = {
        "windows": WINDOWS,
        "template": {"execution_model": "limit_orders_v1"},
        "configurations": study.configurations(control()),
    }
    receipt = {"path": "/tmp/features.bin", "sha256": "a" * 64, "plan_sha256": "b" * 64}
    baseline = study.scenario_plan(inputs, "overall", "ohlc", True, receipt)
    selected = study.scenario_plan(inputs, "history", "olhc", False, receipt)
    assert baseline["configurations"] == [control()]
    assert "selection_features" not in baseline
    assert baseline["selection_control_v1"] is True
    assert len(selected["configurations"]) == 36
    assert selected["selection_features"] == receipt
    assert selected["intraminute_order_v1"] == "OLHC"
    assert [selected["start_ms"], selected["end_ms"]] == WINDOWS["history"]
    assert "selection_features" not in inputs["template"]


def test_control_parity_refuses_hash_or_money_change(monkeypatch: pytest.MonkeyPatch) -> None:
    old = {"trade_hash": "a" * 64, "total_pnl": "3/2", "spent": "2/1"}

    class Publication:
        def row(self, *args: Any) -> dict[str, Any]:
            return old

    row = dict(old, total_pnl="6/4")
    monkeypatch.setattr(study, "financial_rows", lambda frame: ({"total": row}, {}))
    publication = cast(RealPublication, Publication())
    study.check_control(publication, {"id": "control"}, "overall", "ohlc")
    row["spent"] = "3/1"
    with pytest.raises(ValueError, match="spent"):
        study.check_control(publication, {"id": "control"}, "overall", "ohlc")
    row["trade_hash"] = "b" * 64
    with pytest.raises(ValueError, match="trade hash"):
        study.check_control(publication, {"id": "control"}, "overall", "ohlc")


def test_cached_feature_receipt_cannot_replace_the_frozen_roster(tmp_path: Path) -> None:
    source = {
        "id": "okx:A/USDT",
        "venue": "okx",
        "base": "A",
        "quote": "USDT",
        "path": "/fixture/A.bin",
        "sha256": "a" * 64,
        "records": 1,
        "trade": True,
        "topology": True,
    }
    inputs = {"feature_sources": [dict(source, stat=[1, 2, 24, 3])]}
    start, end = WINDOWS["history"]
    plan = {
        "schema": "grid-portfolio-selection-features-v1",
        "sources": [source],
        "source_manifest_sha256": study.digest([source]),
        "start_ms": start // study.HOUR * study.HOUR,
        "end_ms": (end + study.HOUR - 1) // study.HOUR * study.HOUR,
        "output_file": str(tmp_path / "features.bin"),
    }
    (tmp_path / "features.bin").write_bytes(b"invented-cache-identity")
    (tmp_path / "feature-plan.json").write_text(json.dumps(plan))
    from scripts.research_sweep import sha256

    receipt = {
        "path": str(tmp_path / "features.bin"),
        "sha256": sha256(tmp_path / "features.bin"),
        "plan_sha256": study.digest({k: v for k, v in plan.items() if k != "output_file"}),
        "source_manifest_sha256": plan["source_manifest_sha256"],
    }
    study.validate_feature_receipt(tmp_path, inputs, receipt)
    changed = copy.deepcopy(plan)
    changed["sources"][0]["base"] = "B"  # type: ignore[index]
    (tmp_path / "feature-plan.json").write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="metadata differs"):
        study.validate_feature_receipt(tmp_path, inputs, receipt)
