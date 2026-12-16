from __future__ import annotations

from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts.build_results_gallery import finish
from scripts.results_gallery import GRAPH_FIELDS, Gallery, Writer, encode_curve, uid


def test_all_gallery_headers_sort_across_pages_in_both_directions(tmp_path: Path) -> None:
    stage = tmp_path / "staging"
    stage.mkdir()
    writer = Writer(stage)
    source = tmp_path / "receipt"
    source.write_text("{}")
    months = [1, 2]
    frame = writer.blob(encode_curve([(ms, [1.0] * len(GRAPH_FIELDS)) for ms in months]))
    card = {"scopes": {"total": {"curve": frame}}}
    signals = [
        None,
        {"months": months, "venues": {"gate": [0, 0]}, "global_tp": [0, 0]},
        {"months": months, "venues": {"gate": [1, 2], "xt": [3, 4]}, "global_tp": [0, 1]},
        {"months": months, "venues": {"gate": [0, 1]}, "global_tp": [2, 3]},
    ]
    columns = (
        "id",
        "study",
        "scenario",
        "period",
        "order",
        "pairs",
        "rp",
        "pnl",
        "venue_tp",
        "global_tp",
    )
    # Each independent expectation gives the calendar totals, including zero and missing.
    values = [
        ("A", "z", "run/ohlc", "2024", "ohlc", 10, -2, 7, None, None),
        ("b", "a", "run2/olhc", "2025", "olhc", None, None, -2, 0, 0),
        ("a", "b", "run/olhc", "2024", "olhc", 8, 20, None, 10, 1),
        ("a", "c", "run/ohlc", "2026", "ohlc", 8, 20, 8, 1, 5),
        ("a", "c", "run3/ohlc", "2026", "ohlc", 8, 20, 8, 10, 1),
    ]
    expected: list[dict[str, Any]] = []
    for data, signal in zip(values, [*signals, signals[2]], strict=True):
        r: dict[str, Any] = dict(zip(columns, data, strict=True))
        writer.source(r["study"], source)
        writer.add(
            r["study"],
            r["scenario"],
            r["id"],
            r["period"],
            r["order"],
            r["pairs"],
            card,
            signal,
            r["rp"],
            r["pnl"],
        )
        expected.append(dict(r, uid=uid(r["study"], r["scenario"], r["id"])))
    writer.close()
    directory = tmp_path / "catalog"
    finish(stage, None, directory)
    g = Gallery(directory / "current.json")
    tie_order = sorted(expected, key=lambda r: (r["id"], r["uid"]))
    with closing(g.connect()) as db:
        for field in columns:
            for descending in (False, True):
                present = [r for r in tie_order if r[field] is not None]
                present.sort(
                    key=lambda r: r[field].lower() if isinstance(r[field], str) else r[field],
                    reverse=descending,
                )
                ordered = present + [r for r in tie_order if r[field] is None]
                for offset in (0, 2, 4, 6):
                    total, page = g.page(db, "", {}, field, offset, 2, descending=descending)
                    assert total == len(ordered)
                    assert [r["uid"] for r in page] == [
                        r["uid"] for r in ordered[offset : offset + 2]
                    ]
        _, selected = g.page(db, "", {"price_order": "olhc"}, "global_tp", 0, 1, descending=True)
        assert selected[0]["study"] == "b"


def test_order_floor_exact_global_sort_filters_and_missing_peers(tmp_path: Path) -> None:

    stage = tmp_path / "stage"
    stage.mkdir()
    writer = Writer(stage)
    source = tmp_path / "receipt"
    source.write_text("{}")
    writer.source("s", source)
    curve = writer.blob(encode_curve([(1, [1.0] * len(GRAPH_FIELDS))]))

    def add(
        cid: str,
        order: str,
        pct: F | int,
        cash: int,
        dd: int | None,
        pairs: int | None = 7,
        period: str = "two",
        prefix: str = "risk",
    ) -> None:
        stats = dict(
            monthly_rp_pct=str(pct),
            monthly_rp_usdt=str(cash),
            spent_max="200",
            max_drawdown=str(dd) if dd is not None else None,
            holding_days=str(F(dd, 2)) if dd is not None else None,
        )
        writer.add(
            "s",
            f"{prefix}/{order}" if prefix else order,
            cid,
            period,
            order,
            pairs,
            {"scopes": {"total": {"curve": curve, "stats": stats}}},
            rp=float(pct),
        )

    just_below = F(10) - F(1, 10**30)
    add("A", "ohlc", 11, 2, 30)
    add("A", "olhc", just_below, 20, 1)
    add("B", "ohlc", 10, 1, 0)
    add("B", "olhc", 19, 3, 50)
    add("C", "ohlc", 20, 20, None)
    add("C", "olhc", 20, 20, None, pairs=6)
    add("D", "ohlc", 21, 21, None)
    add("D", "olhc", 21, 21, None, period="one")
    add("E", "ohlc", 25, 25, None)
    add("E", "olhc", 25, 25, None, prefix="control")
    add("F", "ohlc", 26, 26, None)
    for order in ("ohlc", "olhc"):
        add("G", order, 30, 30, None, pairs=None, period="one", prefix="")
    writer.close()
    catalog = tmp_path / "catalog"
    finish(stage, None, catalog)
    g = Gallery(catalog / "current.json")
    filters = {"price_order": "ohlc", "period": "two"}
    with closing(g.connect()) as db:
        # The legacy order switch stays available without assuming the same universe.
        _, legacy = g.page(db, "G", {}, "worst")
        assert set(g.matching_orders(db, legacy[0])) == {"ohlc", "olhc"}
        assert g.comparisons[legacy[0]["uid"]].worst_pct is None
        assert g.summary(db, "", {}, "pct") == (2, F(10))
        assert g.summary(db, "A", filters, "pct") == (1, just_below)
        assert g.summary(db, "", filters, "usdt") == (2, F(2))
        for field, units, best in (
            ("worst", "pct", "B"),
            ("worst", "usdt", "A"),
            ("drawdown", "pct", "A"),
            ("drawdown", "usdt", "A"),
            ("holding", "pct", "A"),
            ("holding", "usdt", "A"),
        ):
            for desc in (True, False):
                ids: list[str] = []
                for offset in range(0, 6, 2):
                    total, page = g.page(
                        db, "", filters, field, offset, 2, descending=desc, units=units
                    )
                    assert total == 6
                    ids.extend(r["cid"] for r in page)
                assert ids[0 if desc else 1] == best
                assert ids[2:] == list("CDEF")
        assert g.comparisons[uid("s", "risk/ohlc", "A")].drawdown_pct == 15


def test_cost_weighted_holding_counts_additions_and_unsold_inventory() -> None:
    from scripts.build_results_gallery import holding_stats

    # BUY 10 closed after one day, BUY 30 still open after three days.
    row = dict(
        fees="0.102", realized_gross="1", spent="30", spent_mean="25", minutes=5760, buy_count=2
    )
    assert holding_stats(row) == {"holding_days": "5/2", "holding_method": "minute_bound_3s"}
    duration = F(100 * 86400000 - 3000)
    assert holding_stats(row, duration) == {
        "holding_days": str(duration / 40 / 86400000),
        "holding_method": "event",
    }
    assert holding_stats(dict(row, buy_count=0)) == {}
    assert holding_stats({"buy_count": 1}) == {}
