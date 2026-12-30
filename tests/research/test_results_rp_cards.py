"""Monthly realized PnL and positive closes use the same six capital bases."""

from fractions import Fraction as F
from unittest.mock import MagicMock, patch

import pytest
import streamlit as st

from scripts import results_rp_cards as cards
from scripts.results_accounting import METRICS, monthly_rp, window_months
from scripts.results_gallery_view import ORDERS, order_summary, period_metrics, period_months


def test_calendar_rp_ignores_normalized_30_days_and_shorter_venue_clock() -> None:
    year = period_months("2025-11-01 — 2026-10-31")
    two_years = period_months("2024-11-01 — 2026-10-31")
    assert year == 12 and two_years == 24
    assert period_months("2024-02-01 — 2024-02-29") == 1
    assert window_months(1_761_955_200_000, 1_793_491_200_000) == year
    assert monthly_rp({"rp": "365", "rp_30d": "30"}, year) == F(365, 12)
    assert monthly_rp({"rp": "365", "minutes": 43_200}, two_years) == F(365, 24)
    assert monthly_rp({"rp": "0"}, year) == 0
    assert monthly_rp({"rp_30d": "1/3"}, year) is None
    assert monthly_rp({"rp": "7"}, period_months("unknown")) is None
    assert monthly_rp({"monthly_rp_usdt": "1/3"}, None) == F(1, 3)


def test_p12_monthly_return_matches_summary_for_both_price_orders() -> None:
    for rp, peak, commitment, rates in [
        (
            "839266470189248069483/50000000000000000",
            "1518.54509171354",
            "3229.66800155618308",
            ("+46,057%", "+21,655%"),
        ),
        (
            "80979108797984682043/5000000000000000",
            "1774.094603249073",
            "3316.862740858473",
            ("+38,038%", "+20,345%"),
        ),
    ]:
        stats = dict(rp=rp, rp_30d=str(F(rp) * 30 / 730), spent_max=peak, committed_max=commitment)
        with patch.object(st, "html") as html, patch.object(st, "caption") as caption:
            cards.render(stats, months=24)
        page = html.call_args.args[0]
        assert all(rate in page for rate in rates)
        assert page.count("Среднемесячный реализованный PnL") == 2
        assert "Среднемесячный RP" not in page
        assert "30 дней" not in page
        assert "Реализованный PnL / 24 мес." in caption.call_args.args[0]


def test_combine_only_simultaneous_closes_including_zero() -> None:
    bars = []
    for t, (spent, used) in enumerate([(90, 0), (1, 10), (5, 80), (0, 0)]):
        prices = [(0, 999, 0, 0)] * len(METRICS)
        prices[METRICS.index("spent")] = (0, 999, 0, spent)
        prices[METRICS.index("quote_used")] = (0, 999, 0, used)
        bars.append((t, prices))
    assert cards.bar_statistics(bars) == {
        "committed_max": 90,
        "committed_mean": F(186, 4),
        "committed_median": 48,
    }
    assert cards.close_statistics([(1, 2), (3, None)]) == {}


def test_render_exact_metrics_with_percent_and_denominator() -> None:
    stats = dict(
        rp="1200",
        rp_30d="98",
        spent_mean="200",
        spent_median="125",
        spent_max="500",
        committed_mean="250",
        committed_median="150",
        committed_max="1250",
    )
    with patch.object(st, "html") as html, patch.object(st, "caption"):
        cards.render(stats, months=12, closes=cards.close_statistics([(1, 2)]))
    page = html.call_args.args[0]
    assert page.count('class="rp-box"') == 2
    assert page.count('class="rp-cell"') == 6
    assert page.count(" USDT") == 6
    assert "По закрытиям" not in page
    assert "1 250,00 USDT" in page
    for rate in ("+50,000%", "+80,000%", "+20,000%", "+40,000%", "+66,667%", "+8,000%"):
        assert rate in page


def test_distinguish_negative_return_zero_and_missing_observation() -> None:
    with patch.object(st, "html") as html, patch.object(st, "caption"):
        cards.render(
            dict(rp="-1", minutes=43_200, spent_mean="0", spent_median="0", spent_max="10"),
            months=1,
            closes=cards.close_statistics([(10, 10)]),
        )
    page = html.call_args.args[0]
    assert page.count('class="loss"') == 4
    assert page.count(">—</strong>") == 2
    assert "0,00 USDT" in page
    assert "По закрытиям суток UTC" in page
    assert "-5,000%" in page and "-10,000%" in page


def test_median_of_monthly_peaks_is_distinct_from_time_median() -> None:
    with patch.object(st, "html") as html, patch.object(st, "caption"):
        cards.render(
            dict(rp="20", rp_30d="9", spent_mean="25", spent_median="20", spent_max="80"),
            months=2,
            monthly=[dict(peak_spent="80"), dict(peak_spent="40")],
        )
    page = html.call_args.args[0]
    assert "К медиане месячных пиков · +16,667% · 60,00 USDT" in page
    assert "+50,000%" in page and "+12,500%" in page


