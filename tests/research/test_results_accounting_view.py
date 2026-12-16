from __future__ import annotations

import json
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
import pytest_socket
import streamlit as st
from streamlit.dataframe_util import convert_arrow_bytes_to_pandas_df
from streamlit.testing.v1 import AppTest

from scripts import results_accounting
from scripts import results_accounting_view as view

DAY = 86_400_000
T0 = 1_761_955_200_000  # 2025-11-01 00:00 UTC
BALANCE_BARS = {
    "equity": (5, 16, -2, 2),
    "rp": (4, 12, 3, 6),
    "quote_total": (100, 110, 90, 101),
    "quote_free": (80, 86, 10, 61),
    "quote_used": (20, 80, 5, 40),
    "base_cost_total": (50, 82, 18, 56),
    "base_cost_free": (12, 44, 8, 30),
    "base_cost_used": (38, 60, 10, 26),
    "spent": (45, 81, 22, 75),
}


def result() -> dict[str, Any]:
    return dict(
        config_id="fixture-1",
        profit_closed="12/1",
        profit_30d="12/1",
        rp="6/1",
        rp_30d="6/1",
        spent_max="100/1",
        spent_mean="25/1",
        spent_median="0/1",
        profit_30d_pct_max="12/1",
        profit_30d_pct_mean="48/1",
        profit_30d_pct_median=None,
        rp_30d_pct_max="6/1",
        rp_30d_pct_mean="24/1",
        rp_30d_pct_median=None,
        buy_floor_pct="50",
        total_pnl="2/1",
        spent="75/1",
        quote_total="101",
        quote_free="61",
        quote_used="40",
        base_cost_total="56",
        base_cost_free="30",
        base_cost_used="26",
        start_ms=T0,
        end_ms=T0 + 30 * DAY,
        equity="2/1",
        capital="200/1",
        step_pct="10",
        tp_pct="2",
        exchange_tp_pct="12",
        global_tp_pct="5",
        sharpe="0",
        sortino=None,
    )


def test_units_and_hourly_extrema() -> None:
    row = dict(result(), spent_max="150/1")
    assert view.table_row(row, "usdt")["rp"] == 6
    in_percent = view.table_row(row, "pct")
    assert in_percent["rp"] == 4 and in_percent["buy_floor_pct"] == -50
    assert in_percent["rp_30d_pct_median"] is None
    assert view.table_row(dict(row, spent_max="0/1"), "pct")["rp"] is None
    # The SAVE-before-global-exit peak and zero close belong to the same hour.
    hour = 3_600_000
    for unit, high in (("usdt", 150), ("pct", 100)):
        chart = view.period_chart(
            [(T0, 50, 150, 0, 0)], "spent", Fraction(150), unit, T0, T0 + hour, hour
        ).to_dict()
        opening, point = next(iter(chart["datasets"].values()))
        assert opening["C"] == point["O"] == (50 if unit == "usdt" else 100 / 3)
        assert (point["H"], point["L"], point["C"]) == (high, 0, 0)
        assert point["utc"] == "2025-11-01 00:00 — 2025-11-01 01:00"
    with pytest.raises(ValueError, match="экстремумов"):
        view.period_chart(
            [(T0, "3", "2", "0", "1")], "spent", Fraction(150), "usdt", T0, T0 + hour, hour
        )
    windows = view.chart_windows(T0 + 123_000, T0 + 31 * DAY)
    assert windows == {
        "2025-11": (T0 + 123_000, T0 + 30 * DAY),
        "2025-12": (T0 + 30 * DAY, T0 + 31 * DAY),
    }


def test_positive_profit_and_signed_rp_keep_distinct_denominators() -> None:
    # 60 days with +20 and −8 in closed positions. Peak/median/mean exposure are 40/10/16.
    source = dict(
        result(),
        end_ms=T0 + 60 * DAY,
        profit_closed="20",
        rp="12",
        profit_30d="10",
        profit_30d_pct_max="25",
        profit_30d_pct_median="100",
        profit_30d_pct_mean="125/2",
        spent_max="40",
        spent_median="10",
        spent_mean="16",
        rp_30d="6",
        rp_30d_pct_max="15",
        rp_30d_pct_median="60",
        rp_30d_pct_mean="75/2",
    )
    for units in ("pct", "usdt"):
        displayed = view.table_row(source, units)
        assert [displayed[k] for k in view.PROFIT_RATES] == [25, 100, Fraction(125, 2)]
        assert [displayed[k] for k in view.RP_RATES] == [15, 60, Fraction(75, 2)]
        assert displayed["profit_closed"] == (50 if units == "pct" else 20)
        assert displayed["rp"] == (30 if units == "pct" else 12)
        assert displayed["profit_30d"] == (25 if units == "pct" else 10)
        legacy = {k: v for k, v in source.items() if not k.startswith("profit_")}
        legacy_row = view.table_row(legacy, units)
        assert all(
            legacy_row[k] is None for k in ("profit_closed", "profit_30d", *view.PROFIT_RATES)
        )
        assert legacy_row["rp"] == displayed["rp"]
        positive_fields = ("profit_closed", "profit_30d", *view.PROFIT_RATES)
        zero_row = view.table_row({**source, **dict.fromkeys(positive_fields, "0")}, units)
        assert all(zero_row[k] == 0 for k in positive_fields)


