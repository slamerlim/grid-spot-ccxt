"""Check the selected profiles' conditional BUY reserves against simple price paths."""

from __future__ import annotations

import json
import os
import struct
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts.build_accounting_profiles import CONTROL, HIST
from scripts.research_sweep import sha256
from scripts.results_viewer_jobs import _raw_frames

START = 1_735_689_600_000
DAY = 86_400_000
DAYS = 75


@pytest.fixture(scope="module")
def pinned_builds() -> tuple[dict[str, Any], dict[str, Any], dict[str, Path]]:
    index = os.environ.get("GRID_SWEEP_PROFILE_BUILDS")
    if not index:
        pytest.skip("set GRID_SWEEP_PROFILE_BUILDS to an instrumented builds.json")
    binaries = json.loads(Path(index).read_bytes())
    references = {
        row["binary_sha256"]: Path(row["binary"])
        for row in json.loads((HIST / "builds/receipt.json").read_bytes())
    }
    control = CONTROL / "build/grid_backtest"
    references[sha256(control)] = control
    publication = json.loads((HIST / "publication.json").read_bytes())
    for digest, path in references.items():
        assert sha256(path) == digest
        assert sha256(Path(binaries[digest]["binary"])) == binaries[digest]["binary_sha256"]
    return binaries, publication["runs"], references


