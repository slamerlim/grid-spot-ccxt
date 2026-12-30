"""Validate independent BUY and ranking sources, frozen waves and fail-closed publication."""

import subprocess
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import streamlit as st

from scripts import mr_density, mr_inputs, mr_listing_counts, results_gallery_view
from scripts import mr_listing_study as study
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.leader_execution_audit import _MR_DEFAULTS, _check_mr
from scripts.mr_inputs import write
from scripts.mr_study import Row
from scripts.stability_metrics import _scientific_hash


def test_listing_wave_design() -> None:
    tests = [study.settings(wave) for wave in (1, 2, 3)]
    assert list(map(len, tests)) == [11, 11, 10]
    cases = {k.split("-")[1]: v for w in tests for k, v in w.items()}
    assert sorted(cases) == [f"C{i:02d}" for i in range(32)]
    assert cases.pop("C00") == dict(ceiling=3, source="usdt", rating="base", smooth=True)
    assert cases.pop("C19") == dict(cases["C18"], smooth=False)
    assert all(v["smooth"] for v in cases.values())
    assert {(v["ceiling"], v["source"], v["rating"]) for v in cases.values()} == set(
        product((5, 7, 9), ("usdt", "eqb"), ("base", "eqb", "usdt", "sqrt_usdt", "sqrt_eqb"))
    )
    assert [{v["ceiling"] for v in w.values()} for w in tests] == [{3, 5}, {9}, {7}]
    with pytest.raises(ValueError):
        study.settings(0)


@pytest.mark.parametrize(
    "wave", [study.WIDE_WAVE, *study.SPLIT_WAVES, study.PATH_WAVE, *study.TOP_WAVES]
)
def test_wide_rp_target_uses_all_four_exact_peak_ratios(wave: int) -> None:
    cids = list(study.settings(wave))
    field = "monthly_realized_profit_pct_of_peak_spent"
    rows: dict[tuple[str, str], Row] = {
        key: {field: "10", "monthly_realized_pnl_pct_of_initial_capital": "0"}
        for key in product(cids, PERIODS)
    }
    for cid, period in zip(cids, PERIODS, strict=False):
        rows[cid, period][field] = "999999/100000"
    if len(cids) > 4:
        rows[cids[4], PERIODS[0]][field] = None
    table = [line for line in study.rp_summary(rows, wave) if line.startswith("| P12-")]
    assert len(table) == len(cids)
    assert all(line.endswith("| 10.000% | нет |") for line in table[:4])
    if len(cids) > 4:
        assert table[4].endswith("| — | нет |")
    assert all(line.endswith("| 10.000% | да |") for line in table[5:])


def _sidecar() -> Row:
    return dict(
        path=str(mr_listing_counts.CACHE / "counts.bin"), sha256=mr_listing_counts.COUNTS_SHA256
    )


def _base() -> Row:
    return dict(
        minute_balances_v1=True,
        all_quote_listings_v1=True,
        windows_features_v1={"path": "local", "sha256": "a" * 64},
        delisting_exit_v1=True,
        configurations=[
            dict(
                id="P12-EQB-buy9to3-sell8",
                equity_tp_v1=True,
                tp_freshness_v1="last_known_capped",
                step_pct="3.0",
                grid_depth_pct="60",
                tp_pct="8.0",
                venue_funding_v1={"venue": "10000"},
                portfolio_selection_v1=dict(
                    top_k=220, weight="fixed", score="protected", one_per_venue=True
                ),
                mr_v1=dict(
                    spacing="narrow9",
                    sigma_days=90,
                    local_tp="fixed",
                    lower_entry=True,
                    trail_minutes=5,
                    confirm_minutes=15,
                    cap_reentry=True,
                    lift_open_grid=True,
                    trail_minimum=True,
                    carry_gaps=True,
                ),
            )
        ],
    )


