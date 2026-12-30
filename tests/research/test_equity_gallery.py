"""Only complete, packet-backed Equity studies can extend the local viewer."""

from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from scripts import equity_gallery as gallery
from scripts import mr_study
from scripts import research_sweep as run
from scripts import run_venue_funding as funding
from scripts.equity_variants import PERIODS
from scripts.realized_metrics import equity_result
from scripts.run_global_tp_release import WINDOWS

Row = dict[str, Any]


def complete_study(
    root: Path, schema: str, builds: dict[str, str] | None = None
) -> tuple[Row, list[Row]]:
    config = dict(id="example", equity_tp_v1=True)
    study = dict(
        schema=schema,
        comparisons=4,
        capital=10000,
        binary_sha256="build",
        windows={k: list(v) for k, v in WINDOWS.items()},
        catalogue=[config],
        records={"annual": 12345, "continuous": 22345},
        plans={period + "-batch": "plan" for period in PERIODS},
    )
    run.write_json(root / "study.json", study)
    digest = run.sha256(root / "study.json")
    run.write_json(
        root / "status.json",
        dict(status="COMPLETE", completed=4, total=4, study_sha256=digest, verified_packets=4),
    )
    results = []
    for period in PERIODS:
        months, order = period.split("-")
        start, end = WINDOWS["annual" if months == "12" else "continuous"]
        packet = period + "-batch"
        folder = root / "runs" / packet
        row = dict(
            config_id="example",
            packet=packet,
            period=period,
            months=int(months),
            order=order.upper(),
            funding={"example": "10000"},
            initial_capital="10000",
            ending_equity="10004",
            spent_peak="200",
            rp="6",
            profit_closed="10",
            series_sha256="series",
            build_sha256=builds[packet] if builds is not None else "build",
            tp_basis="equity",
        )
        if schema == gallery.MR:
            row["mr_v1"] = {}
        if schema.endswith("-v2") or schema == gallery.MR:
            row = equity_result(row)
        run.write_json(
            folder / "plan.json",
            dict(
                start_ms=start,
                end_ms=end,
                intraminute_order_v1=order.upper(),
                asset_identity_v1=True,
                configurations=[dict(config, venue_funding_v1=row["funding"])],
            ),
        )
        run.write_json(folder / "results.json", dict(rows=[row]))
        run.write_json(
            folder / "audit.json",
            dict(study_sha256=digest, results_sha256=run.sha256(folder / "results.json")),
        )
        results.append(row)
    return study, results


@pytest.fixture
def receipt(monkeypatch: pytest.MonkeyPatch) -> Mock:
    receipt = Mock(
        return_value=(
            {"trading_universe_v1": {"eligible_count": 1}, "plan_sha256": "plan"},
            {"series.bin": "series"},
        )
    )
    monkeypatch.setattr(funding, "receipt", receipt)
    return receipt


@pytest.mark.parametrize("schema", gallery.SCHEMAS)
def test_four_verified_scenarios_keep_realized_profit_separate_from_pnl(
    tmp_path: Path, schema: str, monkeypatch: pytest.MonkeyPatch, receipt: Mock
) -> None:
    study, results = complete_study(tmp_path, schema)
    manifest = Mock()
    monkeypatch.setattr(mr_study, "packet_builds", manifest)
    rows = gallery.packet_rows(tmp_path, study, results)
    manifest.assert_not_called()
    assert receipt.call_count == len(rows) == 4
    assert all(call.args[2] == "build" for call in receipt.call_args_list)
    for r in rows:
        assert (r["realized_profit"], r["realized_pnl"], r["total_pnl"]) == ("10", "6", "4")
        assert r["monthly_rp_pct"] == 100 * 6 / r["months"] / 200
    with pytest.raises(ValueError, match="incomplete Equity study"):
        gallery.packet_rows(tmp_path, study, results[:-1])
    with pytest.raises(ValueError, match="duplicate"):
        gallery.packet_rows(tmp_path, study, [results[0], *results[:-1]])
    with pytest.raises(ValueError, match="verified packet"):
        gallery.packet_rows(tmp_path, study, [dict(results[0], spent_peak="1"), *results[1:]])
    if schema == gallery.MR:
        assert all(
            row["mr_archive_records"] == (12345 if row["months"] == 12 else 22345) for row in rows
        )
    if schema in ("grid-equity-variants-v2", gallery.MR):
        path = tmp_path / "runs" / results[0]["packet"] / "results.json"
        path.write_bytes(path.read_bytes() + b" ")
        with pytest.raises(ValueError, match="checksum mismatch"):
            gallery.packet_rows(tmp_path, study, results)


