"""Publish verified delisting and historical market-rule studies in the ordinary gallery."""

from __future__ import annotations

import json
import multiprocessing
import os
import shutil
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import equity_gallery, funding_audit, research_daily, results_daily, run_market_rules
from scripts import research_sweep as run
from scripts.delist_storage import FINANCIAL, RESERVE, packet_files
from scripts.delist_storage_gate import publication_packets
from scripts.mr_study import full_fill_config
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.results_gallery import Writer, uid
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_daily_balances import available_ram
from scripts.run_global_tp_release import EXPECTED, WINDOWS
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
SCHEMA = "grid-delist-study-v1"
NET_GLOBAL = "grid-p12-net-global-v1"
LAST_KNOWN = "grid-last-known-tp-B1-v1"
TP_LEVELS = "grid-last-known-tp-levels-B1-v1"
SCHEMAS = (
    SCHEMA,
    run_market_rules.SCHEMA,
    funding_audit.SCHEMA,
    NET_GLOBAL,
    LAST_KNOWN,
    TP_LEVELS,
    *equity_gallery.SCHEMAS,
)
LABELS = {
    "stop_only": "Только остановка торгов",
    "block_all": "Без BUY с объявления",
    "block_entries": "Без новых входов с объявления",
}
RULE_LABELS = {
    "B1": "B1 · исходный минимум при отсутствии данных",
    "B2": "B2 · без BUY при неизвестном старом минимуме",
}


def _net_global_packets(root: Path, study: Row) -> dict[str, dict[str, str]]:
    """Admit just the paired P12 experiment against its two B1 controls."""
    status = run.read_json(root / "status.json")
    require(
        status["status"] == "COMPLETE"
        and status["completed"] == status["audited"] == status["total"] == 4
        and status["study_sha256"] == run.sha256(root / "study.json")
        and study["periods"] == ["24-ohlc", "24-olhc"]
        and study["config"] == "full-P12"
        and study["check"] == "global_exit_net_check_v1"
        and study["policy"] == "B1",
        "incomplete global TP comparison",
    )
    rules = run_market_rules.manifest(root, study["binary_sha256"])
    require(study["calendar_sha256"] == rules["calendar_sha256"], "wrong P12 rules")
    checks = []
    hashes = {}
    for period in study["periods"]:
        name = f"{period}-B1"
        plan = run_market_rules.make_plan(root, period, "B1", study["calendar_sha256"])
        control = plan["configurations"][0]
        variant = dict(control, id="full-P12-net", global_exit_net_check_v1=True)
        plan.update(configurations=[control, variant], audit_threads=12)
        hashes[name] = run_market_rules.packet_hashes(root / "runs" / name, study, plan)
        rows = json.loads((root / "checks" / f"{name}.json").read_bytes())
        for row, cfg in zip(rows, plan["configurations"], strict=True):
            require(
                row["config_id"] == cfg["id"]
                and row["period"] == period
                and row["packet"] == name
                and row["policy"] == "B1"
                and row["mode"] == run_market_rules.MODE
                and row["build_sha256"] == study["binary_sha256"]
                and row["series_sha256"] == hashes[name]["series.bin"],
                "mismatched global TP comparison",
            )
        checks.extend(rows)
    source = verified(root / "results.json", status["results_sha256"])
    require(checks == json.loads(source.read_bytes()), "changed global TP results")
    return hashes


