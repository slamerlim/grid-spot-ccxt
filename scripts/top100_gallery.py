"""Append a complete top-100 history study to the local gallery and daily catalog."""

from __future__ import annotations

import fcntl
import re
import tempfile
from collections import defaultdict
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

from scripts import build_results_gallery as gallery
from scripts import research_daily, results_daily
from scripts import research_sweep as run
from scripts.delist_gallery import check_bindings
from scripts.delist_storage import packet_files
from scripts.publish_stability_gallery import _activate
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified, window_months
from scripts.results_gallery import DEFAULT, Gallery, Writer, uid
from scripts.results_viewer_jobs import DetailCatalog, _raw_frames
from scripts.top100_inputs import CACHES, WINDOWS, Row
from scripts.top100_verification import verify


class _HistoryWriter(Writer):
    """The fingerprint counts all inputs. Only the eligible spot pairs can trade."""

    def add(
        self,
        study: str,
        scenario: str,
        cid: str,
        period: str,
        order: str,
        pairs: int | None,
        card: Row,
        signals: Row | None = None,
        rp: float | None = None,
        pnl: float | None = None,
    ) -> None:
        require(pairs == 5212, "wrong top-100 source count")
        if period == gallery.period_name(*WINDOWS["full"]):
            # Match the card's inclusive calendar-month denominator. The last
            # month is labelled partial in both order scenarios.
            stats = card["scopes"]["total"]["stats"]
            monthly = F(stats["rp"]) / window_months(*WINDOWS["full"])
            stats["monthly_rp_usdt"] = str(monthly)
            if peak := F(stats["spent_max"]):
                rate = 100 * monthly / peak
                stats["monthly_rp_pct"] = str(rate)
                rp = float(rate)
        super().add(study, scenario, cid, period, order, 4744, card, signals, rp, pnl)


def _read(root: Path) -> Row:
    status = run.read_json(root / "status.json")
    require(status["status"] == "COMPLETE", "unfinished top-100 study")
    digest = status["results_sha256"]
    results = run.read_json(verified(root / "results.json", digest))
    study = run.read_json(verified(root / "study.json", results["study_sha256"]))
    orders = ["OHLC", "OLHC"]
    entries = {v["configuration"]["id"]: v for v in study["strategies"].values()}
    roster = {(cid, p, o) for cid in entries for p in WINDOWS for o in orders}
    require(
        results["schema"] == "grid-top100-results-v1"
        and study["schema"] == "grid-top100-history-v1"
        and study["windows"] == {p: list(w) for p, w in WINDOWS.items()}
        and study["orders"] == orders
        and study["input_count"] == 5212
        and sum(study["eligible_by_venue"].values()) == 4744
        and len(entries) == len(study["strategies"]) > 0
        and len(roster) == len(results["rows"]) == study["scenarios"] == status["completed"],
        "invalid top-100 history matrix",
    )
    title = "Топ-100 · По проекту · " + root.name.removeprefix("top100-history-")
    rows: dict[str, list[Row]] = defaultdict(list)
    for row in results["rows"]:
        cid, period, order = row["config_id"], row["period"], row["order"]
        require((cid, period, order) in roster, "duplicate or unknown top-100 result")
        roster.remove((cid, period, order))
        entry = entries[cid]
        cache, name = entry["cache"], row["packet"]
        require(
            cache in CACHES
            and re.fullmatch(f"{period}-{order.lower()}-{cache}-[a-z0-9-]+", name) is not None
            and (row["start_ms"], row["end_ms"]) == WINDOWS[period]
            and row["months"] == window_months(*WINDOWS[period])
            and row["complete_months"] == row["months"] - int(period == "full"),
            "wrong packet or top-100 window",
        )
        label = "Топ-100"
        if period == "full":
            label += " · декабрь неполный (до 16.12.2026 14:44 UTC)"
        aliases = [a for a in entry["aliases"] if a != cid]
        if aliases:
            label += " · также " + ", ".join(aliases)
        scenario = f"{label}/{period}/{order.lower()}"
        rows[name].append(
            dict(row, uid=uid(title, scenario, cid), scenario=scenario, peak=F(row["peak_spent"]))
        )
    require(not roster and rows.keys() == results["packets"].keys(), "incomplete top-100 study")
    return dict(
        title=title,
        digest=digest,
        study=study,
        entries=entries,
        rows=rows,
        receipts=results["packets"],
        study_sha256=results["study_sha256"],
    )


