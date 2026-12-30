"""Attach verified standalone daily stability studies to the SSH results gallery."""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any, Protocol

from scripts import build_results_gallery as gallery
from scripts import (
    delist_gallery,
    equity_gallery,
    research_daily,
    results_daily,
    stability_families,
    stability_independent,
    stability_leaders,
    stability_minute,
    stability_top_leaders,
)
from scripts import research_sweep as run
from scripts.research_accounting_output import financial_rows, require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery, Writer, uid
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS, read_binary

Row = dict[str, Any]


class Arm(Protocol):
    @property
    def number(self) -> int: ...
    @property
    def group(self) -> str: ...
    @property
    def review(self) -> int: ...
    def config(self) -> Row: ...


StudyMeta = tuple[str, str, tuple[Arm, ...]]
SEARCH_SCHEMA = "grid-stability-search-v1"
LEADER_SCHEMA = "grid-five-prepost-v3"
LEADER_TITLE = "Лидеры · Полная сетка BUY · 7 бирж"
PANEL_SCHEMA = "grid-leaders-67-v1"
PANEL_TITLE = "Лидеры · 67 одиночных стратегий · 7 бирж"
STUDIES: dict[str, StudyMeta] = {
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
    "grid-stability-v14": (
        "R14 · Четыре семейства лидеров · 12 одиночных стратегий",
        "Q",
        stability_families.ARMS,
    ),
}


def _study_meta(study: Row) -> StudyMeta:
    if study["schema"] in delist_gallery.SCHEMAS:
        return study["gallery_title"], "", ()
    if study["schema"] == PANEL_SCHEMA:
        return PANEL_TITLE, "", ()
    if study["schema"] == LEADER_SCHEMA:
        return LEADER_TITLE, "", ()
    if study["schema"] != SEARCH_SCHEMA:
        return STUDIES[study["schema"]]
    from scripts import stability_search

    arms = stability_search.arms_for(study)
    label = f"I{study['iteration']:02d}"
    # A changed roster must not create a second source for the same iteration.
    return f"Поиск · {label} · Одиночные стратегии", label + "Q", arms


def _read(root: Path) -> tuple[Path, str, Row, Row, dict[str, Row]]:
    status = run.read_json(root / "status.json")
    if status["status"] == "REPLAY_COMPLETE":
        if "completed_cases" in status:
            return _read_panel(root, status)
        return _read_leaders(root, status)
    require(status["status"] == "COMPLETE", "study not verified")
    if (
        "receipt" not in status
        and run.read_json(root / "study.json")["schema"] in delist_gallery.SCHEMAS
    ):
        return delist_gallery.read(root)
    digest = status["receipt"]
    source = verified(root / "verified/verified.json", digest)
    meta = run.read_json(source)
    study = run.read_json(verified(root / "study.json", meta["study"]))
    title, prefix, arms = _study_meta(study)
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


