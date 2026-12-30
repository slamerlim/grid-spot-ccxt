"""Wick attribution from the native sweep ledger and invented binary candles."""

import os
from array import array
from fractions import Fraction as F
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from scripts import research_sweep as runner

from .test_asset_candles import anomaly_calendar
from .test_leader_prepost import _job
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import source
from .test_stability_ladder import fills
from .test_sweep_equity_tp import _fund
from .test_sweep_portfolio_selection import feature_file, observation

pytest.importorskip("numpy")


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_price_exceptions_adjust_body_and_refuse_executions(tmp_path: Path, order: str) -> None:
    from scripts.mr_wicks import _attribute

    plan = _job(tmp_path, [(100,) * 4, (100, 90000, 80, 90000)])
    src = plan["sources"][0]
    plan["price_anomalies_v1"] = anomaly_calendar(src, "HC")
    cid = plan["configurations"][0]["id"]
    frame = dict(
        id=cid,
        performance=dict(
            total=dict(
                overall=dict(buy_count=1, sell_count=0, net_profit_closed="0", net_loss_closed="0")
            )
        ),
    )
    path = Path(src["path"])
    before = path.read_bytes()

    def check(phase: str, mark: int, *, count_buys: bool) -> dict[str, Any]:
        event = dict(
            config_id=cid,
            kind="portfolio_phase_v1",
            at=src["last_ms"] + order.index(phase) * 1000,
            fills=[[src["id"], True, "90", "90"]],
            audit=[["grid", str(mark), "1", "1"]],
        )
        return _attribute(
            plan,
            order,
            path.stat().st_ctime_ns,
            [event],
            [frame],
            {},
            count_buys=count_buys,
            count_reversals=True,
        )[cid]

    # The final admissible price is 80 in both orders. Treating the raw
    # close as a recovery would incorrectly attribute this BUY to a wick.
    row = check("L", 80, count_buys=True)
    assert row["wick_buys"] == row["wick_reversals"] == 0
    with pytest.raises(ValueError, match="disagrees with fill mark"):
        check("L", 79, count_buys=False)
    for phase in "HC":
        for mark in (90000, 80):
            with pytest.raises(ValueError, match="ignored price phase"):
                check(phase, mark, count_buys=False)
    assert path.read_bytes() == before
    plan["price_anomalies_v1"] = anomaly_calendar(src, "HC", previous_bits=1)
    with pytest.raises(ValueError, match="disagrees with archive"):
        check("L", 80, count_buys=True)


def test_audit_cpu_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.mr_wicks import audit_worker_count

    names = [str(i) for i in range(8)]
    study = {"minute_balances_v1": True, "plans": dict.fromkeys(names)}
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(64)))
    assert audit_worker_count(tmp_path, study, 12) == 4
    for packet in names[:6]:
        folder = tmp_path / "runs" / packet
        folder.mkdir(parents=True)
        (folder / "audit.json").touch()
    assert audit_worker_count(tmp_path, study, 12) == 8
    assert audit_worker_count(tmp_path, study, 2) == 2
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: {1, 2})
    assert audit_worker_count(tmp_path, study, 12) == 1
    assert audit_worker_count(tmp_path, {}, 12) == 1


