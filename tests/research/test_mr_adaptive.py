"""Contracts for matched adaptive MR studies and the separate XT sensitivity test."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from scripts import auto_publish_gallery, delist_storage, mr_xt
from scripts import mr_adaptive as model
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS, PROFILES
from scripts.mr_inputs import write
from scripts.mr_study import plans_for
from scripts.research_sweep_matrix import _digest

Row = dict[str, Any]


def control(name: str) -> Row:
    return dict(
        id=name + "-mrr-step3",
        venue_funding_v1={"a": "2000", "b": "8000"},
        portfolio_selection_v1=dict(
            top_k=220, weight="fixed", score="protected", one_per_venue=True
        ),
        mr_v1=dict(
            lower_entry=True,
            confirm_minutes=15,
            trail_minutes=5,
            carry_gaps=True,
            wick_minimum=True,
        ),
        step_pct="3.0",
        tp_pct="8.0",
        exchange_tp_pct="5.0",
        global_tp_pct="3",
    )


def finalists() -> list[str]:
    return [
        f"{profile}-{cid}"
        for profile in PROFILES
        for cid in ("mra-03", "mra-narrow", "mra-medium", "mrb-rank-down", "mrb-abn-eqb")
    ]


@pytest.mark.parametrize("profile", PROFILES)
def test_exact_arms_and_matched_wallets(profile: str) -> None:
    source = control(profile)
    cases = {}
    for stage in ("a", "b"):
        rows = model.variants(source, stage, [])
        assert len(rows) == 10
        for cfg in rows:
            assert cfg["venue_funding_v1"] == source["venue_funding_v1"]
            assert (
                cfg["tp_pct"] == "8.0"
                and cfg["portfolio_selection_v1"] == source["portfolio_selection_v1"]
            )
            assert cfg["step_pct"] == ("4.0" if cfg["id"].endswith("-04") else "3.0")
            assert bool(cfg["mr_v1"].get("trail_minimum")) == (not cfg["id"].endswith("-repeat"))
            cases[cfg["id"]] = cfg
    assert len({_digest(dict(r, id="")) for r in cases.values()}) == 20
    assert cases[profile + "-mra-repeat"] == dict(source, id=profile + "-mra-repeat")
    for side in ("down", "either"):
        for mode in ("", "narrow-", "medium-"):
            rank = cases[f"{profile}-mrb-{mode}rank-{side}"]["mr_v1"]
            base = profile + (
                "-mra-03" if not mode else ("-mra-" if mode == "narrow-" else "-mrb-") + mode + side
            )
            assert rank == dict(cases[base]["mr_v1"], wick_rank=True, wick_signal=side)
    extra = model.variants(source, "xt", finalists())
    assert len(extra) == 5
    for row in extra:
        assert row == dict(cases[row["id"].removesuffix("-xt")], id=row["id"])
    with pytest.raises(ValueError, match="wrong XT finalist"):
        model.variants(source, "xt", [cid.replace("mra-03", "mra-repeat") for cid in finalists()])


@pytest.mark.parametrize("stage", ("a", "b", "xt"))
def test_packets_are_pinned_and_distribute_32_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    (tmp_path / "templates").mkdir()
    calendar = tmp_path / "calendar.json"
    run.write_json(calendar, {})
    sources = [dict(id=str(i), sha256=str(i)) for i in range(5655 if stage == "xt" else 5212)]
    if stage == "xt":
        monkeypatch.setattr(mr_xt, "SOURCE_SHA", mr_xt.inventory(sources))
    hashes = {}
    for period in PERIODS:
        path = tmp_path / "templates" / (period + ".json")
        write(
            path,
            dict(
                configurations=[control(p) for p in PROFILES],
                runtime_limits={},
                market_rules_v1={"sha256": run.sha256(calendar)},
                sources=sources,
                resume=False,
            ),
        )
        hashes[period] = run.sha256(path)
    run.write_json(
        tmp_path / "adaptive.json",
        dict(
            stage=stage,
            templates=hashes,
            wick_features_v1={"sha256": "flags"},
            abn_features_v1={"sha256": "scores"},
            leaders=finalists() if stage == "xt" else [],
        ),
    )
    plans = plans_for(tmp_path)
    assert len(plans) == 8 and sum(p["threads"] for p in plans.values()) == 32
    for p in plans.values():
        assert len(p["configurations"]) == (5 if stage == "xt" else 10)
        assert ("abn_features_v1" in p) == (stage != "a")
        assert p["wick_features_v1"]["sha256"] == "flags"
    path.write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        plans_for(tmp_path)


def test_xt_uses_cost_and_verified_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market: Row = dict(
        spot=True,
        quote="USDT",
        precision=dict(price=1e-8, amount=0.01),
        limits=dict(amount=dict(min=None, max=None), cost=dict(min=5, max=None)),
    )
    assert mr_xt._rules(market) == dict(
        price_tick="0.00000001", amount_tick="0.01", min_amount="0", min_cost="5", price_mode="tick"
    )
    market["limits"]["cost"]["min"] = None
    with pytest.raises(ValueError, match="missing minimum"):
        mr_xt._rules(market)
    masks = [[1] * 7 for _ in range(24)]
    expanded = [r[:-1] + [3] for r in masks]
    monkeypatch.setattr(mr_xt, "MASK_SHA", _digest(expanded))
    path = tmp_path / "xt-assumptions.json"
    run.write_json(path, dict(observed_day_masks=expanded))
    assert mr_xt.coverage(masks, 5212, tmp_path) == masks
    assert mr_xt.coverage(masks[:12], 5655, tmp_path) == expanded[-12:]
    run.write_json(path, dict(observed_day_masks=masks))
    with pytest.raises(ValueError, match="verified timestamps"):
        mr_xt.coverage(masks, 5655, tmp_path)
    with pytest.raises(ValueError, match="unrecognized"):
        mr_xt.source_count(dict(sources=[{}] * 5655, configurations=[control("P12")]))


@pytest.mark.parametrize(
    ("stage", "kind"),
    [("a", "adaptive"), ("windows", "windows"), ("paired", "paired"), ("abn", "abn")],
)
def test_handoff_retries_publication_and_deletes_only_after_report(
    tmp_path: Path, stage: str, kind: str
) -> None:
    (tmp_path / "results.json").write_text("[]")
    run.write_json(tmp_path / "adaptive.json", {"stage": stage})
    run.write_json(
        tmp_path / "study.json",
        dict(
            schema="grid-equity-mr-v1", adaptive={"stage": stage}, comparisons=80, plans={"p": "m"}
        ),
    )
    status = dict(
        status="COMPLETE",
        completed=80,
        total=80,
        results_sha256=run.sha256(tmp_path / "results.json"),
        study_sha256=run.sha256(tmp_path / "study.json"),
        packet_hashes={"p": {"series.bin": "1", "configurations.bin": "2"}},
    )
    run.write_json(tmp_path / "status.json", status)
    with (
        patch.object(auto_publish_gallery, "publish", return_value="edition") as publish,
        patch.object(delist_storage, "remove_checkpoints") as remove,
        patch("scripts.mr_adaptive.subprocess.run") as report,
    ):
        report.side_effect = ValueError("failed report")
        with pytest.raises(ValueError, match="failed report"):
            model.finish(tmp_path)
        assert not remove.called and publish.call_count == 1
        assert report.call_args.args[0][-2:] == [f"scripts.mr_{kind}_report", tmp_path]
        report.side_effect = None
        run.write_json(
            tmp_path / f"{kind}-report.json", dict(results_sha256=status["results_sha256"])
        )
        (tmp_path / f"{kind}-report.md").write_text("report")
        model.finish(tmp_path)
        model.finish(tmp_path)
        assert publish.call_count == 1 and remove.call_count == 1 and report.call_count == 2
        (tmp_path / "results.json").write_text("[1]")
        with pytest.raises(ValueError, match="checksum"):
            model.finish(tmp_path)


def test_repeat_checks_economics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = dict(
        config_id="P12-mrr-step3",
        period="24-ohlc",
        realized_profit="110",
        build_sha256="old",
        label="old",
    )
    path = tmp_path / "results.json"
    path.write_text(json.dumps([old]))
    monkeypatch.setattr(model, "BASELINE", tmp_path)
    monkeypatch.setattr(model, "RESULTS_SHA", run.sha256(path))
    row = dict(old, config_id="P12-mra-repeat", build_sha256="new", label="repeat")
    model.check_control("24-ohlc-P12", [row])
    with pytest.raises(ValueError, match="realized_profit"):
        model.check_control("24-ohlc-P12", [dict(row, realized_profit="111")])


def test_interrupted_preparation_never_renames_existing_run(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    queue.mkdir()
    (queue / "pinned.sha256").write_text("test")
    stage = tmp_path / "queue-a"
    run.write_json(
        stage / "preparation.json", dict(queue_sha256=run.sha256(queue / "pinned.sha256"))
    )
    (stage / "runs").mkdir()
    marker = stage / "runs/verified.json"
    marker.write_text("verified")
    with pytest.raises(ValueError, match="unknown owner"):
        model.execute(queue)
    assert marker.read_text() == "verified"


@pytest.mark.parametrize("mode", ("wide", "medium_wick", "narrow_wick", "narrow", "medium", "wick"))
def test_gallery_shows_effective_step_and_xt_assumption(mode: str) -> None:
    from scripts import results_gallery_view as view

    params = dict(
        step_pct="3",
        tp_pct="8",
        xt_assumed_v1=True,
        mr_v1=dict(
            spacing=mode, trail_minutes=5, trail_minimum=True, wick_rank=True, wick_signal="either"
        ),
    )
    with patch.object(view, "st") as dashboard:
        view.rules({"parameters": params})
    text = " ".join(m.args[0] for m in dashboard.write.call_args_list)
    assert "Шаг BUY 3%" not in text and "Шаг BUY " in text
    assert "вниз или вверх" in text and "пополам" in text
    assert "443 дополнительных" in text and "минимум цены" in text