def _read_panel(root: Path, status: Row) -> tuple[Path, str, Row, Row, dict[str, Row]]:
    """Join the five completed batches against the frozen 67-strategy roster."""
    study_hash = run.read_json(root / "analysis/checks.json")["study_sha256"]
    study = run.read_json(verified(root / "study.json", study_hash))
    matrix = run.read_json(verified(root / "analysis/matrix.json", study["matrix_sha256"]))
    candidates = {r["config"]["id"]: r for r in matrix["candidates"]}
    require(
        study["state"] == "PREPARED"
        and status["series"] == 5
        and status["completed_cases"]
        == status["total"]
        == study["cases"]
        == matrix["scenarios"]
        == 268
        and len(candidates)
        == len(matrix["candidates"])
        == study["config_count"]
        == matrix["total"]
        == 67
        and len(study["packets"]) == study["plans_checked"] == 36,
        "incomplete leader panel",
    )
    script_hash = run.sha256(root / "analysis/summary67.py")
    source = root / "reports/series-05/cases.json"
    digest = run.sha256(source)
    reported = []
    receipts: dict[str, str] = {}
    packets: dict[str, list[Row]] = {}
    cases: dict[str, Row] = {}
    for batch in range(1, 6):
        tag = f"series-{batch:02}"
        completed = run.read_json(root / "runs" / tag / "status.json")
        report = run.read_json(root / "reports" / tag / "batch.json")
        binding = report["binding"]
        entries = [p for p in study["packets"] if p["batch"] == batch]
        require(
            completed["status"] == "REPLAY_COMPLETE"
            and completed["packets"] == len(entries) > 0
            and sorted(completed["completed"]) == sorted(p["name"] for p in entries)
            and binding["study"] == study_hash
            and binding["script"] == script_hash
            and set(binding) == {"study", "script", *(p["name"] for p in entries)},
            "unbound leader batch",
        )
        reported.extend(report["cases"])
        offset = 0
        for p in entries:
            name = p["name"]
            key = f"runs/{tag}/{name}"
            require(
                re.fullmatch(r"(12|24)-(ohlc|olhc)-b(15|30)-r(15|30|60)-1", name) is not None
                and key not in receipts
                and p["path"] == f"plans/{tag}/{name}.json.gz",
                "unexpected leader packet",
            )
            n, order, bar, review, _ = name.split("-")
            folder = root / key
            receipts[key] = binding[name]
            proof = run.read_json(verified(folder / "verified.json", binding[name]))
            plan = run.read_json(verified(folder / "plan.json", proof["plan_sha256"]))
            expected = json.loads(
                gzip.decompress(verified(root / p["path"], p["sha256"]).read_bytes())
            )
            sources = json.dumps(plan["sources"], sort_keys=True, separators=(",", ":")).encode()
            require(
                plan == dict(expected, resume=plan["resume"], runtime_limits=plan["runtime_limits"])
                and not proof["resource_error"]
                and proof["binary_sha256"] == study["binary_sha256"]
                and hashlib.sha256(sources).hexdigest() == study["source_sha256"]
                and len({s["id"] for s in plan["sources"]}) == len(plan["sources"]) == 5212
                and Counter(s["venue"] for s in plan["sources"]) == study["venues"]
                and plan["selection_review_minutes"] == int(review[1:])
                and [cfg["id"] for cfg in plan["configurations"]] == p["ids"]
                and plan["configurations"] == [candidates[cid]["config"] for cid in p["ids"]],
                "leader panel execution plan changed",
            )
            summary = proof["summary"]
            frames = engine_results(folder / "engine", summary)
            packets[key] = []
            for cid, frame in zip(p["ids"], frames, strict=True):
                row = report["cases"][offset]
                offset += 1
                candidate = candidates[cid]
                scenario = f"{cid}/{n}m/{order}"
                token = uid(PANEL_TITLE, scenario, cid)
                require(
                    token not in cases
                    and candidate["batch"] == batch
                    and candidate["bar_minutes"] == summary["selection_bar_minutes"] == int(bar[1:])
                    and candidate["effective_review_minutes"]
                    == frame.get("selection_review_minutes", plan["selection_review_minutes"])
                    and row["scenario"] == f"{n}-{order}"
                    and row["id"] == frame["id"] == cid
                    and row["trade_hash"] == frame["trade_hash"],
                    "unmatched leader panel trajectory",
                )
                cases[token] = _panel_case(
                    frame, row, summary["venue_order"], scenario, int(n), order
                )
                packets[key].append(cases[token])
        require(offset == len(report["cases"]), "extra leader results")
    require(
        len(cases) == 268 and len(packets) == 36 and reported == json.loads(source.read_bytes()),
        "incomplete or changed leader results",
    )
    meta = dict(receipts=receipts, rows=packets)
    return source, digest, meta, dict(study, schema=PANEL_SCHEMA), cases