def _check_residues(frames: list[Row], series: Path) -> None:
    """A venue with no orderable position can still own conversion or step dust."""
    affected: dict[str, set[str]] = {}
    for frame in frames:
        empty = {v["venue"] for v in frame["aggregate_cycles"]["venues"] if not v["open_positions"]}
        idle = {
            v["venue"]
            for v in frame["balances"]["venues"]
            if v["venue"] in empty and F(v["base_cost_total"]) > 0
        }
        if idle:
            affected[frame["id"]] = idle
    if not affected:
        return

    # The fills give signed cost releases and the actual placement tick.
    # Unit changes affect quantity, never cost. No second pass for ordinary packets.
    balances: dict[str, dict[str, tuple[F, F, F]]] = defaultdict(dict)
    for phase in _raw_frames(series):
        if phase["kind"] != "portfolio_phase_v1" or phase["config_id"] not in affected:
            continue
        cid = phase["config_id"]
        for (pair, buy, _, movement), audit in zip(phase["fills"], phase["audit"], strict=True):
            if pair.partition(":")[0] not in affected[cid]:
                continue
            qty, cost, _ = balances[cid].get(pair, (F(), F(), F()))
            tick = F(audit[2])
            qty += tick * int(audit[3]) * (1 if buy else -1)
            cost += F(movement)
            require(cost >= 0, "negative remaining cost")
            balances[cid][pair] = qty, cost, F() if buy else tick

    for frame in frames:
        if frame["id"] not in affected:
            continue
        residues = {}
        for pair, (qty, cost, sell_tick) in balances[frame["id"]].items():
            conversion = frame.get("token_units_v1", {}).get(pair)
            if conversion:
                for event in conversion["adjustments"]:
                    qty += F(event["after"]) - F(event["before"])
                require(
                    (qty, cost) == (F(conversion["residue"]), F(conversion["residue_spent"])),
                    "unverified conversion remainder",
                )
            else:
                require(0 <= qty < sell_tick, "unverified SELL step remainder")
            require((qty > 0) == (cost > 0), "inconsistent residual quantity and cost")
            if cost:
                residues[pair] = dict(quantity=str(qty), spent=str(cost))
        # financial_rows checks exact venue totals, valuation and zero SELL reservations.
        frame["audited_ending_residues"] = residues


def _packet(root: Path, work: Path, writer: Writer, name: str, meta: Row) -> Path:
    folder = root / "runs" / name
    receipt = meta["receipts"][name]
    result = run.read_json(verified(folder / "verified.json", receipt))
    plan = run.read_json(verified(folder / "plan.json", result["plan_sha256"]))
    rows, study = meta["rows"][name], meta["study"]
    period = rows[0]["period"]
    summary = result["summary"]
    with packet_files(folder) as packet:
        _, checked = verify(
            folder,
            plan,
            result,
            study["binary_sha256"],
            study["expected_records"][period],
            materialized=packet,
        )
        for row, actual, cfg in zip(rows, checked, plan["configurations"], strict=True):
            entry = meta["entries"][row["config_id"]]
            require(
                cfg == entry["configuration"]
                and plan["selection_review_minutes"] == entry["review"]
                and bool(plan.get("observed_bars_v1")) == (entry["cache"] != "complete")
                and all(row[k] == v for k, v in actual.items()),
                f"changed top-100 result in {name}",
            )
        frames = list(engine_results(packet / "engine", summary))
        _check_residues(frames, packet / "engine/series.bin")
        links = {
            row["config_id"]: dict(
                source=meta["digest"],
                trade_hash=row["trade_hash"],
                uid=row["uid"],
                scenario=row["scenario"],
            )
            for row in rows
        }
        identity = dict(study=meta["digest"], packet=name, receipt=receipt, tp_starts=True)
        pack = research_daily.publish(
            work / name, identity, frames, packet / "engine/series.bin", links, lambda: None
        )
    with closing(DetailCatalog(pack)) as cat:
        for row, frame, cfg in zip(rows, frames, plan["configurations"], strict=True):
            (signals,) = cat.rows("tp", row["uid"])
            signals.pop("starts_utc")
            params = dict(cfg, **{k: plan[k] for k in gallery.RULE_FLAGS if k in plan})
            params.update(
                selection_review_minutes=frame.get(
                    "selection_review_minutes", plan["selection_review_minutes"]
                ),
                selection_bar_minutes=summary["selection_bar_minutes"],
                bingx_limit_notional_v1=True,
                delisting_mode=plan["delistings_v1"]["mode"],
                market_rules_policy=plan["market_rules_v1"]["policy"],
                market_rules_sha256=plan["market_rules_v1"]["sha256"],
                project_grouping=True,
                required_by_venue=row["required_by_venue"],
                required_capital=row["required_capital"],
                aliases=meta["entries"][row["config_id"]]["aliases"],
            )
            gallery.import_native(
                writer,
                meta["title"],
                row["scenario"],
                frame,
                params,
                summary["venue_order"],
                signals,
            )
    return pack