def test_column_help_covers_all_selectable_accounting_fields() -> None:
    from scripts.results_shortlist import BY_KEY

    for units in ("pct", "usdt"):
        fields = {**BY_KEY, **view.fields(units)}
        assert set(view.COLUMN_HELP) == set(fields)
        assert all(view.COLUMN_HELP[key].strip() != spec.label for key, spec in fields.items())
        assert fields["equity"].label.startswith("Чистый PnL (изменение Equity)")
        assert all(
            "на конец периода" in fields[key].label
            for key in view.SPOT_BALANCES
            if key != "base_cost_free"
        )
        assert "максимум за период" in fields["base_cost_free_max"].label
        assert "base_cost_free" not in fields
    assert "10%" in view.COLUMN_HELP["hit_months_pct"]


def test_only_free_balance_peak_uses_period_spent_denominator() -> None:
    row = dict(result(), base_cost_free="0", spent_max="200")
    measured = (T0, Fraction(22, 3))
    assert "base_cost_free" not in view.table_row(row, "pct", measured)
    assert view.table_row(row, "pct", measured)["base_cost_free_max"] == Fraction(11, 3)
    assert view.table_row(row, "usdt", measured)["base_cost_free_max"] == Fraction(22, 3)
    assert view.table_row(row, "pct", (T0, Fraction()))["base_cost_free_max"] == 0
    assert "base_cost_free_max" not in view.table_row(row, "pct")
    assert view.table_row(dict(row, spent_max="0"), "pct", measured)["base_cost_free_max"] is None


@pytest.mark.parametrize("metric", ["spent", "equity", "rp"])
def test_interval_chart_preserves_close_and_excursion(metric: str) -> None:
    hour = 3_600_000
    end = T0 + 2 * hour + 60_000
    bars = [(T0, 50, 150, 0, 0), (T0 + 2 * hour, 10, 15, 0, 12)]
    spec = view.period_chart(bars, metric, Fraction(150), "pct", T0, end, hour).to_dict()
    points = [p for p in next(iter(spec["datasets"].values())) if p.get("H") is not None]
    assert [(p["C"], p["L"], p["H"]) for p in points] == [(0, 0, 100), (8, 0, 10)]
    assert [p["utc"] for p in points] == [
        "2025-11-01 00:00 — 2025-11-01 01:00",
        "2025-11-01 02:00 — 2025-11-01 02:01",
    ]
    assert points[0]["segment"] != points[1]["segment"]
    layers = {layer["mark"]["type"]: layer for layer in spec["layer"] if "y" in layer["encoding"]}
    (zoom,) = (p for p in spec["params"] if p.get("bind") == "scales")
    assert zoom["bind"] == "scales"
    assert zoom["select"] == {"type": "interval", "encodings": ["x"]}
    assert all(layer["mark"]["clip"] for layer in layers.values())
    assert layers["line"]["mark"]["interpolate"] == "step-after"
    assert layers["line"]["encoding"]["y"]["field"] == "C"
    assert layers["rule"]["encoding"]["y"]["field"] == "L"
    assert layers["rule"]["encoding"]["y2"]["field"] == "H"
    assert {
        layer["encoding"]["y"]["field"]
        for layer in spec["layer"]
        if layer["mark"]["type"] == "tick"
    } == {"H", "L"}


def test_monthly_pnl_uses_monthly_peak_and_reconciles_to_period_total() -> None:
    rows = [
        {
            "month": month,
            "peak_spent": peak,
            "total_pnl": net,
            "complete_month": True,
        }
        for month, peak, net in [
            ("2025-11", "10", "1"),
            ("2025-12", "80", "3"),
            ("2026-01", "20", "-2"),
        ]
    ]
    frame = view.month_frame(rows, {"total_pnl": "2"}, "pct")
    assert list(frame["Чистый PnL, %"]) == [10, 3.75, -10]
    with pytest.raises(ValueError, match="Сумма месячного PnL"):
        view.month_frame(rows, {"total_pnl": "3"}, "pct")