def _last_known_packets(root: Path, study: Row) -> dict[str, dict[str, str]]:
    """Check the two B1 controls and their separate last-price experiments."""
    from scripts.run_venue_funding import receipt

    status = run.read_json(root / "status.json")
    binary = study["binary_sha256"]
    levels = study["schema"] == TP_LEVELS
    require(
        status["state"] == "VERIFIED"
        and status["total"] == status["verified"] == (12 if levels else 8)
        and (not levels or study["global_tp"] == [3, 4, 5])
        and status["study_sha256"] == run.sha256(root / "study.json")
        and study["calendar_sha256"] == run_market_rules.manifest(root, binary)["calendar_sha256"],
        "incomplete last-price comparison",
    )
    checks = []
    packets = {}
    for period in ("24-ohlc", "24-olhc"):
        name = f"{period}-B1"
        plan = run_market_rules.make_plan(root, period, "B1", study["calendar_sha256"])
        controls = plan["configurations"]
        if levels:
            configs = [
                dict(
                    c,
                    id=f"{c['id']}-g{g}-last",
                    tp_freshness_v1="last_known",
                    global_tp_pct=f"{g}.0",
                )
                for g in study["global_tp"]
                for c in controls
            ]
            plan.update(configurations=configs, threads=6, audit_threads=4)
        else:
            variants = [
                dict(c, id=c["id"] + "-last", tp_freshness_v1="last_known") for c in controls
            ]
            plan.update(configurations=controls + variants, threads=4, audit_threads=6)
        _, hashes = receipt(root / "runs" / name, plan, binary, EXPECTED["continuous"])
        packets[name] = hashes
        rows = json.loads((root / "checks" / f"{name}.json").read_bytes())
        for row, cfg in zip(rows, plan["configurations"], strict=True):
            require(
                row["config_id"] == cfg["id"]
                and row["packet"] == name
                and row["months"] == 24
                and row["order"] == plan["intraminute_order_v1"]
                and row["policy"] == "B1"
                and row["mode"] == run_market_rules.MODE
                and row["build_sha256"] == binary
                and row["series_sha256"] == hashes["series.bin"],
                "mismatched last-price comparison",
            )
        checks.extend(rows)
    source = verified(root / "results.json", status["results_sha256"])
    require(checks == json.loads(source.read_bytes()), "changed last-price results")
    return packets


def _recover_residues(folder: Path, rows: list[Row]) -> list[Row]:
    """Older funded receipts lack the final sub-lots. Recover only ambiguous packets."""
    from scripts.market_rules_audit import verify

    with packet_files(folder, series=False) as data:
        engine = data / "engine"
        summary = run.read_json(engine / "summary.json")
        needed = False
        for frame in engine_results(engine, summary):
            cycles = frame["aggregate_cycles"]
            idle = {v["venue"] for v in cycles["venues"] if v["open_positions"] == 0}
            if any(
                b["venue"] in idle and F(b["base_cost_total"]) > 0
                for b in frame["balances"]["venues"]
            ):
                needed = True
    if needed:
        # Reconcile the original fill tape, without simulating orders or editing results.
        print("Checking closing inventory", folder.name, flush=True)
        for row, proof in zip(rows, verify(folder), strict=True):
            require(
                all(
                    row[k] == proof[k]
                    for k in ("config_id", "series_sha256", "spent", "rp", "market_rules")
                ),
                "residue audit differs from funded result",
            )
            row["ending_residues"] = proof["ending_residues"]
    return [row.get("ending_residues", {}) for row in rows]