@pytest.fixture(scope="module")
def synthetic_sources(
    pinned_builds: tuple[dict[str, Any], dict[str, Any], dict[str, Path]],
    tmp_path_factory: pytest.TempPathFactory,
) -> list[dict[str, Any]]:
    directory = tmp_path_factory.mktemp("profile-balance-prices")
    paths = {
        "okx": {0: 100, 1: 89, 2: 100, 3: 80, 4: 74, 11: 66},
        "htx": {0: 100, 71: 89, 72: 83},
    }
    sources = []
    for venue in ("bingx", "gate", "htx", "kucoin", "okx"):
        path = directory / f"{venue}.bin"
        count = DAYS * 1440 if venue in paths else 1
        prices = paths.get(venue, {0: 100})
        price = 100
        with path.open("wb") as stream:
            for index in range(count):
                if index % 1440 == 0:
                    price = prices.get(index // 1440, price)
                stream.write(struct.pack("<q4f", START + 60_000 * index, *([price] * 4)))
        sources.append(
            {
                "id": f"{venue}:A/USDT",
                "venue": venue,
                "symbol": "A/USDT",
                "path": str(path),
                "sha256": sha256(path),
                "records": count,
                "first_ms": START,
                "last_ms": START + (count - 1) * 60_000,
                "rules": {
                    "price_mode": "tick",
                    "price_tick": "0.01",
                    "amount_tick": "1",
                    "min_amount": "1",
                    "min_cost": "0",
                },
            }
        )
    return sources


@pytest.mark.parametrize("order", ["ohlc", "olhc"])
@pytest.mark.parametrize("rank", range(1, 11))
def test_pinned_reserves_and_fills(
    tmp_path: Path,
    order: str,
    rank: int,
    synthetic_sources: list[dict[str, Any]],
    pinned_builds: tuple[dict[str, Any], dict[str, Any], dict[str, Path]],
) -> None:
    binaries, stages, references = pinned_builds
    stage = f"runs/full-{order}/rank{rank:02d}"
    digest = stages[stage]["binary_sha256"]
    plan = json.loads((HIST / stage / "plan.json").read_bytes())
    config = plan["configurations"][0]
    ids = sorted(source["id"] for source in synthetic_sources)
    plan["source_selection"].update(source_ids=ids, selected_source_ids=ids)
    end = START + DAYS * DAY
    plan.pop("detail_mode")
    plan.update(
        sources=synthetic_sources,
        start_ms=START,
        end_ms=end,
        entry_rules_v1=dict(
            first_entry=True, after_aggregate=True, activate_from_ms=START, deactivate_at_ms=end
        ),
        runtime_limits=dict(
            rss_bytes=0, min_available_bytes=0, min_free_disk_bytes=0, max_output_bytes=0
        ),
        result_output="json",
        chart_mode="on_demand",
        threads=1,
        audit_threads=1,
        trace=True,
        keep_results=False,
        resume=False,
    )
    baseline = tmp_path / "original"
    observed = tmp_path / "observed"
    for binary, output in (
        (references[digest], baseline),
        (Path(binaries[digest]["binary"]), observed),
    ):
        plan["output_dir"] = str(output)
        if output == observed:
            plan["balance_statistics"] = "hourly"
        job = tmp_path / f"{output.name}.json"
        job.write_text(json.dumps(plan))
        subprocess.run([binary, "research-sweep", job], check=True, capture_output=True, timeout=90)

    # In a young position OKX has no next BUY until its first ordinary SELL.
    # The third BUY at day 11 locks additions for 21 days or until close.
    # HTX first crosses an old pending entry at day 71, is repriced, and buys at day 72.
    deep = 100 - Fraction(str(config["stale_first_buy_depth_pct"]))
    expectations = {
        "okx": {
            0: (90, 0),
            1: (0, 90),
            2: (Fraction("83.02"), 0),
            3: (Fraction("74.72"), Fraction("83.02")),
            4: (Fraction("67.25"), Fraction("157.74")),
            11: (0, Fraction("224.99")),
            31: (0, Fraction("224.99")),
            32: (
                Fraction("60.52") if config.get("slow_third_buy_pause_days") else 0,
                Fraction("224.99"),
            ),
        },
        "htx": {0: (90, 0), 70: (90, 0), 71: (deep, 0), 72: (81, deep)},
    }
    for row in _raw_frames(observed / "series.bin"):
        day, remainder = divmod(row["hour_ms"] - START, DAY)
        venue = row["scope"].removeprefix("venue:")
        if remainder or day not in expectations.get(venue, {}):
            continue
        edges = row["ohlc"]
        assert (Fraction(edges[4][3]), Fraction(edges[8][3])) == expectations[venue].pop(day)
        assert Fraction(edges[6][3]) == 0 and edges[5][3] == edges[7][3]
    assert not any(expectations.values())
    assert (baseline / "trades.jsonl").read_bytes() == (observed / "trades.jsonl").read_bytes()
    old, new = (
        json.loads((out / "summary.json").read_bytes())["configurations"][0]
        for out in (baseline, observed)
    )
    for field in ("pair_fingerprint", "trade_hash", "total", "venues", "aggregate_cycles"):
        assert old[field] == new[field]


@pytest.mark.parametrize("order", ["ohlc", "olhc"])
def test_generalized_limit_profile_batch_matches_pinned_trajectories(
    tmp_path: Path,
    order: str,
    synthetic_sources: list[dict[str, Any]],
    pinned_builds: tuple[dict[str, Any], dict[str, Any], dict[str, Path]],
) -> None:
    binary = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not binary or not Path(binary).is_file():
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the generalized LIMIT engine")
    builds, stages, _ = pinned_builds
    ids = sorted(source["id"] for source in synthetic_sources)
    end = START + DAYS * DAY
    profiles = []
    expected = []
    for rank in range(1, 11):
        stage = f"runs/full-{order}/rank{rank:02d}"
        reference = builds[stages[stage]["binary_sha256"]]
        if "limit_orders_v1" not in reference.get("execution_models", []):
            pytest.skip("set GRID_SWEEP_PROFILE_BUILDS to a limit-order profile build")
        plan = json.loads((HIST / stage / "plan.json").read_bytes())
        plan.pop("detail_mode")
        plan["source_selection"].update(source_ids=ids, selected_source_ids=ids)
        profiles.append(plan["configurations"][0])
        work = tmp_path / f"pinned-{rank:02d}"
        plan.update(
            sources=synthetic_sources,
            start_ms=START,
            end_ms=end,
            execution_model="limit_orders_v1",
            entry_rules_v1=dict(
                first_entry=True, after_aggregate=True, activate_from_ms=START, deactivate_at_ms=end
            ),
            output_dir=str(work),
            result_output="json",
            balance_statistics="summary",
            chart_mode="on_demand",
            threads=1,
            audit_threads=1,
            trace=True,
            keep_results=False,
            resume=False,
        )
        plan_file = work.with_suffix(".json")
        plan_file.write_text(json.dumps(plan))
        process = subprocess.run(
            [reference["binary"], "research-sweep", plan_file],
            capture_output=True,
            timeout=60,
            text=True,
        )
        assert process.returncode == 0, process.stderr
        (row,) = json.loads((work / "summary.json").read_bytes())["configurations"]
        expected.append(row)

    work = tmp_path / "generalized"
    plan.pop("entry_rules_v1")
    plan.update(output_dir=str(work), configurations=profiles, selection_control_v1=True, threads=2)
    plan_file = work.with_suffix(".json")
    plan_file.write_text(json.dumps(plan))
    process = subprocess.run(
        [binary, "research-sweep", plan_file], capture_output=True, timeout=60, text=True
    )
    assert process.returncode == 0, process.stderr
    observed = json.loads((work / "summary.json").read_bytes())["configurations"]
    fields = ("id", "trade_hash", "pair_fingerprint", "total", "venues", "performance", "balances")
    for archived, candidate in zip(expected, observed, strict=True):
        for field in fields:
            assert candidate[field] == archived[field], (archived["id"], field)


@pytest.mark.parametrize("order", ["ohlc", "olhc"])
@pytest.mark.parametrize("scenario", ["scope_exit", "coin_order_replacement"])
def test_pinned_limit_orders(
    tmp_path: Path,
    order: str,
    scenario: str,
    pinned_builds: tuple[dict[str, Any], dict[str, Any], dict[str, Path]],
) -> None:
    """Check the frozen BUY gates and the sale/replace events at exact limit prices."""
    binaries, stages, _ = pinned_builds
    source_ids = []
    sources = []
    scope_exit = scenario == "scope_exit"
    prices = (100, 89, 98.125, 98.125, 99, 88) if scope_exit else (100, 89, 80, 93, 82, 74)
    for venue in ("bingx", "gate", "htx", "kucoin", "okx"):
        path = tmp_path / f"{venue}.bin"
        path.write_bytes(
            b"".join(
                struct.pack("<q4f", START + minute * 60_000, *([price] * 4))
                for minute, price in enumerate(prices)
            )
        )
        source_id = f"{venue}:A/USDT"
        source_ids.append(source_id)
        sources.append(
            {
                "id": source_id,
                "venue": venue,
                "symbol": "A/USDT",
                "path": str(path),
                "sha256": sha256(path),
                "records": len(prices),
                "first_ms": START,
                "last_ms": START + (len(prices) - 1) * 60_000,
                "rules": {
                    "price_mode": "tick",
                    "price_tick": "0.01",
                    "amount_tick": "1",
                    "min_amount": "1",
                    "min_cost": "0",
                },
            }
        )
    for rank in range(1, 11):
        stage = f"runs/full-{order}/rank{rank:02d}"
        digest = stages[stage]["binary_sha256"]
        row = binaries[digest]
        if "limit_orders_v1" not in row.get("execution_models", []):
            pytest.skip("set GRID_SWEEP_PROFILE_BUILDS to a limit-order profile build")
        plan = json.loads((HIST / stage / "plan.json").read_bytes())
        end = START + len(prices) * 60_000
        plan.pop("detail_mode")
        plan["source_selection"].update(source_ids=source_ids, selected_source_ids=source_ids)
        if scope_exit:
            # A high individual TP isolates the scope exit in six observations.
            plan["configurations"] = [
                {
                    "id": "delayed-reentry-limit",
                    "step_pct": "10",
                    "tp_pct": "15",
                    "exchange_tp_pct": "10",
                    "global_tp_pct": "7.5",
                    "grid_depth_pct": "50",
                }
            ]
        target = tmp_path / f"rank{rank:02d}"
        plan.update(
            sources=sources,
            start_ms=START,
            end_ms=end,
            entry_rules_v1=dict(
                first_entry=True, after_aggregate=True, activate_from_ms=START, deactivate_at_ms=end
            ),
            runtime_limits=dict(
                rss_bytes=0, min_available_bytes=0, min_free_disk_bytes=0, max_output_bytes=0
            ),
            execution_model="limit_orders_v1",
            output_dir=str(target),
            result_output="json",
            balance_statistics="hourly",
            chart_mode="on_demand",
            threads=1,
            audit_threads=1,
            trace=True,
            keep_results=False,
            resume=False,
        )
        job = target.with_suffix(".json")
        job.write_text(json.dumps(plan))
        proc = subprocess.run(
            [row["binary"], "research-sweep", job], capture_output=True, timeout=60, text=True
        )
        assert proc.returncode == 0, proc.stderr
        trades = [json.loads(line) for line in (target / "trades.jsonl").read_text().splitlines()]
        for source_id in source_ids:
            actual = [
                (t["timestamp_ms"] - START, t["side"], Fraction(t["price"]), t.get("exit_scope"))
                for t in trades
                if t["source_id"] == source_id
            ]
            expected = (
                [
                    (60_000, "BUY", Fraction(90), None),
                    (240_000, "SELL", Fraction("98.13"), "global"),
                    (300_000, "BUY", Fraction("88.31"), None),
                ]
                if scope_exit
                else [
                    (60_000, "BUY", Fraction(90), None),
                    (180_000, "SELL", Fraction("92.25"), None),
                    (240_000, "BUY", Fraction("83.02"), None),
                    (300_000, "BUY", Fraction("74.72"), None),
                ]
            )
            assert actual == expected
        if not scope_exit:
            hourly = list(_raw_frames(target / "series.bin"))
            venue_rows = [r for r in hourly if r["scope"].startswith("venue:")]
            assert len(venue_rows) == 5
            for r in venue_rows:
                # At the last BUY, two coins marked at 74 are freed by the
                # confirmed cancellation and reserved by the replacement.
                assert tuple(map(Fraction, r["ohlc"][6])) == tuple(map(Fraction, (0, 148, 0, 0)))
                assert Fraction(r["ohlc"][7][3]) == 148
        elif rank == 1:
            # End the archive in the minute where the scope sells all its inventory.
            # The delayed grid from 98.13 leaves its one-lot BUY at 88.31 reserved.
            eof = tmp_path / "final-minute"
            plan.update(end_ms=START + 5 * 60_000, output_dir=str(eof))
            plan["entry_rules_v1"].pop("deactivate_at_ms")
            job.write_text(json.dumps(plan))
            at_eof = subprocess.run([row["binary"], "research-sweep", job], capture_output=True)
            assert at_eof.returncode == 0, at_eof.stderr
            summary = json.loads((eof / "summary.json").read_bytes())["configurations"][0]
            for venue in summary["balances"]["venues"]:
                assert Fraction(venue["quote_used"]) == Fraction("88.31")
                assert Fraction(venue["base_cost_used"]) == 0
            for r in _raw_frames(eof / "series.bin"):
                used = Fraction(r["ohlc"][4][3])
                assert used == Fraction("88.31") * (5 if r["scope"] == "all" else 1)
            resumed = tmp_path / "interrupted"
            plan["entry_rules_v1"]["deactivate_at_ms"] = end
            plan.update(
                end_ms=end, output_dir=str(resumed), stop_after_blocks=3, max_timestamp_groups=1
            )
            job.write_text(json.dumps(plan))
            stop = subprocess.run([row["binary"], "research-sweep", job], capture_output=True)
            assert stop.returncode == 3, stop.stderr
            checkpoint = json.loads((resumed / "checkpoint.latest.json").read_bytes())
            snapshot = checkpoint["configurations"][0]
            assert snapshot["aggregate_cycles"]["global"]["exiting"]
            assert all(p["accepted_sell_lots"] == "1" for p in snapshot["pairs"])
            plan.pop("stop_after_blocks")
            plan.update(resume=True)
            job.write_text(json.dumps(plan))
            restart = subprocess.run([row["binary"], "research-sweep", job], capture_output=True)
            assert restart.returncode == 0, restart.stderr
            for name in ("series.bin", "trades.jsonl"):
                assert (resumed / name).read_bytes() == (target / name).read_bytes()
            assert (
                json.loads((resumed / "summary.json").read_bytes())["configurations"]
                == (json.loads((target / "summary.json").read_bytes())["configurations"])
            )
