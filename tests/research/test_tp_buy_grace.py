from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts.build_results_gallery import import_case
from scripts.results_gallery import BUY_GRACE_INFO, BUY_GRACE_VIEW, Writer, uid, validate
from scripts.run_global_tp_release import ORDERS
from scripts.run_tp_buy_grace import choose, config
from scripts.run_turnover_days import configuration
from scripts.tp_buy_grace_report import archive_summary, contrasts
from tests.research.test_results_gallery import sample
from tests.research.test_turnover_days import path


def test_exact_roster_and_prefix_selection() -> None:
    control = config(5, True)
    assert control == configuration(5, 12, 4, 40)
    cases = [config(tp, flag) for tp in (5, 6) for flag in (True, False)]
    assert len({c["id"] for c in cases}) == 4
    for cfg in cases:
        assert {k: v for k, v in cfg.items() if k not in ("id", "tp_pct", "rank_exit_v1")} == {
            k: v for k, v in control.items() if k not in ("id", "tp_pct", "rank_exit_v1")
        }
    assert "rank_exit_v1" not in config(5, False)
    st = dict(seed=42, control=control["id"], configurations=cases)
    initial = [config(tp, False, 50) for tp in (5, 6, 7)]
    initial.extend(config(5, True, d) for d in (40, 45, 50))
    history = {c["id"]: path(20 + i, 10 + i) for i, c in enumerate(initial)}
    expected = {c["id"] for c in cases} - {st["control"]}
    for i in range(3):
        choice = choose(st, history)
        assert choice == choose(st, history) and choice["months"] == 12
        assert "hierarchical" in choice["method"]
        cid = choice["choice"]
        if i == 0:
            assert cid == config(6, True)["id"]
        expected.remove(cid)
        history[cid] = path(22 - i, 8 - i)
    assert not expected
    with pytest.raises(ValueError, match="exhausted"):
        choose(st, history)
    history[st["control"]]["ohlc"].append(history[st["control"]]["ohlc"][0])
    with pytest.raises(ValueError, match="first twelve"):
        choose(st, history)


def test_four_simple_effects_and_interaction_use_signed_exact_differences() -> None:
    cases = [(5, True, 3), (6, True, 5), (5, False, 4), (6, False, 9)]
    scores: dict[str, Any] = {}
    for tp, grace, v in cases:
        orders = {
            o: dict.fromkeys(("pct", "rp", "holding", "min_day_share", "peak"), str(v * sign))
            for o, sign in zip(ORDERS, (1, -1), strict=True)
        }
        scores[config(tp, grace)["id"]] = dict(orders=orders)
    effects = contrasts(scores)
    assert [e["key"] for e in effects] == [
        "tp_grace",
        "tp_cancel",
        "cancel_5",
        "cancel_6",
        "interaction",
    ]
    for e, n in zip(effects, (2, 5, 1, 4, 3), strict=True):
        assert Fraction(e["orders"]["ohlc"]["pct"]) == n
        assert Fraction(e["orders"]["olhc"]["pct"]) == -n
    del scores[config(5, False)["id"]]
    with pytest.raises(ValueError, match="incomplete factorial"):
        contrasts(scores)


def test_archive_uses_total_realized_rp_and_largest_concurrent_peak() -> None:
    a = {o: [["10", "10"]] * 23 + [["10", "100"]] for o in ORDERS}
    b = {"ohlc": [["12", "100"]] * 24, "olhc": [["11", "100"]] * 24}
    c = {"ohlc": [["30", "100"]] * 24, "olhc": [["3", "100"]] * 24}
    summary = archive_summary({"a": a, "b": b, "c": c}, {"a", "c"})
    assert summary["all"] == dict(count=3, hits=2, best="b", pct={"ohlc": "12", "olhc": "11"})
    assert summary["covered"] == dict(count=2, hits=1, best="a", pct={"ohlc": "10", "olhc": "10"})


@pytest.mark.parametrize("broken", [False, True])
def test_gallery_comparison_reuses_two_controls_and_binds_both_orders(
    tmp_path: Path, broken: bool
) -> None:
    w = Writer(tmp_path)
    pub = tmp_path / "pub.json"
    pub.write_text("{}")
    for study in ("parent", "new"):
        w.source(study, pub)
    cases: list[dict[str, Any]] = []
    for tp in (5, 6):
        for grace in (True, False):
            cid = config(tp, grace)["id"]
            study = "parent" if tp == 5 and grace else "new"
            orders = {}
            for o in ORDERS:
                stats, monthly, binding = sample()
                stats["total"]["config_id"] = binding["config_id"] = cid
                import_case(w, study, o, stats, monthly, binding, {})
                orders[o] = dict(record=uid(study, o, cid))
            cases.append(dict(id=cid, orders=orders))
    if broken:
        cases[0]["orders"]["ohlc"] = cases[0]["orders"]["olhc"]
    view = dict(schema=BUY_GRACE_VIEW, control=config(5, True)["id"], cases=cases)
    w.db.execute(
        "update sources set info=? where study='new'", (BUY_GRACE_INFO + str(w.blob(view)),)
    )
    assert w.n == 8
    w.close()
    if broken:
        with pytest.raises(ValueError, match="different configuration or order"):
            validate(tmp_path)
    else:
        assert validate(tmp_path)["rows"] == 8