def read(root: Path) -> tuple[Path, str, Row, Row, dict[str, Row]]:
    study_hash = run.sha256(root / "study.json")
    study = run.read_json(root / "study.json")
    source = root / "results.json"
    digest = run.sha256(source)
    pilot = study["schema"] in (run_market_rules.SCHEMA, NET_GLOBAL, LAST_KNOWN, TP_LEVELS)
    equity = study["schema"] in equity_gallery.SCHEMAS
    funded = study["schema"] == funding_audit.SCHEMA or equity
    measured = funded and study.get("measure_venue_funding_v1") is True
    project = equity or (funded and "asset_identity_v1" in study)
    results = json.loads(verified(source, digest).read_bytes())
    from scripts import run_venue_funding

    if equity:
        title = "Equity · " + root.name.removeprefix("equity-tp-").replace("top", "топ-")
        if study.get("adaptive", {}).get("stage") == "xt":
            title += " · XT +443 · допущение по правилам от 25.12.2026"
        if study.get("adaptive", {}).get("stage") == "paired":
            title = "P12 · шаг сетки, проколы и TP"
        if study.get("adaptive", {}).get("stage") == "abn":
            title = "P12 · ABN и проколы"
        if study.get("adaptive", {}).get("stage") == "defense":
            title = "P12 · защита от проколов · топ-220 и половина пар каждой биржи"
        if study.get("adaptive", {}).get("stage") == "rank":
            title = "P12 · финансирование по рейтингу · шаг 3–50% и верхние проколы"
        if study.get("adaptive", {}).get("stage") == "buy_only":
            from scripts import mr_buy_only

            title = mr_buy_only.title(study["adaptive"])
        if study.get("adaptive", {}).get("stage") == "density":
            from scripts.mr_listing_study import (
                DENSITY_WAVE,
                FAST_WAVE,
                FLOOR_WAVE,
                PATH_WAVE,
                SPLIT_WAVES,
                TOP_WAVE,
            )

            increment = SPLIT_WAVES.get(study["adaptive"].get("wave"))
            title = {
                "grid-mr-listing-study-v1": (
                    "P12 · T12 · плотность BUY по листингам в топе · BUY 4–50% · SELL 3–9%"
                    if study["adaptive"].get("wave") == DENSITY_WAVE
                    else "P12 · T07–T11 · минимум BUY 4% и контроль 3% · сетка SELL 3–9%"
                    if study["adaptive"].get("wave") == FLOOR_WAVE
                    else "P12 · T03–T06 · сужение BUY по листингам в топе · сетка SELL 3–9%"
                    if study["adaptive"].get("wave") == FAST_WAVE
                    else "P12 · BUY 3–50% по листингам внутри топа · сетка SELL 3–9%"
                    if study["adaptive"].get("wave") == TOP_WAVE
                    else "P12 · BUY по числу листингов EQB · сетка SELL 3–9%"
                    if study["adaptive"].get("wave") == PATH_WAVE
                    else f"P12 · BUY {max(3, increment)}–50% · сетка SELL 3–9% · все листинги EQB"
                    if increment
                    else "P12 · динамический BUY 5–30% и 10–50% · SELL 8%"
                    if study["adaptive"].get("wave") == 4
                    else "P12 · листинги, рейтинг и шаг BUY · SELL 8% · "
                    f"серия {study['adaptive'].get('wave')}"
                ),
                "grid-mr-listings-v1": "P12 · все листинги EQB · BUY 9–3% · SELL 6% и 8%",
                "grid-mr-shadow-v1": (
                    "P12 · BUY 9–3% по листингам · тени за 60 дней и DD30 · SELL 6% и 8%"
                ),
                "grid-mr-density-v1": (
                    "P12 · частые проколы за сутки · шаг BUY 15% и 20% и контроли"
                ),
            }[study["adaptive"]["schema"]]
        if study.get("adaptive", {}).get("stage") == "eqb":
            title = "P12 · листинги USDT и EQB · штраф рейтинга и шаг сетки"
        if study.get("adaptive", {}).get("stage") == "defense_stress":
            title = "P12 · чувствительность финалистов к теням BUY и SELL"
        if study.get("adaptive", {}).get("stage") == "protection":
            title = "P12 · защита от проколов · топ-160, подтверждение и окна истории"
        if study.get("adaptive", {}).get("stage") == "protection_buy":
            title = "P12 · проверка BUY только на Open и Close"
        if study.get("adaptive", {}).get("stage") == "protection_final":
            title = "P12 · проверка SELL и обеих сторон только на Open и Close"
        if study.get("adaptive", {}).get("stage") == "broader":
            title = "P12 · широкий шаг BUY по числу пар"
        if study.get("adaptive", {}).get("stage") == "reentry":
            title = "P12 · повторный вход после биржевого и глобального TP"
            if study["adaptive"].get("usdt_listings_v1"):
                title += " · листинги только к USDT"
        if study.get("adaptive", {}).get("stage") == "age":
            ages = equity_gallery.listing_windows(study["adaptive"])
            horizon = " и ".join(map(str, ages))
            prefix = "equity-mr-age-90-" if ages == (90,) else "equity-mr-age-"
            title = f"P12 · листинги USDT за {horizon} суток · " + root.name.removeprefix(prefix)
        if study.get("adaptive", {}).get("stage") == "rank90":
            title = (
                "P12 · рейтинг за 90 суток · листинги USDT за 30 суток · "
                + root.name.removeprefix("equity-mr-rank90-")
            )
        if study.get("adaptive", {}).get("stage") == "windows":
            from scripts.mr_windows import STEPS

            steps = STEPS[study["adaptive"]["spacing"]]
            title += (
                f" · Шаг BUY {min(steps)}–{max(steps)}% по числу пар"
                " · окна проколов и волатильности"
            )
        results = equity_gallery.packet_rows(root, study, results)
        packets: dict[str, dict[str, str]] = {r["packet"]: {} for r in results}
    elif funded:
        title = "Распределение капитала · 7 бирж · " + root.name.removeprefix("venue-funding-")
        if measured:
            title = "Потребность без лимита баланса · 7 бирж · " + root.name.removeprefix(
                "venue-funding-"
            )
        if study.get("tp_freshness_v1") == run_venue_funding.TP_POLICY:
            title += " · Последняя цена без прибыли от непродаваемых остатков"
        if project:
            identity = study["asset_identity_v1"]
            require(
                isinstance(identity, dict) and bool(identity.get("registry_sha256")),
                "missing project registry",
            )
            title = "По проекту · " + title
        packets = run_venue_funding.publication_packets(root)
    elif study["schema"] in (LAST_KNOWN, TP_LEVELS):
        if study["schema"] == TP_LEVELS:
            title = "P12 и Q10 · Глобальный TP 3–5% · " + root.name.removeprefix(
                "p12-q10-tp-levels-"
            )
        else:
            title = "P12 и Q10 · Последняя цена для TP · " + root.name.removeprefix(
                "p12-q10-last-quote-"
            )
        packets = _last_known_packets(root, study)
    elif study["schema"] == NET_GLOBAL:
        title = "P12 · проверка глобального TP · " + root.name.removeprefix("p12-net-global-")
        packets = _net_global_packets(root, study)
    elif pilot:
        title = "Правила заявок · 7 бирж · " + root.name.removeprefix("rules-")
        packets = run_market_rules.publication_packets(root)
    else:
        title = "Делистинги · 7 бирж · " + root.name.removeprefix("delist-")
        packets = publication_packets(root, study_hash)
    rows: dict[str, list[Row]] = defaultdict(list)
    cases = {}
    for r in results:
        if study["schema"] in (LAST_KNOWN, TP_LEVELS):
            strategy, _, tp = (
                r["config_id"].removeprefix("full-").removesuffix("-last").partition("-g")
            )
            label = "Последняя цена" if r["config_id"].endswith("-last") else "Контроль"
            r.update(
                label=f"{strategy} · {label} · Глобальный TP {tp or '2'}%",
                period=r["packet"].removesuffix("-B1"),
            )
        n, order = r["period"].split("-")
        if measured:
            variant = r["funding_policy"]
            capital = F(r["required_capital"])
            require(
                project
                and variant == run_venue_funding.MEASURE_POLICY
                and r["mode"] == "block_all"
                and r["policy"] == "B1"
                and capital > 0
                and sum(map(F, r["required_by_venue"].values())) == capital
                and float(100 * F(r["rp"]) / int(n) / capital) == r["monthly_rp_on_required_pct"],
                "invalid measured result",
            )
            r["project_grouping"] = True
        elif funded:
            variant = r["funding_policy"]
            capital = F(r["initial_capital"])
            require(
                bool(variant)
                and r["mode"] == "block_all"
                and r["policy"] == "B1"
                and capital > 0
                and sum(map(F, r["funding"].values())) == capital
                and float(100 * F(r["rp"]) / int(n) / capital) == r["monthly_rp_on_capital_pct"],
                "invalid funded result",
            )
            if "previous_funding" in r:
                previous = r["previous_funding"]
                require(
                    project
                    and variant == "По спросу"
                    and previous.keys() == r["funding"].keys()
                    and all(F(x) > 0 for x in previous.values())
                    and sum(map(F, previous.values())) == capital
                    and any(F(x) != F(r["funding"][v]) for v, x in previous.items()),
                    "invalid previous funding",
                )
            if project:
                r["project_grouping"] = True
        else:
            variant = RULE_LABELS[r["policy"]] if pilot else LABELS[r["mode"]]
        scenario = f"{r['label']} · {variant}/{n}m/{order}"
        key = uid(title, scenario, r["config_id"])
        peak = F(r["spent_peak"])
        rate = 100 * F(r["rp"]) / int(n) / peak
        require(key not in cases and float(rate) == r["monthly_rp_pct"], "invalid daily ranking")
        case = dict(
            r,
            uid=key,
            scenario=scenario,
            order=order,
            id=r["config_id"],
            peak=peak,
            hold=r["holding_days"],
            rate=rate,
            dd=100 * F(r["max_drawdown"]) / peak,
        )
        cases[key] = case
        rows[r["packet"]].append(case)
    require(rows.keys() == packets.keys(), "changed daily inventory")
    if funded and study.get("tp_freshness_v1") == run_venue_funding.TP_POLICY:
        legacy = [k for k, batch in rows.items() if any("ending_residues" not in r for r in batch)]
        if legacy:
            with ProcessPoolExecutor(max_workers=4) as pool:
                jobs = {
                    pool.submit(_recover_residues, root / "runs" / k, rows[k]): k for k in legacy
                }
                for job in as_completed(jobs):
                    for row, residues in zip(rows[jobs[job]], job.result(), strict=True):
                        row["ending_residues"] = residues
    receipts = {p: run.sha256(root / "runs" / p / "verified.json") for p in packets}
    return (
        source,
        digest,
        dict(
            receipts=receipts,
            rows=rows,
            minute_balances_v1=study["schema"] == equity_gallery.MR
            and study.get("minute_balances_v1") is True,
            experiment="experiment_sha256" in study,
            last_known_study=study["schema"] in (LAST_KNOWN, TP_LEVELS),
            funding_freshness=run_venue_funding.TP_POLICY
            if equity
            else study.get("tp_freshness_v1", "portfolio")
            if funded
            else "portfolio",
        ),
        dict(study, gallery_title=title),
        cases,
    )


