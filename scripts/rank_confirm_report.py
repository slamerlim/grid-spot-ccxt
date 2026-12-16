"""Verify the transition evidence, publish matched comparisons and observed trading coverage."""

from __future__ import annotations

from collections import Counter
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts.rank_confirm_design import BASES, SEED, case
from scripts.research_accounting_output import require
from scripts.results_viewer_jobs import _raw_frames
from scripts.risk_factorial_report import FOLDS, get_bin
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.sell_days_design import bound
from scripts.sell_days_report import selection, sell_share
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES
from scripts.tp_adaptive_validation import selection_bias
from scripts.tp_fast_bayes import posterior
from scripts.tp_sell_study_report import money_paths
from scripts.turnover_days import score

Row = dict[str, Any]


def check_events(directory: Path, summary: Row, configs: list[Row], ranks: Row) -> Row:
    desc = summary["rank_sell_series_v1"]
    file = directory / "series.bin"
    require(
        desc["file"] == file.name and desc["bytes"] == file.stat().st_size,
        "rank evidence size differs",
    )
    ref = descriptor(file)
    require(ref["sha256"] == desc["sha256"], "rank evidence file differs")
    modes = {
        c["id"]: c["rank_exit_v1"]["trigger"] for c in configs if "trigger" in c["rank_exit_v1"]
    }
    active: dict[tuple[str, str], tuple[int, str, str | None, int]] = {}
    counts: dict[str, Counter[str]] = {k: Counter() for k in modes}
    for r in _raw_frames(file):
        if r["kind"] != "rank_sell_v1":
            continue
        cid, source, entry = r["config_id"], r["source_id"], r["entry_ms"]
        at, event, detail = r["timestamp_ms"], r["event"], r["detail"]
        key = (cid, source)
        require(cid in modes and entry <= at, "invalid rank event binding")
        old_entry, state, price, last = active.get(key, (entry, "ordinary", None, entry))
        require(old_entry == entry and last <= at, "out-of-order rank evidence")
        mode = modes[cid]
        counts[cid][event] += 1
        if event == "departure":
            require(
                state in ("ordinary", "departed", "missing") and detail in (3, 4, 5, 6),
                "invalid rank loss",
            )
            counts[cid][f"reason_{detail}"] += 1
            state = "missing" if detail == 3 else "ranked" if detail == 6 else "departed"
            if mode == "confirmed_at_departure" and state == "missing":
                state = "departed"
        elif event == "returned":
            require(
                state == "missing" and mode == "first_confirmed_outside", "spurious return to top"
            )
            state = "ordinary"
        elif event == "armed":
            require(
                state in ("ranked", "missing", "departed")
                and (mode == "any_departure" or (detail == 6 and state == "ranked")),
                "invalid initial SELL trigger",
            )
            state = "armed"
        elif event == "confirmed":
            require(
                mode == "first_confirmed_outside" and state == "missing" and at > last,
                "invalid late confirmation",
            )
            state = "armed"
        elif event == "replacement":
            require(state in ("armed", "replaced") and F(detail) > 0, "unbound SELL replacement")
            state, price = "replaced", detail
        elif event == "scope_takeover":
            require(state in ("missing", "armed", "replaced"), "unbound TP takeover")
            state, price = "scope", None
        elif event == "fill":
            require(
                key in active
                and F(detail[0]) > 0
                and detail[1] in ("reduced", "individual", "global", "venue"),
                "unbound executed rank SELL",
            )
            if detail[1] == "reduced":
                require(
                    state == "replaced" and price == detail[0] and at > last,
                    "SELL did not follow its accepted limit",
                )
                counts[cid]["reduced_fills"] += 1
            del active[key]
            continue
        else:
            raise ValueError("unknown rank audit event")
        active[key] = (entry, state, price, at)
    for cid in modes:
        require(
            counts[cid]["reduced_fills"] == ranks[cid]["reduced_tp_closures"],
            "rank SELL fill count differs",
        )
    return dict(
        file=ref,
        counts={k: dict(c) for k, c in counts.items()},
        still_open=dict(Counter(cid for cid, _ in active)),
        reasons={
            "3": "missing_features",
            "4": "other_venue",
            "5": "invalid_ladder",
            "6": "outside_top",
        },
    )


