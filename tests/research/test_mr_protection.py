"""Selection must use paired paths and must not replay already verified D scenarios."""

from collections import Counter
from pathlib import Path

import pytest

from scripts import mr_defense
from scripts import mr_protection as design
from scripts import mr_protection_report as report
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.leader_execution_audit import check_execution_settings
from scripts.mr_study import Row
from scripts.mr_wicks import _classify, _Fill
from scripts.portfolio_funding_tapes import UNIT
from scripts.research_sweep_binary import engine_results

from .test_leader_prepost import _job
from .test_mr_defense import template
from .test_research_sweep_gap_policy import START
from .test_research_sweep_gap_policy import engine as engine
from .test_sweep_mr_confirmation import _case


def test_each_arm_changes_one_setting() -> None:
    control = template()
    old = mr_defense.variants(control)
    new = design.variants(control)
    assert len({c["id"] for c in new}) == 10
    for cfg, (number, key, value) in zip(new, design.DESIGN, strict=True):
        ref = old[number - 1]
        field = "mr_v1" if key == "wick_days" else "portfolio_selection_v1"
        assert cfg[field][key] == value != ref[field].get(key)
        assert cfg == ref | {"id": cfg["id"], field: ref[field] | {key: value}}


def score(x: int) -> Row:
    return dict(
        eligible=True,
        buy=x,
        sell=x,
        reversals=x,
        hold=x,
        p95=x,
        old=x,
        sigma=x,
        negative=x,
        tail=x,
        dd=x,
        paths={p: dict(pnl=20 - x, dd=x, old_usdt=x, missed={}) for p in PERIODS},
    )


def test_automatic_selection_reuses_previous_checks() -> None:
    cfg = template()
    old = mr_defense.variants(cfg)
    new = [c["id"] for c in design.variants(cfg)]
    prev = [old[i]["id"] for i in (0, 6)]
    required = [old[i]["id"] for i in (1, 5, 7)]
    meta: Row = dict(stage="protection", previous_stress=prev, buy_controls=required)
    scores = {cid: score(i) for i, cid in enumerate(new + prev + required)}
    scores[new[0]]["eligible"] = False
    first = report.choose(meta, scores, new)
    assert first["next"] == [[cid, "buy"] for cid in required + new[1:4]]
    meta.update(stage="protection_buy", arms=first["next"])
    arms = design.groups(cfg, meta)["stress"]
    assert len(arms) == 6
    for cid in prev + required + new[1:4]:
        scores[cid + "-buy-oc"] = score(100)
    scores[prev[0] + "-buy-oc"] = score(11)
    scores[prev[1] + "-buy-oc"]["eligible"] = False
    scores[new[1] + "-buy-oc"] = score(3)
    second = report.choose(meta, scores, [c["id"] for c in arms])
    assert second["next"] == [[prev[0], "both"], [new[1], "sell"], [new[1], "both"]]
    meta.update(stage="protection_final", arms=second["next"])
    assert len(design.groups(cfg, meta)["stress"]) == 3
    meta["arms"].append([prev[0], "sell"])
    with pytest.raises(ValueError, match="duplicate"):
        design.groups(cfg, meta)


def test_empty_screen_and_paired_damage() -> None:
    a, b = score(1), score(1)
    b["eligible"] = False
    b["paths"]["12-ohlc"]["pnl"] -= 3
    b["paths"]["24-olhc"]["pnl"] += 4
    assert report.changes(a, b)["pnl_drop"] == 3
    outcome = report.choose(
        dict(stage="protection_buy", arms=[["one", "buy"]], previous_stress=[]),
        {"one": a, "one-buy-oc": b},
        ["one-buy-oc"],
    )
    assert not outcome["next"] and not outcome["eligible"]


@pytest.mark.parametrize(("low", "close", "count"), [(96, 97, 1), (97, 100, 0), (95, 96, 0)])
def test_return_threshold(tmp_path: Path, low: int, close: int, count: int) -> None:
    bar = _job(tmp_path, [(100, 101, low, close)])["sources"][0]
    f = _Fill({}, "cid", START, START + 2000, 2, "grid", close * UNIT, low * UNIT, UNIT, 0)
    hits: Counter[str] = Counter()
    _classify(bar, [f], Path(bar["path"]).stat().st_ctime_ns, bar["id"], {}, Counter(), hits)
    assert hits["cid"] == count


def test_mixed_packets_and_oc(engine: Path, tmp_path: Path) -> None:
    job = _case(tmp_path, sigma=7, wick=30)
    cfg = job["configurations"][0]
    cfg["id"] = mr_defense.CONTROLS[0]
    cfg["portfolio_selection_v1"].pop("first_buy_confirm_reviews")
    base = design.groups(cfg, dict(stage="protection"))
    new = design.variants(cfg)
    arms = [[c["id"], side] for c in [new[3], new[8]] for side in ("sell", "both")]
    final = design.groups(cfg, dict(stage="protection_final", arms=arms, previous_stress=[]))
    for name, packet in (base | final).items():
        target = tmp_path / name
        plan = dict(job, configurations=packet, threads=3, output_dir=str(target / "engine"))
        receipt = run.engine_run(engine, plan, target)["summary"]
        for c, row in zip(packet, engine_results(target / "engine", receipt), strict=True):
            check_execution_settings(c, row, plan, freshness="last_known_capped")
