from __future__ import annotations

from copy import deepcopy
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from scripts import stability_family_extremes as audit
from scripts.research_sweep import sha256, write_json
from scripts.results_accounting import DAY, METRICS
from scripts.run_global_tp_release import read_binary, save_binary
from scripts.stability_archive import DATES, SCOPES
from scripts.stability_drivers import FIELDS
from scripts.stability_family_extremes import _attribution, _event, _follow_up, _scopes
from scripts.stability_report import _extrema


def test_exact_extreme_follow_up_keeps_every_tie_and_missing_utc_day() -> None:
    closes = {i: "10/3" for i in range(11) if i != 3}
    closes[7] = closes[8] = "11/3"
    marks = {k: ["0", [[0, 2], [5, 5], [10, 10]]] for k in FIELDS}
    assert _follow_up(marks, closes) == [
        [0, 1, "0", "1/3"],
        [2, 2, None, "0"],
        [5, 5, "0", None],
        [10, 10, None, None],
    ]
    del closes[1]
    with pytest.raises(ValueError, match="outside market coverage"):
        _follow_up(marks, closes)


def test_scope_does_not_copy_portfolio_dates_into_sparse_venue() -> None:
    start = DATES[12]
    daily = [(start + i * DAY, [[str(i)] * 4 for _ in METRICS]) for i in range(10)]
    row: dict[str, Any] = dict(
        daily={v: daily for v in SCOPES}, months=12, capital={v: "5" for v in SCOPES}
    )
    masks = {v: {t for t, _ in daily} for v in SCOPES[1:]}
    masks["xt"] = {start, start + 7 * DAY}
    saved = {k: s["extremes"] for k, s in _extrema(row, masks).items()}
    data = _scopes(row, masks, saved)
    assert data["xt"]["extremes"]["quote_total"]["high"] == ["12", [[7, 7]]]
    assert data["xt"]["extremes"]["rp"]["after"] == [[0, 0, None, "7"], [7, 7, None, None]]
    assert data["total"]["extremes"]["rp"]["after"][0] == [0, 2, "1", "7"]
    bad = deepcopy(saved)
    bad["xt"]["quote_total"]["high"][1] = [[9, 9]]
    with pytest.raises(ValueError, match="unmatched daily extremes in xt/quote_total"):
        _scopes(row, masks, bad)


def test_no_pair_attribution_without_proof_of_mark_before_sell() -> None:
    effect = {"widest": ["33", [[0, 0]]], "after": [[0, 0, None, "-3"]]}
    row: dict[str, Any] = dict(
        scopes=dict(total=dict(first_ms=DATES[12], extremes=dict(equity=effect))),
        drivers=_attribution(None),
    )
    assert _event(row, "equity", "widest") == ["2025-11-01", "33,00", "— / -3,00", "—"]
    sale = dict(pair="gate:TEST", high_confirmed=False)
    row["drivers"] = _attribution(dict(events=[dict(date="2025-11-01", widest=sale)]))
    assert _event(row, "equity", "widest")[-1] == "—"
    sale["high_confirmed"] = True
    assert _event(row, "equity", "widest")[-1].startswith("gate:TEST")


def test_search_is_local_and_keeps_tied_trajectories_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "i01"
    out = root / "analysis"
    out.mkdir(parents=True)
    cfg = [{"id": f"choice-{i}"} for i in range(1, 11)]
    write_json(root / "study.json", dict(configurations=cfg, packets=["batch"]))
    masks = {v: {DATES[12] + i * DAY for i in (0, 7)} for v in SCOPES[1:]}
    monkeypatch.setattr(audit, "_observed", lambda: masks)
    rows = []
    drivers = []
    checks = []
    for n, order in product((12, 24), ("ohlc", "olhc")):
        daily = [(DATES[12] + i * DAY, [[str(i)] * 4 for _ in METRICS]) for i in (0, 7)]
        for i, candidate in enumerate(cfg, 1):
            facts = dict(**candidate, months=n, order=order, rp="7", peak="7", trade_hash="same")
            r = dict(
                **facts,
                number=i,
                family=f"I01Q{i:02}",
                weights=[1],
                daily=dict.fromkeys(SCOPES, daily),
                capital=dict.fromkeys(SCOPES, "0"),
            )
            rows.append(r)
            checks.append(dict(summary=facts | {"number": i}, scopes=_extrema(r, masks)))
            drivers.append(dict(**facts, arm=i, events=[]))
    save_binary(out / "batch.bin", rows)
    save_binary(out / "checks.bin", checks)
    save_binary(out / "drivers.bin", dict(rows=drivers))
    write_json(
        out / "drivers-receipt.json", {"files": {"drivers.bin": sha256(out / "drivers.bin")}}
    )
    audit.analyze_search_extremes(root, out)
    result = read_binary(out / "extremes.bin", sha256(out / "extremes.bin"))
    assert len(result["rows"]) == 40
    example = result["rows"]["i01/I01Q03/12/olhc"]
    assert example["id"] == "choice-3"
    assert example["scopes"]["xt"]["extremes"]["rp"]["after"][0] == [0, 0, None, "7"]
    assert "I01Q03" in (out / "EXTREMES.md").read_text()
    (out / "drivers.bin").write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        audit.analyze_search_extremes(root, out)
