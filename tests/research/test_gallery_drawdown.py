"""Equity drawdown corrections belong to the same run and order as the card."""

from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts import minute_series
from scripts import research_sweep as run
from scripts.build_results_gallery import finish
from scripts.results_gallery import (
    DRAWDOWN_FILE,
    DRAWDOWN_FORMAT,
    GRAPH_FIELDS,
    Gallery,
    Writer,
    encode_curve,
    uid,
    validate,
)
from scripts.results_gallery_view import _catalog_revision, load_gallery, minute_phase

START = 1730419200000  # 2024-11-01 UTC
OHLC = uid("s", "case/ohlc", "F60")
OLHC = uid("s", "case/olhc", "F60")


@pytest.fixture
def published(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    stage = tmp_path / "staging"
    stage.mkdir()
    writer = Writer(stage)
    pub = tmp_path / "source.json"
    pub.write_text("{}")
    writer.source("s", pub)
    curve = writer.blob(encode_curve([(START, [1.0] * len(GRAPH_FIELDS))]))
    updates = {}
    for order, key, old, new in (("ohlc", OHLC, "1", "22/3"), ("olhc", OLHC, "2", "4")):
        trades = order * 16
        data = dict(
            curve=curve,
            stats=dict(spent_max="200", max_drawdown=old),
            observations=dict(drawdown_ms=START, peaks=[1]),
        )
        writer.add(
            "s",
            "case/" + order,
            "F60",
            "2024-11-01 — 2024-11-30",
            order,
            1,
            dict(trade_hash=trades, scopes={"total": data, "gate": data}),
        )
        updates[key] = dict(
            source=run.sha256(pub),
            trade_hash=trades,
            scopes={"total": dict(max_drawdown=new, drawdown_ms=START + 1000)},
        )
    writer.close()
    catalog = tmp_path / "catalog"
    finish(stage, None, catalog)
    return catalog / "current.json", dict(format=DRAWDOWN_FORMAT, cases=updates)


def test_drawdown_publication_updates_sorted_index_peers_and_venue(
    published: tuple[Path, dict[str, Any]],
) -> None:
    pointer, doc = published
    original = load_gallery(str(pointer), _catalog_revision(pointer))
    assert original.comparisons[OHLC].drawdown_usdt == 1
    doc["cases"][OLHC]["scopes"]["gate"] = dict(max_drawdown="7/2", drawdown_ms=START + 2000)
    path = pointer.parent.parent / DRAWDOWN_FILE
    tmp = path.with_suffix(".tmp")
    minute_series._index_file(tmp, doc)
    tmp.replace(path)
    g = load_gallery(str(pointer), _catalog_revision(pointer))
    assert g.comparisons[OHLC].drawdown_usdt == Fraction(22, 3)
    assert g.comparisons[OHLC].drawdown_pct == Fraction(11, 3)
    assert g.comparisons[OLHC].drawdown_usdt == 4
    with closing(g.connect()) as db:
        _, rows = g.page(db, "", {}, "drawdown", units="pct", descending=True)
        assert [row["uid"] for row in rows] == [OHLC, OLHC]
        peers = g.matching_orders(db, rows[0])
        first = g.display_card(db, peers["ohlc"])["scopes"]
        other = g.display_card(db, peers["olhc"])["scopes"]
        assert first["total"]["stats"]["max_drawdown"] == "22/3"
        assert first["gate"]["stats"]["max_drawdown"] == "1"
        assert other["total"]["stats"]["max_drawdown"] == "4"
        assert other["gate"]["stats"]["max_drawdown"] == "7/2"
        observed = other["gate"]["observations"]
        assert observed["peaks"] == [1]
        assert minute_phase(observed["drawdown_ms"], "olhc") == "2024-11-01 00:00 · H"
        raw = g.blob(db, peers["olhc"]["card"])["scopes"]["gate"]
        assert raw["stats"]["max_drawdown"] == "2"
        assert raw["observations"]["drawdown_ms"] == START
    validate(g.directory)
    doc["cases"][OHLC]["source"] = "f" * 64
    tmp = path.with_suffix(".tmp")
    minute_series._index_file(tmp, doc)
    tmp.replace(path)
    refreshed = load_gallery(str(pointer), _catalog_revision(pointer))
    assert refreshed.comparisons[OHLC].drawdown_usdt == 1
    assert refreshed.comparisons[OLHC].drawdown_usdt == 4


@pytest.mark.parametrize("error", ["trade_hash", "timestamp", "phase", "negative", "lower"])
def test_invalid_drawdown_not_applied(published: tuple[Path, dict[str, Any]], error: str) -> None:
    pointer, doc = published
    case = doc["cases"][OHLC]
    total = case["scopes"]["total"]
    if error == "trade_hash":
        case["trade_hash"] = doc["cases"][OLHC]["trade_hash"]
    elif error == "lower":
        total["max_drawdown"] = "1/2"
    elif error == "negative":
        total["max_drawdown"] = "-1"
    else:
        total["drawdown_ms"] = START - 60000 if error == "timestamp" else START + 4000
    minute_series._index_file(pointer.parent.parent / DRAWDOWN_FILE, doc)
    with pytest.raises(ValueError, match="drawdown"):
        _ = Gallery(pointer).comparisons
