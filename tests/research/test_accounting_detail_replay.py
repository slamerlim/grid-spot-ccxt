"""The detail worker reproduces a published matrix summary before exposing candles."""

from __future__ import annotations

import os
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts import replay_accounting_profit as replay_module
from scripts import research_accounting_output, results_accounting_jobs, run_accounting_study
from scripts import research_sweep as runner
from scripts import results_accounting as results
from scripts.replay_accounting_profit import replay
from scripts.research_accounting_output import write_shard
from scripts.results_viewer_jobs import DetailCatalog

from .test_sweep_balances import fixture


def test_shortlist_ranks_the_new_annual_portfolio_and_displays_selected_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.build_results_shortlist import MONTHS

    ids = ["previous-leader", "new-leader"]
    params = tmp_path / "shortlist-parameters.bin"
    params.write_bytes(msgpack.packb([{"id": cid} for cid in ids]))
    pub = object.__new__(results.Publication)
    pub.root, pub.ordinals = tmp_path, {"shortlist": dict(zip(ids, range(2), strict=True))}
    pub.manifest = {"shortlist_parameters_sha256": runner.sha256(params), "control_id": ids[0]}

    def months(group: str, period: str, order: str, scope: str, cid: str) -> list[dict[str, Any]]:
        if period == "overall" and scope == "total":
            pnl = 11 if cid == ids[1] else 10
            return [
                dict(month=m, total_pnl=pnl, peak_spent=100, complete_month=True) for m in MONTHS
            ]
        assert period == "history" and scope == "okx"
        return [dict(month="2022-08", total_pnl=-5, peak_spent=50, complete_month=True)]

    monkeypatch.setattr(pub, "months", months)
    monkeypatch.setattr(pub, "row", lambda *args: {"spent_max": 50, "trade_hash": "new"})
    report = pub.shortlist_report("history", "okx")
    assert [r["id"] for r in report["rows"]] == ids[::-1]
    profile = report["rows"][0]
    assert profile["monthly"]["okx"]["olhc"][0]["return_pct"] == "-10"
    assert profile["bindings"]["ohlc"]["trade_hash"] == "new"
    assert report["control_id"] == ids[0]


def test_grouped_hour_and_day_balances_use_each_published_series(tmp_path: Path) -> None:
    cid = "balances"
    metric_names = ("quote_free", "quote_used", "quote_total")
    directory = tmp_path / "shard"
    directory.mkdir()
    start = 166 * results.HOUR  # The next day belongs to the next weekly storage block.
    # Free and used peak at different times. Stored free and total are relative to capital.
    hour_values = [
        [(-30, -30, -90, -35), (30, 80, 20, 20), (0, 0, -15, -15)],
        [(-35, -20, -35, -20), (20, 20, 0, 0), (-15, -15, -20, -20)],
        [(-20, -10, -20, -10), (0, 0, 0, 0), (-20, -10, -20, -10)],
    ]
    blocks: list[list[Any]] = []
    for index, candles in enumerate(hour_values):
        by_metric = dict(zip(metric_names, candles, strict=True))
        by_metric["base_cost_free"] = (0, 0 if index == 0 else 3, 0, 0)
        values = [by_metric.get(metric, (0, 0, 0, 0)) for metric in results.METRICS]
        blocks.append([start + index * results.HOUR, values])
    with closing(DetailCatalog(directory, create=True)) as catalog:
        catalog.put(
            "table",
            "total",
            0,
            {
                "fields": ["config_id", "capital", "start_ms", "end_ms"],
                "rows": [[cid, 100, start + 60_000, start + 3 * results.HOUR - 60_000]],
            },
        )
        catalog.put("hours", "total", 0, {"data": blocks[:2]})
        catalog.put("hours", "total", 1, {"data": blocks[2:]})
        catalog.commit({}, complete=True)
    ids = tmp_path / "configuration-ids.bin"
    ids.write_bytes(msgpack.packb({"shortlist": [cid]}))
    manifest = tmp_path / "publication.json"
    runner.write_json(
        manifest,
        {
            "schema": "grid-rp-publication-v1",
            "status": "VERIFIED",
            "scenarios": {
                "shortlist/overall/ohlc": [results.shard_descriptor(directory, tmp_path, 0, 1)]
            },
            "ids_sha256": runner.sha256(ids),
        },
    )
    publication = results.Publication(manifest)
    selection = ("shortlist", "overall", "ohlc", "total", cid)
    end = start + 3 * results.HOUR
    # The free reserve returns to zero at every close. Equal highs straddle a weekly frame boundary.
    assert results.base_free_peaks(publication, "overall", "ohlc", "total") == {
        cid: (start + results.HOUR, Fraction(3))
    }
    assert results.base_free_peak(publication, *selection) == (start + results.HOUR, Fraction(3))
    # A scope without coverage is unknown; a truncated covered series must fail.
    assert results._stored_base_free_peak(directory, publication.sha256, "total", end, end) is None
    with pytest.raises(ValueError, match="Неполная"):
        results._stored_base_free_peak(
            directory, publication.sha256, "total", start, end + results.HOUR
        )
    for timeframe in ("hour", "day"):
        grouped = list(publication.metric_bars(*selection, metric_names, timeframe, start, end))
        for i, metric in enumerate(metric_names):
            singles = list(publication.bars(*selection, metric, timeframe, start, end))
            assert singles == [(t, *values[i]) for t, values in grouped]
        if timeframe == "hour":
            assert len(grouped) == 3 and grouped[0][0] == start
            assert tuple(tuple(map(int, x)) for x in grouped[0][1]) == (
                (70, 70, 10, 65),
                (30, 80, 20, 20),
                (100, 100, 85, 85),
            )
        else:
            assert [t for t, _ in grouped] == [6 * results.DAY, 7 * results.DAY]
            assert tuple(tuple(map(int, x)) for x in grouped[0][1]) == (
                (70, 80, 10, 80),
                (30, 80, 0, 0),
                (100, 100, 80, 80),
            )


