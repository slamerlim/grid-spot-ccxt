"""The funded comparison changes only the grouping and its downstream decisions."""

from typing import Any

import pytest

from scripts.asset_identity import calendar
from scripts.run_asset_identity import LABELS, compare, funded

Row = dict[str, Any]


def event(ticker: str = "ABC", at: int = 60_000, name: str = "ABC:token") -> Row:
    return dict(
        venue="test",
        ticker=ticker,
        at_ms=at,
        asset_id=name,
        project="Original",
        url="https://example.org/notice",
        note="Listing notice",
    )


def read(rows: list[Row]) -> list[Row]:
    source = "test:ABC/USDT"
    data = dict(
        sources=[dict(id=source, first_ms=60_000), dict(id="test:XYZ/USDT", first_ms=180_000)],
        delistings_v1=dict(events=[dict(id=source, stop_ms=120_000, resume_ms=240_000)]),
    )
    return calendar(dict(schema="grid-asset-identity-v1", events=rows), data)


def test_registry_projects_only_effective_keys_and_accepts_confirmed_rename() -> None:
    assert read([event("XYZ", 180_000, "ABC"), event(at=240_000)]) == [
        dict(venue="test", ticker="XYZ", at_ms=180_000, asset_id="ABC"),
        dict(venue="test", ticker="ABC", at_ms=240_000, asset_id="ABC:token"),
    ]


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [event(at=61_000)],
        [event(at=120_000)],
        [event(at=240_000), event()],
        [event(), event()],
        [event("ZZZ")],
        [dict(event(), url="")],
        [dict(event(), note="")],
        [event("XYZ", 180_000, "UNKNOWN")],
        [event(name="ABC:")],
        [event(name="XYZ")],
    ],
)
def test_registry_rejects_unbound_or_ambiguous_rows(bad: list[Row]) -> None:
    with pytest.raises(ValueError):
        read(bad)


def test_both_wallet_variants_keep_order_and_strategy() -> None:
    base = dict(configurations=[dict(id=label, grid_depth_pct="60") for label in LABELS])
    wallets = {
        label: dict(config_id=label, demand=dict(a=180, b=20), equal=dict(a=100, b=100))
        for label in LABELS
    }
    plan = funded(base, wallets)
    assert len(base["configurations"]) == 2 and len(plan["configurations"]) == plan["threads"] == 4
    assert len({c["id"] for c in plan["configurations"]}) == 4
    for c in plan["configurations"]:
        label, kind = c["id"].split("-")
        assert c["venue_funding_v1"] == wallets[label][kind] and c["grid_depth_pct"] == "60"


def test_pairing_and_exact_differences() -> None:
    row = dict(
        arm="ticker",
        label="P12",
        period="12-ohlc",
        policy="equal",
        funding={"x": "10"},
        build_sha256="a",
        days=365,
        processed_records=100,
        rp="1/3",
        rp30="2/73",
        spent_peak="1",
        occupied_peak="10",
        buy_count=2,
        sell_count=1,
        total_refusals=0,
        holding_days="7",
        max_drawdown="1",
        global_tp_signals=1,
        venue_tp_signals=0,
        rp30_peak_pct=2.0,
        rp30_occupied_pct=0.2,
        monthly_rp_on_capital_pct=0.3,
    )
    change = dict(row, arm="project", rp="2/3", rp30="4/73", rp30_peak_pct=4.0)
    [pair] = compare([change, row])
    assert pair["delta"]["rp"] == "1/3" and pair["delta"]["rp30_peak_pct_pp"] == 2
    with pytest.raises(ValueError):
        compare([row, change, row])
    for wrong in (dict(build_sha256="b"), dict(funding={"x": "11"}), dict(processed_records=101)):
        with pytest.raises(ValueError):
            compare([row, {**change, **wrong}])
