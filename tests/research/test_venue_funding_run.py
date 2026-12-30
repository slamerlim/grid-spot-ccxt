import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import research_sweep as run
from scripts import run_venue_funding as exp
from scripts.run_delist_study import PERIODS
from scripts.run_global_tp_release import WINDOWS
from scripts.venue_funding_inputs import VENUES


def test_exact_sizing_and_no_history() -> None:
    empty = dict.fromkeys(VENUES, F())
    split = exp.allocate(empty, "equal")
    assert exp.allocate(empty, "demand") == split
    amounts = list(map(F, split.values()))
    assert sum(amounts) == 10_000 and max(amounts) - min(amounts) == F(1, 10**6)
    need = {**empty, "gate": F(1), "htx": F(3)}
    weighted = exp.allocate(need, "demand")
    assert sum(map(F, weighted.values())) == 10_000
    for v in VENUES:
        assert abs(F(weighted[v]) - F(5000, 7) - 1250 * need[v]) < F(1, 10**6)
    assert exp.allocate(need, "equal") == split
    with pytest.raises(ValueError):
        exp.allocate({**need, "gate": F(-1)}, "demand")


def test_same_wallets_across_orders_no_profit_selection() -> None:
    a = dict.fromkeys(VENUES, "0")
    b = dict(a)
    a["gate"], b["kucoin"] = "71/2", "113/3"
    reports = {"ohlc": {"full-X": a}, "olhc": {"full-X": b}}
    batch = {"configurations": [{"id": "full-X"}], "labels": ["X"]}
    w = exp.allocation_table(batch, reports)["X"]
    assert w["demand"] == exp.allocate(exp.estimates(b, a), "demand")
    assert F(w["demand"]["kucoin"]) > F(w["demand"]["gate"]) > F(w["demand"]["htx"])
    assert w["prior"] == {"ohlc": a, "olhc": b}
    del b["xt"]
    with pytest.raises(ValueError):
        exp.allocation_table(batch, reports)


@pytest.mark.parametrize("window", ["continuous", "annual"])
def test_no_overlap_no_position_carry(
    tmp_path: Path, window: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exp, "verified", lambda p, sha: p)
    monkeypatch.setattr(run, "read_json", lambda p: {"limits": {}})
    start, end = WINDOWS[window]
    b = {
        "name": "x",
        "settings": {"start_ms": start, "end_ms": end, "single_daily_v1": True},
        "configurations": [{"id": "P12"}],
        "cache": "complete",
        "labels": ["P12"],
    }
    rules = {k: {"policy": "B1", "sha256": k} for k in ["prior-calendar.json", "calendar.json"]}
    src: tuple[exp.Row, exp.Row, exp.Row] = (
        {"delistings_v1": {"mode": "block_all"}},
        rules,
        {"complete": {}},
    )
    prior = exp.plan_for(tmp_path, src, b, "prior", {})
    actual = exp.plan_for(
        tmp_path,
        src,
        b,
        "demand",
        {"P12": {"demand": exp.allocate(dict.fromkeys(VENUES, F()), "demand")}},
    )
    assert prior["start_ms"] == start - 30 * 86_400_000
    assert prior["end_ms"] == actual["start_ms"] == start and actual["end_ms"] == end
    assert prior["market_rules_v1"]["sha256"] == (
        "prior-calendar.json" if window == "continuous" else "calendar.json"
    )
    assert all(
        p["market_rules_v1"]["policy"] == "B1"
        and p["delistings_v1"]["mode"] == "block_all"
        and not p["resume"]
        for p in (prior, actual)
    )
    assert prior["output_dir"] != actual["output_dir"] and b["configurations"] == [{"id": "P12"}]
    assert sum(map(F, actual["configurations"][0]["venue_funding_v1"].values())) == 10000


