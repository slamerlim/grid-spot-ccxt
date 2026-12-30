"""The ranked portfolio and venue cards use the selected study's archived monthly results."""

from __future__ import annotations

import json
from fractions import Fraction
from typing import Any

import pytest
import pytest_socket
from streamlit.testing.v1 import AppTest

from scripts import results_shortlist_detail as detail


def study() -> dict[str, Any]:
    sample = [
        dict(
            month="2026-01",
            net_usdt="1/3",
            return_pct="25/3",
            peak_spent_usdt="4",
            closing_spent_usdt="1/3",
            fees_usdt="1/22",
            realized_gross="11/40",
            complete_month=True,
            profit_factor=None,
            profit_factor_status="no_losses",
        ),
        dict(
            month="2026-02",
            net_usdt="0",
            return_pct=None,
            peak_spent_usdt="0",
            complete_month=True,
            profit_factor=None,
            profit_factor_status="no_closures",
        ),
        dict(
            month="2026-03",
            net_usdt="1",
            return_pct="50",
            peak_spent_usdt="2",
            complete_month=False,
            profit_factor="100",
        ),
    ]
    monthly = {
        scope: {order: sample if scope == "total" else sample[2:] for order in detail.ORDERS}
        for scope in ("total", "gate")
    }
    return {
        "rank": 1,
        "id": "exact-control",
        "parameters": {"tp_pct": "2.5", "min_order_usdt": "987654321", "min_cash": "987654321"},
        "study": "checked-run",
        "monthly": monthly,
        "overall": {
            scope: {
                order: {
                    "total_pnl": "4/3" if scope == "total" else "1",
                    "peak_spent": "4" if scope == "total" else "2",
                    "return_pct": "100/3" if scope == "total" else "50",
                    "max_drawdown": "1/3",
                    "fees": "1/22",
                }
                for order in detail.ORDERS
            }
            for scope in monthly
        },
    }


def test_detail_preserves_undefined_and_partial_periods_and_exact_values() -> None:
    row = study()
    total, _ = detail._totals(row, "total")
    assert total["returns_coverage_pct"] == 50
    assert total["max_drawdown_pct"] == Fraction(25, 3)
    assert total["fees_pct"] == Fraction(25, 22)
    assert detail._totals(row, "gate")[0]["max_drawdown_pct"] == Fraction(50, 3)
    assert total["mean_pct"] == total["median_pct"] == Fraction(25, 3)
    assert detail._totals(row, "gate")[0]["returns_coverage_pct"] is None
    for units, name, value in (
        ("usdt", "Общий PnL, USDT", Fraction(4, 3)),
        ("pct", "Общий PnL / пик spent, %", Fraction(100, 3)),
    ):
        compared = detail.comparative_summary(row, "total", units)
        assert compared["Порядок цен"].tolist() == list(detail.ORDERS.values())
        assert compared[name].tolist() == [float(value)] * 2
    months = detail._monthly(row, "total")
    assert months[0]["closing_spent_pct"] == Fraction(25, 3)
    assert months[0]["realized_gross_pct"] == Fraction(55, 8)
    assert months[2]["closing_spent_pct"] is None


def test_equity_uses_exact_net_changes_and_one_fixed_denominator() -> None:
    # A smaller monthly exposure may give a big monthly return. Only the net
    # change is added to the curve, even when a loss remains open or the month is partial.
    months = [
        {"month": "2025-12", "net_usdt": "25/3", "peak_spent_usdt": "20", "complete_month": False},
        {"month": "2026-01", "net_usdt": "-31/3", "peak_spent_usdt": "100", "complete_month": True},
        {"month": "2026-02", "net_usdt": "5", "peak_spent_usdt": "45", "complete_month": False},
    ]
    total = {"peak_spent": "100", "total_pnl": "3", "return_pct": "3"}
    assert detail.equity_points(months, total) == [
        ("Старт · 2025-12", 0),
        ("2025-12", Fraction(25, 3)),
        ("2026-01", -2),
        ("2026-02", 3),
    ]
    with pytest.raises(ValueError, match="Equity"):
        detail.equity_points(months, dict(total, total_pnl="4"))
    with pytest.raises(ValueError, match="Equity"):
        detail.equity_points(months, dict(total, return_pct="4"))
    assert detail.equity_points(
        [{"month": "2026-03", "net_usdt": "0"}],
        {"peak_spent": "0", "total_pnl": "0", "return_pct": None},
    ) == [("Старт · 2026-03", None), ("2026-03", None)]


