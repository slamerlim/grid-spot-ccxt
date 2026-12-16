"""Audit and publish the two-year paired LIMIT SELL policy experiment."""

from __future__ import annotations

import os
from collections.abc import Callable
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.results_gallery import uid
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_minute import freeze
from scripts.run_tp_sell_study import trial
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES, compare_control, monthly, read_training, source_frames
from scripts.tp_adaptive_report import fmt, pair_score, ranking, two
from scripts.tp_adaptive_validation import archive_paths, selection_bias
from scripts.tp_fast_bayes import posterior
from scripts.tp_fast_report import original_frame, publish_gallery, signed_episodes
from scripts.tp_minute_report import analyze, coverage, wait_metrics
from scripts.tp_sell_roster import BAYES, POLICIES

Row = dict[str, Any]


def audit(root: Path, st: Row, ledger: Row, cover: Row) -> tuple[Row, Row, Row]:
    bases = st["bases"]
    expected = {trial(b, p) for b in bases for p in POLICIES}
    require(
        len(expected) == 75
        and ledger["study_sha256"] == run.sha256(root / "study.json")
        and ledger["groups"].keys() == ledger["stages"].keys(),
        "different experiment",
    )
    panels: Row = {}
    series: Row = {}
    evidence: Row = {}
    controls = 0
    for key, signature in sorted(ledger["groups"].items()):
        arm, order = key.rsplit("/", 1)
        policy = arm.split("/")[1]
        stage = ledger["stages"][key]
        folder = root / "rounds" / stage["round"]
        batch = run.read_json(folder / "study.json")
        directory = root / "runs" / key
        receipt = run.read_json(verified(directory / "verified.json", signature))
        configs = batch["configs"][arm]
        bind = batch["binding"][arm]
        require(
            batch["study_sha256"] == ledger["study_sha256"]
            and batch["decision"] == run.sha256(folder / "decision.json")
            and receipt["identity"]
            == dict(
                study=run.sha256(folder / "study.json"), scenario=key, first=0, end=len(configs)
            )
            and receipt["records"] == st["records"]
            and receipt["cases"] == stage["count"] == len(configs),
            "mismatched group",
        )
        hashes = read_binary(directory / "results.bin", receipt["results_sha256"])
        ex = receipt["execution"]
        plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
        reference = st["references"][bases[bind[configs[0]["id"]]]["family"] + "/" + order]
        template = run.read_json(verified(Path(reference["path"]), reference["sha256"]))
        expected_plan = dict(
            template,
            configurations=configs,
            output_dir=ex["result_dir"],
            resume=plan["resume"],
            record_tp_sell_wait_v1=True,
        )
        if policy == "keep":
            expected_plan.pop("reprice_sell_on_scope_tp_v1")
            expected_plan["keep_accepted_sell_on_scope_tp_v1"] = True
        elif policy == "once60":
            expected_plan["review_pending_sell_once_after_hour_v1"] = True
        require(
            plan == expected_plan
            and ex["binary_sha256"] == st["binary"]["sha256"]
            and not ex["cancelled"]
            and not ex["resource_error"]
            and ex["exit_code"] == 0
            and set(hashes) == set(bind),
            "unexpected policy, input or execution",
        )
        for cfg, frame in zip(configs, source_frames(root, key, signature), strict=True):
            cid = frame["id"]
            base = bind[cid]
            b = bases[base]
            name = trial(base, policy)
            require(
                name in expected
                and order in ORDERS
                and order not in panels.setdefault(name, {})
                and b["config"] == cfg
                and cfg["id"] == cid
                and hashes[cid]
                == dict(
                    config_id=cid, trade_hash=frame["trade_hash"], pairs=frame["pair_fingerprint"]
                ),
                "unbound result",
            )
            reproduced = False
            if policy == "signal" and (
                b["family"] == "dense"
                or (
                    b["group"] == "main"
                    and cfg["portfolio_selection_v1"]["top_k"] == b["original_k"]
                )
            ):
                origin = b["origin"]
                ref = origin["paths"][order]
                if b["family"] == "dense":
                    stamp, digest = Path(ref["path"]), ref["sha256"]
                else:
                    stamp = Path(origin["root"]) / "runs" / ref["group"] / "verified.json"
                    digest = ref["receipt_sha256"]
                compare_control(frame, original_frame(stamp, digest, origin["id"]))
                reproduced = True
                controls += 1
            values = monthly(frame, cover, 24)
            row = analyze(
                frame,
                cover,
                "D" if plan.get("release_closed_pairs_on_venue_tp_v1") else "A",
                policy,
                fresh=True,
                additional_review=policy == "once60",
            )
            _, episodes = signed_episodes(frame, list(VENUES), *st["window"])
            row.update(record=uid(root.name, key, cid), episode_stats=episodes)
            panels[name][order] = row
            series.setdefault(name, {})[order] = values
            evidence.setdefault(name, {})[order] = dict(
                receipt_sha256=signature, group=key, reproduced=reproduced, **hashes[cid]
            )
    require(
        controls == 8
        and set(panels) == expected
        and all(set(v) == set(ORDERS) for v in panels.values()),
        "missing paired paths or controls",
    )
    for n in range(4):
        training = read_training(root / "rounds" / f"primary{n:02d}")["cases"]
        for k, paths in training.items():
            require(all(series[k][o][:12] == paths[o] for o in ORDERS), "training prefix changed")
    return panels, series, evidence


