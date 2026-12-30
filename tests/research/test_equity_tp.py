from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import run_equity_tp as study
from scripts.leader_execution_audit import check_execution_settings
from scripts.run_venue_funding import allocation_table
from scripts.venue_funding_inputs import VENUES


def test_spent_control_and_both_equity_targets_reuse_each_original_wallet() -> None:
    controls = study.controls(
        dict(
            labels=["P10", "Q10", "P12"],
            configurations=[
                dict(id=k, global_tp_pct="2", exchange_tp_pct="5", grid_depth_pct=depth)
                for k, depth in (("P10", 40), ("Q10", 50), ("P12", 60))
            ],
        )
    )
    prior = {
        order: {
            "P12": dict.fromkeys(VENUES, "0"),
            "Q10": dict(dict.fromkeys(VENUES, "0"), gate=need),
        }
        for order, need in (("ohlc", "10"), ("olhc", "20"))
    }
    wallets = allocation_table(controls, prior)
    batch, funds = study.variants(controls, wallets)
    assert controls["labels"] == ["P12", "Q10"]
    assert len(funds) == len(batch["configurations"]) == 6
    assert wallets["P12"]["demand"] != wallets["Q10"]["demand"]
    for label, cfg in zip(batch["labels"], batch["configurations"], strict=True):
        original, _, tag = label.partition("-")
        assert funds[label]["config_id"] == cfg["id"]
        assert funds[label]["demand"] == wallets[original]["demand"]
        assert sum(map(F, funds[label]["demand"].values())) == 10_000
        assert cfg["grid_depth_pct"] == (60 if original == "P12" else 50)
        assert cfg["exchange_tp_pct"] == "5"
        assert F(cfg["global_tp_pct"]) == (10 if tag == "equity-g10" else 2)
        assert ("equity_tp_v1" in cfg) == bool(tag)


def test_exact_reference_continuity_at_signal() -> None:
    cfg = dict(global_tp_pct="10", exchange_tp_pct="5")
    refs = [F(10_000), F(4000), *[F(1000)] * 6]
    venue = dict(scope_index=1, equity_before="4000", equity_at_signal="4200")
    study.check_signal(venue, cfg, refs)
    assert refs[:2] == [10_000, 4200]
    with pytest.raises(ValueError, match="reference"):
        study.check_signal(venue, cfg, refs)
    portfolio = dict(
        scope_index=0,
        equity_before="10000",
        equity_at_signal="11000",
        venue_equity_at_signal=["3800", *["1200"] * 6],
    )
    with pytest.raises(ValueError, match="premature"):
        study.check_signal(dict(portfolio, equity_at_signal="10999.9999999999999"), cfg, refs)
    with pytest.raises(ValueError, match="venue equity"):
        study.check_signal(dict(portfolio, equity_at_signal="11001"), cfg, refs)
    study.check_signal(portfolio, cfg, refs)
    assert refs == [11000, 3800, *[1200] * 6]
    study.check_signal(dict(venue, equity_before="3800", equity_at_signal="3990"), cfg, refs)
    assert refs[0] == 11000


def test_audit_frozen_mean_and_elapsed_phases() -> None:
    cfg = dict(
        global_tp_pct="10",
        exchange_tp_pct="5",
        mr_v1=dict(venue_mean=True, listings=True, confirm_minutes=15),
    )
    venue = dict(
        scope_index=1,
        confirmation_start_ms=1000,
        timestamp_ms=901_000,
        working_grids=3,
        grid_step_sum_half_pct=80,
        target_pct="40/3",
        equity_before="3000",
        equity_at_signal="3400",
    )
    refs = [F(10_000), F(3000)]
    for changes in (
        dict(target_pct="5"),
        dict(grid_step_sum_half_pct=79),
        dict(working_grids=4),
        dict(equity_at_signal="3399.9999999999999999"),
        dict(timestamp_ms=900_000),
        dict(confirmation_start_ms=4000, timestamp_ms=904_000),
    ):
        with pytest.raises(ValueError):
            study.check_signal({**venue, **changes}, cfg, refs)
    with pytest.raises(ValueError, match="interval"):
        study.check_signal(venue, cfg, refs, after_ms=1000)
    with pytest.raises(ValueError, match="fields"):
        study.check_signal(dict(venue, scope_index=0), cfg, refs)
    study.check_signal(venue, cfg, refs)
    assert refs == [10_000, 3400]


