"""Frozen two-year weighted portfolio comparison around the two selected leaders."""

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
from scripts.portfolio_funding_design import packet_sources, venue_spent
from scripts.portfolio_funding_model import posterior
from scripts.portfolio_funding_results import representatives, robust
from scripts.portfolio_funding_tapes import write_books
from scripts.portfolio_funding_validation import (
    atomic_text,
    bias_and_walk,
    pareto,
    reference,
    trading_months,
)
from scripts.portfolio_weight_neighbors import CONTROLS, WEIGHTS, WeightedComparison, roster, select
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.risk_factorial_report import get_bin
from scripts.run_global_tp_release import ORDERS
from scripts.run_portfolio_funding import paired_group, status, tape_ref
from scripts.run_portfolio_funding_study import guard, store
from scripts.run_risk_factorial import freeze_controller, snapshot
from scripts.run_tp_buy_grace import verify_inputs
from scripts.run_tp_exit_repricing import descriptor
from scripts.sell_days_design import bound, catalog_ids
from scripts.tp_adaptive_panel import VENUES, monthly, source_frames
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/grid-seven-wallets-24m-20261214")
PARENT_SHA = "cdca6ffe76f055acce917fd29c945c191a71ace77bbba188069e0c2d4a64cf84"
SCHEDULE = (0, 2, 1, 3) * 2
BATCH = 10
SEED = 20261215