def test_interval_pnl_includes_boundary_jump_and_intrahour_extrema() -> None:
    h = results_accounting.HOUR
    # The first net mark already includes the initial BUY commission.
    bars = [
        (T0, (("-1/7", "3", "-1", "1/7"),)),
        (T0 + h, (("2/7", "8/7", "-6/7", "-2/7"),)),
        (T0 + 2 * h, (("1", "4", "0", "1"),)),
    ]
    whole = view.pnl_changes(bars, T0, T0, T0 + 3 * h, h)
    assert whole[0] == (T0, Fraction(-1, 7), 3, -1, Fraction(1, 7))
    assert sum(b[-1] for b in whole) == 1
    window = view.pnl_changes(bars, T0, T0 + h, T0 + 2 * h, h)
    assert window == [(T0 + h, Fraction(1, 7), 1, -1, Fraction(-3, 7))]
    assert view.pnl_changes(bars[1:], T0, T0 + h, T0 + 2 * h, h) == []
    assert view.pnl_changes(bars[::2], T0, T0, T0 + 3 * h, h) == whole[:1]
    graph = view.period_chart(window, "pnl_change", Fraction(50), "pct", T0 + h, T0 + 2 * h, h)
    spec = graph.to_dict()
    assert spec["layer"][0]["mark"]["type"] == "bar"
    assert spec["layer"][0]["encoding"]["y2"]["datum"] == 0
    (point,) = next(iter(spec["datasets"].values()))
    assert point["L"] == -2 and point["H"] == 2
    assert point["C"] == -6 / 7
    assert point["utc"] == "2025-11-01 01:00 — 2025-11-01 02:00"


@pytest.mark.parametrize("units", ["pct", "usdt"])
def test_monthly_chart_shows_net_pnl_and_percentage_target(
    monkeypatch: pytest.MonkeyPatch, units: str
) -> None:
    first = FixturePublication().months()[0]
    second = dict(first, month="2025-12", total_pnl="-4", peak_spent="20")
    final = dict(first, month="2026-01", total_pnl="0", peak_spent="0", complete_month=False)
    rows = [
        dict(first, total_pnl="1", peak_spent="8"),
        second,
        final,
    ]
    total = {"total_pnl": "-3"}
    specs: list[dict[str, Any]] = []
    monkeypatch.setattr(st, "altair_chart", lambda chart, **kwargs: specs.append(chart.to_dict()))
    view.monthly_results({"ohlc": (rows, total), "olhc": (rows, total)}, units)
    (first_chart,) = specs
    layers = first_chart.get("layer", [first_chart])
    bars = next(layer for layer in layers if layer["mark"]["type"] == "bar")
    field = bars["encoding"]["y"]["field"]
    assert "PnL" in field and bars["encoding"]["xOffset"]["field"] == "Порядок цен"
    data = next(records for records in first_chart["datasets"].values() if field in records[0])
    values_by_month = {r["Месяц UTC"]: r[field] for r in data}
    assert values_by_month == {
        "2025-11": 12.5 if units == "pct" else 1,
        "2025-12": -20 if units == "pct" else -4,
        "2026-01": None if units == "pct" else 0,
    }
    assert any(not r["Полный месяц"] for r in data)
    rules = [
        layer for layer in layers if layer["mark"]["type"] == "rule" and "y" in layer["encoding"]
    ]
    levels = {
        first_chart["datasets"][rule["data"]["name"]][0][rule["encoding"]["y"]["field"]]
        for rule in rules
    }
    assert levels == ({0, 10} if units == "pct" else {0})