def test_mr_continuation_binds_builds_to_packets_and_original_study(
    tmp_path: Path, receipt: Mock
) -> None:
    optimized = "ab" * 32
    builds = {p + "-batch": "build" if p.startswith("12") else optimized for p in PERIODS}
    study, results = complete_study(tmp_path, gallery.MR, builds)
    path = tmp_path / "status.json"
    status = run.read_json(path)
    manifest = tmp_path / "continuation.json"
    packets = [name for name, build in builds.items() if build == optimized]
    record = dict(
        schema="grid-mr-continuation-v1",
        study_sha256=status["study_sha256"],
        original_binary_sha256=study["binary_sha256"],
        optimized_binary_sha256=optimized,
        optimized_packets=packets,
    )
    run.write_json(manifest, record)
    run.write_json(path, dict(status, continuation_sha256=run.sha256(manifest)))
    rows = gallery.packet_rows(tmp_path, study, results)
    assert {r["packet"]: r["build_sha256"] for r in rows} == builds
    assert {call.args[0].name: call.args[2] for call in receipt.call_args_list} == builds

    run.write_json(manifest, dict(record, optimized_packets=packets[:1]))
    with pytest.raises(ValueError, match="checksum mismatch"):
        gallery.packet_rows(tmp_path, study, results)
    run.write_json(path, dict(status, continuation_sha256=run.sha256(manifest)))
    with pytest.raises(ValueError, match="verified packet"):
        gallery.packet_rows(tmp_path, study, results)
    run.write_json(manifest, record)
    run.write_json(path, dict(status, continuation_sha256=run.sha256(manifest)))
    audit = tmp_path / "runs" / packets[0] / "audit.json"
    run.write_json(audit, dict(run.read_json(audit), study_sha256=run.sha256(manifest)))
    with pytest.raises(ValueError, match="different Equity study"):
        gallery.packet_rows(tmp_path, study, results)


def test_mr_resilience_requires_matching_candle_and_review_intervals(
    tmp_path: Path, receipt: Mock
) -> None:
    study, rows = complete_study(tmp_path, gallery.MR)
    study["resilience_parent_sha256"] = "a" * 64
    run.write_json(tmp_path / "study.json", study)
    digest = run.sha256(tmp_path / "study.json")
    status = tmp_path / "status.json"
    run.write_json(status, dict(run.read_json(status), study_sha256=digest))
    for row in rows:
        row["bar_minutes"] = 30
        packet = tmp_path / "runs" / row["packet"]
        run.write_json(packet / "results.json", dict(rows=[row]))
        run.write_json(
            packet / "audit.json",
            dict(study_sha256=digest, results_sha256=run.sha256(packet / "results.json")),
        )
    meta = receipt.return_value[0]
    meta.update(selection_bar_minutes=30, selection_review_minutes=60)
    assert len(gallery.packet_rows(tmp_path, study, rows)) == 4
    for bar, review in [(15, 60), (30, 30)]:
        meta.update(selection_bar_minutes=bar, selection_review_minutes=review)
        with pytest.raises(ValueError, match="wrong MR selection interval"):
            gallery.packet_rows(tmp_path, study, rows)


