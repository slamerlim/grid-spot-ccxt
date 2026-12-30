import shutil
import subprocess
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


def test_series_use_turn_arrows_only_in_tooltips_across_calendar_gap() -> None:
    rows: list[dict[str, Any]] = [
        {"ms": 1730419200000, "a": 0, "b": 5},  # Nov
        {"ms": 1733011200000, "a": 1, "b": None},  # Dec
        {"ms": 1738368000000, "a": 0, "b": 3},  # February after a gap
        {"ms": 1740787200000, "a": 4, "b": 7},
    ]
    with patch.object(st, "plotly_chart") as draw, patch.object(st, "subheader"):
        view.chart(rows, {"a": "Первая", "b": "Вторая"}, "Две линии", "%")
    plot = draw.call_args.args[0]
    assert draw.call_args.kwargs["config"]["scrollZoom"] is True
    assert plot.layout.dragmode == "zoom"
    assert plot.layout.yaxis.fixedrange and plot.layout.meta["fitY"]
    assert not plot.layout.xaxis.fixedrange
    assert plots.logarithmic(plot, 0).layout.meta == {"scale": "symlog", "fitY": True}
    assert plots.logarithmic(plot, 1).layout.meta == {"scale": "log", "fitY": True}
    assert plot.layout.xaxis.type == "date" and plot.layout.xaxis.tickformat == "%Y-%m"
    assert plot.layout.hovermode == "x unified"
    lines = [t for t in plot.data if "lines" in t.mode]
    assert [t.name for t in lines] == ["Первая", "Вторая"]
    for line in lines:
        assert line.line.shape == "linear" and line.line.width == 0.5
        assert line.line.simplify is False and not line.connectgaps
    assert list(lines[0].y) == [0, 1, None, 0, 4]
    assert list(lines[1].y) == [5, None, None, 3, 7]
    assert len(plot.data) == len(lines)
    assert lines[0].customdata[0].endswith("▼ 0")
    assert lines[0].customdata[-1].endswith("▲ 4")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_plotly_visible_range_keeps_edges_and_ignores_hidden_data_and_tp() -> None:
    source = Path(plots.__file__).with_name("results_chart_scale.js").read_text()
    checks = """
import assert from "node:assert/strict";
const xaxis = {range: [4, 6], r2l: Number, d2l: Number};
const yaxis = {type: "linear"};
const line = {visible: true, yaxis: "y", type: "scattergl", mode: "lines",
              x: [0, 10, 11], y: [0, 100, 50000]};
const plot = {
  _fullLayout: {xaxis, yaxis},
  _fullData: [line, {...line, yaxis: "y2"}, {...line, visible: "legendonly"}],
  calcdata: [[], [], []],
};
plot._fullData[1].y = plot._fullData[2].y = [30000, 30000, 30000];
// Both endpoints outside the window, but a segment spans the viewport.
assert.deepEqual(visibleRange(plot), [38.4, 61.6]);
line.y = [0, null, 100];
assert.equal(visibleRange(plot), null);
line.type = "scatter";
plot.calcdata[0] = [{x:0}, {x:5}, {x:10}];
line.y = [1, 10, 100];
yaxis.type = "log";
const log = visibleRange(plot);
assert(log[0] < 0.8 && log[1] > 1.2 && log[0] > 0.7 && log[1] < 1.3);
yaxis.type = "linear";
line.y = [0, 0, 0];
assert.deepEqual(visibleRange(plot), [-0.5, 0.5]);
line.type = "bar";
line.y = [-5, 10, 100];
plot.calcdata[0] = [
  {i:0, p0:2, p1:4.5, s0:0, s1:-5}, {i:1, p0:5.5, p1:7, s0:0, s1:10},
  {i:2, p0:7, p1:8, s0:0, s1:100}
];
assert.deepEqual(visibleRange(plot), [-6.2, 11.2]);
plot._fullData = [{visible:true, yaxis:"y", type:"candlestick",
  x:[3,5,7,9], customdata:[[2,4.5],[4.5,5.5],[5.5,7],[7,11]],
  low:[1,4,10,1e-6], high:[8,6,100,1e6]}];
assert.deepEqual(visibleRange(plot), [1 - .08 * 99, 100 + .08 * 99]);
yaxis.type = "log";
assert.deepEqual(visibleRange(plot), [-0.16, 2.16]);
const original = {"yaxis.tickvals":[0, Math.log1p(10), Math.log1p(100)]};
const ticks = signedTicks([Math.log1p(20), Math.log1p(25)], original);
assert(ticks["yaxis.ticktext"].length >= 2);
assert(ticks["yaxis.ticktext"].every(t => Number(t) >= 20 && Number(t) <= 25));
assert.equal(signedTicks(null, original), original);
"""
    subprocess.run(["node", "--input-type=module"], input=source + checks, text=True, check=True)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_plotly_minute_zoom_keeps_viewport_and_disregards_late_responses() -> None:
    root = Path(plots.__file__).parent
    events = (root / "results_minute_charts.js").read_text()
    update = (root / "results_window_update.js").read_text()
    checks = """
import assert from "node:assert/strict";
const meta = {minuteZoom:"a", lo:0, hi:600000};
const xaxis = {range:[66001, 171234], r2l:Number};
const layout = {meta, xaxis, height:350, dragmode:"pan", margin:{t:76}};
const data = [{name:"RP", y:[1]}];
const handlers = {};
const plot = {isConnected:true, layout, data, _fullLayout:layout,
              on:(name, cb)=>handlers[name]=cb};
globalThis.document = {
  querySelectorAll:()=>[{layout:{meta:{minuteZoom:"b"}}}, plot],
  addEventListener:(name, cb)=>handlers[name]=cb,
};
globalThis.setTimeout = cb=>cb();
let requested, draws=0;
globalThis.window = {Plotly:{react:(p, d, l)=>{
  assert.equal(p, plot);
  assert.equal(d, data);
  assert.equal(l, layout);
  draws++;
}}};
listen({data:{id:"a", start:0, end:600000}, setStateValue:(k,v)=>requested=v});
handlers.pointerover({target:{closest:()=>plot}});
handlers.plotly_relayout({"xaxis.range":xaxis.range});
assert.deepEqual(requested, {lo:60000, hi:180000, hidden:[]});
const reply = lo=>apply({data:JSON.stringify({
  data:[{name:"RP", y:[2]}],
  layout:{meta:{...meta, lo, hi:180000}, xaxis:{range:[lo,180000]},
          height:315, dragmode:"zoom", margin:{t:48}},
})});
reply(0);
assert.equal(draws, 0);
reply(60000);
assert.equal(draws, 1);
assert.deepEqual(layout.xaxis.range, [66001,171234]);
assert.deepEqual(data[0].y, [2]);
assert.equal(layout.height, 350);
assert.equal(layout.dragmode, "pan");
assert.equal(layout.margin.t, 76);
"""
    source = events.replace("export default function", "function listen")
    source += update.replace("export default function", "function apply")
    subprocess.run(["node", "--input-type=module"], input=source + checks, text=True, check=True)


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
    with patch.object(st, "plotly_chart") as draw:
        view.signal_charts(signal, scopes, "olhc")
    assert draw.call_count == 3
    timeline = draw.call_args.args[0]
    assert timeline.layout.dragmode == "zoom"
    assert timeline.layout.yaxis.fixedrange and not timeline.layout.xaxis.fixedrange
    assert "fitY" not in timeline.layout.meta
    assert list(timeline.layout.yaxis.ticktext) == ["Портфель", "GATE"]
    first, second = timeline.data
    assert (first.name, second.name) == ("L", "H")
    assert first.x == second.x and first.y[0] < second.y[0]
    assert list(first.customdata[0]) == ["GATE", 1, "—", "—"]
    assert list(second.customdata[0]) == ["GATE", 2, "—", "—"]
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
        patch.object(st, "plotly_chart") as draw,
    ):
        view.signal_charts(signal, scopes, "olhc")
    assert draw.call_count == 3
    monthly, _, day = [call.args[0] for call in draw.call_args_list]
    assert list(monthly.data[0].y) == [2]
    (event,) = day.data
    assert event.name == "C" and event.x[0].strftime("%Y-%m-%d %H:%M") == "2024-11-02 00:00"
    assert list(event.customdata[0]) == ["Портфель", 2, "—", "—"]


