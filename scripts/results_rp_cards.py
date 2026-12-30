"""Calendar-month realized PnL and positive closes, using the same capital bases."""

from __future__ import annotations

from collections.abc import Iterable
from fractions import Fraction as F
from statistics import median
from typing import Any

import streamlit as st

from scripts.realized_metrics import monthly_realized_pnl, realized_amounts
from scripts.results_accounting import METRICS, Publication, display_row, window_months
from scripts.results_gallery import ratio

Row = dict[str, Any]
LABELS = (("mean", "mean", "Среднее"), ("med", "median", "Медиана"), ("max", "max", "Максимум"))


def close_statistics(pairs: Iterable[tuple[Any, Any]]) -> Row:
    """Add the two balances at the same close before taking any statistics."""
    values = []
    for spent, reserved in pairs:
        if spent is None or reserved is None:
            return {}
        values.append(F(spent) + F(reserved))
    if not values:
        return {}
    return dict(
        committed_mean=sum(values, F()) / len(values),
        committed_median=median(values),
        committed_max=max(values),
    )


def bar_statistics(bars: Iterable[Any]) -> Row:
    spent, used = METRICS.index("spent"), METRICS.index("quote_used")
    return close_statistics((v[spent][3], v[used][3]) for _, v in bars)


@st.cache_data(max_entries=64, show_spinner=False)
def daily_from_hours(
    _pub: Publication, digest: str, group: str, period: str, order: str, scope: str, cid: str
) -> Row:
    row = _pub.row(group, period, order, scope, cid)
    lo, hi = row["start_ms"], row["end_ms"]
    if hi <= lo:
        return {}
    # metric_bars takes the last observed hourly close of each UTC day.
    bars = _pub.metric_bars(
        group, period, order, scope, cid, ("spent", "quote_used"), "day", lo, hi
    )
    return close_statistics((a[3], b[3]) for _, (a, b) in bars)


def hourly_panel(
    pub: Publication, group: str, period: str, order: str, scope: str, cid: str
) -> None:
    stats = display_row(pub, group, period, order, scope, cid)
    closes = None
    if stats.get("committed_max") is None and pub.has_bars(group, period, order, cid):
        closes = daily_from_hours(pub, pub.sha256, group, period, order, scope, cid)
    render(
        stats,
        months=window_months(*pub.manifest["window_utc_ms"][period]),
        closes=closes,
        monthly=pub.months(group, period, order, scope, cid),
    )


def _percent(value: F | None) -> str:
    if value is None:
        return "—"
    return (f"{value:+.3f}" if value else "0.000").replace(".", ",") + "%"


def _money(amount: Any) -> str:
    if amount is None:
        return "—"
    return f"{F(amount):,.2f}".replace(",", " ").replace(".", ",") + " USDT"


def _cell(label: str, tooltip: str, monthly: F | None, amount: Any) -> str:
    value = ratio(monthly, amount)
    tone = "neutral"
    if value is not None:
        tone = "gain" if value > 0 else "loss" if value < 0 else "neutral"
    return (
        f'<div class="rp-cell" title="{tooltip}"><div>{label}</div>'
        f'<strong class="{tone}">{_percent(value)}</strong><div>{_money(amount)}</div></div>'
    )


_STYLE = """
<style>
.grid-rp {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,28rem),1fr));
  gap:12px;font-variant-numeric:tabular-nums;line-height:1.3}
.grid-rp + .grid-rp {margin-top:12px}
.grid-rp .rp-box {background:#132132;color:#d7e3f3;border:1px solid #33475d;
  border-radius:6px;padding:9px 12px 12px;container-type:inline-size;min-width:0}
.grid-rp .rp-title {font-size:14px;font-weight:650}
.grid-rp .rp-source {font-size:12px;color:#b1c5dc;margin-top:3px}
.grid-rp .rp-trio {display:grid;grid-template-columns:repeat(3, minmax(0,1fr));margin-top:7px}
.grid-rp .rp-cell {font-size:clamp(11px,2.7cqi,14px);color:#b8cadf;overflow-wrap:anywhere}
.grid-rp .rp-cell + .rp-cell {padding-left:2.4cqi;border-left:1px solid #304258}
.grid-rp .rp-cell strong {display:block;font-weight:650;
  font-size:clamp(16px,5.6cqi,30px);letter-spacing:-.03em;margin:1px 0}
.grid-rp .gain {color:#7be1b2}
.grid-rp .loss {color:#ff958e}
.grid-rp .neutral {color:#d7e3f3}
@container (max-width:330px) {
  .grid-rp .rp-cell strong {font-size:5.3cqi}
  .grid-rp .rp-cell {font-size:10px}
}
</style>
"""


def _pair(title: str, monthly: F | None, stats: Row, committed: Row, middle: F | None) -> str:
    blocks = []
    for key, base, data in (
        ("spent", "spent", stats),
        ("committed", "занятому капиталу", committed),
    ):
        source = ""
        if key == "spent" and monthly is not None and middle is not None:
            rate = _percent(ratio(monthly, middle))
            source = f"К медиане месячных пиков · {rate} · {_money(middle)}"
        elif key == "committed":
            if not committed:
                source = "В архиве нет дневных остатков spent и quote_used"
            elif stats.get("committed_max") is None:
                source = "По закрытиям суток UTC · внутридневной пик мог быть выше"
            else:
                source = "Среднее и медиана по минутам · пик по всем точкам цены"
        cells = "".join(
            _cell(label, tooltip, monthly, data.get(f"{key}_{suffix}"))
            for label, suffix, tooltip in LABELS
        )
        note = f'<div class="rp-source">{source}</div>' if source else ""
        blocks.append(
            f'<section class="rp-box"><div class="rp-title">{title} к {base}</div>'
            f'<div class="rp-trio">{cells}</div>{note}</section>'
        )
    return '<div class="grid-rp">' + "".join(blocks) + "</div>"


def render(
    stats: Row,
    *,
    months: int | None,
    closes: Row | None = None,
    monthly: Iterable[Row] = (),
) -> None:
    pnl = monthly_realized_pnl(stats, months)
    realized_profit = realized_amounts(stats)["realized_profit"]
    committed = stats if stats.get("committed_max") is not None else closes or {}
    peaks = [m.get("peak_spent") for m in monthly]
    middle = None
    if peaks and None not in peaks:
        middle = median(F(peak) for peak in peaks if peak is not None)
    panels = _pair("Среднемесячный реализованный PnL", pnl, stats, committed, middle)
    profit_note = ""
    if months and months > 0 and realized_profit is not None:
        profit = realized_profit / months
        panels += _pair("Среднемесячная накопленная прибыль", profit, stats, committed, middle)
        profit_note = f"RP / {months} мес. = {_money(profit)}. "
    st.html(_STYLE + panels)
    if pnl is None:
        st.caption("В архиве нет реализованного PnL или числа месяцев выбранного периода.")
    else:
        basis = (
            f"Реализованный PnL / {months} мес." if months else "Среднемесячный реализованный PnL"
        )
        st.caption(
            f"{basis} = {_money(pnl)}. {profit_note}Занятый капитал = spent + quote_used. "
            "Под процентами указаны среднее, медиана и максимум в USDT."
        )