class FixturePublication:
    def __init__(self) -> None:
        self.ordinals = {"shortlist": {"fixture-1": 0}}
        self.manifest = {
            "historical_records": {"overall": 35_363_567, "history": 70_628_589},
            "window_utc_ms": {
                "overall": [T0, T0 + 30 * DAY],
                "history": [T0 - 366 * DAY, T0 + 30 * DAY],
            },
            "venues": ["okx"],
            "roster": [dict(venue="okx", symbol="BTC/USDT", first_ms=T0, last_ms=T0 + 30 * DAY)],
        }
        self.requests: list[tuple[Any, ...]] = []

    def rows(self, *selection: str) -> list[dict[str, Any]]:
        self.requests.append(selection)
        return [result()]

    def row(self, *selection: str) -> dict[str, Any]:
        self.requests.append(selection)
        return result()

    def months(self, *selection: str) -> list[dict[str, Any]]:
        self.requests.append(selection)
        return [
            dict(
                month="2025-11",
                total_pnl="2/1",
                peak_spent="100/1",
                complete_month=True,
                spent="75/1",
                fees="1/1",
                realized_gross="7/1",
                sharpe="0",
                sortino=None,
            )
        ]

    def bars(self, *selection: Any) -> list[tuple[Any, ...]]:
        self.requests.append(selection)
        return [(T0, *BALANCE_BARS[selection[5]])]

    def metric_bars(self, *selection: Any) -> list[tuple[Any, ...]]:
        self.requests.append(selection)
        return [(T0, tuple(BALANCE_BARS[k] for k in selection[5]))]

    ready = True
    sha256 = "fixture-publication"

    def has_bars(self, *_: str) -> bool:
        return self.ready


@pytest.fixture
def streamlit_local_socket() -> None:
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)


@pytest.mark.usefixtures("streamlit_local_socket")
def test_hourly_zoom_keeps_every_interval_without_rereading_the_month() -> None:
    class HourlyPublication(FixturePublication):
        sha256 = "hourly-window"

        def metric_bars(self, *selection: Any) -> list[tuple[Any, ...]]:
            self.requests.append(selection)
            values = tuple(BALANCE_BARS[k] for k in selection[5])
            return [(T0 + i * 3_600_000, values) for i in range(48)]

    pub = HourlyPublication()
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from scripts.results_accounting_view import financial_charts\n"
        "financial_charts(st.session_state.pub, 'shortlist', 'overall', 'olhc', "
        "'okx', 'fixture-1', st.session_state.summary, 'usdt')"
    )
    app.session_state["pub"] = pub
    app.session_state["summary"] = result()
    app.run(timeout=10)
    day = next(s for s in app.selectbox if s.label == "День (UTC)")
    assert day.options == ["Все дни", "01.11.2025", "02.11.2025"]
    day.set_value(T0 // DAY + 1).run(timeout=10)
    assert not app.exception and not app.error
    assert len(pub.requests) == 1
    charts = app.get("vega_lite_chart")
    assert len(charts) == 9
    assert json.loads(charts[0].proto.spec)["title"] == view.MONEY["rp"]
    for chart in charts:
        (dataset,) = chart.proto.datasets
        data = convert_arrow_bytes_to_pandas_df(dataset.data.data)
        intervals = data.loc[data["H"].notna(), "utc"].tolist()
        assert len(intervals) == 24
        assert intervals[0] == "2025-11-02 00:00 — 2025-11-02 01:00"
        assert intervals[-1] == "2025-11-02 23:00 — 2025-11-03 00:00"


@pytest.mark.usefixtures("streamlit_local_socket")
@pytest.mark.parametrize("group,units", [("shortlist", "pct"), ("matrix", "usdt")])
def test_all_balance_charts_show_their_own_series_from_one_read(group: str, units: str) -> None:
    pub = FixturePublication()
    pub.sha256 = f"nine-metrics-{group}"
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from scripts.results_accounting_view import financial_charts\n"
        "financial_charts(st.session_state.pub, st.session_state.group, 'overall', 'olhc', "
        "'okx', 'fixture-1', st.session_state.summary, st.session_state.units)"
    )
    app.session_state["pub"] = pub
    app.session_state["group"] = group
    app.session_state["units"] = units
    app.session_state["summary"] = dict(result(), spent_max="200")
    for interval in ("hour", "day", "month"):
        if interval != "hour":
            app.selectbox(key="accounting_frame").set_value(interval)
        app.run(timeout=10)
        assert not app.exception and not app.error
        assert app.selectbox(key="accounting_frame").value == interval
        calls = [
            call for call in pub.requests if call[6] == ("day" if interval == "month" else interval)
        ]
        assert len(calls) == 1
        (selection,) = calls
        assert selection[:5] == (group, "overall", "olhc", "okx", "fixture-1")
        assert len(selection[5]) == 9 and set(selection[5]) == set(BALANCE_BARS)
        charts = app.get("vega_lite_chart")
        assert len(charts) == 9
        plotted = {json.loads(chart.proto.spec)["title"]: chart for chart in charts}
        assert len(plotted) == len(BALANCE_BARS)
        for key, (_, high, low, close) in BALANCE_BARS.items():
            label = view.MONEY[key]
            if key == "base_cost_free":
                bucket = {"hour": "час", "day": "день", "month": "месяц"}[interval]
                label = f"base_cost_free · максимум за {bucket}"
            chart = plotted[label]
            (dataset,) = chart.proto.datasets
            points = convert_arrow_bytes_to_pandas_df(dataset.data.data)
            observed = points.loc[points["H"].notna()].iloc[0]
            scale = 0.5 if units == "pct" else 1
            if key == "base_cost_free":
                assert {"O", "L", "C"}.isdisjoint(points.columns)
                assert observed["H"] == high * scale
                continue
            assert (observed["L"], observed["H"], observed["C"]) == (
                low * scale,
                high * scale,
                close * scale,
            )