def test_daily_half_audit_binds_score_and_policy() -> None:
    plan = dict(
        single_daily_v1=True,
        grid_buy_policy_v2="skip",
        selection_review_minutes=60,
        abn_features_v1={"path": "scores.bin", "sha256": "00" * 32},
    )
    cfg = dict(
        id="test",
        step_pct="10",
        tp_pct="8",
        exchange_tp_pct="5",
        global_tp_pct="10",
        grid_depth_pct="60",
        equity_tp_v1=True,
        prepost_full_grid_v1=True,
        independent_minute_tp_cycles_v1=True,
        tp_freshness_v1="last_known_capped",
        portfolio_selection_v1=dict(top_k=40, score="protected", weight="fixed"),
        mr_v1=dict(score="abn_eqb", venue_half=True),
    )
    daily = dict(top_k=None, venue_half=True, score="abn_eqb", weight="fixed")
    policy = dict(
        score="abn_eqb",
        venue_half=True,
        local_tp="fixed",
        listings=False,
        lower_entry=False,
        venue_mean=False,
        confirm_minutes=0,
        trail_minutes=0,
    )
    frame = dict(
        cfg,
        single_daily_v1=True,
        grid_buy_policy_v2="skip",
        resting_grid_buys_v1=184,
        selection_review_minutes=1440,
        portfolio_selection=daily,
        mr_v1=policy,
    )
    check_execution_settings(cfg, frame, plan, freshness="last_known_capped")
    for changes in (
        dict(selection_review_minutes=60),
        dict(portfolio_selection=dict(daily, top_k=40)),
        dict(portfolio_selection=dict(daily, score="abn10")),
        dict(mr_v1=dict(policy, venue_mean=True)),
        dict(mr_v1=dict(policy, confirm_minutes=False)),
    ):
        with pytest.raises(ValueError):
            check_execution_settings(cfg, {**frame, **changes}, plan, freshness="last_known_capped")


def test_audit_preserves_signed_days_distinct_from_profit_and_equity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "engine").mkdir()
    wallets = dict(dict.fromkeys(VENUES, "1000"), gate="4000")
    plan = dict(
        sources=[],
        configurations=[
            dict(id="one", venue_funding_v1=wallets, global_tp_pct="2", exchange_tp_pct="5")
        ],
    )
    frames = [
        dict(
            kind="balance_day_v1",
            config_id="one",
            scope_index=0,
            day_ms=i * 86_400_000,
            ohlc=[[], [None, None, None, c]],
        )
        for i, c in enumerate(("10", "6"))
    ]
    summary = dict(
        trading_universe_v1=dict(excluded={"gate:X3L/USDT": "embedded_leverage"}),
        configurations=[
            dict(
                id="one",
                performance=dict(
                    total=dict(
                        overall=dict(net_profit_closed="10", net_loss_closed="4", total_pnl="4")
                    )
                ),
            )
        ],
    )
    monkeypatch.setattr(study, "_logical_sources", lambda *_: [])
    monkeypatch.setattr(study, "_raw_frames", lambda _: iter(frames))
    row = study.audit_series(tmp_path, plan, summary)["one"]
    assert row["negative_realized_days"] == 1
    assert row["worst_realized_day"] == "-4"
    assert row["profit_closed"] == "10"
    assert row["realized_pnl"] == "6"
    assert row["ending_equity"] == "10004"
    frames.append(dict(kind="portfolio_phase_v1", config_id="one", fills=[["gate:X3L/USDT"]]))
    with pytest.raises(ValueError, match="excluded fill"):
        study.audit_series(tmp_path, plan, summary)


def test_only_explicit_gap_carry_can_confirm_after_the_exact_deadline() -> None:
    cfg = dict(exchange_tp_pct="5", mr_v1=dict(confirm_minutes=15))
    signal = dict(
        scope_index=1,
        confirmation_start_ms=0,
        timestamp_ms=1_200_000,
        target_pct="5",
        equity_before="100",
        equity_at_signal="105",
    )
    refs = [F(100), F(100)]
    with pytest.raises(ValueError, match="confirmation interval"):
        study.check_signal(signal, cfg, refs)
    cfg["mr_v1"] = dict(confirm_minutes=15, carry_gaps=True, wick_minimum=True)
    with pytest.raises(ValueError, match="confirmation interval"):
        study.check_signal(dict(signal, timestamp_ms=843_000), cfg, refs)
    study.check_signal(signal, cfg, refs)
    assert refs[1] == 105
