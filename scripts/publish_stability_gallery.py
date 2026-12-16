"""Attach verified standalone daily stability studies to the SSH results gallery."""

from __future__ import annotations

import argparse
import fcntl
import tempfile
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import build_results_gallery as gallery
from scripts import (
    research_daily,
    results_daily,
    stability_independent,
    stability_leaders,
    stability_minute,
    stability_top_leaders,
)
from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery, Writer, uid
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS, read_binary

Row = dict[str, Any]
Arm = stability_leaders.Arm | stability_minute.MinuteArm | stability_top_leaders.TopArm
STUDIES: dict[str, tuple[str, str, tuple[Arm, ...]]] = {
    "grid-stability-v10": ("R10 · 15 одиночных стратегий", "S", stability_leaders.ARMS),
    "grid-stability-v11": (
        "R11 · Минутный SELL · 14 одиночных стратегий",
        "M",
        stability_minute.ARMS,
    ),
    "grid-stability-v12": (
        "R12 · Независимые циклы TP · 10 одиночных стратегий",
        "N",
        stability_independent.ARMS,
    ),
    "grid-stability-v13": (
        "R13 · Топ-20 и топ-40 · 12 одиночных стратегий",
        "P",
        stability_top_leaders.ARMS,
    ),
}


def _read(root: Path) -> tuple[Path, str, Row, Row, dict[str, Row]]:
    status = run.read_json(root / "status.json")
    require(status["status"] == "COMPLETE", "study not verified")
    digest = status["receipt"]
    source = verified(root / "verified/verified.json", digest)
    meta = run.read_json(source)
    study = run.read_json(verified(root / "study.json", meta["study"]))
    title, prefix, arms = STUDIES[study["schema"]]
    packets = {f"{n}-{o}-{a.group}" for n in (12, 24) for o in ORDERS for a in arms}
    require(
        study["configurations"] == [a.config() for a in arms]
        and len(study["packets"]) == len(packets)
        and packets == set(study["packets"]) == meta["receipts"].keys()
        and meta["trajectories"] == status["verified_rows"] == 4 * len(arms),
        "incomplete stability study",
    )
    rows = read_binary(source.parent / "ranking.bin", meta["files"]["ranking.bin"])["cases"]
    expected = {(a.number, n, o): a.config()["id"] for a in arms for n in (12, 24) for o in ORDERS}
    cases = {}
    for r in rows:
        number, months, order = r["number"], r["months"], r["order"]
        key = (number, months, order)
        require(key in expected and expected.pop(key) == r["id"], "unmatched ranking")
        scenario = f"{prefix}{number:02}/{months}m/{order}"
        cases[uid(title, scenario, r["id"])] = dict(r, scenario=scenario)
    require(not expected, "missing ranking")
    return source, digest, meta, study, cases


def _activity(frame: Row, result: Row, venues: list[str]) -> Row:
    """Use the study's observed-day denominator, never the span from first to last bar."""
    require(
        result["id"] == frame["id"] and result["trade_hash"] == frame["trade_hash"],
        "unmatched venue statistics",
    )
    activity = {}
    calendar = frame["aggregate_cycles"]["monthly_trade_days_v1"]
    for i, (venue, totals) in enumerate(zip(venues, frame["venues"], strict=True)):
        metrics = result["venues"][venue]
        masks = [pair[i] for _, pair in calendar]
        days = sum((b | s).bit_count() for b, s in masks)
        require(
            totals["venue"] == venue
            and metrics["buy"] == totals["buy_count"]
            and metrics["sell"] == totals["sell_count"]
            and metrics["sell_days"] == sum(s.bit_count() for _, s in masks)
            and metrics["active"] == sum(bool(b | s) for b, s in masks)
            and metrics["active"] <= metrics["available"] <= result["months"]
            and days <= metrics["days"],
            "venue activity differs from daily study",
        )
        activity[venue] = dict(
            active_days=days,
            available_days=metrics["days"],
            sell_days=metrics["sell_days"],
            months=metrics["active"],
            available_months=metrics["available"],
        )
    return activity