def _panel_case(frame: Row, row: Row, venues: list[str], scenario: str, n: int, order: str) -> Row:
    """Bind exact financial results to the cumulative report, which displays rounded ratios."""
    total = financial_rows(frame)[0]["total"]
    time = gallery.event_times(venues, frame)["total"]
    hold = gallery.holding_stats(total, time)["holding_days"]
    peak = F(total["spent_max"])
    rate = 100 * F(total["rp"]) / n / peak
    dd = 100 * F(total["max_drawdown"]) / peak
    months = frame["performance"]["total"]["monthly"]
    require(
        peak == F(row["peak"])
        and F(total["rp"]) == F(row["rp"])
        and float(rate) == row["pct"]
        and float(dd) == row["dd_pct"]
        and float(F(hold)) == row["hold_days"]
        and len(months) == n
        and [F(m["peak_spent"]) for m in months] == list(map(F, row["monthly_peak"]))
        and [F(m["net_profit_closed"]) - F(m["net_loss_closed"]) for m in months]
        == list(map(F, row["monthly_rp"])),
        "leader financial results differ from engine",
    )
    return dict(row, scenario=scenario, months=n, order=order, hold=hold, rate=rate, dd=dd)


def _read_leaders(root: Path, status: Row) -> tuple[Path, str, Row, Row, dict[str, Row]]:
    """Bind the five-leader audit to the actual execution plans and exact portfolio totals."""
    from scripts import leader_execution_audit

    source = root / "verified/verified.json"
    digest = run.sha256(source)
    receipt = run.read_json(verified(source, digest))
    study = run.read_json(verified(root / "study.json", receipt["study_sha256"]))
    require(
        receipt["schema"] == "grid-five-prepost-audit-v3"
        and study["schema"] == LEADER_SCHEMA
        and study["bingx_limit_notional_v1"] is True
        and sorted(status["completed"]) == sorted(study["packets"]) == sorted(receipt["packets"]),
        "incomplete leader audit",
    )
    rows = read_binary(source.parent / "rows.bin", receipt["files"]["rows.bin"])
    require(len(rows) == receipt["scenarios"] == len(study["cases"]), "missing leader scenarios")
    cases: dict[str, Row] = {}
    packets: dict[str, list[Row]] = {}
    for folder, expected, members, binary in leader_execution_audit.inputs(root):
        proof = run.read_json(verified(folder / "verified.json", receipt["packets"][folder.name]))
        plan = run.read_json(verified(folder / "plan.json", proof["plan_sha256"]))
        require(
            binary == proof["binary_sha256"]
            and not proof["resource_error"]
            and plan
            == dict(expected, resume=plan["resume"], runtime_limits=plan["runtime_limits"]),
            "leader execution plan changed",
        )
        packets[folder.name] = []
        for member in members:
            row = rows[len(cases)]
            require(
                all(row[k] == v for k, v in member.items())
                and row["cids"] == [member["config_id"]]
                and row["id"] == member["base"] + "-" + member["stage"],
                "unmatched leader trajectory",
            )
            variant = "основной" if member["stage"] == "prepost" else "контроль со сбросом"
            scenario = f"{member['base']} · {variant}/{member['months']}m/{member['order']}"
            key = uid(LEADER_TITLE, scenario, member["config_id"])
            require(key not in cases, "duplicate leader trajectory")
            cases[key] = dict(
                id=member["config_id"],
                scenario=scenario,
                order=member["order"],
                months=member["months"],
                trade_hash=row["trade_hash"],
                venues=row["venues"],
                hold=row["exact_holding"],
                rp=row["rp"],
                peak=row["peak"],
                rate=100 * F(row["rp"]) / member["months"] / F(row["peak"]),
                dd=100 * F(row["drawdown"]) / F(row["peak"]),
            )
            packets[folder.name].append(cases[key])
    require(len(cases) == len(rows), "incomplete leader roster")
    return source, digest, dict(receipts=receipt["packets"], rows=packets), study, cases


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


