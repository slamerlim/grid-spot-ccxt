from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from scripts import stability_validation as sv
from scripts.tp_adaptive_model import predict


def _panel() -> list[dict[str, Any]]:
    rows = []
    for i, (family, seats, delay) in enumerate(product(sv.K, (False, True), (False, True))):
        for n, order in product((12, 24), ("ohlc", "olhc")):
            monthly = [str(9 + i + j % 3) for j in range(n)]
            available = [5] * (n // 2) + [7] * (n // 2)
            rows.append(
                dict(
                    id=f"c{i:02d}",
                    family=family,
                    seats=seats,
                    delay=delay,
                    months=n,
                    order=order,
                    monthly_rp=monthly,
                    rp=str(sum(map(F, monthly))),
                    peak="100",
                    monthly_peak=["100"] * n,
                    hold_days=i + 1.0,
                    sell_pct=80.0 - i,
                    active=sum(available),
                    available=sum(available),
                    monthly_active=available.copy(),
                    monthly_available=available,
                    dd_pct=1.0 + i,
                    shock_pct=2.0 + i,
                    best_day_pct=3.0 + i,
                    best_day_rp=str(3 + i),
                )
            )
    return rows


def test_matched_analysis(tmp_path: Path) -> None:
    rows = _panel()
    result = sv.analyze(rows, tmp_path)
    assert result["ranking"][0]["id"] == "c00"
    assert result["ranking"][0]["feasible"]
    assert F(result["ranking"][0]["worst_rp"]) == 10
    assert F(result["ranking"][0]["without_best"]) == F("9.75")
    assert result["bias"]["pbo"]["splits"] == 70
    assert result["bias"]["dsr"]["olhc"]["raw_trials"] == 20
    assert all(f["choice"] == "c19" for f in result["walk_forward"])
    pairs = result["experiment"]["next_batch"]
    assert len(pairs) == 5 and len({r["parent"] for r in pairs}) == 5
    assert all(r["k"][1] - r["k"][0] == 4 and r["leg"] in ("A", "B", "C") for r in pairs)
    assert (tmp_path / "VALIDATION.md").is_file() and (tmp_path / "validation.bin").is_file()
    assert sv.analyze(rows[::-1], tmp_path) == result
    assert "placement" not in result


def _corrected() -> list[dict[str, Any]]:
    rows = _panel()
    for r in rows:
        mode = "skip" if r["delay"] else "wait"
        r["id"] = f"{r['family']}-{'seats' if r['seats'] else 'global'}-{mode}"
        r.update(buy_policy=mode, delay=True)
    return rows


def test_corrected_policies(tmp_path: Path) -> None:
    rows = _corrected()
    result = sv.analyze(rows, tmp_path)
    assert len(result["placement"]) == 10
    assert all(p["wins"] == 4 and p["ties"] == 0 for p in result["placement"])
    assert result["placement"][0] == dict(
        wait="A-seats-wait",
        skip="A-seats-skip",
        wins=4,
        ties=0,
        worst_change="1",
        without_best_change="11/12",
        holding_change=1.0,
    )
    report = (tmp_path / "VALIDATION.md").read_text()
    assert "Все скачки цены сохранены" in report and "разрывах масштаба" not in report
    assert "Влияние постановки BUY" in report
    # Same binary design as R1 when the second policy is encoded as the varying bit.
    # Using the constant delay flag would collapse wait and skip onto one GP point.
    equivalent = [dict(r, delay=r["buy_policy"] == "skip") for r in rows]
    for r in equivalent:
        del r["buy_policy"]
    assert result["experiment"] == sv._experiment(sv._match(equivalent))
    assert len(result["experiment"]["next_batch"]) == 5
    assert sv.analyze(rows[::-1], tmp_path) == result


def test_reject_mixed_buy_policies() -> None:
    rows = _corrected()
    incomplete = rows[0].copy()
    del incomplete["buy_policy"]
    for broken in (
        incomplete,
        dict(rows[0], delay=False),
        dict(rows[0], buy_policy="normal"),
        dict(rows[0], buy_policy="skip"),
    ):
        with pytest.raises(ValueError):
            sv._match([broken, *rows[1:]])
    with pytest.raises(ValueError):
        sv._match([dict(r, buy_policy="wait") for r in rows])


def _neighbors() -> list[dict[str, Any]]:
    rows = _panel()
    for r in rows:
        is_high = r["delay"]
        suffix = ("k14", "k18") if r["family"] == "A" else ("cap2", "cap3")
        r.update(
            id=f"{r['family']}-{'seats' if r['seats'] else 'global'}-skip-{suffix[is_high]}",
            variant="high" if is_high else "low",
            delay=True,
            buy_policy="skip",
        )
        if not r["seats"] or r["id"] == "B-seats-skip-cap3":
            r["monthly_active"][0] -= 1
            r["active"] -= 1
    return rows


def test_neighbors_analysis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _neighbors()
    points: dict[str, list[float]] = {}

    def spy(*args: Any, **kwargs: Any) -> Any:
        labels, x = kwargs["design"]
        points.update(zip(labels, x.tolist(), strict=True))
        return predict(*args, **kwargs)

    monkeypatch.setattr(sv, "predict", spy)
    result = sv.analyze(rows, tmp_path)
    assert points["A-seats-skip-k14"] == [1, -0.5, 0, 0]
    assert points["A-seats-skip-k18"] == [1, 0.5, 0, 0]
    assert points["B-seats-skip-cap2"] == [1, 0.5, 1, 0]
    assert points["BC12-global-skip-cap3"] == [0, -0.5, 1, 1]
    assert "placement" not in result and len(result["contrasts"]) == 10
    for i, p in enumerate(result["contrasts"]):
        assert p["factor"] == ("top_k" if i < 2 else "max_additions")
        assert p["rp_changes"] == ["1"] * 4 and p["wins"] == 4
        assert F(p["without_best_change"]) == F(11, 12)
    for field, count in (("bias", 20), ("seats_bias", 10)):
        assert result[field]["pbo"]["usable"] == count
        assert result[field]["pbo"]["splits"] == 70
        assert result[field]["dsr"]["olhc"]["raw_trials"] == count
    # Seats group is selected in advance, even when a member misses one venue-month.
    assert "B-seats-skip-cap3" in result["seats_bias"]["aliases"]
    assert len(result["walk_forward"]) == 4
    assert len(result["experiment"]["candidates"]) == 9
    batch = result["experiment"]["next_batch"]
    assert len({p["parent"].split("-")[0] for p in batch}) == 5
    assert all("seats" in p["parent"] and p["parent"] != "B-seats-skip-cap3" for p in batch)
    assert all(16 not in p["k"] for p in batch if p["leg"] == "A")
    assert sv.analyze(rows[::-1], tmp_path) == result


def test_neighbors_fail_closed_and_zero_gain(tmp_path: Path) -> None:
    rows = _neighbors()
    mixed = rows[0].copy()
    del mixed["variant"]
    for bad in (
        mixed,
        dict(rows[0], variant="high"),
        dict(rows[0], id="A-global-skip-cap2"),
        dict(rows[0], buy_policy="wait"),
        dict(rows[0], delay=False),
    ):
        with pytest.raises(ValueError):
            sv._match([bad, *rows[1:]])
    for r in rows:
        r.update(monthly_rp=["1"] * r["months"], rp=str(r["months"]))
    result = sv.analyze(rows, tmp_path)
    batch = result["experiment"]["next_batch"]
    assert len(batch) == 5 and all(p["paired_gain"] == 0 for p in batch)
    assert "без подтверждённого преимущества" in (tmp_path / "VALIDATION.md").read_text()
    for r in rows:
        r["monthly_active"][1] -= 1
        r["active"] -= 1
    assert not sv._experiment(sv._match(rows))["next_batch"]


def _freshness() -> list[dict[str, Any]]:
    rows = _neighbors()
    for r in rows:
        policy = "fresh" if r.pop("variant") == "low" else "zero"
        r.update(id=r["id"].rsplit("-", 1)[0] + "-" + policy, freshness=policy)
    return rows


def test_signal_price_freshness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _freshness()
    points: dict[str, list[float]] = {}

    def spy(*args: Any, **kwargs: Any) -> Any:
        labels, x = kwargs["design"]
        points.update(zip(labels, x.tolist(), strict=True))
        return predict(*args, **kwargs)

    monkeypatch.setattr(sv, "predict", spy)
    result = sv.analyze(rows, tmp_path)
    assert points["A-seats-skip-fresh"] == [1, 0, 0]
    assert points["A-seats-skip-zero"] == [1, 1, 0]
    assert points["BC11-global-skip-zero"] == [0, 1, -0.5]
    assert "placement" not in result and len(result["contrasts"]) == 10
    for p in result["contrasts"]:
        assert p["fresh"].removesuffix("-fresh") == p["zero"].removesuffix("-zero")
        assert p["factor"] == "freshness" and p["rp_changes"] == ["1"] * 4
        assert p["wins"] == 4 and p["dd_change"] == 1
    assert result["bias"]["pbo"]["usable"] == 20
    assert result["seats_bias"]["pbo"]["usable"] == 10
    assert result["seats_bias"]["dsr"]["ohlc"]["raw_trials"] == 10
    batch = result["experiment"]["next_batch"]
    assert len(batch) == 5 and all("seats" in p["parent"] for p in batch)
    assert all(p["parent"] != "B-seats-skip-zero" for p in batch)
    assert next(p["k"] for p in batch if p["leg"] == "A") == [15, 17]
    report = (tmp_path / "VALIDATION.md").read_text()
    assert "только при проверке порога TP" in report and "следующей наблюдаемой цене" in report
    assert "wait" not in report and "предел докупок" not in report
    assert sv.analyze(rows[::-1], tmp_path) == result


def test_freshness_requires_matched_controls() -> None:
    rows = _freshness()
    missing = rows[0].copy()
    del missing["freshness"]
    for bad in (
        missing,
        dict(rows[0], freshness="zero"),
        dict(rows[0], freshness="wait"),
        dict(rows[0], variant="high"),
        dict(rows[0], buy_policy="wait"),
        dict(rows[0], delay=False),
        dict(rows[0], id="A-global-skip-k14"),
    ):
        with pytest.raises(ValueError):
            sv._match([bad, *rows[1:]])


def _factorial_panel() -> list[dict[str, Any]]:
    rows = [r for r in _panel() if r["family"] != "A"]
    for r in rows:
        mode = ("fresh", "venue", "portfolio", "zero")[2 * r["seats"] + r["delay"]]
        r.update(
            id=f"{r['family']}-seats-skip-{mode}",
            freshness=mode,
            seats=True,
            buy_policy="skip",
            delay=True,
        )
        if r["family"] == "B" and mode == "zero" and r["months"] == 12 and r["order"] == "ohlc":
            # One distinct denominator and one missed venue-month in a single scenario.
            r["monthly_peak"][0] = r["peak"] = "200"
            r["monthly_active"][0] -= 1
            r["active"] -= 1
    return rows


def test_factorial_tp_analysis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _factorial_panel()
    points: dict[str, list[float]] = {}

    def spy(*args: Any, **kwargs: Any) -> Any:
        labels, x = kwargs["design"]
        points.update(zip(labels, x.tolist(), strict=True))
        return predict(*args, **kwargs)

    monkeypatch.setattr(sv, "predict", spy)
    result = sv.analyze(rows, tmp_path)
    assert points["B-seats-skip-fresh"] == [0, 0, 0.5]
    assert points["B-seats-skip-venue"] == [1, 0, 0.5]
    assert points["BC12-seats-skip-portfolio"] == [0, 1, -0.5]
    assert points["BC12-seats-skip-zero"] == [1, 1, -0.5]
    assert len(result["factorial"]) == len(result["ranking"]) == 16
    assert result["factorial"][0] == dict(
        family="B",
        months=12,
        order="ohlc",
        venue_only="1",
        venue_given_portfolio="-15/2",
        portfolio_only="2",
        portfolio_given_venue="-13/2",
        venue_main="-13/4",
        portfolio_main="-9/4",
        combined="-11/2",
        interaction="-17/2",
    )
    assert all(p["interaction"] == "0" and p["combined"] == "3" for p in result["factorial"][1:])
    assert result["bias"]["pbo"]["usable"] == 16 and result["bias"]["pbo"]["splits"] == 70
    assert result["bias"]["dsr"]["olhc"]["raw_trials"] == 16
    assert "seats_bias" not in result and len(result["walk_forward"]) == 4
    assert len(result["experiment"]["candidates"]) == 15
    batch = result["experiment"]["next_batch"]
    assert len({p["parent"] for p in batch}) == len(batch) == 5
    assert {p["parent"].split("-")[0] for p in batch} == {"B", "C", "BC11", "BC12"}
    assert all(p["parent"] != "B-seats-skip-zero" for p in batch)
    assert all(p["k"] == ([16, 20] if p["leg"] == "B" else [12, 16]) for p in batch)
    report = (tmp_path / "VALIDATION.md").read_text()
    assert "Взаимодействие" in report and "16 попыток" in report
    assert "двадцатки" not in report and "20 конфигураций" not in report
    assert sv.analyze(rows[::-1], tmp_path) == result


def test_factorial_tp_incomplete_or_different_design() -> None:
    rows = _factorial_panel()
    for bad in (
        rows[:-1],
        [r for r in rows if r["freshness"] != "venue"],
        [dict(r, family="A", id="A" + r["id"][1:]) if r["family"] == "B" else r for r in rows],
        [dict(r, seats=False, id=r["id"].replace("seats", "global")) for r in rows],
        [*rows, *_freshness()],
    ):
        with pytest.raises(ValueError):
            sv._match(bad)


def _cycle_panel() -> list[dict[str, Any]]:
    rows = []
    for r in _factorial_panel():
        if r["family"] not in ("B", "C", "BC12") or r["freshness"] != "portfolio":
            continue
        for (level, effect), cycle in product(
            (("base", 0), ("venue2", 2), ("global3", -1)), ("wait", "restart")
        ):
            offset = effect + 17 * (cycle == "restart")
            monthly = [str(F(v) + offset) for v in r["monthly_rp"]]
            rows.append(
                dict(
                    r,
                    id=f"{r['id']}-{level}-{cycle}",
                    tp_level=level,
                    exit_cycle=cycle,
                    monthly_rp=monthly,
                    rp=str(sum(map(F, monthly))),
                )
            )
    return rows


def test_cycle_tp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _cycle_panel()
    points: dict[str, list[float]] = {}

    def spy(*args: Any, **kwargs: Any) -> Any:
        labels, x = kwargs["design"]
        points.update(zip(labels, x.tolist(), strict=True))
        return predict(*args, **kwargs)

    monkeypatch.setattr(sv, "predict", spy)
    result = sv.analyze(rows, tmp_path)
    assert points["B-seats-skip-portfolio-base-wait"] == [0, 0, 0, 0.5]
    assert points["C-seats-skip-portfolio-venue2-restart"] == [1, -1, 0, -0.5]
    assert points["BC12-seats-skip-portfolio-global3-wait"] == [0, 0, 1, -0.5]
    assert len(result["ranking"]) == 18 and len(result["cycle_tp"]) == 21
    assert "factorial" not in result
    assert len(result["walk_forward"]) == 4
    assert result["bias"]["dsr"]["ohlc"]["raw_trials"] == 18
    assert result["bias"]["pbo"]["splits"] == 70
    assert len(result["experiment"]["next_batch"]) == 5
    for pair in result["cycle_tp"]:
        a, b = pair["control"].split("-"), pair["candidate"].split("-")
        assert a[:-2] == b[:-2]
        effect = {"restart": 17, "venue2": 2, "global3": -1}[pair["factor"]]
        assert pair["rp_changes"] == [str(effect)] * 4 and pair["worst_change"] == str(effect)
        assert pair["wins"] == (4 if effect > 0 else 0)
        if pair["factor"] == "restart":
            assert a[-2] == b[-2] and (a[-1], b[-1]) == ("wait", "restart")
        else:
            assert a[-1] == b[-1] and (a[-2], b[-2]) == ("base", pair["factor"])
    controls = {r["id"]: r for r in sv._rank(sv._match(_factorial_panel()))}
    for score in result["ranking"]:
        if score["id"].endswith("-base-wait"):
            old = controls[score["id"].removesuffix("-base-wait")]
            assert all(old[k] == v for k, v in score.items() if k not in ("id", "pareto"))
    report = (tmp_path / "VALIDATION.md").read_text()
    assert "18 попыток" in report and "перезапуска цикла" in report
    assert "Взаимодействие" not in report
    assert sv.analyze(rows[::-1], tmp_path) == result


def test_cycle_requires_matched_levels() -> None:
    rows = _cycle_panel()
    for key, value in (
        ("tp_level", "global3"),
        ("exit_cycle", "other"),
        ("freshness", "venue"),
        ("seats", False),
        ("family", "BC11"),
    ):
        with pytest.raises(ValueError):
            sv._match([dict(rows[0], **{key: value}), *rows[1:]])
    with pytest.raises(ValueError):
        sv._match([r for r in rows if r["tp_level"] != "base"])


def _addition_panel() -> list[dict[str, Any]]:
    rows = []
    for r in _factorial_panel():
        if r["freshness"] != "portfolio":
            continue
        for policy, gain in (("control", 0), ("young5", 1), ("day1", 2), ("both", 5)):
            if r["family"] == "C" and policy != "control":
                continue
            monthly = [str(F(x) + gain) for x in r["monthly_rp"]]
            rows.append(
                dict(
                    r,
                    id=f"{r['id']}-venue2-{policy}-restart",
                    tp_level="venue2",
                    exit_cycle="restart",
                    add_policy=policy,
                    monthly_rp=monthly,
                    rp=str(sum(map(F, monthly))),
                )
            )
    return rows


def test_addition_interventions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _addition_panel()
    points: dict[str, list[float]] = {}

    def spy(*args: Any, **kwargs: Any) -> Any:
        labels, x = kwargs["design"]
        points.update(zip(labels, x.tolist(), strict=True))
        return predict(*args, **kwargs)

    monkeypatch.setattr(sv, "predict", spy)
    result = sv.analyze(rows, tmp_path)
    assert points["B-seats-skip-portfolio-venue2-control-restart"] == [0, 0, 0.5]
    assert points["C-seats-skip-portfolio-venue2-control-restart"] == [0, 0, -0.5]
    assert points["BC11-seats-skip-portfolio-venue2-young5-restart"] == [1, 0, 0.5]
    assert points["BC12-seats-skip-portfolio-venue2-day1-restart"] == [0, 1, 0.5]
    assert points["BC12-seats-skip-portfolio-venue2-both-restart"] == [1, 1, 0.5]
    assert "cycle_tp" not in result
    assert len(result["ranking"]) == 13 and len(result["additions"]) == 15
    effects = {"control": 0, "young5": 1, "day1": 2, "both": 5}
    for pair in result["additions"]:
        a, b = pair["control"].split("-"), pair["candidate"].split("-")
        assert a[:-2] == b[:-2] and a[0] != "C"
        expected = str(effects[b[-2]] - effects[a[-2]])
        assert pair["rp_changes"] == [expected] * 4 and pair["worst_change"] == expected
        if pair["factor"] == "both":
            assert pair["interaction"] == ["2"] * 4
    assert len(result["walk_forward"]) == 4
    assert result["bias"]["pbo"]["splits"] == 70
    assert result["bias"]["dsr"]["ohlc"]["raw_trials"] == 13
    batch = result["experiment"]["next_batch"]
    assert len(batch) == 5 and all(p["leg"] == "B" and p["k"] == [16, 20] for p in batch)
    assert {p["parent"].split("-")[0] for p in batch} == {"B", "BC11", "BC12"}
    report = (tmp_path / "VALIDATION.md").read_text()
    assert "13 попыток" in report and "ограничений докупок" in report
    assert "Взаимодействие" in report and "перезапуска цикла" not in report
    assert sv.analyze(rows[::-1], tmp_path) == result


def test_addition_interaction_is_within_scenario() -> None:
    rows = _addition_panel()
    for r in rows:
        if (
            r["family"] == "B"
            and r["add_policy"] == "both"
            and r["months"] == 12
            and r["order"] == "olhc"
        ):
            r["peak"] = "200"
            r["monthly_peak"] = ["200"] * 12
    paths = sv._match(rows)
    pair = next(p for p in sv._additions(paths, sv._rank(paths)) if p["factor"] == "both")
    assert pair["rp_changes"] == ["5", "-11/2", "5", "5"]
    assert pair["interaction"] == ["2", "-17/2", "2", "2"]
    assert pair["wins"] == 3


def test_addition_controls_are_matched() -> None:
    rows = _addition_panel()
    for invalid in (
        [r for r in rows if r["family"] != "C"],
        [dict(r, exit_cycle="wait") for r in rows],
        [dict(r, tp_level="base") for r in rows],
        [dict(rows[0], add_policy="unmatched"), *rows[1:]],
        [
            r
            if r["family"] != "C"
            else dict(r, id=r["id"].replace("control", "both"), add_policy="both")
            for r in rows
        ],
    ):
        with pytest.raises(ValueError):
            sv._match(invalid)


def test_reject_mismatch() -> None:
    rows = _panel()
    for bad in [
        rows[:-1],
        rows + [rows[0]],
        [dict(rows[0], family="C"), *rows[1:]],
        [dict(rows[0], rp="10"), *rows[1:]],
        [dict(rows[0], peak="1234"), *rows[1:]],
        [dict(rows[0], active=999), *rows[1:]],
    ]:
        with pytest.raises(ValueError):
            sv._match(bad)


def test_coverage_and_exact_target_before_rounding() -> None:
    assert sv._pct(F("9.998367"), 4) == "9.9984%"
    assert sv._pct(F("9.999999999999999999999999"), 4) == "<10%"
    rows = _panel()
    # Weaker annual OLHC run only, infinitesimally below 10 in exact arithmetic.
    rows[1]["monthly_rp"][0] = "8.999999999999999999999999"
    rows[1]["rp"] = str(sum(map(F, rows[1]["monthly_rp"])))
    rows[6]["monthly_active"][0] -= 1
    rows[6]["active"] -= 1
    ranked = sv._rank(sv._match(rows))
    by_id = {r["id"]: r for r in ranked}
    assert not by_id["c00"]["rp_pass"]
    assert by_id["c01"]["rp_pass"] and not by_id["c01"]["feasible"]
    assert ranked[0]["id"] == "c02"


def test_walk_forward_uses_only_prefix() -> None:
    paths = sv._match(_panel())
    old = sv._walk(paths)[0]
    row = paths["c19"][24, "olhc"]
    row["monthly_active"][12] = 0
    row["monthly_peak"][12] = "10000000000000"
    row["monthly_rp"][12] = "-100000"
    fold = sv._walk(paths)[0]
    assert fold["train_scores"] == old["train_scores"] and fold["choice"] == "c19"
    assert F(fold["held_scores"]["c19"]["rp"]) < 0
    assert not fold["held_scores"]["c19"]["covered"]


def test_no_diagnostic_when_only_one_series(tmp_path: Path) -> None:
    rows = _panel()
    for r in rows:
        r.update(monthly_rp=["10"] * r["months"], rp=str(10 * r["months"]))
    result = sv.analyze(rows, tmp_path)
    assert result["bias"]["unique"] == 1 and result["bias"]["pbo"] is None
    assert result["bias"]["dsr"]["ohlc"]["defined"] == 0


def test_width_shared_c_uses_only_new_k_and_all_controls(tmp_path: Path) -> None:
    from scripts.run_stability import B_WIDTHS
    from scripts.stability_report import _validate_panel
    from scripts.stability_tp import _check_panel

    rows = []
    for r in _addition_panel():
        if r.pop("add_policy") != "control":
            continue
        family = r["family"]
        for k in (0,) if family == "C" else B_WIDTHS:
            tag = f"k{k}" if k else "control"
            cids = ([f"b-k{k}-book"] if k else []) + (["c"] if family != "B" else [])
            rows.append(
                dict(
                    r,
                    id=r["id"].replace("control", tag),
                    b_top_k=k,
                    cids=cids,
                    weights={"B": [1], "C": [1], "BC11": [1, 1], "BC12": [1, 2]}[family],
                )
            )
    _check_panel(rows, "grid-stability-v8")
    _validate_panel(rows)
    report = sv.analyze(rows, tmp_path)
    assert len(report["ranking"]) == 19 and len(report["widths"]) == 15
    picked = report["experiment"]["next_batch"]
    cases = {(p["parent"].split("-")[0], k) for p in picked for k in p["k"]}
    assert len(cases) == 10 and all(f != "C" and k % 2 == 1 for f, k in cases)
    assert "топ-18" in (tmp_path / "VALIDATION.md").read_text()
    with pytest.raises(ValueError):
        _validate_panel([dict(rows[0], cids=["b-k99-book"]), *rows[1:]])
    with pytest.raises(ValueError):
        sv._match([dict(rows[0], b_top_k=99), *rows[1:]])
    with pytest.raises(ValueError):
        _check_panel(rows[:-1], "grid-stability-v8")


def test_matched_preplaced_order_design(tmp_path: Path) -> None:
    from scripts.stability_report import _validate_panel
    from scripts.stability_tp import _check_panel

    rows = []
    for r in _addition_panel():
        if r.pop("add_policy") != "control":
            continue
        family = r["family"]
        for k, d in [(0, 1)] if family == "C" else product((18, 10), (1, 2, 3)):
            suffix = f"k{k}x{d}" if k else "control"
            legs = ([f"b-k{k}-restart" + (f"-q{d}" if d > 1 else "")] if k else []) + (
                ["c"] if family != "B" else []
            )
            rows.append(
                dict(
                    r,
                    id=r["id"].replace("control", suffix),
                    b_top_k=k,
                    resting_buys=d,
                    cids=legs,
                    weights={"B": [1], "C": [1], "BC11": [1, 1], "BC12": [1, 2]}[family],
                )
            )
    _check_panel(rows, "grid-stability-v9", [18, 10])
    _validate_panel(rows)
    report = sv.analyze(rows, tmp_path)
    assert len(report["ranking"]) == 19 and report["ladder"] and len(report["widths"]) == 12
    for c in report["widths"]:
        assert c["factor"] == "resting_buys"
        assert c["control"].split("x")[0] == c["candidate"].split("x")[0]
    with pytest.raises(ValueError):
        _validate_panel([dict(rows[0], resting_buys=4), *rows[1:]])
    with pytest.raises(ValueError):
        _check_panel(rows, "grid-stability-v9", [18, 12])


def test_new_grid_rows_validate_separately_from_archived_controls() -> None:
    for sample in (_corrected(), _neighbors()):
        rows = [dict(r, delay=False) for r in sample]
        assert set(sv._match(rows)) == set(sv._match(sample))
        with pytest.raises(ValueError, match="mixed BUY execution"):
            sv._match([sample[0], *rows[1:]])