def test_partition_reads_only_its_checked_frames_in_order(tmp_path: Path) -> None:
    import hashlib

    import msgpack  # type: ignore[import-untyped]

    from scripts.mr_wicks import _partition_events
    from scripts.research_sweep_binary import FRAME_HEADER

    tape = tmp_path / "series.bin"
    offsets = array("Q")
    rows = [{"config_id": cid, "at": i} for i, cid in enumerate(("slow", "fast", "slow"))]
    with tape.open("wb") as stream:
        for event in rows:
            if event["config_id"] == "slow":
                offsets.append(stream.tell())
            data = msgpack.packb(event)
            stream.write(FRAME_HEADER.pack(len(data), hashlib.sha256(data).digest()))
            stream.write(data)
    assert list(_partition_events(tape, offsets, "slow")) == rows[::2]
    with pytest.raises(ValueError, match="wrong audit frame owner"):
        list(_partition_events(tape, offsets, "fast"))
    tape.write_bytes(tape.read_bytes()[:-1])
    with pytest.raises(ValueError, match="changed audit frame"):
        list(_partition_events(tape, offsets, "slow"))


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_equity_and_wicks_share_one_checked_pass(
    tmp_path: Path, engine: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    from scripts import mr_wicks, run_equity_tp
    from scripts.results_viewer_jobs import _raw_frames

    plan = _job(tmp_path, [(100,) * 4, (89, 89, 71, 89), (90, 130, 90, 90)])
    plan["intraminute_order_v1"] = order
    cfg = _fund(plan)
    cfg.update(
        tp_pct="5",
        venue_funding_v1={"gate": "10000"},
        mr_v1=dict(wick_minimum=True, carry_gaps=True),
    )
    folder = tmp_path / "full"
    summary = runner.engine_run(engine, plan, folder)["summary"]
    # The unit fixture only contains one source, outside the frozen research roster.
    monkeypatch.setattr(run_equity_tp, "VENUES", ("gate",))
    monkeypatch.setattr(run_equity_tp, "_logical_sources", lambda *_: [])
    summary["trading_universe_v1"] = {"excluded": {}}
    expected_equity = run_equity_tp.audit_series(folder, plan, summary)
    expected_proof: dict[str, set[tuple[int, str]]] = {}
    expected_wicks = mr_wicks.audit_wicks(
        folder, plan, summary, wick_sells=expected_proof, count_buys=True
    )
    equity: dict[str, dict[str, Any]] = {}
    proof: dict[str, set[tuple[int, str]]] = {}
    with (
        patch.object(run_equity_tp, "_raw_frames", wraps=_raw_frames) as read,
        patch.object(mr_wicks, "_raw_frames", side_effect=AssertionError("second pass")),
    ):
        wicks = mr_wicks.audit_wicks(
            folder, plan, summary, wick_sells=proof, count_buys=True, equity_results=equity
        )
        read.assert_called_once_with(folder / "engine/series.bin")
    assert equity == expected_equity and wicks == expected_wicks
    assert proof == expected_proof == {}
    assert wicks[cfg["id"]]["wick_buys"] == 2
    assert wicks[cfg["id"]]["wick_sells"] == 1
    # The independent FIFO check must see every event, without partial-fill authorizations.
    from scripts.research_sweep_binary import engine_results

    consumed: list[dict[str, Any]] = []
    caps: dict[str, set[tuple[int, str]]] = {}

    class Ledger:
        def feed(self, row: dict[str, Any]) -> None:
            consumed.append(row)
            assert not caps

    events = list(_raw_frames(folder / "engine/series.bin"))
    frames = list(engine_results(folder / "engine", summary))
    checked: dict[str, dict[str, Any]] = {}
    stream = run_equity_tp.checked_events(plan, summary, checked, events, frames, all_events=True)
    monkeypatch.setattr(mr_wicks, "BATCH", 1)
    assert (
        mr_wicks._attribute(
            plan,
            order,
            (folder / "engine/summary.json").stat().st_mtime_ns,
            stream,
            frames,
            caps,
            count_buys=True,
            count_reversals=False,
            ledger=Ledger(),
        )
        == expected_wicks
    )
    assert consumed == events and checked == expected_equity and not caps
    summary["trading_universe_v1"]["excluded"] = {plan["sources"][0]["id"]: "excluded"}
    with pytest.raises(ValueError, match="excluded fill"):
        mr_wicks.audit_wicks(folder, plan, summary, equity_results={})


@pytest.mark.parametrize(
    ("order", "bar", "high", "wick", "open_above", "net"),
    [
        ("OHLC", (115, 116, 115, 115), 1, 1, 0, "14.57"),
        ("OLHC", (105, 116, 105, 110), 1, 1, 0, "14.57"),
        ("OHLC", (105, 117, 105, 116), 1, 0, 0, "14.57"),
        ("OHLC", (116, 117, 115, 115), 0, 0, 0, "14.57"),
        # Low fills the 90 BUY, reducing the basket TP to 109.25 before High.
        ("OLHC", (110, 116, 89, 109), 1, 0, 1, "27.683"),
    ],
)
def test_native_local_sales(
    tmp_path: Path,
    engine: Path,
    order: str,
    bar: tuple[int, ...],
    high: int,
    wick: int,
    open_above: int,
    net: str,
) -> None:
    from scripts.mr_wicks import audit_wicks

    plan = _job(tmp_path, [(100,) * 4, bar])
    plan["intraminute_order_v1"] = order
    cfg = _fund(plan)
    cfg["venue_funding_v1"] = {"gate": "10000"}
    folder = tmp_path / "full"
    summary = runner.engine_run(engine, plan, folder)["summary"]
    report = audit_wicks(folder, plan, summary)[cfg["id"]]
    for category, count in (
        ("local", 1),
        ("high", high),
        ("wick", wick),
        ("high_open_above", open_above),
    ):
        assert report[f"{category}_sells"] == count
        assert F(report[f"{category}_pnl"]) == count * F(net)
    if high:
        path = Path(plan["sources"][0]["path"])
        later = (folder / "engine/summary.json").stat().st_mtime_ns + 1_000_000
        os.utime(path, ns=(later, later))
        with pytest.raises(ValueError, match="changed wick source"):
            audit_wicks(folder, plan, summary)


def test_global_sell_on_high_is_excluded(tmp_path: Path, engine: Path) -> None:
    from scripts.mr_wicks import audit_wicks

    plan = _job(tmp_path, [(100,) * 4, (110,) * 4, (110, 111, 110, 110)])
    cfg = _fund(plan)
    folder = tmp_path / "full"
    summary = runner.engine_run(engine, plan, folder)["summary"]
    (sell,) = [trade for trade in fills(folder) if trade["side"] == "SELL"]
    assert sell["timestamp_ms"] % 60_000 == 1_000
    report = audit_wicks(folder, plan, summary)[cfg["id"]]
    assert report["local_sells"] == report["high_sells"] == report["wick_sells"] == 0
    assert F(report["wick_pnl"]) == 0


def test_split_history_across_configurations_and_batches(
    tmp_path: Path, engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import mr_wicks

    plan = _job(tmp_path, [(100,) * 4, (105, 116, 105, 110)])
    cfg = _fund(plan)
    cfg["venue_funding_v1"] = {"gate": "10000"}
    plan["configurations"].append(dict(cfg, id="other", tp_pct="10"))
    whole = plan["sources"][0]
    prefix = source(tmp_path / "prefix", "gate", "A", [100])
    path = tmp_path / "tail.bin"
    path.write_bytes(Path(whole["path"]).read_bytes()[-24:])
    prefix["tail_v1"] = {
        "path": str(path),
        "sha256": runner.sha256(path),
        "records": 1,
        "first_ms": whole["last_ms"],
        "last_ms": whole["last_ms"],
    }
    plan["sources"] = [prefix]
    plan["selection_features"] = feature_file(
        tmp_path / "both.bin", [prefix], {prefix["id"]: [observation(0.1)]}
    )
    folder = tmp_path / "full"
    summary = runner.engine_run(engine, plan, folder)["summary"]
    combined = mr_wicks.audit_wicks(folder, plan, summary)
    monkeypatch.setattr(mr_wicks, "BATCH", 1)
    assert mr_wicks.audit_wicks(folder, plan, summary) == combined
    assert F(combined[cfg["id"]]["wick_pnl"]) == F("14.57")
    assert F(combined["other"]["wick_pnl"]) == F("9.58")


def test_wick_caps_use_body_equality_and_exact_observed_phase(tmp_path: Path) -> None:
    from scripts.mr_wicks import _classify, _Fill, _Sales
    from scripts.portfolio_funding_tapes import UNIT

    from .test_research_sweep_gap_policy import START

    plan = _job(tmp_path, [(100, 110, 60, 90)])
    market = plan["sources"][0]
    key = market["id"]
    stamp = Path(market["path"]).stat().st_ctime_ns
    book = {"wick": _Sales(), "high_open_above": _Sales()}
    evidence: dict[str, set[tuple[int, str]]] = {"arm": set()}

    def trade(kind: str, price: int, mark: int) -> _Fill:
        phase = 2 if kind == "grid" else 1
        return _Fill(
            book,
            "arm",
            START,
            START + phase * 1_000,
            phase,
            kind,
            price * UNIT,
            mark * UNIT,
            UNIT,
            0,
        )

    _classify(
        market,
        [trade("grid", 95, 60), trade("grid", 90, 60), trade("global", 100, 110)],
        stamp,
        key,
        evidence,
    )
    assert evidence == {"arm": {(START + 1_000, key)}}
    with pytest.raises(ValueError, match="multiple wick SELL"):
        _classify(market, [trade("individual", 105, 110)], stamp, key, evidence)
    with pytest.raises(ValueError, match="multiple wick BUY"):
        _classify(market, [trade("grid", 90, 60), trade("grid", 75, 60)], stamp, key, evidence)
    with pytest.raises(ValueError, match="disagrees with fill mark"):
        _classify(market, [trade("grid", 90, 61)], stamp, key, evidence)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_full_wick_fills_even_with_an_archived_plan(
    tmp_path: Path, engine: Path, order: str
) -> None:
    from scripts.mr_wicks import audit_wicks

    plan = _job(tmp_path, [(100,) * 4, (89, 89, 71, 89), (90, 130, 90, 90)])
    cfg = _fund(plan)
    cfg.update(
        tp_pct="5",
        venue_funding_v1={"gate": "50000"},
        mr_v1=dict(wick_minimum=True, carry_gaps=True),
    )
    plan["intraminute_order_v1"] = order
    folder = tmp_path / "full"
    summary = runner.engine_run(engine, plan, folder)["summary"]
    proof: dict[str, set[tuple[int, str]]] = {}
    report = audit_wicks(
        folder, plan, summary, wick_sells=proof, count_buys=True, count_reversals=True
    )[cfg["id"]]
    assert not proof
    assert report["wick_buys"] == report["wick_reversals"] == 2
    assert report["wick_sells"] == 1
    # All four units bought at 100, 90, 81 and 72.90 exit together at 90.28.
    assert F(report["wick_pnl"]) == F(report["wick_profit"]) == F("15.80996")
    assert report["local_pnl"] == report["wick_pnl"]


def test_archived_frame_retains_fifo_wick_loss_and_positive_profit(tmp_path: Path) -> None:
    from scripts.mr_wicks import _attribute

    from .test_research_sweep_gap_policy import START

    plan = _job(tmp_path, [(92, 130, 92, 92), (92, 130, 92, 92), (150,) * 4])
    cfg = plan["configurations"][0]
    cfg["mr_v1"] = {"wick_minimum": True}
    cid, source = cfg["id"], plan["sources"][0]
    events = [
        dict(
            config_id=cid,
            kind="portfolio_phase_v1",
            at=START + i * 60_000 + (1000 if i < 2 else 0),
            fills=[[source["id"], False, "94.85", movement]],
            audit=[["individual", "130" if i < 2 else "150", "1", "1"]],
        )
        for i, movement in enumerate(("-100", "-90", "-81"))
    ]
    stats = dict(sell_count=3, net_profit_closed="17.9786", net_loss_closed="5.5397")
    frame = dict(id=cid, mr_v1=cfg["mr_v1"], performance=dict(total=dict(overall=stats)))
    proof: dict[str, set[tuple[int, str]]] = {}
    report = _attribute(
        plan,
        "OHLC",
        Path(source["path"]).stat().st_ctime_ns,
        events,
        [frame],
        proof,
        count_buys=False,
        count_reversals=False,
    )[cid]
    assert len(proof[cid]) == report["wick_sells"] == 2
    # The order at 94.85 sells the 100 and 90 layers on highs, then the 81 layer at Open.
    assert F(report["wick_pnl"]) == F("-1.0594")
    assert F(report["wick_profit"]) == F("4.4803")
    assert F(report["local_pnl"]) == F("12.4389")
    assert F(report["local_profit"]) == F("17.9786")
