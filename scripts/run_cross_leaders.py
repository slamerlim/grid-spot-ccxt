"""Run the two-year GRID comparison of independent books and the 7-day/30% practical leader."""

from __future__ import annotations

import argparse
import fcntl
import multiprocessing as mp
import signal
import time
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.portfolio_cross_leaders import (
    SCHEDULE,
    archive,
    archive_phase,
    design,
    leaders,
    packet_count,
    portfolio_id,
    source_bindings,
    trial_inventory,
)
from scripts.portfolio_cross_validation import practical_validation
from scripts.portfolio_funding_model import posterior
from scripts.portfolio_funding_results import robust
from scripts.portfolio_funding_validation import (
    atomic_text,
    bias_and_walk,
    interval,
    pareto,
    reference,
    trading_months,
)
from scripts.portfolio_weight_neighbors import WEIGHTS, WeightedComparison, select
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.risk_factorial_report import get_bin
from scripts.run_global_tp_release import ORDERS
from scripts.run_portfolio_funding import status
from scripts.run_portfolio_funding_study import guard, store
from scripts.run_risk_factorial import freeze_controller, snapshot
from scripts.run_tp_buy_grace import verify_inputs
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_weighted_neighbors import native_packet
from scripts.sell_days_design import bound
from scripts.tp_adaptive_panel import VENUES
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
SEED = 20261216