def open_detail(row: dict[str, Any], scope: str, period: str) -> AppTest:
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)
    return AppTest.from_string(
        "from scripts.results_shortlist_detail import show_detail\n"
        f"show_detail({row!r}, control_id='exact-control', scope={scope!r}, period={period!r})"
    ).run()


def test_dual_role_card_for_portfolio_and_venue() -> None:
    row = study()
    app = open_detail(row, "total", "overall")
    assert not app.exception
    labels = [block.value for block in app.markdown]
    assert any("Лидер" in value for value in labels)
    assert any("Контроль" in value for value in labels)
    assert app.code[0].value == "exact-control"
    assert app.expander[0].label == "Стратегия и правила"
    assert any("Обычный TP монеты" in text and "2,5%" in text for text in labels)
    assert all("987654321" not in text for text in labels)
    for frame in app.dataframe:
        for label in frame.value.columns:
            assert not any(term in label.lower() for term in ("usdt", "profit factor", "pf"))
    assert not any("profit factor" in text.lower() or "pf" in text.lower() for text in labels)
    assert len(app.dataframe[1].value.index) == 6
    assert set(app.dataframe[1].value["Порядок цен"]) == set(detail.ORDERS.values())
    assert not app.selectbox
    charts = app.get("plotly_chart")
    assert len(charts) == 3
    equity = json.loads(charts[0].proto.spec)
    assert equity["layout"]["xaxis"]["categoryarray"] == [
        "Старт · 2026-01",
        "2026-01",
        "2026-02",
        "2026-03",
    ]
    assert equity["layout"]["yaxis"]["title"]["text"] == "Изменение Equity, %"
    assert equity["layout"]["dragmode"] == "zoom"
    series = [trace for trace in equity["data"] if "lines" in trace.get("mode", "")]
    assert [trace["name"] for trace in series] == list(detail.ORDERS.values())
    assert all(trace["line"]["width"] == 0.5 for trace in series)
    monthly = json.loads(charts[1].proto.spec)
    assert monthly["data"][0]["y"] == [float(Fraction(25, 3)), None, 50]
    assert not monthly["data"][0].get("connectgaps")
    app = open_detail(row, "gate", "overall")
    assert not app.exception
    assert len(app.dataframe[1].value.index) == 2
    charts = app.get("plotly_chart")
    assert len(charts) == 3
    for chart, field in zip(charts[1:], ("return_pct", "closing_spent_pct"), strict=True):
        spec = json.loads(chart.proto.spec)
        assert spec["layout"]["barmode"] == "group"
        assert spec["layout"]["yaxis"]["title"]["text"] == detail._label(field)
        bars = [t for t in spec["data"] if t["type"] == "bar"]
        assert [t["name"] for t in bars] == list(detail.ORDERS.values())


def test_selected_month_projects_only_its_rows_and_never_uses_yearly_totals() -> None:
    row = study()
    del row["overall"]
    for order in detail.ORDERS:
        row["monthly"]["gate"][order][0] = dict(
            row["monthly"]["gate"][order][0], sharpe="12", sortino="34"
        )
    app = open_detail(row, "gate", "2026-03")
    assert not app.exception
    assert not app.selectbox
    assert any("GATE · 2026-03" in block.value for block in app.markdown)
    assert len(app.dataframe) == 1
    frame = app.dataframe[0].value
    assert frame[detail._label("month")].tolist() == ["2026-03", "2026-03"]
    assert frame[detail._label("return_pct")].tolist() == [50, 50]
    assert frame["Накопленный Sharpe"].tolist() == [12, 12]
    assert detail._label("max_drawdown_pct") not in frame.columns
    assert not any("Итоги за выбранный период" in block.value for block in app.markdown)
    assert len(app.get("plotly_chart")) == 2
    app = open_detail(row, "gate", "2026-01")
    assert not app.exception
    assert app.info and not app.dataframe
    assert not (app.get("plotly_chart") or app.get("download_button"))
