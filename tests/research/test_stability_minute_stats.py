from fractions import Fraction as F
from typing import Any

import pytest

from scripts import stability_leader_archive as evidence
from scripts import stability_leader_stats as stats
from scripts import stability_minute_stats as minute
from scripts import stability_top_stats as top
from scripts.stability_independent import ARMS as INDEPENDENT
from scripts.stability_minute import ARMS

Row = dict[str, Any]


def _rows() -> list[Row]:
    rows = []
    for arm in ARMS:
        for n, order in stats.CASES:
            gain = max(2, arm.number) + (order == "olhc")
            peak = ["100"] * n
            covered = ([5] + [6] * 11 if n == 24 else []) + [6] * 5 + [7] * 7
            active = covered.copy()
            if arm.number == 14:
                active[-1] -= 1
                peak[-1] = "500"
            cid = arm.config()["id"]
            rows.append(
                dict(
                    id=cid,
                    number=arm.number,
                    family=arm.family,
                    cids=[cid],
                    weights=[1],
                    months=n,
                    order=order,
                    trade_hash=f"fill-{arm.number}-{n}-{order}",
                    buy_policy="skip",
                    monthly_rp=[str(gain + i % 3 - 1) for i in range(n)],
                    monthly_peak=peak,
                    monthly_active=active,
                    monthly_available=covered,
                    rp=str(gain * n),
                    peak=peak[-1],
                    peak_sum=peak[-1],
                    active=sum(active),
                    available=sum(covered),
                    hold_days=3.0,
                    exact_holding="3",
                    wait_days=float(arm.number),
                    drawdown="1",
                    dd_pct=1.0,
                    shock_pct=2.0,
                    sell_pct=50.0,
                    best_day_pct=1.0,
                    best_day_rp="1",
                    venues={"xt": dict(buy=1, sell=1, active=1, days=2, sell_days=1)},
                    tp={"total": [], "xt": []},
                )
            )
    return rows


def test_r11_model_keeps_matching_controls_and_archive_distinct() -> None:
    paths = stats._match(_rows(), minute.ROSTER)
    model = minute._model(paths, {"old": paths["M04"]})
    scores = {r["id"]: r for r in model["ranking"]}
    assert scores["M10"]["feasible"] and F(scores["M10"]["worst_rp"]) == 10
    assert scores["M01"]["pareto"] < scores["M02"]["pareto"]
    assert not scores["M14"]["feasible"]
    assert len({tuple(x.values()) for x in model["settings"].values()}) == 14
    assert [(x["a"], x["b"]) for x in model["contrasts"] if x["field"] == "release"] == [
        ("M11", "M03"),
        ("M12", "M04"),
        ("M13", "M05"),
        ("M14", "M06"),
    ]
    cohorts = model["cohorts"]
    bias = cohorts["R2–R11"]["bias"]
    assert bias["unique"] == 13
    assert bias["dsr"]["ohlc"]["raw_trials"] == 15
    assert bias["pbo"]["splits"] == 70
    # The final month with missing activity and a larger peak cannot affect the choice.
    assert [w["choice"] for w in cohorts["Все"]["walk"]] == ["M14"] * 4
    assert not cohorts["Все"]["walk"][-1]["held_scores"]["M14"]["covered"]
    batch = model["experiment"]["next_batch"]
    assert len({x["field"] for x in batch}) == len(batch) == 3
    assert all(minute.DESIGN[x["parent"]]["release"] and type(x["new"]) is int for x in batch)
    assert "R2–R11" in stats._report(model)


def test_archive_alias_requires_same_financials_and_never_relabels_inputs() -> None:
    rows = _rows()
    empty = dict(
        rows={}, counts=dict(mixed_raw=0, mixed_unique=0), aliases={}, labels={}, pairs=[], panel={}
    )
    prior = evidence._append(empty, rows[:4], "sample", [(1, "M01", rows[0]["id"])])
    # Only the parent labels are needed to form the paired contrast table.
    for arm in ARMS:
        prior["labels"][f"stability-r10/{arm.parent}"] = prior["labels"]["sample/M01"]
    archive = minute._merge(prior, rows[::-1])
    assert archive["counts"]["added"] == 52 and archive["counts"]["repeated"] == 4
    assert len(archive["both"]) == 28 and len(archive["four"]) == 14
    assert len(archive["controls"]) == 36
    text = evidence._report(archive)
    assert "M07 → M08" in text and "M14 → M06" in text
    assert len(prior["aliases"]) == 4
    rows[0]["rp"] = "0"
    with pytest.raises(ValueError, match="financial results"):
        minute._merge(prior, rows)


def test_reject_changed_control_wrong_order_and_inconsistent_calendar() -> None:
    rows = _rows()
    for replacement in (
        rows[1],
        dict(rows[0], id=rows[4]["id"]),
        dict(rows[0], monthly_available=[6] * 12),
    ):
        with pytest.raises(ValueError, match="R11"):
            stats._match([replacement, *rows[1:]], minute.ROSTER)


