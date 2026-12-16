from fractions import Fraction as F
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
import streamlit as st

from scripts import results_charts as plots
from scripts import results_gallery_view as view


def test_turns_ties_exact_plateaus_and_gaps() -> None:
    assert plots.extrema([]) == []
    assert plots.extrema([None, 0, 0, None]) == [0, 0, 0, 0]
    assert plots.extrema([0, 2, 2, 1, 1, 3, -2, -2, 3]) == [0, 1, 0, -1, 0, 2, -2, 0, 2]
    assert plots.extrema([1, 0, None, 1, 4, 2, 0]) == [0, -2, 0, 0, 2, 0, -2]
    assert plots.extrema([-2, 2, 0, 5], [0, 0, 1, 1]) == [-2, 0, 0, 2]
    assert plots.extrema([F(1), F(1) + F(1, 10**30), F(1)]) == [-2, 2, -2]
    assert view.spark([0, 0, 4, 1, 2, 0])["turns"] == [-2, 0, 2, -1, 1, -2]


def test_all_series_tooltip_zoom_and_markers_across_calendar_gap() -> None:
    rows: list[dict[str, Any]] = [
        {"ms": 1730419200000, "a": 0, "b": 5},  # Nov
        {"ms": 1733011200000, "a": 1, "b": None},  # Dec
        {"ms": 1738368000000, "a": 0, "b": 3},  # February after a gap
        {"ms": 1740787200000, "a": 4, "b": 7},
    ]
    with patch.object(st, "altair_chart") as draw, patch.object(st, "subheader"):
        view.chart(rows, {"a": "Первая", "b": "Вторая"}, "Две линии", "%")
    spec = draw.call_args.args[0].to_dict()
    layers = spec["layer"]
    line = layers[0]
    assert line["encoding"]["x"]["axis"]["tickCount"] == "month"
    assert line["mark"]["invalid"] == "break-paths-show-domains"
    assert line["mark"]["interpolate"] == "step-after"
    width = line["encoding"]["strokeWidth"]
    assert width["value"] == 3.5 and width["condition"]["value"] == 5
    assert layers[-1]["mark"]["size"] == 256
    assert [k["title"] for k in layers[-1]["encoding"]["tooltip"]] == [
        "Период UTC",
        "Первая",
        "Вторая",
    ]
    assert any(p["select"].get("nearest") for p in spec["params"])
    assert any(p.get("bind") == "scales" for p in spec["params"])
    (points,) = spec["datasets"].values()
    assert [r["turn"] for r in points if r["series"] == "Первая"] == [-2, 0, -2, 2]
    assert [r["turn"] for r in points if r["series"] == "Вторая"] == [0, 0, -2, 2]
    assert points[2]["readout_1"] == "—"
    assert points[3]["segment"] != points[4]["segment"]


def test_exit_time_is_utc_minute_with_two_distinct_price_phases() -> None:
    start = 1730419200000
    signal = {"months": [start], "global_tp": [0], "venues": {"gate": [2]}}
    scopes: dict[str, dict[str, Any]] = {
        "total": {"exit_episodes": []},
        "gate": {
            "exit_episodes": [
                {"scope": "gate", "start_ms": start + i * 1000, "original": i} for i in (1, 2)
            ]
        },
    }
    assert view.tp_events(signal, {}, "ohlc") == []
    for order in ("ohlc", "olhc"):
        events = view.tp_events(signal, scopes, order)
        assert [e["phase"] for e in events] == list(order.upper()[1:3])
        assert [e["positions"] for e in events] == [1, 2]
        assert {e["time_utc"] for e in events} == {"2024-11-01 00:00"}
    with patch.object(st, "altair_chart") as draw:
        view.signal_charts(signal, scopes, "olhc")
    assert draw.call_count == 3
    spec = draw.call_args.args[0].to_dict()
    assert spec["encoding"]["yOffset"]["field"] == "phase"
    assert spec["encoding"]["tooltip"][0]["field"] == "time_utc"
    signal["venues"] = {"gate": [1]}
    with pytest.raises(ValueError, match="помесячными"):
        view.tp_events(signal, scopes, "ohlc")


def test_tp_day_narrows_only_event_graph() -> None:
    start = 1730419200000
    signal = {"months": [start], "global_tp": [2], "venues": {"gate": [0]}}
    scopes: dict[str, dict[str, Any]] = {
        "total": {
            "exit_episodes": [
                dict(start_ms=start + i * 86_400_000 + 3000, scope="total", original=i + 1)
                for i in range(2)
            ]
        },
        "gate": {"exit_episodes": []},
    }
    with (
        patch.object(st, "selectbox", return_value="2024-11-02"),
        patch.object(st, "altair_chart") as draw,
    ):
        view.signal_charts(signal, scopes, "olhc")
    assert draw.call_count == 3
    monthly, _, day = [call.args[0].to_dict() for call in draw.call_args_list]
    assert next(iter(monthly["datasets"].values()))[0]["value"] == 2
    (event,) = next(iter(day["datasets"].values()))
    assert (event["time_utc"], event["phase"]) == ("2024-11-02 00:00", "C")


