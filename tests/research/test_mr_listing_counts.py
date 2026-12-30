"""Calendar and time-axis checks on miniature native feature snapshots."""

import hashlib
import json
import struct
from pathlib import Path

import numpy as np
import pytest

from scripts import mr_listing_counts as counts
from scripts.mr_inputs import Row, canonical


def _plan(all_quotes: bool) -> Row:
    plan: Row = {
        "source_manifest_sha256": "manifest",
        "sources": [{"quote": "USDT"}],
        "start_ms": counts.START_MS - counts.HOUR,
        "end_ms": counts.START_MS + 3 * counts.HOUR,
        "bar_minutes": 15,
        "delistings_v1": {"mode": "block_all", "events": []},
        "observation_delistings_v1": [],
    }
    if all_quotes:
        plan["all_quote_listings_v1"] = True
        plan["sources"].append({"quote": "OTHER"})
    else:
        plan["usdt_listings_v1"] = True
    return plan


def test_projection_and_renames() -> None:
    base, all_quotes, current = _plan(False), _plan(True), _plan(True)
    current["delistings_v1"]["events"].append({"id": "venue:ABC/USDT"})
    counts._validate(base, all_quotes, current)
    current["observation_delistings_v1"].append({"id": "venue:ABC/OTHER"})
    with pytest.raises(ValueError, match="non-USDT"):
        counts._validate(base, all_quotes, current)
    base["asset_identity_v1"] = ["changed"]
    with pytest.raises(ValueError, match="old USDT"):
        counts._validate(base, all_quotes, current)


def test_counts_are_signed_and_not_clipped() -> None:
    u = np.array([[7, 1]], dtype=np.int32)
    q = np.array([[500, 2]], dtype=np.int32)
    assert counts._derive(u, q, q - 1).tolist() == [[6, 0]]
    with pytest.raises(ValueError, match="invalid USDT"):
        counts._derive(u, q, q - 2)
    with pytest.raises(ValueError, match="invalid EQB"):
        counts._derive(q, u, q)


def test_hourly_binary_and_receipts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(counts, "SHARED_INPUTS", tmp_path)
    monkeypatch.setattr(counts, "CACHE", tmp_path / "final")
    monkeypatch.setattr(counts, "TRADE_COUNT", 2)
    monkeypatch.setattr(counts, "HOURS", 3)
    for k, name in enumerate(counts.RECEIPTS):
        directory = tmp_path / name
        directory.mkdir()
        plan = _plan(k > 0)
        (directory / "features.json").write_bytes(canonical(dict(plan, output_file="unused")))
        plan_hash = hashlib.sha256(canonical(plan)).hexdigest()
        parts = []
        data = np.zeros((2, 16, 10), dtype="<u4")
        data[:, :, 1] = np.arange(16) + (500 if k else 0)
        data[1, :, 1] += 1
        if k == 2:
            data[1, 8:, 1] -= 1
        # Two parts with a boundary that is not aligned to the hourly review.
        for part, lo, hi in [("features.bin", 0, 9), ("features.bin.part-1", 9, 16)]:
            meta = canonical(
                dict(
                    plan,
                    plan_sha256=plan_hash,
                    start_ms=plan["start_ms"] + lo * counts.HOUR // 4,
                    end_ms=plan["start_ms"] + hi * counts.HOUR // 4,
                    feature_contract={},
                    instrument_policy_sha256="policy",
                    trade_source_ids=["a", "b"],
                    trade_asset_ids=["A", "B"],
                )
            )
            header = counts.FEATURE.pack(b"GRSFTR01", len(meta), 40, hi - lo, 2)
            raw = header + meta + data[:, lo:hi].tobytes()
            path = directory / part
            path.write_bytes(raw)
            parts.append(dict(path=str(path), sha256=hashlib.sha256(raw).hexdigest()))
        receipt = canonical(dict(parts=parts, plan_sha256=plan_hash))
        (directory / "features-receipt.json").write_bytes(receipt)
        monkeypatch.setitem(counts.RECEIPTS, name, hashlib.sha256(receipt).hexdigest())
    header = struct.pack("<8sQQQ32s", b"GRIDPUS1", counts.START_MS, 3, 2, bytes.fromhex(plan_hash))
    expected = header + struct.pack("<6H", 4, 5, 8, 8, 12, 12)
    monkeypatch.setattr(counts, "COUNTS_SHA256", hashlib.sha256(expected).hexdigest())
    rec = counts.build()
    path = Path(rec["path"])
    assert path.read_bytes() == expected
    assert counts.build() == rec
    # Compromised bytes and a matching local receipt must still fail the pin.
    bad = expected[:-1] + b"1"
    path.chmod(0o600)
    path.write_bytes(bad)
    receipt_path = counts.CACHE / "receipt.json"
    receipt_path.chmod(0o600)
    rec["sha256"] = hashlib.sha256(bad).hexdigest()
    receipt_path.write_text(json.dumps(rec))
    with pytest.raises(ValueError, match="unverified USDT"):
        counts.verify()