def test_activity_traces_keep_all_venue_days_and_fixed_venue_axis() -> None:
    start = 1730419200000
    scopes = {
        "gate": {"observations": {"trade_days": [[start, 5, 6]]}},
        "xt": {"observations": {"trade_days": [[start, 1, 1]]}},
        "total": {"observations": {"trade_days": [[start, 1, 1]]}},
    }
    with patch.object(st, "plotly_chart") as draw:
        view.activity_chart(scopes, "total")
        view.activity_chart(scopes, "xt")
    portfolio, xt = [call.args[0] for call in draw.call_args_list]
    assert portfolio.layout.yaxis.fixedrange
    assert not portfolio.layout.xaxis.fixedrange
    assert [
        (t.name, day.day, venue)
        for t in portfolio.data
        for day, venue in zip(t.x, t.y, strict=True)
    ] == [
        ("BUY", 1, "GATE"),
        ("SELL", 2, "GATE"),
        ("BUY + SELL", 3, "GATE"),
        ("BUY + SELL", 1, "XT"),
    ]
    assert len(xt.data) == 1 and list(xt.data[0].y) == ["XT"]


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
    with patch.object(st, "plotly_chart") as draw, patch.object(st, "markdown") as note:
        view.chart(points, {"base_cost_used": "SELL"}, "Монеты", "USDT")
    assert "2024-12 UTC" in note.call_args.args[0] and "USDT" in note.call_args.args[0]
    plot = draw.call_args.args[0]
    mark = plot.data[0]
    assert mark.mode == "markers" and mark.marker.size == 16
    assert len(plot.layout.xaxis.range) == 2
    assert list(mark.y) == [None, float(reserve)]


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
        patch.object(st, "plotly_chart") as draw,
    ):
        view.spent_event_chart(data, "total", "pct", 4)
    trace = draw.call_args.args[0].data[0]
    assert trace.line.shape == "linear" and trace.line.width == 0.5
    assert list(trace.y) == [25, 0]
    assert (trace.x[1] - trace.x[0]).total_seconds() == 1
    assert "2024-11-01 00:00 · L" in str(trace.customdata)
    assert "2024-11-01 00:00 · H" in str(trace.customdata)
