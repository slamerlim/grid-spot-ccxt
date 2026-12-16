from __future__ import annotations

from copy import deepcopy
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from scripts import run_weighted_neighbors as runner
from scripts.portfolio_funding_design import venue_spent
from scripts.portfolio_funding_tapes import MASK, PACKED_UNIT, reference_peak
from scripts.portfolio_weight_neighbors import WeightedComparison, double_scope, roster, select
from scripts.research_sweep import sha256, write_json
from scripts.risk_factorial_design import configuration
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_exit_repricing import descriptor
from scripts.tp_adaptive_panel import VENUES
from tests.research.test_portfolio_funding_statistics import panel

Row = dict[str, Any]


def test_continuation_preserves_original_study_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    revision = tmp_path / "continuation"
    revision.mkdir()
    previous = tmp_path / "runner.json"
    write_json(previous, {"version": "original"})
    study = tmp_path / "study.json"
    write_json(study, {"runner": descriptor(previous)})
    proof = tmp_path / "verification.json"
    write_json(proof, {"status": "VERIFIED"})
    current = revision / "runner.json"
    write_json(current, {"validation": descriptor(proof)})
    plan = revision / "plan.json"
    amendment = dict(
        study=descriptor(study),
        previous_runner=descriptor(previous),
        runner=descriptor(current),
        validation=descriptor(proof),
    )
    write_json(plan, amendment)
    fields = {k: descriptor(proof) for k in ("results", "validation", "sources", "report")}
    write_json(
        tmp_path / "publication.json",
        dict(status="VERIFIED", **fields, study=descriptor(study), controller=descriptor(plan)),
    )
    monkeypatch.setattr(runner, "snapshot", lambda directory: sha256(directory / "runner.json"))
    runner.execute(tmp_path, None, plan)
    write_json(plan, dict(amendment, study=descriptor(proof)))
    with pytest.raises(ValueError, match="continuation does not match"):
        runner.execute(tmp_path, None, plan)


def test_venue_spent_control_matches_binary_roundtrip(tmp_path: Path) -> None:
    months = [
        dict(start_ms=0, spent_open="0", spent="1/3", peak_spent="5/3"),
        dict(start_ms=120_000, spent_open="1/3", spent="2/3", peak_spent="1"),
    ]
    frame = dict(
        performance=dict(venues=[dict(venue=v, monthly=months) for v in VENUES]),
        venues=[dict(venue=v, peak_spent="5/3") for v in VENUES],
    )
    edges = [0, 60_000, 120_000, 180_000]
    spent = venue_spent(frame, edges)
    archive = tmp_path / "book.bin"
    save_binary(archive, spent)
    assert (
        spent
        == read_binary(archive, sha256(archive))
        == [
            [["5/3", "1/3", "1"]] * len(VENUES),
            [["1/3", "1/3", "2/3"]] * len(VENUES),
        ]
    )
    months[1]["spent_open"] = "0"
    with pytest.raises(ValueError, match="monthly spent discontinuity"):
        venue_spent(frame, edges)


def test_exact_copy_carry_overflow_fraction_and_simultaneous_fills() -> None:
    t = np.array([0, 1, 2, 3], dtype="uint32")
    values = [MASK, 2**127, 0, 1]
    words = np.array([(v & MASK, v >> 64) for v in values], dtype="uint64")
    scope = t, words, {2: F(11, 3)}
    doubled = double_scope(scope)
    assert doubled[2] == {1: F(2**128), 2: F(22, 3)}
    assert doubled[1][0].tolist() == [MASK - 1, 1]
    assert double_scope((t[:0], words[:0], {}))[1].shape == (0, 2)
    assert reference_peak(scope, doubled, np.array([0, 1, 2, 3, 4])) == [
        F(3 * MASK, PACKED_UNIT),
        F(3 * 2**127, PACKED_UNIT),
        F(3 * 2**127, PACKED_UNIT),
        F(11, PACKED_UNIT),
    ]
    assert np.array_equal(scope[1], words) and scope[2][2] == F(11, 3)


def test_copy_preserves_observed_days_and_independent_minimum_lot_amounts() -> None:
    cmp = object.__new__(WeightedComparison)
    m = dict(
        opening="3/5",
        peak="4/5",
        rp="-1/3",
        closing=["2"],
        cost_ms=["5"],
        purchases=["1/3"],
        venue_rp=["-1/3"],
        buys=[2],
        sells=[1],
        records=[12],
        trade_days=[[1, 2]],
        observed_days=[7],
    )
    cmp.books = {"a": dict(monthly={o: [m] for o in ORDERS})}
    key = cmp.book_key("a", 2)
    scaled = cmp.books[key]["monthly"]["ohlc"][0]
    assert cmp.book_key("a", 1) == "a" and cmp.book_key("a", 2) == key
    assert scaled["rp"] == "-2/3" and scaled["opening"] == "6/5"
    assert scaled["purchases"] == ["2/3"] and scaled["buys"] == [4] and scaled["sells"] == [2]
    assert (scaled["trade_days"], scaled["observed_days"], scaled["records"]) == (
        [[1, 2]],
        [7],
        [12],
    )
    assert m["buys"] == [2] and m["rp"] == "-1/3"


def test_integer_neighbors_and_adaptive_selection_ignore_second_year() -> None:
    bases = [
        ((18, 2, 5, 60, 30), 3, 0, 120),
        ((20, 5, 8, 50, 30), 5, 1, 60),
        ((16, 5, 8, 60, 30), 3, 1, 60),
        ((16, 6, 8, 55, 30), 3, 1, 60),
    ]
    native = {}
    for b, v, cut, minutes in bases:
        c = configuration(b, v, cut, minutes)
        native[c["id"]] = dict(config=c, minutes=minutes)
    ids = list(native)
    arms = roster(native, [ids[:2], ids[2:]], set(ids))
    assert all(
        len(e["axes"]) in (1, 2) and 30 <= e["coords"][3] <= 60 for e in arms["proposals"].values()
    )
    books, _, examples = panel()
    past = list(examples.values())
    training = {f"control-leg-{i}": past[i] for i in range(4)}
    initial = select(arms, training, books, 0, 10, 41)["selected"]
    assert len(set(initial)) == 10 and all(arms["proposals"][k]["group"] == 0 for k in initial)
    training.update({k: past[i % len(past)] for i, k in enumerate(initial)})
    result = select(arms, training, books, 0, 10, 42)
    changed = deepcopy(books)
    for data in changed.values():
        for months in data.get("monthly", {}).values():
            for m in months[12:]:
                m["rp"] = "unobserved"
    assert result == select(arms, training, changed, 0, 10, 42)
    assert set(result["selected"]).isdisjoint(initial) and len(set(result["selected"])) == 10
