"""The offline survey can suggest a split for review but cannot modify candles."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts import audit_token_units as audit
from scripts.module1_selection.audit import MINUTE, RECORD, identity


def _bar(minute: int, price: float, opened: float | None = None) -> bytes:
    start = price if opened is None else opened
    return RECORD.pack(minute * MINUTE, start, max(start, price), min(start, price), price)


def test_first_and_last_adjacent_moves_include_every_block_boundary(tmp_path: Path) -> None:
    path = tmp_path / "gate_USDT_FIX3L.bin"
    data = _bar(1, 1) + _bar(122, 986) + _bar(123, 982) + _bar(134, 0.982, 982)
    path.write_bytes(data)
    expected = identity(path.stat())
    summary, events = audit._scan(path, expected, True, block_rows=1)
    assert (summary, events) == audit._scan(path, expected, True, block_rows=4)
    assert summary["records"] == 4 and summary["gaps"] == 2 and summary["wide_bars"] == 1
    assert summary["sha256"] == hashlib.sha256(data).hexdigest()
    assert [e["direction"] for e in events] == ["up", "down"]
    assert [e["factor"] for e in events] == [1000, 1000]
    assert [e["kind"] for e in events] == ["close_open", "close_close"]
    assert [e["missing_minutes"] for e in events] == [120, 10]
    assert [e["after_ms"] for e in events] == [122 * MINUTE, 134 * MINUTE]
    assert all(e["status"] == "unconfirmed" for e in events)
    assert path.read_bytes() == data and expected == identity(path.stat())


def test_invalid_prices_neither_bridge_gaps_nor_authorize_changes(tmp_path: Path) -> None:
    path = tmp_path / "xt_USDT_COIN.bin"
    path.write_bytes(_bar(4, 9) + _bar(5, 0) + _bar(6, 900))
    expected = identity(path.stat())
    summary, events = audit._scan(path, expected, False, block_rows=2)
    assert summary["invalid_rows"] == 1 and events == []
    path.write_bytes(_bar(4, 9) + _bar(4, 90))
    with pytest.raises(ValueError, match="changed"):
        audit._scan(path, expected, False)
    with pytest.raises(ValueError, match="chronology"):
        audit._scan(path, identity(path.stat()), False, block_rows=1)


def test_plan_is_a_subset_of_the_read_only_scan(tmp_path: Path) -> None:
    root = tmp_path / "raw"
    root.mkdir()
    planned, unplanned = root / "okx_USDT_COIN.bin", root / "okx_BTC_COIN.bin"
    planned.write_bytes(_bar(1, 2))
    unplanned.write_bytes(_bar(1, 500) + _bar(2, 0.5))
    plan = tmp_path / "plan.json"
    digest = hashlib.sha256(planned.read_bytes()).hexdigest()
    plan.write_text(json.dumps({"sources": [{"path": str(planned), "sha256": digest}]}))
    out = tmp_path / "audit"
    summary = audit.survey(root, plan, out, workers=2)
    assert summary["totals"]["all"]["records"] == 3
    assert summary["totals"]["in_plan"]["candidates"] == 0
    assert summary["totals"]["outside_plan"]["candidates"] == 1
    event = json.loads((out / "candidates.jsonl").read_text())
    assert event["id"] == "okx:COIN/BTC" and not event["in_plan"]
    for name, sha in summary["files"].items():
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == sha
    with pytest.raises(FileExistsError):
        audit.survey(root, plan, out, workers=1)
    with pytest.raises(ValueError, match="outside"):
        audit.survey(root, plan, root / "attempt", workers=1)
    planned.write_bytes(_bar(1, 3))
    with pytest.raises(ValueError, match="hash mismatch"):
        audit.survey(root, plan, tmp_path / "failed", workers=1)
    assert not (tmp_path / "failed" / "summary.json").exists()