def _parameters(arm: Arm, cfg: Row, frame: Row, plan: Row, summary: Row) -> Row:
    params = dict(cfg, **{k: plan[k] for k in gallery.RULE_FLAGS if k in plan})
    params["selection_review_minutes"] = arm.review
    if isinstance(arm, (stability_leaders.Arm, stability_minute.MinuteArm)):
        return params
    params["selection_bar_minutes"] = summary["selection_bar_minutes"]
    if not isinstance(arm, stability_top_leaders.TopArm):
        # A 120-minute strategy may share a 60-minute packet. Only overrides
        # are written in individual engine frames.
        require(
            frame.get("selection_review_minutes", summary["selection_review_minutes"]) == arm.review
            and all(
                F(frame[k]) == F(cfg[k])
                for k in (
                    "step_pct",
                    "tp_pct",
                    "exchange_tp_pct",
                    "global_tp_pct",
                    "grid_depth_pct",
                )
            )
            and all(
                frame.get(k) == cfg.get(k)
                for k in (
                    "addition_age_v1",
                    "rank_exit_v1",
                    "max_additions_v1",
                    "first_buy_only_v1",
                )
            )
            and all(
                frame["portfolio_selection"].get(k) == value
                for k, value in cfg["portfolio_selection_v1"].items()
            ),
            "family card settings differ from execution",
        )
    return params


def _packet(
    root: Path, work: Path, name: str, digest: str, meta: Row, study: Row
) -> tuple[Path, list[str], list[tuple[Row, Row, Row]]]:
    folder = root / name
    panel = study["schema"] == PANEL_SCHEMA
    n, order, group = Path(name).name.split("-", 2) if panel else name.split("-")
    receipt = run.read_json(verified(folder / "verified.json", meta["receipts"][name]))
    plan = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
    eng = folder / "engine"
    summary = run.read_json(verified(eng / "summary.json", receipt["summary_sha256"]))
    window = "annual" if n == "12" else "continuous"
    leaders = panel or study["schema"] == LEADER_SCHEMA
    title, prefix, arms = _study_meta(study)
    title = study.get("gallery_title", title)
    search = study["schema"] == SEARCH_SCHEMA
    require(
        summary == receipt["summary"]
        and summary["status"] == "COMPLETE_DIAGNOSTIC"
        and summary["audit"]["source_sha256_verified"]
        and summary["source_count"] == 5212
        and len(set(summary["venue_order"])) == len(summary["venue_order"]) == 7
        and summary["processed_records"] == EXPECTED[window]
        and summary["intraminute_order_v1"] == plan["intraminute_order_v1"] == order.upper()
        and summary["build_sha256"]
        == receipt["binary_sha256"]
        == study["binary_sha256" if leaders else "binary"]
        and receipt["exit_code"] == 0
        and not receipt["cancelled"]
        and (plan["start_ms"], plan["end_ms"]) == WINDOWS[window],
        "unverified stability engine",
    )
    if prefix == "M":
        stability_minute.validate_plan(plan, group)
    elif prefix == "N":
        stability_independent.validate_plan(plan, group)
    elif prefix in ("P", "Q") or search:
        if search:
            from scripts import stability_search

            stability_search.validate_plan(plan, group)
        elif prefix == "P":
            stability_top_leaders.validate_plan(plan, group)
        else:
            stability_families.validate_plan(plan, group)
        require(
            summary["selection_bar_minutes"] == (30 if group == "standard" else 15)
            and summary["selection_review_minutes"] == plan["selection_review_minutes"]
            and summary.get("observed_bars_v1", False) is plan.get("observed_bars_v1", False),
            "incorrect ranking intervals or coverage",
        )
    frames = list(engine_results(eng, summary))
    tape = verified(eng / "series.bin", summary["portfolio_phases_v1"]["sha256"])
    bindings, cards = {}, []
    if leaders:
        from scripts.leader_execution_audit import _ledger
        from scripts.stability_metrics import _scientific_hash

        if panel:
            daily = summary["daily_balance_series_v1"]
            require(
                daily["tp_starts"]
                and daily["bytes"] == tape.stat().st_size
                and daily["sha256"] == summary["portfolio_phases_v1"]["sha256"]
                and summary["execution_model"] == "limit_orders_v1"
                and summary["venue_order"] == sorted(study["venues"]),
                "invalid leader panel daily series",
            )
        require(
            summary["plan_sha256"] == _scientific_hash(plan)
            and not summary["duration_stopped"]
            and (panel or summary["selection_bar_minutes"] == (30 if group == "ABC" else 15))
            and summary["selection_review_minutes"] == plan["selection_review_minutes"]
            and summary.get("observed_bars_v1", False) is plan.get("observed_bars_v1", False),
            "wrong leader schedule",
        )
        rows = meta["rows"][name]
    else:
        rows = read_binary(root / "verified" / f"{name}.bin", meta["files"][f"{name}.bin"])
    roster = [a for a in arms if a.group == group]
    require(leaders or len(roster) == len(frames), "wrong stability packet size")
    for i, (cfg, frame, row) in enumerate(zip(plan["configurations"], frames, rows, strict=True)):
        if leaders:
            _ledger(cfg, frame, plan)
            scenario = row["scenario"]
            params = dict(cfg, **{k: plan[k] for k in gallery.RULE_FLAGS if k in plan})
            params["selection_review_minutes"] = frame.get(
                "selection_review_minutes", plan["selection_review_minutes"]
            )
            params["selection_bar_minutes"] = summary["selection_bar_minutes"]
            params["bingx_limit_notional_v1"] = True
        else:
            arm = roster[i]
            require(
                cfg == arm.config()
                and frame["id"] == cfg["id"]
                and frame.get("independent_minute_tp_cycles_v1", False)
                is (prefix in ("N", "P", "Q") or search),
                "unmatched engine frame",
            )
            scenario = f"{prefix}{arm.number:02}/{n}m/{order}"
            params = _parameters(arm, cfg, frame, plan, summary)
        binding = dict(
            source=digest,
            trade_hash=frame["trade_hash"],
            uid=uid(title, scenario, cfg["id"]),
            scenario=scenario,
        )
        bindings[cfg["id"]] = binding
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
            if "tp_basis" in expected:
                require(
                    F(stats["profit_closed"]) == F(expected["realized_profit"])
                    and F(stats["total_pnl"]) == F(expected["total_pnl"])
                    and card["parameters"]["tp_basis"] == expected["tp_basis"]
                    and row["pairs"] == card["parameters"]["eligible_pairs"],
                    "Equity result differs from the verified card",
                )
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
        if path.parent.is_relative_to(destination.parent):
            path.rename(target)
        else:
            # A resumable archived run retains its daily cache at no extra data cost.
            doc = run.read_json(verified(path / "manifest.json", path.name))
            with tempfile.TemporaryDirectory(dir=destination) as tmp:
                stage = Path(tmp) / "pack"
                stage.mkdir()
                for file in ("manifest.json", *doc["files"]):
                    os.link(path / file, stage / file)
                stage.chmod(0o755)
                stage.rename(target)
    doc = run.read_json(verified(target / "manifest.json", path.name))
    for name, sha in doc["files"].items():
        verified(target / name, sha)


