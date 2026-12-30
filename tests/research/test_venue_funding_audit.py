"""A local deficit must fail even if other venues have surplus cash."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from scripts import delist_gallery, funding_audit, market_rules_audit
from scripts import publish_stability_gallery as publisher
from scripts import research_sweep as run
from scripts import results_gallery_view as view
from scripts.results_accounting import METRICS
from scripts.results_gallery import counterpart
from scripts.results_viewer_jobs import _raw_frames
from scripts.tp_adaptive_panel import VENUES
from tests.research.test_delist_report import _panel
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_research_sweep_gap_policy import source
from tests.research.test_sweep_venue_funding import wallet_plan

Row = dict[str, Any]
FUNDING = dict.fromkeys(VENUES, "100")


def day(v: str, low: str, close: str = "0", reserve: str = "0") -> Row:
    bars = [["0"] * 4 for _ in METRICS]
    bars[METRICS.index("quote_free")] = ["0", "0", low, close]
    bars[METRICS.index("quote_used")] = ["0", "100", "0", reserve]
    return dict(scope_index=VENUES.index(v) + 1, ohlc=bars, day_ms=0)


def frame() -> Row:
    return dict(
        balances=dict(
            venues=[dict(venue=v, capital="100") for v in VENUES], total=dict(capital="700")
        ),
        venue_funding_v1={
            v: dict(initial="100", refusals=int(v == "gate"), minimum_free="100") for v in VENUES
        },
    )


def test_required_and_initial_cash_separated_with_noncoincident_extrema() -> None:
    ledger = funding_audit.FundingCheck(FUNDING)
    for v in VENUES:
        ledger.observe_day(day(v, "0"))
    ledger.observe_day(day("gate", "-99.99", "-90", "50"))
    ledger.observe_day(day("gate", "-20"))
    observation = frame()
    observation["venue_funding_v1"]["gate"]["minimum_free"] = "1/200"
    row = ledger.finish(observation, dict(rp="84", months=12))
    assert row["initial_capital"] == "700"
    assert F(row["required_capital"]) == F("99.995")
    assert row["min_quote_free"]["gate"] == "1/100"
    assert row["min_quote_free_after_reserve"]["gate"] == "1/200"
    assert row["monthly_rp_on_capital_pct"] == 1.0
    assert row["total_refusals"] == 1


def test_daily_audit_reads_native_seven_wallet_reservations(tmp_path: Path, engine: Path) -> None:
    markets = [source(tmp_path / "data", v, v.upper(), [100, 95, 82, 87, 110, 92]) for v in VENUES]
    budgets = dict(dict.fromkeys(VENUES, "1000"), gate="1")
    plan = wallet_plan(tmp_path, markets, budgets)
    folder = tmp_path / "full"
    (case,) = run.engine_run(engine, plan, folder)["summary"]["configurations"]
    ledger = funding_audit.FundingCheck(budgets)
    for event in _raw_frames(folder / "engine/series.bin"):
        if event["kind"] == "balance_day_v1":
            ledger.observe_day(event)
    row = ledger.finish(case, dict(rp=case["balances"]["total"]["rp_total"], months=12))
    assert row["initial_capital"] == "6001"
    assert row["total_refusals"] == row["funding_refusals"]["gate"] == 1
    assert row["required_by_venue"]["gate"] == "0"
    for v in set(VENUES) - {"gate"}:
        assert F(row["required_by_venue"][v]) == F("344.5878")
        assert F(row["min_quote_free_after_reserve"][v]) < F(row["min_quote_free"][v])


def test_seven_measured_venues_reproduce_unlimited_trades(tmp_path: Path, engine: Path) -> None:
    markets = [source(tmp_path / "data", v, v.upper(), [100, 95, 82, 87, 110, 92]) for v in VENUES]
    plan = wallet_plan(tmp_path, markets, {})
    cfg = plan["configurations"][0]
    del cfg["venue_funding_v1"]
    cfg["measure_venue_funding_v1"] = True
    (measured,) = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"]
    amounts = {b["venue"]: F(b["capital"]) for b in measured["balances"]["venues"]}
    assert amounts == dict.fromkeys(VENUES, F("344.5878"))
    assert F(measured["balances"]["total"]["capital"]) == sum(amounts.values())
    del cfg["measure_venue_funding_v1"]
    cfg["venue_funding_v1"] = dict.fromkeys(VENUES, "344.5878")
    plan["output_dir"] = str(tmp_path / "funded/engine")
    (funded,) = run.engine_run(engine, plan, tmp_path / "funded")["summary"]["configurations"]
    assert all(m["refusals"] == 0 for m in funded["venue_funding_v1"].values())
    assert measured["trade_hash"] == funded["trade_hash"]
    assert measured["balances"] == funded["balances"]


@pytest.mark.parametrize(
    "event", [day("gate", "-100.000001"), day("htx", "-99.99", "-99.99", "10")]
)
def test_local_deficit_or_fee_shortfall_rejected(event: Row) -> None:
    with pytest.raises(ValueError, match="insufficient venue cash"):
        funding_audit.FundingCheck(FUNDING).observe_day(event)


@pytest.mark.parametrize(
    ("field", "value"),
    [("initial", "99"), ("minimum_free", "-1"), ("minimum_free", "99"), ("refusals", -1)],
)
def test_inconsistent_wallet_report_rejected(field: str, value: Any) -> None:
    ledger = funding_audit.FundingCheck(FUNDING)
    for v in VENUES:
        ledger.observe_day(day(v, "-2" if v == "gate" else "0"))
    observation = frame()
    observation["venue_funding_v1"]["gate"][field] = value
    with pytest.raises(ValueError, match="inconsistent funded balance"):
        ledger.finish(observation, dict(rp="84", months=12))


def test_only_matching_calendar_and_funding_are_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = dict(funding=FUNDING, mode="block_all", market_rules={"policy": "B1"})
    monkeypatch.setattr(market_rules_audit, "verify", lambda _: [row])
    assert funding_audit.verify(tmp_path) == [row]
    for key, val in (("mode", "block_entries"), ("market_rules", dict(policy="B2"))):
        old = row[key]
        row[key] = val
        with pytest.raises(ValueError, match="fully funded"):
            funding_audit.verify(tmp_path)
        row[key] = old
    del row["funding"]
    with pytest.raises(ValueError, match="fully funded"):
        funding_audit.verify(tmp_path)


def test_funded_publication_keeps_policies_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import run_venue_funding

    run.write_json(tmp_path / "status.json", {"status": "COMPLETE"})
    run.write_json(tmp_path / "study.json", {"schema": funding_audit.SCHEMA})
    rows = []
    for policy in ("Поровну", "По спросу"):
        for r in _panel("P12"):
            if r["mode"] != "block_all":
                continue
            name = f"{r['period']}-{policy}"
            run.write_json(tmp_path / "runs" / name / "verified.json", {})
            rows.append(
                dict(
                    r,
                    config_id="full-P12",
                    packet=name,
                    policy="B1",
                    funding_policy=policy,
                    initial_capital="700",
                    funding=FUNDING,
                    monthly_rp_pct=10,
                    monthly_rp_on_capital_pct=1000 / 700,
                )
            )
    run.write_json(tmp_path / "results.json", rows)
    packets = dict.fromkeys(r["packet"] for r in rows)
    monkeypatch.setattr(run_venue_funding, "publication_packets", lambda _: packets)
    *_, study, cases = publisher._read(tmp_path)
    assert len(cases) == 8
    for case in cases.values():
        key = counterpart(
            dict(
                study=study["gallery_title"],
                cid=case["id"],
                scenario=case["scenario"],
                price_order=case["order"],
            )
        )
        assert key and cases[key]["funding_policy"] == case["funding_policy"]
        assert cases[key]["order"] != case["order"]
        assert cases[key]["months"] == case["months"]
    rows[0]["monthly_rp_on_capital_pct"] = 10
    run.write_json(tmp_path / "results.json", rows)
    with pytest.raises(ValueError, match="invalid funded result"):
        delist_gallery.read(tmp_path)


@pytest.mark.parametrize("units", ["pct", "usdt"])
@pytest.mark.parametrize(
    "scope,balance,rates",
    [
        ("total", "700 USDT", ["1,000%", "2,000%"]),
        ("gate", "100 USDT", ["7,000%", "14,000%"]),
    ],
)
def test_funded_card_uses_opening_capital_for_every_month(
    scope: str, balance: str, rates: list[str], units: str
) -> None:
    params = dict(
        venue_funding_v1=FUNDING,
        funding_policy="По спросу",
        funding_months=24,
        initial_capital="700",
    )
    totals = {
        "ohlc": dict(rp="168", monthly_rp_pct="70", monthly_rp_usdt="7"),
        "olhc": dict(rp="336", monthly_rp_pct="140", monthly_rp_usdt="14"),
    }
    with patch.object(view, "st") as ui:
        view.order_summary(totals, units, scope, funding=params)
        heading = ui.markdown.call_args_list[0].args[0]
        assert balance in heading and "По спросу" in heading and "24 мес." in heading
        table = ui.dataframe.call_args.args[0]
        assert table["Сравнение"][0] == "Среднемесячный реализованный PnL / начальный капитал"
        assert table["Сравнение"][4] == "Общий PnL"
        assert [table[order][0] for order in view.ORDERS.values()] == rates
        assert table[view.ORDERS["ohlc"]][1] == ("70,000%" if units == "pct" else "7 USDT")
        view.order_summary(totals, units, scope)
        assert ui.dataframe.call_args.args[0]["Сравнение"][0] == (
            "Среднемесячный реализованный PnL / пик spent"
            if units == "pct"
            else "Среднемесячный реализованный PnL"
        )


@pytest.mark.parametrize("policy", ["По спросу", "Поровну"])
def test_funding_description_matches_policy(policy: str) -> None:
    params = dict(venue_funding_v1=FUNDING, funding_policy=policy)
    with patch.object(view, "st") as ui:
        view.rules({"parameters": params})
        text = " ".join(call.args[0] for call in ui.write.call_args_list)
        assert ("30 дней" in text) == (policy == "По спросу")
        assert "между биржами не переводим" in text and "комиссии" in text
