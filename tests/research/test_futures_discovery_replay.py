from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from .test_futures_replay import MINUTE, START, fixture, row


@pytest.fixture
def discovery_binary() -> Path:
    configured = os.environ.get("GRID_FUTURES_DISCOVERY_BINARY")
    if not configured or not Path(configured).is_file():
        pytest.skip("set GRID_FUTURES_DISCOVERY_BINARY to the standalone replay executable")
    return Path(configured)


def policy(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "discovery",
        "step_pct": 10,
        "tp_pct": 2,
        "depth_pct": 50,
        "max_entries": 1,
        "age_days": 0,
        "aged_tp_pct": 1,
        "profile": "full",
        "leverage": 1,
        **overrides,
    }


def replay(binary: Path, manifest: Path, plan: Path | None = None) -> dict[str, Any]:
    arguments = [str(binary), str(manifest)]
    if plan:
        arguments.append(str(plan))
    child = subprocess.run(arguments, capture_output=True, check=False, text=True)
    assert child.returncode == 0, child.stderr
    result: dict[str, Any] = json.loads(child.stdout)
    return result


def discovery_plan(
    directory: Path,
    *policies: dict[str, Any],
    include_legacy_baseline: bool = False,
    **options: Any,
) -> Path:
    plan = directory / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "schema": "grid-futures-discovery-plan-v1",
                "configurations": list(policies),
                "include_legacy_baseline": include_legacy_baseline,
                **options,
            }
        )
    )
    return plan


def shift_minute_tapes(manifest: Path, delta_ms: int) -> None:
    dataset = json.loads(manifest.read_text())
    for name in ("trade", "mark"):
        path = manifest.parent / dataset[name]["path"]
        data = bytearray(path.read_bytes())
        for offset in range(0, len(data), 24):
            timestamp = struct.unpack_from("<q", data, offset)[0]
            struct.pack_into("<q", data, offset, timestamp + delta_ms)
        path.write_bytes(data)
        dataset[name]["sha256"] = hashlib.sha256(data).hexdigest()
    assert not (manifest.parent / dataset["funding"]["path"]).read_bytes()
    for name in ("start_ms", "end_ms"):
        dataset[name] += delta_ms
    for name in ("coverage_start_ms", "coverage_end_ms"):
        dataset["funding"][name] += delta_ms
    manifest.write_text(json.dumps(dataset))


def test_month_boundary_equity_and_censored_holds(tmp_path: Path, discovery_binary: Path) -> None:
    manifest = fixture(
        tmp_path / "two-months",
        [(p, p, p, p) for p in (100, 89, 93, 80, 80)],
        [(p, p, p, p) for p in (100, 90, 93, 83, 83)],
        [],
    )
    shift_minute_tapes(manifest, -2 * MINUTE)
    plan = discovery_plan(tmp_path, policy())
    report = replay(discovery_binary, manifest, plan)
    assert report["schema"] == "grid-futures-discovery-v1"
    assert report["plan_sha256"] == hashlib.sha256(plan.read_bytes()).hexdigest()
    assert len(report["scenarios"]) == 8
    result = row(report, exposure="fixed_collateral")
    assert result["entry_fills"] == 2 and result["tp_fills"] == 1
    assert result["closed_episodes"] == 1
    assert result["closed_hold_ms_sum"] == result["closed_hold_ms_max"] == MINUTE
    assert result["open_hold_ms"] == 2 * MINUTE
    assert result["held_ms"] == 3 * MINUTE
    october, november = result["monthly"]
    assert october["end_ms"] == november["start_ms"] == START
    assert not october["complete"] and not november["complete"]
    assert october["entry_fills"] == november["entry_fills"] == 1
    assert october["tp_fills"] == 0 and november["tp_fills"] == 1
    assert (
        Fraction(october["ending_equity"])
        == Fraction(november["opening_equity"])
        == Fraction("99.91")
    )
    assert Fraction(november["ending_equity"]) == Fraction("101.91558")
    assert october["held_ms"] + november["held_ms"] == result["held_ms"]


