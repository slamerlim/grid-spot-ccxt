"""Compare signal-time net Equity against peak spent, with matched venue wallets."""

from __future__ import annotations

import fcntl
import sys
from collections.abc import Iterable, Iterator
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts import run_venue_funding as funding
from scripts import venue_funding_inputs as inputs
from scripts.realized_metrics import equity_result, realized_amounts
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _digest, _window_records
from scripts.results_accounting import METRICS, verified
from scripts.results_viewer_jobs import _raw_frames
from scripts.run_delist_study import PERIODS, freeze
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS
from scripts.run_market_rules import PARENT as DELIST
from scripts.run_stability import replay
from scripts.token_units import _features
from scripts.top100_inputs import PARENT
from scripts.top100_verification import _logical_sources
from scripts.venue_funding_inputs import VENUES

Row = dict[str, Any]
ROOT = Path("/opt/grid-runs")
LABELS = ("P12", "Q10")
REALIZED = METRICS.index("rp")  # Signed ledger field in the historical binary format.
LEDGER_SHA = "9badc94ef4e5821793383b517b242b01d6aaa6ca5d02a7f839c4a37736977b24"


def controls(batch: Row) -> Row:
    source = dict(zip(batch["labels"], batch["configurations"], strict=True))
    return dict(batch, labels=list(LABELS), configurations=[source[k] for k in LABELS])


def variants(batch: Row, wallets: Row) -> tuple[Row, Row]:
    """Expand only after calibration. Both candle orders use the same exact opening cash."""
    configs, funds = [], {}
    for label, c in zip(batch["labels"], batch["configurations"], strict=True):
        require(
            wallets[label]["config_id"] == c["id"]
            and F(c["global_tp_pct"]) == 2
            and F(c["exchange_tp_pct"]) == 5
            and "equity_tp_v1" not in c,
            "wrong equity control",
        )
        configs.append(c)
        funds[label] = wallets[label]
        for pct in (2, 10):
            suffix = f"-equity-g{pct}"
            cfg = dict(c, id=c["id"] + suffix, equity_tp_v1=True, global_tp_pct=f"{pct}.0")
            configs.append(cfg)
            funds[label + suffix] = dict(wallets[label], config_id=cfg["id"])
    return dict(batch, labels=list(funds), configurations=configs), funds


def check_signal(event: Row, cfg: Row, refs: list[F], *, after_ms: int = -1) -> None:
    """Reconstruct reference changes from the independently timestamped series."""
    i = event["scope_index"]
    require(type(i) is int and 0 <= i < len(refs), "invalid TP scope")
    policy = cfg.get("mr_v1", {})
    delay = policy.get("confirm_minutes", 0)
    mean = bool(i and policy.get("venue_mean"))
    require(
        ("confirmation_start_ms" in event) == bool(delay)
        and ("target_pct" in event) == bool(delay or mean)
        and ("working_grids" in event) == mean
        and ("grid_step_sum_half_pct" in event) == mean,
        "TP signal fields differ from configured policy",
    )
    if policy:
        when = event.get("timestamp_ms")
        start = event.get("confirmation_start_ms", when)
        require(
            type(start) is int
            and type(when) is int
            and start > after_ms
            and start % 60_000 in (0, 1000, 2000, 3000)
            and when % 60_000 in (0, 1000, 2000, 3000)
            and (not policy.get("tp_close_only") or (not delay and when % 60_000 == 3000))
            and (
                when - start >= delay * 60_000
                if delay and policy.get("carry_gaps") is True
                else when - start == delay * 60_000
            ),
            "invalid TP confirmation interval",
        )
    target = F(cfg["exchange_tp_pct" if i else "global_tp_pct"])
    if mean:
        count, steps = event["working_grids"], event["grid_step_sum_half_pct"]
        # The step sum and count are frozen at the first qualifying phase.
        # A later ranking, order withdrawal or fill can change the current mean.
        require(
            type(count) is int and 0 < count <= 10_000 and type(steps) is int and steps > 0,
            "invalid working grid totals",
        )
        target = F(steps, 2 * count)
        if policy.get("listings"):
            require(steps % 10 == 0 and 10 <= target <= 50, "invalid listing step sum")
        elif "wick_days" in policy:
            ceiling = {"narrow": 4, "medium": 8}.get(policy.get("spacing"), 0)
            require(steps % 2 == 0 and 3 <= target <= ceiling, "invalid paired grid mean")
        else:
            require(target == F(cfg["step_pct"]), "incorrect fixed grid mean")
    if delay or mean:
        require(
            isinstance(event["target_pct"], str) and F(event["target_pct"]) == target,
            "incorrect frozen TP target",
        )
    before, now = F(event["equity_before"]), F(event["equity_at_signal"])
    require(
        refs[i] == before > 0 and now * 100 >= before * (100 + target),
        "wrong TP reference or premature signal",
    )
    if not i:
        venues = list(map(F, event["venue_equity_at_signal"]))
        require(
            len(venues) == len(VENUES) and min(venues) >= 0 and sum(venues) == now,
            "global signal differs from venue equity",
        )
        refs[1:] = venues
    refs[i] = now