def prepare(root: Path, validation: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    cmp, old, st, _, _, training = archive()
    arms = design(old, st, cmp, training)
    freeze_controller(Path(__file__).resolve().parents[1], root, validation)
    replay.freeze(
        root / "study.json",
        dict(
            schema="grid-two-year-cross-leaders-v1",
            sources=source_bindings(),
            binary=old["binary"],
            joint=old["joint"],
            runner=descriptor(root / "runner.json"),
            validation=descriptor(validation),
            source_evidence=old["source_evidence"],
            arms=arms,
            schedule=list(SCHEDULE),
            batch=10,
            seed=SEED,
            weights=[list(w) for w in WEIGHTS],
            records=st["records"],
            window=st["window"],
            limits=st["limits"],
            planning_hours=12,
            native_planned=140,
            archive_portfolios=8319,
            practical_max_days=7,
            practical_min_sell_pct=30,
            training_months=12,
            protected_slots=True,
            empty_start=True,
        ),
    )


def partners(cmp: WeightedComparison, rows: Row, job: Row, groups: list[list[str]]) -> Row:
    training = {k: interval(cmp, r, 0, 12) for k, r in rows.items()}
    chosen = leaders(training)
    mapping = {}
    for group in range(4):
        original = job["arms"]["controls"][str(group)]["pair"][1 - group % 2]
        candidates = [original]
        for policy in ("rp", "practical"):
            key = chosen[policy]
            if key:
                books = [k.removeprefix("2*") for k in rows[key]["books"]]
                # Prefer a distinct partner from another leg; keep the original matched comparison.
                usable = [b for b in books if b not in groups[group] and b not in candidates]
                if usable:
                    candidates.append(usable[0])
        mapping[str(group)] = candidates
    return dict(training_months=12, winners=chosen, partners=mapping)


def partner_results(
    cmp: WeightedComparison, group: Row, partner_ids: list[str], keys: list[str], training: Row
) -> Row:
    result = {}
    slot = group["index"] % 2
    for cid in keys:
        for partner in partner_ids:
            pair = [partner, partner]
            pair[slot] = cid
            weights = cmp.ratios(pair)
            if partner == group["pair"][1 - slot]:
                training[cid] = weights["1:1"]
            for row in weights.values():
                key = portfolio_id(row["books"])
                require(key not in result, "duplicate native portfolio identity")
                result[key] = row
    return result


def render(
    root: Path,
    rows: Row,
    results: Row,
    checks: Row,
    anchors: Row,
    bias: Row,
    practical: Row,
    completed: int,
    frontier: list[str],
) -> None:
    def pct(s: Any) -> str:
        return f"{float(F(s)):.3f}" if s is not None else "—"

    lines = [
        "# Два года GRID. Доходность и регулярность продаж",
        "",
        f"Ноябрь 2024 — октябрь 2026 UTC, 5 212 пар, семь бирж. "
        f"Проверено {len(rows):,} портфелей, включая 8 319 архивных. Новых настроек {completed}.",
        "",
        "Среднемесячный RP — сумма исполненных закрытий после комиссий покупки и продажи, "
        "делённая на 24 и на соответствующий пик spent. В знаменателе раздельного финансирования "
        "складываются исторические пики семи бирж, внутри каждой биржи spent обеих стратегий "
        "совмещён по времени. Удержание взвешено по сумме покупок, включая открытые остатки.",
        "",
        f"Порог 10% при полном календаре достигнут у {results['reached_10']} портфелей. "
        f"Пределам 7 суток и 30% дней с продажей соответствуют {results['practical_eligible']}. "
        f"На полном фронте Парето {len(frontier)} портфелей.",
        "",
        "| Критерий | Портфель | RP / общий пик, % | RP / сумму пиков, % | "
        "До 10%, п. п. | Удержание, сут. | Дни с SELL, % |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    named = {
        "Максимум RP": results["rp"],
        "Удержание и диверсификация": results["practical"],
        **anchors,
    }
    for name, key in named.items():
        if key is None:
            lines.append(f"| {name} | Нет подходящего портфеля | — | — | — | — | — |")
            continue
        row = rows[key]

        def show(field: str, row: Row = row) -> str:
            return " / ".join(pct(row["orders"][o]["summary"][field]) for o in ORDERS)

        s = robust(row)
        lines.append(
            f"| {name} | {key} | {show('pooled_pct')} | {show('funded_pct')} | "
            f"{pct(max(F(), 10 - s['joint']))} | {show('holding_days')} | {pct(100 * s['sells'])} |"
        )
    lines += [
        "",
        "Значения в парах приведены для O→H→L→C / O→L→H→C. Вес 2 означает две "
        "копии минимального лота с полным исполнением. День с продажей учитывается один раз.",
    ]
    for label, key in (
        ("Максимум RP", results["rp"]),
        ("Удержание и диверсификация", results["practical"]),
    ):
        if not key:
            continue
        r = rows[key]
        lines += [
            "",
            f"## {label}",
            "",
            f"{key}. Стратегии и число копий — " + ", ".join(r["books"]) + ".",
            "",
            "| Биржа | BUY | SELL | Дней с SELL | Дней наблюдения | Бирже-месяцев с торговлей |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for v in VENUES:
            a, b = [r["orders"][o]["summary"]["venues"][v] for o in ORDERS]
            lines.append(
                f"| {v} | {a['buys']} / {b['buys']} | {a['sells']} / {b['sells']} | "
                f"{a['sell_days']} / {b['sell_days']} | {a['observed_days']} | "
                f"{a['active_months']} / {b['active_months']} |"
            )
        a, b = [r["orders"][o]["summary"] for o in ORDERS]
        lines += [
            "",
            f"Конечный spent — {pct(a['open_principal'])} / {pct(b['open_principal'])} USDT. "
            f"Возраст открытого капитала — {pct(a['open_days'])} / {pct(b['open_days'])} суток. "
            f"Удержание по закрытиям — {pct(a['closed_days'])} / {pct(b['closed_days'])} суток.",
            "",
            "Помесячные исполнения в формате BUY/SELL для двух порядков цен.",
            "",
            "| Месяц UTC | " + " | ".join(VENUES) + " |",
            "|---|" + "---:|" * len(VENUES),
        ]
        ms = checks[key]["exchange_months"]
        for x, y in zip(ms[ORDERS[0]], ms[ORDERS[1]], strict=True):
            cells = []
            for v in VENUES:
                a, b = x["venues"][v], y["venues"][v]
                cells.append(
                    f"{a['buys']}/{a['sells']} · {b['buys']}/{b['sells']}"
                    if a["observed_days"]
                    else "нет данных"
                )
            lines.append(f"| {x['month']} | " + " | ".join(cells) + " |")
        back = checks[key]["posterior"]
        lines += [
            "",
            "Байесовская доля выборок с достижением 10% при измеренных пиках spent, "
            "блоки 3 и 6 месяцев — "
            + " / ".join(f"{back[str(n)]['probability_joint_rp_at_least_10']:.1%}" for n in (3, 6))
            + ".",
            "",
            "DSR с поправкой на все попытки, OHLC / OLHC — "
            + " / ".join(pct(checks[key]["dsr"][o].get("raw")) for o in ORDERS)
            + ".",
        ]
    lines += [
        "",
        "## Хронологическая проверка",
        "",
        "| Месяцев обучения | Максимум RP, следующий квартал, % | "
        "Практический лидер, следующий квартал, % | Пределы 7 суток и 30% в этом квартале |",
        "|---:|---:|---:|---|",
    ]
    for a, b in zip(bias["walk_forward"], practical["walk_forward"], strict=True):
        choice = a.get("choices", {}).get("best")
        first = robust(a["held"][choice]["test"])["joint"] if choice else None
        second = robust(b["test"])["joint"] if b["winner"] else None
        lines.append(
            f"| {a['train']} | {pct(first)} | {pct(second)} | "
            + ("да" if b.get("retained") else "нет" if b["winner"] else "нет кандидата")
            + " |"
        )
    for label, stat in (("RP", bias["pbo"]), ("практический", practical["pbo"])):
        val = stat["fraction"]
        lines.append(
            f"\nPBO ({label}) — {pct(100 * F(val) if val is not None else None)}% "
            f"по {stat.get('defined_splits', len(stat['folds']))} применимым разбиениям из 70."
        )
    lines += [
        "",
        f"Поправка DSR использует {bias['raw_trials']:,} попыток. PBO сравнивает RP выбранных "
        "портфелей на остальных кварталах. Удержание и регулярность на этих кварталах проверены "
        "отдельно. Оба порядка используют одну историю. Она ранее участвовала в выборе контролей.",
        "",
        "Точные значения, полная граница Парето, результаты каждого пакета и помесячные данные "
        "лидеров доступны по ссылкам и SHA-256 в publication.json.",
    ]
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")


def execute(root: Path, stop: Any, study_sha256: str) -> None:
    job = run.read_json(verified(root / "study.json", study_sha256))
    require(
        snapshot(root) == job["runner"]["sha256"]
        and job["sources"] == source_bindings()
        and job["schedule"] == list(SCHEDULE),
        "incompatible run snapshot or sources",
    )
    bound(job["validation"])
    if (root / "publication.json").exists():
        pub = run.read_json(root / "publication.json")
        require(
            pub["status"] == "VERIFIED" and pub["study"] == descriptor(root / "study.json"),
            "invalid publication",
        )
        for field in ("report", "validation", "results", "archive", "sources"):
            bound(pub[field])
        return
    start_file = root / "start.json"
    if not start_file.exists():
        replay.freeze(start_file, dict(epoch=time.time()))
    start = run.read_json(start_file)["epoch"]
    run.LIMITS, run._ACTIVE_JOB_ROOT = job["limits"], root
    guard(root, job, stop)
    status(root, "run", "CHECKING_INPUTS", native_total=140, archive_total=8319)
    cmp, _, st, groups, expected, training = archive()
    raw = run.read_json(bound(st["input_study"]))
    verify_inputs(root, raw)
    verified(root / "input-verification.json", job["source_evidence"]["sha256"])
    rows, anchors = archive_phase(root, cmp, st, groups, expected, stop)
    partner_file = root / "training-partners.json"
    if not partner_file.exists():
        replay.freeze(
            partner_file,
            dict(
                archive=descriptor(root / "archive-publication.json"),
                **partners(cmp, rows, job, groups),
            ),
        )
    partner_plan = run.read_json(partner_file)
    require(
        partner_plan["archive"] == descriptor(root / "archive-publication.json"),
        "different training partners",
    )
    cover = coverage(st["daily_coverage"])
    job_refs: list[Row] = []
    durations: list[float] = []
    horizon = len(SCHEDULE)
    for idx, g in enumerate(SCHEDULE):
        if idx == 2:
            budget = root / "time-forecast.json"
            if not budget.exists():
                elapsed = time.time() - start
                replay.freeze(
                    budget,
                    dict(
                        completed=job_refs.copy(),
                        elapsed_seconds=elapsed,
                        durations=durations.copy(),
                        planned_packets=packet_count(elapsed, durations),
                        forecast_all_seconds=elapsed
                        + (len(SCHEDULE) - 2) * sum(durations) / 2
                        + 7200,
                        final_checks_reserve_seconds=7200,
                        runtime_cutoff=False,
                    ),
                )
            forecast = run.read_json(budget)
            require(
                forecast["completed"] == job_refs
                and forecast["durations"] == durations
                and forecast["planned_packets"]
                == packet_count(forecast["elapsed_seconds"], durations),
                "different packet forecast",
            )
            horizon = forecast["planned_packets"]
        if idx >= horizon:
            break
        guard(root, st, stop)
        folder = root / "packets" / f"packet-{idx:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        receipt = folder / "publication.json"
        decision = folder / "decision.json"
        group = job["arms"]["controls"][str(g)]
        objective = "practical" if g < 2 else "rp"
        if decision.exists():
            dec = run.read_json(decision)
        else:
            dec = select(job["arms"], training, cmp.books, g, 10, SEED + idx, objective=objective)
            dec.update(
                study=descriptor(root / "study.json"), partners=descriptor(partner_file), group=g
            )
            replay.freeze(decision, dec)
        keys = dec["selected"]
        require(
            dec["study"] == descriptor(root / "study.json")
            and dec["partners"] == descriptor(partner_file)
            and dec["group"] == g
            and dec["objective"] == objective
            and dec["training"] == sorted(training)
            and len(set(keys)) == len(keys) == 10
            and all(k not in training and job["arms"]["proposals"][k]["group"] == g for k in keys),
            "incompatible packet decision",
        )
        begin = time.monotonic()
        status(
            root,
            "run",
            "REPLAYING",
            packet=idx + 1,
            packets_total=horizon,
            verified_neighbors=idx * 10,
            native_total=horizon * 10,
            verified_portfolios=len(rows),
            objective=objective,
            started_epoch=start,
            progress={
                o: str(root / "runs" / folder.name / "once60" / o / "progress.json") for o in ORDERS
            },
        )
        native = native_packet(root, job, st, cmp, idx, keys, group, cover, stop)
        published = run.read_json(receipt) if receipt.exists() else None
        if published:
            require(
                published["native"] == native and published["decision"] == descriptor(decision),
                "packet binding changed",
            )
            part = get_bin(published["results"])
            for cid in keys:
                cmp.book_key(cid, 2)
            for cid in keys:
                pair = group["pair"].copy()
                pair[g % 2] = cid
                training[cid] = part[portfolio_id(pair)]
        else:
            part = partner_results(cmp, group, partner_plan["partners"][str(g)], keys, training)
            published = replay.freeze(
                receipt,
                dict(
                    native=native,
                    decision=descriptor(decision),
                    results=store(folder / "portfolios.bin", part),
                    elapsed_seconds=time.monotonic() - begin,
                ),
            )
        require(
            not rows.keys() & part.keys()
            and len(part) == 30 * len(partner_plan["partners"][str(g)]),
            "duplicate or incomplete packet",
        )
        rows.update(part)
        job_refs.append(descriptor(receipt))
        durations.append(published["elapsed_seconds"])
    require(
        len(job_refs) == horizon and horizon % 2 == 0 and len(training) == 84 + horizon * 10,
        "incomplete native schedule",
    )
    status(root, "run", "VERIFYING", verified_neighbors=horizon * 10, verified_portfolios=len(rows))
    guard(root, st, stop)
    final = root / "final-inputs"
    final.mkdir(exist_ok=True)
    verify_inputs(final, raw)
    sources = descriptor(
        verified(final / "input-verification.json", job["source_evidence"]["sha256"])
    )
    chosen = leaders(rows)
    frontier = pareto(rows, at_goal_only=False)
    inventory = trial_inventory(rows)
    bias = bias_and_walk(cmp, rows, inventory["raw_trials"])
    practical = practical_validation(cmp, rows)
    checks = {}
    for key in dict.fromkeys([*anchors.values(), chosen["rp"], chosen["practical"]]):
        if key is not None:
            dsr = {o: bias["dsr"][o]["rows"].get(bias["aliases"][key], {}) for o in ORDERS}
            checks[key] = dict(
                independent_peak_checks=reference(cmp, rows[key]),
                dsr=dsr,
                posterior=posterior(cmp.books, rows[key], SEED),
                exchange_months=trading_months(rows[key], cmp.books),
            )
    stats = store(
        root / "validation.bin",
        dict(
            leaders=chosen,
            pareto=frontier,
            highlights=checks,
            rp=bias,
            practical=practical,
            trials=inventory,
        ),
    )
    render(root, rows, chosen, checks, anchors, bias, practical, horizon * 10, frontier)
    index = store(
        root / "results.bin",
        dict(
            archive=descriptor(root / "archive-publication.json"),
            packets=job_refs,
            count=len(rows),
            controls=anchors,
            winners=chosen,
        ),
    )
    for ref in run.read_json(root / "archive-publication.json")["packets"]:
        bound(run.read_json(bound(ref))["data"])
    for ref in job_refs:
        entry = run.read_json(bound(ref))
        bound(entry["results"])
        bound(run.read_json(bound(entry["native"]))["data"])
    guard(root, st, stop)
    replay.freeze(
        root / "publication.json",
        dict(
            status="VERIFIED",
            study=descriptor(root / "study.json"),
            validation=stats,
            sources=sources,
            archive=descriptor(root / "archive-publication.json"),
            results=index,
            report=descriptor(root / "RESULTS.md"),
            budget=descriptor(root / "time-forecast.json"),
            training_partners=descriptor(partner_file),
            records_per_order=job["records"],
            native_neighbors=horizon * 10,
            native_trajectories=horizon * 20,
            portfolios=len(rows),
            winners=chosen,
        ),
    )
    status(
        root,
        "run",
        "VERIFIED",
        verified_neighbors=horizon * 10,
        verified_portfolios=len(rows),
        publication=descriptor(root / "publication.json"),
    )


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("prepare", "run"))
    cli.add_argument("root", type=Path)
    cli.add_argument("--validation", type=Path)
    cli.add_argument("--study-sha256", help="SHA-256 of the prepared immutable study")
    args = cli.parse_args()
    root = args.root.resolve()
    if args.action == "prepare":
        if not args.validation:
            cli.error("prepare requires --validation")
        prepare(root, args.validation.resolve())
        return
    if not args.study_sha256:
        cli.error("run requires --study-sha256")
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with (root / "owner.lock").open("a+b") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with run.HeavyJobLock():
                execute(root, stop, args.study_sha256)
        except BaseException as exc:
            status(root, "run", "PAUSED" if stop.is_set() else "FAILED", error=str(exc))
            raise


if __name__ == "__main__":
    main()