def archive_comparison(st: Row, scores: Row) -> Row:
    # Portfolio RP is repeated for each venue. Reconstruct its exact ratio per order.
    import pyarrow.parquet as pq  # type: ignore[import-untyped]

    paths: dict[str, dict[str, F]] = {}
    active: Counter[tuple[str, str]] = Counter()
    possible: Counter[tuple[str, str]] = Counter()
    for row in pq.read_table(bound(st["archive_venues"])).to_pylist():
        cid, o = row["configuration"], row["order"]
        rate = 100 * F(row["net_realized_profit"]) / (24 * F(row["peak_spent"]))
        require(
            paths.setdefault(cid, {}).setdefault(o, rate) == rate,
            "different portfolio totals across exchanges",
        )
        active[cid, o] += row["months_traded"]
        possible[cid, o] += row["months_with_data"]
    merged = {}
    for k, pair in paths.items():
        require(
            set(pair) == set(ORDERS) and all(possible[k, o] == 150 for o in ORDERS),
            "incomplete archived cohort",
        )
        merged[k] = (min(pair.values()), all(active[k, o] == possible[k, o] for o in ORDERS))
    old = get_bin(st["archive_scores"])["scores"]
    for source in (old, scores):
        for k, s in source.items():
            v = (F(s["rp"]), bool(s["active"] == s["possible"] == 150))
            require(
                merged.setdefault(k, v) == v,
                "archived configuration changed financial outcomes or coverage",
            )
    covered = {k: v for k, (v, ok) in merged.items() if ok}
    best = max(covered.values())
    annual = pq.read_table(
        bound(st["annual_comparisons"]), columns=["study", "pairs", "smaller_percent"]
    ).to_pylist()
    return dict(
        paired_two_year_configurations=len(merged),
        covered=len(covered),
        target_hits=sum(v >= 10 for v in covered.values()),
        leaders=sorted(k for k, v in covered.items() if v == best),
        maximum_pct=str(best),
        historical_venue_table=st["archive_venues"],
        previous_two_year_scores=st["archive_scores"],
        annual_comparisons=len(annual),
        annual_studies=len({(r["study"], r["pairs"]) for r in annual}),
        annual_context=st["annual_comparisons"],
    )


