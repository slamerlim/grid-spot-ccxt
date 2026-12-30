"""Admission of the pinned C02 EQB paper configuration."""

import json
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live.config import ConfigurationError, PairPolicy, validate_configuration
from tests.live.test_supervision import VENUES


def configuration() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "research" / "python_mr_p12_c02_eqb.paper.json"
    cfg: dict[str, Any] = json.loads(path.read_bytes())
    return cfg


def test_c02_profile_exposes_only_its_exact_buy_policy_and_fixed_sell() -> None:
    cfg = validate_configuration(configuration())
    profile = cfg["profile"]
    row = profile["configuration"]
    assert row["id"] == "P12-C02-buy5-eqb-base-sell8"
    assert row["portfolio_selection_v1"] == {
        "one_per_venue": True,
        "score": "protected",
        "top_k": 220,
        "weight": "fixed",
    }
    assert row["exchange_tp_pct"] == "5.0" and row["global_tp_pct"] == "3"
    assert profile["strategy_plan_options"]["all_quote_listings_v1"] is True
    assert tuple(venue["id"] for venue in cfg["venues"]) == VENUES
    assert all(venue["allocated_usdt"] == "0" for venue in cfg["venues"])
    assert cfg["mode"] == "paper" and cfg["live_enabled"] is False
    policy = PairPolicy(row)
    assert policy.depth == 60 and policy.max_step_pct == 5
    assert {policy.with_step(step).tp_factor for step in (3, 4, 5)} == {Fraction(27, 25)}
    with pytest.raises(ConfigurationError, match="unsupported MR step"):
        policy.with_step(6)


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("study", "ceiling", 5.0),
        ("study", "source", "usdt"),
        ("study", "rating", "eqb"),
        ("study", "smooth", 1),
        ("options", "all_quote_listings_v1", False),
        ("options", "listing_days_v1", 90),
        ("options", "usdt_listings_v1", True),
        ("row", "tp_pct", "6"),
        ("row", "tp_freshness_v1", "last_known_capped"),
    ],
)
def test_c02_rejects_an_unimplemented_or_conflicting_policy(
    section: str, key: str, value: Any
) -> None:
    cfg = configuration()
    profile = cfg["profile"]
    row = profile["configuration"]
    sections = {
        "study": row["mr_v1"]["listing_study_v1"],
        "options": profile["strategy_plan_options"],
        "row": row,
    }
    sections[section][key] = value
    with pytest.raises(ConfigurationError):
        validate_configuration(cfg)