def _packet(
    root: Path, work: Path, name: str, digest: str, meta: Row, study: Row
) -> tuple[Path, list[str], list[tuple[Row, Row, Row]]]:
    folder = root / name
    n, order, group = name.split("-")
    receipt = run.read_json(verified(folder / "verified.json", meta["receipts"][name]))
    plan = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
    eng = folder / "engine"
    summary = run.read_json(verified(eng / "summary.json", receipt["summary_sha256"]))
    window = "annual" if n == "12" else "continuous"
    title, prefix, arms = STUDIES[study["schema"]]
    require(
        summary == receipt["summary"]
        and summary["status"] == "COMPLETE_DIAGNOSTIC"
        and summary["audit"]["source_sha256_verified"]
        and summary["source_count"] == 5212
        and len(set(summary["venue_order"])) == len(summary["venue_order"]) == 7
        and summary["processed_records"] == EXPECTED[window]
        and summary["intraminute_order_v1"] == plan["intraminute_order_v1"] == order.upper()
        and summary["build_sha256"] == receipt["binary_sha256"] == study["binary"]
        and receipt["exit_code"] == 0
        and not receipt["cancelled"]
        and (plan["start_ms"], plan["end_ms"]) == WINDOWS[window],
        "unverified stability engine",
    )
    if prefix == "M":
        stability_minute.validate_plan(plan, group)
    elif prefix == "N":
        stability_independent.validate_plan(plan, group)
    elif prefix == "P":
        stability_top_leaders.validate_plan(plan, group)
        require(
            summary["selection_bar_minutes"] == 15
            and summary["selection_review_minutes"] == plan["selection_review_minutes"]
            and summary.get("observed_bars_v1", False) is plan.get("observed_bars_v1", False),
            "incorrect ranking intervals or coverage",
        )
    frames = list(engine_results(eng, summary))
    tape = verified(eng / "series.bin", summary["portfolio_phases_v1"]["sha256"])
    bindings, cards = {}, []
    rows = read_binary(root / "verified" / f"{name}.bin", meta["files"][f"{name}.bin"])
    for arm, cfg, frame, row in zip(
        (a for a in arms if a.group == group), plan["configurations"], frames, rows, strict=True
    ):
        require(
            cfg == arm.config()
            and frame["id"] == cfg["id"]
            and frame.get("independent_minute_tp_cycles_v1", False) is (prefix in ("N", "P")),
            "unmatched engine frame",
        )
        scenario = f"{prefix}{arm.number:02}/{n}m/{order}"
        binding = dict(
            source=digest,
            trade_hash=frame["trade_hash"],
            uid=uid(title, scenario, cfg["id"]),
            scenario=scenario,
        )
        bindings[cfg["id"]] = binding
        params = dict(cfg, **{k: plan[k] for k in gallery.RULE_FLAGS if k in plan})
        params["selection_review_minutes"] = arm.review
        if prefix == "P":
            params["selection_bar_minutes"] = summary["selection_bar_minutes"]
        cards.append(
            (dict(binding, activity=_activity(frame, row, summary["venue_order"])), frame, params)
        )
    destination = research_daily.publish(
        work / name,
        dict(study=digest, packet=name, tp_starts=True),
        frames,
        tape,
        bindings,
        lambda: None,
    )
    return destination, summary["venue_order"], cards


def _verify_cards(current: Gallery, title: str, cases: dict[str, Row]) -> None:
    with closing(current.connect()) as db:
        records = list(db.execute("select * from cases where study=?", (title,)))
        require({r["uid"] for r in records} == cases.keys(), "missing stability cards")
        for row in records:
            expected = cases[row["uid"]]
            card = current.blob(db, row["card"])
            stats = card["scopes"]["total"]["stats"]
            require(
                row["cid"] == expected["id"]
                and row["scenario"] == expected["scenario"]
                and row["price_order"] == expected["order"]
                and card["trade_hash"] == expected["trade_hash"]
                and row["tp"] is not None
                and F(stats["holding_days"]) == F(expected["hold"])
                and F(stats["monthly_rp_pct"]) == F(expected["rate"])
                and F(stats["spent_max"]) == F(expected["peak"])
                and F(stats["rp"]) == F(expected["rp"])
                and 100 * F(stats["max_drawdown"]) / F(stats["spent_max"]) == F(expected["dd"]),
                "card differs from verified stability results",
            )


def _install(path: Path, destination: Path) -> None:
    target = destination / path.name
    if not target.exists():
        path.rename(target)
    doc = run.read_json(verified(target / "manifest.json", path.name))
    for name, sha in doc["files"].items():
        verified(target / name, sha)


def publish(root: Path, *, commit: bool, pointer: Path = DEFAULT) -> str:
    source, digest, meta, study, cases = _read(root)
    title = STUDIES[study["schema"]][0]
    dest = pointer.parent
    daily = dest.parent / "daily"
    with (dest / ".extend.lock").open("a") as lock, tempfile.TemporaryDirectory(dir=dest) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = Gallery(pointer)
        with closing(original.connect()) as db:
            if prior := db.execute("select sha from sources where study=?", (title,)).fetchone():
                require(prior[0] == digest, "changed published source")
                _verify_cards(original, title, cases)
                return original.directory.name
        work = Path(tmp)
        stage = work / "stage"
        stage.mkdir()
        gallery.stage_extension(original, stage)
        packs = []
        with ProcessPoolExecutor(max_workers=6) as pool:
            jobs = [
                pool.submit(_packet, root, work, name, digest, meta, study)
                for name in meta["receipts"]
            ]
            with closing(Writer(stage, append=True)) as w:
                w.source(title, source)
                for job in jobs:
                    pack, venues, cards = job.result()
                    packs.append(pack)
                    with closing(DetailCatalog(pack)) as cat:
                        for link, frame, params in cards:
                            signals = next(cat.rows("tp", link["uid"]))
                            signals.pop("starts_utc")
                            gallery.import_native(
                                w,
                                title,
                                link["scenario"],
                                frame,
                                params,
                                venues,
                                signals,
                                link["activity"],
                            )
        edition = gallery.finish(stage, None, work)
        new = Gallery(work / "current.json")
        require(new.manifest["rows"] == original.manifest["rows"] + len(cases), "wrong case count")
        _verify_cards(new, title, cases)
        if commit:
            with (daily / ".writer").open("a") as writer:
                fcntl.flock(writer, fcntl.LOCK_EX)
                old = results_daily.editions(daily)
                for pack in packs:
                    _install(pack, daily)
                _install(edition, dest)
                tokens = list(dict.fromkeys([*old, *(p.name for p in packs)]))
                run.write_json(
                    daily / "current.json", dict(schema=results_daily.SCHEMA, packs=tokens)
                )
                run.write_json(pointer, dict(edition=edition.name))
        return edition.name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--publish", action="store_true", help="Switch pointers after verification")
    args = parser.parse_args()
    print(
        "Published" if args.publish else "Verified",
        publish(args.root.resolve(), commit=args.publish),
    )
