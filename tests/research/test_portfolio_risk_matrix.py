"""Matrix ranking, publication evidence and wait gate for paired GRID research."""

from __future__ import annotations

import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from scripts import portfolio_risk_admission as admission_module
from scripts import portfolio_risk_matrix as experiment
from scripts import portfolio_risk_output as output
from scripts import portfolio_selection_study as selection_module
from scripts import research_sweep as runner
from scripts.research_accounting_output import write_shard
from scripts.results_viewer_jobs import DetailCatalog

from .test_research_sweep_gap_policy import source
from .test_sweep_pair_monthly import row_for
from .test_sweep_portfolio_selection import binary as binary
from .test_sweep_portfolio_selection import plan_for, rotating_case


def test_rankings_count_common_months_and_distinguish_the_three_metrics() -> None:
    left = {
        "net": [[0b111, 0b011, "20"], [0b001, 0, "30"], [0b011, 1, "10"]],
        "profit": [[0b011, 0b011, "40"], [0b111, 0b110, "35"], [0b001, 0, "-2"]],
        "realized": [[0b011, 0b011, "50"], [0b111, 0, "8"], [0b111, 0b110, "9"]],
    }
    right = {
        "net": [[0b111, 0b011, "10"], [0b001, 0, "30"], [0b011, 1, "12"]],
        "profit": [[0b110, 0b110, "40"], [0b111, 0b110, "35"], [0b001, 0, "-2"]],
        "realized": [[0b011, 0b011, "50"], [0b110, 0, "9"], [0b111, 0b100, "7"]],
    }
    ranks = output.rankings(left, right)
    assert [ranks[k][0]["id"] for k in ("total_pnl", "p", "rp")] == ["net", "profit", "realized"]
    assert ranks["rp"][0]["months_above_10_pct"] == 1
    assert ranks["rp"][0]["worst_usdt"] == "7"


def test_wait_gate_checks_the_durable_receipt_and_parent(tmp_path: Path) -> None:
    progress = tmp_path / "progress.json"
    study = {"closure_progress": str(progress), "parent_sha256": "a" * 64}
    runner.write_json(progress, {"status": "RESTORING"})
    assert experiment._check_closure(study) is None
    receipt = tmp_path / "receipt.json"
    state = {"status": "VERIFIED", "limit_publication": "b" * 64}
    runner.write_json(receipt, state)
    runner.write_json(progress, {"status": "VERIFIED", "receipt_sha256": runner.sha256(receipt)})
    with pytest.raises(ValueError, match="another publication"):
        experiment._check_closure(study)
    state["limit_publication"] = study["parent_sha256"]
    runner.write_json(receipt, state)
    with pytest.raises(ValueError, match="checksum"):
        experiment._check_closure(study)
    runner.write_json(progress, {"status": "VERIFIED", "receipt_sha256": runner.sha256(receipt)})
    assert experiment._check_closure(study) == state


def test_pair_audit_and_index_round_trip(tmp_path: Path, binary: Path) -> None:
    markets = [
        source(tmp_path / "markets", "gate", "A", [100, 110, 120], [44_638, 44_639, 44_640]),
        source(tmp_path / "markets", "okx", "B", [100, 90, 95], [44_638, 44_639, 44_640]),
    ]
    work = tmp_path / "run"
    native = plan_for(markets, work, top_k=None)
    native.update(
        balance_statistics="summary",
        result_output="framed_msgpack_v1",
        pair_monthly_v1=True,
        keep_results=False,
        trace=False,
        trade_trace_v1=True,
    )
    frame = row_for(binary, native, work)

    def extra(
        cat: DetailCatalog,
        ordinal: int,
        result: dict[str, Any],
        _sums: dict[str, Any],
        _months: dict[str, Any],
    ) -> None:
        output.write_extra(cat, ordinal, result, markets)

    directory = tmp_path / "catalog"
    assert write_shard(directory, [frame], 42, {"test": True}, None, extra=extra) == 1
    with closing(DetailCatalog(directory)) as cat:
        assert cat.metadata("complete") is True
        (pair,) = cat.rows("pair_months", "total")
        (risk,) = cat.rows("risk", "total")
        assert pair == frame["pair_months"]
        assert risk["id"] == frame["id"]
        assert len(risk["closed_by_month"]["total"]) == 2
    pair["pairs"][0][4][0][3] = 0  # changed month PnL, original period and venue totals intact
    with pytest.raises(ValueError, match="reconcile"):
        output.verify_pairs({**frame, "pair_months": pair}, markets)


