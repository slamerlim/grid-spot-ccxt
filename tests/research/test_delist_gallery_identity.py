"""Funded studies keep separate links for the same strategy and funding policy."""

from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import delist_gallery, funding_audit, run_venue_funding
from scripts import research_sweep as run
from scripts import results_gallery_view as view
from scripts.results_gallery import counterpart, uid
from scripts.tp_adaptive_panel import VENUES
from tests.research.test_delist_report import _panel

WALLETS = dict.fromkeys(VENUES, "100")
PREVIOUS = dict(WALLETS, gate="101.000001", xt="98.999999")


def test_project_packets_preserve_titles_and_match_within_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "venue-funding-test"
    study = dict(schema=funding_audit.SCHEMA)
    rows = []
    for label in ("P12", "Q10", "P10"):
        for kind, policy in run_venue_funding.POLICIES.items():
            for r in _panel(label):
                if r["mode"] != "block_all":
                    continue
                name = r["period"] + ("-project" if label != "P10" else "-" + kind)
                run.write_json(root / "runs" / name / "verified.json", {})
                rows.append(
                    dict(
                        r,
                        config_id=f"full-{label}",
                        packet=name,
                        policy="B1",
                        funding_policy=policy,
                        initial_capital="700",
                        funding=WALLETS,
                        monthly_rp_pct=10,
                        monthly_rp_on_capital_pct=1000 / 700,
                    )
                )
    packets = dict.fromkeys(r["packet"] for r in rows)
    monkeypatch.setattr(run_venue_funding, "publication_packets", lambda _: packets)
    run.write_json(root / "study.json", study)
    run.write_json(root / "results.json", rows)
    *_, original, ticker = delist_gallery.read(root)
    title = "Распределение капитала · 7 бирж · test"
    assert original["gallery_title"] == title
    assert uid(title, "P12 · По спросу/24m/ohlc", "full-P12") in ticker
    assert view._study_label(title) == "По тикеру · " + title

    for row in rows:
        if row["label"] != "P10":
            row["config_id"] += "-demand" if row["funding_policy"] == "По спросу" else "-equal"
        if row["funding_policy"] == "По спросу":
            row["previous_funding"] = PREVIOUS
    run.write_json(
        root / "study.json", dict(study, asset_identity_v1={"registry_sha256": "a" * 64})
    )
    run.write_json(root / "results.json", rows)
    *_, updated, project = delist_gallery.read(root)
    title = "По проекту · " + title
    assert updated["gallery_title"] == view._study_label(title) == title
    assert len(ticker) == len(project) == 24 and ticker.keys().isdisjoint(project)
    for r in project.values():
        assert view._configuration_label(title, r["id"]) == "full-" + r["label"]
        key = counterpart(
            dict(study=title, cid=r["id"], scenario=r["scenario"], price_order=r["order"])
        )
        assert key and project[key]["funding_policy"] == r["funding_policy"]
        assert project[key]["months"] == r["months"] and project[key]["order"] != r["order"]
    rows[0]["previous_funding"] = dict(PREVIOUS, gate="1")
    run.write_json(root / "results.json", rows)
    with pytest.raises(ValueError, match="invalid previous funding"):
        delist_gallery.read(root)


def test_project_card_shows_wallet_changes_in_selected_scope_only() -> None:
    params = dict(
        project_grouping=True,
        venue_funding_v1=WALLETS,
        previous_funding=PREVIOUS,
        initial_capital="700",
        funding_policy="По спросу",
        funding_months=24,
    )
    totals = {"ohlc": dict(rp="168", monthly_rp_pct="70", monthly_rp_usdt="7")}
    with patch.object(view, "st") as ui:
        view.rules({"parameters": params})
        assert "проекты" in ui.write.call_args_list[0].args[0]
        view.order_summary(totals, "pct", "gate", funding=params)
        note = ui.caption.call_args_list[0].args[0]
        assert "GATE 101.000001 → 100" in note and "XT" not in note
        ui.caption.reset_mock()
        view.order_summary(totals, "usdt", "total", funding=params)
        note = ui.caption.call_args_list[0].args[0]
        assert "GATE 101.000001 → 100" in note and "XT 98.999999 → 100" in note


def test_project_measured_demand_without_opening_wallet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "venue-funding-unlimited"
    study = dict(
        schema=funding_audit.SCHEMA,
        asset_identity_v1={"registry_sha256": "a" * 64},
        measure_venue_funding_v1=True,
        tp_freshness_v1=run_venue_funding.TP_POLICY,
    )
    rows = []
    for r in _panel("P12"):
        if r["mode"] != "block_all":
            continue
        name = r["period"] + "-unlimited"
        run.write_json(root / "runs" / name / "verified.json", {})
        rows.append(
            dict(
                r,
                config_id="full-P12",
                packet=name,
                policy="B1",
                funding_policy=run_venue_funding.MEASURE_POLICY,
                required_capital="700",
                required_by_venue=WALLETS,
                monthly_rp_pct=10,
                monthly_rp_on_required_pct=1000 / 700,
                ending_residues={},
            )
        )
    monkeypatch.setattr(
        run_venue_funding, "publication_packets", lambda _: dict.fromkeys(r["packet"] for r in rows)
    )
    run.write_json(root / "study.json", study)
    run.write_json(root / "results.json", rows)
    *_, meta, cases = delist_gallery.read(root)
    assert "без лимита" in meta["gallery_title"] and len(cases) == 4
    assert all(x.get("project_grouping") and "initial_capital" not in x for x in cases.values())
    with patch.object(view, "st") as ui:
        view.rules({"parameters": dict(measure_venue_funding_v1=True, required_by_venue=WALLETS)})
        assert "не задан" in ui.write.call_args_list[0].args[0]
        assert "GATE" in ui.write.call_args_list[1].args[0]
