"""Paired GRID validation with deterministic synthetic month panels."""

import json
from unittest.mock import Mock

import numpy as np
import pytest

from scripts import mr_listing_study as study
from scripts import mr_path_validation as v
from scripts.mr_listing_analysis import PERIODS
from scripts.results_accounting import DAY, METRICS


def test_months_signed_profit_distinct_from_rp() -> None:
    # January and February 1970. A Jan high must not carry into February.
    cat = Mock()
    gain = dict(source="s", trade_hash="t", days=[[30, "20"], [31, "10"]])
    days = []
    for day in range(59):
        row = {k: [0, 0, 0, 0] for k in METRICS}
        row["spent"][1] = 500 if day == 1 else 100
        row["rp"][3] = 15 if day < 31 else -10
        row["equity"][3] = 10 if day < 31 else -15
        days.append([day * DAY, list(row.values())])
    cat.rows.side_effect = [[gain], [dict(data=days)]]
    totals = dict(
        trade_hash="t",
        total_pnl="-15",
        realized_pnl="-10",
        realized_profit="30",
        spent_peak="500",
        months=2,
    )
    assert v._months(cat, dict(uid="id", source="s"), totals, [0, 59 * DAY]) == [
        [0.1, 0.15, 0.2, 500.0],
        [-0.25, -0.25, 0.1, 100.0],
    ]


def test_validation_never_uses_future_peak_or_equity_for_selection() -> None:
    panel = np.ones((2, 2, 24, 4))
    panel[0, :, :12, 2] = 2
    panel[1, :, :12, 0] = 2
    panel[..., 3] = 1000
    panel[0, :, 12:, 3] = 10000
    panel[0, :, 12:, 0] = 12
    x = v._validation(["a", "b"], panel)
    rp, eq = x["walk"][:2]
    assert (rp["config"], rp["train"], rp["rp_peak"]) == ("a", 20.0, 1.0)
    assert (eq["config"], eq["train"], eq["equity"]) == ("b", 2.0, 1.0)
    assert [w["train_months"] for w in x["walk"] if w["criterion"] == "rp_peak"] == [12, 15, 18, 21]
    assert len(x["dsr"]) == 16
    tied = v._validation(["a", "b"], np.ones_like(panel))
    assert tied["pbo"]["rp_peak"]["midhalf_pct"] == 50
    assert all(w["weight"] == 0.5 for w in tied["walk"])
    assert not tied["dsr"] or all(w["trials"] in (2, 8) for w in tied["dsr"])


def _arm(name: str, design: v.Row, score: float) -> list[v.Row]:
    common: v.Row = {k: 1 for k in v.OBJECTIVES}
    common.update(
        rp_peak=score,
        passes=score >= 10,
        config=name,
        root="r",
        funding={},
        design=design,
        active=7,
        available=7,
        rp=2,
        dd_initial=7,
        effective_rp_markets=3,
        stuck_pct=0,
        peak_spent=1000,
        venues={"x": dict(buy_count=1, sell_count=1)},
    )
    return [
        dict(common, events=name + p, period=p, months=[[1, 1, score / 10, 1000]] * int(p[:2]))
        for p in PERIODS
    ]


def test_aliases_and_complete_trajectories_only() -> None:
    a = _arm("a", {}, 11)
    b = [dict(x, config="b") for x in a]
    cases, aliases, repeats = v._merge([*a, *b, dict(a[0], root="w", dd_initial=15)])
    assert aliases == {"a": ["b"]}
    assert len(repeats) == 1
    assert cases[0]["dd_initial"] == 15
    with pytest.raises(ValueError, match="missing scenario"):
        v._merge(a[:-1])
    with pytest.raises(ValueError, match="distinct economics"):
        v._merge([*a, *b[:-1], dict(b[-1], equity=2)])
    with pytest.raises(ValueError, match="reused ID"):
        v._merge([*a, dict(a[0], events="different")])


def test_matching_and_direct_controls_use_whole_policy() -> None:
    policies = {
        cid.split("-")[1]: dict(
            design, sell="inverse3-9" if "split_v1" in design else "fixed8", top=220
        )
        for wave in range(1, study.FAST_WAVE + 1)
        for cid, design in study.settings(wave).items()
    }
    names = list(policies)
    pairs = v._pairs(names, list(policies.values()))
    assert [(names[i], names[j]) for i, j in pairs["T03-T06 vs T02"]] == [
        (f"T{n:02d}", "T02") for n in range(3, 7)
    ]
    assert [(names[i], names[j]) for i, j in pairs["T02 vs T01"]] == [("T02", "T01")]
    assert {k for k in pairs if k.startswith("L02 vs")} == {
        f"L02 vs {n}" for n in ["L01", "L03", "L04", "L05", "L06", "L07", "V29"]
    }
    assert all(
        [(names[i], names[j]) for i, j in pairs[k]] == [("L02", k[-3:])]
        for k in pairs
        if k.startswith("L02 vs")
    )
    assert [(names[i], names[j]) for i, j in pairs["split + inverse vs fixed8"]] == [("V01", "W02")]
    assert len(pairs["venue_seats 30 vs 20"]) == 12
    arms = []
    for i, cid in enumerate(["C02", "V29", "W02", "L01", "L02"]):
        arms.extend(_arm("prefix-" + cid + "-suffix", policies[cid], 8 + i))
    report = v.analyze(dict(scenarios=arms, aliases={}))
    assert list(report["groups"]) == ["all", "inverse", "narrow", "power", "wide"]
    assert report["groups"]["all"]["passes"] == 3
    assert report["groups"]["power"]["n"] == 2
    assert report["robust"][0]["config"] == "prefix-L02-suffix"
    effect = report["contrasts"]["L02 vs L01"]
    assert effect["monthly"]["rp_peak"]["low"] > 0
    assert effect["quarterly"]["rp_peak"]["positive_blocks"] == 8
    assert "prefix-L02-suffix" in v._report(report)
    json.dumps(report, allow_nan=False)


def test_floor_effects_compare_against_rerun_not_archive() -> None:
    policies = study.settings(study.FLOOR_WAVE) | study.settings(study.DENSITY_WAVE)
    names = list(policies)
    pairs = v._pairs(names, list(policies.values()))
    assert pairs["T08-T11 vs T07"] == [(1, 0), (2, 0), (3, 0), (4, 0)]
    for i in range(1, 5):
        assert pairs[f"T{i + 7:02d} vs T07"] == [(i, 0)]
    assert pairs["T09 vs T08"] == [(2, 1)]
    assert pairs["T10 vs T09"] == [(3, 2)]
    assert pairs["T11 vs T09"] == [(4, 2)]
    assert pairs["T12 vs T11"] == [(5, 4)]
    assert pairs["T12 vs T08"] == [(5, 1)]
    assert pairs["T12 vs T07"] == [(5, 0)]
    assert all("T04" not in k for k in pairs)


def test_worst_path_not_best_single_year() -> None:
    a = _arm("a", {"ceiling": 3}, 21)
    b = _arm("b", {"ceiling": 3}, 10)
    a[1].update(rp_peak=9.9, passes=False)
    best, worse = v._robust([a, b])
    assert best["config"] == "b" and best["passes"]
    assert worse["rp_peak"] == 9.9 and not worse["passes"]
    assert v._effective([1, 1, 1, 1]) == 4
    assert v._effective([1, 0, 0, 0]) == 1
