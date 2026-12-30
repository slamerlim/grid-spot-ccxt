from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.market_rules_audit import Terms

from .test_leader_prepost import _result
from .test_market_rule_execution import dated
from .test_research_sweep_gap_policy import START
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import phases


class Amounts:
    S = 10**96

    @classmethod
    def amount(cls, value: str) -> int:
        exact = Fraction(value) * cls.S
        assert exact.denominator == 1
        return int(exact)


@pytest.mark.parametrize("archive", [False, True])
def test_wick_proof_follows_the_execution_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive: bool
) -> None:
    from scripts import market_rules_audit as audit
    from scripts import research_sweep as run

    folder = tmp_path / "runs" / "trial"
    (folder / "engine").mkdir(parents=True)
    calendar = tmp_path / "calendar.json"
    run.write_json(calendar, dict(events=[]))
    digest = run.sha256(calendar)
    cfg = dict(id="arm", mr_v1=dict(wick_minimum=True))
    run.write_json(
        folder / "plan.json",
        dict(
            schema="grid-research-sweep-plan-v2",
            market_rules_v1=dict(policy="B1", events=[], sha256=digest),
            configurations=[cfg],
        ),
    )
    frame = cfg if archive else dict(id="arm", mr_v1={})
    run.write_json(
        folder / "engine/summary.json",
        dict(
            market_rules_v1=dict(policy="B1", count=0, sha256=digest),
            configurations=[frame],
        ),
    )
    monkeypatch.setattr(audit, "import_module", lambda _: Amounts)
    caps: dict[str, set[tuple[int, str]]] = {"arm": set()}
    for owner in (None, frame):
        terms = audit.verified_terms(folder, caps if archive else {}, frame=owner)
        assert ("arm" in terms.wick_sells) is archive
        with pytest.raises(ValueError, match="wick audit"):
            audit.verified_terms(folder, {} if archive else caps, frame=owner)


def test_live_order_terms_are_verified_independently(tmp_path: Path, engine: Path) -> None:
    plan = dated(
        tmp_path, [100, 94, 90, 110, 95], dict(min_amount="0.3", price_tick="1", amount_tick="0.1")
    )
    book = plan["market_rules_v1"]
    first, change = book["events"]
    first["assumed"] = ["min_amount"]
    change["assumed"] = []
    key = first["id"]
    meta = SimpleNamespace(start=START, tick={key: 0})
    index = Terms(book, Amounts)
    ledger = index.ledger(meta)
    folder = tmp_path / "full"
    _result(engine, plan, folder)
    events = phases(folder)
    for phase in events:
        ledger.check(meta, phase)
    assert ledger.counts["changed_before_fill"] == 2
    assert ledger.counts["assumed"] == 3
    assert ledger.counts["observed_minimum_buy"] == 1
    change["cancel_off_tick"] = True
    ledger.check(meta, events[1])
    with pytest.raises(ValueError, match="mandatory cancellation"):
        ledger.check(meta, events[2])
    events[4]["audit"][0][3] = "4"
    with pytest.raises(ValueError, match="smallest BUY"):
        ledger.check(meta, events[4])
    first["block_buy"] = True
    blocked = Terms(dict(book, policy="B2"), Amounts).ledger(meta)
    with pytest.raises(ValueError, match="old-unit BUY"):
        blocked.check(meta, events[0])


def test_conversion_and_significant_price_quantum() -> None:
    rows = [
        dict(id="X", at_ms=1, rules=dict(amount_tick="0.01")),
        dict(id="X", at_ms=2, rules=dict(amount_tick="1")),
    ]
    conversion = dict(old_units=100, new_units=1)
    meta = SimpleNamespace(sequence=[(1, "X", conversion), (2, "X", conversion)], tick={"X": 0})
    ledger = Terms(dict(events=rows, policy="B1"), Amounts).ledger(meta)
    ledger.convert(meta, 0, 1)
    assert meta.tick["X"] == Amounts.S // 100
    ledger.convert(meta, 1, 2)
    assert meta.tick["X"] == Amounts.S
    rules = dict(price_tick="0.00000001", price_mode="significant", price_digits=5)
    assert ledger.on_tick(Amounts.amount("34567"), rules)
    assert not ledger.on_tick(Amounts.amount("34567.1"), rules)
    assert not ledger.on_tick(Amounts.amount("0.000000001"), rules)


