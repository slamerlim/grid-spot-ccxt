from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from scripts.build_results_gallery import finish, import_case
from scripts.results_gallery import (
    GRAPH_FIELDS,
    Gallery,
    Writer,
    decode_curve,
    encode_curve,
    validate,
)
from scripts.results_gallery_funded import nav_card


def sample() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    months = [
        [
            1730419200000,
            1733011200000,
            True,
            "-0.2",
            "100",
            "100",
            "0.2",
            "0",
            None,
            None,
            "",
            "",
            1,
            0,
        ],
        [
            1733011200000,
            1735689600000,
            True,
            "9.78",
            "100",
            "0",
            "0.22",
            "10",
            None,
            None,
            "",
            "",
            0,
            1,
        ],
    ]
    total = dict(
        config_id="s-test",
        trade_hash="1" * 64,
        capital="200",
        spent_max="100",
        rp="9.58",
        total_pnl="9.58",
        spent="0",
        quote_total="209.58",
        quote_used="0",
        base_cost_total="0",
        buy_count=1,
        sell_count=1,
        step_pct="1",
        tp_pct="10",
        exchange_tp_pct="0",
        global_tp_pct="0",
        buy_floor_pct="60",
        start_ms=months[0][0],
        end_ms=months[1][1],
    )
    return (
        {"total": total},
        {"total": months},
        dict(config_id="s-test", trade_hash="1" * 64, pairs={"rows": 1}),
    )


def test_only_recoverable_cases_are_written_before_graph_creation(tmp_path: Path) -> None:
    s, m, b = sample()
    w = Writer(tmp_path)
    import_case(w, "older", "run/ohlc", s, {"total": []}, b, {})
    assert w.n == 0 and w.out.tell() == 0
    with pytest.raises(ValueError, match="recoverable"):
        w.add("older", "observed", "id", "year", "ohlc", 1, {"scopes": {}})
    with pytest.raises(ValueError, match="monthly accounting"):
        import_case(w, "older", "run/ohlc", s, {"total": m["total"][1:]}, b, {})
    w.close()


def test_name_search_keeps_query_when_other_filters_hide_results(tmp_path: Path) -> None:
    import pytest_socket
    from streamlit.testing.v1 import AppTest

    # Streamlit's event loop uses a local socket pair.
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)
    stage = tmp_path / "stage"
    stage.mkdir()
    writer = Writer(stage)
    receipt = tmp_path / "source.json"
    receipt.write_text("{}")
    writer.source("study", receipt)
    for cid in ("P12-F01-R01-buy4-sell8-lift", "P12-F02-R02-buy4-sell8-lift"):
        stats, months, binding = sample()
        stats["total"]["config_id"] = binding["config_id"] = cid
        import_case(writer, "study", "baseline/ohlc", stats, months, binding, {})
    writer.close()
    catalog = tmp_path / "catalog"
    finish(stage, None, catalog)
    app = AppTest.from_string(
        "from pathlib import Path\n"
        "from scripts.results_gallery_view import page\n"
        f"page(Path({str(catalog / 'current.json')!r}))"
    ).run()
    # Both fixtures cover two months, outside the default two-year window.
    app.text_input(key="gallery_search").set_value("  f01  ").run()
    assert not app.exception and "Фильтры" in app.info[0].value
    app.button[0].click().run()
    assert app.text_input(key="gallery_search").value.strip() == "f01"
    assert not app.exception and app.metric[0].value == "1"
    app.text_input(key="gallery_search").set_value("does-not-exist").run()
    assert "нет конфигураций" in app.info[0].value and not app.button
    app.text_input(key="gallery_search").set_value("").run()
    assert not app.exception and app.metric[0].value == "2"