def test_trace_catalog_checks_native_trade_digest(tmp_path: Path, binary: Path) -> None:
    markets = [source(tmp_path / "markets", "okx", "A", [100, 110, 120])]
    work = tmp_path / "run"
    plan = plan_for(markets, work, top_k=None)
    plan.update(
        balance_statistics="summary",
        result_output="framed_msgpack_v1",
        pair_monthly_v1=True,
        keep_results=False,
        trace=False,
        trade_trace_v1=True,
    )
    frame = row_for(binary, plan, work)
    root = tmp_path / "catalog"
    assert write_shard(root, [frame], 0, {"test": True}, None) == 1
    hashes = experiment.MatrixRun._trace_files(work, root, plan)
    assert set(hashes) == {"trace/details.bin", "trace/details.sqlite"}
    with closing(DetailCatalog(root / "trace")) as stored:
        assert stored.metadata("identity")["records"]["trade"] >= 1


def test_owned_batch_dispatch_publishes_both_arms(
    tmp_path: Path, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources, features = rotating_case(tmp_path)
    work = tmp_path / "edition"
    work.mkdir()
    run = experiment.MatrixRun.__new__(experiment.MatrixRun)
    run.root, run.binary = work, binary
    run.template = plan_for(sources, work, features)
    run.sources = sources
    run.started = time.monotonic()
    run.verified = 0
    run.active = {}
    run.tmpfs_frames = False
    run.restoration = {"output": str(work)}
    run.feature = run.template.pop("selection_features")
    risk = run.template["configurations"][0]
    baseline = {k: v for k, v in risk.items() if k != "portfolio_selection_v1"}
    begin = min(s["first_ms"] for s in sources)
    end = max(s["last_ms"] for s in sources) + 60_000
    # The rotating fixture deliberately has gaps and this replay covers each
    # entire file. The published production roster is contiguous.
    records = sum(s["records"] for s in sources)
    monkeypatch.setattr(experiment, "_record_count", lambda _sources, _window: records)
    run.study = {
        "windows": {"overall": [begin, end]},
        "records": {"overall": records},
        "matrix_trajectories": 2,
    }
    runner.write_json(work / "study.json", run.study)
    for mode, cfg in (("baseline", baseline), ("risk", risk)):
        part = run.batch(mode, "matrix", "overall", "olhc", [cfg])
        catalog = experiment._audit_part(work, part)
        evidence = experiment._case_row(catalog, 0)
        assert evidence["id"] == cfg["id"]
        assert (evidence["selection"] is not None) is (mode == "risk")
        assert run.batch(mode, "matrix", "overall", "olhc", [cfg]) == part


def test_period_runs_all_four_sides_of_each_batch_before_advancing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = experiment.MatrixRun.__new__(experiment.MatrixRun)
    job.root = tmp_path
    job.configs = {"matrix": [{"id": i} for i in ("a", "b", "c")], "shortlist": [{"id": "d"}]}
    job.ids = {r["id"]: (g, r) for g, rows in job.configs.items() for r in rows}
    job.verified = 0
    dispatched = []
    states = []

    def batch(
        mode: str,
        group: str,
        period: str,
        order: str,
        cfgs: list[dict[str, Any]],
        first: int,
        *,
        parent: bool,
        optimized: bool,
    ) -> dict[str, Any]:
        assert parent == (mode == "baseline")
        assert optimized
        assert all(("portfolio_selection_v1" in cfg) == (mode == "risk") for cfg in cfgs)
        dispatched.append((group, first, mode, order, [r["id"] for r in cfgs], period))
        return {"first": first, "end": first + len(cfgs), "measurements": {"wall_seconds": 1}}

    monkeypatch.setattr(job, "batch", batch)
    monkeypatch.setattr(job, "by_rank", lambda *_: {"p": [{"id": k} for k in sorted(job.ids)]})
    monkeypatch.setattr(
        job, "progress", lambda *_args, **_kwargs: states.append(job.period_progress.copy())
    )
    policy = {"top_k": 20, "score": "protected", "weight": "sqrt"}
    reports = experiment._paired_period(
        job, "overall", policy, {"batch_size": 2, "selection_optimizations": True}
    )
    assert job.verified == 16
    assert len(dispatched) == 12
    for start, first, ids in ((0, 0, ["d"]), (4, 0, ["a", "b"]), (8, 2, ["c"])):
        assert [(m, o) for _, _, m, o, _, _ in dispatched[start : start + 4]] == [
            ("baseline", "olhc"),
            ("risk", "olhc"),
            ("baseline", "ohlc"),
            ("risk", "ohlc"),
        ]
        assert all(
            item[1] == first and item[4] == ids and item[5] == "overall"
            for item in dispatched[start : start + 4]
        )
    assert all("estimated_remaining_matrix_seconds" not in s for s in states[:7])
    assert states[7]["estimated_remaining_matrix_seconds"] == 2
    assert states[-1]["estimated_remaining_matrix_seconds"] == 0
    assert set(reports["risk"]["parts"]) == {"overall/ohlc", "overall/olhc"}


def test_history_query_during_verified_annual_stage_stays_out_of_year(tmp_path: Path) -> None:
    runner.write_json(tmp_path / "annual-publication.json", {"status": "VERIFIED_PERIOD"})
    with pytest.raises(ValueError, match="full-history results"):
        experiment.show(tmp_path, "a", "history", "olhc", "total", None)


def test_history_admission_starts_after_audited_annual_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    job = experiment.MatrixRun.__new__(experiment.MatrixRun)
    job.root = tmp_path
    job.verified = 0
    job.started = time.monotonic()
    job.study = {
        "code": {},
        "closure_progress": str(tmp_path / "predecessor"),
        "configuration_counts": {"matrix": 1, "shortlist": 1},
        "windows": {"overall": [0, 10], "history": [-5, 10]},
    }
    job.configs = {"shortlist": [{"id": "s"}], "matrix": [{"id": "m"}]}
    job.ids = {"s": ("shortlist", {"id": "s"}), "m": ("matrix", {"id": "m"})}
    job.sources = []
    monkeypatch.setattr(job, "pub", SimpleNamespace(manifest={"control_id": "s"}), raising=False)
    monkeypatch.setattr(job, "batch", lambda *args, **kwargs: {})
    monkeypatch.setattr(job, "progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(experiment, "MatrixRun", lambda _: job)
    monkeypatch.setattr(experiment, "_code_hashes", dict)
    monkeypatch.setattr(selection_module, "owned_worker", lambda _: nullcontext(None))
    monkeypatch.setattr(experiment, "_calibrate", lambda *_: {"top_k": 20})
    monkeypatch.setattr(experiment, "_profile", lambda *_: {"selection_optimizations": True})
    monkeypatch.setattr(experiment, "_storage_pilot", lambda *_: {"projected_catalog_bytes": 10})
    monkeypatch.setattr(
        selection_module,
        "features",
        lambda *_: {"path": "features.bin", "sha256": "sha", "plan_sha256": "plan"},
    )
    monkeypatch.setattr(selection_module, "validate_feature_receipt", lambda *_: None)
    monkeypatch.setattr(runner, "check_resources", lambda *_: None)
    feature = tmp_path / "feature-receipt.json"
    runner.write_json(feature, {})
    runner.write_json(tmp_path / "study.json", job.study)
    checked = []

    def paired(*_: Any) -> dict[str, Any]:
        job.verified += 8
        result = {
            "parts": {"overall/olhc": [], "overall/ohlc": []},
            "rankings": {"overall": {}},
            "leaders": {"overall": {}},
        }
        return {mode: result for mode in experiment.MODES}

    monkeypatch.setattr(experiment, "_paired_period", paired)
    monkeypatch.setattr(experiment, "_audit", lambda *_: checked.append("audited"))

    def admission(*args: Any, **kwargs: Any) -> dict[str, Any]:
        period = args[3]
        if period == "overall":
            assert not kwargs.get("restore_missing")
            runner.write_json(tmp_path / "p-admission-overall.json", {})
            return {"output": "P"}
        assert period == "history" and kwargs["restore_missing"]
        assert checked == ["audited"]
        annual = runner.read_json(tmp_path / "annual-publication.json")
        assert annual["status"] == "VERIFIED_PERIOD"
        assert annual["matrix_trajectories"] == 8 and annual["window_utc_ms"] == [0, 10]
        assert "history/ohlc" not in annual["risk"]["parts"]
        assert not (tmp_path / "publication.json").exists()
        raise ValueError("test history restore unavailable")

    monkeypatch.setattr(admission_module, "verify_period", admission)
    with pytest.raises(ValueError, match="history restore unavailable"):
        experiment.run(tmp_path)