@pytest.mark.usefixtures("streamlit_local_socket")
def test_shortlist_shows_only_peak_and_migrates_previously_selected_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import results_shortlist, results_viewer

    from .test_results_shortlist_detail import study

    manifest = tmp_path / "publication.json"
    manifest.write_text("{}")
    shortlist = tmp_path / "shortlist.bin"
    shortlist.touch()
    pub = FixturePublication()
    pub.manifest["shortlist_sha256"] = "fixture-shortlist"
    profile = dict(study(), id="fixture-1")
    row = dict(result(), base_cost_free="0", spent_max="200")
    monkeypatch.setattr(pub, "rows", lambda *_: [row])
    monkeypatch.setattr(results_accounting, "open_publication", lambda _: pub)
    monkeypatch.setenv("GRID_RESULTS_ACCOUNTING", str(manifest))
    monkeypatch.setenv("GRID_RESULTS_SHORTLIST", str(shortlist))
    monkeypatch.setattr(
        results_shortlist, "load", lambda *_: {"rows": [profile], "control_id": profile["id"]}
    )

    def peaks(_pub: Any, period: str, order: str, scope: str) -> dict[str, tuple[int, Fraction]]:
        assert period == "overall" and order == "olhc" and scope == "total"
        return {"fixture-1": (T0, Fraction(44))}

    monkeypatch.setattr(results_accounting, "base_free_peaks", peaks)
    page = AppTest.from_file(str(results_viewer.__file__))
    page.query_params["group"] = "shortlist"
    page.session_state["visible_columns"] = ["base_cost_free", "rp", "base_cost_free_max"]
    page.run(timeout=15)
    for units, expected in (("pct", 22), ("usdt", 44)):
        if units == "usdt":
            page.selectbox(key="acc_units").set_value(units).run()
        assert not page.exception and not page.error
        table = page.dataframe[-1].value
        assert list(table.columns) == ["id", "rp_30d", "role", "base_cost_free_max", "rp"]
        assert table.iloc[0]["base_cost_free_max"] == expected
        assert "base_cost_free" not in page.multiselect(key="visible_columns").value


@pytest.mark.usefixtures("streamlit_local_socket")
def test_accounting_home_combines_groups_and_keeps_average_rp_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import results_viewer

    manifest = tmp_path / "publication.json"
    manifest.write_text("{}")
    pub = FixturePublication()
    row = result()
    matrix = [dict(row, config_id=f"matrix-{i:03}", rp_30d="3") for i in range(250)]
    shortlist = [dict(row, config_id="shortlist-1", rp_30d="6")]
    monkeypatch.setattr(
        pub, "rows", lambda group, *_: {"matrix": matrix, "shortlist": shortlist}[group]
    )
    monkeypatch.setattr(results_accounting, "open_publication", lambda _: pub)
    monkeypatch.setattr(results_accounting, "matrix_peak_jobs", lambda *_: ())
    monkeypatch.setattr(results_accounting, "base_free_peaks", lambda *_: {})
    monkeypatch.setenv("GRID_RESULTS_ACCOUNTING", str(manifest))

    page = AppTest.from_file(str(results_viewer.__file__)).run(timeout=15)
    assert not page.exception and not page.error
    assert page.selectbox(key="acc_group").value == "all"
    assert any("251 из 251" in node.value for node in page.caption)
    first = page.dataframe[-1].value
    assert list(first.columns[:2]) == ["id", "rp_30d"] and len(first) == 250
    page.number_input(key="accounting_table_page").set_value(2).run()
    assert page.dataframe[-1].value[["id", "rp_30d"]].values.tolist() == [["shortlist-1", 6]]

    page.number_input(key="accounting_table_page").set_value(1)
    page.selectbox(key="sort_column").set_value("rp_30d")
    page.checkbox(key="sort_descending").check()
    page.multiselect(key="visible_columns").set_value(["rp"]).run()
    assert list(page.dataframe[-1].value.columns) == ["id", "rp_30d", "rp"]
    assert page.dataframe[-1].value.iloc[0]["id"] == "shortlist-1"