def test_published_graphs_reconcile_cash_and_do_not_invent_signals(tmp_path: Path) -> None:
    stage = tmp_path / "staged"
    stage.mkdir()
    w = Writer(stage)
    s, m, b = sample()
    pub = tmp_path / "source.json"
    pub.write_text("{}")
    w.source("study", pub)
    starts = [v[0] for v in m["total"]]
    sig = {"months": starts, "global_tp": [0, 1], "venues": {"gate": [0, 2]}}
    import_case(w, "study", "baseline/ohlc", s, m, b, {})
    import_case(w, "study", "baseline/olhc", s, m, b, {}, signals=sig)
    w.close()
    root = tmp_path / "catalog"
    edition = finish(stage, None, root)
    g = Gallery(root / "current.json")
    assert g.manifest["rows"] == 2 and g.manifest["tp_rows"] == 1
    with closing(g.connect()) as db:
        total, page = g.page(db, "s-test", {"price_order": "ohlc"}, "rp")
        assert total == 1 and page[0]["tp"] is None and page[0]["rp"] == 4.79
        card = g.blob(db, page[0]["card"])
        curve = decode_curve(g.blob(db, card["scopes"]["total"]["curve"]))
        assert [r["rp"] for r in curve] == [0, 9.58]
        assert [r["pnl"] for r in curve] == [-0.2, 9.78]
        assert [r["quote_total"] for r in curve] == [99.8, 209.58]
        assert [r["quote_used"] for r in curve] == [None, 0]
        assert [r["spent"] for r in curve] == [100, 0]
        _, olhc = g.page(db, "", {"price_order": "olhc"}, "pnl")
        assert g.blob(db, olhc[0]["tp"]) == sig
        assert page[0]["card"] == olhc[0]["card"]
        assert g.matching_orders(db, page[0]) == {"ohlc": page[0], "olhc": olhc[0]}
        assert g.page(db, "", {"has_signals": "yes"}, "id") == (1, olhc)
        for field in ("study", "scenario", "period", "pairs"):
            altered = dict(page[0], **{field: 999 if field == "pairs" else "different"})
            assert g.matching_orders(db, altered) == {"ohlc": altered}
    p = edition / "cards.bin"
    with p.open("ab") as handle:
        handle.write(b"x")
    with pytest.raises(ValueError, match="tail"):
        validate(edition)


def test_rejects_nonfinancial_curve_and_recovers_staging_tail(tmp_path: Path) -> None:
    w = Writer(tmp_path)
    source = tmp_path / "receipt"
    source.write_text("{}")
    w.source("a", source)
    ghost = w.blob(encode_curve([(1, [None] * len(GRAPH_FIELDS))]))
    w.add("a", "a/ohlc", "x", "period", "ohlc", 1, {"scopes": {"total": {"curve": ghost}}})
    w.close()
    size = (tmp_path / "cards.bin").stat().st_size
    with (tmp_path / "cards.bin").open("ab") as handle:
        handle.write(b"uncommitted")
    resumed = Writer(tmp_path, append=True)
    resumed.finish()
    assert (tmp_path / "cards.bin").stat().st_size == size
    with pytest.raises(ValueError, match="financial series"):
        validate(tmp_path)


def test_funded_series_preserve_observations_and_original_denominator(tmp_path: Path) -> None:
    stage = tmp_path / "staged"
    stage.mkdir()
    w = Writer(stage)
    source = tmp_path / "source"
    source.write_bytes(b"funded")
    w.source("funded", source)
    a, b = 1730419200000, 1733011200000
    observations = [
        dict(timestamp_ms=a, cash_benchmark="300", net_nav="300"),
        dict(timestamp_ms=b, cash_benchmark="300", net_nav="315"),
    ]
    monthly = [
        dict(
            start_ms=a,
            month_utc="2024-11",
            net_return_pct="5",
            buy_fills=2,
            sell_fills=1,
            closing_cash_usdt="240",
            closing_reserved_usdt="30",
            closing_available_usdt="210",
        )
    ]
    assert not nav_card(w, "funded", "lost", "model", "htx", a, b, [], monthly, {}, {}, 2)
    assert w.out.tell() == 0
    assert nav_card(w, "funded", "observed", "model", "htx", a, b, observations, monthly, {}, {}, 2)
    w.close()
    root = tmp_path / "published"
    finish(stage, None, root)
    g = Gallery(root / "current.json")
    with closing(g.connect()) as db:
        _, rows = g.page(db, "", {}, "id")
        card = g.blob(db, rows[0]["card"])
        scope = card["scopes"]["total"]
        assert scope == card["scopes"]["htx"]
        assert scope["stats"] == {"buy_count": 2, "sell_count": 1}
        exact = decode_curve(g.blob(db, scope["observed_equity"]))
        assert [(p["ms"], p["equity_change"]) for p in exact] == [(a, 0.0), (b, 5.0)]
        (m,) = decode_curve(g.blob(db, scope["curve"]))
        assert [m[k] for k in ("pnl", "rp", "quote_total", "quote_free", "quote_used")] == [
            5.0,
            None,
            80.0,
            70.0,
            10.0,
        ]
        assert rows[0]["rp"] is None and rows[0]["pnl"] is None