def test_goal_depends_on_opening_capital_in_both_periods_and_orders() -> None:
    rows = [
        dict(
            label="Q12",
            funding_policy="Поровну",
            period=p,
            months=int(p[:2]),
            venues={"xt": {"active_months": 7, "available_months": 7}},
            holding_days="1/2",
            max_drawdown="110",
            spent_peak="100",
            rp=str(int(p[:2]) * 1000),
        )
        for p in PERIODS
    ]
    assert exp.summary(rows)["ranking"][0]["hits_all_four"]
    rows[-1]["rp"] = "11999"
    assert not exp.summary(rows)["ranking"][0]["hits_all_four"]
    assert not exp.summary(rows[:-1])["ranking"]


def measured_row(period: str, label: str, **kw: str) -> exp.Row:
    return dict(
        label=label,
        period=period,
        months=int(period[:2]),
        rp=str(100 * int(period[:2])),
        max_drawdown="20",
        holding_days="1",
        venues={},
        funding_policy=exp.MEASURE_POLICY,
        required_capital="1000" if period.endswith("ohlc") else "2000",
        **kw,
    )


def test_measurement_uses_each_runs_actual_demand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(exp, "verified", lambda p, sha: p)
    monkeypatch.setattr(run, "read_json", lambda p: {"limits": {}})
    start, end = WINDOWS["annual"]
    batch = dict(
        name="12-ohlc-observed-r60-tp",
        period="12-ohlc",
        settings=dict(start_ms=start, end_ms=end),
        configurations=[{"id": "P12"}],
        cache="complete",
        labels=["P12"],
    )
    src: tuple[exp.Row, exp.Row, exp.Row] = (
        {},
        {"calendar.json": {"policy": "B1"}},
        {"complete": {}},
    )
    plan = exp.plan_for(tmp_path, src, batch, exp.UNLIMITED, {})
    assert plan["start_ms"] == start and plan["end_ms"] == end
    assert plan["configurations"] == [dict(id="P12", measure_venue_funding_v1=True)]
    with pytest.raises(ValueError, match="unexpected wallet"):
        exp.plan_for(tmp_path, src, batch, exp.UNLIMITED, {"P12": {}})
    rows = [measured_row(p, "P12") for p in PERIODS]
    ranked = exp.summary(rows)
    assert ranked["denominator"] == "required_capital"
    assert ranked["ranking"][0]["worst_pct"] == 5
    assert ranked["ranking"][0]["worst_dd_pct"] == 2


@pytest.mark.parametrize("mismatch", [None, "period", "settings", "cache", "overflow"])
def test_parallel_packets_share_only_compatible_inputs(
    monkeypatch: pytest.MonkeyPatch, mismatch: str | None
) -> None:
    def inventory(*, capped: bool) -> dict[str, exp.Row]:
        assert capped
        index = {}
        for period in PERIODS:
            for keep, extra in exp.PACKET_MERGES.items():
                for suffix, count in ((keep, 4), (extra, 12 + int(mismatch == "overflow"))):
                    labels = [f"{suffix}-{i}" for i in range(count)]
                    index[f"{period}-{suffix}"] = dict(
                        period=period,
                        settings={"order": period[3:]},
                        cache=keep,
                        labels=labels,
                        configurations=[{"id": label} for label in labels],
                    )
        if mismatch in ("period", "settings", "cache"):
            index[f"24-ohlc-{exp.TP_SUFFIX}"][mismatch] = "other"
        return index

    monkeypatch.setattr(exp, "inventory", inventory)
    study: exp.Row = {"tp_freshness_v1": exp.TP_POLICY}
    old = exp.study_batches(study)
    assert old == inventory(capped=True)
    study["parallel_packets_v1"] = True
    if mismatch:
        with pytest.raises(ValueError, match="incompatible funding packets"):
            exp.study_batches(study)
        return
    merged = exp.study_batches(study)
    assert len(merged) * 2 == len(old)
    for period in PERIODS:
        for keep, extra in exp.PACKET_MERGES.items():
            name = f"{period}-{keep}"
            for key in ("labels", "configurations"):
                assert merged[name][key] == old[name][key] + old[f"{period}-{extra}"][key]