def open_data(folder: Path, rows: list[Row], receipt_sha: str) -> tuple[Row, Row, list[Row]]:
    from scripts.mr_xt import source_count

    receipt = run.read_json(verified(folder / "verified.json", receipt_sha))
    plan = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
    engine = folder / "engine"
    s = run.read_json(verified(engine / "summary.json", receipt["summary_sha256"]))
    window = "annual" if rows[0]["months"] == 12 else "continuous"
    daily = s["daily_balance_series_v1"]
    require(
        s["plan_sha256"] == _scientific_hash(plan)
        and s["source_count"] == source_count(plan)
        and len(set(s["venue_order"])) == 7
        and s["processed_records"] == rows[0].get("mr_archive_records", EXPECTED[window])
        and (plan["start_ms"], plan["end_ms"]) == WINDOWS[window]
        and daily["tp_starts"]
        and daily["sha256"] == rows[0]["series_sha256"]
        and s["delistings_v1"]["mode"] == rows[0]["mode"]
        and s["intraminute_order_v1"] == rows[0]["order"].upper(),
        "wrong delisting series",
    )
    frames = list(engine_results(engine, s))
    for cfg, frame, case in zip(plan["configurations"], frames, rows, strict=True):
        require(
            cfg["id"] == frame["id"] == case["id"]
            and cfg.get("equity_tp_v1", False) is frame.get("equity_tp_v1", False)
            and cfg.get("global_exit_net_check_v1") == frame.get("global_exit_net_check_v1")
            and cfg.get("tp_freshness_v1", "portfolio") == frame.get("tp_freshness_v1", "portfolio")
            and F(frame["total"]["peak_spent"]) == case["peak"]
            and F(frame["total"]["max_drawdown"]) == F(case["max_drawdown"]),
            "wrong delisting frame",
        )
        if "required_by_venue" in case and "funding" not in case:
            require(
                bool(plan.get("asset_identity_v1"))
                and case.get("project_grouping") is True
                and cfg.get("measure_venue_funding_v1") is True
                and frame.get("measure_venue_funding_v1") is True
                and "venue_funding_v1" not in cfg
                and "venue_funding_v1" not in frame
                and {b["venue"]: b["capital"] for b in frame["balances"]["venues"]}
                == case["required_by_venue"]
                and F(frame["balances"]["total"]["capital"]) == F(case["required_capital"]),
                "wrong measured demand",
            )
            frame["audited_ending_residues"] = case["ending_residues"]
        elif "funding" in case:
            require(
                bool(plan.get("asset_identity_v1")) == case.get("project_grouping", False)
                and cfg["venue_funding_v1"] == case["funding"]
                and F(frame["balances"]["total"]["capital"]) == F(case["initial_capital"]),
                "wrong funded frame",
            )
            frame["audited_ending_residues"] = case.get("ending_residues", {})
    return plan, s, frames