@pytest.mark.usefixtures("streamlit_local_socket")
def test_leader_home_uses_detail_layout_and_calendar_month_rp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import results_viewer

    path = tmp_path / "publication.json"
    path.write_text("{}")
    pub = FixturePublication()
    cid = "rp-ad1cc008c1d34dc963b0"
    pub.ordinals = {"shortlist": {cid: 0}}
    pub.manifest.update(
        leader_parameters={"id": cid, "step_pct": "9.5", "grid_depth_pct": "60"},
        execution_model="limit_orders_v1",
        crossing_policy="distinct_float32",
        window_utc_ms={"overall": [T0, T0 + 365 * DAY]},
    )

    def row(group: str, period: str, order: str, scope: str, config: str) -> dict[str, Any]:
        assert (group, period, config) == ("shortlist", "overall", cid)
        pub.requests.append((group, period, order, scope, config))
        return dict(
            result(),
            config_id=cid,
            open_positions=7,
            end_ms=T0 + 365 * DAY,
            spent_max="200",
            rp={"ohlc": "173.76", "olhc": "174.96"}[order],
            max_drawdown={"ohlc": "29.12", "olhc": "40.98"}[order],
        )

    monkeypatch.setattr(pub, "row", row)
    monkeypatch.setattr(results_accounting, "Publication", lambda _: pub)
    monkeypatch.setattr(results_accounting, "base_free_peak", lambda *_: (T0, Fraction(44)))
    monkeypatch.setenv("GRID_RESULTS_HOME", str(path))
    monkeypatch.setenv("GRID_RESULTS_HOME_SHA256", sha256(path.read_bytes()).hexdigest())
    page = AppTest.from_file(str(results_viewer.__file__)).run(timeout=15)

    assert not page.exception and not page.error
    assert [(m.label, m.value) for m in page.metric] == [
        ("O→H→L→C", "7,24%"),
        ("O→L→H→C", "7,29%"),
        ("O→H→L→C", "14,56%"),
        ("O→L→H→C", "20,49%"),
        ("O→H→L→C", "—"),
        ("O→L→H→C", "—"),
    ]
    assert any(head.value == f"Конфигурация {cid}" for head in page.subheader)
    assert any(head.value == "Динамика балансов и результатов" for head in page.subheader)
    charts = [json.loads(chart.proto.spec) for chart in page.get("vega_lite_chart")]
    assert len(charts) == 9
    assert all("PnL" not in h.value for h in page.subheader)
    assert not any("Сравнить оба порядка цен по месяцам" in c.label for c in page.checkbox)
    assert [chart["title"] for chart in charts[:4]] == [
        "Результат всех закрытий (RP)",
        "Изменение Equity",
        view.MONEY["spent"],
        view.MONEY["quote_total"],
    ]
    assert all(not table.proto.id.endswith("main_results_dataframe") for table in page.dataframe)
    assert all("Месяц UTC" not in table.value.columns for table in page.dataframe)
    assert not page.multiselect
    selector = next(widget for widget in page.selectbox if widget.label == "Порядок цен")
    selector.set_value("olhc").run(timeout=15)
    assert not page.exception and not page.error
    assert any(c[2] == "olhc" and len(c) == 9 for c in pub.requests)
    page.radio(key="viewer_display_units").set_value("usdt").run()
    assert page.query_params["units"] == "usdt"
    assert [x.value for x in page.metric] == [
        "14,48 USDT",
        "14,58 USDT",
        "29,12 USDT",
        "40,98 USDT",
        "—",
        "—",
    ]
    assert not page.exception and not page.error
    charts = [json.loads(chart.proto.spec) for chart in page.get("vega_lite_chart")]
    assert all("PnL" not in x["title"] for x in charts)
    for chart in charts:
        assert any(
            layer.get("encoding", {}).get("y", {}).get("title") == "USDT"
            for layer in chart.get("layer", [chart])
        )
    data = next(df.value for df in page.dataframe if "Показатель" in df.value).set_index(
        "Показатель"
    )
    assert data.loc["spent", "Значение, USDT"] == 75
    assert data.loc["base_cost_free", "Значение, USDT"] == 44
    page.radio(key="viewer_display_units").set_value("pct").run()
    assert page.metric[0].value == "7,24%" and page.query_params["units"] == "pct"