def test_aged_profit_guard_reprices_after_funding_without_using_same_observation(
    tmp_path: Path, discovery_binary: Path
) -> None:
    prices = [100.0, 89.0] + [90.0] * 1438 + [91.10, 91.10, 91.25]
    manifest = fixture(
        tmp_path / "age",
        [(p, p, p, p) for p in prices],
        [(100.0, 100.0, 100.0, 100.0)] + [(90.0, 90.0, 90.0, 90.0)] * (len(prices) - 1),
        [(START + 1441 * MINUTE, 11 * 10**9)],
    )
    report = replay(discovery_binary, manifest, discovery_plan(tmp_path, policy(age_days=1)))
    risk_first = row(report, exposure="fixed_collateral")
    trade_first = row(report, exposure="fixed_collateral", precedence="trade_before_mark_funding")
    for result in (risk_first, trade_first):
        assert result["tp_fills"] == result["aged_tp_reprices"] == 1
        assert result["open_hold_ms"] is None
    assert risk_first["closed_hold_ms_sum"] == 1441 * MINUTE
    assert trade_first["closed_hold_ms_sum"] == 1440 * MINUTE
    assert Fraction(risk_first["net_pnl"]) == Fraction(".00882")
    assert Fraction(risk_first["funding_cashflow"]) == Fraction("-.99")
    assert Fraction(trade_first["net_pnl"]) == Fraction(".7191")
    assert Fraction(trade_first["funding_cashflow"]) == 0


def test_discovery_legacy_controls_preserve_every_original_metric(
    tmp_path: Path, discovery_binary: Path
) -> None:
    manifest = fixture(
        tmp_path / "legacy",
        [(100, 100, 100, 100), (100, 100, 89, 89), (90, 95, 90, 95)],
        [(100, 100, 100, 100), (90, 90, 90, 90), (90, 90, 90, 90)],
        [(START + 2 * MINUTE, 10**9)],
    )
    original = replay(discovery_binary, manifest)
    plan = discovery_plan(tmp_path, include_legacy_baseline=True)
    reviewed = replay(discovery_binary, manifest, plan)
    assert len(original["scenarios"]) == 128
    assert len(reviewed["scenarios"]) == 16
    for result in reviewed["scenarios"]:
        key = {
            name: result[name]
            for name in ("side", "profile", "leverage", "exposure", "trade_path", "precedence")
        }
        frozen = row(original, **key)
        assert {name: result[name] for name in frozen} == frozen


def test_aged_entry_cancel_precedes_crossing_and_next_episode_can_enter(
    tmp_path: Path, discovery_binary: Path
) -> None:
    days = 7 * 1440
    trade = [100, 99] + [100] * (days - 1) + [89, 100, 105, 91]
    manifest = fixture(
        tmp_path / "aged-entry",
        [(price, price, price, price) for price in trade],
        [(100, 100, 100, 100)] * len(trade),
        [],
    )
    report = replay(
        discovery_binary,
        manifest,
        discovery_plan(
            tmp_path,
            policy(id="control", profile="basic", max_entries=2),
            policy(id="stop", profile="basic", max_entries=2, stop_additions_age_days=7),
            initial_collateral="250",
        ),
    )
    for path in ("OHLC", "OLHC"):
        for precedence in ("mark_funding_before_trade", "trade_before_mark_funding"):
            filters = {
                "profile": "basic",
                "exposure": "fixed_collateral",
                "trade_path": path,
                "precedence": precedence,
            }
            stopped = row(report, config_id="stop", **filters)
            control = row(report, config_id="control", **filters)
            assert stopped["aged_entry_cancellations"] == 1
            assert stopped["tp_fills"] == control["tp_fills"] == 1
            assert stopped["entry_fills"] == control["entry_fills"] == 2
            assert stopped["closed_hold_ms_max"] == (days + 2) * MINUTE
            assert control["closed_hold_ms_max"] == (days + 1) * MINUTE
            assert stopped["open_hold_ms"] == MINUTE
            assert control["open_hold_ms"] is None


def test_schedule_replaces_flat_entry_by_cash_and_reuses_exact_collateral(
    tmp_path: Path, discovery_binary: Path
) -> None:
    prices = [100, 89, 110, 109, 111, 112]
    manifest = fixture(
        tmp_path / "scheduled-cash",
        [(price, price, price, price) for price in prices],
        [(100, 100, 100, 100)] * len(prices),
        [],
    )
    schedule = [
        {"start_ms": START, "config_id": "old"},
        {"start_ms": START + MINUTE, "config_id": "cash"},
        {"start_ms": START + 2 * MINUTE, "config_id": "new"},
    ]
    report = replay(
        discovery_binary,
        manifest,
        discovery_plan(
            tmp_path,
            policy(id="old", profile="basic"),
            policy(id="new", profile="basic", tp_pct=1),
            initial_collateral="1000/3",
            schedule=schedule,
        ),
    )
    assert report["schedule"] == schedule
    result = row(report, profile="basic", exposure="fixed_collateral", config_id="scheduled")
    assert Fraction(result["initial_collateral"]) == Fraction(1000, 3)
    assert Fraction(result["monthly"][0]["opening_equity"]) == Fraction(1000, 3)
    assert Fraction(result["ending_equity"]) - Fraction(result["net_pnl"]) == Fraction(1000, 3)
    assert Fraction(result["net_pnl"]) == Fraction("0.8789")
    assert result["entry_fills"] == result["tp_fills"] == 1
    assert result["last_active_config_id"] == "new"
    assert result["pending_config_id"] is None
    assert [transition["applied_ms"] for transition in result["policy_transitions"]] == [
        START + MINUTE,
        START + 2 * MINUTE,
    ]