def _append(
    root: Path,
    work: Path,
    stage: Path,
    title: str,
    source: Path,
    digest: str,
    meta: Row,
    study: Row,
) -> list[Path]:
    if study["schema"] in delist_gallery.SCHEMAS:
        cache = root / "publication/packs" / digest
        with closing(Writer(stage, append=True)) as w:
            verified(source, digest)
            w.source(title, source)
            packs = delist_gallery.append(root, cache, w, title, digest, meta)
        delist_gallery.check_bindings(packs, digest, meta)
        return packs
    packs = []
    with ProcessPoolExecutor(max_workers=6) as pool:
        jobs = [
            pool.submit(_packet, root, work, name, digest, meta, study) for name in meta["receipts"]
        ]
        with closing(Writer(stage, append=True)) as w:
            verified(source, digest)
            w.source(title, source)
            for job in jobs:
                pack, venues, cards = job.result()
                packs.append(pack)
                with closing(DetailCatalog(pack)) as cat:
                    for link, frame, params in cards:
                        signals = next(cat.rows("tp", link["uid"]))
                        signals.pop("starts_utc")
                        cycles = frame["aggregate_cycles"]
                        if cycles.get("empty_reset_control_v1"):
                            cycles["tp_exit_episodes_v1"] = [
                                e for e in cycles["tp_exit_episodes_v1"] if e["original"] > 0
                            ]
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
    return packs


