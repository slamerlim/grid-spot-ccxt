from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import mr_defense_report as report
from scripts import research_sweep as run
from scripts.mr_isolation_report import PERIODS, Row
from scripts.results_accounting import DAY, METRICS
from scripts.results_daily import SCHEMA
from scripts.results_viewer_jobs import DetailCatalog

IDS = [f"P12-D{i:02}-test" for i in range(1, 17)]


def test_defense_ranks_the_worse_shadow_first_and_excludes_dominated_rows() -> None:
    base = dict(screens=(True, True, True), dd=2, variance=1, tail=2, negative=1)
    rows = [
        dict(base, cid="sell", buy=8, sell=1, hold=4),
        dict(base, cid="buy", buy=1, sell=10, hold=1),
        dict(base, cid="middle", buy=5, sell=5, hold=2),
        dict(base, cid="dominated", buy=2, sell=10, hold=3),
        dict(base, cid="missing", buy=0, sell=None, hold=0),
    ]
    assert report._select(rows) == report._select(rows[::-1]) == ("middle", "buy")
    a, b, c = rows[:3]
    b["screens"] = (False, True, False)
    c["screens"] = (False, False, True)
    assert report._select([a, b, c]) == ("sell", "buy")
    assert report._select([a, c]) == ("sell", "middle")
    with pytest.raises(ValueError, match="fewer than two"):
        report._select([a, rows[-1]])


def _publish(root: Path, configs: list[Row]) -> None:
    root.mkdir()
    end = 1793491200000
    windows = dict(annual=[end - 365 * DAY, end], continuous=[end - 730 * DAY, end])
    study = dict(
        catalogue=configs,
        windows=windows,
        records={},
        policy="B1",
        capital=10000,
        calendar_sha256="same",
    )
    rows = []
    for cfg in configs:
        index = IDS.index(cfg["id"].split("-test")[0] + "-test")
        for period in PERIODS:
            months = int(period[:2])
            venues = {
                k: dict(available_months=months, active_months=months, buy_count=100, sell_count=80)
                for k in report.VENUES
            }
            net = months * 1000
            rows.append(
                dict(
                    config_id=cfg["id"],
                    mr_v1=cfg["mr_v1"],
                    packet=period,
                    period=period,
                    order=period[3:].upper(),
                    months=months,
                    days=365 * months // 12,
                    initial_capital=10000,
                    ending_equity=10000 + net,
                    monthly_equity_pct=10,
                    realized_pnl=net,
                    realized_loss=20,
                    realized_profit=net + 20,
                    holding_days=20 - index,
                    worst_realized_pnl_day=-20,
                    negative_realized_pnl_days=1,
                    full_coverage=True,
                    venues=venues,
                    buy_count=700,
                    sell_count=560,
                    wicks=dict(wick_buys=index, local_profit=100, wick_profit=index),
                    funding={"same": 10000},
                )
            )
    run.write_json(root / "study.json", study)
    run.write_json(root / "results.json", rows)
    digest = run.sha256(root / "results.json")
    run.write_json(
        root / "status.json",
        dict(
            status="COMPLETE",
            completed=len(rows),
            total=len(rows),
            results_sha256=digest,
            study_sha256=run.sha256(root / "study.json"),
        ),
    )
    run.write_json(root / "publication/status.json", dict(status="PUBLISHED"))
    for p in PERIODS:
        identity = dict(packet=p, study=digest)
        path = root / "publication/packs" / digest / p / "tmp"
        path.mkdir(parents=True)
        with closing(DetailCatalog(path, create=True)) as cat:
            for row in rows:
                if row["period"] != p:
                    continue
                cid = row["config_id"]
                start = end - row["days"] * DAY
                scope = dict(start_ms=start, end_ms=end, capital=10000, rp=row["realized_pnl"])
                cat.put(
                    "binding",
                    cid,
                    0,
                    dict(
                        source=digest,
                        uid=cid,
                        scenario=cid,
                        trade_hash=cid,
                        scopes=dict(total=scope),
                    ),
                )
                key = cid + "/total"
                cat.put(
                    "profit",
                    key,
                    0,
                    dict(
                        source=digest,
                        trade_hash=cid,
                        days=[[start // DAY + 1, str(row["realized_profit"])]],
                    ),
                )
                bars = []
                for t in range(start, end, DAY):
                    value = -20 if t == start else row["realized_pnl"]
                    bars.append([t, [[str(value)] * 4] * len(METRICS)])
                cat.put("days", key, 0, dict(data=bars))
            cat.commit(identity, complete=True)
        files = {k: run.sha256(path / k) for k in ("details.bin", "details.sqlite")}
        run.write_json(
            path / "manifest.json",
            dict(schema=SCHEMA, identity=identity, files=files, metrics=METRICS),
        )
        path.rename(path.with_name(run.sha256(path / "manifest.json")))


def test_verified_daily_data_and_isolated_stress_output(tmp_path: Path) -> None:
    root = tmp_path / "base"
    configs = [dict(id=k, mr_v1=dict(wick_minimum=True)) for k in IDS]
    _publish(root, configs)
    selected = report.select_finalists(root)
    assert selected == (IDS[0], IDS[-1])
    report.write_report(root)
    primary = (root / "defense-report.md").read_text()
    assert "10,00 | 10,00" in primary and "| 1,05 |" in primary
    assert "100/80 (24/24)" in primary
    original = run.read_json(root / "defense-report.json")
    assert original == dict(
        results_sha256=run.sha256(root / "results.json"), finalists=list(selected)
    )
    stress = tmp_path / "stress"
    _publish(
        stress,
        [
            dict(
                id=f"{cid}-{side}-oc",
                mr_v1=dict(wick_minimum=True, **{side + "_open_close_only": True}),
            )
            for cid in selected
            for side in ("buy", "sell")
        ],
    )
    report.write_report(root, stress)
    assert (root / "defense-report.md").read_text() == primary
    assert run.read_json(root / "defense-report.json") == original
    assert run.read_json(stress / "defense-report.json") == {
        "results_sha256": run.sha256(stress / "results.json"),
        "finalists": list(selected),
    }
    paired = (stress / "defense-report.md").read_text()
    assert paired.count("| BUY |") == paired.count("| SELL |") == 8
    broken = next((root / "publication/packs").rglob("details.bin"))
    broken.write_bytes(b"truncated")
    with pytest.raises(ValueError, match="checksum mismatch"):
        report.select_finalists(root)


def test_period_and_funding_cannot_be_swapped(tmp_path: Path) -> None:
    _publish(tmp_path / "two", [dict(id=k, mr_v1={}) for k in IDS[:2]])
    root = tmp_path / "two"
    _, study, cases = report._read(root, 2)
    scores = [report._score(k, cases) for k in IDS[:2]]
    assert scores[0]["tail"] == F(20, 19)
    assert scores[0]["dd"] == F(1, 5)
    assert scores[0]["screens"] == (True, True, True)
    c = cases[IDS[0], "24-olhc"]
    c["monthly_equity_pct"] = "99999999999999999999/10000000000000000000"
    c["wicks"]["local_profit"] = 0
    score = report._score(IDS[0], cases)
    assert score["screens"] == (False, False, True) and score["sell"] is None
    with pytest.raises(ValueError, match="incomplete MR comparison"):
        report.select_finalists(root)
    with pytest.raises(ValueError, match="different stress study"):
        report._stress(study, cases, (IDS[0], IDS[1]), dict(study, capital=1), {})