@pytest.mark.parametrize("months", [12, 24])
def test_monthly_positive_closes_share_pnl_bases(months: int) -> None:
    stats = dict(
        rp=-months,
        profit_closed=10 * months,
        profit_30d="7",
        spent_mean="40",
        spent_median="20",
        spent_max="100",
        committed_mean="80",
        committed_median="50",
        committed_max="200",
    )
    peaks = (dict(peak_spent=n) for n in (40, 60))
    with patch.object(st, "html") as html, patch.object(st, "caption") as caption:
        cards.render(stats, months=months, monthly=peaks)
    _, pnl, profit = html.call_args.args[0].split('<div class="grid-rp">')
    assert pnl.count('class="loss"') == 6
    assert profit.count('class="gain"') == 6
    assert "Среднемесячная накопленная прибыль к spent" in profit
    assert "Среднемесячная накопленная прибыль к занятому капиталу" in profit
    for rate in ("+25,000%", "+50,000%", "+10,000%", "+12,500%", "+20,000%", "+5,000%"):
        assert rate in profit
    assert "К медиане месячных пиков · -2,000% · 50,00 USDT" in pnl
    assert "К медиане месячных пиков · +20,000% · 50,00 USDT" in profit
    assert f"RP / {months} мес. = 10,00 USDT" in caption.call_args.args[0]


def test_zero_profit_and_daily_commitment() -> None:
    with patch.object(st, "html") as html, patch.object(st, "caption"):
        cards.render(
            dict(rp="-5", profit_closed="0", spent_mean="0", spent_median="0", spent_max="5"),
            months=12,
            closes=cards.close_statistics([(5, 10)]),
        )
    profit = html.call_args.args[0].split('<div class="grid-rp">')[-1]
    assert profit.count(">0,000%</strong>") == 4
    assert profit.count(">—</strong>") == 2
    assert "По закрытиям суток UTC" in profit
    with pytest.raises(ValueError, match="отрицательной"):
        cards.render(dict(rp="-1", profit_closed="-1"), months=12)


def test_signed_pnl_profit_and_loss_are_separate_for_both_formats() -> None:
    for stats in (dict(rp="-6", profit_closed="4"), dict(realized_profit="4", realized_loss="10")):
        for units, suffix, values in (
            ("usdt", ", USDT", ("-6 USDT", "4 USDT", "10 USDT")),
            ("pct", " / пик spent", ("-30,00%", "20,00%", "50,00%")),
        ):
            columns = [MagicMock() for _ in range(6)]
            with patch.object(st, "columns", return_value=columns), patch.object(st, "caption"):
                period_metrics({**stats, "spent_max": "20"}, units)
            labels = ("Реализованный PnL", "RP", "RL")
            for i, label in enumerate(labels):
                columns[i].metric.assert_called_once_with(label + suffix, values[i])


def test_signed_summary_alone_does_not_imply_profit_or_loss_amount() -> None:
    columns = [MagicMock() for _ in range(6)]
    with patch.object(st, "columns", return_value=columns), patch.object(st, "caption"):
        period_metrics({"rp": "7"}, "usdt")
    columns[0].metric.assert_called_once_with("Реализованный PnL, USDT", "7 USDT")
    columns[1].metric.assert_called_once_with("RP, USDT", "—")
    columns[2].metric.assert_called_once_with("RL, USDT", "—")


def test_combined_names_cannot_relabel_or_double_count_archived_results() -> None:
    archived = dict(rp="-6", profit_closed="4", spent_max="10", total_pnl="-7")
    combined = dict(archived, realized_profit="4", realized_loss="10", realized_pnl="-6")
    with patch.object(st, "html") as html, patch.object(st, "caption"):
        cards.render(archived, months=12)
        cards.render(combined, months=12)
        assert html.call_args_list[0] == html.call_args_list[1]
        with pytest.raises(ValueError):
            cards.render(dict(combined, realized_pnl="4"), months=12)
        assert html.call_count == 2


def test_summary_compares_calculated_monthly_pnl_with_archived_percentage() -> None:
    totals = {
        "ohlc": dict(realized_profit="6", realized_loss="18", spent_max="200"),
        "olhc": dict(monthly_rp_pct="1"),
    }
    with (
        patch.object(st, "dataframe") as frame,
        patch.object(st, "markdown") as markdown,
        patch.object(st, "subheader"),
        patch.object(st, "caption"),
    ):
        order_summary(totals, "pct", "total", months=12)
    rows = frame.call_args.args[0]
    assert rows[ORDERS["ohlc"]][0] == "-0,500%"
    assert rows[ORDERS["olhc"]][0] == "1,000%"
    assert (
        "Худший среднемесячный реализованный PnL / пик spent **-0,500%**"
        in markdown.call_args.args[0]
    )
