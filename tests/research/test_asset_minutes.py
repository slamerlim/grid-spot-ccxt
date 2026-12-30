import os
import shutil
import struct
from fractions import Fraction as F
from pathlib import Path
from unittest.mock import patch

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts import asset_candles, delist_gallery, equity_gallery, market_overview, research_daily
from scripts import asset_minutes as assets
from scripts import delist_storage as storage
from scripts import minute_series as ms
from scripts import research_sweep as run
from scripts.publish_stability_gallery import _publish_markets
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import DAY
from scripts.results_asset_charts import ASSET_KEYS, asset_chart
from scripts.results_viewer_jobs import _raw_frames

from .test_asset_candles import anomaly_calendar
from .test_leader_prepost import _job
from .test_research_sweep_gap_policy import engine as engine


def test_market_blocks_keep_serial_bytes_and_frame_boundaries() -> None:
    events = [msgpack.packb([i]) for i in range(32769)]
    first = ("P", "gate:A/USDT")
    second = ("Q", "xt:B/USDT")
    frames = assets._pack_chunk(((first, events), (second, events[:1])))
    assert [(cid, market) for cid, market, _, _ in frames] == [first, first, second]
    with assets._encoder() as encode:
        for (_, _, size, payload), items in zip(
            frames, (events[:-1], events[-1:], events[:1]), strict=True
        ):
            raw = msgpack.Packer().pack_array_header(len(items)) + b"".join(items)
            assert size == len(raw) and payload == encode(raw)


def test_asset_packets_respect_shared_tmpfs_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, int]] = []

    def record(root: Path, packet: str, *, threads: int = 8) -> None:
        assert root == tmp_path
        seen.append((packet, threads))

    packets = ["small", "cached", "large"]
    (tmp_path / "asset-minutes" / "cached").mkdir(parents=True)
    for name, size in [("small", 1), ("large", 2)]:
        folder = tmp_path / "runs" / name / "packed"
        folder.mkdir(parents=True)
        run.write_json(
            folder / "manifest.json",
            {"files": {k: {"bytes": size * 2**20} for k in storage.FINANCIAL}},
        )
    monkeypatch.setattr(assets, "_prepare", record)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(32)))
    space = shutil.disk_usage("/dev/shm")._replace(free=storage.RESERVE + 36 * 2**20)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: space)
    assets._prepare_packets(tmp_path, packets)
    assert seen == [("cached", 8), ("large", 32), ("small", 32)]


def test_partial_close_conversion_and_loss_in_later_window() -> None:
    events: list[list[object]] = [
        [0, True, "2", "1/2", "5", "5"],
        [1000, False, "3", "1", "2", "-4"],
        [60000, None, "1/2", "120", None, "1"],
        [61000, False, "1/200", "1", "120", "-1"],
    ]
    window = assets._position(iter(events), 60000, 120000)
    assert window["fills"] == [(61000, "SELL", F(1, 200), 120)]
    initial = F("1.98")
    assert window["points"] == [
        (60000, F(1, 2), 1, initial, initial),
        (60000, 120, 1, initial, initial),
        (61000, 0, 0, initial - F("0.4032"), initial),
        (119999, 0, 0, initial - F("0.4032"), initial),
    ]
    with pytest.raises(ValueError, match="conversion"):
        assets._position(iter(events[2:]), 60000, 120000)
    quiet = assets._position(iter(events), 120000, 180000)
    assert not quiet["fills"] and quiet["points"][0][1:] == window["points"][-1][1:]