def audit_series(folder: Path, plan: Row, summary: Row) -> dict[str, Row]:
    result: dict[str, Row] = {}
    for _ in audited_phases(folder, plan, summary, result):
        pass
    return result


def audited_phases(folder: Path, plan: Row, summary: Row, result: dict[str, Row]) -> Iterator[Row]:
    """Also expose checked fills to MR. Equity results are produced only at EOF."""
    with storage.packet_files(folder) as packet:
        engine = packet / "engine"
        yield from checked_events(
            plan,
            summary,
            result,
            _raw_frames(engine / "series.bin"),
            engine_results(engine, summary),
        )


def checked_events(
    plan: Row,
    summary: Row,
    result: dict[str, Row],
    events: Iterable[Row],
    frames: Iterable[Row],
    *,
    all_events: bool = False,
) -> Iterator[Row]:
    """Run the same equity checks on a verified subset or a whole packet."""
    from scripts.mr_xt import source_count

    require(not result, "stale equity audit")
    _logical_sources(plan["sources"], summary, source_count(plan))
    excluded = summary["trading_universe_v1"]["excluded"]
    configs = {c["id"]: c for c in plan["configurations"]}
    refs = {}
    last_reset = {}
    days: dict[str, dict[int, F]] = {key: {} for key in configs}
    for key, cfg in configs.items():
        amounts = [F(cfg["venue_funding_v1"][v]) for v in VENUES]
        refs[key] = [sum(amounts, F()), *amounts]
        last_reset[key] = [plan.get("start_ms", 0) - 1] * len(refs[key])
    for event in events:
        kind, key = event["kind"], event["config_id"]
        if kind == "portfolio_phase_v1":
            for fill in event["fills"]:
                if fill[0] in excluded:
                    raise ValueError("excluded fill")
            yield event
        elif kind == "balance_tp_start_v1" and configs[key].get("equity_tp_v1"):
            i = event["scope_index"]
            resets = last_reset[key]
            require(type(i) is int and 0 <= i < len(resets), "invalid TP scope")
            check_signal(event, configs[key], refs[key], after_ms=resets[i])
            if i:
                resets[i] = event["timestamp_ms"]
            else:
                resets[:] = [event["timestamp_ms"]] * len(resets)
        elif kind == "balance_day_v1" and not event["scope_index"]:
            days[key][event["day_ms"]] = F(event["ohlc"][REALIZED][3])
        if all_events and kind != "portfolio_phase_v1":
            yield event
    for frame in frames:
        key = frame["id"]
        equity = configs[key].get("equity_tp_v1", False)
        require(frame.get("equity_tp_v1", False) is equity, "TP basis mismatch")
        if equity:
            cycles = frame["aggregate_cycles"]
            scopes = [cycles["global"], *cycles["venues"]]
            require(
                refs[key] == [F(s["equity_reference"]) for s in scopes],
                "unexplained final TP reference",
            )
        previous = F()
        changes = []
        for day, value in sorted(days[key].items()):
            changes.append((value - previous, day))
            previous = value
        worst, when = min(changes)
        overall = frame["performance"]["total"]["overall"]
        require(
            F(overall["net_profit_closed"]) - F(overall["net_loss_closed"]) == previous,
            "daily realized PnL mismatch",
        )
        if "realized_metrics_v1" in frame:
            expected = realized_amounts(overall)
            require(
                {k: F(v) for k, v in frame["realized_metrics_v1"].items()} == expected,
                "engine realized amounts differ from closure ledger",
            )
        result[key] = dict(
            tp_basis="equity" if equity else "peak_spent",
            global_tp_pct=configs[key]["global_tp_pct"],
            exchange_tp_pct=configs[key]["exchange_tp_pct"],
            realized_pnl=str(previous),
            profit_closed=overall["net_profit_closed"],
            loss_closed=overall["net_loss_closed"],
            ending_equity=str(funding.CAPITAL + F(overall["total_pnl"])),
            negative_realized_days=sum(x < 0 for x, _ in changes),
            worst_realized_day=str(worst),
            worst_realized_day_ms=when,
        )


