"""Cross listing universe, ranking penalty and cycle spacing on the D08 baseline."""

from __future__ import annotations

import sys
from pathlib import Path

from scripts import mr_defense, mr_paired, mr_usdt
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import snapshot_study
from scripts.mr_study import Row, output_plan
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

SCHEMA = "grid-mr-eqb-v1"
GROUPS = ("usdt", "eqb")
ARMS = ("none", "rank", "widen", "both")


def variants(control: Row, group: str) -> list[Row]:
    """Leave listing-based spacing active in all four arms."""
    require(group in GROUPS, "unknown quote universe")
    d08 = mr_defense.variants(control)[7]
    return [
        dict(
            d08,
            id=f"P12-F-{group}-{arm}",
            mr_v1=dict(
                d08["mr_v1"],
                spacing="narrow_wick" if arm in ("widen", "both") else "narrow",
                wick_rank=arm in ("rank", "both"),
            ),
        )
        for arm in ARMS
    ]


def packet(root: Path, name: str, meta: Row) -> Row:
    period, group = name[:7], name[8:]
    require(
        meta["schema"] == SCHEMA
        and meta["stage"] == "eqb"
        and period in PERIODS
        and group in GROUPS
        and name == f"{period}-{group}",
        "invalid EQB packet",
    )
    base = run.read_json(root / "templates" / (period + ".json"))
    require(
        _scientific_hash(base) == meta["templates"][period]
        and base["usdt_listings_v1"] is True
        and "all_quote_listings_v1" not in base
        and base.get("listing_days_v1", 30) == 30
        and base["market_rules_v1"]["sha256"] == run.sha256(root / "calendar.json"),
        "changed D08 reference",
    )
    if group == "eqb":
        del base["usdt_listings_v1"]
        base.update(
            all_quote_listings_v1=True,
            selection_features=meta["selection_features"],
            windows_features_v1=meta["windows_features_v1"],
        )
    return dict(
        base,
        configurations=variants(base["configurations"][0], group),
        threads=4,
        audit_threads=4,
        resume=False,
        output_dir=str(root / "runs" / name / "engine"),
    )


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    verified(root / "controls.json", meta["controls_sha256"])
    return {
        name: packet(root, name, meta)
        for period in PERIODS
        for group in GROUPS
        for name in (f"{period}-{group}",)
    }


def check_packet(root: Path, name: str, rows: list[Row], plan: Row, meta: Row) -> None:
    expected = output_plan(packet(root, name, meta), plan)
    require(_scientific_hash(plan) == _scientific_hash(expected), "changed EQB experiment")
    for cfg, row in zip(expected["configurations"], rows, strict=True):
        wick = row["wicks"]
        steps = row["cycle_step_counts"].keys()
        require(
            row["period"] == name[:7]
            and row["config_id"] == row["label"] == cfg["id"]
            and row["funding"] == cfg["venue_funding_v1"]
            and row["mr_v1"] == cfg["mr_v1"]
            and row["listing_days_v1"] == 30
            and steps == row["cycle_level_counts"].keys()
            and steps <= {"3", "4"}
            and (steps or not row["buy_count"])
            and 0 <= wick["wick_reversals"] <= wick["wick_buys"] <= row["buy_count"],
            "incorrect EQB treatment or fills",
        )
        if cfg["id"] == "P12-F-usdt-rank":
            controls = run.read_json(verified(root / "controls.json", meta["controls_sha256"]))
            # D08 predates the count of lower-wick returns. Compare every other metric.
            repeat = dict(row, wicks={k: v for k, v in wick.items() if k != "wick_reversals"})
            mr_paired.check_repeat(controls[name[:7]], repeat)


def prepare(root: Path, binary: Path, defense: Path, cache: Path) -> None:
    prior, rows = mr_defense._archive(defense)
    require(prior["adaptive"]["stage"] == "defense", "expected defense baseline")
    templates = {p: run.read_json(defense / "templates" / f"{p}.json") for p in PERIODS}
    base = templates[PERIODS[0]]
    plan = mr_usdt.inputs(templates, cache, all_quotes=True)
    require(
        all(
            t["observation_delistings_v1"] == plan["observation_delistings_v1"]
            and t["delistings_v1"] == plan["delistings_v1"]
            for t in templates.values()
        ),
        "listing calendars differ",
    )
    selection, receipt = mr_usdt.prepare(plan, base["market_rules_v1"], cache, binary)
    require(
        receipt["schema"] == "grid-windows-receipt-v1"
        and receipt["path"] == str(cache / "windows.bin")
        and receipt["trade_count"] == len(base["sources"]) == 5212
        and receipt["scanned_records"] > 0
        and verified(cache / "windows.bin", receipt["sha256"]).stat().st_size == receipt["bytes"],
        "wrong EQB windows",
    )
    controls = {r["period"]: r for r in rows if r["config_id"] == "P12-D08-P90-w60-top"}
    require(controls.keys() == set(PERIODS), "missing D08 references")
    meta = dict(
        schema=SCHEMA,
        stage="eqb",
        templates=prior["adaptive"]["templates"],
        reference=run.sha256(defense / "results.json"),
        selection_features=selection,
        windows_features_v1={k: receipt[k] for k in ("path", "sha256")},
    )
    mr_defense._copy_inputs(root, defense, prior, controls, meta)
    snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit("mr_eqb NEW_ROOT GRID_BACKTEST DEFENSE_ROOT EQB_CACHE")
    prepare(*(Path(arg).resolve() for arg in sys.argv[1:]))
