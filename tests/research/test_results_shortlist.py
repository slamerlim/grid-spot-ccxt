from __future__ import annotations

import hashlib
import zlib
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest
import pytest_socket
from streamlit.testing.v1 import AppTest

from scripts import results_shortlist as shortlist
from scripts.build_results_shortlist import ORDERS, score

from .test_results_shortlist_detail import study


def test_rank_uses_both_paths_strict_threshold_and_smaller_year_pnl() -> None:
    def track(changes: list[int]) -> tuple[tuple[Fraction, Fraction], ...]:
        return tuple((Fraction(n), Fraction(100)) for n in changes)

    first = [11, 10, -1, *([0] * 9)]
    second = [10, 11, 3, *([0] * 9)]
    assert score(track(first + second)) == (2, 0, Fraction(20))
    second[0] = 11
    assert score(track(first + second)) == (2, 1, Fraction(20))


def test_shortlist_ids_roles_and_monthly_metrics(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = []
    for i in range(1, 11):
        observation: list[dict[str, Any]] = [
            {
                "month": "2026-01",
                "net_usdt": "1/2",
                "peak_spent_usdt": "5",
                "return_pct": "10",
                "complete_month": True,
            },
            {
                "month": "2026-02",
                "net_usdt": "-2",
                "peak_spent_usdt": "2",
                "return_pct": "-100",
                "complete_month": False,
            },
        ]
        observation.append(
            {
                "month": "2026-03",
                "net_usdt": "0",
                "peak_spent_usdt": "0",
                "return_pct": None,
                "complete_month": True,
            }
        )
        rows.append(
            dict(
                rank=i,
                id=f"config-{i}",
                parameters={},
                overall={"total": {o: {"return_pct": "-30", "sharpe": "0.125"} for o in ORDERS}},
                monthly={"total": {o: observation for o in ORDERS}},
            )
        )
    doc: dict[str, Any] = {
        "schema": "grid-results-shortlist-v1",
        "window": ["2026-01", "2026-03"],
        "control_id": "config-3",
        "rows": rows,
    }
    p = tmp_path / "top10.bin"

    def publish() -> str:
        blob = zlib.compress(msgpack.packb(doc))
        p.write_bytes(blob)
        return hashlib.sha256(blob).hexdigest()

    digest = publish()
    parsed = shortlist.load(p, digest)
    table = shortlist.table_rows(parsed, "total", "overall")
    assert [r["role"] for r in table[:3]] == ["Лидер", "", "Контроль"]
    assert len(table) == 10
    assert table[0]["return_olhc"] == -30
    assert table[0]["sharpe_olhc"] == Fraction(1, 8)
    assert table[0]["sortino_ohlc"] is None
    assert set(table[0]) == set(shortlist.BY_KEY)
    assert not any("USDT" in c.label.upper() for c in shortlist.COLUMNS)
    assert not any("profit_factor" in key for key in table[0])
    assert table[0]["median_ohlc"] == 10
    assert table[0]["positive_months_pct"] == 50 and table[0]["hit_months_pct"] == 0
    assert shortlist.table_rows(doc, "total", "2026-01")[0]["return_olhc"] == 10
    assert shortlist.table_rows(doc, "total", "2026-02")[0]["return_olhc"] == -100
    assert shortlist.table_rows(doc, "total", "2026-03")[0]["return_ohlc"] is None
    assert shortlist.table_rows(doc, "total", "2025-01")[0]["hit_months_pct"] is None
    doc["control_id"] = "config-1"
    assert shortlist.table_rows(doc, "total", "2026-01")[0]["role"] == "Лидер · Контроль"
    assert shortlist.table_rows(doc, "total", "2026-02")[0]["positive_months_pct"] is None
    with pytest.raises(ValueError, match="сумма"):
        shortlist.load(p, "bad-hash")
    doc["window"] = ["2025-11", "2026-03"]
    with pytest.raises(ValueError, match="Даты"):
        shortlist.load(p, publish())
    doc["window"] = ["2026-01", "2026-03"]
    original = rows[-1]["monthly"]["total"]["ohlc"]
    rows[-1]["monthly"]["total"]["ohlc"] = original[1:]
    with pytest.raises(ValueError, match="Календари"):
        shortlist.load(p, publish())
    rows[-1]["monthly"]["total"]["ohlc"] = original
    rows[-1]["id"] = rows[0]["id"]
    with pytest.raises(ValueError, match="уникальных"):
        shortlist.load(p, publish())


def test_period_route_uses_same_scope_and_dates_in_table_card_and_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)
    rows = [dict(study(), rank=i, id=f"config-{i}") for i in range(1, 11)]
    doc = dict(
        schema="grid-results-shortlist-v1",
        rows=rows,
        window=["2026-01", "2026-03"],
        control_id="config-1",
    )

    def publish(env: str, payload: dict[str, Any]) -> str:
        path = tmp_path / (env + ".bin")
        blob = zlib.compress(msgpack.packb(payload))
        path.write_bytes(blob)
        digest = hashlib.sha256(blob).hexdigest()
        monkeypatch.setenv(env, str(path))
        monkeypatch.setenv(env + "_SHA256", digest)
        return digest

    for row in rows:
        for scope, paths in row["monthly"].items():
            for order, months in paths.items():
                pnl = sum(Fraction(m["net_usdt"]) for m in months)
                peak = max(Fraction(m["peak_spent_usdt"]) for m in months)
                row["overall"][scope][order].update(
                    total_pnl=str(pnl), peak_spent=str(peak), return_pct=str(100 * pnl / peak)
                )
    fresh_sha = publish("GRID_RESULTS_SHORTLIST", doc)
    for row in rows:
        for scope, paths in row["monthly"].items():
            for order, months in paths.items():
                earlier = dict(
                    months[0],
                    month="2025-12",
                    net_usdt="5",
                    peak_spent_usdt="10",
                    return_pct="50",
                    complete_month=True,
                )
                paths[order] = [earlier, *months]
                total = row["overall"][scope][order]
                pnl = Fraction(total["total_pnl"]) + 5
                total.update(total_pnl=str(pnl), peak_spent="10", return_pct=str(10 * pnl))
    history = dict(
        doc,
        window=["2025-12", "2026-03"],
        ranking_publication_sha256=fresh_sha,
        history_start_ms=1764547200000,
        history_end_exclusive_ms=1775001600000,
    )
    publish("GRID_RESULTS_HISTORY", history)
    app = AppTest.from_file(Path(shortlist.__file__).with_name("results_viewer.py"))
    app.session_state["sort_column"] = "profit_factor_olhc"
    app.session_state["visible_columns"] = ["profit_factor_olhc"]
    app.session_state["selected_filters"] = ["profit_factor_ohlc"]
    app.run()
    assert not app.exception
    assert app.selectbox(key="sort_column").value == "rank"
    assert app.multiselect(key="selected_filters").value == []
    assert "return_olhc" in app.multiselect(key="visible_columns").value
    for widget in (*app.selectbox, *app.multiselect):
        assert "profit factor" not in str(widget.options).lower()
    assert app.selectbox(key="shortlist_period").options == [
        "Январь 2026 — март 2026",
        "Вся история",
    ]
    assert app.selectbox(key="shortlist_period").value == "overall"
    app.selectbox(key="shortlist_venue").set_value("gate").run()
    assert app.dataframe[0].value["return_olhc"].tolist() == [50] * 10
    app.selectbox(key="shortlist_period").set_value("history").run()
    assert not app.exception and app.query_params["period"] == "history"
    assert app.dataframe[0].value["return_olhc"].tolist() == [60] * 10
    app.query_params["config"] = "config-1"
    app.run()
    assert not app.exception and not app.selectbox
    assert app.dataframe[0].value["Общий PnL / пик spent, %"].tolist() == [60, 60]
    assert app.dataframe[1].value["Месяц (UTC)"].tolist() == ["2025-12"] * 2 + ["2026-03"] * 2
    assert "scope=gate&amp;period=history" in app.get("html")[0].proto.body
    del app.query_params["config"]
    app.run()
    assert app.selectbox(key="shortlist_venue").value == "gate"
    assert app.selectbox(key="shortlist_period").value == "history"
    app.query_params["period"] = "2026-03"
    app.run()
    assert app.info and app.query_params["period"] == "overall"
    assert app.dataframe[0].value["return_olhc"].tolist() == [50] * 10
    app.query_params["period"] = "2024-01"
    app.run()
    assert app.warning and not app.dataframe and not app.exception
