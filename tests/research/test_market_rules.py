"""Offline, sparse-bar examples for the dated spot rule calendar."""

import hashlib
import json
from base64 import b32encode
from pathlib import Path
from typing import Any

import pytest

from scripts import market_rules as m
from scripts.backtest_usdt import BAR
from scripts.delist_calendar import END, HOSTS, MINUTE, START
from scripts.research_sweep import sha256
from scripts.research_sweep_sources import identity

Row = dict[str, Any]
T, M = START, MINUTE


def source(path: Path, venue: str = "gate") -> Row:
    path.mkdir(exist_ok=True)
    raw = path / f"{venue}.bin"
    times = [T - M, T, T + M, T + 2 * M, T + 5 * M, m.YEAR, END]
    raw.write_bytes(b"".join(BAR.pack(ts, 1, 1, 1, 1) for ts in times))
    snapshot = path / "baseline.json"
    snapshot.write_text("{}")
    terms: Row = dict(
        price_mode="tick", amount_tick="1", min_amount="10", min_cost="3", price_tick="0.1"
    )
    if venue == "bingx":
        terms["max_cost"] = "7000"
    if venue == "bitfinex":
        terms.update(
            price_mode="significant",
            price_digits=5,
            max_price_decimals=8,
            min_cost="0",
            known_absent_evidence={"min_cost": "https://support.bitfinex.com"},
        )
    return dict(
        venue=venue,
        id=venue + ":A/USDT",
        symbol="A/USDT",
        first_ms=times[0],
        last_ms=times[-1],
        path=str(raw),
        records=len(times),
        sha256=sha256(raw),
        identity=identity(raw.stat()),
        rules=terms,
        rules_snapshot=dict(path=str(snapshot), sha256=sha256(snapshot)),
    )


def notice(path: Path, venue: str = "gate") -> Row:
    proof = path / "proof.html"
    proof.write_text("simulated notice")
    return dict(
        id=venue + ":A/USDT",
        effective_ms=T + M,
        cancel=False,
        changes={"price_tick": "0.01"},
        previous={"price_tick": "0.002"},
        url=f"https://{HOSTS[venue]}/notice",
        evidence_path=proof.name,
        evidence_sha256=sha256(proof),
    )


def catalogue(root: Path, monkeypatch: pytest.MonkeyPatch, matched: bool = True) -> Path:
    folder = root / "gate-archived-catalogues"
    folder.mkdir()
    path = folder / "response.bin"
    row = dict(
        id="A_USDT",
        base="A",
        quote="USDT",
        trade_status="tradable",
        min_base_amount="0.01",
        min_quote_amount="3",
        amount_precision=2,
        precision=3,
        max_base_amount="100",
        max_quote_amount="20000",
        market_order_max_money="50",
        market_order_max_stock="1",
    )
    path.write_text(json.dumps([row]))
    digest = b32encode(hashlib.sha1(path.read_bytes(), usedforsecurity=False).digest()).decode()
    receipt = folder / "receipt.json"
    meta = dict(
        timestamp="20241101000127",
        archive_url="https://web.archive.org/test",
        sha256=sha256(path),
        path=str(path),
        digest=digest if matched else "different",
        archive_digest_matches=matched,
        http_status=200,
        records=1,
    )
    receipt.write_text(json.dumps([meta]))
    monkeypatch.setattr(m, "ARCHIVE", root)
    monkeypatch.setattr(m, "RECEIPTS", {"gate": sha256(receipt)})
    return path