def _build(
    root: Path,
    work: Path,
    name: str,
    digest: str,
    rows: list[Row],
    receipt: str,
    scratch: Path | None = None,
    asset_threads: int = 0,
) -> Path:
    out = work / name
    ident = dict(study=digest, packet=name, receipt=receipt, tp_starts=True)
    if tokens := results_daily.editions(out):
        pack = out / tokens[0]
        doc = run.read_json(verified(pack / "manifest.json", pack.name))
        require(doc["identity"] == ident and doc["parents"] == [digest], "wrong daily packet")
        for file, sha in doc["files"].items():
            verified(pack / file, sha)
        return pack
    events = None
    with packet_files(root / "runs" / name, scratch=scratch) as data:
        plan, summary, frames = open_data(data, rows, receipt)
        tape = verified(data / "engine/series.bin", summary["daily_balance_series_v1"]["sha256"])
        if asset_threads and not (root / "asset-minutes" / name).exists():
            from scripts import asset_minutes

            events = asset_minutes.MarketEvents(plan, summary["daily_balance_series_v1"]["sha256"])
        links = {
            frame["id"]: dict(
                source=digest,
                trade_hash=frame["trade_hash"],
                uid=row["uid"],
                scenario=row["scenario"],
            )
            for frame, row in zip(frames, rows, strict=True)
        }
        result = research_daily.publish(
            out, ident, frames, tape, links, lambda: None, observe=events.add if events else None
        )
    if events is not None:
        asset_minutes._prepare(root, name, threads=asset_threads, events=events)
    return result