def test_wide_only_changes_buy_scale() -> None:
    rows = study.settings(study.WIDE_WAVE)
    controls = {k.split("-")[1]: v for k, v in rows.items() if k in study.settings(1)}
    assert set(controls) == {"C00", "C02", "C04", "C21"}
    assert list(study.allowed_steps(30)) == [5, 10, 15, 20, 25, 30]
    assert list(study.allowed_steps(50)) == [10, 20, 30, 40, 50]
    pairs = []
    for key, policy in rows.items():
        if key in study.settings(1):
            assert policy == study.settings(1)[key]
            continue
        code = key.split("-")[2]
        assert policy == dict(controls[code], ceiling=policy["ceiling"])
        assert policy["source"] == "eqb" and policy["smooth"]
        pairs.append((code, policy["ceiling"]))
    assert pairs == list(product(("C02", "C04", "C21"), (30, 50)))
    invalid = [0] * 51
    invalid[6] = 1
    with pytest.raises(ValueError, match="off-scale"):
        study.step_totals({"selected_by_step": invalid}, 30)


def test_split_matrix_matches_all_three_buy_scales_seats_and_sizes() -> None:
    ids: list[str] = []
    for wave, width in ((5, 10), (6, 5), (7, 1)):
        cases = study.settings(wave)
        assert len(cases) == 12
        for (cid, policy), (seats, av) in zip(
            cases.items(), product((1, 20, 30), (-1, 0, 1, 2)), strict=True
        ):
            ids.append(cid.split("-")[1])
            split = dict(venue_seats=seats, buy_increment=width, av_tenths=av)
            assert policy == dict(
                ceiling=50, rating="base", source="eqb", smooth=True, split_v1=split
            )
            assert study.policy_steps(policy) == range(max(3, width), 51, width)
            assert cid.endswith("-sell3to9")
        for change in (
            dict(venue_seats=21),
            dict(buy_increment=True),
            dict(buy_increment=2),
            dict(av_tenths=3),
            dict(av_tenths=False),
        ):
            with pytest.raises(ValueError, match="invalid split"):
                study.policy_steps(dict(policy, split_v1=split | change))
    assert ids == [f"V{i:02d}" for i in range(1, 37)]


@pytest.mark.parametrize(
    "wave",
    [
        1,
        2,
        3,
        study.WIDE_WAVE,
        *study.SPLIT_WAVES,
        study.PATH_WAVE,
        *study.TOP_WAVES,
    ],
)
def test_packet_audit_and_step_bounds(tmp_path: Path, wave: int) -> None:
    meta = study.metadata(wave, "a" * 64, _sidecar())
    with patch("scripts.price_anomalies.load", return_value={"events": []}):
        plans = {p: study.packet(_base(), tmp_path, f"{p}-listing", meta) for p in PERIODS}
    assert all(
        ("price_anomalies_v1" in p) == (wave in (study.FLOOR_WAVE, study.DENSITY_WAVE))
        for p in plans.values()
    )
    n = mr_density.case_count(meta)
    assert sum(p["threads"] for p in plans.values()) == 2 * (min(n, 10) + min(n, 6))
    assert all(0 < p["threads"] <= n for p in plans.values())
    assert all(len(p["configurations"]) == n for p in plans.values())
    plan = plans["12-ohlc"]
    desc = plan["usdt_counts_v1"]
    moved = dict(plan, usdt_counts_v1=dict(desc, path="other"))
    wrong = dict(plan, usdt_counts_v1=dict(desc, sha256="b" * 64))
    assert _scientific_hash(moved) == _scientific_hash(plan) != _scientific_hash(wrong)
    rows = []
    for cfg in plan["configurations"]:
        policy = cfg["mr_v1"]
        assert not any("wick" in k or "guard" in k for k in policy)
        assert cfg["tp_pct"] == "8.0" and policy["local_tp"] == "fixed"
        frame = dict(
            mr_v1=_MR_DEFAULTS | policy,
            equity_tp_v1=True,
            portfolio_selection=dict(funding_order="score_cost_sha256"),
        )
        _check_mr(cfg, frame, plan)
        for altered in (dict(cfg, tp_pct="6.0"), dict(cfg, id="wrong")):
            with pytest.raises(ValueError, match="invalid listing"):
                _check_mr(altered, frame, plan)
        with pytest.raises(ValueError, match="invalid listing"):
            _check_mr(cfg, frame, wrong)
        listing = policy["listing_study_v1"]
        if "split_v1" in listing:
            # Even matching frame and plan must not relabel a case from this wave.
            split = listing["split_v1"]
            altered_listing = dict(listing, split_v1=dict(split, av_tenths=True))
            invalid = dict(policy, listing_study_v1=altered_listing)
            with pytest.raises(ValueError, match="invalid listing"):
                _check_mr(dict(cfg, mr_v1=invalid), dict(frame, mr_v1=_MR_DEFAULTS | invalid), plan)
        cap = listing["ceiling"]
        floor = study.policy_steps(listing).start
        selected = [0] * (51 if cap > 10 else 11)
        cap = study.policy_steps(listing)[-1]
        planned = [0] * len(selected)
        selected[cap] = 10
        planned[floor] = 17
        totals = study.step_totals(
            dict(selected_by_step=selected, planned_by_step=planned), listing
        )
        assert totals == dict(selected_by_step={str(cap): 10}, planned_by_step={str(floor): 17})
        rows.append(
            dict(
                config_id=cfg["id"],
                label=cfg["id"],
                packet="12-ohlc-listing",
                period="12-ohlc",
                funding=cfg["venue_funding_v1"],
                mr_v1=policy,
                listing_days_v1=30,
                buy_count=1,
                sell_count=1,
                cycle_step_counts={str(floor): 2},
                cycle_level_counts={str(floor): 5},
                grid_uplifts_v1=dict(raised_with_sell=0, raised=1),
                wicks=dict(wick_reversals=0, wick_buys=1, delisting_sells=0),
                trade_hash="a" * 64,
                **totals,
            )
        )
    with patch.object(mr_density, "_packet", return_value=plan):
        mr_density.check_packet(tmp_path, "12-ohlc-listing", rows, plan, meta)
        rows[0]["planned_by_step"] = {"2": 3}
        with pytest.raises(ValueError, match="listing step totals"):
            mr_density.check_packet(tmp_path, "12-ohlc-listing", rows, plan, meta)


