"""The funding, wicks and selection policy stay paired across listing horizons."""

import threading
from pathlib import Path

import pytest

from scripts import mr_age, mr_windows, run_stability
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_study import Row, plans_for
from scripts.run_daily_balances import GIB
from scripts.stability_metrics import _scientific_hash


def test_age_pair_isolates_listing_horizon(tmp_path: Path) -> None:
    def flags(days: int) -> Row:
        path = tmp_path / f"windows-{days}.bin"
        path.write_bytes(bytes([days]))
        return dict(path=str(path), sha256=run.sha256(path))

    meta: Row = dict(
        stage="age",
        schema=mr_age.SCHEMA,
        usdt_listings_v1=True,
        features_plan_sha256="control",
        windows_features_v1=flags(30),
        templates={},
        seven_days=dict(
            features_plan_sha256="test",
            selection_features=dict(parts=[dict(plan_sha256="test")]),
            windows_features_v1=flags(7),
        ),
    )
    for period in PERIODS:
        control = dict(
            id=mr_windows.TEMPLATE,
            mr_v1=dict(wick_signal="either", wick_rank=True),
            venue_funding_v1={"gate": period},
        )
        template = tmp_path / "templates" / f"{period}.json"
        run.write_json(
            template,
            dict(
                usdt_listings_v1=True,
                configurations=[control],
                selection_features=dict(parts=[dict(plan_sha256="control")]),
                runtime_limits={},
            ),
        )
        meta["templates"][period] = run.sha256(template)
    run.write_json(tmp_path / "adaptive.json", meta)
    plans = plans_for(tmp_path)
    assert len(plans) == 8
    for period in PERIODS:
        a, b = (plans[period + suffix] for suffix in ("-L30", "-L07"))
        assert a.get("listing_days_v1", 30) == 30 and b["listing_days_v1"] == 7
        assert a["threads"] == b["threads"] == 1
        assert a["windows_features_v1"] != b["windows_features_v1"]
        control, test = a["configurations"][0], b["configurations"][0]
        assert dict(test, id=control["id"]) == control
        assert test["mr_v1"] == dict(
            cap_reentry=True,
            local_tp="step",
            sigma_days=7,
            wick_days=30,
            wick_rank=True,
            wick_signal="either",
            spacing="narrow",
        )
        row = dict(
            period=period,
            listing_days_v1=7,
            config_id=test["id"],
            mr_v1=test["mr_v1"],
            funding=test["venue_funding_v1"],
            cycle_step_counts={"3": 1},
            cycle_level_counts={"3": 30},
        )
        mr_age.check_packet(period + "-L07", [row], b)
        with pytest.raises(ValueError, match="age result"):
            mr_age.check_packet(period + "-L07", [dict(row, listing_days_v1=30)], b)
    meta["seven_days"]["features_plan_sha256"] = "control"
    with pytest.raises(ValueError, match="separately bound"):
        mr_age.matched_plans(tmp_path, meta)


def test_reserve_both_listing_tables_once(tmp_path: Path) -> None:
    plans: dict[str, Row] = {}
    for days in (30, 7):
        feature = tmp_path / str(days)
        with feature.open("wb") as f:
            f.truncate(14 * GIB)
        desc = dict(parts=[dict(path=str(feature), sha256="1" * 64)])
        for period in PERIODS:
            plans[f"{period}-{days}"] = dict(
                selection_features=desc,
                windows_features_v1={"path": str(days)},
                **({"listing_days_v1": 7} if days == 7 else {}),
            )
    memory = run_stability._feature_memory(plans)
    assert memory.shared_readonly == 13 * GIB
    assert memory.free == memory.capacity - 26 * GIB
    with memory.reserve(20 * GIB, threading.Event()):
        assert memory.free == memory.capacity - 33 * GIB
    assert memory.free == memory.capacity - 26 * GIB
    plans["12-ohlc-7"]["selection_features"] = plans["12-ohlc-30"]["selection_features"]
    with pytest.raises(ValueError, match="shared features"):
        run_stability._feature_memory(plans)


def test_long_age_adds_only_four_matched_packets(tmp_path: Path) -> None:
    prior = tmp_path / "prior"
    windows = tmp_path / "windows.bin"
    windows.write_bytes(b"90")
    meta: Row = dict(
        stage="age",
        schema=mr_age.LONG_SCHEMA,
        listing_days_v1=90,
        usdt_listings_v1=True,
        windows_features_v1=dict(path=str(windows), sha256=run.sha256(windows)),
        features_plan_sha256="long",
        templates={},
    )
    for period in PERIODS:
        path = tmp_path / "templates" / (period + ".json")
        cfg = dict(
            id=mr_windows.TEMPLATE,
            mr_v1=dict(wick_signal="either", wick_rank=True),
            venue_funding_v1={"gate": period},
        )
        run.write_json(
            path,
            dict(
                usdt_listings_v1=True,
                listing_days_v1=90,
                selection_features=dict(parts=[dict(plan_sha256="long")]),
                configurations=[cfg],
                runtime_limits={},
            ),
        )
        meta["templates"][period] = run.sha256(path)
    run.write_json(tmp_path / "adaptive.json", meta)
    plans = plans_for(tmp_path)
    assert set(plans) == {p + "-L90" for p in PERIODS}
    hashes = {}
    for name, plan in plans.items():
        assert plan["listing_days_v1"] == 90
        (cfg,) = plan["configurations"]
        assert cfg["id"] == "P12-A-step-cap-L90"
        assert cfg["mr_v1"]["wick_days"] == 30 and cfg["mr_v1"]["sigma_days"] == 7
        for days in (7, 30):
            suffix = f"-L{days:02}"
            k = name[:-4] + suffix
            old = dict(plan, configurations=[dict(cfg, id=mr_age.PROFILE + suffix)])
            if days == 7:
                old["listing_days_v1"] = days
            else:
                del old["listing_days_v1"]
            run.write_json(prior / "runs" / k / "plan.json", old)
            hashes[k] = _scientific_hash(old)
    run.write_json(prior / "study.json", dict(adaptive=dict(schema=mr_age.SCHEMA), plans=hashes))
    run.write_json(prior / "results.json", [])
    digest = run.sha256(prior / "results.json")
    run.write_json(prior / "age-report.json", dict(results_sha256=digest))
    run.write_json(
        prior / "status.json",
        dict(
            status="COMPLETE",
            completed=8,
            total=8,
            results_sha256=digest,
            study_sha256=run.sha256(prior / "study.json"),
        ),
    )
    run.write_json(
        prior / "handoff.json",
        dict(
            status_sha256=run.sha256(prior / "status.json"),
            report_sha256=run.sha256(prior / "age-report.json"),
        ),
    )
    ref = mr_age.bind_reference(tmp_path, prior, plans)
    assert ref["report_sha256"] == run.sha256(tmp_path / "reference.json")
    plans["12-ohlc-L90"]["configurations"][0]["mr_v1"]["wick_days"] = 90
    with pytest.raises(ValueError, match="unmatched age inputs"):
        mr_age.bind_reference(tmp_path, prior, plans)
