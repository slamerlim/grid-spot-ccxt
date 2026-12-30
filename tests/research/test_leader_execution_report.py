"""Preposted strategies, simultaneous spent, coverage and exclusive TP ownership."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import leader_execution_report as audit
from scripts.run_global_tp_release import save_binary
from scripts.run_leader_execution import LEADERS
from scripts.tp_adaptive_panel import VENUES


def test_empty_control_is_paired_by_strategy_window_and_order(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = []
    for base, cid in LEADERS.items():
        for n, order in audit.WINDOWS:
            for control in (True, False):
                rows.append(
                    dict(
                        base=base,
                        months=n,
                        order=order,
                        folder=f"{n}-{order}",
                        config_id=cid + ("-empty-reset" if control else ""),
                        stage="empty-reset" if control else "prepost",
                        episodes=[dict(original=int(not control), scope="total")],
                        rp=n * (10 if control else 12),
                        peak=100 if control else 150,
                        exact_holding="3/2",
                        drawdown=3,
                        day_loss_pct=2,
                        active=1,
                        available=1,
                        venues={"gate": dict(buy=3, sell=2)},
                        daily={"total": [[0, [[0, 2, -3, 1]]]]},
                    )
                )
    audit.compare_empty(rows[::-1], tmp_path)
    result = (tmp_path / "REPORT.md").read_text()
    assert "10,000 → 8,000" in result and "снизился в **20**" in result
    assert "0 / 1 | 0 → 0 | 0 → 1" in result
    with pytest.raises(ValueError, match="incomplete or duplicate"):
        audit.compare_empty(rows[:-1] + rows[:1], tmp_path)
    rows[-1]["episodes"][0]["original"] = 0
    with pytest.raises(ValueError, match="empty exit"):
        audit.compare_empty(rows, tmp_path)


def test_report_uses_every_prepost_scenario_and_exact_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        audit,
        "_cover",
        lambda n: dict(months=list(map(str, range(n))), observed_day_masks=[[1] * 7] * n),
    )
    empty: dict[str, Any] = dict(
        signals=0, completed=0, empty=0, pending=0, taken_over=0, sells=0, rp="0"
    )
    venue_highs = dict(spent={"high": ["50"]}, quote_used={"high": ["40"]})
    scopes: dict[str, Any] = {v: dict(tp=empty, extremes=venue_highs) for v in VENUES}
    scopes["gate"]["tp"] = dict(empty, signals=3, pending=1, empty=1, taken_over=1)
    scopes["total"] = dict(
        tp=dict(empty, signals=1, completed=1, sells=1, rp="3"),
        extremes=dict(spent={"high": ["100"]}, quote_used={"high": ["215/2"]}),
    )
    starts = {v: list(range(s["tp"]["signals"])) for v, s in scopes.items()}
    rows: list[dict[str, Any]] = []
    records = {}
    for b in "ABCDE":
        for n, o in audit.WINDOWS:
            name = b + "-prepost"
            missing = int(b == "C" and o == "olhc" and n == 12)
            rp = F(n * (12 if b == "C" else 10))
            if b == "B" and n == 12 and o == "olhc":
                rp -= F(1, 10**24)
            if b in ("D", "E") and n == 24:
                rp /= 2
            venues, daily = {}, {}
            for v in VENUES:
                count = n - (missing if v == "xt" else 0)
                venues[v] = dict(
                    buy=count,
                    sell=count,
                    buy_months=[1] * count + [0] * (n - count),
                    sell_months=[1] * count + [0] * (n - count),
                    active=count,
                    available=n,
                    days=30 * n,
                    sell_days=count,
                )
                local = str(rp - 6) if v == "gate" else "1"
                daily[v] = [[0, [[], [local] * 4]]]
            meta = dict(base=b, stage="prepost", id=name, months=n, order=o, trade_hash=name)
            rows.append(
                dict(
                    meta,
                    rp=str(rp),
                    peak=100,
                    peak_sum=350,
                    best_day_rp=12,
                    active=7 * n - missing,
                    available=7 * n,
                    venues=venues,
                    daily=daily,
                    exact_holding="5/2",
                    sell_pct=3,
                    wait_days=None,
                    drawdown="4",
                    day_loss_pct="2",
                    tp=starts,
                )
            )
            records[f"{name}/{n}/{o}"] = dict(meta, scopes=scopes)
    assert len(rows) == len(records) == 20
    save_binary(
        tmp_path / "extremes.bin",
        dict(schema="grid-leader-execution-extremes-v1", rows=records),
    )
    audit.report(rows[::-1], tmp_path)
    main = (tmp_path / "REPORT.md").read_text()
    assert "прошли **2 из 5**" in main and "выполнили **A**" in main
    assert "| A | 10,00 / 10,00 | 10,00 / 10,00 | 10,000 | 9,00 |" in main
    assert "prepost" in main and not any(k in main for k in ("archive", "current", "R12", "R13"))
    amounts = (tmp_path / "EXECUTION.md").read_text()
    assert "| A | 120,00 | 100,00 | 350,00 | 107,50 | 10,000 |" in amounts
    venues_text = (tmp_path / "VENUES.md").read_text()
    assert "| xt | 11 | 11 | 1,00 | 50,00 | 40,00 | 11/12 | 11/360 |" in venues_text
    assert "| gate | 3 | 0 | 1 | 1 | 1 | 0 | 0,00 |" in venues_text
    assert "| **Глобальный** | 1 | 1 | 0 | 0 | 0 | 1 | 3,00 |" in venues_text
    with pytest.raises(ValueError, match="incomplete prepost panel"):
        audit.report(rows[:-1] + [rows[0]], tmp_path)
    with pytest.raises(ValueError, match="incomplete prepost panel"):
        audit.report([dict(rows[0], stage="current"), *rows[1:]], tmp_path)
    with pytest.raises(ValueError, match="mismatched venue RP"):
        audit.report([dict(rows[0], rp="1"), *rows[1:]], tmp_path)
    rows[0]["trade_hash"] = "changed"
    with pytest.raises(ValueError, match="unmatched execution journal"):
        audit.report(rows, tmp_path)


def test_tp_outcomes_must_account_for_every_signal() -> None:
    counts: dict[str, Any] = dict(signals=2, completed=1, empty=0, pending=0, taken_over=0)
    with pytest.raises(ValueError, match="TP signals disagree"):
        audit._tp(dict(tp={"gate": [1, 2]}, scopes={"gate": {"tp": counts}}), "gate")