def walk_forward(
    root: Path,
    series: Row,
    ranker: Callable[[Row], list[str]] = ranking,
    scorer: Callable[[Row, int, int], Row] = pair_score,
) -> list[Row]:
    folder = root / "walk-forward"
    folder.mkdir(exist_ok=True)
    folds = []
    for end in (12, 15, 18, 21):
        prefix = {k: {o: v[o][:end] for o in ORDERS} for k, v in series.items()}
        order = ranker({k: scorer(v, 0, end) for k, v in prefix.items()})
        decision = freeze(
            folder / f"train-{end}.json",
            dict(months=end, prefix_sha256=_digest(prefix), choice=order[0], ranks=order),
        )
        held = {k: scorer(v, end, end + 3) for k, v in series.items()}
        labels = series[order[0]][ORDERS[0]]
        info = dict(
            choice=decision["choice"],
            months=[m["month"] for m in labels[end : end + 3]],
            training_sha256=run.sha256(folder / f"train-{end}.json"),
            scores=held,
        )
        save_binary(folder / f"test-{end}.bin", info)
        folds.append(dict(**info, sha256=run.sha256(folder / f"test-{end}.bin")))
    return folds


def robust_set(scores: Row) -> list[str]:
    points = {
        k: (v["active"], F(v["rp"]), -F(v["days"]), -F(v["concentration"]))
        for k, v in scores.items()
        if v["rp"] is not None
    }
    return sorted(
        k
        for k, p in points.items()
        if not any(
            p != q and all(a >= b for a, b in zip(q, p, strict=True)) for q in points.values()
        )
    )


def money_paths(series: Row) -> Row:
    return {k: {o: [[m["rp"], m["peak"]] for m in v[o]] for o in ORDERS} for k, v in series.items()}


def references(bases: Row) -> dict[str, str | None]:
    return {
        trial(b, p): (None if p == "keep" else trial(b, "keep" if p == "signal" else "signal"))
        for b in bases
        for p in POLICIES
    }


def fmt_name(k: str) -> str:
    return k.replace("|", " · ")