def test_hourly_and_two_hourly_controls_stay_in_separate_packets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The pinned engine treats these two controls as duplicate parameters.
    def inventory(*, capped: bool) -> dict[str, exp.Row]:
        return {
            f"{p}-{suffix}": dict(
                period=p,
                settings={},
                cache="original30" if suffix.startswith("original30") else "observed",
                labels=[label],
                configurations=[dict(id=label, **options)],
            )
            for p in PERIODS
            for suffix, label, options in (
                ("original30-r60-1a", "B", {"two_hour_review_v1": True}),
                ("original30-r60-1b", "B03", {}),
                ("observed-r60-1", "Q10", {"global_tp_pct": "2"}),
                (exp.TP_SUFFIX, "Q10-g8", {"global_tp_pct": "8"}),
            )
        }

    monkeypatch.setattr(exp, "inventory", inventory)
    rows = exp.study_batches(dict(tp_freshness_v1=exp.TP_POLICY, parallel_packets_v1=True))
    for period in PERIODS:
        assert rows[f"{period}-original30-r60-1a"]["labels"] == ["B"]
        assert rows[f"{period}-original30-r60-1b"]["labels"] == ["B03"]
        assert rows[f"{period}-observed-r60-1"]["labels"] == ["Q10", "Q10-g8"]


@pytest.mark.parametrize("reject", [False, True])
def test_parallel_results_require_audit_and_keep_publication_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reject: bool
) -> None:
    periods = ("24-ohlc", "24-olhc", "12-ohlc", "12-olhc")
    study = dict(
        measure_venue_funding_v1=True,
        policies={exp.UNLIMITED: exp.MEASURE_POLICY},
        groups=[["a"], ["b"]],
        comparisons=8,
        binary_sha256="build",
    )
    idx = {f"{p}-{label}": dict(period=p, labels=[label]) for label in ("a", "b") for p in periods}
    audited = []

    def replay(
        root: Path,
        binary: Path,
        plans: dict[str, exp.Row],
        *,
        readers: int,
        engine_threads: int,
        on_verified: Callable[[str], None],
    ) -> None:
        assert (readers, engine_threads) == (5, 32)
        assert [name[:2] for name in plans] == ["24"] * 4 + ["12"] * 4
        for name in reversed(plans):
            on_verified(name)
            if reject:
                break

    def evaluate(
        folder: Path, plan: exp.Row, batch: exp.Row, kind: str, digest: str
    ) -> list[exp.Row]:
        assert plan == batch and kind == exp.UNLIMITED and digest == "build"
        if reject:
            raise ValueError("audit refused")
        audited.append(folder.name)
        return [measured_row(batch["period"], batch["labels"][0], packet=folder.name)]

    monkeypatch.setattr(exp, "replay", replay)
    monkeypatch.setattr(exp, "plan_for", lambda root, src, b, kind, wallets: b)
    monkeypatch.setattr(exp, "evaluate", evaluate)
    # One test worker keeps audits in the reverse order supplied by the simulated engines.
    monkeypatch.setattr(exp, "ProcessPoolExecutor", lambda **kw: ThreadPoolExecutor(max_workers=1))
    (tmp_path / "checks").mkdir()
    results: list[exp.Row] = []
    progress = []

    def run_packets() -> None:
        exp.parallel_replay(
            tmp_path,
            tmp_path / "binary",
            study,
            idx,
            ({}, {}, {}),
            results,
            lambda phase, **kw: progress.append(kw["verified_packets"]),
        )

    if reject:
        with pytest.raises(ValueError, match="audit refused"):
            run_packets()
        assert not results and not list((tmp_path / "checks").iterdir())
        assert not (tmp_path / "results.json").exists()
        return
    run_packets()
    assert progress == list(range(9))
    assert [r["packet"] for r in results] == [f"{key}-unlimited" for key in idx]
    assert audited[0] == results[-1]["packet"]
    assert json.loads((tmp_path / "results.json").read_bytes()) == results
    assert run.read_json(tmp_path / "comparison.json") == exp.summary(results)
    for row in results:
        assert run.read_json(tmp_path / "checks" / (row["packet"] + ".json")) == {"rows": [row]}
