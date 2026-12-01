from __future__ import annotations

import hashlib
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts import portfolio_risk_admission as admission
from scripts import portfolio_selection_study as selection
from scripts import replay_accounting_profit as replay_job
from scripts import research_sweep as runner
from scripts.results_accounting import Publication, profit_metrics, shard_descriptor
from scripts.results_accounting_profit import write_profit_shard
from scripts.results_viewer_jobs import DetailCatalog


def make_reference(tmp: Path) -> tuple[Publication, Path, Path, dict[str, Any]]:
    original = tmp / "pub"
    original.mkdir()
    out, progress = tmp / "supplements", tmp / "restore/progress.json"
    ids = {"shortlist": ["control"], "matrix": ["other"]}
    ids_file = original / "configuration-ids.bin"
    ids_file.write_bytes(msgpack.packb(ids))
    selected = {"execution_model": "limit_orders_v1", "comparison_parent_sha256": "f" * 64}
    runner.write_json(original / "study.json", selected)
    runner.write_json(
        progress.parent / "request.json",
        dict(
            base_publication=selected["comparison_parent_sha256"],
            limit_directory=str(original),
            limit_study=runner.sha256(original / "study.json"),
            output=str(out),
        ),
    )
    runner.write_json(progress, {"status": "PAUSED"})
    scenarios = {}
    for group, (cid,) in ids.items():
        path = original / group
        path.mkdir()
        with closing(DetailCatalog(path, create=True)) as cat:
            for scope in ("total", "okx"):
                row = dict[str, Any](
                    config_id=cid,
                    trade_hash=hashlib.sha256(cid.encode()).hexdigest(),
                    rp="3",
                    minutes=43200,
                    spent_max="8",
                    spent_median="0",
                    spent_mean="4",
                    start_ms=0,
                    end_ms=2592000000,
                )
                if group == "shortlist":
                    row.update(profit_metrics(Fraction(4), row))
                cat.put("table", scope, 0, {"fields": list(row), "rows": [list(row.values())]})
            cat.commit({}, complete=True)
        for period in ("overall", "history"):
            for order in ("olhc", "ohlc"):
                scenarios[f"{group}/{period}/{order}"] = [shard_descriptor(path, original, 0, 1)]
    runner.write_json(
        original / "publication.json",
        dict(
            schema="grid-rp-publication-v1",
            status="VERIFIED",
            **selected,
            ids_sha256=runner.sha256(ids_file),
            venues=["okx"],
            scenarios=scenarios,
            expected_configurations=dict.fromkeys(ids, 1),
            window_utc_ms={"overall": [0, 2592000000], "history": [-1, 2592000000]},
        ),
    )
    pub = Publication(original / "publication.json")
    stats = dict(net_profit_closed="4", net_loss_closed="1", start_ms=0, end_ms=2592000000)
    frame = dict(
        id="other",
        trade_hash=hashlib.sha256(b"other").hexdigest(),
        performance=dict(total=dict(overall=stats), venues=[dict(venue="okx", overall=stats)]),
    )
    return pub, progress, out, frame


def test_verified_annual_admission_with_paused_archive_and_no_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub, progress, out, frame = make_reference(tmp_path)
    root = tmp_path / "study"
    root.mkdir()
    monkeypatch.setenv("GRID_RESEARCH_HEAVY_LOCK", str(tmp_path / "heavy.lock"))
    monkeypatch.setattr(runner, "check_resources", lambda *_: None)
    with selection.owned_worker(root) as lock:

        def verify(period: str = "overall", restore: bool = False) -> dict[str, Any]:
            return admission.verify_period(
                root, pub, progress, period, lock=lock, restore_missing=restore
            )

        write_profit_shard(pub, "matrix", "overall", "olhc", 0, [frame], root=out)
        with pytest.raises(ValueError, match="missing profit"):
            verify()
        assert not (root / "p-admission-overall.json").exists()
        last = write_profit_shard(pub, "matrix", "overall", "ohlc", 0, [frame], root=out)
        receipt = verify()
        assert receipt["status"] == "VERIFIED_PERIOD"
        assert set(receipt["scenarios"]) == {
            f"{g}/overall/{o}" for g in pub.ordinals for o in ("olhc", "ohlc")
        }
        assert receipt["supplements"]["shortlist/overall/olhc"] == [None]
        assert receipt["supplements"]["matrix/overall/ohlc"] == [runner.sha256(last)]
        assert verify() == receipt
        with pytest.raises(ValueError, match="year admission is read-only"):
            verify(restore=True)
        last.write_bytes(last.read_bytes()[:-1])
        with pytest.raises(ValueError, match="identity changed"):
            verify()
        with pytest.raises(ValueError, match="missing profit"):
            verify("history")
    with (
        pytest.raises(ValueError, match="finish first"),
        selection.owned(root, {"closure_progress": str(progress)}),
    ):
        pytest.fail("legacy admission must retain its full predecessor")


def test_complete_history_uses_original_replay_with_same_global_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub, progress, out, frame = make_reference(tmp_path)
    root = tmp_path / "study"
    root.mkdir()
    monkeypatch.setenv("GRID_RESEARCH_HEAVY_LOCK", str(tmp_path / "heavy.lock"))
    monkeypatch.setattr(runner, "check_resources", lambda *_: None)
    write_profit_shard(pub, "matrix", "history", "olhc", 0, [frame], root=out)
    visited = []

    def replay(
        source: Publication, group: str, order: str, periods: list[str], output: Path, **kwargs: Any
    ) -> None:
        assert source.sha256 == pub.sha256 and periods == ["history"]
        assert kwargs["owned_lock"].fileno() == runner._ACTIVE_LOCK_FD
        assert kwargs["first"] == 0
        if group == "matrix":
            visited.append(order)
            write_profit_shard(source, group, "history", order, 0, [frame], root=output)

    monkeypatch.setattr(replay_job, "replay", replay)
    with selection.owned_worker(root) as lock:
        receipt = admission.verify_period(
            root, pub, progress, "history", lock=lock, restore_missing=True
        )
    assert visited == ["ohlc"]
    assert set(receipt["scenarios"]) == {
        f"{group}/history/{order}" for group in pub.ordinals for order in ("olhc", "ohlc")
    }