@pytest.mark.parametrize("old_dust", ["0", "0.02", "0.08"])
@pytest.mark.parametrize("convert", [False, True])
def test_partial_sell_fifo_and_residue_ownership(old_dust: str, convert: bool) -> None:
    key = "gate:X/USDT"
    amount = Amounts.amount
    rows = [
        dict(id=key, at_ms=0, rules=dict(amount_tick="0.01")),
        dict(id=key, at_ms=60_000, rules=dict(amount_tick="0.1")),
    ]
    original_halts: dict[str, list[tuple[int, int]]] = {}
    meta = SimpleNamespace(
        sequence=[(180_000, key, dict(old_units=10, new_units=1))],
        tick={key: 0},
        halts=original_halts,
    )
    ledger = Terms(dict(events=rows, policy="B2"), Amounts).ledger(meta)
    assert meta.halts == {key: []} and not original_halts
    prior = amount(old_dust)
    book = SimpleNamespace(
        meta=meta,
        qty={key: amount("2.36") + prior},
        basis={key: amount("179.50") + 100 * prior},
        layers={key: [(amount("1.23"), amount("123")), (amount("1.13"), amount("56.5"))]},
        dust={key: (prior, prior * 100)} if prior else {},
    )

    def order(lots: int) -> dict[str, Any]:
        return dict(
            fills=[(key, False, "100", "-176.50")], audit=[("individual", "", "", str(lots))]
        )

    # A SELL accepted under the earlier terms may still execute in its entirety.
    meta.tick[key] = amount("0.01")
    earlier = deepcopy(book)
    ledger.inventory(earlier, order(236))
    assert earlier.qty[key] - earlier.dust.get(key, (0, 0))[0] == amount("2.36")
    assert not ledger.step_dust
    meta.tick[key] = amount("0.1")
    for lots in (22, 24):
        with pytest.raises(ValueError, match="wrong SELL quantity"):
            ledger.inventory(book, order(lots))
    parked = ledger.inventory(book, order(23))
    # The old ledger checks every SELL against tradable quantity and the exact
    # released basis before clearing the sold FIFO basket.
    qty, cost = book.dust[key]
    assert 0 <= qty < meta.tick[key]
    assert book.qty[key] - qty == amount("2.3")
    assert book.basis[key] - cost == amount("176.5")
    book.qty[key], book.basis[key] = qty, cost
    book.layers[key].clear()
    ledger.restore_dust(book, parked)
    assert book.dust[key] == (prior + amount("0.06"), 100 * prior + amount("3"))
    assert ledger.partial_sells == {key: 1}
    assert ledger.by_venue["gate"]["partial_sells"] == 1
    if convert:
        # A token conversion consumes all prior fragments and applies its own tick.
        ledger.convert(meta, 0, 180_000)
    buy = dict(fills=[(key, True, "100", "10")], audit=[("seed", "", "", "1")])
    ledger.inventory(book, buy)
    assert not ledger.step_dust
    assert ledger.counts["step_residue_rebuys"] == int(not convert)
    if convert:
        assert not book.layers[key]
        assert book.dust[key] == (book.qty[key], book.basis[key])
    else:
        assert book.layers[key] == [(amount("0.06"), amount("3"))]
        assert book.dust.get(key, (0, 0)) == (prior, prior * 100)


def test_flat_rule_calendar_preserves_legacy_execution(tmp_path: Path, engine: Path) -> None:
    """An evidence-only revision cannot change reservations, RP or executions."""
    control = dated(tmp_path, [100, 68, 83, 104, 59, 105], {})
    calendar = control.pop("market_rules_v1")
    control["schema"] = "grid-research-sweep-plan-v1"
    legacy = tmp_path / "full"
    expected = _result(engine, control, legacy)
    for policy in ("B1", "B2"):
        folder = tmp_path / policy
        scenario = dict(
            control,
            schema="grid-research-sweep-plan-v2",
            market_rules_v1=dict(calendar, policy=policy),
            output_dir=str(folder / "engine"),
        )
        actual = _result(engine, scenario, folder)
        assert expected == actual
        assert (legacy / "engine/trades.jsonl").read_bytes() == (
            folder / "engine/trades.jsonl"
        ).read_bytes()