@pytest.mark.usefixtures("streamlit_local_socket")
def test_s08_comparison_links_and_differences_follow_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import research_sweep as sweep
    from scripts import s08_comparison as s08

    fine = "s06-t16-e08-g04"
    paths = {
        cid: {order: {"rp": rp, "spent_max": peak} for order in s08.ORDERS}
        for cid, (rp, peak) in {s08.CONTROL: ("120", "100"), fine: ("240", "300")}.items()
    }
    sweep.write_json(tmp_path / "current.json", {"study_sha256": "fixture"})
    sweep.write_json(tmp_path / "progress.json", {"phase": "complete", "study_sha256": "fixture"})
    s08.write_report(tmp_path, "fixture", paths, "complete")
    monkeypatch.setenv("GRID_S08_ROOT", str(tmp_path))
    page = AppTest.from_string("from scripts.s08_view import comparison_page\ncomparison_page()")
    page.query_params["units"] = "usdt"
    page.run()
    assert not page.error and not page.exception
    assert page.radio(key="viewer_display_units").value == "usdt"
    table = page.dataframe[0].value.set_index("Конфигурация")
    assert table.loc[fine, "К контролю, USDT · OHLC"] == 10
    assert table.loc[fine, "Средний RP, USDT · OHLC"] == 20
    assert page.get("link_button")[0].proto.url.endswith("?units=usdt")
    page.radio(key="viewer_display_units").set_value("pct").run()
    table = page.dataframe[0].value.set_index("Конфигурация")
    assert table.loc[fine, "К контролю, п. п. · OHLC"] == pytest.approx(-10 / 3)
    assert table.loc[fine, "Средний RP, % · OHLC"] == pytest.approx(20 / 3)
    assert list(table.index) == [s08.CONTROL, fine]
    assert page.get("link_button")[0].proto.url.endswith("/" + s08.CONTROL)