def comparison(rows: list[Row]) -> str:
    lines = [
        "# Сравнение TP по Equity и по пику spent",
        "",
        "Старт с 10 000 USDT в ноябре 2024 или 2025 года. Конец 31 октября 2026 UTC. "
        "Биржевой TP 5%. База Equity обновляется при сигнале. "
        "RP включает только прибыльные закрытия после комиссий. "
        "Реализованный PnL учитывает и убытки. Отрицательные дни считаются по нему. "
        "Суммы в USDT. Сигналы TP не гарантируют исполнения. Модель по минутным свечам.",
        "",
        "| Мес. | Порядок | Стратегия | База TP | Глобальный TP | Equity в конце | "
        "RP | Реализованный PnL | Дней в минусе | Худший день | Макс. просадка | "
        "Сигналы бирж / глобальные |",
        "|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for source in rows:
        row = equity_result(source)
        basis = "Equity" if row["tp_basis"] == "equity" else "Пик spent"
        lines.append(
            f"| {row['months']} | {row['order']} | {row['label'].split('-')[0]} | {basis} | "
            f"{F(row['global_tp_pct'])}% | {float(F(row['ending_equity'])):.2f} | "
            f"{float(F(row['realized_profit'])):.2f} | {float(F(row['realized_pnl'])):.2f} | "
            f"{row['negative_realized_pnl_days']} | "
            f"{float(F(row['worst_realized_pnl_day'])):.2f} | "
            f"{float(F(row['max_drawdown'])):.2f} | "
            f"{row['venue_tp_signals']} / {row['global_tp_signals']} |"
        )
    return "\n".join(lines) + "\n"


def prepare(root: Path) -> tuple[Row, Row, Row]:
    """Only the observed ranking is used. Never reuse the pre-exclusion ranking."""
    binary = root / "features_engine"
    run.require_instrument_policy(binary)
    data = inputs.study_roster(PARENT)
    cache = root / "features/observed"
    if not (cache / "receipt.json").exists():
        with run.HeavyJobLock():
            inputs._prepare_one(root, "observed", data, run.sha256(binary))
    feature = inputs.feature_plan(root, "observed", data)
    require(run.read_json(cache / "plan.json") == feature, "changed selection calendar")
    parts = _features(
        dict(feature, sources=data["sources"]), cache / "plan.json", cache / "receipt.json"
    )
    for file in ("calendar.json", "rule-coverage.json"):
        freeze(root / file, run.read_json(PARENT / file))
    rules = inputs.prepare_rules(root, data)
    return data, rules, {"observed": parts}


def execute(root: Path) -> None:
    binary = root / "grid_backtest"
    run.require_instrument_policy(binary)
    digest = run.sha256(binary)
    # Same independent FIFO and delisting verifier as the funded control.
    ledger = verified(DELIST / "tools/verify_packets.py", LEDGER_SHA)
    sys.path.insert(0, str(ledger.parent))
    src = prepare(root)
    idx = funding.inventory(capped=True)
    batches = {p: controls(idx[p + "-observed-r60-1"]) for p in PERIODS}
    freeze(
        root / "study.json",
        dict(
            schema="grid-equity-tp-v2",
            binary_sha256=digest,
            ledger_sha256=LEDGER_SHA,
            features_sha256=_digest(src[2]),
            inputs_sha256=_digest(src[0]),
            rules_sha256=_digest(src[1]),
            batches_sha256=_digest(batches),
            windows={k: list(v) for k, v in WINDOWS.items()},
            capital=funding.CAPITAL,
            demand_share="1/2",
            prior_days=inputs.PRIOR_DAYS,
            controls=list(LABELS),
            equity_global_pct=[2, 10],
            venue_pct=5,
            comparisons=24,
        ),
    )
    counts = {
        (t - inputs.LOOKBACK, t): _window_records(src[0]["sources"], (t - inputs.LOOKBACK, t))
        for t, _ in WINDOWS.values()
    }
    prior = {
        b["name"] + "-prior": funding.plan_for(root, src, b, "prior", {}) for b in batches.values()
    }
    run.write_json(root / "status.json", dict(status="CALIBRATING", total=24))
    funding.launch(root / "calibration", binary, prior, counts)
    packets: dict[Path, dict[str, str]] = {}
    plans, jobs = {}, {}
    for months in (24, 12):
        history = {}
        for order in ORDERS:
            name = batches[f"{months}-{order}"]["name"] + "-prior"
            plan, folder = prior[name], root / "calibration" / name
            n = counts[plan["start_ms"], plan["end_ms"]]
            _logical_sources(plan["sources"], run.read_json(folder / "engine/summary.json"))
            history[order] = funding.prior_needs(folder, plan, digest, n)
            packets[folder] = funding.receipt(folder, plan, digest, n)[1]
        wallets = funding.allocation_table(batches[f"{months}-ohlc"], history)
        freeze(root / "allocations" / f"{months}.json", wallets)
        for order in ORDERS:
            batch, funds = variants(batches[f"{months}-{order}"], wallets)
            name = batch["name"] + "-demand"
            plans[name] = funding.plan_for(root, src, batch, "demand", funds)
            jobs[name] = batch

    results: list[Row] = []

    def progress(state: str) -> None:
        print(state, len(results), "/ 24", flush=True)
        run.write_json(
            root / "status.json",
            dict(
                status=state,
                completed=len(results),
                total=24,
                study_sha256=run.sha256(root / "study.json"),
            ),
        )

    def audit(name: str) -> None:
        folder = root / "runs" / name
        plan = plans[name]
        window = "annual" if name.startswith("12-") else "continuous"
        summary, packets[folder] = funding.receipt(folder, plan, digest, EXPECTED[window])
        extra = audit_series(folder, plan, summary)
        rows = funding.evaluate(folder, plan, jobs[name], "demand", digest)
        for row in rows:
            row.update(extra[row["config_id"]])
        rows = [equity_result(row) for row in rows]
        freeze(folder / "results.json", dict(rows=rows))
        results.extend(rows)
        results.sort(key=lambda r: (r["period"], r["label"]))
        run.write_json(root / "results.json", results)
        progress("RUNNING")

    progress("RUNNING")
    replay(root / "runs", binary, plans, readers=4, engine_threads=32, on_verified=audit)
    require(len({(r["config_id"], r["period"]) for r in results}) == 24, "incomplete comparison")
    for folder, hashes in packets.items():
        storage.check_packet(folder, hashes)
    (root / "comparison.md").write_text(comparison(results), encoding="utf-8")
    for folder, hashes in packets.items():
        storage.remove_checkpoints(folder, hashes)
    progress("COMPLETE")


def main(root: Path) -> None:
    require(root.parent == ROOT and root.name.startswith("equity-tp-"), "unsafe output")
    with (root / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status = root / "status.json"
        if not status.exists() or run.read_json(status)["status"] != "COMPLETE":
            try:
                execute(root)
            except BaseException as exc:
                run.write_json(status, dict(status="STOPPED", error=repr(exc)))
                raise
    # Publication has its own lock and status. Never downgrade a completed replay.
    from scripts.auto_publish_gallery import publish_completed

    publish_completed(root)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