def _daily_workers(root: Path, meta: Row) -> int:
    if not any("mr_archive_records" in batch[0] for batch in meta["rows"].values()):
        return 10
    # MR packets contain complete execution tapes. Budget their expanded
    # size, plus space for the copied plans and daily charts. _extract also
    # checks the live free space immediately before materializing each tape.
    largest = 0
    for name in meta["receipts"]:
        archive = root / "runs" / name / "packed"
        if archive.exists():
            files = run.read_json(archive / "manifest.json")["files"]
            largest = max(largest, sum(files[key]["bytes"] for key in FINANCIAL))
    room = shutil.disk_usage(root).free - RESERVE
    return max(1, min(10, len(meta["receipts"]), room // (largest + 64 * 2**20)))


def _minute_jobs(
    root: Path, work: Path, names: list[str], scratch: Path, *, collect_assets: bool = False
) -> tuple[int, list[str]]:
    """Budget the largest simultaneous restores plus the daily writers, not the whole archive."""
    sizes = {}
    market_bytes = 0
    for name in names:
        if results_daily.editions(work / name):
            sizes[name] = 0  # _build will still verify the cached pack.
            continue
        files = run.read_json(root / "runs" / name / "packed/manifest.json")["files"]
        sizes[name] = sum(files[k]["bytes"] for k in FINANCIAL) + 32 * 2**20
        if collect_assets and not (root / "asset-minutes" / name).exists():
            market_bytes += files["series.bin"]["packed_bytes"]
    order = sorted(names, key=sizes.__getitem__, reverse=True)
    cpus = min(32, len(os.sched_getaffinity(0)))
    workers = min(cpus, len(names))
    charts = sum(bool(n) for n in sizes.values()) * 64 * 2**20 + market_bytes
    if not charts:
        return workers, order
    require(shutil.disk_usage(root).free >= RESERVE + charts, "insufficient daily output space")
    room = shutil.disk_usage(scratch).free - RESERVE
    ram = available_ram() - RESERVE
    if market_bytes:
        # As in standalone asset repair, give at most four journals a share
        # of the native encoder pool. Budget collected fills in addition to tmpfs.
        workers = min(4, workers)
        ram -= cpus * 128 * 2**20
    if root.stat().st_dev == scratch.stat().st_dev:
        room -= charts
        ram -= charts
    while workers:
        restore = sum(sizes[name] for name in order[:workers])
        memory = restore * (2 if market_bytes else 1) + workers * 512 * 2**20
        if restore <= room and memory <= ram:
            return workers, order
        workers -= 1
    raise ValueError("insufficient memory for a daily packet")


def build_days(root: Path, work: Path, digest: str, meta: Row) -> dict[str, Path]:
    packs = {}
    names = list(meta["receipts"])
    collect = bool(meta.get("collect_assets"))
    use_ram = collect or meta.get("minute_balances_v1") or meta.get("experiment")
    scratch = Path("/dev/shm") if use_ram else None
    threads = 0
    if scratch:
        workers, names = _minute_jobs(root, work, names, scratch, collect_assets=collect)
        if collect:
            threads = min(32, len(os.sched_getaffinity(0))) // workers
    else:
        workers = _daily_workers(root, meta)
    with ProcessPoolExecutor(
        max_workers=workers, mp_context=multiprocessing.get_context("spawn") if scratch else None
    ) as pool:
        tasks = {
            pool.submit(
                _build,
                root,
                work,
                k,
                digest,
                meta["rows"][k],
                meta["receipts"][k],
                scratch,
                threads,
            ): k
            for k in names
        }
        for job in as_completed(tasks):
            name = tasks[job]
            packs[name] = job.result()
            print(f"Daily {len(packs)}/{len(tasks)} {name}", flush=True)
    return packs


def append(
    root: Path, work: Path, writer: Writer, title: str, digest: str, meta: Row
) -> list[Path]:
    from scripts import build_results_gallery as gallery
    from scripts.leader_execution_audit import check_execution_settings
    from scripts.publish_stability_gallery import _activity
    from scripts.stability_metrics import _cover
    from scripts.tp_adaptive_panel import VENUES

    packs = build_days(root, work, digest, meta)
    from scripts.mr_xt import coverage

    observed = {n: _cover(n)["observed_day_masks"] for n in (12, 24)}
    scratch = Path("/dev/shm") if meta.get("minute_balances_v1") or meta.get("experiment") else None
    for index, (name, rows) in enumerate(meta["rows"].items(), 1):
        with packet_files(root / "runs" / name, series=False, scratch=scratch) as data:
            plan, summary, frames = open_data(data, rows, meta["receipts"][name])
        venues = summary["venue_order"]
        observed_days = coverage(observed[rows[0]["months"]], summary["source_count"], root)
        require(tuple(venues) == VENUES, "wrong venue order")
        with closing(DetailCatalog(packs[name])) as cat:
            for row, cfg, frame in zip(rows, plan["configurations"], frames, strict=True):
                last_known = meta["last_known_study"] and row["id"].endswith("-last")
                check_execution_settings(
                    cfg,
                    frame,
                    plan,
                    freshness="last_known" if last_known else meta["funding_freshness"],
                )
                key = row["uid"]
                (binding,) = cat.rows("binding", key)
                (signals,) = cat.rows("tp", key)
                signals.pop("starts_utc")
                require(
                    binding["source"] == digest
                    and binding["scenario"] == row["scenario"]
                    and binding["trade_hash"] == frame["trade_hash"]
                    and row.get("trade_hash", frame["trade_hash"]) == frame["trade_hash"]
                    and sum(signals["global_tp"]) == row["global_tp_signals"]
                    and sum(map(sum, signals["venues"].values())) == row["venue_tp_signals"],
                    "daily chart binding or signals differ from audit",
                )
                masks = frame["aggregate_cycles"]["monthly_trade_days_v1"]
                activity = {}
                for i, v in enumerate(venues):
                    counts = row["venues"][v]
                    activity[v] = dict(
                        buy=counts["buy_count"],
                        sell=counts["sell_count"],
                        active=counts["active_months"],
                        available=counts["available_months"],
                        days=sum(d[i].bit_count() for d in observed_days),
                        sell_days=sum(m[i][1].bit_count() for _, m in masks),
                    )
                row.update(trade_hash=frame["trade_hash"], venues=activity)
                params = dict(cfg, **{k: plan[k] for k in gallery.RULE_FLAGS if k in plan})
                if "mr_v1" in cfg:
                    params = full_fill_config(params, frame)
                    require(row["mr_v1"] == params["mr_v1"], "wrong MR execution policy")
                params.update(
                    selection_review_minutes=frame.get(
                        "selection_review_minutes", plan["selection_review_minutes"]
                    ),
                    selection_bar_minutes=summary["selection_bar_minutes"],
                    bingx_limit_notional_v1=True,
                    delisting_mode=row["mode"],
                )
                if "listing_days_v1" in row:
                    params["listing_days_v1"] = row["listing_days_v1"]
                if plan.get("delisting_exit_v1"):
                    require(frame.get("delisting_exit_v1") is True, "missing delisting exit policy")
                    params["delisting_exit_v1"] = True
                if plan.get("all_quote_listings_v1"):
                    params["all_quote_listings_v1"] = True
                if "wicks" in row:
                    params["mr_wicks_v1"] = row["wicks"]
                    if summary["source_count"] > 5212:
                        params["xt_assumed_v1"] = True
                if cfg.get("mr_v1", {}).get("lift_open_grid"):
                    require(
                        row["grid_uplifts_v1"] == frame["grid_uplifts_v1"],
                        "inconsistent MR lift counts",
                    )
                    params["grid_uplifts_v1"] = row["grid_uplifts_v1"]
                if "market_rules_v1" in plan:
                    params["market_rules_policy"] = row["policy"]
                    params["market_rules_sha256"] = plan["market_rules_v1"]["sha256"]
                if cfg.get("measure_venue_funding_v1"):
                    params.update(
                        project_grouping=True,
                        required_by_venue=row["required_by_venue"],
                        required_capital=row["required_capital"],
                    )
                if "funding" in row:
                    if "tp_basis" in row:
                        params["eligible_pairs"] = summary["trading_universe_v1"]["eligible_count"]
                        params["tp_basis"] = row["tp_basis"]
                    params["funding_policy"] = row["funding_policy"]
                    params["funding_months"] = row["months"]
                    params["initial_capital"] = row["initial_capital"]
                    params["monthly_rp_on_capital_pct"] = row["monthly_rp_on_capital_pct"]
                    if row.get("project_grouping"):
                        params["project_grouping"] = True
                    if "previous_funding" in row:
                        params["previous_funding"] = row["previous_funding"]
                gallery.import_native(
                    writer,
                    title,
                    row["scenario"],
                    frame,
                    params,
                    venues,
                    signals,
                    _activity(frame, row, venues),
                )
        print(f"Cards {index}/{len(packs)} {name}", flush=True)
    return [packs[k] for k in meta["receipts"]]


def check_bindings(packs: list[Path], digest: str, meta: Row) -> None:
    """Bind the installed chart packs to every audited case, including on an idempotent retry."""

    remaining = set(meta["receipts"])
    for pack in packs:
        doc = run.read_json(verified(pack / "manifest.json", pack.name))
        if doc["parents"] != [digest]:
            continue
        name = doc["identity"]["packet"]
        # An independent rerun can have byte-identical results and its own packet receipts.
        if meta["receipts"].get(name) != doc["identity"].get("receipt"):
            continue
        for file, sha in doc["files"].items():
            verified(pack / file, sha)
        with closing(DetailCatalog(pack)) as cat:
            require(
                cat.metadata("complete") and cat.metadata("identity") == doc["identity"],
                "incomplete chart pack",
            )
            rows = meta["rows"][name]
            if not next(cat.rows("binding", rows[0]["uid"]), None):
                continue
            require(name in remaining, "duplicate daily packet")
            remaining.remove(name)
            require(doc["records"] == sum(r["scope_days"] for r in rows), "missing days")
            for r in rows:
                (link,) = cat.rows("binding", r["uid"])
                require(
                    link["source"] == digest
                    and link["scenario"] == r["scenario"]
                    and len(link["scopes"]) == 8
                    and F(link["scopes"]["total"]["rp"]) == F(r["rp"])
                    and F(link["scopes"]["total"]["spent_max"]) == r["peak"]
                    and link["trade_hash"] == r.get("trade_hash", link["trade_hash"]),
                    "daily chart does not match audited portfolio",
                )
                r["trade_hash"] = link["trade_hash"]
                if "funding" in r or "required_by_venue" in r:
                    expected = (
                        dict(r["funding"], total=r["initial_capital"])
                        if "funding" in r
                        else dict(r["required_by_venue"], total=r["required_capital"])
                    )
                    require(
                        {v: F(scope["capital"]) for v, scope in link["scopes"].items()}
                        == {v: F(q) for v, q in expected.items()},
                        "daily chart differs from funded balances",
                    )
    require(not remaining, "missing daily packets")
