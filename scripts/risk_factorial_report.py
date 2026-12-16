"""Exact paired accounting, coverage, temporal validation and results for the risk factorial."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.build_results_gallery import RUNS, extend, verify_comparison
from scripts.rank_exit_report import audit_totals
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery, uid
from scripts.risk_factorial_budget import SELECTED_SCHEMA
from scripts.risk_factorial_design import (
    BASES,
    GRACE,
    GRACE_SHA,
    MODES,
    configuration,
    reference_id,
)
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_buy_grace import PARENT, PARENT_SHA, parent_data
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.run_turnover_days import SEED
from scripts.tp_adaptive_panel import VENUES, compare_control, monthly, source_frames
from scripts.tp_adaptive_validation import selection_bias
from scripts.tp_buy_grace_report import archive_panel, archive_summary
from scripts.tp_fast_bayes import posterior
from scripts.tp_fast_report import original_frame
from scripts.tp_minute_report import analyze
from scripts.tp_sell_study_report import money_paths
from scripts.turnover_days import open_inventory, score

Row = dict[str, Any]
FOLDS = (12, 15, 18, 21)


def objective(s: Row) -> tuple[F, F, F] | None:
    if s["active"] != s["possible"] or any(s[k] is None for k in ("rp", "days", "day_share")):
        return None
    return F(s["rp"]), -F(s["days"]), F(s["day_share"])


def recommend(scores: Row, control: str) -> Row:
    points = {k: p for k, s in scores.items() if (p := objective(s)) is not None}
    require(control in scores, "missing reference in recommendation")
    ordered = sorted(points, key=lambda k: (*(-x for x in points[k]), k))
    front: list[str] = []
    best = None
    for k in ordered:
        p = points[k]
        if best != p and any(points[j][1] >= p[1] and points[j][2] >= p[2] for j in front):
            continue
        front.append(k)
        best = p
    hits = [k for k in points if points[k][0] >= 10]
    reason = "target"
    pool = hits
    if not hits:
        reason = "joint improvement over control"
        base = points.get(control)
        pool = [
            k
            for k in front
            if base is not None
            and base != points[k]
            and all(x >= y for x, y in zip(points[k], base, strict=True))
        ]
    choice = (
        min(pool, key=lambda k: (-points[k][1], -points[k][2], -points[k][0], k))
        if pool
        else control
    )
    return dict(
        choice=choice,
        reason=reason if pool else "retain control",
        covered=len(points),
        hits=len(hits),
        pareto=front,
        highest_covered_rp=ordered[0] if ordered else None,
    )


def packet(root: Path, arm: str, cases: list[Row], groups: Row, st: Row, cover: Row) -> Row:
    series: Row = {}
    panels: Row = {}
    evidence: Row = {}
    for order in ORDERS:
        key = f"{arm}/once60/{order}"
        checksum = groups[key]
        receipt = run.read_json(verified(root / "runs" / key / "verified.json", checksum))
        bindings = read_binary(root / "runs" / key / "results.bin", receipt["results_sha256"])
        require(len(bindings) == len(cases), "incomplete native group")
        for cfg, frame in zip(cases, source_frames(root, key, checksum), strict=True):
            cid = cfg["id"]
            proof = dict(
                config_id=cid, trade_hash=frame["trade_hash"], pairs=frame["pair_fingerprint"]
            )
            require(
                frame["id"] == cid
                and bindings[cid] == proof
                and frame["rank_exit_v1"] == cfg["rank_exit_v1"]
                and frame["addition_age_v1"] == cfg["addition_age_v1"],
                "native frame differs from terms",
            )
            prior = st["controls"].get(cid)
            if prior:
                desc = prior["receipts"][order]
                previous = original_frame(Path(desc["path"]), desc["sha256"], cid)
                compare_control(frame, previous, trade_days=not prior["daily_masks"])
            rows = monthly(frame, cover, 24)
            obs = analyze(frame, cover, "D", "once60", fresh=True, additional_review=True)
            end_positions = frame["portfolio_selection"]["end_positions"]
            inventory = open_inventory(end_positions, st["window"][1])
            require(F(inventory["total"]["cost"]) == F(obs["spent"]), "open cost differs")
            series.setdefault(cid, {})[order] = rows
            panels.setdefault(cid, {})[order] = dict(
                money=obs["money"],
                coverage=obs["coverage"],
                spent=obs["spent"],
                open_inventory=inventory,
                stale_cost=obs["stale_cost"],
                stale_positions=obs["stale"],
                global_tp=obs["global_tp"],
                venue_tp=obs["venue_tp"],
                rank=frame["rank_counts"],
            )
            evidence.setdefault(cid, {})[order] = dict(
                **proof,
                group=key,
                receipt_sha256=checksum,
                record=uid(str(root.relative_to(RUNS)), key, cid),
            )
    scores = {k: score(p, 0, 24) for k, p in series.items()}
    exchanges = audit_totals(scores, panels, series, st["records"])
    return dict(
        monthly=series, scores=scores, evidence=evidence, exchanges=exchanges, panels=panels
    )


def get_bin(desc: Row) -> Row:
    data = read_binary(Path(desc["path"]), desc["sha256"])
    if not isinstance(data, dict):
        raise ValueError("expected a packet document")
    return data


def wave_report(
    wave: Path, groups: Row, receipts: list[Row], control_score: Row, control: str
) -> None:
    scores: Row = {}
    evidence: Row = {}
    venue_lines = [
        "| Конфигурация | Порядок | Биржа | BUY | SELL | Месяцы с торговлей / доступные | "
        "Дни с торговлей / доступные |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for ref in receipts:
        part = get_bin(ref)
        require(scores.keys().isdisjoint(part["scores"]), "duplicate setting in wave")
        scores.update(part["scores"])
        evidence.update(part["evidence"])
        for k, orders in part["exchanges"].items():
            for o, venues in orders.items():
                for v in VENUES:
                    a = venues[v]
                    d = scores[k]["orders"][o]["venue_days"][v]
                    venue_lines.append(
                        f"| {k} | {o.upper()} | {v} | {a['buys']} | {a['sells']}"
                        f" | {a['active']}/{a['available']} | {d['active']}/{d['available']} |"
                    )
    require(len(scores) == 256 and len(groups) == 32, "incomplete wave")
    rec = recommend({control: control_score, **scores}, control)
    save_binary(wave / "comparison.bin", dict(packets=receipts, selection=rec, control=control))
    (wave / "EXCHANGE_TRADES.md").write_text(
        "# Сделки по биржам\n\n" + "\n".join(venue_lines) + "\n"
    )
    (wave / "RESULTS.md").write_text(
        "# Двухлетняя матрица GRID\n\n"
        + f"Проверены 256 настроек в обоих порядках цен. Контроль сравнения — `{control}`. "
        f"Цель и месячный охват достигнуты в {sum(s['goal'] for s in scores.values())} из 256. "
        f"Выбор относительно контроля — `{rec['choice']}`.\n\n"
        + "| Конфигурация | RP OHLC, %/месяц | RP OLHC, %/месяц | Удержание, сутки¹ | "
        "Покрытые бирже-месяцы | Минимальная доля активных дней, % |\n"
        "|---|---:|---:|---:|---:|---:|\n"
        + "\n".join(
            f"| {k} | {fmt(s['orders']['ohlc']['pct'])}"
            f" | {fmt(s['orders']['olhc']['pct'])} | {fmt(s['days'])}"
            f" | {s['active']}/{s['possible']} | {fmt(s['day_share'], 100)} |"
            for k, s in scores.items()
        )
        + "\n\n¹ Среднее по вложенному USDT, включая остаток до конца наблюдения. "
        "Показан худший порядок цен.\n"
    )
    files = {
        n: run.sha256(wave / n) for n in ("RESULTS.md", "EXCHANGE_TRADES.md", "comparison.bin")
    }
    pub = freeze(
        wave / "publication.json",
        dict(
            schema="grid-risk-factorial-wave-v1",
            status="VERIFIED",
            study_sha256=run.sha256(wave / "study.json"),
            groups=groups,
            cases=512,
            total_cases=512,
            reused_controls={},
            results_sha256=files["comparison.bin"],
        ),
    )
    freeze(
        wave / "report-receipt.json",
        dict(
            status="VERIFIED",
            publication_sha256=run.sha256(wave / "publication.json"),
            trajectories=512,
            fresh=512,
            reused=0,
            files=files,
        ),
    )
    verify_comparison(wave / "publication.json", pub)
    edition = extend(wave / "publication.json", DEFAULT.parent)
    g = Gallery(DEFAULT, edition=edition.name)
    with closing(g.connect()) as db:
        for k, paths in evidence.items():
            for o, e in paths.items():
                row = db.execute(
                    "select card,pairs from cases where uid=?", (e["record"],)
                ).fetchone()
                require(row is not None and row["pairs"] == 5212, "missing gallery trajectory")
                card = g.blob(db, row["card"])
                require(
                    card["trade_hash"] == e["trade_hash"]
                    and F(card["scopes"]["total"]["stats"]["monthly_rp_pct"])
                    == F(scores[k]["orders"][o]["pct"]),
                    "gallery RP differs from native result",
                )
    freeze(
        wave / "streamlit-publication.json",
        dict(edition=edition.name, publication=descriptor(wave / "publication.json"), cases=512),
    )


def fmt(x: Any, scale: int = 1) -> str:
    return "—" if x is None else f"{float(F(x) * scale):.3f}"


def paired_effects(paths: Row) -> Row:
    """Pair all other factors and both order paths, keeping calendar-block weights shared."""
    effects: Row = {}
    for dim, name in enumerate(("venue_4_minus_3", "lower_1_minus_0", "review_120_minus_60")):
        pairs = []
        for b in BASES:
            for m in MODES:
                if m[dim] != (3, 0, 60)[dim]:
                    continue
                hi = list(m)
                hi[dim] = (4, 1, 120)[dim]
                a, z = configuration(b, *m)["id"], configuration(b, *hi)["id"]
                if a not in paths or z not in paths:
                    continue
                trajectories = []
                for o in ORDERS:
                    left, right = paths[a][o], paths[z][o]
                    pl, pr = max(F(p) for _, p in left), max(F(p) for _, p in right)
                    require(pl > 0 and pr > 0, "undefined peak in contrast")
                    trajectories.append(
                        [
                            float(100 * (F(y[0]) / pr - F(x[0]) / pl))
                            for x, y in zip(left, right, strict=True)
                        ]
                    )
                pairs.append(trajectories)
        require(bool(pairs), "incomplete risk contrast")
        data = np.asarray(pairs)
        avg = data.mean(axis=0)
        effects[name] = dict(
            pairs=len(pairs),
            mean_delta_pp=dict(zip(ORDERS, avg.mean(axis=1).tolist(), strict=True)),
            paired_improvements_both=int((data.mean(axis=2).min(axis=1) > 0).sum()),
            blocks={},
        )
        for block in (3, 6):
            draws = np.random.default_rng(SEED + block).dirichlet(np.ones(24 // block), 65536)
            changes = (draws @ avg.reshape(2, 24 // block, block).mean(axis=2).T).min(axis=1)
            effects[name]["blocks"][str(block)] = dict(
                interval_pp=np.quantile(changes, [0.025, 0.5, 0.975]).tolist(),
                probability_positive=float((changes > 0).mean()),
            )
    return effects


def folded(refs: list[Row], folder: Path, ctrl: str) -> list[Row]:
    folder.mkdir(parents=True, exist_ok=True)
    results = []
    for n in FOLDS:
        ranks: Row = {}
        prefixes: list[str] = []
        for ref in refs:
            data = get_bin(ref)["monthly"]
            train = {k: {o: p[o][:n] for o in ORDERS} for k, p in data.items()}
            prefixes.append(_digest(train))
            ranks.update({k: score(p, 0, n) for k, p in train.items()})
        rec = recommend(ranks, ctrl)
        path = folder / f"train-{n}.json"
        frozen = freeze(
            path, dict(train=n, prefix_hashes=prefixes, rule=rec, comparison_size=len(ranks))
        )
        winner = frozen["rule"]["choice"]
        test: Row = {}
        for ref in refs:
            data = get_bin(ref)["monthly"]
            for k in {winner, ctrl} & data.keys():
                test[k] = score(data[k], n, n + 3)
        require({winner, ctrl} == test.keys(), "missing walk-forward pair")
        results.append(
            dict(train_months=n, decision=descriptor(path), held_months=3, choice=winner, held=test)
        )
    return results


def final_report(root: Path, st: Row, waves: Iterable[Path]) -> None:
    scores: Row = {}
    paths: Row = {}
    cohorts: Row = {}
    refs = []
    month_labels: list[str] = []
    for w in waves:
        pub = run.read_json(w / "publication.json")
        verify_comparison(w / "publication.json", pub)
        for ref in read_binary(w / "comparison.bin", pub["results_sha256"])["packets"]:
            p = get_bin(ref)
            require(scores.keys().isdisjoint(p["scores"]), "cross-wave duplicate")
            scores.update(p["scores"])
            paths.update(money_paths(p["monthly"]))
            if not month_labels:
                month_labels = [m["month"] for m in next(iter(p["monthly"].values()))["ohlc"]]
            refs.append(ref)
        cohorts[w.name] = descriptor(w / "streamlit-publication.json")
    target = len(st["design"])
    permitted = {
        SELECTED_SCHEMA: (512,),
        "grid-risk-factorial-bounded-v1": (256, 512),
    }.get(st["schema"], (4096,))
    require(
        target in permitted
        and len(scores) == target == len(refs) * 16
        and set(scores) == {c[-1] for c in st["design"]},
        "incomplete factorial",
    )
    ctrl = st["control"]
    rec = recommend(scores, ctrl)
    historical_study = parent_data(PARENT, PARENT_SHA)[1]
    archived, covered = archive_panel(historical_study)
    recent = parent_data(GRACE, GRACE_SHA)[1]
    for k, pair in money_paths(recent["monthly"]).items():
        require(k not in archived or archived[k] == pair, "historical comparison conflict")
        archived[k] = pair
        if recent["scores"][k]["active"] == 150:
            covered.add(k)
    preceding = archive_summary(archived, covered)
    require(preceding == recent["archive"], "historical cohort or champion changed")
    for k, pair in paths.items():
        if k in archived:
            require(archived[k] == pair, "changed archive identity")
            require((k in covered) == (scores[k]["active"] == 150), "changed archive coverage")
        else:
            archived[k] = pair
        if scores[k]["active"] == 150:
            covered.add(k)
    bias = {
        name: selection_bias(cases)
        for name, cases in (
            ("all", archived),
            ("covered", {k: archived[k] for k in sorted(covered)}),
        )
    }
    save_binary(root / "selection-bias.bin", bias)
    selected = {
        k
        for k in (
            ctrl,
            rec["choice"],
            rec["highest_covered_rp"],
            reference_id((12, 4, 5, 40, 30)),
            reference_id((10, 5, 8, 50, 14)),
        )
        if k is not None
    }
    panels = {}
    for ref in refs:
        data = get_bin(ref)["panels"]
        panels.update({k: data[k] for k in selected & data.keys()})
    bayes = {
        str(b): posterior(
            panels,
            month_labels,
            b,
            seed=SEED,
            references={k: None if k == ctrl else ctrl for k in panels},
        )
        for b in (3, 6)
    }
    effects = paired_effects(paths)
    folds = folded(refs, root / "walk-forward", ctrl)
    result = dict(
        recommendation=rec,
        archive=archive_summary(archived, covered),
        historical=preceding,
        annual_comparison={
            k: historical_study["archive_context"][k] for k in ("annual_pairs", "annual_targets")
        },
        control=ctrl,
        selections={k: scores[k] for k in sorted(selected)},
        paired_effects=effects,
        bayes=bayes,
        folds=folds,
        bias=descriptor(root / "selection-bias.bin"),
        waves=cohorts,
    )
    save_binary(root / "comparison.bin", result)
    best = rec["choice"]
    s = scores[best]
    lines = [
        "# Итоги двухлетнего факторного эксперимента",
        "",
        f"Проверены {target:,} настроек в {2 * target:,} траекториях. "
        f"В каждой — {st['records']:,} записей.",
        f"Полное покрытие у {rec['covered']} настроек. Цели достигли {rec['hits']}.",
        f"Выбран `{best}`. Средний месячный RP от пика spent составил "
        f"{fmt(s['orders']['ohlc']['pct'])}% (OHLC) и {fmt(s['orders']['olhc']['pct'])}% (OLHC). "
        f"Удержание вложенного USDT в худшем сценарии — {fmt(s['days'])} суток. "
        f"Минимальная доля торговых дней — {fmt(s['day_share'], 100)}%.",
        "",
        "| Биржа | BUY OHLC / OLHC | SELL OHLC / OLHC | Активные / доступные месяцы |",
        "|---|---:|---:|---|",
    ]
    for ref in refs:
        d = get_bin(ref)
        if best in d["exchanges"]:
            for v in VENUES:
                a, b = (d["exchanges"][best][o][v] for o in ORDERS)
                lines.append(
                    f"| {v} | {a['buys']} / {b['buys']} | {a['sells']} / {b['sells']}"
                    f" | {a['active']}/{a['available']}, {b['active']}/{b['available']} |"
                )
            break
    lines.extend(
        [
            "",
            "| Сопоставимая двухлетняя группа | Настроек | Достигли 10% |"
            " Лучший RP, OHLC / OLHC, % |",
            "|---|---:|---:|---:|",
        ]
    )
    for label, cohort in (("До эксперимента", preceding), ("С новой матрицей", result["archive"])):
        for key, title in (("all", "все"), ("covered", "полное месячное покрытие")):
            g = cohort[key]
            lines.append(
                f"| {label}, {title} | {g['count']} | {g['hits']} | "
                f"{fmt(g['pct']['ohlc'])} / {fmt(g['pct']['olhc'])} |"
            )
    annual = result["annual_comparison"]
    lines.extend(
        [
            "",
            f"В годовой выборке за ноябрь 2025 — октябрь 2026 цель выполнили "
            f"{annual['annual_targets']} из {annual['annual_pairs']} пар траекторий. "
            "Двухлетние результаты относятся к непрерывному расчёту с ноября 2024.",
            "",
            "| Настройка | RP OHLC / OLHC, % | Удержание, сутки |"
            " Минимальная доля торговых дней, % |",
            "|---|---:|---:|---:|",
        ]
    )
    for k in sorted(selected):
        z = scores[k]
        pct = " / ".join(fmt(z["orders"][o]["pct"]) for o in ORDERS)
        lines.append(f"| {k} | {pct} | {fmt(z['days'])} | {fmt(z['day_share'], 100)} |")
    lines.extend(
        [
            "",
            "| Изменение | Сопоставимых пар | Средняя разница RP в п.п., OHLC / OLHC |",
            "|---|---:|---:|",
        ]
    )
    for name, e in effects.items():
        deltas = e["mean_delta_pp"]
        lines.append(f"| {name} | {e['pairs']} | {deltas['ohlc']:.3f} / {deltas['olhc']:.3f} |")
    lines += [
        "",
        "| Обучение, месяцев | RP выбора за 3 месяца, OHLC / OLHC | RP контроля, OHLC / OLHC |",
        "|---:|---:|---:|",
    ]
    for fold in folds:
        values = [
            " / ".join(fmt(fold["held"][k]["orders"][o]["pct"]) for o in ORDERS)
            for k in (fold["choice"], ctrl)
        ]
        lines.append(f"| {fold['train_months']} | {values[0]} | {values[1]} |")
    lines.extend(
        [
            "",
            "Интервалы для выбранной настройки получены при переподборе весов "
            "календарных блоков общим для обеих траекторий способом. Пик spent зафиксирован "
            "на фактически наблюдённом значении.",
        ]
    )
    for block, estimate in bayes.items():
        z = estimate["rows"][best]
        low, _, high = z["rp_interval_pct"]
        lines.append(
            f"Блок {block} месяца, 95% интервал среднего RP {low:.2f}–{high:.2f}%, "
            f"доля выборок с достижением цели {z['target_draws'] / estimate['draws']:.1%}."
        )
    for name, study_bias in bias.items():
        lines.append(
            f"\nPBO ({name}) — {study_bias['pbo']['pbo']}. Путей — {study_bias['unique']}."
        )
        alias = study_bias["aliases"].get(best, best)
        for order in ORDERS:
            ds = study_bias["dsr"][order]["rows"].get(alias)
            if ds:
                lines.append(
                    f"DSR {order.upper()}, {name}: {fmt(ds['effective'])} "
                    f"(с поправкой на корреляцию), {fmt(ds['raw'])} "
                    "(по числу уникальных путей)."
                )
    lines.append(
        "\nПроверка по четырём следующим кварталам ретроспективна. Для части контрольных "
        "правил этот же период использовался в предыдущих исследованиях."
    )
    lines.append(
        "\nИнтервалы по блокам 3/6 месяцев, DSR, парные эффекты, открытые позиции и ссылки "
        "на биржевые таблицы сохранены в бинарных результатах. "
        "Историческая оценка на двух порядках минутных цен."
    )
    (root / "RESULTS.md").write_text("\n".join(lines) + "\n")
    freeze(
        root / "publication.json",
        dict(
            schema="grid-risk-factorial-final-v1",
            status="VERIFIED",
            configurations=target,
            trajectories=2 * target,
            **(
                dict(
                    requested_configurations=st["requested_configurations"],
                    coverage_of_request=(
                        "complete"
                        if target == st["requested_configurations"]
                        else "verified_complete_waves_only"
                    ),
                )
                if "requested_configurations" in st
                else {}
            ),
            records_per_trajectory=st["records"],
            study=descriptor(root / "study.json"),
            inputs_after=descriptor(root / "final-inputs/input-verification.json"),
            report=descriptor(root / "RESULTS.md"),
            result=descriptor(root / "comparison.bin"),
            waves=cohorts,
        ),
    )