def _check(current: Gallery, packs: list[Path], meta: Row) -> None:
    check_bindings(packs, meta["digest"], meta)
    cases = {row["uid"]: row for rows in meta["rows"].values() for row in rows}
    with closing(current.connect()) as db:
        records = list(db.execute("select * from cases where study=?", (meta["title"],)))
        require({r["uid"] for r in records} == cases.keys(), "missing top-100 cards")
        for record in records:
            row = cases[record["uid"]]
            card = current.blob(db, record["card"])
            stats = card["scopes"]["total"]["stats"]
            monthly = F(row["realized_pnl"]) / row["months"]
            peak = row["peak"]
            require(
                record["cid"] == row["config_id"]
                and record["period"] == gallery.period_name(*WINDOWS[row["period"]])
                and record["price_order"] == row["order"].lower()
                and record["pairs"] == 4744
                and record["tp"] is not None
                and card["trade_hash"] == row["trade_hash"]
                and F(stats["rp"]) == F(row["realized_pnl"])
                and F(stats["profit_closed"]) == F(row["profit_closed"])
                and F(stats["spent_max"]) == peak
                and F(stats["max_drawdown"]) == F(row["max_drawdown"])
                and F(stats["monthly_rp_usdt"]) == monthly
                and (not peak or F(stats["monthly_rp_pct"]) == 100 * monthly / peak)
                and (not row["buy_count"] or F(stats["holding_days"]) >= 0),
                "card differs from verified top-100 result",
            )


def publish(root: Path, *, commit: bool = False, pointer: Path = DEFAULT) -> str:
    """Dry-run by default. Only select the new edition after checking all daily packs."""
    root = root.resolve()
    meta = _read(root)
    source, title = root / "results.json", meta["title"]
    dest = pointer.parent
    with (dest / ".extend.lock").open("a") as lock, tempfile.TemporaryDirectory(dir=dest) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = Gallery(pointer)
        with closing(original.connect()) as db:
            prior = db.execute("select doc,sha from sources where study=?", (title,)).fetchone()
            if prior:
                require(
                    prior["doc"] == str(source) and prior["sha"] == meta["digest"], "changed study"
                )
                daily = dest.parent / "daily"
                _check(original, [daily / p for p in results_daily.editions(daily)], meta)
                return original.directory.name

        work = Path(tmp)
        stage = work / "stage"
        stage.mkdir()
        gallery.stage_extension(original, stage)
        packs = []
        with closing(_HistoryWriter(stage, append=True)) as writer:
            writer.source(title, verified(source, meta["digest"]))
            for name in meta["rows"]:
                packs.append(_packet(root, work, writer, name, meta))
                print(f"Top-100 charts {len(packs)}/{len(meta['rows'])} {name}", flush=True)
        edition = gallery.finish(stage, None, work)
        new = Gallery(work / "current.json")
        require(
            new.manifest["rows"] == original.manifest["rows"] + meta["study"]["scenarios"],
            "wrong top-100 case count",
        )
        _check(new, packs, meta)
        verified(source, meta["digest"])
        verified(root / "study.json", meta["study_sha256"])
        if commit:
            _activate(pointer, original.directory.name, edition, packs)
        return edition.name
