from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import pytest_socket
from streamlit.testing.v1 import AppTest

from scripts import results_accounting, results_shortlist, results_shortlist_strategy
from scripts.results_shortlist_strategy import strategy_rules

from .test_results_accounting_view import FixturePublication, result
from .test_results_shortlist_detail import study


def test_strategy_description_distinguishes_waiting_rules_and_effective_tp() -> None:
    parameters = {
        "step_pct": "10",
        "grid_depth_pct": "50",
        "tp_pct": "2.5",
        "stale_initial_position_tp_pct": "4",
        "stale_first_buy_age_days": 70,
        "stale_first_buy_depth_pct": "15.75",
        "stale_first_buy_only_first_entry_v1": True,
        "first_coin_tp_unlock_v1": True,
        "first_coin_tp_sample_age_at_entry": True,
        "first_coin_tp_unlock_age_days": 30,
        "slow_third_buy_cap_v1": True,
        "slow_third_buy_days": 6,
        "slow_third_buy_pause_days": 21,
        "exchange_tp_pct": "11.5",
        "global_tp_pct": "7.5",
        "mature_global_tp_v1": {"days": 180, "tp_pct": "7.375"},
    }
    text = " ".join(part for rule in strategy_rules(parameters) for part in rule)
    for phrase in ("15,75%", "2,5%", "4% выше", "на 21 сут.", "11,5%", "180 суток", "7,375%"):
        assert phrase in text
    assert "строго выше" in text
    del parameters["slow_third_buy_pause_days"]
    parameters.update(exchange_tp_pct="9.5", mature_global_tp_v1={"days": 0, "tp_pct": "7.375"})
    text = " ".join(part for rule in strategy_rules(parameters) for part in rule)
    assert "до закрытия позиции" in text and "на 21 сут." not in text
    assert "9,5%" in text and "7,375% с начала цикла" in text
    assert "базовый порог 7,5%" in text


def test_limit_exit_description_matches_the_selected_execution_model() -> None:
    parameters = {"exchange_tp_pct": "11.5", "global_tp_pct": "7.5"}
    legacy_exit = dict(strategy_rules(parameters))["TP биржи и портфеля"]
    limit_exit = dict(strategy_rules(parameters, limit_orders=True))["TP биржи и портфеля"]
    assert "закрываются по этим ценам" in legacy_exit
    assert "фиксированные LIMIT SELL" in limit_exit and "последующего пересечения" in limit_exit
    assert "закрываются по этим ценам" not in limit_exit


def test_strict_leader_description_distinguishes_stale_entry_and_executed_tp() -> None:
    parameters = {
        "step_pct": "9.5",
        "grid_depth_pct": "60",
        "tp_pct": "8.5",
        "first_buy_distance_half_v1": 30,
        "weekly_first_buy_v1": {"fall_bps": 800, "fall_half": 45, "ordinary_half": 45},
        "stale_first_buy_only_first_entry_v1": True,
        "stale_first_buy_age_days": 70,
        "stale_first_buy_depth_pct": 15,
        "stale_initial_position_tp_pct": "8.5",
        "position_tier_tp_v1": {"after_buys": 3, "tp_half": 12},
        "holding_tp_cap_v1": {"days": 42, "tp_half": 5},
        "first_coin_tp_unlock_v1": True,
        "first_coin_tp_sample_age_at_entry": True,
        "first_coin_tp_unlock_age_days": 30,
        "slow_third_buy_cap_v1": True,
        "slow_third_buy_days": 1,
        "slow_third_buy_pause_days": 9,
        "exchange_tp_pct": "11.5",
        "global_tp_pct": "15",
        "mature_global_tp_v1": {"days": 0, "tp_pct": "14.875"},
    }
    rules = dict(strategy_rules(parameters, limit_orders=True, strict_crossing=True))
    entry = rules["Сетка BUY"]
    assert all(part in entry for part in ("168", "22,5%", "15%", "9,5%", "60%"))
    assert "исходная геометрическая сетка" in entry and "строго ниже предыдущего BUY" in entry
    stale = rules["Первый вход после долгого ожидания"]
    assert all(part in stale for part in ("70 суток", "8,5%", "прежнем лимите BUY", "покупки №3"))
    assert "С покупки №3 обычный TP составляет 6%" in rules["Обычный TP монеты"]
    assert "42 суток" in rules["TP по возрасту позиции"]
    assert "2,5%" in rules["TP по возрасту позиции"]
    assert "30 суток" in rules["Докупки молодой пары"]
    assert "через 1 сут." in rules["Поздняя третья покупка"]
    assert "на 9 сут." in rules["Поздняя третья покупка"]
    assert "11,5%" in rules["TP биржи и портфеля"]
    assert "14,875% с начала цикла" in rules["TP биржи и портфеля"]


def test_legacy_accounting_shortlist_card_with_original_rule_formatter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)
    manifest = tmp_path / "publication.json"
    manifest.write_text("{}")
    shortlist = tmp_path / "shortlist.bin"
    shortlist.touch()
    pub = FixturePublication()
    profile = study()
    pub.ordinals["shortlist"] = {profile["id"]: 0}
    profile["bindings"] = {"olhc": {"trade_hash": "legacy-trades"}}
    pub.manifest["shortlist_sha256"] = "fixture-sha"
    monkeypatch.setenv("GRID_RESULTS_ACCOUNTING", str(manifest))
    monkeypatch.setenv("GRID_RESULTS_SHORTLIST", str(shortlist))
    monkeypatch.setattr(results_accounting, "open_publication", lambda path: pub)
    monkeypatch.setattr(results_accounting, "base_free_peak", lambda *args: (0, 0))
    monkeypatch.setattr(results_shortlist, "load", lambda path, digest: {"rows": [profile]})
    legacy_row = {k: v for k, v in result().items() if not k.startswith("profit_")}
    monkeypatch.setattr(pub, "row", lambda *args: dict(legacy_row, trade_hash="legacy-trades"))

    def original_formatter(parameters: dict[str, Any]) -> list[tuple[str, str]]:
        assert parameters == profile["parameters"]
        return [("Архивные правила", "Проверенное описание")]

    monkeypatch.setattr(results_shortlist_strategy, "strategy_rules", original_formatter)
    app = AppTest.from_file(
        Path(results_shortlist_strategy.__file__).with_name("results_viewer.py")
    )
    app.query_params.update(config=profile["id"], scope="total", period="overall")
    app.run(timeout=15)
    assert not app.exception
    assert not app.error, [block.value for block in app.error]
    assert any("Проверенное описание" in block.value for block in app.markdown)
    assert any("Спотовые балансы" in block.value for block in app.subheader)
    assert any("прибыльных закрытий RP не подтверждена" in block.value for block in app.caption)