@pytest.mark.parametrize(
    ("limit_orders", "legacy_table"), [(False, False), (True, False), (True, True)]
)
def test_published_matrix_detail_exact_months_and_candle_extrema(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    limit_orders: bool,
    legacy_table: bool,
) -> None:
    executable = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not executable:
        pytest.skip("Explicit sweep executable required")
    binary = Path(executable)
    template = fixture(tmp_path / "inputs", "OLHC")
    model = {"execution_model": "limit_orders_v1"} if limit_orders else {}
    template.update(model)
    configs = template.pop("configurations")
    cid = configs[0]["id"]
    sources = template["sources"]
    bounds = [min(s["first_ms"] for s in sources), max(s["last_ms"] for s in sources) + 60000]
    count = sum(s["records"] for s in sources)
    monkeypatch.setitem(run_accounting_study.WINDOWS, "overall", bounds)
    monkeypatch.setitem(run_accounting_study.RECORDS, "overall", count)
    template.update(result_output="framed_msgpack_v1", summary_stdout=False)
    runner.write_json(tmp_path / "matrix-template.json", template)
    (tmp_path / "matrix-parameters.bin").write_bytes(msgpack.packb(configs))
    (tmp_path / "configuration-ids.bin").write_bytes(
        msgpack.packb({"matrix": [cid], "shortlist": [cid]})
    )
    plan = run_accounting_study.matrix_plan(template, configs, "overall", "olhc", False)
    base = tmp_path / "parent"
    rows = run_accounting_study.execute(binary, plan, base, count)
    # A retained accounting table can predate the additional positive-only profit fields.
    with monkeypatch.context() as writing:
        if legacy_table:
            current = research_accounting_output.financial_rows

            def legacy(frame: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
                scopes, months = current(frame)
                for summary in scopes.values():
                    for field in results.PROFIT_FIELDS:
                        del summary[field]
                return scopes, months

            writing.setattr(research_accounting_output, "financial_rows", legacy)
        write_shard(base / "catalog", rows, 0, {}, None)
    descriptor = results.shard_descriptor(base / "catalog", tmp_path, 0, 1)
    metadata: dict[str, Any] = {
        **model,
        "schema": "grid-rp-publication-v1",
        "status": "VERIFIED",
        "scenarios": {"matrix/overall/olhc": [descriptor], "shortlist/overall/olhc": [descriptor]},
        "matrix_binary": {"binary": str(binary), "binary_sha256": runner.sha256(binary)},
        "matrix_template_sha256": runner.sha256(tmp_path / "matrix-template.json"),
        "parameters_sha256": runner.sha256(tmp_path / "matrix-parameters.bin"),
        "ids_sha256": runner.sha256(tmp_path / "configuration-ids.bin"),
        "window_utc_ms": {"overall": bounds},
        "historical_records": {"overall": count},
        "venues": sorted(s["venue"] for s in sources),
    }
    if legacy_table:
        archive = tmp_path / "reference"
        archive.mkdir()
        runner.write_json(archive / "publication.json", {})
        sha = runner.sha256(archive / "publication.json")
        metadata.update(shortlist_sha256=sha, history_sha256=sha)
        builds_path = tmp_path / "builds/builds.json"
        builds_path.parent.mkdir()
        runner.write_json(builds_path, {"test-profile": metadata["matrix_binary"]})
        metadata["builds_sha256"] = runner.sha256(builds_path)
        monkeypatch.setattr(run_accounting_study, "TOP", archive)
        monkeypatch.setattr(
            replay_module,
            "load",
            lambda *_: {"rows": [{"id": cid}], "history_publication_sha256": sha},
        )
        monkeypatch.setattr(
            run_accounting_study,
            "_input_short",
            lambda *_: (
                dict(plan, chart_mode="eager", detail_mode="monthly_drawdown_v1"),
                "test-profile",
                {},
            ),
        )
    runner.write_json(tmp_path / "publication.json", metadata)
    pub = results.open_publication(tmp_path / "publication.json")
    job = tmp_path / "detail"
    proof = run_accounting_study.run_detail(pub, "overall", "olhc", cid, job)
    assert proof["data_sha256"] == runner.sha256(job / "catalog/details.bin")
    monkeypatch.setattr(results_accounting_jobs, "completed", lambda *args: job / "catalog")
    monkeypatch.setenv("GRID_RESEARCH_HEAVY_LOCK", str(tmp_path / "test.lock"))
    target = tmp_path_factory.mktemp("profit-supplement")
    with pytest.raises(ValueError, match="output inside source archive"):
        replay(pub, "matrix", "olhc", ["overall"], tmp_path)
    with pytest.raises(ValueError, match="must start a published shard"):
        replay(pub, "matrix", "olhc", ["overall"], target, first=1)
    assert replay(pub, "matrix", "olhc", ["overall"], target, batches=1) == int(legacy_table)
    assert replay(pub, "matrix", "olhc", ["overall"], target) == 0
    if legacy_table:
        assert replay(pub, "shortlist", "olhc", ["overall"], target) == 1
        assert replay(pub, "shortlist", "olhc", ["overall"], target) == 0
        monkeypatch.setenv("GRID_DETAIL_ROOT", str(tmp_path / "workers"))
        marker = results_accounting_jobs._job(pub, "overall", "olhc", cid)
        marker.mkdir(parents=True)
        runner.write_json(marker / "status.json", {"status": "COMPLETE"})
        raw_summary = runner.read_json(job / "engine/summary.json")
        from scripts.research_sweep_binary import engine_results

        (frame,) = engine_results(job / "engine", raw_summary)
        expected_scopes, _ = research_accounting_output.financial_rows(frame)
        old_detail = job / "legacy-catalog"
        with monkeypatch.context() as writing:
            writing.setattr(research_accounting_output, "financial_rows", legacy)
            write_shard(old_detail, [frame], 0, {}, None)
        for directory in (job / "catalog", old_detail):
            with monkeypatch.context() as reading:
                reading.setattr(results_accounting_jobs, "completed", lambda *_, d=directory: d)
                for scope, expected_scope in expected_scopes.items():
                    assert (
                        results.display_row(pub, "matrix", "overall", "olhc", scope, cid)
                        == expected_scope
                    )
    assert not list(target.glob(".replay-*"))
    for scope in ("total", "bingx", "gate", "htx", "kucoin", "okx"):
        row = pub.row("matrix", "overall", "olhc", scope, cid)
        assert ("profit_closed" in row) == (not legacy_table)
        for metric in results.METRICS:
            hours = list(pub.bars("matrix", "overall", "olhc", scope, cid, metric, "hour", *bounds))
            days = list(pub.bars("matrix", "overall", "olhc", scope, cid, metric, "day", *bounds))
            assert len(days) == 1 and hours
            assert tuple(map(Fraction, days[0][1:])) == (
                Fraction(hours[0][1]),
                max(Fraction(b[2]) for b in hours),
                min(Fraction(b[3]) for b in hours),
                Fraction(row[metric]),
            )
