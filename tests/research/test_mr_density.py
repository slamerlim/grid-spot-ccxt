"""Controlled BUY widening on a synthetic compact research recipe."""

from pathlib import Path

import pytest

from scripts import mr_buy_only, mr_density, mr_inputs, mr_study
from scripts import research_sweep as run
from scripts.leader_execution_audit import _MR_DEFAULTS, _check_mr
from scripts.mr_inputs import write
from scripts.stability_metrics import _scientific_hash

from .test_mr_buy_only import _inputs


def test_density_study(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, matrix = tmp_path / "source", tmp_path / "matrix.json"
    _inputs(source, matrix, monkeypatch)
    matrix.rename(source / "matrix.json")
    (source / "study.json").rename(source / "source-study.json")
    (source / "templates").mkdir()
    data = run.read_json(source / "matrix.json")
    for path in (source / "runs").glob("*-either/plan.json"):
        name = path.parent.name
        plan = run.read_json(path)
        plan["sources"][0]["id"] = "mock:X/USDT"
        target = source / "templates" / (name + ".json")
        write(target, plan)
        for case in data["scenarios"]:
            if case["source_plan"]["packet"] == name:
                case["source_plan"]["sha256"] = run.sha256(target)
    write(source / "matrix.json", data)
    monkeypatch.setattr(mr_buy_only, "MATRIX_SHA", run.sha256(source / "matrix.json"))
    monkeypatch.setattr(mr_buy_only, "RECIPE", source)
    monkeypatch.setattr(mr_density, "CONTROL", "F03-lift")
    monkeypatch.setattr(mr_inputs, "snapshot_study", lambda *_: None)
    shared = mr_inputs.SHARED_INPUTS
    monkeypatch.setattr(mr_density, "CACHE", shared)
    table = shared / "wick_density.bin"
    table.write_bytes(b"synthetic")
    receipt = shared / "receipt.json"
    write(
        receipt,
        dict(
            schema="grid-wick-density-v1",
            path=str(table),
            start_ms=0,
            end_ms=3600000,
            sha256=run.sha256(table),
            trade_source_ids=["mock:X/USDT"],
            thresholds=dict(hours=24, minutes_at_least=30, wick_pct_strict=10),
        ),
    )
    monkeypatch.setitem(mr_density.META, "receipt_sha256", run.sha256(receipt))
    root = tmp_path / "trial"
    mr_density.prepare(root, tmp_path / "binary", shadows=False)
    plans = mr_study.plans_for(root)
    assert len(plans) == 4
    assert run.read_json(root / "input-set.json")["tables"][str(table)] == run.sha256(table)
    for name, plan in plans.items():
        assert plan["minute_balances_v1"] is True
        assert not mr_study.archived_wicks(plan["configurations"])
        assert plan["threads"] == 6 and plan["audit_threads"] == 8
        cases = plan["configurations"]
        assert cases[0]["id"] == "F03-lift"
        assert [cfg["tp_pct"] for cfg in cases] == ["8.0"] * 3 + ["6.0"] * 3
        assert [cfg["mr_v1"].get("density_floor_pct") for cfg in cases] == [None, 15, 20] * 2
        assert len({cfg["id"] for cfg in cases}) == 6
        desc = plan["wick_density_v1"]
        moved = dict(plan, wick_density_v1=dict(desc, path="new/path"))
        changed = dict(plan, wick_density_v1=dict(desc, sha256="0" * 64))
        assert _scientific_hash(moved) == _scientific_hash(plan) != _scientific_hash(changed)
        rows = []
        for cfg in cases:
            policy = cfg["mr_v1"]
            assert {k: v for k, v in policy.items() if k != "density_floor_pct"} == cases[0][
                "mr_v1"
            ]
            frame = dict(
                mr_v1=_MR_DEFAULTS | policy,
                equity_tp_v1=True,
                portfolio_selection=dict(funding_order="score_cost_sha256"),
            )
            _check_mr(cfg, frame, plan)
            if policy.get("density_floor_pct"):
                absent = plan.copy()
                del absent["wick_density_v1"]
                with pytest.raises(ValueError, match="density floor"):
                    _check_mr(cfg, frame, absent)
                ranked = dict(policy, spacing="ranked", max_step_pct=4)
                altered = dict(frame, mr_v1=_MR_DEFAULTS | ranked)
                with pytest.raises(ValueError, match="density floor"):
                    _check_mr(dict(cfg, mr_v1=ranked), altered, plan)
            step = str(policy.get("density_floor_pct", 3))
            rows.append(
                dict(
                    config_id=cfg["id"],
                    label=cfg["id"],
                    packet=name,
                    period=name[:7],
                    funding=cfg["venue_funding_v1"],
                    mr_v1=policy,
                    listing_days_v1=30,
                    buy_count=1,
                    cycle_step_counts={step: 1},
                    cycle_level_counts={step: 3},
                    grid_uplifts_v1=dict(raised_with_sell=0, raised=1),
                    wicks=dict(wick_reversals=0, wick_buys=1),
                    trade_hash=mr_density.TRADES[name[:7]],
                )
            )
        mr_density.check_packet(root, name, rows, plan, mr_density.META)
        with pytest.raises(ValueError, match="changed density experiment"):
            mr_density.check_packet(root, name, rows, moved, mr_density.META)
        # A full-fill F03 has a different trade stream from the old capped control.
        rows[0]["trade_hash"] = "a" * 64
        mr_density.check_packet(root, name, rows, plan, mr_density.META)
        archived = mr_density._packet(root, name, mr_density.META, archive=True)
        for row in rows:
            row["mr_v1"] = dict(row["mr_v1"], wick_minimum=True)
        with pytest.raises(ValueError, match="F03 control trades"):
            mr_density.check_packet(root, name, rows, archived, mr_density.META)
        rows[0]["trade_hash"] = mr_density.TRADES[name[:7]]
        mr_density.check_packet(root, name, rows, archived, mr_density.META)
    table.write_bytes(b"changed input")
    with pytest.raises(ValueError):
        mr_study.plans_for(root)


def test_density_report_preserves_separate_totals(tmp_path: Path) -> None:
    from unittest.mock import patch

    from scripts import mr_buy_only_report, mr_defense_report

    row = dict(
        config_id="D01",
        period="24-ohlc",
        monthly_equity_pct="11/3",
        monthly_realized_pnl_pct_of_initial_capital="4",
        monthly_realized_profit_pct_of_initial_capital="5",
        holding_days="7/2",
        dd=2,
        trade_hash="a" * 64,
        mr_v1=dict(density_floor_pct=15),
        cycle_step_counts={"3": 4, "4": 2, "15": 1},
    )
    result = ("digest", {"adaptive": mr_density.META}, {("D01", "24-ohlc"): row})
    with (
        patch.object(mr_defense_report, "_read", return_value=result),
        patch.object(mr_buy_only_report, "_risks", return_value=[dict(dd_pct="7/3")]),
    ):
        mr_density.write_report(tmp_path)
        doc = run.read_json(tmp_path / "density-report.json")
        assert doc["results_sha256"] == "digest"
        entry = doc["cases"][0]
        assert entry["equity_pct"] == "11/3"
        assert entry["realized_pnl_pct"] == "4"
        assert entry["realized_profit_pct"] == "5"
        assert entry["minute"]["dd_pct"] == "7/3"
        assert "1 / 7" in (tmp_path / "density-report.md").read_text()
        row["dd"] = 3
        with pytest.raises(ValueError, match="drawdown below"):
            mr_density.write_report(tmp_path)


def test_listing_study_uses_all_quotes_only_for_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "eqb"
    cache.mkdir()
    monkeypatch.setattr(mr_density, "EQB_CACHE", cache)
    rules = {"sha256": "shared revision"}
    selection = {"parts": [{"sha256": "EQB"}]}
    write(cache / "plan.json", {"market_rules_v1": rules, "selection_features": selection})
    monkeypatch.setitem(mr_density.LISTINGS, "plan_sha256", run.sha256(cache / "plan.json"))
    control = {"id": mr_density.CONTROL, "mr_v1": {"wick_rank": True, "wick_minimum": True}}
    base = dict(
        sources=[{"id": "mock:X/USDT"}],
        market_rules_v1=rules,
        usdt_listings_v1=True,
        selection_features={"parts": []},
        configurations=[control],
    )
    receipt = dict(
        path=str(cache / "windows.bin"),
        schema="grid-windows-receipt-v1",
        trade_count=1,
        sha256="eqb windows",
    )
    plan = mr_density.listing_packet(base, control, receipt)
    assert plan["sources"] == base["sources"]
    assert plan["selection_features"] == selection and plan["all_quote_listings_v1"] is True
    assert "usdt_listings_v1" not in plan and base["usdt_listings_v1"] is True
    assert not {"shadow_flags_v1", "wick_features_v1", "wick_density_v1"} & plan.keys()
    assert plan["delisting_exit_v1"] is True
    assert len(plan["configurations"]) == mr_density.case_count(mr_density.LISTINGS) == 2
    assert {cfg["tp_pct"] for cfg in plan["configurations"]} == {"8.0", "6.0"}
    for cfg in plan["configurations"]:
        mr = cfg["mr_v1"]
        assert mr["spacing"] == "narrow9" and mr["sigma_days"] == 90 and mr["local_tp"] == "fixed"
        assert not any("wick" in name or "guard" in name for name in mr)
    with pytest.raises(ValueError, match="incompatible EQB"):
        mr_density.listing_packet(base, control, dict(receipt, trade_count=2))
