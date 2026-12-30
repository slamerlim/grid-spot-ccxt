from __future__ import annotations

import copy
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live import config as config_module
from grid.live.config import (
    ConfigurationError,
    PairPolicy,
    Rules,
    decimal96,
    full_grid,
    load_configuration,
    money,
    number,
    ranking_cost,
    take_profit,
    validate_configuration,
)

ROOT = Path(__file__).resolve().parents[2]


def configuration() -> dict[str, Any]:
    return load_configuration(ROOT / "research/native_paper.example.json")


def test_selected_configuration_identity_and_supported_variants() -> None:
    config = configuration()
    assert validate_configuration(config) == config
    assert config["profile"]["configuration"]["id"] == "full-P12"
    assert "profile_path" not in config
    config["schema"] = "grid-python-runtime-v1"
    row = config["profile"]["configuration"]
    row.update(step_pct=".5", tp_pct="15", grid_depth_pct="30", global_tp_pct=None)
    row["portfolio_selection_v1"] = {"score": "sigma", "weight": "fixed", "top_k": 92}
    config["profile"]["strategy_plan_options"]["selection_review_minutes"] = 120
    assert validate_configuration(config) == config


@pytest.mark.parametrize(
    "path,value",
    [
        (("unexpected_risk",), "1"),
        (("max_quote_per_symbol",), 100),
        (("max_spread",), "-1"),
        (("rules_age_ms",), 0),
        (("max_pending_commands",), True),
        (("live_enabled",), 0),
        (("python_core_sha256",), "oops"),
        (("profile", "configuration", "step_pct"), "5.1"),
        (("profile", "configuration", "step_pct"), "5/1"),
        (("profile", "configuration", "grid_depth_pct"), "32"),
        (("profile", "configuration", "global_tp_pct"), "1"),
        (("profile", "configuration", "record_portfolio_phases_v1"), 1),
        (("profile", "configuration", "unknown_strategy_flag"), True),
        (("profile", "configuration", "portfolio_selection_v1", "top_k"), 201),
        (("profile", "configuration", "portfolio_selection_v1", "one_per_venue"), False),
        (("profile", "configuration", "portfolio_selection_v1", "weight"), "topology"),
        (("profile", "strategy_plan_options", "observed_bars_v1"), 1),
        (("profile", "strategy_plan_options", "selection_review_minutes"), 45),
        (("profile", "strategy_plan_options", "new_risk_setting"), "1"),
        (("paper_buy_fee", "rate"), "1"),
        (("paper_sell_fee", "max_settlements"), 0),
        (("paper_sell_fee", "currency"), "TOKEN"),
    ],
)
def test_reject_unimplemented_or_invalid_controls(path: tuple[str, ...], value: Any) -> None:
    config = configuration()
    target = config
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ConfigurationError):
        validate_configuration(config)


def test_funding_has_one_account_per_venue_and_does_not_change_input() -> None:
    config = configuration()
    original = copy.deepcopy(config)
    result = validate_configuration(config)
    result["venues"][0]["allocated_usdt"] = "123"
    assert config == original
    config["venues"].append(dict(config["venues"][0], account="different-account"))
    with pytest.raises(ConfigurationError, match="distinct allocated account"):
        validate_configuration(config)


def test_runtime_identity_and_fee_currency_limits_are_utf8_bytes() -> None:
    config = configuration()
    config["venues"][0]["account"] = "é" * 128
    config["paper_buy_fee"].update(currency="é" * 64, quote_per_token="1")
    assert validate_configuration(config) == config
    config["venues"][0]["account"] += "a"
    with pytest.raises(ConfigurationError, match="runtime identity"):
        validate_configuration(config)
    config["venues"][0]["account"] = "valid"
    config["paper_buy_fee"]["currency"] += "a"
    with pytest.raises(ConfigurationError, match="fee forecast"):
        validate_configuration(config)
    config["venues"][0]["account"] = "\ud800"
    with pytest.raises(ConfigurationError, match="UTF-8"):
        validate_configuration(config)


def test_number_cache_is_bounded_and_does_not_admit_invalid_values() -> None:
    config_module._parsed_number.cache_clear()
    for value in range(8200):
        assert number(f"{value}/3") == Fraction(value, 3)
    assert config_module._parsed_number.cache_info().currsize == 8192
    assert number("1/3") == Fraction(1, 3)  # Reparse a value evicted from the cache.
    before = config_module._parsed_number.cache_info()
    assert number("0." + "0" * 126 + "1") == Fraction(1, 10**127)
    with pytest.raises(ConfigurationError):
        number("0" * 128 + "x")
    assert config_module._parsed_number.cache_info() == before
    for _ in range(2):
        for invalid in (True, 1.0, "1/0", "0" * 8193):
            with pytest.raises(ConfigurationError):
                number(invalid)


