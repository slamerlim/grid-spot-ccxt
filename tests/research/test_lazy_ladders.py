"""A scarce venue seat must not force sizing every lower-ranked BUY grid."""

from pathlib import Path

import pytest

from scripts import research_sweep as run
from scripts.research_sweep_matrix import _digest

from .test_research_sweep_gap_policy import START, source
from .test_research_sweep_gap_policy import engine as engine
from .test_sweep_portfolio_selection import HOUR, feature_file, observation, plan_for


@pytest.mark.parametrize("score", ["protected", "sigma"])
@pytest.mark.parametrize("weight", ["fixed", "raw", "sqrt"])
def test_lazy_seeded_ladders_match_full_scan(
    tmp_path: Path, engine: Path, score: str, weight: str
) -> None:
    # Gate beats BingX on cost for A. XT has no other symbol and cannot win
    # this seat. KuCoin has just one eligible asset, behind 256 distinct scores.
    ratings = [
        ("bingx", "A", 1.0),
        ("gate", "A", 1.0),
        ("gate", "B", 0.9),
        ("gate", "C", 0.9),
        ("gate", "D", 0.9),
        ("htx", "ZERO", 1.1),
        ("kucoin", "RARE", 0.01),
        ("xt", "A", 0.99),
        *(("gate", f"M{i:03}", 0.8 - i / 500) for i in range(256)),
    ]
    markets = []
    observations = {}
    events = []
    for venue, symbol, sigma in ratings:
        market = source(tmp_path / "in", venue, symbol, [100, 94, 100, 94], [0, 1, 60, 61])
        if symbol == "A" and venue == "gate":
            market["rules"].update(price_mode="significant", price_digits=4, max_price_decimals=6)
        if venue == "bingx" or symbol == "B":
            market["rules"]["min_amount"] = "2"
        markets.append(market)
        anchor = 0.001 if symbol == "ZERO" else 100
        observations[market["id"]] = [observation(sigma, anchor=anchor)] * 2
        event = dict(
            id=market["id"],
            sha256=market["sha256"],
            at_ms=START,
            rules=market["rules"],
            block_buy=False,
            cancel=False,
        )
        events.append(event)
        # C wins the cost and ID tie in hour one. At the same anchor the
        # new lot sizes in hour two put B first and C last. B has no prior
        # fill, so a cache keyed only by market, anchor and entry state fails.
        if symbol in {"B", "C"}:
            size = "0.1" if symbol == "B" else "3"
            events.append(
                dict(
                    event,
                    at_ms=START + HOUR,
                    rules=dict(event["rules"], min_amount=size, amount_tick="0.1"),
                )
            )
    features = feature_file(tmp_path / "features.bin", markets, observations)
    fast, plain = tmp_path / "fast", tmp_path / "plain"
    plan = plan_for(markets, fast, features, top_k=3, score=score, weight=weight)
    plan.update(
        schema="grid-research-sweep-plan-v2",
        wide_control_risk_v1=True,
        market_rules_v1=dict(policy="B1", events=events, sha256=_digest(events)),
        balance_statistics="daily",
        single_daily_v1=True,
        buy_age_tp_study_v1=True,
        grid_buy_policy_v2="skip",
        selection_profile=True,
        threads=2,
        block_bytes=256 * 1024,
        max_timestamp_groups=2,
    )
    first = plan["configurations"][0]
    first.update(
        step_pct="5",
        grid_depth_pct="60",
        prepost_full_grid_v1=True,
        record_portfolio_phases_v1=True,
    )
    plan["configurations"].append(
        dict(
            first,
            id="seats",
            portfolio_selection_v1=dict(first["portfolio_selection_v1"], one_per_venue=True),
        )
    )
    reference = dict(
        plan, output_dir=str(plain / "engine"), selection_optimizations=False, threads=1
    )
    expected = run.engine_run(engine, reference, plain)["summary"]
    actual = run.engine_run(engine, plan, fast)["summary"]
    assert actual["configurations"] == expected["configurations"]
    for name in ("series.bin", "trades.jsonl"):
        assert (fast / "engine" / name).read_bytes() == (plain / "engine" / name).read_bytes()
    assert [
        {m["source_id"] for m in row["portfolio_selection"]["end_selected"]}
        for row in actual["configurations"]
    ] == [
        {"gate:A/USDT", "gate:B/USDT", "gate:D/USDT"},
        {"gate:A/USDT", "gate:B/USDT", "kucoin:RARE/USDT"},
    ]
    profile = actual["selection_profile"]
    # Count all requests including cache hits. The scan must still consider
    # every asset, while only ties, winners and actual orders need ladders.
    width = 1 if weight == "fixed" else 10
    assert profile["ladder_cache_hits"] + profile["ladder_computations"] < 64 * width
