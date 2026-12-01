from __future__ import annotations

import copy
import hashlib
import json
import zlib
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts.portfolio_risk_matrix import ORDERS, _policies, _policy_key
from scripts.portfolio_risk_priority_report import BASELINE, _calendar, _checked_scores, publish
from scripts.results_accounting import MONTH_FIELDS, shard_descriptor
from scripts.results_viewer_jobs import DetailCatalog


def _rows(native: str, pnl: int, selection: dict[str, Any] | None) -> tuple[Any, ...]:
    bounds = _calendar()
    month_rows, closed = [], []
    for i, (start, end) in enumerate(zip(bounds[:-1], bounds[1:], strict=True)):
        fields = dict(
            start_ms=start,
            end_ms=end,
            complete_month=True,
            peak_spent="100",
            total_pnl=str(pnl if i == 0 else 0),
        )
        month_rows.append([fields.get(k) for k in MONTH_FIELDS])
        closed.append([start, "10" if i == 0 else "0", "-1/2" if i == 0 else "0"])
    table = dict(
        config_id=native,
        start_ms=bounds[0],
        end_ms=bounds[-1],
        return_pct=str(pnl),
        total_pnl=str(pnl),
        profit_closed="10",
        rp="-1/2",
        spent_max="100",
        trade_hash="ab" * 32,
        buy_count=2,
        sell_count=1,
    )
    scores = [[int(pnl > 0), int(pnl > 10), str(pnl)], [1, 0, "10"], [0, 0, "-1/2"]]
    risk = dict(id=native, scores=scores, selection=selection, closed_by_month={"total": closed})
    return table, month_rows, risk


def _shard(
    root: Path,
    base: str,
    order: str,
    arm: str,
    roster: list[dict[str, Any]],
    study: str,
) -> dict[str, Any]:
    path = root / base / order / arm
    path.mkdir(parents=True)
    baseline = arm == BASELINE
    first = 5 if baseline else 0
    items = [None] if baseline else list(roster)
    end = first + len(items)
    identity = dict(
        first=first, end=end, study=study, scenario=f"priority/{base}/{arm}/overall/{order}/matrix"
    )
    with closing(DetailCatalog(path, create=True)) as cat:
        table_rows = []
        for ordinal, policy in enumerate(items, first):
            native = (
                base if policy is None or policy == roster[0] else base + "+" + _policy_key(policy)
            )
            pnl = (10 if order == "olhc" else -2) if baseline else (13 if order == "olhc" else 11)
            table, months, risk = _rows(native, pnl, policy)
            table_rows.append(table)
            cat.put(
                "binding",
                "total",
                ordinal,
                dict(
                    config_id=native,
                    trade_hash=table["trade_hash"],
                    pairs={"sha256": "fe" * 32, "rows": 109},
                ),
            )
            cat.put("months", "total", ordinal, {"scopes": {"total": months}})
            cat.put("pair_months", "total", ordinal, {"pairs": []})
            cat.put("risk", "total", ordinal, risk)
        fields = list(table_rows[0])
        cat.put(
            "table",
            "total",
            first,
            dict(fields=fields, rows=[[r[k] for k in fields] for r in table_rows]),
        )
        cat.commit(identity, complete=True)
    desc = shard_descriptor(path, root, first, end)
    (path / "verified.json").write_text(json.dumps({**desc, "identity": identity}))
    return desc


def test_publish_complete_binary_with_paired_baselines(tmp_path: Path) -> None:
    ids = [f"id-{i}" for i in range(6)]
    roster = _policies({"id": BASELINE})
    parts = {
        cid: {
            o: {arm: _shard(tmp_path, cid, o, arm, roster, "abc") for arm in (BASELINE, "risk")}
            for o in ORDERS
        }
        for cid in ids
    }
    receipt = publish(tmp_path, ids, roster, parts, "abc", roster[0])
    assert receipt["trajectories"] == 444
    data = (tmp_path / receipt["report"]["path"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == receipt["report"]["sha256"]
    report = msgpack.unpackb(zlib.decompress(data), raw=False)
    for config in report["configurations"].values():
        rows = config["rankings"]["total_pnl"]
        assert len(rows) == 37 and rows[-1]["id"] == BASELINE
        row = rows[0]
        assert (row["positive_months"], row["months_above_10_pct"], row["worst_usdt"]) == (
            1,
            1,
            "11",
        )
        assert (row["delta_positive_months"], row["delta_months_above_10_pct"]) == (1, 1)
        assert row["delta_vs_baseline"] == {"olhc": "3", "ohlc": "13"}
        assert config["rankings"]["p"][0]["months_above_10_pct"] == 0
        assert Fraction(config["rankings"]["rp"][0]["worst_usdt"]) == Fraction(-1, 2)

    with pytest.raises(ValueError, match="model grid"):
        publish(tmp_path, ids, [*roster[:-1], roster[0]], parts, "abc", roster[0])
    wrong = copy.deepcopy(parts)
    wrong[ids[0]]["ohlc"] = wrong[ids[0]]["olhc"]
    with pytest.raises(ValueError, match="different comparison"):
        publish(tmp_path, ids, roster, wrong, "abc", roster[0])
    with pytest.raises(ValueError, match="priority configuration roster"):
        publish(tmp_path, ids[:-1], roster, parts, "abc", roster[0])
    broken = tmp_path / parts[ids[0]]["olhc"]["risk"]["directory"] / "details.bin"
    with broken.open("ab") as handle:
        handle.write(b"x")
    with pytest.raises(ValueError, match="checksum"):
        publish(tmp_path, ids, roster, parts, "abc", roster[0])


@pytest.mark.parametrize("failure", ["rp", "month", "peak", "threshold", "missing", "closed_p"])
def test_rejects_financial_or_calendar_disagreement(failure: str) -> None:
    table, months, risk = _rows("test", 10, None)
    if failure == "rp":
        table["rp"] = "1/2"
    elif failure == "month":
        months[7][0] = months[6][0]
    elif failure == "peak":
        table["spent_max"] = "101"
    elif failure == "threshold":
        risk["scores"][0][1] = 1
    elif failure == "missing":
        months.pop()
    else:
        risk["closed_by_month"]["total"][0][1] = "-1/8"
    with pytest.raises(ValueError):
        _checked_scores(table, months, risk, _calendar())