def test_market_overview_preserves_extrema_timing_and_missing_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market = "gate:A/USDT"
    source = tmp_path, "sha", "P12", "24-ohlc"
    m = ms.MINUTE
    hi = 730 * DAY
    # Two distinct gaps inside one day. The low precedes the high even in OHLC.
    raw = [
        (m, 5, 6, 4, 6),
        (3 * m, 6, 7, 1, 5),
        (4 * m, 5, 10, 4, 8),
        (6 * m, 8, 9, 7, 7),
        (3 * DAY - m, 7, 7, 7, 7),
        (3 * DAY, 7, 8, 6, 8),
        (hi - m, 7, 9, 6, 8),
    ]
    target = tmp_path / "gate_USDT_A.bin"
    target.write_bytes(b"".join(struct.pack("<qffff", *row) for row in raw))
    monkeypatch.setattr(asset_candles, "_ROOTS", (tmp_path,))
    links = asset_candles.links(
        dict(
            id=market,
            venue="gate",
            symbol="A/USDT",
            path=str(target),
            bytes=target.stat().st_size,
            records=len(raw),
            sha256=run.sha256(target),
            first_ms=m,
            last_ms=hi - m,
        )
    )
    doc = dict(start=0, end=hi, sources={market: links}, reopens={market: [3 * DAY]})
    with (
        patch.object(assets, "_lookup", return_value=(tmp_path, doc)),
        patch.object(assets, "_records", return_value=iter(())),
        patch.object(asset_candles, "candles", wraps=asset_candles.candles) as read,
    ):
        overview = assets.history_window(source, market, 0, hi, DAY)
        assert all(c.args[2] - c.args[1] <= 3 * DAY for c in read.call_args_list)
        assert overview["bars"] == [
            (0, (5, 10, 1, 7)),
            (2 * DAY, (7, 7, 7, 7)),
            (3 * DAY, (7, 8, 6, 8)),
            (hi - DAY, (7, 9, 6, 8)),
        ]
        assert overview["candle_count"] == 7 and overview["identity_warning"]
        assert overview["fill_count"] == 0 and overview["fills"] == []
        assert overview["points"] == [(0, 0, 0, 0, 0), (hi - 1, 0, 0, 0, 0)]
        chart = asset_chart(
            overview, market, "ohlc", 0, hi, "total", F(1), "usdt", "asset_price", DAY
        )
        assert chart is not None and len(chart.data) == 1
        line = chart.data[0]
        assert line.y[:6] == (5, None, 1, 10, None, 7)
        assert line.x[2].timestamp() == 182 and line.x[3].timestamp() == 241
        assert not line.connectgaps
        zoom = assets.history_window(source, market, 3 * m, 6 * m, m)
        assert zoom["bars"] == [(t, tuple(values)) for t, *values in raw[1:3]]
        assert not zoom["identity_warning"]
        quiet = assets.history_window(source, market, 8 * m, DAY, 60 * m)
        assert (
            asset_chart(
                quiet, market, "ohlc", 8 * m, DAY, "total", F(1), "usdt", "asset_price", 60 * m
            )
            is None
        )
        for lo, end, step in ((0, hi, m), (1, DAY, DAY), (0, hi, 0), (0, DAY, m + 1)):
            with pytest.raises(ValueError, match="market window"):
                assets.history_window(source, market, lo, end, step)