@pytest.mark.parametrize("value", [1.1, True, "NaN", "inf", "1/0", "1_000", "1e999999"])
def test_exact_number_rejects_float_and_unbounded_or_nonfinite(value: Any) -> None:
    with pytest.raises(ConfigurationError):
        number(value)


@pytest.mark.parametrize(
    "text",
    [
        "0",
        "-.125",
        "0.000000000000000001",
        "1/3",
        "-9/7",
        "123456789012345678901234567890",
        "1e-96",
    ],
)
def test_money_round_trip(text: str) -> None:
    assert number(money(number(text))) == number(text)


def test_decimal96_half_even_matches_cpp_planner_boundaries() -> None:
    assert decimal96(Fraction(1) + Fraction(5, 10**96)) == 1
    assert decimal96(Fraction(1) + Fraction(15, 10**96)) == 1 + Fraction(2, 10**95)
    assert decimal96(-Fraction(1) - Fraction(5, 10**96)) == -1
    assert decimal96(Fraction(38, 103)) * Fraction(103, 100) > Fraction(38, 100)
    with pytest.raises(ConfigurationError, match="exponent"):
        decimal96(Fraction(10**1000))


def rules(**changes: Any) -> Rules:
    return Rules(
        {
            "price_mode": "tick",
            "price_tick": ".01",
            "amount_tick": "1",
            "min_amount": "1",
            "min_cost": "85",
            **changes,
        }
    )


def test_p12_full_grid_minimums_and_ranking_cost() -> None:
    policy = PairPolicy(configuration()["profile"]["configuration"])
    market = rules()
    grid = full_grid(policy, market, Fraction(100), True, Fraction(100))
    assert len(grid) == 18
    assert [(g.level, money(g.price), money(g.amount)) for g in grid[:5]] == [
        (0, "100", "1"),
        (1, "95", "1"),
        (2, "90.25", "1"),
        (3, "85.73", "1"),
        (4, "81.45", "2"),
    ]
    assert all(market.fits(g.price, g.amount) for g in grid)
    assert all(not market.fits(g.price, g.amount - market.amount_tick) for g in grid)
    assert ranking_cost(policy, market, Fraction(100)) == (
        sum(g.price * g.amount for g in grid) * Fraction(501, 500)
    )
    assert take_profit(market, Fraction(100), policy.tp_factor) == 108


def test_fixed_tick_ranking_cost_straddles_exact_first_buy_boundary() -> None:
    policy = PairPolicy({"step_pct": "5", "tp_pct": "8", "mr_v1": {"lower_entry": True}})
    market = rules(price_tick=".05", amount_tick=".01", min_amount=".01", min_cost=".02")
    anchor = Fraction(1, 19)
    delta = Fraction(1, 190000)
    assert [
        ranking_cost(policy, market, anchor + adjustment) for adjustment in (-delta, 0, delta)
    ] == [Fraction(0), Fraction(501, 25000), Fraction(501, 25000)]


def test_crossed_levels_and_maxima_do_not_change_funding_sizing() -> None:
    policy = PairPolicy({"step_pct": "5", "tp_pct": "8"})
    grid = full_grid(policy, rules(max_amount="2"), Fraction(100), False, Fraction(80))
    assert all(g.price < 80 and g.amount <= 2 for g in grid)
    assert grid[0].level == 5


def test_significant_precision_handles_decimal_boundary_and_minimum_increment() -> None:
    market = Rules(
        {
            "price_mode": "significant",
            "price_digits": 3,
            "max_price_decimals": 5,
            "amount_tick": ".01",
            "min_amount": ".015",
            "min_cost": "1",
        }
    )
    assert market.round(number("999.999")) == 999
    assert market.round(number("999.999"), up=True) == 1000
    assert market.round(number(".000019999")) == number(".00001")
    assert market.round(number(".000019999"), up=True) == number(".00002")
    assert market.minimum(Fraction(100)) == number(".02")


def test_duplicate_config_keys_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "configuration.json"
    path.write_text('{"schema":"one", "schema":"two"}')
    with pytest.raises(ConfigurationError, match="duplicate"):
        load_configuration(path)