def test_gallery_describes_effective_step_and_rating(tmp_path: Path) -> None:
    meta = study.metadata(1, "a" * 64, _sidecar())
    cases = study.packet(_base(), tmp_path, "12-ohlc-listing", meta)["configurations"]
    wide = study.packet(_base(), tmp_path, "12-ohlc-listing", dict(meta, wave=study.WIDE_WAVE))
    for cfg, text in zip(
        (cases[0], cases[3], cases[8], *wide["configurations"][4:6]),
        (
            "шаг BUY и рейтинг не зависят",
            "protected × √Q",
            "protected × √U",
            "5%, 10%, 15%, 20%, 25%, 30%",
            "10%, 20%, 30%, 40%, 50%",
        ),
        strict=True,
    ):
        with (
            patch.object(st, "expander"),
            patch.object(st, "write") as output,
            patch.object(st, "json"),
            patch.object(st, "caption"),
        ):
            results_gallery_view.rules(
                {"parameters": dict(cfg, all_quote_listings_v1=True, listing_days_v1=30)}
            )
        shown = " ".join(call.args[0] for call in output.call_args_list)
        assert text in shown
        assert "3–9%" not in shown and "Шаг BUY меняется по числу пар" not in shown


@pytest.mark.parametrize("wave", list(study.TOP_WAVES))
def test_gallery_top_rules_distinguish_all_curves(tmp_path: Path, wave: int) -> None:
    meta = study.metadata(wave, "a" * 64, _sidecar())
    with patch("scripts.price_anomalies.load", return_value={"events": []}):
        configs = study.packet(_base(), tmp_path, "12-ohlc-listing", meta)["configurations"]
    for cfg in configs:
        with (
            patch.object(st, "expander"),
            patch.object(st, "write") as output,
            patch.object(st, "json"),
            patch.object(st, "caption"),
        ):
            results_gallery_view.rules(
                {"parameters": dict(cfg, all_quote_listings_v1=True, listing_days_v1=30)}
            )
        shown = " ".join(call.args[0] for call in output.call_args_list)
        code = cfg["id"].split("-")[1]
        formula = {
            "T01": "ln(Q / Qmin)",
            "T02": "47 × x.",
            "T07": "3 + 47 × x^3.",
            "T08": "max(4, 3 + 47 × x^3).",
            "T09": "4 + 46 × x^3.",
            "T10": "4 + 46 × x^4.",
            "T11": "4 + 23 × x^3 × (1 + x).",
            "T12": "1 / ((1 − x) / 4 + x / 50).",
        }.get(code, f"47 × x^{int(code[1:]) - 1}.")
        assert formula in shown and "Шаг SELL 3–9%" in shown
        floor = 4 if int(code[1:]) >= 8 else 3
        assert f"Шаг BUY {floor}–50%" in shown and "Базовый TP монеты 8%" not in shown
        assert "при Q = 1" in shown and "Шаг SELL рассчитываем отдельно" in shown
        assert "при создании и подтягивании пустой сетки" in shown
        assert "до отбора топа" not in shown and "сохраняем до конца цикла пары" not in shown


