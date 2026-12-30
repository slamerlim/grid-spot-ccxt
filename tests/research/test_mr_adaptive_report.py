"""The XT sensitivity study must reuse exactly the selected settings and wallets."""

from itertools import product
from pathlib import Path

import pytest

from scripts import mr_adaptive_report as report
from scripts import research_sweep as run
from scripts.mr_adaptive import variants
from scripts.mr_isolation_report import PERIODS, Cases


def profiles() -> dict[str, dict]:
    return {
        p: dict(
            id=p + "-mrr-step3",
            step_pct="3.0",
            tp_pct="8.0",
            global_tp_pct="3",
            exchange_tp_pct="5.0",
            portfolio_selection_v1=dict(
                one_per_venue=True, score="protected", top_k=220, weight="fixed"
            ),
            mr_v1=dict(
                lower_entry=True,
                trail_minutes=5,
                confirm_minutes=15,
                carry_gaps=True,
                wick_minimum=True,
            ),
        )
        for p in ("P12", "Q10")
    }


def test_three_reports_and_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = tmp_path / "demo"
    data: dict[str, Cases] = {}
    monkeypatch.setattr(report, "load", lambda root, stage: data[stage])
    run.write_json(tmp_path / "receipt.json", dict(sha256="digest", counts=[]))
    chosen: list[str] = []
    for stage in ("a", "b", "xt"):
        root = tmp_path / ("demo-" + stage)
        data[stage] = {}
        run.write_json(
            root / "adaptive.json",
            dict(
                queue=str(queue),
                stage=stage,
                leaders=chosen,
                wick_features_v1=dict(path=str(tmp_path / "flags.bin"), sha256="digest"),
            ),
        )
        for profile, period in product(profiles().values(), PERIODS):
            for i, variant in enumerate(variants(profile, stage, chosen)):
                cid = variant["id"]
                growth = 9 if i == 1 and period == "24-olhc" else 10 + i
                data[stage][cid, period] = dict(
                    growth=str(growth),
                    dd=str(i),
                    hold="1",
                    worst_30d="-1",
                    days_below=2,
                    coverage=i != 2,
                    funding={"gate": "100"},
                    spent_peak="50",
                    monthly_changes_pct=[str(growth)] * int(period[:2]),
                    venues={
                        "gate": dict(
                            buy_count=4, sell_count=2, active_months=12, available_months=12
                        )
                    },
                    grid_uplifts_v1=dict(raised=5, first_buy_within_5m=2),
                    cycle_step_counts={"4": 10},
                    cycle_level_counts={"4": 150},
                    funding_refusals={"gate": 5},
                    peak_planned_ladders="80",
                    wick_share_local_pct=None,
                    realized_pnl="-5",
                    realized_profit="9",
                    global_tp=2,
                    venue_tp=3,
                )
        run.write_json(root / "results.json", [])
        report.main(root)
        doc = run.read_json(root / "adaptive-report.json")
        assert len(doc["cases"]) == (10 if stage == "xt" else 20)
        assert doc["ranking"][0]["target"]
        assert "4 → 10 / 150" in (root / "adaptive-report.md").read_text()
        if stage == "b":
            chosen = report.leaders(tmp_path / "demo-a", root)
            assert (
                len(set(chosen)) == 10 and chosen[0] == "P12-mra-03" and chosen[5] == "Q10-mra-03"
            )
            assert not any(x.endswith("repeat") for x in chosen)
            assert (
                doc["cases"]["P12-mrb-medium-rank-either"]["12-olhc"]["comparison"]["control"]
                == "P12-mrb-medium-either"
            )
        if stage == "xt":
            assert doc["forward"] == []
            assert all(
                r["comparison"]["control"] == cid[:-3]
                for cid, d in doc["cases"].items()
                for r in d.values()
            )


def test_wick_diagnostics_use_observation_weight() -> None:
    rows = report.diagnostics(
        [
            dict(
                last_365d=True,
                flags=f,
                paths_0_1_2plus=1,
                min_cost_band=2,
                bars=n,
                low_return=1,
                high_return=0,
            )
            for f, n in [(1, 1000), (3, 9000)]
        ]
    )
    low = [r for r in rows if r["direction"] == "low_return" and r["group"] == "flags"]
    assert len(low) == 1 and low[0]["value"] == 1 and low[0]["per_10k"] == "2"


def test_monthly_selection_does_not_use_future() -> None:
    cases = {
        (profile + suffix, p): dict(monthly_changes_pct=[str(i)] * 6 + [str(2 - i)] * 18)
        for profile, (suffix, i), p in product(profiles(), [("-1", 1), ("-2", 2)], PERIODS)
    }
    first = report.forward(cases)[0]
    assert (first["selected"], first["training"], first["next_six"]) == ("P12-2", "2", "0")