def test_market_zoom_restores_individual_fills_and_keeps_initial_balances() -> None:
    market = "gate:A/USDT"
    source = Path("study"), "sha", "P12", "24-olhc"
    m = ms.MINUTE
    doc = dict(start=0, end=2 * DAY, sources={market: []}, reopens={})
    events: list[list[object]] = []
    # Several buys and sells at the same replay timestamp. Both an early
    # profit and a subsequent loss would disappear in a close-only view.
    for i, (price, amount) in enumerate([(3, 1), (2, 7), (5, 2), (1, 2), (2, 3)] * 5):
        t = DAY + (i // 2) * m + 1000
        events.append([t, True, price, 1, amount, price * amount])
        events.append([t, False, 8 - price, 1, amount, -price * amount])
    events.append([DAY + 14 * m, True, 3, 1, 1, 3])
    events.append([DAY + 15 * m, None, 1, 100, None, 3])
    with (
        patch.object(assets, "_lookup", return_value=(Path("tape"), doc)),
        patch.object(assets, "_records", side_effect=lambda *_: iter(events)),
        patch.object(asset_candles, "candles", return_value=[]),
    ):
        overview = assets.history_window(source, market, 0, 2 * DAY, DAY)
        zoom = assets.history_window(source, market, 0, 2 * DAY, m)
        assert overview["fill_count"] == len(zoom["fills"]) == 51
        assert len(overview["fills"]) < overview["fill_count"]
        for side in ("BUY", "SELL"):
            for col in (2, 3):
                exact = [r[col] for r in zoom["fills"] if r[1] == side]
                sample = [r[col] for r in overview["fills"] if r[1] == side]
                assert (min(sample), max(sample)) == (min(exact), max(exact))
        for col in range(1, 5):
            exact = [r[col] for r in zoom["points"]]
            sample = [r[col] for r in overview["points"]]
            assert (min(sample), max(sample)) == (min(exact), max(exact))
        assert overview["points"][-1] == zoom["points"][-1]
        late = assets.history_window(source, market, DAY + 16 * m, 2 * DAY, m)
        assert not late["fills"]
        assert late["points"][0][1:] == overview["points"][-1][1:]
        for key in ASSET_KEYS:
            chart = asset_chart(
                overview, market, "olhc", 0, 2 * DAY, "total", F(1), "usdt", key, DAY
            )
            assert chart is not None and chart.data


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize(("minute", "corrected"), [(True, False), (False, False), (True, True)])
def test_asset_from_packed_journal(
    tmp_path: Path,
    engine: Path,
    order: str,
    minute: bool,
    corrected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "study"
    packet = "12-" + order.lower() + "-either"
    folder = root / "runs" / packet
    root.mkdir()
    bars: list[tuple[int, ...]] = [
        (100, 105, 95, 104),
        (104, 125, 72, 117),
        (115, 140, 88, 120),
        (120, 90000, 119, 90000) if corrected else (120, 135, 120, 121),
    ]
    plan = _job(root, bars)
    src = plan["sources"][0]
    plan.update(start_ms=src["first_ms"], end_ms=src["last_ms"] + 60_000)
    data = root / "data"
    target = data / "gate_USDT_A.bin"
    Path(src["path"]).rename(target)
    src.update(path=str(target), bytes=target.stat().st_size)
    monkeypatch.setattr(asset_candles, "_ROOTS", (data,))
    monkeypatch.setattr(storage, "RESERVE", 0)
    plan.update(
        output_dir=str(folder / "engine"), minute_balances_v1=minute, intraminute_order_v1=order
    )
    if corrected:
        plan["price_anomalies_v1"] = anomaly_calendar(src, "HC", index=3)
        bars[-1] = (120, 120, 119, 119)
    result = run.engine_run(engine, plan, folder)
    s = result["summary"]
    (r,) = engine_results(folder / "engine", s)
    b = r["balances"]["total"]
    lo, hi = b["start_ms"], b["end_ms"]
    cid = r["id"]
    hashes = {
        s[k]["file"]: s[k]["sha256"] for k in ("binary_configurations", "portfolio_phases_v1")
    }
    rows = [
        dict(
            config_id=cid,
            packet=packet,
            period=packet[:7],
            scope_days=2,
            spent=b["spent"],
            total_pnl=r["total"]["total_pnl"],
            realized_profit=r["performance"]["total"]["overall"]["net_profit_closed"],
            realized_pnl=b["rp_total"],
            buy_count=r["total"]["buy_count"],
            sell_count=r["total"]["sell_count"],
            series_sha256=hashes["series.bin"],
        )
    ]
    run.write_json(folder / "verified.json", result)
    run.write_json(folder / "results.json", dict(rows=rows))
    run.write_json(root / "results.json", rows)
    digest = run.sha256(root / "results.json")
    settings = dict(
        schema=equity_gallery.MR, minute_balances_v1=minute, plans={packet: s["plan_sha256"]}
    )
    run.write_json(root / "study.json", settings)
    study = run.sha256(root / "study.json")
    run.write_json(
        root / "status.json",
        dict(
            status="COMPLETE",
            completed=1,
            total=1,
            study_sha256=study,
            results_sha256=digest,
            packet_hashes={packet: hashes},
        ),
    )
    run.write_json(
        folder / "audit.json",
        dict(study_sha256=study, results_sha256=run.sha256(folder / "results.json")),
    )
    storage.pack_packet(folder, hashes)
    dest = tmp_path / "results-viewer-ssh" / "minutes"
    dest.parent.mkdir()
    if minute:
        ms.publish_minutes(root, digest, dest)
    source = root, digest, cid, packet[:7]
    assert not assets.markets(source, "total")
    # Reuse the C++ single-venue fixture in place of the seven-venue gallery adapter.
    case = dict(uid="test", scenario="test", **rows[0])
    receipt = run.sha256(folder / "verified.json")
    if order == "OHLC":
        interrupted = tmp_path / "interrupted"
        with patch.object(delist_gallery, "open_data", return_value=(plan, s, [r])):
            with (
                patch.object(assets.MarketEvents, "add", side_effect=ValueError("bad execution")),
                pytest.raises(ValueError, match="bad execution"),
            ):
                delist_gallery._build(
                    root, interrupted, packet, digest, [case], receipt, tmp_path, 2
                )
            assert not list((interrupted / packet).iterdir())
            assert not (root / "asset-minutes" / packet).exists()
            write = run.write_json

            def fail_pointer(path: Path, doc: object) -> None:
                if path.name == "current.json":
                    path.with_suffix(".json.tmp").write_bytes(b"incomplete")
                    raise OSError("interrupted index")
                write(path, doc)

            with (
                patch.object(run, "write_json", fail_pointer),
                pytest.raises(OSError, match="interrupted index"),
            ):
                delist_gallery._build(
                    root, interrupted, packet, digest, [case], receipt, tmp_path, 2
                )
            (orphan,) = (interrupted / packet).iterdir()
            assert orphan.is_dir() and len(orphan.name) == 64
            assert orphan == delist_gallery._build(
                root, interrupted, packet, digest, [case], receipt, tmp_path
            )
            assert not list(tmp_path.glob(".read-*"))
    with (
        patch.object(delist_gallery, "open_data", return_value=(plan, s, [r])),
        patch.object(storage, "_extract", wraps=storage._extract) as unpack,
        patch.object(research_daily, "_raw_frames", wraps=_raw_frames) as read,
        patch.object(assets, "_raw_frames", side_effect=AssertionError("second journal read")),
    ):
        packed = delist_gallery._build(
            root, tmp_path / "days", packet, digest, [case], receipt, tmp_path, 2
        )
        assert read.call_count == unpack.call_count == 1
        # No second unpack even if the previous handoff stopped before publishing the catalogue.
        assert packed == delist_gallery._build(
            root, tmp_path / "days", packet, digest, [case], receipt, tmp_path, 2
        )
        assets._prepare(root, packet)
        assert read.call_count == unpack.call_count == 1
    # An independent standalone repair must produce the same exact event stream.
    staged = tmp_path / "merged"
    (root / "asset-minutes" / packet).rename(staged)
    with (
        patch.object(assets, "_pack_chunk", side_effect=ValueError("failed asset encoding")),
        pytest.raises(ValueError, match="failed asset encoding"),
    ):
        assets._prepare(root, packet)
    assert not list((root / "asset-minutes").iterdir())
    assets._prepare(root, packet)
    for name in (assets.INDEX, assets.TAPE):
        assert (staged / name).read_bytes() == (root / "asset-minutes" / packet / name).read_bytes()
    market = "gate:A/USDT"
    directory = market_overview.directory(root, digest)
    assert market_overview.overview(source) is None
    mask = os.umask(0o077)
    try:
        _publish_markets(root, digest, dest.parent, settings)
        if minute:
            assets.follow(root)
        else:
            _publish_markets(root, digest, dest.parent, settings)
    finally:
        os.umask(mask)
    assert ms.has_minutes(*source) is minute
    assert directory.parent.stat().st_mode & 0o005 == 0o005
    overview = market_overview.overview(source)
    assert overview is not None and list(overview) == [market]
    assert all(F(overview[market][k]) == F(rows[0][k]) for k in market_overview.TOTALS)
    assert assets.markets(source, "total") == assets.markets(source, "gate") == (market,)
    assert not assets.markets(source, "okx")
    history = assets.history(source, market, lo, hi)
    assert [ohlc for _, ohlc in history["bars"]] == bars
    detail = assets.history_window(source, market, lo, hi, ms.MINUTE, stops=())
    assert detail["total_pnl"][-1][1] == F(rows[0]["total_pnl"])
    assert history["points"][-1][2:] == (
        F(b["spent"]),
        F(b["rp_total"]),
        F(r["performance"]["total"]["overall"]["net_profit_closed"]),
    )
    assert len(history["fills"]) == r["total"]["buy_count"] + r["total"]["sell_count"]
    clipped = assets.history(source, market, lo + 60000, hi)
    assert clipped["points"][-1] == history["points"][-1]
    assert all(t >= lo + 60000 for t, *_ in clipped["fills"])
    assert clipped["points"][0][2] > 0
    with pytest.raises(ValueError):
        assets.history(source, "gate:UNKNOWN/USDT", lo, hi)
    tape = (dest / digest if minute else directory) / "assets" / packet / assets.TAPE
    assert tape.samefile(root / "asset-minutes" / packet / assets.TAPE)
    with tape.open("r+b") as stream:
        stream.write(b"BAD")
    with pytest.raises(ValueError, match="checksum"):
        assets.history(source, market, lo, hi)


@pytest.mark.parametrize(
    ("order", "peak_time", "peak"),
    [("ohlc", ms.MINUTE, "11.984"), ("olhc", 2000, "91.984")],
)
def test_marked_pnl_keeps_extremes_on_the_correct_side_of_fills(
    order: str, peak_time: int, peak: str
) -> None:
    name = "gate:A/USDT"
    source = Path("run"), "sha", "test", "24-" + order
    m = ms.MINUTE
    doc = dict(start=0, end=2 * m, sources={name: []}, reopens={})
    # The second high triggers an exit. Marking the post-sale position
    # at this price must not add any unrealized gain to the proceeds.
    bars = [(0, (10, 100, 1, 12)), (m, (20, 300, 2, 17))]
    buy = order.index("l") * 1000
    sell = m + order.index("h") * 1000
    events = [[buy, True, 8, 1, 1, 8], [sell, False, 15, 1, 1, -8]]
    with (
        patch.object(assets, "_lookup", return_value=(Path("tape"), doc)),
        patch.object(assets, "_records", side_effect=lambda *_: iter(events)),
        patch.object(asset_candles, "candles", return_value=bars) as read,
    ):
        summary = assets.history_window(source, name, 0, 2 * m, DAY, stops=())
        assert read.call_count == 1
        assert summary["total_pnl"] == [
            (0, 0),
            (buy, F("-7.016")),
            (peak_time, F(peak)),
            (m + 3000, F("6.954")),
        ]
        detail = assets.history_window(source, name, 0, 2 * m, m, stops=())
        assert detail["bars"] == bars
        assert len(detail["total_pnl"]) == 8
        assert dict(detail["total_pnl"])[sell] == F("6.954")
        read.return_value = bars[1:]
        clip = assets.history_window(source, name, m, 2 * m, m, stops=())
        assert clip["total_pnl"] == detail["total_pnl"][4:]
        assert "total_pnl" not in assets.history_window(source, name, m, 2 * m, m)


def test_marked_pnl_conversion_stop_and_ticker_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market = "gate:A/USDT"
    source = tmp_path, "sha", "P12", "24-olhc"
    m = ms.MINUTE
    target = tmp_path / "gate_USDT_A.bin"
    rows = [(0, 12, 13, 9, 11), (m, 5, 7, 4, 6), (3 * m, 500, 600, 400, 599)]
    target.write_bytes(b"".join(struct.pack("<qffff", *row) for row in rows))
    monkeypatch.setattr(asset_candles, "_ROOTS", (tmp_path,))
    parts = asset_candles.links(
        dict(
            id=market,
            venue="gate",
            symbol="A/USDT",
            path=str(target),
            bytes=target.stat().st_size,
            records=3,
            sha256=run.sha256(target),
            first_ms=0,
            last_ms=3 * m,
        )
    )
    doc = dict(start=0, end=4 * m, sources={market: parts}, reopens={market: [3 * m]})
    events = [[1000, True, 10, 1, 1, 10], [m, None, 1, 2, None, 10]]
    with (
        patch.object(assets, "_lookup", return_value=(target, doc)),
        patch.object(assets, "_records", side_effect=lambda *_: iter(events)),
    ):
        history = assets.history_window(source, market, m, 4 * m, m, stops=(2 * m,))
        assert history["identity_warning"]
        assert history["total_pnl"] == [
            (m, F("-.02")),
            (m + 1000, F("-2.02")),
            (m + 2000, F("3.98")),
            (m + 3000, F("1.98")),
            (4 * m - 1, F("1.98")),
        ]
        for lo, hi, stops in ((2 * m, 3 * m, ()), (3 * m, 4 * m, (2 * m,))):
            zoom = assets.history_window(source, market, lo, hi, m, stops=stops)
            assert zoom["total_pnl"] == [(lo, F("1.98")), (hi - 1, F("1.98"))]
        with (
            patch.object(asset_candles, "candles", return_value=[]),
            pytest.raises(ValueError, match="without minute candle"),
        ):
            assets.history_window(source, market, m, 2 * m, m, stops=())


def test_multiple_executions_on_same_phase_keep_ledger_order() -> None:
    market = "gate:A/USDT"
    source = Path("run"), "sha", "case", "24-olhc"
    m = ms.MINUTE
    doc = dict(start=0, end=2 * m, sources={market: []}, reopens={})
    rows = [(0, (10, 11, 2, 10)), (m, (10, 10, 10, 10))]
    events = [[1000, True, 9, 1, 1, 9], [1000, False, 10, 1, 1, -9]]
    with (
        patch.object(assets, "_lookup", return_value=(Path("tape"), doc)),
        patch.object(assets, "_records", side_effect=lambda *_: iter(events)),
        patch.object(asset_candles, "candles", return_value=rows),
    ):
        detail = assets.history_window(source, market, 0, 2 * m, m, stops=())
        assert detail["total_pnl"][1:3] == [(1000, F("-7.018")), (1000, F("0.962"))]
        summary = assets.history_window(source, market, 0, 2 * m, DAY, stops=())
        assert summary["total_pnl"] == [
            (0, 0),
            (1000, F("-7.018")),
            (1000, F("0.962")),
            (m + 3000, F("0.962")),
        ]


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_anomaly_marks_do_not_borrow_the_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    market = "gate:A/USDT"
    source = tmp_path, "sha", "run", "24-" + order.lower()
    m = ms.MINUTE
    target = tmp_path / "gate_USDT_A.bin"
    rows = [(0, 10, 12, 9, 10), (m, 10, 90000, 6, 13), (2 * m, 13, 14, 12, 12)]
    target.write_bytes(b"".join(struct.pack("<qffff", *r) for r in rows))
    monkeypatch.setattr(asset_candles, "_ROOTS", (tmp_path,))
    src = dict(
        id=market,
        venue="gate",
        symbol="A/USDT",
        path=str(target),
        bytes=target.stat().st_size,
        records=3,
        sha256=run.sha256(target),
        first_ms=0,
        last_ms=2 * m,
    )
    plan = dict(
        sources=[src],
        intraminute_order_v1=order,
        price_anomalies_v1=anomaly_calendar(src, "H"),
    )
    parts = asset_candles.plan_links(plan)
    doc = dict(start=0, end=3 * m, sources=parts, reopens={}, format=assets.FORMAT)
    index = tmp_path / assets.INDEX
    ms._index_file(index, doc)
    restored = ms._index(index, assets.FORMAT)
    assert restored == doc
    with (
        patch.object(assets, "_lookup", return_value=(target, restored)),
        patch.object(assets, "_records", side_effect=lambda *_: iter([[0, True, 10, 1, 1, 10]])),
    ):
        detail = assets.history_window(source, market, m, 2 * m, m, stops=())
        assert detail["bars"] == [(m, (10, 13, 6, 13))]
        marks = (10, 10, 6, 13) if order == "OHLC" else (10, 6, 6, 13)
        assert detail["total_pnl"] == [
            (m + i * 1000, value - F("10.02")) for i, value in enumerate(marks)
        ]
        overview = assets.history_window(source, market, 0, 3 * m, DAY, stops=())
        assert overview["bars"] == [(0, (10, 14, 6, 12))]
        assert max(y for _, y in overview["total_pnl"]) == F("3.98")
        assert min(y for _, y in overview["total_pnl"]) == F("-4.02")
