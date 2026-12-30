"""Independent checks on receipts, fill timing, inherited inventory and TP counts."""

from collections import Counter, defaultdict
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.delist_audit import GATE_SNAPSHOT, Restrictions, _calendar, _signals, _venues
from scripts.research_sweep_matrix import _digest
from scripts.tp_adaptive_panel import VENUES

A = "gate:A/USDT"
B = "gate:B/USDT"
MIN = 60_000
T = GATE_SNAPSHOT


def receipt(mode: str, resume: int = T + MIN) -> tuple[dict[str, Any], dict[str, Any]]:
    row = dict(
        id=A,
        block_ms=T - MIN,
        stop_ms=T,
        resume_ms=resume,
        evidence_sha256="e" * 64,
        sha256="a" * 64,
    )
    cal = dict(mode=mode, events=[row], calendar_sha256="f" * 64)
    plan = dict(
        start_ms=T - 2 * MIN,
        end_ms=T + 2 * MIN,
        sources=[dict(id=A, sha256=row["sha256"])],
        delistings_v1=cal,
    )
    summary = dict(
        delistings_v1=dict(
            mode=mode, count=1, sha256=_digest(cal), calendar_sha256=cal["calendar_sha256"]
        )
    )
    return plan, summary


def ledger() -> SimpleNamespace:
    return SimpleNamespace(meta=SimpleNamespace(halts={}, sequence=[]), basis={}, qty={}, dust={})


def phase(t: int, *sides: bool) -> dict[str, Any]:
    return dict(at=t, fills=[[A, buy, "1", "1"] for buy in sides])


@pytest.mark.parametrize("field", ["sha256", "mode", "calendar_sha256", "count"])
def test_receipt_identity(field: str) -> None:
    plan, summary = receipt("stop_only")
    summary["delistings_v1"][field] = "mismatch"
    with pytest.raises(ValueError, match="receipt"):
        _calendar(plan, summary)


@pytest.mark.parametrize("policy", ["stop_only", "block_entries", "block_all"])
def test_fills_in_notice_window(policy: str) -> None:
    a = Restrictions(_calendar(*receipt(policy)), None)
    book = ledger()
    a.check_fills(book, phase(T - MIN - 1, True))
    if policy == "stop_only":
        a.check_fills(book, phase(T - MIN, True))
    else:
        with pytest.raises(ValueError, match="notice"):
            a.check_fills(book, phase(T - MIN, True))
    book.qty[A] = 5
    if policy == "block_all":
        with pytest.raises(ValueError, match="BUY"):
            a.check_fills(book, phase(T - MIN, True))
    else:
        a.check_fills(book, phase(T - MIN, True))
    a.check_fills(book, phase(T - MIN, False))
    if policy == "block_entries":
        with pytest.raises(ValueError, match="new entry"):
            a.check_fills(book, phase(T - MIN, False, True))
        book.dust[A] = (5, 1)
        with pytest.raises(ValueError, match="new entry"):
            a.check_fills(book, phase(T - MIN, True))
    for buy in [True, False]:
        with pytest.raises(ValueError, match="stop"):
            a.check_fills(book, phase(T, buy))
    a.check_fills(ledger(), phase(T + MIN, True))


def test_frozen_residual_not_convertible_after_identity_change() -> None:
    a = Restrictions(_calendar(*receipt("stop_only")), {A: True, B: False})
    book = ledger()
    book.basis = {A: 7, B: 4}
    book.meta.halts = {A: []}
    book.meta.sequence = [(T - 10, A, {}), (T + 1, A, None), (T + 1, A, {}), (T + 1, B, {})]
    a.advance(book, T)
    assert a.snapshot is None
    assert book.meta.sequence == [(T - 10, A, {}), (T + 1, A, None), (T + 1, B, {})]
    book.basis[B] = 3
    a.advance(book, T + 2 * MIN)
    assert a.snapshot == (10, 7)
    assert a.frozen == {A: 7}
    with pytest.raises(ValueError, match="frozen"):
        a.check_fills(book, phase(T + 2 * MIN, False))


def test_cancelled_notice_does_not_freeze_inventory() -> None:
    a = Restrictions(_calendar(*receipt("block_all", T)), None)
    book = ledger()
    book.basis[A] = 7
    a.advance(book, T)
    assert not a.frozen
    a.check_fills(book, phase(T, False))


def test_venue_to_global_takeover_not_double_counted() -> None:
    episodes = [
        dict(scope=v, start_ms=t, original=1, remaining=0)
        for v, t in [("gate", T), ("total", T + 1000)]
    ]
    cycles: dict[str, Any] = dict(
        tp_exit_episodes_v1=episodes, venues=[dict(venue="gate", completed_count=0)]
    )
    cycles["global"] = dict(completed_count=1)
    signals = Counter([("gate", T), ("total", T + 1000)])
    assert _signals(cycles, signals) == dict(
        global_tp_signals=1, global_tp_completed=1, venue_tp_signals=1, venue_tp_completed=0
    )
    with pytest.raises(ValueError, match="timestamps"):
        _signals(cycles, Counter([("gate", T)]))


@pytest.mark.parametrize(("n", "total"), [(12, 79), (24, 150)])
def test_distinguish_market_gaps_from_no_trading(n: int, total: int) -> None:
    book = ledger()
    book.meta = SimpleNamespace(n=n, venues=list(VENUES), edges=range(n))
    book.buys = book.sells = [1] * 8
    book.traded = defaultdict(lambda: [[0, 0] for _ in VENUES])
    masks = [[int(i * 7 + j < total) for j in range(7)] for i in range(n)]
    book.traded[0][-1] = [0, 1]
    counts = _venues(book, masks)
    assert counts[VENUES[-1]]["active_months"] == 1
    assert counts[VENUES[-1]]["available_months"] < n
    book.traded[n - 1][-1] = [1, 0]
    with pytest.raises(ValueError, match="outside"):
        _venues(book, masks)