def test_schedule_applies_latest_choice_only_after_existing_position_closes(
    tmp_path: Path, discovery_binary: Path
) -> None:
    prices = [100, 99, 101, 102, 103, 92, 94, 105]
    manifest = fixture(
        tmp_path / "scheduled-position",
        [(price, price, price, price) for price in prices],
        [(100, 100, 100, 100)] * len(prices),
        [],
    )
    report = replay(
        discovery_binary,
        manifest,
        discovery_plan(
            tmp_path,
            policy(id="old", profile="basic"),
            policy(id="new", profile="basic", tp_pct=1, step_pct=8),
            initial_collateral="200",
            schedule=[
                {"start_ms": START, "config_id": "old"},
                {"start_ms": START + 2 * MINUTE, "config_id": "cash"},
                {"start_ms": START + 3 * MINUTE, "config_id": "new"},
            ],
        ),
    )
    result = row(report, profile="basic", exposure="fixed_collateral", config_id="scheduled")
    assert result["policy_transitions"] == [
        {
            "effective_from_ms": START + 3 * MINUTE,
            "applied_ms": START + 4 * MINUTE,
            "previous_configuration_id": "old",
            "configuration_id": "new",
        }
    ]
    assert result["entry_fills"] == result["tp_fills"] == 2
    assert Fraction(result["net_pnl"]) == Fraction("2.54938")
    assert result["closed_hold_ms_sum"] == 5 * MINUTE
    assert result["open_hold_ms"] is None


def test_cash_only_schedule_posts_no_position_or_fees(
    tmp_path: Path, discovery_binary: Path
) -> None:
    prices = [(100, 100, 100, 100), (99, 99, 99, 99)]
    manifest = fixture(tmp_path / "scheduled-inactive", prices, prices, [(START + MINUTE, 10**9)])
    report = replay(
        discovery_binary,
        manifest,
        discovery_plan(tmp_path, schedule=[{"start_ms": START, "config_id": "cash"}]),
    )
    assert len(report["scenarios"]) == 8
    for result in report["scenarios"]:
        assert result["last_active_config_id"] == "cash"
        assert result["entry_fills"] == result["tp_fills"] == 0
        assert Fraction(result["ending_equity"]) == 100
        assert Fraction(result["fees"]) == Fraction(result["funding_cashflow"]) == 0


def test_cash_selection_across_month_waits_for_limit_exit_without_new_entry(
    tmp_path: Path, discovery_binary: Path
) -> None:
    prices = [100, 99, 100, 103, 89]
    manifest = fixture(
        tmp_path / "scheduled-next-month",
        [(price, price, price, price) for price in prices],
        [(100, 100, 100, 100)] * len(prices),
        [],
    )
    shift_minute_tapes(manifest, -2 * MINUTE)
    result = row(
        replay(
            discovery_binary,
            manifest,
            discovery_plan(
                tmp_path,
                policy(id="old", profile="basic"),
                initial_collateral="200",
                schedule=[
                    {"start_ms": START - 2 * MINUTE, "config_id": "old"},
                    {"start_ms": START, "config_id": "cash"},
                ],
            ),
        ),
        profile="basic",
        exposure="fixed_collateral",
        config_id="scheduled",
    )
    october, november = result["monthly"]
    assert october["entry_fills"] == november["tp_fills"] == 1
    assert october["tp_fills"] == november["entry_fills"] == 0
    assert Fraction(october["ending_equity"]) == Fraction(november["opening_equity"])
    assert Fraction(result["ending_equity"]) == Fraction("201.798")
    assert result["last_active_config_id"] == "cash"
    assert result["policy_transitions"] == [
        {
            "effective_from_ms": START,
            "applied_ms": START + MINUTE,
            "previous_configuration_id": "old",
            "configuration_id": "cash",
        }
    ]