@pytest.mark.usefixtures("streamlit_local_socket")
def test_accounting_table_deep_link_units_and_charts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import results_viewer

    app_path = Path(results_viewer.__file__)
    manifest = tmp_path / "publication.json"
    manifest.write_text("{}")
    pub = FixturePublication()
    monkeypatch.setattr(results_accounting, "open_publication", lambda path: pub)

    def free_peak(
        _pub: Any, group: str, period: str, order: str, scope: str, cid: str
    ) -> tuple[int, Fraction] | None:
        assert group == "matrix" and scope == "okx" and cid == "fixture-1"
        return (T0, Fraction(44)) if pub.ready else None

    monkeypatch.setattr(results_accounting, "base_free_peak", free_peak)
    monkeypatch.setattr(
        results_accounting, "matrix_peak_jobs", lambda *_: ("fixture-1",) if pub.ready else ()
    )
    monkeypatch.setattr(
        results_accounting, "base_free_peaks", lambda *_: pytest.fail("Scanned the matrix")
    )
    monkeypatch.setenv("GRID_RESULTS_ACCOUNTING", str(manifest))
    page = AppTest.from_file(str(app_path))
    page.query_params.update(
        group="matrix", order="olhc", period="overall", scope="okx", units="usdt"
    )
    pub.ready = False
    page.run(timeout=10)
    assert not page.exception and not page.error
    assert page.dataframe[-1].value["base_cost_free_max"].isna().all()
    pub.ready = True
    page.run(timeout=10)
    assert not page.exception and not page.error
    assert ("matrix", "overall", "olhc", "okx") in pub.requests
    assert page.dataframe[-1].value.iloc[0]["rp"] == 6
    assert list(page.dataframe[-1].value.columns)[1:8] == ["rp_30d", *view.profit_columns("usdt")]
    assert page.dataframe[-1].value.iloc[0]["profit_closed"] == 12
    assert (set(BALANCE_BARS) - {"base_cost_free"}) <= set(page.dataframe[-1].value.columns)
    assert "max_drawdown" in page.dataframe[-1].value.columns
    assert {"total_pnl", "spent_max", "rp_30d_pct_max"}.isdisjoint(page.dataframe[-1].value.columns)
    assert "base_cost_free" not in page.dataframe[-1].value.columns
    assert page.dataframe[-1].value.iloc[0]["base_cost_free_max"] == 44
    page.selectbox(key="acc_period").set_value("history").run()
    assert not page.exception and page.query_params["period"] == "history"
    page.selectbox(key="acc_units").set_value("pct").run()
    assert list(page.dataframe[-1].value.columns)[1:7] == ["rp_30d", *view.profit_columns("pct")]
    assert "profit_30d" not in page.dataframe[-1].value.columns
    page.multiselect(key="visible_columns").set_value(["rp", "profit_30d_pct_median"]).run()
    page.selectbox(key="acc_units").set_value("usdt").run()
    assert list(page.dataframe[-1].value.columns) == ["id", "rp_30d", "rp", "profit_30d_pct_median"]
    page.query_params["config"] = "fixture-1"
    page.run()
    assert not page.exception and not page.error
    charts = page.get("vega_lite_chart")
    assert all("PnL" not in json.loads(c.proto.spec)["title"] for c in charts)
    assert len(charts) == 9
    assert ("matrix", "history", "olhc", "okx", "fixture-1") in pub.requests
    page.selectbox(key="accounting_frame").set_value("hour").run()
    page.selectbox(key="acc_units").set_value("pct").run()
    assert not page.exception and not page.error
    assert page.query_params["config"] == "fixture-1" and page.query_params["units"] == "pct"
    financial_table = next(df.value for df in page.dataframe if "rp_30d_pct_mean" in df.value)
    assert financial_table.iloc[0]["rp_30d_pct_mean"] == 24
    assert financial_table.iloc[0]["profit_30d_pct_mean"] == 48
    details = next(df.value for df in page.dataframe if "Показатель" in df.value)
    (free_row,) = details[details["Показатель"] == "base_cost_free"].to_dict("records")
    assert free_row["Срез"] == "Максимум за период" and free_row["Значение, % от пика spent"] == 44
    assert any("01.11.2025 00:00 — 01.11.2025 01:00 UTC" in node.value for node in page.caption)
    assert "profit_30d" not in financial_table.columns
    assert all("profit factor" not in node.value.lower() for node in page.caption)
    assert {"accounting_compare_balances", "accounting_ohlc"}.isdisjoint(
        checkbox.key for checkbox in page.checkbox
    )
    assert all(widget.key != "accounting_raw_metric" for widget in page.selectbox)
    specs = [json.loads(chart.proto.spec) for chart in page.get("vega_lite_chart")]
    assert specs[3]["title"] == view.MONEY["quote_total"]
    assert all(spec.get("title") != "Рыночная стоимость монет" for spec in specs)
    reads = [r for r in pub.requests if len(r) == 9 and r[6] == "hour"]
    assert len(reads) == 1  # Both unit displays use the same verified block.

    # An unpublished matrix chart is created only after explicit confirmation.
    from scripts import results_accounting_jobs as jobs

    pub.ready = False
    submitted: list[tuple[Any, ...]] = []
    monkeypatch.setattr(jobs, "status", lambda *_: {"status": "NOT_STARTED"})
    monkeypatch.setattr(jobs, "request", lambda *args: submitted.append(args))
    page.run()
    ending_balances = next(df.value for df in page.dataframe if "Показатель" in df.value)
    assert any(
        "Максимум base_cost_free появится после подробного расчёта" in node.value
        for node in page.caption
    )
    balances = ending_balances.set_index("Показатель")
    amounts = balances["Значение, % от пика spent"]
    expected = {
        k: bar[-1] for k, bar in BALANCE_BARS.items() if k not in ("equity", "rp", "base_cost_free")
    }
    assert amounts.dropna().to_dict() == expected
    assert balances.loc["base_cost_free", "Срез"] == "Максимум за период"
    page.button(key="accounting_request").click().run()
    page.button(key="accounting_cancel").click().run()
    assert not submitted and not page.exception and not page.error
    page.button(key="accounting_request").click().run()
    page.button(key="accounting_confirm").click().run()
    assert len(submitted) == 1 and submitted[0][1:] == ("history", "olhc", "fixture-1")

    # The engine advertises all audited records even on a one-year replay.
    monkeypatch.setattr(
        jobs,
        "status",
        lambda *_: {
            "status": "RUNNING",
            "progress": {"processed_records": 35_363_567, "input_records": 70_628_589},
        },
    )
    page.query_params.update(period="overall")
    page.run()
    (progress,) = page.get("progress")
    assert progress.proto.value == 100 and "35,363,567 / 35,363,567" in progress.proto.text

    # A fresh matrix link opens the original path; explicit scenario links stay in force.
    del page.query_params["config"]
    del page.query_params["order"]
    page.run()
    assert not page.exception and page.selectbox(key="acc_order").value == "ohlc"
