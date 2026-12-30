import sqlite3
from contextlib import closing

from scripts.results_gallery import Gallery
from scripts.results_gallery_view import HOMEPAGE_PERIODS, TOP100_PERIODS, available_periods


def test_archived_windows_and_newly_published_periods() -> None:
    assert available_periods(list(HOMEPAGE_PERIODS)) == HOMEPAGE_PERIODS
    assert available_periods(list(TOP100_PERIODS)) == TOP100_PERIODS
    periods = available_periods([*HOMEPAGE_PERIODS, *TOP100_PERIODS])
    assert list(periods) == [*TOP100_PERIODS, *HOMEPAGE_PERIODS]
    assert "неполный" in periods["2018-01-01 — 2026-12-16"]


def test_search_by_alias_returns_one_card_per_order() -> None:
    gallery = object.__new__(Gallery)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("create table cases(cid text, scenario text)")
        db.executemany(
            "insert into cases values(?,?)",
            [
                ("full-P10", f"Топ-100 · также full-P12, full-A03/24/{order}")
                for order in ["ohlc", "olhc"]
            ],
        )
        for lookup in ("FULL-P12", "full-A03", "full-P10", "full-", "ohlc", "Топ-100"):
            where, args = gallery._where(db, lookup, {})
            assert len(db.execute("select cid from cases c" + where, args).fetchall()) == (
                0 if lookup in ("ohlc", "Топ-100") else 2
            )