def test_sparse_rows_two_windows_and_old_unit_mask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = [source(tmp_path, venue) for venue in HOSTS]
    gate = next(s for s in sources if s["venue"] == "gate")
    swap = dict(id=gate["id"], sha256=gate["sha256"], suspension_ms=T + 4 * M, at_ms=T + 5 * M)
    catalogue(tmp_path, monkeypatch)
    n = notice(tmp_path)
    (tmp_path / "notices.json").write_text(json.dumps([n]))
    calendar = m.compile_calendar(sources, [swap], {"events": []}, tmp_path, tmp_path)
    assert len([v for v in calendar["events"] if v["at_ms"] == T]) == 7
    versions = [v for v in calendar["events"] if v["id"] == gate["id"]]
    assert [v["at_ms"] for v in versions] == [T, T + M, T + 2 * M, T + 5 * M]
    assert [v["rules"]["price_tick"] for v in versions] == ["0.1", "0.01", "0.001", "0.1"]
    assert [v["block_buy"] for v in versions] == [True, True, False, False]
    assert set(versions[1]["assumed"]) == m.BUY
    assert not versions[2]["assumed"]
    assert versions[2]["rules"]["max_cost"] == "20000"
    assert versions[2]["rules"]["max_amount"] == "100"
    assert versions[3]["rules"] == gate["rules"]
    for s in sources:
        row = next(v for v in calendar["events"] if v["id"] == s["id"])
        assert row["rules"] == s["rules"]
        assert row["block_buy"] == (s["venue"] == "gate")
    c = calendar["coverage"]["gate"]
    assert c["24"]["rows"] == 5 and c["12"]["rows"] == 1
    assert c["24"]["rows_blocked_b2"] == 2 and c["12"]["rows_blocked_b2"] == 0
    assert c["24"]["rows_with_all_core_terms"] == 1
    assert c["24"]["rows_old_denomination"] == 3
    assert calendar["coverage_sha256"] == sha256(tmp_path / "rule-coverage.json")


def test_cancel_only_on_effective_minute_and_reset_on_relisting(tmp_path: Path) -> None:
    s = source(tmp_path)
    events = [
        dict(
            kind="snapshot",
            at_ms=T + M,
            observed_ms=T + 3,
            evidence_sha256="a" * 64,
            changes={"price_tick": "0.1"},
        ),
        dict(
            kind="notice",
            at_ms=T + M,
            changes={"price_tick": "0.5"},
            cancel_off_tick=True,
            evidence_sha256="b" * 64,
        ),
        dict(
            kind="notice",
            at_ms=T + 2 * M,
            changes={"min_amount": "25"},
            cancel=True,
            evidence_sha256="c" * 64,
        ),
        dict(
            kind="snapshot",
            at_ms=T + 4 * M,
            observed_ms=T + 3 * M + 1,
            changes={"price_tick": "0.3"},
            evidence_sha256="d" * 64,
        ),
    ]
    relisting = dict(stop_ms=T + 3 * M, resume_ms=T + 4 * M)
    versions, _ = m._versions(s, [], [relisting], events)
    assert [v["at_ms"] for v in versions] == [T, T + M, T + 2 * M, T + 4 * M]
    assert [v.get("cancel_off_tick", False) for v in versions] == [False, True, False, False]
    assert [v["cancel"] for v in versions] == [False, False, True, False]
    assert versions[1]["rules"]["price_tick"] == versions[2]["rules"]["price_tick"] == "0.5"
    assert versions[-1]["rules"] == s["rules"]
    assert not any(v["block_buy"] for v in versions)


def test_mismatched_archive_excluded_and_corruption_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = catalogue(tmp_path, monkeypatch, matched=False)
    audit: list[Row] = []
    assert m._catalogues({}, audit) == []
    assert audit[0]["excluded"] == "archive_digest_mismatch"
    path.write_text("changed")
    with pytest.raises(ValueError, match="catalogue changed"):
        m._catalogues({}, [])


@pytest.mark.parametrize(
    "failure", ["conflict", "notice", "market", "venue", "float", "field", "time"]
)
def test_bad_evidence_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    s = source(tmp_path)
    n = notice(tmp_path)
    notices = [n]
    monkeypatch.setattr(m, "RECEIPTS", {})
    if failure == "conflict":
        notices.append(dict(n, changes={"price_tick": "0.03"}))
    elif failure == "notice":
        (tmp_path / "proof.html").write_text("corrupted")
    elif failure == "market":
        Path(s["path"]).write_bytes(b"")
    elif failure == "venue":
        n["url"] = "https://www.gate.com.invalid/notice"
    elif failure == "float":
        n["changes"] = {"min_amount": 0.03}
    elif failure == "field":
        n["changes"] = {"market_order_max_stock": "15"}
    else:
        n["effective_ms"] = END
    (tmp_path / "notices.json").write_text(json.dumps(notices))
    with pytest.raises(ValueError):
        m.compile_calendar([s], [], {"events": []}, tmp_path, tmp_path)
    assert not (tmp_path / "rule-coverage.json").exists()