def test_r11_without_full_coverage_preserves_gate_and_missing_wait() -> None:
    rows = _rows()
    for r in rows:
        r["active"] -= 1
        r["monthly_active"][0] -= 1
        r["wait_days"] = None
    model = minute._model(stats._match(rows, minute.ROSTER), {})
    assert not any(x["feasible"] for x in model["ranking"])
    assert all(x["wait_days"] is None for x in model["ranking"])
    assert all(x["choice"] is None for x in model["cohorts"]["Все"]["walk"])
    assert F(model["experiment"]["parent_coverage"]) < 1
    assert len(model["experiment"]["next_batch"]) == 3
    assert "наибольшим покрытием" in stats._report(model)


def test_independent_panel_reuses_controls_but_proposes_only_new_cycles() -> None:
    rows = _rows()
    current = []
    for row in rows[:40]:
        arm = INDEPENDENT[row["number"] - 1]
        cid = arm.config()["id"]
        # One exact replay. Other scenarios have new hashes but the same monthly returns.
        identity = row["trade_hash"] if arm.number == 1 else "new-" + row["trade_hash"]
        current.append(dict(row, id=cid, cids=[cid], family=arm.family, trade_hash=identity))
    old = stats._match(rows, minute.ROSTER)
    new = stats._match(current[::-1], minute.NEXT_ROSTER, study="R12")
    model = minute._model(new, {}, old)
    effects = [x for x in model["contrasts"] if x["field"] == "independent"]
    assert [(x["a"], x["b"]) for x in effects] == [(a.parent, a.family) for a in INDEPENDENT]
    assert all(x["changes"] == ["0"] * 4 for x in effects)
    assert len(model["ranking"]) == 24 and model["cohorts"]["R11 и R12"]["bias"]["unique"] == 13
    assert len(model["experiment"]["next_batch"]) == 3
    assert all(x["parent"] in new for x in model["experiment"]["candidates"])
    assert "В группе R12" in stats._report(model)

    empty = dict(
        rows={}, counts=dict(mixed_raw=0, mixed_unique=0), aliases={}, labels={}, pairs=[], panel={}
    )
    roster = [(a.number, a.family, a.config()["id"]) for a in ARMS]
    before = evidence._append(empty, rows, "stability-r11", roster)
    after = minute._merge(before, current, "parent")
    assert after["counts"]["added"] == 36 and len(after["controls"]) == 20
    assert after["controls"][0]["after"] == after["controls"][0]["before"]
    assert "M10 → N10" in evidence._report(after)
    original = minute._leaders(before, {})
    leaders = minute._leaders(after, {}, original)
    assert leaders[: len(original)] == original
    assert all(x["study"] == "stability-r12" for x in leaders[len(original) :])
    assert len(leaders) == len(original) + 2
    # A valid calendar on its own can still differ from its matched control.
    for row in current:
        if row["months"] == 12:
            row["monthly_available"] = row["monthly_active"] = [7] * 7 + [6] * 5
    with pytest.raises(ValueError, match="incompatible"):
        minute._model(stats._match(current, minute.NEXT_ROSTER, study="R12"), {}, old)


def test_worst_of_orders_wins_with_ties_and_unpaired_separate() -> None:
    cases, rows = {}, {}
    pairs = []
    for cid, rates in (
        ("A", ("99", "3")),
        ("B", ("11", "10")),
        ("C", ("10", "12")),
        ("D", ("102",)),
    ):
        if len(rates) == 2:
            pairs.append([cid + "ohlc", cid + "olhc"])
        for i, value in enumerate(rates):
            order = ("ohlc", "olhc")[i]
            uid = cid + order
            cases[uid] = dict(
                study="sample",
                cid=cid,
                price_order=order,
                scenario="x/" + order,
                trade_hash=uid,
                other=cid + ("olhc", "ohlc")[i],
            )
            rows[uid] = dict(
                trade_hash=uid,
                order=order,
                legacy=True,
                months=12,
                rate=value,
                without_best="1",
                dd="1",
                sell_floor="1/2",
                holding="1",
                active=79,
                possible=79,
            )
    archive = dict(labels={}, pairs=pairs, rows=rows, aliases={uid: uid for uid in rows})
    selected = minute._leaders(archive, cases)
    assert [(r["order"], r["name"]) for r in selected] == [
        ("", "B · x"),
        ("", "C · x"),
        ("ohlc", "D · x"),
    ]
    cases["Bohlc"]["other"] = "Colhc"
    with pytest.raises(ValueError, match="incompatible"):
        minute._leaders(archive, cases)


def test_top_panel_has_eight_matched_pairs_per_factor() -> None:
    roster = {**top.RETAINED, **top.ROSTER}
    rows = []
    for family, (number, cid) in roster.items():
        for row in _rows()[4 * (number - 1) : 4 * number]:
            rows.append(dict(row, family=family, id=cid, cids=[cid]))
    paths = stats._match(rows, roster, study="R13")
    model = top._model(paths)
    assert model["ids"].keys() == roster.keys()
    for field in top.FACTORS:
        assert sum(x["field"] == field for x in model["contrasts"]) == 8
    batch = model["experiment"]["next_batch"]
    assert {(x["field"], x["new"]) for x in batch} == {("top", 30), ("review", 30)}
    assert len(model["cohorts"]["Все"]["walk"]) == 4
    assert model["cohorts"]["Все"]["bias"]["pbo"]["splits"] == 70
    assert "M01" not in stats._report(model)
    paths.pop("N03")
    with pytest.raises(ValueError, match="incompatible"):
        top._model(paths)