def _activate(pointer: Path, previous: str, edition: Path, packs: list[Path]) -> None:
    """Install immutable files, then select only a complete, additive daily/catalog pair."""
    daily = pointer.parent.parent / "daily"
    with (daily / ".writer").open("a") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        old = results_daily.editions(daily)
        for pack in packs:
            _install(pack, daily)
        _install(edition, pointer.parent)
        Gallery(pointer, edition=edition.name)
        require(run.read_json(pointer) == dict(edition=previous), "catalog changed during staging")
        tokens = list(dict.fromkeys([*old, *(p.name for p in packs)]))
        index = daily / "current.json"
        before = run.read_json(index) if index.exists() else None
        # The replay can run with umask 077. Only the public index files need read access.
        mask = os.umask(0o022)
        try:
            run.write_json(index, dict(schema=results_daily.SCHEMA, packs=tokens))
            require(results_daily.editions(daily) == tokens, "daily index changed")
            run.write_json(pointer, dict(edition=edition.name))
        except BaseException:
            if run.read_json(pointer)["edition"] == edition.name:
                run.write_json(pointer, dict(edition=previous))
            if before is not None:
                run.write_json(index, before)
            else:
                index.unlink(missing_ok=True)
            raise
        finally:
            os.umask(mask)


def _publish_markets(root: Path, digest: str, viewer: Path, study: Row) -> None:
    if study.get("minute_balances_v1"):
        from scripts.asset_minutes import publish_assets

        publish_assets(root, digest, viewer / "minutes" / digest)
    if study["schema"] == equity_gallery.MR:
        from scripts import market_overview

        market_overview.publish(root, viewer=viewer)


def publish(root: Path, *, commit: bool, pointer: Path = DEFAULT) -> str:
    source, digest, meta, study, cases = _read(root)
    title = _study_meta(study)[0]
    dest = pointer.parent
    daily = dest.parent / "daily"
    with (dest / ".extend.lock").open("a") as lock, tempfile.TemporaryDirectory(dir=dest) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if commit and study.get("minute_balances_v1"):
            from scripts.minute_series import publish_minutes

            publish_minutes(root, digest, dest.parent / "minutes")
        if commit and (study["schema"] == equity_gallery.MR or study.get("minute_balances_v1")):
            # Daily balances and execution indexes share one verified journal pass.
            meta["collect_assets"] = True
        original = Gallery(pointer)
        with closing(original.connect()) as db:
            prior = db.execute("select doc,sha from sources where study=?", (title,)).fetchone()
            if prior and prior["sha"] != digest and prior["doc"] != str(source):
                # A different verified run of the same design keeps its own records.
                require(
                    study["schema"] not in delist_gallery.SCHEMAS
                    or study["schema"] == equity_gallery.MR,
                    "duplicate calendar study name",
                )
                title += f" · {root.name} · {digest[:10]}"
                study["gallery_title"] = title
                cases = {uid(title, r["scenario"], r["id"]): r for r in cases.values()}
                if study["schema"] == equity_gallery.MR:
                    # The daily packet bindings and the gallery share the same row objects.
                    for key, row in cases.items():
                        row["uid"] = key
                prior = db.execute("select doc,sha from sources where study=?", (title,)).fetchone()
            if prior:
                require(prior["sha"] == digest, "changed published source")
                if study["schema"] in delist_gallery.SCHEMAS:
                    delist_gallery.check_bindings(
                        [daily / t for t in results_daily.editions(daily)], digest, meta
                    )
                _verify_cards(original, title, cases)
                if commit:
                    _publish_markets(root, digest, dest.parent, study)
                return original.directory.name
        work = Path(tmp)
        stage = work / "stage"
        stage.mkdir()
        gallery.stage_extension(original, stage)
        packs = _append(root, work, stage, title, source, digest, meta, study)
        print("Checking catalog", title, len(cases), flush=True)
        edition = gallery.finish(stage, None, work)
        new = Gallery(work / "current.json")
        require(new.manifest["rows"] == original.manifest["rows"] + len(cases), "wrong case count")
        _verify_cards(new, title, cases)
        verified(source, digest)
        if commit:
            _publish_markets(root, digest, dest.parent, study)
            _activate(pointer, original.directory.name, edition, packs)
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