@pytest.mark.parametrize("kind", ["individual", "global", "venue"])
def test_wick_fifo_and_below_minimum_tail_belong_to_one_order(kind: str) -> None:
    key = "gate:X/USDT"
    amount = Amounts.amount
    rules = dict(price_mode="tick", price_tick="1", amount_tick="1", min_amount="1", min_cost="150")
    calendar = dict(
        policy="B1", events=[dict(id=key, at_ms=0, rules=rules, assumed=[], block_buy=False)]
    )
    meta = SimpleNamespace(start=0, tick={key: 0})
    ledger = Terms(calendar, Amounts, {"arm": {(1_000, key)}}).ledger(meta, "arm")
    assert meta.halts == {key: []}
    book = SimpleNamespace(
        qty={key: amount("3.1")},
        basis={key: amount("280")},
        meta=meta,
        layers={key: [(amount("2"), amount("220")), (amount("1"), amount("50"))]},
        dust={key: (amount("0.1"), amount("10"))},
    )

    def sale(t: int, lots: int, placed: int = 0) -> dict[str, Any]:
        return dict(
            at=t,
            fills=[(key, False, "100", "-220" if lots == 2 else "-50")],
            audit=[(kind, "101", "1", str(lots), 0, 0, -1, "0", "0", 0, placed)],
        )

    # min_cost sets a two-unit cap. The first FIFO slice sells at a loss.
    for invalid in (sale(1_000, 1), sale(1_000, 3), sale(3_000, 2)):
        with pytest.raises(ValueError, match="wrong wick"):
            deepcopy(ledger).check(meta, invalid, book)
    capped = sale(1_000, 2)
    ledger.check(meta, capped, book)
    parked = ledger.inventory(book, capped)
    assert (book.qty[key], book.basis[key]) == (amount("2"), amount("220"))
    # The unchanged study ledger consumes the sold FIFO prefix before restore.
    book.qty[key] = book.basis[key] = 0
    book.layers[key].clear()
    ledger.restore_dust(book, parked)
    assert (book.qty[key], book.basis[key]) == (amount("1.1"), amount("60"))
    assert book.layers[key] == [(amount("1"), amount("50"))]
    assert book.dust[key] == (amount("0.1"), amount("10"))
    with pytest.raises(ValueError, match="below exchange minimum"):
        deepcopy(ledger).check(meta, sale(60_000, 1, 2_000), book)
    ledger.check(meta, sale(60_000, 1), book)
    assert not ledger.resting
    assert ledger.finish(dict(buy_count=0, sell_count=2))["wick_partial_sells"] == 1


@pytest.mark.parametrize("factor", [240, 958])
def test_only_forward_conversion_can_floor_a_partial_fifo_cost(factor: int) -> None:
    key, amount = "gate:X/USDT", Amounts.amount
    rules = [dict(id=key, at_ms=0, rules=dict(amount_tick="1"))]
    event = dict(new_units=factor, old_units=1)
    meta = SimpleNamespace(sequence=[(1, key, event)], tick={key: amount("1")})
    ledger = Terms(dict(events=rules, policy="B1"), Amounts, {"arm": set()}).ledger(meta, "arm")
    cost, qty, take = amount("1"), Amounts.S * factor, amount("1")
    with pytest.raises(ValueError, match="unrepresentable FIFO"):
        ledger.released_basis(key, cost, take, qty)
    ledger.convert(meta, 0, 1)
    first = ledger.released_basis(key, cost, take, qty)
    assert first == (10**24 // factor) * 10**72
    second = ledger.released_basis(key, cost - first, take, qty - take)
    assert second == ((10**24 - 10**24 // factor) // (factor - 1)) * 10**72
    last = ledger.released_basis(key, cost - first - second, qty - 2 * take, qty - 2 * take)
    assert first + second + last == cost
    # Splitting a lot during conversion is independent of the wick fill model.
    full = Terms(dict(events=rules, policy="B1"), Amounts).ledger(meta)
    full.convert(meta, 0, 1)
    assert full.released_basis(key, cost, take, qty) == first
