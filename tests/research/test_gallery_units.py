from __future__ import annotations

import sqlite3
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from scripts.build_results_gallery import finish, scope_card
from scripts.results_gallery import (
    GRAPH_FIELDS,
    MONEY_FIELDS,
    Gallery,
    Writer,
    decode_curve,
    decode_money_curve,
    encode_curve,
    encode_money_curve,
)
from scripts.results_gallery_archived import archived
from scripts.results_gallery_funded import nav_card


def test_denominator_codec_has_no_precision_floor_or_percentage_fallback() -> None:
    n = F(-(2**100), 5**89)
    rows = [(1, [n, F(0), *([None] * (len(MONEY_FIELDS) - 2))])]
    packed = encode_money_curve(rows)
    assert packed is not None
    (v,) = decode_money_curve(packed)
    assert v["pnl"] == str(n) and v["rp"] == "0"
    assert v["spent"] is None and v["buys"] is None
    assert encode_money_curve([(1, [None] * len(MONEY_FIELDS))]) is None
    with pytest.raises(ValueError, match="scale"):
        decode_money_curve(dict(packed, money_v1=[0]))


def test_exact_money_sort_ascending_descending_and_null_last(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    w = Writer(stage)
    src = tmp_path / "source"
    src.write_bytes(b"fixture")
    w.source("s", src)
    curve = w.blob(encode_curve([(1, [1.0, *([None] * (len(GRAPH_FIELDS) - 1))])]))
    n = 10**45
    # Both money results round to the same binary64 value. Alphabetical ID favours x0.
    for cid, amount, pct in (("x0", str(n + 1), 3.0), ("x1", str(n), 4.0), ("x2", None, 5.0)):
        stats = {} if amount is None else {"monthly_rp_usdt": amount, "total_pnl": amount}
        w.add(
            "s",
            f"run/{cid}",
            "id",
            "1",
            "ohlc",
            1,
            dict(scopes={"total": dict(curve=curve, stats=stats)}),
            rp=pct,
            pnl=pct,
        )
    w.close()
    catalog = tmp_path / "catalog"
    finish(stage, None, catalog)
    g = Gallery(catalog / "current.json")
    with closing(g.connect()) as db:
        for metric in ("pnl", "rp"):
            for desc, expected in ((True, ["x0", "x1", "x2"]), (False, ["x1", "x0", "x2"])):
                _, pg = g.page(db, "", {}, metric, units="usdt", descending=desc)
                assert [r["scenario"].removeprefix("run/") for r in pg] == expected
                assert pg[-1][metric + "_usdt"] is None
            _, pg = g.page(db, "", {}, metric, units="pct", descending=True)
            assert pg[0]["scenario"] == "run/x2"
        with pytest.raises(ValueError, match="invalid page"):
            g.page(db, "", {}, "rp", units="unrecognized")


def test_archived_percent_and_usdt_are_independent(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    w = Writer(stage)
    src = tmp_path / "test" / "source"
    src.parent.mkdir()
    src.write_text("{}")
    # Two published percentages, total PnL only. Month denominators are unknown.
    rows = [dict(ms=1730419200000, pnl_pct="3"), dict(ms=1733011200000, pnl_pct="-6")]
    archived(
        w, src, tmp_path, "p", "id", "ohlc", 1, rows, stats=dict(total_pnl="-18", spent_max="50")
    )
    w.close()
    finish(stage, None, tmp_path / "cat")
    g = Gallery(tmp_path / "cat" / "current.json")
    with closing(g.connect()) as db:
        _, pg = g.page(db, "", {}, "pnl", units="usdt")
        assert pg[0]["pnl_usdt"] == -18 and pg[0]["pnl"] == -36
        assert g.blob(db, pg[0]["card"])["scopes"]["total"]["money_curve"] is None


def test_scope_money_uses_actual_month_amounts_and_zero_capital(tmp_path: Path) -> None:
    w = Writer(tmp_path)
    t = dict(
        capital="100",
        spent_max="20",
        spent="0",
        total_pnl="2",
        rp="2",
        base_cost_total="0",
        quote_total="102",
        quote_used="0",
        end_ms=3,
        buy_count=2,
        sell_count=1,
    )
    # Month 2 has a different peak. The monetary numerator of each PnL is direct.
    months = [
        [1, 2, True, "-0.02", "10", "10", "0.02", "0", None, None, "", "", 1, 0],
        [
            2,
            3,
            True,
            "2.02",
            "20",
            "0",
            str(F(1040, 499) - F("2.02")),
            str(F(1040, 499)),
            None,
            None,
            "",
            "",
            1,
            1,
        ],
    ]
    sc = scope_card(w, t, months, {})
    assert sc["stats"]["monthly_rp_usdt"] == "1"
    empty = dict(
        t,
        capital="25",
        spent_max="0",
        rp="0",
        total_pnl="0",
        quote_total="25",
        buy_count=0,
        sell_count=0,
    )
    z = [[1, 3, True, "0", "0", "0", "0", "0", None, None, "", "", 0, 0]]
    zero = scope_card(w, empty, z, {})
    assert zero["stats"]["monthly_rp_usdt"] == "0" and "monthly_rp_pct" not in zero["stats"]
    w.finish()
    g = Gallery.__new__(Gallery)
    g.parts = [tmp_path / "cards.bin"]
    g.starts = [0]
    g.directory = tmp_path
    with closing(g.connect()) as db:
        exact = decode_money_curve(g.blob(db, sc["money_curve"]))
        rel = decode_curve(g.blob(db, sc["curve"]))
        assert [r["pnl"] for r in rel] == [-0.2, 10.1]
        assert [F(r["pnl"]) for r in exact] == [F("-0.02"), F("2.02")]
        assert [F(r["quote_total"]) for r in exact] == [F("89.98"), F("102")]
        (raw,) = decode_money_curve(g.blob(db, zero["money_curve"]))
        (pct,) = decode_curve(g.blob(db, zero["curve"]))
        assert raw["quote_total"] == "25" and raw["spent"] == "0"
        assert pct["quote_total"] is None and pct["spent"] is None


def test_legacy_money_sort_returns_only_unknowns() -> None:
    with TemporaryDirectory() as td:
        p = Path(td)
        db = sqlite3.connect(p / "index.sqlite")
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE cases(cid TEXT, uid TEXT, rp REAL, pnl REAL)")
        db.execute("INSERT INTO cases VALUES('old','v1',4,2)")
        _, rows = Gallery.__new__(Gallery).page(db, "", {}, "rp", units="usdt")
        db.close()
        assert rows[0]["rp_usdt"] is None and rows[0]["pnl_usdt"] is None
        assert rows[0]["rp"] == 4


def test_funded_pnl_requires_complete_published_amounts(tmp_path: Path) -> None:
    w = Writer(tmp_path)
    observed = [dict(net_nav="100", cash_benchmark="100", timestamp_ms=t) for t in (10, 99)]
    monthly = [
        dict(
            start_ms=10,
            end_ms_exclusive=100,
            month_utc="2024-11",
            net_return_pct="2",
            net_pnl_usdt="2",
            buy_fills=0,
            sell_fills=0,
        )
    ]
    for cid, end, report in (
        ("complete", 100, monthly),
        ("partial", 105, monthly),
        ("percent", 100, []),
    ):
        assert nav_card(
            w,
            "s",
            cid,
            "m",
            "total",
            10,
            end,
            observed,
            report,
            {},
            {},
            1,
            observations_from_percent=cid == "percent",
        )
    w.finish()
    g = Gallery.__new__(Gallery)
    g.parts = [tmp_path / "cards.bin"]
    g.starts = [0]
    g.directory = tmp_path
    with closing(g.connect()) as db:
        results = {
            row[0]: g.blob(db, row[1])["scopes"]["total"]
            for row in db.execute("SELECT cid,card FROM cases")
        }
        assert results["complete"]["stats"]["total_pnl"] == "2"
        assert "total_pnl" not in results["partial"]["stats"]
        assert all("monthly_rp_usdt" not in v["stats"] for v in results.values())
        assert results["percent"]["observed_equity_money"] is None
        assert results["percent"]["money_curve"] is None