@pytest.mark.parametrize("ages", [(7, 30), (90,)])
def test_mr_listing_age_pairs_keep_their_window_in_the_gallery(
    tmp_path: Path, receipt: Mock, ages: tuple[int, ...]
) -> None:
    from scripts import delist_gallery
    from scripts import results_gallery_view as view
    from scripts.results_gallery import counterpart

    root = tmp_path / ("equity-mr-age-90-example" if ages == (90,) else "equity-mr-age-example")
    study, controls = complete_study(root, gallery.MR)
    original = dict(stage="age", schema="grid-mr-listing-age-v1")
    extension = dict(stage="age", schema="grid-mr-listing-age-90-v1", listing_days_v1=90)
    total = len(controls) * len(ages)
    policy = dict(
        spacing="narrow", wick_rank=True, wick_signal="either", wick_days=30, sigma_days=7
    )
    configs = {
        d: dict(id=f"P12-A-step-cap-L{d:02d}", equity_tp_v1=True, mr_v1=policy) for d in ages
    }
    study.update(
        adaptive=extension if ages == (90,) else original,
        comparisons=total,
        catalogue=list(configs.values()),
        plans={f"{p}-L{d:02d}": "plan" for p in PERIODS for d in configs},
    )
    run.write_json(root / "study.json", study)
    digest = run.sha256(root / "study.json")
    run.write_json(
        root / "status.json",
        dict(
            status="COMPLETE",
            completed=total,
            total=total,
            study_sha256=digest,
            verified_packets=total,
        ),
    )
    rows = []
    for row in controls:
        base = run.read_json(root / "runs" / row["packet"] / "plan.json")
        for days, cfg in configs.items():
            name = f"{row['period']}-L{days:02d}"
            folder = root / "runs" / name
            case = dict(
                row,
                packet=name,
                config_id=cfg["id"],
                label=cfg["id"],
                listing_days_v1=days,
                mr_v1=policy,
                funding_policy="По спросу",
                mode="block_all",
                policy="B1",
                holding_days="1",
                max_drawdown="1",
            )
            plan = dict(
                base,
                usdt_listings_v1=True,
                configurations=[dict(cfg, venue_funding_v1=case["funding"])],
            )
            if days != 30:
                plan["listing_days_v1"] = days
            run.write_json(folder / "plan.json", plan)
            run.write_json(folder / "verified.json", {})
            run.write_json(folder / "results.json", dict(rows=[case]))
            run.write_json(
                folder / "audit.json",
                dict(study_sha256=digest, results_sha256=run.sha256(folder / "results.json")),
            )
            rows.append(case)
    run.write_json(root / "results.json", rows)
    *_, info, cases = delist_gallery.read(root)
    title = info["gallery_title"]
    expected = "90" if ages == (90,) else "7 и 30"
    assert title == f"P12 · листинги USDT за {expected} суток · example"
    assert len(cases) == receipt.call_count == total
    for item in cases.values():
        days = item["listing_days_v1"]
        key = counterpart(
            dict(study=title, cid=item["id"], scenario=item["scenario"], price_order=item["order"])
        )
        assert key and cases[key]["listing_days_v1"] == days
        assert f"за {days} суток" in view._configuration_label(title, item["id"])
        with patch.object(view, "st") as ui:
            view.rules({"parameters": dict(mr_v1=policy, listing_days_v1=days)})
        text = " ".join(c.args[0] for c in ui.write.call_args_list)
        assert f"за предыдущие {days} суток" in text
        assert "проколы вниз или вверх за 30 суток" in text
    other = original if ages == (90,) else extension
    with pytest.raises(ValueError, match="wrong MR listing roster"):
        gallery.packet_rows(root, dict(study, adaptive=other), rows)
    path = root / "runs" / rows[0]["packet"] / "plan.json"
    run.write_json(path, dict(run.read_json(path), listing_days_v1=30))
    with pytest.raises(ValueError, match="wrong MR listing window"):
        delist_gallery.read(root)


@pytest.mark.parametrize("days", [7, 30, 90.0, "90", None])
def test_long_listing_gallery_requires_matching_horizon(days: Any) -> None:
    with pytest.raises(ValueError, match="wrong MR listing window"):
        gallery.listing_windows({"schema": "grid-mr-listing-age-90-v1", "listing_days_v1": days})