def test_dated_equity_changes_use_only_adjacent_values() -> None:
    points = [dict(ms=i, equity_change=x) for i, x in enumerate([F(1, 7), F(-2, 7), None, 3, 4])]
    assert view.observation_changes(points) == [dict(ms=1, change=F(-3, 7)), dict(ms=4, change=1)]


def test_hourly_supplement_requires_matching_parent_and_trades(tmp_path: Path) -> None:
    from scripts import results_accounting, results_accounting_view, s08_comparison

    db = Mock()
    db.execute.return_value.fetchone.return_value = ("same",)
    record = dict(
        cid=s08_comparison.CONTROL,
        study="matrix",
        scenario="matrix/overall/olhc",
        price_order="olhc",
        pairs=7,
    )
    card = dict(trade_hash="abc")
    (tmp_path / "current.json").touch()
    pub = Mock()
    pub.manifest = dict(
        parent_publication_sha256="different", source_count=7, leader_id=record["cid"]
    )
    with (
        patch.object(s08_comparison, "public_root", return_value=tmp_path),
        patch.object(s08_comparison, "card_path", return_value=(tmp_path, "hash")),
        patch.object(results_accounting, "Publication", return_value=pub),
        patch.object(results_accounting_view, "financial_charts") as draw,
    ):
        assert not view.control_hours(db, record, card, "okx", "pct")
        pub.manifest["parent_publication_sha256"] = "same"
        pub.row.return_value = {"trade_hash": "wrong"}
        with pytest.raises(ValueError, match="разные сделки"):
            view.control_hours(db, record, card, "okx", "pct")
        draw.assert_not_called()
        pub.row.return_value = {"trade_hash": "abc"}
        assert view.control_hours(db, record, card, "okx", "pct")
        draw.assert_called_once_with(
            pub, "shortlist", "overall", "olhc", "okx", record["cid"], pub.row.return_value, "pct"
        )


@pytest.mark.parametrize("reserve", [F(0), F(1, 8)])
def test_single_sell_reserve_is_visible_with_its_full_calendar(reserve: F) -> None:
    points: list[dict[str, Any]] = [
        dict(ms=1730419200000, base_cost_used=None),
        dict(ms=1733011200000, base_cost_used=reserve),
    ]
    with patch.object(st, "altair_chart") as draw, patch.object(st, "markdown") as note:
        view.chart(points, {"base_cost_used": "SELL"}, "Монеты", "USDT")
    assert "2024-12 UTC" in note.call_args.args[0] and "USDT" in note.call_args.args[0]
    spec = draw.call_args.args[0].to_dict()
    mark = spec["layer"][0]
    assert mark["mark"]["type"] == "point" and mark["mark"]["size"] >= 300
    assert len(mark["encoding"]["x"]["scale"]["domain"]) == 2
    (known,) = next(iter(spec["datasets"].values()))
    assert known["value"] == reserve


def test_fills_show_two_phases_in_one_minute_and_keep_exact_scale() -> None:
    from scripts.portfolio_funding_tapes import PACKED_UNIT

    start = 1730419200000
    data = {
        "schema": "grid-exact-spent-events-v1",
        "scale": str(PACKED_UNIT),
        "edges": [start, 1733011200000],
        "order": "olhc",
        "scopes": [[b"", b"", []]] * 7
        + [
            [
                (1).to_bytes(4, "little") + (2).to_bytes(4, "little"),
                PACKED_UNIT.to_bytes(16, "little") + bytes(16),
                [],
            ]
        ],
    }
    controls = [Mock(), Mock()]
    controls[0].selectbox.return_value = "2024-11"
    controls[1].selectbox.return_value = "2024-11-01"
    with (
        patch.object(st, "columns", return_value=controls),
        patch.object(st, "altair_chart") as draw,
    ):
        view.spent_event_chart(data, "total", "pct", 4)
    spec = draw.call_args.args[0].to_dict()
    assert spec["layer"][0]["mark"]["interpolate"] == "step-after"
    first, second = next(iter(spec["datasets"].values()))
    assert first["utc"] == "2024-11-01 00:00 · L" and first["value"] == 25
    assert second["utc"] == "2024-11-01 00:00 · H" and second["value"] == 0