@pytest.mark.parametrize("split", [False, True])
def test_queue_requires_publication_and_analysis_before_advancing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, split: bool
) -> None:
    queue = tmp_path / "q"
    monkeypatch.setattr(study, "counts", _sidecar)
    binary = tmp_path / "grid_backtest"
    with patch.object(mr_inputs, "snapshot_study") as snapshot:
        study.plan(queue, binary, split=split)
        snapshot.assert_called_once_with(queue, binary)
    schedule = run.read_json(queue / "listing-queue.json")
    assert schedule["periods"] == list(PERIODS)
    assert [len(cases) for cases in schedule["waves"]] == ([12] * 3 if split else [11, 11, 10])
    (queue / "pinned.sha256").write_text("manifest")
    history = []

    def prepare(root: Path, binary: Path, meta: Row, cache: Path) -> None:
        assert binary == queue / "grid_backtest"
        assert meta["wave"] == (4 if split else 0) + int(root.name[-1])
        root.mkdir()
        write(root / "adaptive.json", meta)
        (root / "pinned.sha256").write_text("child")
        folders = {p: "x" for p in PERIODS}
        size = len(PERIODS) * len(study.settings(meta["wave"]))
        write(
            root / "status.json",
            dict(
                status="COMPLETE",
                completed=size,
                total=size,
                packet_hashes=folders,
                study_sha256="s",
                results_sha256="r",
            ),
        )
        write(
            root / "minutes-verified.json",
            dict(cases=size, packets=4, results_sha256="r", study_sha256="s"),
        )
        write(root / "assets-verified.json", dict(source="r", packets=folders))
        write(root / "handoff.json", {})
        (root / "publication").mkdir()
        write(
            root / "publication/status.json",
            dict(status="FAILED" if root.name == "q-w1" else "PUBLISHED"),
        )

    def launch(cmd: list[Any], **kwargs: object) -> None:
        if len(cmd) == 1:
            history.append(cmd[0].parent.name)
            return
        assert cmd[3:5] == ["scripts.mr_listing_analysis", "--out"]
        n = len(cmd) - 6
        assert cmd[6:] == [tmp_path / f"q-w{i}" for i in range(1, n + 1)]
        history.append(f"analysis-{n}")
        cmd[5].mkdir(exist_ok=True)
        for ext in ("json", "md"):
            (cmd[5] / f"wave-{n}.{ext}").touch()

    monkeypatch.setattr(mr_density, "prepare_wave", prepare)
    monkeypatch.setattr(subprocess, "run", launch)
    space = SimpleNamespace(free=study.SPLIT_HEADROOM)
    monkeypatch.setattr("shutil.disk_usage", lambda _: space)
    if split:
        space.free -= 1
        with pytest.raises(ValueError, match="needs 58 GiB"):
            study.execute(queue)
        assert not history and not (tmp_path / "q-w1").exists()
        space.free += 1
    with pytest.raises(ValueError, match="incomplete listing"):
        study.execute(queue)
    assert history == ["q-w1"] and not (tmp_path / "q-w2").exists()
    write(tmp_path / "q-w1/publication/status.json", dict(status="PUBLISHED"))
    study.execute(queue)
    if split:
        assert history[1:] == ["q-w1", "q-w2", "q-w3"]
    else:
        assert history[1:] == ["q-w1", "analysis-1", "q-w2", "analysis-2", "q-w3", "analysis-3"]
    total = 144 if split else 128
    assert run.read_json(queue / "progress.json") == dict(
        status="COMPLETE", completed=total, total=total
    )