def test_rank90_gallery_keeps_ranking_distinct_from_listing_expiry(
    tmp_path: Path, receipt: Mock
) -> None:
    from scripts import delist_gallery, mr_rank90
    from scripts import results_gallery_view as view
    from scripts.results_gallery import counterpart

    root = tmp_path / "equity-mr-rank90-example"
    study, controls = complete_study(root, gallery.MR)
    control = dict(
        id="P12-A-step-cap-L30",
        equity_tp_v1=True,
        portfolio_selection_v1=dict(top_k=220, weight="fixed", score="protected"),
        mr_v1=dict(
            spacing="narrow",
            wick_rank=True,
            wick_signal="either",
            wick_days=30,
            sigma_days=7,
            local_tp="step",
            cap_reentry=True,
        ),
    )
    configs = mr_rank90.variants(control)
    study.update(
        adaptive=dict(
            stage="rank90",
            schema="grid-mr-rank90-v1",
            usdt_listings_v1=True,
            abn_features_v1={"sha256": "abn"},
        ),
        comparisons=12,
        catalogue=configs,
        plans={f"{p}-rank90": "plan" for p in PERIODS},
    )
    run.write_json(root / "study.json", study)
    digest = run.sha256(root / "study.json")
    run.write_json(
        root / "status.json",
        dict(status="COMPLETE", completed=12, total=12, study_sha256=digest, verified_packets=4),
    )
    rows = []
    for row in controls:
        name = row["period"] + "-rank90"
        folder = root / "runs" / name
        base = run.read_json(root / "runs" / row["packet"] / "plan.json")
        plan = dict(
            base,
            usdt_listings_v1=True,
            abn_features_v1={"sha256": "abn"},
            windows_features_v1={"sha256": "windows"},
            configurations=[dict(cfg, venue_funding_v1=row["funding"]) for cfg in configs],
        )
        packet = [
            dict(
                row,
                packet=name,
                config_id=cfg["id"],
                label=cfg["id"],
                listing_days_v1=30,
                mr_v1=cfg["mr_v1"],
                funding_policy="По спросу",
                mode="block_all",
                policy="B1",
                holding_days="1",
                max_drawdown="1",
                cycle_step_counts={"3": 1},
                cycle_level_counts={"3": 22},
            )
            for cfg in configs
        ]
        run.write_json(folder / "plan.json", plan)
        run.write_json(folder / "verified.json", {})
        run.write_json(folder / "results.json", dict(rows=packet))
        run.write_json(
            folder / "audit.json",
            dict(study_sha256=digest, results_sha256=run.sha256(folder / "results.json")),
        )
        rows.extend(packet)
    run.write_json(root / "results.json", rows)
    *_, info, cases = delist_gallery.read(root)
    title = info["gallery_title"]
    assert title == "P12 · рейтинг за 90 суток · листинги USDT за 30 суток · example"
    assert len(cases) == 12 and receipt.call_count == 4
    for item in cases.values():
        key = counterpart(
            dict(study=title, cid=item["id"], scenario=item["scenario"], price_order=item["order"])
        )
        assert key and cases[key]["id"] == item["id"]
        assert item["scenario"].split(" · ")[0] == item["id"]
        assert "за 90 суток" in view._configuration_label(title, item["id"])
    for cfg in configs:
        with patch.object(view, "st") as ui:
            view.rules({"parameters": dict(cfg, listing_days_v1=30)})
        text = " ".join(c.args[0] for c in ui.write.call_args_list)
        assert "за предыдущие 30 суток" in text and "проколы вниз или вверх за 30 суток" in text
        if cfg["id"].endswith("protected90"):
            assert "волатильности берём 90 суток" in text
        else:
            assert "делим оценку ABN пополам" in text and "90 полных суток" in text
            assert "волатильности берём" not in text and "protected" not in text
            assert ("шаг оценки ABN" in text) == cfg["id"].endswith("abn_eqb")
    path = root / "runs" / rows[0]["packet"] / "plan.json"
    run.write_json(path, dict(run.read_json(path), listing_days_v1=90))
    with pytest.raises(ValueError, match="inconsistent rank90 packet"):
        delist_gallery.read(root)