def reports(root: Path, st: Row, panels: Row, series: Row, final: Row, bias: Row) -> None:
    scores = final["scores"]
    winner = final["choice"]
    best = final["highest_rp"]
    full = final["highest_covered_rp"]
    lines = [
        "# Двухлетнее сравнение лимитных SELL при общем TP",
        "",
        "Ноябрь 2024 — октябрь 2026 UTC. Все 5 212 пар, 24 месяца с пустого старта. "
        "Каждая строка рассчитана на одной истории в двух порядках минутных цен, OHLC / OLHC.",
        "",
        "Средний месячный RP равен чистому результату всех закрытий после обеих комиссий, "
        "делённому на 24 и на максимальный одновременный spent. Удержание — интеграл стоимости "
        "открытых покупок по календарному времени, делённый на внесённую стоимость покупок. "
        "Открытый остаток учитывается до конца наблюдения.",
        "",
        f"**По согласованному приоритету** — {fmt_name(winner)}. Средний RP "
        f"{two(scores[winner], 'pct')}%, удержание {two(scores[winner], 'holding')} суток. "
        f"Торговля в {scores[winner]['active']} из 150 доступных бирже-месяцев.",
        "",
        f"Максимальный меньший RP — **{fmt(scores[best]['rp'])}%** у {fmt_name(best)}. "
        "Цели 10% в обоих порядках при полном покрытии достигли "
        f"{sum(v['goal'] for v in scores.values())} из 75.",
    ]
    if full:
        lines += [
            "",
            f"Лидер по RP при полном покрытии — {fmt_name(full)}, {two(scores[full], 'pct')}%.",
        ]
    lines += [
        "",
        "## Эффект перевыставления",
        "",
        "keep сохраняет принятый SELL, при отсутствии заявки выставляет LIMIT по свежей цене. "
        "signal заменяет SELL по свежей цене при каждом новом сигнале TP. once60 дополнительно "
        "даёт одну переоценку через час. Все три правила сначала проверяют исполнение старой "
        "заявки и используют строгое пересечение цены для исполнения новой.",
        "",
        "| Сравнение | Повысился RP в обоих порядках, баз из 25 | Сократилось удержание в обоих |",
        "|---|---:|---:|",
    ]
    for p, q in (("keep", "signal"), ("signal", "once60"), ("keep", "once60")):
        pairs = [
            (scores[trial(b, p)]["orders"], scores[trial(b, q)]["orders"]) for b in st["bases"]
        ]
        better = sum(all(F(z[o]["pct"]) > F(a[o]["pct"]) for o in ORDERS) for a, z in pairs)
        faster = sum(all(F(z[o]["holding"]) < F(a[o]["holding"]) for o in ORDERS) for a, z in pairs)
        lines.append(f"| {p} → {q} | {better} | {faster} |")
    lines += [
        "",
        "### Что изменилось у каждой базы",
        "",
        "Значения показывают изменение среднего RP в процентных пунктах, OHLC / OLHC. "
        "При равных результатах сохраняем более простое правило.",
        "",
        "| База | На сигнале минус keep | Через час минус на сигнале | "
        "95% интервал меньшего эффекта часовой замены, блок 3 мес. |",
        "|---|---:|---:|---:|",
    ]
    for base in st["bases"]:
        keep, signal, hour = [scores[trial(base, p)]["orders"] for p in POLICIES]
        first = " / ".join(fmt(F(signal[o]["pct"]) - F(keep[o]["pct"])) for o in ORDERS)
        later = " / ".join(fmt(F(hour[o]["pct"]) - F(signal[o]["pct"])) for o in ORDERS)
        ci = final["bayes"]["3"]["rows"][trial(base, "once60")]["delta_interval_pp"]
        lines.append(f"| {fmt_name(base)} | {first} | {later} | {fmt(ci[0])} … {fmt(ci[-1])} |")
    lines += [
        "",
        "### Размер защитного топа",
        "",
        "Меняем только число мест в топе, правило SELL и параметры TP фиксированы.",
        "",
        "| База и правило | Исходный топ | Изменённый топ | Изменение RP, п.п. | "
        "Изменение удержания, суток | Изменение охвата |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for base, definition in st["bases"].items():
        if definition["group"] != "main":
            continue
        k = definition["config"]["portfolio_selection_v1"]["top_k"]
        if k == definition["original_k"]:
            continue
        parent = definition["family"] + "|" + definition["origin"]["id"]
        for policy in POLICIES:
            before, after = scores[trial(parent, policy)], scores[trial(base, policy)]
            differences = [
                " / ".join(
                    fmt(F(after["orders"][o][metric]) - F(before["orders"][o][metric]))
                    for o in ORDERS
                )
                for metric in ("pct", "holding")
            ]
            lines.append(
                f"| {fmt_name(trial(base, policy))} | {definition['original_k']} | {k} | "
                + " | ".join(differences)
                + f" | {after['active'] - before['active']:+d} |"
            )
    lines += [
        "",
        "## Все сочетания",
        "",
        "| База и SELL | Средний RP, % | Удержание средств, суток | Бирже-месяцы, минимум | "
        "Макс. доля биржи по стоимости × время, % | Биржевые TP | Глобальные TP |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for k in final["ranks"]:
        sc = scores[k]

        def counts(field: str, paths: Row = panels[k]) -> str:
            return " / ".join(str(paths[o][field]) for o in ORDERS)

        lines.append(
            f"| {fmt_name(k)} | {two(sc, 'pct')} | {two(sc, 'holding')} | {sc['active']}/150 | "
            f"{two(sc, 'concentration')} | {counts('venue_tp')} | {counts('global_tp')} |"
        )
    lines += [
        "",
        "## Проверка устойчивости",
        "",
        f"На границе Парето {len(final['pareto'])} вариантов по четырём наблюдаемым критериям. "
        "Берём меньшие RP и охват, большие длительность удержания и концентрацию из двух путей.",
        "",
        "| Следующий квартал | Выбор по прошлому | Средний RP, % OHLC / OLHC | Покрытие |",
        "|---|---|---:|---:|",
    ]
    for fold in final["folds"]:
        k = fold["choice"]
        v = fold["scores"][k]
        lines.append(
            f"| {fold['months'][0]} … {fold['months'][-1]} | {fmt_name(k)} | "
            f"{two(v, 'pct')} | {v['active']}/{v['possible']} |"
        )
    for b, result in final["bayes"].items():
        r = result["rows"][winner]
        lo, _, hi = r["rp_interval_pct"]
        lines += [
            "",
            f"Календарный блок {b} мес. Двусторонний 95% интервал меньшего RP "
            f"{fmt(lo)}…{fmt(hi)}%. Доля выборок с RP ≥10% в обоих порядках "
            f"{fmt(100 * r['target_draws'] / result['draws'])}%. Пик spent фиксирован.",
        ]
    for tag, d in bias.items():
        key = d["aliases"][winner]
        ds = [d["dsr"][o]["rows"].get(key, {}).get("effective") for o in ORDERS]
        lines += [
            "",
            f"{tag} — {d['raw']} испытаний, {d['unique']} различных финансовых траекторий. "
            f"PBO {fmt(100 * d['pbo']['pbo'])}%. DSR победителя, OHLC / OLHC — "
            + " / ".join(fmt(None if x is None else x * 100) for x in ds)
            + "%.",
        ]
    hist = final["archive"]
    lines += [
        "",
        f"Для {hist['paired']} архивных двухлетних сочетаний рассчитан тот же средний RP. "
        f"Максимальный меньший RP {fmt(hist['best_pct'])}% у {fmt_name(hist['best'])}. "
        f"При полном покрытии {fmt(hist['best_covered_pct'])}% у {fmt_name(hist['best_covered'])}.",
        "",
        "Кварталы принадлежат одному известному историческому периоду. Повторные расчёты "
        "на тех же ценах уточняют сравнение стратегий. Байесовские интервалы и проверки "
        "множественного отбора описывают неопределённость этой выборки.",
        "",
        "[Сделки и сигналы по биржам](EXCHANGE_TRADES.md) · "
        "[Точные итоги, месяцы и сравнения](comparison.bin)",
    ]
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    venue_lines = [
        "# Торговля по каждой бирже",
        "",
        "Помесячные BUY, SELL, RP и покрытие каждой траектории сохранены в comparison.bin. "
        "Месяц активен при одном BUY или SELL. В знаменатель входят месяцы с котировками.",
        "",
        "| Настройка | Порядок | Биржа | Активные / с данными | BUY | SELL | Биржевые TP | "
        "Открытых выходов | Медиана выхода, мин | Ожидание SELL, мин на USDT |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in final["ranks"]:
        for o in ORDERS:
            for v in VENUES:
                row = panels[k][o]
                ex, ep = row["venues"][v], row["episode_stats"][v]
                wait = wait_metrics(row["wait"]["venues"][v])
                venue_lines.append(
                    f"| {fmt_name(k)} | {o.upper()} | {v} | {ex['active']}/{ex['available']} | "
                    f"{ex['buys']} | {ex['sells']} | {ep['signals']} | {ep['unfinished']} | "
                    f"{fmt(ep['median_minutes'])} | {fmt(wait['filled_minutes'])} |"
                )
    venue_lines += [
        "",
        "## Сделки победителя по месяцам",
        "",
        "| Месяц | Биржа | Исходных минутных записей | BUY OHLC / OLHC | SELL OHLC / OLHC |",
        "|---|---|---:|---:|---:|",
    ]
    for a, b in zip(series[winner]["ohlc"], series[winner]["olhc"], strict=True):
        for j, v in enumerate(VENUES):
            venue_lines.append(
                f"| {a['month']} | {v} | {a['records'][j]} | "
                f"{a['buys'][j]} / {b['buys'][j]} | {a['sells'][j]} / {b['sells'][j]} |"
            )
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(venue_lines) + "\n")


def publish(root: Path) -> None:
    st = run.read_json(root / "study.json")
    ledger = run.read_json(root / "runs-verified.json")
    cover = coverage()
    panels, series, evidence = audit(root, st, ledger, cover)
    folds = walk_forward(root, series)
    scores = {k: pair_score(v, 0, 24) for k, v in series.items()}
    ranks = ranking(scores)
    require(
        all(s["rp"] is not None and s["possible"] == 150 for s in scores.values()),
        "undefined full-period result",
    )
    for k, sc in scores.items():
        for o in ORDERS:
            a, b = sc["orders"][o], panels[k][o]
            require(
                F(a["pct"]) == F(b["money"]["pct"]) and a["active"] == b["coverage"],
                "rebuilt portfolio RP or venue coverage differs",
            )
    full = [k for k in ranks if scores[k]["active"] == 150]

    def best(keys: list[str]) -> str:
        return min(keys, key=lambda k: (-F(scores[k]["rp"]), k))

    parents = references(st["bases"])
    bayes = {str(n): posterior(panels, cover["months"], n, references=parents) for n in (3, 6)}
    local = money_paths(series)
    old, archive = archive_paths()
    previous = read_binary(BAYES / "comparison.bin", st["parent_comparison_sha256"])
    old_new = {f"{BAYES.name}|{k}": v for k, v in money_paths(previous["monthly"]).items()}
    trades = archive.pop("archive_trades")
    archive_rp = {k: min(F(t[o]["pct"]) for o in ORDERS) for k, t in trades.items()}
    coverage_counts = {k: min(t[o]["active"] for o in ORDERS) for k, t in trades.items()}
    for k, v in previous["scores"].items():
        label = f"{BAYES.name}|{k}"
        archive_rp[label] = F(v["rp"])
        coverage_counts[label] = v["active"]
    prior = {**old, **old_new}
    require(
        len(prior) == len(archive_rp) == 3968
        and len({**prior, **local}) == 4043
        and archive["edition"] == st["archive"],
        "archive count or edition changed",
    )
    ordered = sorted(archive_rp, key=lambda k: (-archive_rp[k], k))
    covered = next(k for k in ordered if coverage_counts[k] == 150)
    archive.update(
        paired=len(prior),
        best=ordered[0],
        best_pct=str(archive_rp[ordered[0]]),
        best_covered=covered,
        best_covered_pct=str(archive_rp[covered]),
        scores={k: [str(archive_rp[k]), coverage_counts[k]] for k in ordered},
        historical_trades_sha256=previous["archive"]["trades_sha256"],
        historical_source=str(BAYES),
        previous_publication=st["parents"][BAYES.name],
    )
    bias = {"local": selection_bias(local), "archive_and_local": selection_bias({**prior, **local})}
    diag = root / "diagnostics"
    diag.mkdir(exist_ok=True)
    save_binary(diag / "selection-bias.bin", bias)
    final = dict(
        schema="grid-sell-policy-comparison-v1",
        study_sha256=ledger["study_sha256"],
        trajectory_receipts=run.sha256(root / "runs-verified.json"),
        validation_sha256=run.sha256(root / "analysis-validation.json"),
        scores=scores,
        ranks=ranks,
        choice=ranks[0],
        highest_rp=best(ranks),
        highest_covered_rp=best(full) if full else None,
        pareto=robust_set(scores),
        months=cover["months"],
        venues=list(VENUES),
        bases=st["bases"],
        monthly=series,
        panels=panels,
        evidence=evidence,
        folds=folds,
        bayes=bayes,
        archive=archive,
        heldout_year={k: pair_score(v, 12, 24) for k, v in series.items()},
        bias_sha256=run.sha256(diag / "selection-bias.bin"),
    )
    save_binary(root / "comparison.bin", final)
    results = root / "results.bin"
    if not results.exists():
        os.link(root / "comparison.bin", results)
    verified(results, run.sha256(root / "comparison.bin"))
    reports(root, st, panels, series, final, bias)
    files = {
        n: run.sha256(root / n) for n in ("RESULTS.md", "EXCHANGE_TRADES.md", "comparison.bin")
    }
    pub = root / "publication.json"
    freeze(
        pub,
        dict(
            schema="grid-sell-policy-results-v1",
            status="VERIFIED",
            cases=150,
            total_cases=150,
            reused_controls={},
            groups=ledger["groups"],
            study_sha256=ledger["study_sha256"],
            results_sha256=files["comparison.bin"],
            validation_sha256=final["validation_sha256"],
        ),
    )
    freeze(
        root / "report-receipt.json",
        dict(
            status="VERIFIED",
            publication_sha256=run.sha256(pub),
            trajectories=150,
            fresh=150,
            reused=0,
            files=files,
        ),
    )
    publish_gallery(root, panels)