def publish(root: Path, st: Row, packets: list[Row], groups: Row, audits: Row) -> None:
    cohorts: list[tuple[Row, list[str]]] = [(p["data"], p["cases"]) for p in packets]
    cohorts += [(c["results"], [cid]) for cid, c in st["official_controls"].items()]
    scores, panels, months, venues = {}, {}, {}, {}
    for ref, ids in cohorts:
        p = get_bin(ref)
        for cid in ids:
            require(cid not in scores, "duplicate reported configuration")
            m = p["monthly"][cid]
            s = p["scores"][cid]
            require(
                s == score(m, 0, 24) and s["possible"] == 150,
                "financial or calendar evidence differs",
            )
            scores[cid], panels[cid], months[cid], venues[cid] = (
                s,
                p["panels"][cid],
                m,
                p["exchanges"][cid],
            )
    require(
        len(scores) == 24 and len(groups) == 22, "two stages and two official controls required"
    )
    shortlist = selection(scores)
    folds = []
    for n in FOLDS:
        before = {cid: score(m, 0, n) for cid, m in months.items()}
        decision = selection(before)
        cid = decision["shortest_at_target"] or decision["highest_covered_rp"]
        require(cid is not None, "empty walk-forward choice")
        refs = {cid, *st["official_controls"], *(case(f)["id"] for f in BASES)}
        folds.append(
            dict(
                train_months=n,
                test_months=3,
                choice=cid,
                held={k: score(months[k], n, n + 3) for k in sorted(refs)},
            )
        )
    parents = {
        k: (case(groups[k])["id"] if k in groups and k != case(groups[k])["id"] else None)
        for k in months
    }
    labels = [m["month"] for m in next(iter(months.values()))["ohlc"]]
    uncertainty = {
        str(b): posterior(panels, labels, b, draws=8192, seed=SEED, references=parents)
        for b in (3, 6)
    }
    archive = archive_comparison(st, scores)
    bias = selection_bias(money_paths(months))
    out = root / "comparison.bin"
    save_binary(
        out,
        dict(
            scores=scores,
            venue_activity=venues,
            rank_evidence=audits,
            family=groups,
            decision=shortlist,
            walk_forward=folds,
            posterior=uncertainty,
            selection_bias=bias,
            validation_scope="Retrospective folds. Adaptive cases chosen using months 1–12.",
            archive=archive,
            packet_results=[p["data"] for p in packets],
            official_controls=st["official_controls"],
        ),
    )
    lines = [
        "# Средний месячный RP за ноябрь 2024 — октябрь 2026",
        "",
        "Проверены 20 новых вариантов и воспроизведены обе исходные базы. "
        "В таблице также два прежних контроля. "
        f"Достигли цели при полном покрытии {shortlist['target_hits']} из {len(scores)}. "
        f"В двухлетнем архиве {archive['target_hits']} из {archive['covered']} конфигураций "
        f"с полным покрытием достигли цели.",
        "",
        "RP учитывает обе комиссии. Средний процент равен 100 × RP / 24 / пик spent. "
        "Удержание взвешено по вложенной сумме, включая открытые остатки до конца периода.",
        "",
        "| Конфигурация | RP OHLC, % | RP OLHC, % | Удержание, худший порядок, суток | "
        "Биржа-месяцы со сделками | Минимальная доля дней с SELL, % |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for cid in sorted(scores, key=lambda k: -F(scores[k]["rp"])):
        s = scores[cid]
        rates = [float(F(s["orders"][o]["pct"])) for o in ORDERS]
        share = sell_share(s)
        lines.append(
            f"| {cid} | {rates[0]:.3f} | {rates[1]:.3f} | {float(F(s['days'])):.3f} | "
            f"{s['active']}/{s['possible']} | {100 * float(share or 0):.2f} |"
        )
    leader = shortlist["shortest_at_target"] or shortlist["highest_covered_rp"]
    require(leader is not None, "no comparable fully covered configuration")
    lines += [
        "",
        "## Выбор по риску и устойчивости",
        "",
        (
            f"Цель достигнута. Самое короткое удержание среди вариантов на границе Парето "
            f"с RP от 10% в обоих порядках у {leader}."
            if shortlist["shortest_at_target"]
            else f"Цель 10% не достигнута ни одним вариантом с полным покрытием. "
            f"Лидер по меньшему RP двух порядков — {leader}. Обе базы сохранены."
        ),
        "",
        "На первом году сравнивались одна ступень топа, один пункт биржевого TP "
        "и условия снижения TP монеты. Для следующего этапа модель использовала только этот год. "
        "Оба года уже исследовались при первоначальном выборе баз: "
        "эти проверки ретроспективны.",
        "",
        "| Блок, мес. | Медианный RP лидера, % | 95% интервал, % | Доля выборок с целью, % |",
        "|---:|---:|---:|---:|",
    ]
    for b, obs in uncertainty.items():
        u = obs["rows"][leader]
        lo, median, hi = u["rp_interval_pct"]
        lines.append(
            f"| {b} | {median:.2f} | {lo:.2f}…{hi:.2f} | "
            f"{100 * u['target_draws'] / obs['draws']:.1f} |"
        )
    lines += [
        "",
        f"Вероятность переобучения по CSCV в этом сравнении — {100 * bias['pbo']['pbo']:.1f}%. "
        f"Различимых пар месячных траекторий — {bias['unique']}. "
        "Вероятности для блоков условны на наблюдавшемся пике spent.",
        "",
        "| Порядок | DSR лидера с поправкой на число уникальных вариантов |",
        "|---|---:|",
    ]
    for o in ORDERS:
        label = bias["aliases"][leader]
        dsr = bias["dsr"][o]["rows"].get(label, {}).get("raw")
        value = f"{dsr:.3f}" if dsr is not None else "нет дисперсии"
        lines.append(f"| {o.upper()} | {value} |")
    lines += [
        "",
        "| Месяцы обучения | Выбранная конфигурация | RP за следующие 3 месяца, % в месяц, "
        "худший порядок |",
        "|---:|---|---:|",
    ]
    for fold in folds:
        cid = fold["choice"]
        pct = float(F(fold["held"][cid]["rp"]))
        lines.append(f"| {fold['train_months']} | {cid} | {pct:.2f} |")
    lines += [
        "",
        "## Сделки по каждой бирже",
        "",
        "| Конфигурация | Порядок | Биржа | BUY | SELL | Месяцы со сделками / с данными | "
        "Дни с SELL / с данными |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for cid in sorted(venues):
        for o in ORDERS:
            for v in VENUES:
                t = venues[cid][o][v]
                d = scores[cid]["orders"][o]["venue_days"][v]
                lines.append(
                    f"| {cid} | {o.upper()} | {v} | {t['buys']} | {t['sells']} | "
                    f"{t['active']}/{t['available']} | {d['sell_days']}/{d['available']} |"
                )
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    freeze(
        root / "publication.json",
        dict(
            status="VERIFIED",
            study=descriptor(root / "study.json"),
            design=descriptor(root / "decision.json"),
            report=descriptor(root / "RESULTS.md"),
            comparison=descriptor(out),
            new_configurations=20,
            new_trajectories=40,
            replayed_base_trajectories=4,
            records_per_trajectory=st["records"],
            packets=[
                descriptor(root / "packets" / p / "receipt.json") for p in ("stage1", "stage2")
            ],
            input_evidence=descriptor(root / "final-inputs/input-verification.json"),
        ),
    )