def prepare(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    require(pub["status"] == "VERIFIED", "unpublished control")
    st = run.read_json(bound(pub["study"]))
    cat = get_bin(st["catalog"])
    prior = run.read_json(bound(st["parent"]))
    prior_st = run.read_json(bound(prior["study"]))
    known, gallery = catalog_ids()
    for _, ref in packet_sources(prior, prior_st):
        known.update(get_bin(ref)["evidence"])
    pairs = [cat["pairs"][int(k.split("-")[1])] for k in CONTROLS]
    arms = roster(cat["books"], pairs, known | set(cat["books"]))
    val = run.read_json(bound(run.read_json(bound(pub["plan"]))["validation"]))
    for ref in (val["binary"], val["joint"]):
        bound(ref)
    freeze_controller(Path(__file__).resolve().parents[1], root, root / "validation.txt")
    replay.freeze(
        root / "study.json",
        dict(
            schema="grid-two-controls-weighted-neighbors-v1",
            publication=descriptor(PARENT / "publication.json"),
            binary=val["binary"],
            joint=val["joint"],
            runner=descriptor(root / "runner.json"),
            gallery=gallery,
            weights=[list(w) for w in WEIGHTS],
            batch=BATCH,
            schedule=list(SCHEDULE),
            seed=SEED,
            arms=arms,
            full_period=st["window"],
            records=st["records"],
            limits=st["limits"],
            budget_hours_planning_only=5,
            known_native_ids=len(known),
            source_evidence=st["input_evidence"],
        ),
    )


def native_packet(
    root: Path,
    job: Row,
    st: Row,
    cmp: WeightedComparison,
    idx: int,
    keys: list[str],
    group: Row,
    cover: Row,
    stop: Any,
) -> Row:
    folder = root / "packets" / f"packet-{idx:02d}"
    arm = folder.name
    configs = [
        dict(job["arms"]["proposals"][k]["config"], record_portfolio_phases_v1=True) for k in keys
    ]
    # The first visit to each leg independently repeats its native control on this binary.
    leg = group["leg"]
    if idx < 4:
        configs.append(dict(cmp.books[leg]["config"], record_portfolio_phases_v1=True))
    ref = {arm + "/" + o: st["references"][f"{group['minutes']}/{o}"] for o in ORDERS}
    manifest = folder / "study.json"
    replay.freeze(
        manifest,
        dict(
            parent=descriptor(root / "study.json"),
            binary=job["binary"],
            records=st["records"],
            configs={arm + "/once60": configs},
            references=ref,
        ),
    )
    receipt = folder / "receipt.json"
    if not receipt.exists():
        groups = paired_group(root, arm, manifest, stop)
        data = {
            c["id"]: dict(
                config=c, minutes=group["minutes"], monthly={}, venue_spent={}, evidence={}
            )
            for c in configs
        }
        tapes = {}
        for o in ORDERS:
            guard(root, st, stop)
            key = f"{arm}/once60/{o}"
            source = tape_ref(
                run.read_json(verified(root / "runs" / key / "verified.json", groups[o]))
            )
            seen = set()
            for frame in source_frames(root, key, groups[o]):
                cid = frame["id"]
                require(
                    cid in data
                    and cid not in seen
                    and frame["portfolio_selection"]["top_k"]
                    == data[cid]["config"]["portfolio_selection_v1"]["top_k"],
                    "unknown, duplicate or mismatched native case",
                )
                seen.add(cid)
                b = data[cid]
                b["monthly"][o] = monthly(frame, cover, 24)
                b["venue_spent"][o] = venue_spent(frame, st["edges"])
                b["evidence"][o] = dict(
                    group=key,
                    receipt_sha256=groups[o],
                    trade_hash=frame["trade_hash"],
                    pairs=frame["pair_fingerprint"],
                )
                if cid == leg:
                    original = cmp.books[leg]
                    require(
                        b["monthly"][o] == original["monthly"][o]
                        and b["venue_spent"][o] == original["venue_spent"][o]
                        and all(
                            b["evidence"][o][f] == original["evidence"][o][f]
                            for f in ("trade_hash", "pairs")
                        ),
                        "native control differs from archived fills or finances",
                    )
            require(seen == set(data), "incomplete native output")
            tapes[o] = write_books(root, source, o, data, st["edges"])
        material = store(folder / "native.bin", dict(books=data, tapes=tapes))
        replay.freeze(
            receipt, dict(manifest=descriptor(manifest), ids=keys, groups=groups, data=material)
        )
    old = run.read_json(receipt)
    require(old["manifest"] == descriptor(manifest) and old["ids"] == keys, "incompatible packet")
    d = get_bin(old["data"])
    for o in ORDERS:
        verified(root / "runs" / arm / "once60" / o / "verified.json", old["groups"][o])
    for cid in keys:
        cmp.books[cid] = d["books"][cid]
        for o in ORDERS:
            cmp.tapes[o][cid] = d["tapes"][o][cid]
    return descriptor(receipt)


def report(
    root: Path,
    cmp: WeightedComparison,
    rows: Row,
    parent_trials: int,
    packets: list[Row],
    start: float,
    sources: Row,
    controller: Row,
) -> None:
    selected = representatives(rows)
    frontier = pareto(rows)
    candidates = sorted(rows, key=lambda k: (-robust(rows[k])["joint"], k))
    short = next(
        (
            k
            for k in candidates
            if robust(rows[k])["coverage"]
            and robust(rows[k])["holding"] <= 7
            and robust(rows[k])["sells"] >= F(29, 100)
        ),
        None,
    )
    highlights = list(
        dict.fromkeys(
            [
                k
                for k in [
                    *CONTROLS,
                    selected["best"],
                    selected["shortest"],
                    selected["sells"],
                    short,
                ]
                if k
            ]
        )
    )
    stats = bias_and_walk(cmp, rows, parent_trials + len(rows))
    checks: Row = {}
    lines = [
        "# Два года, семь бирж, два контроля",
        "",
        "Среднемесячный RP равен чистому результату закрытий за 24 месяца, делённому на 24 и "
        "на соответствующий пик spent. Каждый порядок цен рассчитан отдельно. Для раздельного "
        "финансирования сложены семь пиков бирж.",
        "",
        f"Полностью рассчитано {len(rows)} портфелей. Обе цели с полным торговым календарём "
        f"прошли {selected['hits']}.",
        "",
        "| Вариант | RP / общий пик, % OHLC / OLHC | RP / сумму пиков, % OHLC / OLHC | "
        "Удержание, дни OHLC / OLHC | Минимум дней с SELL, % |",
        "|---|---:|---:|---:|---:|",
    ]
    for k in highlights:
        row = rows[k]
        checks[k] = dict(
            independent_peak_checks=reference(cmp, row),
            posterior=posterior(cmp.books, row, SEED),
            exchange_months=trading_months(row, cmp.books),
        )

        def show(f: str, row: Row = row) -> str:
            return " / ".join(f"{float(F(row['orders'][o]['summary'][f])):.3f}" for o in ORDERS)

        lines.append(
            f"| {k} | {show('pooled_pct')} | {show('funded_pct')} | {show('holding_days')} | "
            f"{100 * float(robust(row)['sells']):.1f} |"
        )
    lines += [
        "",
        "| Вариант | Биржа | BUY OHLC / OLHC | SELL OHLC / OLHC | Дней с SELL OHLC / OLHC | "
        "Дней наблюдения |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for k in highlights:
        for v in VENUES:
            a, b = [rows[k]["orders"][o]["summary"]["venues"][v] for o in ORDERS]
            lines.append(
                f"| {k} | {v} | {a['buys']} / {b['buys']} | {a['sells']} / {b['sells']} | "
                f"{a['sell_days']} / {b['sell_days']} | {a['observed_days']} |"
            )
    pbo = stats["pbo"]
    lines.extend(
        [
            "",
            f"Сопоставимых траекторий после удаления совпадений {stats['unique_paths']}. PBO по "
            f"{len(pbo['folds'])} квартальным разбиениям — "
            f"{100 * float(F(pbo['fraction'])):.1f}%."
            if pbo["defined"]
            else "PBO для этой группы не определён.",
            "",
            "Walk-forward выбирает по первым 12, 15, 18 и 21 месяцам и оценивает следующие три "
            "месяца. Архив уже использовался при выборе контролей.",
            "",
            "| Обучение, мес. | Выбор по RP | RP следующего квартала в среднем за месяц, % |",
            "|---:|---|---:|",
        ]
    )
    for fold in stats["walk_forward"]:
        if fold.get("held"):
            k = fold["choices"]["best"]
            lines.append(
                f"| {fold['train']} | {k} | {float(robust(fold['held'][k]['test'])['joint']):.3f} |"
            )
    for k in highlights:
        probs = checks[k]["posterior"]
        lines.append(
            f"\n{k} — байесовская доля выборок с достижением цели при фиксированном "
            "историческом пике, квартальные / полугодовые блоки: "
            + " / ".join(
                f"{probs[str(sz)]['probability_joint_rp_at_least_10']:.1%}" for sz in (3, 6)
            )
            + "."
        )
    lines.extend(
        [
            "",
            "Для удвоенной стратегии число исполнений считается по двум копиям минимального "
            "лота. День с продажей учитывается один раз. Ликвидность для второй копии отдельно "
            "не измерялась.",
            "",
            "Полные DSR, PBO, поквартальные проверки и помесячные биржевые сделки выделенных "
            "вариантов сохранены в validation.bin. Все суммы и месячные пики сохранены точно.",
        ]
    )
    validation = store(
        root / "validation.bin",
        dict(bias=stats, pareto=frontier, highlight=checks, selection=selected),
    )
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    replay.freeze(
        root / "publication.json",
        dict(
            status="VERIFIED",
            study=descriptor(root / "study.json"),
            controller=controller,
            packets=packets,
            results=descriptor(root / "results.bin"),
            validation=validation,
            sources=sources,
            report=descriptor(root / "RESULTS.md"),
            elapsed_seconds=time.time() - start,
            native_neighbors=BATCH * len(SCHEDULE),
            portfolios=len(rows),
            winners=selected,
        ),
    )


def execute(root: Path, stop: Any, continuation: Path | None = None) -> None:
    study = root / "study.json"
    job = run.read_json(study)
    controller = job["runner"]
    bound(controller)
    if continuation is None:
        require(snapshot(root) == controller["sha256"], "changed controller")
    else:
        amendment = run.read_json(continuation)
        require(
            amendment["study"] == descriptor(study)
            and amendment["previous_runner"] == controller
            and amendment["runner"] == descriptor(continuation.parent / "runner.json")
            and run.read_json(bound(amendment["runner"]))["validation"] == amendment["validation"]
            and snapshot(continuation.parent) == amendment["runner"]["sha256"],
            "continuation does not match the frozen study or controller",
        )
        bound(amendment["validation"])
        controller = descriptor(continuation)
    if (root / "publication.json").exists():
        pub = run.read_json(root / "publication.json")
        for field in ("results", "validation", "sources", "report", "study"):
            bound(pub[field])
        if "controller" in pub:
            bound(pub["controller"])
        require(pub["status"] == "VERIFIED", "unpublished results")
        return
    start_file = root / "start.json"
    if not start_file.exists():
        replay.freeze(start_file, dict(epoch=time.time()))
    start = run.read_json(start_file)["epoch"]
    pub = run.read_json(verified(bound(job["publication"]), PARENT_SHA))
    st = run.read_json(bound(pub["study"]))
    require(
        (job["batch"], job["schedule"], job["weights"])
        == (BATCH, list(SCHEDULE), [list(w) for w in WEIGHTS]),
        "unexpected run size or ratios",
    )
    run.LIMITS, run._ACTIVE_JOB_ROOT = st["limits"], root
    guard(root, st, stop)
    status(root, "run", "CHECKING_INPUTS", native_total=BATCH * len(SCHEDULE))
    raw = run.read_json(bound(st["input_study"]))
    verify_inputs(root, raw)
    verified(root / "input-verification.json", job["source_evidence"]["sha256"])
    ix = run.read_json(bound(pub["static_index"]))
    cmp = WeightedComparison(
        get_bin(st["catalog"])["books"], get_bin(ix["books"]), bound(job["joint"]), st["edges"]
    )
    cover = coverage(st["daily_coverage"])
    rows: Row = {}
    training: Row = {}
    controls = job["arms"]["controls"]
    saved_controls = {}
    for ref in ix["packets"]:
        # The immutable chunk receipt gives the exact keys without decompressing every result twice.
        index_file = Path(ref["path"]).with_suffix(".json")
        if any(k in run.read_json(index_file)["keys"] for k in CONTROLS):
            saved_controls.update({k: v for k, v in get_bin(ref).items() if k in CONTROLS})
    for i, k in enumerate(CONTROLS):
        weights = cmp.ratios(controls[str(i * 2)]["pair"])
        require(weights["1:1"] == saved_controls[k], "recomputed control differs from publication")
        for w, row in weights.items():
            rows[k if w == "1:1" else f"{k}@{w}"] = row
        for slot in (0, 1):
            training[f"control-leg-{i * 2 + slot}"] = weights["1:1"]
    store(root / "controls.bin", rows)
    receipts = []
    for idx, grp in enumerate(SCHEDULE):
        guard(root, st, stop)
        folder = root / "packets" / f"packet-{idx:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        dec = select(job["arms"], training, cmp.books, grp, BATCH, SEED + idx)
        replay.freeze(folder / "decision.json", dec)
        keys = dec["selected"]
        status(
            root,
            "run",
            "REPLAYING",
            packet=idx + 1,
            packets_total=len(SCHEDULE),
            verified_neighbors=idx * BATCH,
            native_total=BATCH * len(SCHEDULE),
            verified_portfolios=len(rows),
            started_epoch=start,
            control=CONTROLS[grp // 2],
            progress={
                o: str(root / "runs" / folder.name / "once60" / o / "progress.json") for o in ORDERS
            },
        )
        receipt = native_packet(root, job, st, cmp, idx, keys, controls[str(grp)], cover, stop)
        packet = {}
        for cid in keys:
            pair = controls[str(grp)]["pair"].copy()
            pair[grp % 2] = cid
            weights = cmp.ratios(pair)
            training[cid] = weights["1:1"]
            packet.update({f"{CONTROLS[grp // 2]}/{cid}@{w}": row for w, row in weights.items()})
        data = store(folder / "portfolios.bin", packet)
        require(
            not rows.keys() & packet.keys() and len(packet) == BATCH * 3,
            "repeated or missing portfolios",
        )
        rows.update(packet)
        receipts.append(
            dict(native=receipt, decision=descriptor(folder / "decision.json"), results=data)
        )
    require(len(rows) == (len(SCHEDULE) * BATCH + 2) * 3, "incomplete weighted portfolio set")
    store(root / "results.bin", rows)
    status(
        root,
        "run",
        "VERIFYING",
        verified_neighbors=BATCH * len(SCHEDULE),
        verified_portfolios=len(rows),
    )
    final = root / "final-inputs"
    final.mkdir(exist_ok=True)
    verify_inputs(final, raw)
    verified(final / "input-verification.json", job["source_evidence"]["sha256"])
    guard(root, st, stop)
    report(
        root,
        cmp,
        rows,
        st["screened"] + 40,
        receipts,
        start,
        descriptor(final / "input-verification.json"),
        controller,
    )
    status(
        root,
        "run",
        "VERIFIED",
        verified_neighbors=BATCH * len(SCHEDULE),
        verified_portfolios=len(rows),
        publication=descriptor(root / "publication.json"),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("root", type=Path)
    parser.add_argument("--continuation", type=Path, help="Verified controller amendment for run")
    args = parser.parse_args()
    root = args.root.resolve()
    if args.action == "prepare":
        if args.continuation:
            parser.error("--continuation applies only to run")
        prepare(root)
        return
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with (root / "owner.lock").open("a+b") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with run.HeavyJobLock():
                execute(root, stop, args.continuation.resolve() if args.continuation else None)
        except BaseException as exc:
            status(root, "run", "PAUSED" if stop.is_set() else "FAILED", error=str(exc))
            raise


if __name__ == "__main__":
    main()