def test_verified_extension_shares_immutable_chart_packs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import build_results_gallery as builder
    from scripts import research_sweep as run

    monkeypatch.setattr(builder, "RUNS", tmp_path)
    stage = tmp_path / "base"
    stage.mkdir()
    w = Writer(stage)
    source = tmp_path / "old.json"
    source.write_text("{}")
    s, m, b = sample()
    w.source("old", source)
    import_case(w, "old", "ordinary/ohlc", s, m, b, {})
    w.close()
    catalog = tmp_path / "catalog"
    base = finish(stage, None, catalog)
    old_manifest = (base / "manifest.json").read_bytes()

    def ingest(w: Writer, file: Path) -> int:
        study = file.parent.name
        w.source(study, file)
        for order in ("ohlc", "olhc"):
            import_case(w, study, f"D/minute/{order}", s, m, b, {"study": study})
        return 2

    monkeypatch.setattr(builder, "from_publication", ingest)
    for name in ("second", "third"):
        folder = tmp_path / name
        folder.mkdir()
        pub = folder / "publication.json"
        run.write_json(
            pub,
            dict(
                status="VERIFIED", cases=2, total_cases=3, reused_controls={"baseline": "fixture"}
            ),
        )
        pointer = (catalog / "current.json").read_bytes()
        with pytest.raises(FileNotFoundError):
            builder.extend(pub, catalog)
        assert (catalog / "current.json").read_bytes() == pointer
        files = {}
        for name_in_report in ("RESULTS.md", "EXCHANGE_TRADES.md", "comparison.bin"):
            artifact = folder / name_in_report
            artifact.write_bytes(b"test")
            files[name_in_report] = run.sha256(artifact)
        receipt = dict(
            status="VERIFIED",
            trajectories=3,
            fresh=2,
            reused=1,
            files=files,
            publication_sha256=run.sha256(pub),
        )
        run.write_json(folder / "report-receipt.json", receipt)
        edition = builder.extend(pub, catalog)
        assert edition == builder.extend(pub, catalog)
        assert (edition / "cards-000000.bin").samefile(base / "cards.bin")
        assert (base / "manifest.json").read_bytes() == old_manifest
        g = Gallery(catalog / "current.json")
        with closing(g.connect()) as db:
            _, saved = g.page(db, "", {"study": "old"}, "rp")
            _, recent = g.page(db, "", {"study": name}, "rp")
            assert len(saved) == 1 and len(recent) == 2
            assert len(g.matching_orders(db, recent[0])) == 2
            old = g.blob(db, saved[0]["card"])
            new = g.blob(db, recent[0]["card"])
            assert old["scopes"] == new["scopes"] and new["parameters"]["study"] == name
    assert len(g.parts) == 3 and g.manifest["rows"] == 5


def test_indexed_comparisons_need_no_card_reads_and_match_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from scripts import research_sweep as run

    stage = tmp_path / "stage"
    stage.mkdir()
    catalog = tmp_path / "catalog"
    w = Writer(stage)
    pub = tmp_path / "source.json"
    pub.write_text("{}")
    w.source("study", pub)
    summary, months, balances = sample()
    for order in ("ohlc", "olhc"):
        import_case(w, "study", f"baseline/{order}", summary, months, balances, {})
    w.close()
    directory = finish(stage, None, catalog)
    g = Gallery(catalog / "current.json")
    with monkeypatch.context() as patch:
        patch.setattr(g, "blob", lambda *_: pytest.fail("home page opened a detail card"))
        assert len(g.comparisons) == 2
    with pytest.raises(ValueError, match="cannot reindex"):
        validate(directory, index_staging=True)
    # Create a disposable legacy copy and compare exact values and pair identifiers.
    import shutil

    copy = tmp_path / "copy"
    shutil.copytree(directory, copy)
    with closing(sqlite3.connect(copy / "index.sqlite")) as db:
        db.execute("update comparison_v1 set data=x'00'")
        db.commit()
        with pytest.raises(ValueError, match="comparison index differs"):
            validate(copy)
        db.execute("drop table comparison_v1")
        db.commit()
    run.write_json(copy / "manifest.json", validate(copy))
    name = run.sha256(copy / "manifest.json")
    copy.rename(catalog / name)
    assert Gallery(catalog / "current.json", edition=name).comparisons == g.comparisons
