"""Publish the constant-strategy decision, historical diagnostics and exact two-year results."""

from __future__ import annotations

import os
from collections.abc import Callable
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_gallery import uid
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_tp_adaptive import CONTROLS, SEED, config
from scripts.run_tp_minute import freeze
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_model import POINTS, predict
from scripts.tp_adaptive_panel import (
    VENUES,
    compare_control,
    monthly,
    old_control,
    outcome,
    read_training,
    source_frames,
)
from scripts.tp_adaptive_validation import archive_paths, selection_bias
from scripts.tp_fast_bayes import posterior
from scripts.tp_fast_report import publish_gallery, signed_episodes
from scripts.tp_minute_report import analyze, coverage

Row = dict[str, Any]


def pair_score(paths: Row, start: int, end: int, *, holding_only: bool = False) -> Row:
    a, b = (outcome(paths[o][start:end], holding_only=holding_only) for o in ORDERS)
    require(a["possible"] == b["possible"], "price-order market rosters differ")
    fields = ("pct", "holding") if holding_only else ("pct", "holding", "concentration")
    defined = all(v[k] is not None for v in (a, b) for k in fields)
    return dict(
        orders=dict(zip(ORDERS, (a, b), strict=True)),
        possible=a["possible"],
        active=min(a["active"], b["active"]),
        rp=str(min(F(a["pct"]), F(b["pct"]))) if defined else None,
        days=str(max(F(a["holding"]), F(b["holding"]))) if defined else None,
        **(
            {}
            if holding_only
            else {
                "concentration": str(max(F(a["concentration"]), F(b["concentration"])))
                if defined
                else None
            }
        ),
        goal=defined
        and min(F(a["pct"]), F(b["pct"])) >= 10
        and a["possible"] == a["active"] == b["active"],
    )


def ranking(scores: Row) -> list[str]:
    return sorted(
        scores,
        key=lambda k: (
            not scores[k]["goal"],
            -scores[k]["active"],
            scores[k]["days"] is None,
            F(scores[k]["days"] or 0),
            F(scores[k]["concentration"] or 0),
            -F(scores[k]["rp"] or 0),
            k,
        ),
    )


def wf_predict(training: Row, end: int) -> Row:
    require(
        end in (12, 15, 18, 21)
        and all(len(seq) == end for paths in training.values() for seq in paths.values()),
        "future data supplied to walk-forward fit",
    )
    summaries = {k: pair_score(path, 0, end) for k, path in training.items()}
    order = ranking(summaries)
    labels, idx, _, _, latent, _, length = predict(training, end, SEED + 100 + end)
    ranges = np.quantile(latent[:, idx].min(axis=2), [0.025, 0.5, 0.975], axis=0)
    return dict(
        train_months=end,
        next_months=3,
        ranking=order,
        choice=order[0],
        scores=summaries,
        seed=SEED + 100 + end,
        kernel_length=length,
        objectives=[
            "monthly_closed_RP_percent",
            "negative_holding_days",
            "negative_venue_capital_time_percent",
        ],
        forecast_kind="latent time-average objectives conditional on training peak",
        gp_quantiles={cid: ranges[:, j, :].tolist() for j, cid in enumerate(labels)},
    )


def walk_forward(root: Path, training: Row, release: Callable[[int], Row]) -> tuple[list[Row], Row]:
    out = root / "walk-forward"
    out.mkdir(exist_ok=True)
    results = []
    for end in (12, 15, 18, 21):
        pred = wf_predict(training, end)
        file = out / f"train-{end:02d}.bin"
        save_binary(file, pred)
        history = release(end + 3)
        require(
            set(history) == set(training)
            and all(
                history[k][o][:end] == training[k][o] and len(history[k][o]) == end + 3
                for k in training
                for o in ORDERS
            ),
            "released quarter differs from committed training prefix",
        )
        held = {cid: pair_score(paths, end, end + 3) for cid, paths in history.items()}
        result = dict(
            train_sha256=run.sha256(file),
            from_month=next(iter(history.values()))[ORDERS[0]][end]["month"],
            to_month=next(iter(history.values()))[ORDERS[0]][end + 2]["month"],
            frozen_choice=pred["choice"],
            scores=held,
        )
        path = out / f"test-{end:02d}.bin"
        save_binary(path, result)
        results.append(dict(**result, sha256=run.sha256(path)))
        training = history
    return results, training


def fmt(v: Any, places: int = 2) -> str:
    return "—" if v is None else f"{float(F(v)):.{places}f}".replace(".", ",")


def two(row: Row, metric: str) -> str:
    return " / ".join(fmt(row["orders"][o][metric]) for o in ORDERS)


def card(v: Row, order: str) -> str:
    return f"[{order.upper()}](http://127.0.0.1:8888/module1/backtesting/?record={v['record']})"


def publish(root: Path) -> None:
    pub = run.read_json(root / "publication.json")
    st = run.read_json(root / "study.json")
    roster = run.read_json(root / "roster.json")
    require(
        pub["roster_sha256"] == run.sha256(root / "roster.json")
        and pub["study_sha256"] == run.sha256(root / "study.json"),
        "unbound final roster",
    )
    allowed = {config(tuple(x))["id"] for x in roster["new"] + roster["controls"]}
    require(
        len(allowed) == 22 and len(roster["new"]) == 16,
        "wrong number of independent configurations",
    )
    panels: Row = {}
    history: Row = {}
    evidence: Row = {}
    sources: Row = {}
    cover = coverage()
    for n in range(8):
        prefix = read_training(root / "rounds" / f"{n:02d}")["cases"]
        require(not history.keys() & prefix.keys(), "repeated training configurations")
        history.update(prefix)
    require(set(history) == allowed, "incomplete first-year projections")

    def release(month_count: int) -> Row:
        next_period: Row = {}
        for group, signature in sorted(pub["groups"].items()):
            order = group.rsplit("/", 1)[1]
            for f in source_frames(root, group, signature):
                next_period.setdefault(f["id"], {})[order] = monthly(f, cover, month_count)
        return next_period

    folds, history = walk_forward(root, history, release)
    source_count = 0
    for key, sha in sorted(pub["groups"].items()):
        order = key.rsplit("/", 1)[1]
        round_id = 0 if key.startswith("control") else int(key[5:7])
        frozen = root / "rounds" / f"{round_id:02d}" / "study.json"
        receipt = run.read_json(root / "runs" / key / "verified.json")
        require(
            receipt["identity"]["study"] == run.sha256(frozen), "replay bound to different round"
        )
        for frame in source_frames(root, key, sha):
            cid = frame["id"]
            point = POINTS[cid]
            require(
                cid in allowed and order not in panels.setdefault(cid, {}),
                "unexpected financial trajectory",
            )
            if point in CONTROLS:
                compare_control(frame, old_control(point, order))
                source_count += 1
            row = analyze(frame, cover, "D", "signal", fresh=True)
            _, metrics = signed_episodes(frame, list(VENUES), *st["window"])
            row.update(record=uid(root.name, key, cid), episode_stats=metrics)
            panels.setdefault(cid, {})[order] = row
            evidence[cid] = (
                "technical_control_replay" if point in CONTROLS else "new_retrospective_experiment"
            )
            sources.setdefault(cid, {})[order] = dict(
                group=key,
                receipt_sha256=sha,
                trade_hash=frame["trade_hash"],
                pairs=frame["pair_fingerprint"],
            )
    require(
        source_count == 12
        and set(history) == allowed
        and all(set(v) == set(ORDERS) for v in history.values()),
        "incomplete validation",
    )
    scores = {cid: pair_score(paths, 0, 24) for cid, paths in history.items()}
    heldout_year = {cid: pair_score(paths, 12, 24) for cid, paths in history.items()}
    ranks = ranking(scores)
    winner = ranks[0]
    full = [k for k in ranks if scores[k]["active"] == scores[k]["possible"]]
    best = max(full or ranks, key=lambda cid: F(scores[cid]["rp"]))
    refs: dict[str, str | None] = {}
    for k in panels:
        x = POINTS[k]
        # Parameter-space distance only. Equal distances use lexicographic point order.
        controls = sorted(
            CONTROLS,
            key=lambda c: (
                sum(((a - b) // step) ** 2 for a, b, step in zip(x, c, (1, 5, 1, 1), strict=True)),
                c,
            ),
        )
        refs[k] = None if x in CONTROLS else config(controls[0])["id"]
    sensitivity = {str(b): posterior(panels, cover["months"], b, references=refs) for b in (3, 6)}
    contrasts: list[Row] = []
    for a in sorted(panels):
        for b in sorted(panels):
            axes = [j for j in range(4) if POINTS[a][j] != POINTS[b][j]]
            if len(axes) != 1 or POINTS[a][axes[0]] >= POINTS[b][axes[0]]:
                continue
            diffs = {
                o: {
                    v: str(F(scores[b]["orders"][o][v]) - F(scores[a]["orders"][o][v]))
                    for v in ("pct", "holding", "concentration")
                }
                for o in ORDERS
            }
            contrasts.append(dict(axis=axes[0], start=a, end=b, differences=diffs))
    local = {
        k: {o: [[m["rp"], m["peak"]] for m in v[o]] for o in ORDERS} for k, v in history.items()
    }
    original, archive = archive_paths()
    broad = {**original, **local}
    require(len(broad) == len(original) + len(local), "trial identities overlap")
    tests = {"local": selection_bias(local), "archive_and_local": selection_bias(broad)}
    folder = root / "diagnostics"
    folder.mkdir(exist_ok=True)
    save_binary(folder / "selection-bias.bin", tests)
    archival_trades = archive.pop("archive_trades")
    save_binary(folder / "historical-venue-trades.bin", archival_trades)
    archive["trades_sha256"] = run.sha256(folder / "historical-venue-trades.bin")
    from scripts.run_global_tp_release import read_binary
    from scripts.run_tp_adaptive import PARENT, PARENT_SHA

    parent_report = run.read_json(PARENT / "report-receipt.json")
    require(parent_report["publication_sha256"] == PARENT_SHA, "unbound parent analysis")
    parent_comparison = read_binary(
        PARENT / "comparison.bin", parent_report["files"]["comparison.bin"]
    )
    prior = read_binary(
        PARENT / "historical-comparison.bin", parent_comparison["archive"]["sha256"]
    )
    require(
        prior["trajectories"] + 16 == archive["trajectory_count"]
        and prior["studies"] + 1 == archive["studies"]
        and prior["edition"] == parent_comparison["archive"]["edition"],
        "historical archive lineage changed",
    )
    archive["other_best"] = {
        cohort: row
        for cohort, row in prior["best_by_window_roster"].items()
        if not cohort.startswith("2024-11-01 — 2026-10-31")
    }

    def archived_rp(k: str) -> F:
        return min(F(archival_trades[k][o]["pct"]) for o in ORDERS)

    active_archive = [
        k for k in original if all(archival_trades[k][o]["active"] == 150 for o in ORDERS)
    ]
    archive["best_by_robust_rp"] = max(original, key=archived_rp)
    archive["covered"] = len(active_archive)
    archive["best_covered"] = max(active_archive, key=archived_rp) if active_archive else None
    archive["best_covered_pct"] = (
        str(archived_rp(archive["best_covered"])) if active_archive else None
    )
    archive["best_by_robust_rp_pct"] = {
        o: archival_trades[archive["best_by_robust_rp"]][o]["pct"] for o in ORDERS
    }
    save_binary(
        root / "comparison.bin",
        dict(
            schema="grid-adaptive-portfolio-comparison-v1",
            publication_sha256=run.sha256(root / "publication.json"),
            election="one constant configuration",
            constant=winner,
            most_profitable_covered=best,
            training_choice=folds[0]["frozen_choice"],
            ranks=ranks,
            heldout_year=heldout_year,
            scores=scores,
            monthly=history,
            cards=panels,
            archive=archive,
            bayes=sensitivity,
            folds=folds,
            evidence=evidence,
            matched_single_parameter_changes=contrasts,
            sources=sources,
            venue_order=list(VENUES),
            bias_sha256=run.sha256(folder / "selection-bias.bin"),
        ),
    )
    lines = [
        "# Два года торговли с защищёнными местами для бирж",
        "",
        (
            f"По согласованным критериям лидирует фиксированная конфигурация `{winner}`. Средний "
            f"месячный RP составляет **{two(scores[winner], 'pct')}%** в порядках OHLC / OLHC. "
            f"Среднее удержание вложенной единицы — {two(scores[winner], 'holding')} суток, "
            f"активность — {scores[winner]['active']} из {scores[winner]['possible']} доступных "
            "бирже-месяцев."
        ),
        "",
        (
            "Цель 10% в обоих порядках и полное покрытие достигнуты у "
            f"{sum(s['goal'] for s in scores.values())} из {len(scores)} конфигураций. "
            f"Максимальный меньший RP при полном покрытии у `{best}` — "
            f"{two(scores[best], 'pct')}%."
        )
        if full
        else "Полного покрытия не достигла ни одна конфигурация.",
        "",
        (
            "Период с 1 ноября 2024 по 31 октября 2026 UTC. Все 5 212 пар семи бирж с "
            "подтверждёнными правилами. Каждая из 44 траекторий прочитала 2 849 453 500 записей. "
            "Для шести технических контролей сверены все прежние поля и хеши сделок. Остальные "
            "16 вариантов выбраны последовательно из сетки 81 по первому году. Оба года "
            "использовались в прошлых исследованиях, поэтому проверка ретроспективная."
        ),
        "",
        (
            "Средний RP равен 100 × суммарный результат закрытий после комиссий покупки и "
            "продажи / число месяцев / максимальный одновременный spent за окно. Удержание равно "
            "сумме spent × время по всем биржам, делённой на стоимость новых покупок и входящих "
            "в окно позиций. Концентрация показывает наибольшую долю биржи в суммарном времени "
            "использования средств."
        ),
        "",
        (
            "| Топ / глубина / TP монеты / TP биржи | RP в месяц, % | Удержание, суток | Доля "
            "крупнейшей биржи, % | Активные бирже-месяцы | Запись |"
        ),
        "|---|---:|---:|---:|---:|---|",
    ]
    for cid in ranks:
        q = scores[cid]
        p = panels[cid]
        lines.append(
            f"| {' / '.join(map(str, POINTS[cid]))} | {two(q, 'pct')} | {two(q, 'holding')} | "
            f"{two(q, 'concentration')} | {q['active']}/{q['possible']} | "
            f"{card(p['ohlc'], 'ohlc')} · {card(p['olhc'], 'olhc')} |"
        )
    lines += [
        "",
        "## Сравнения с изменением одного параметра",
        "",
        "Для каждой пары настроек остальные три параметра совпадают. "
        "Таблица показывает число сравнений, в которых увеличение параметра "
        "повысило RP одновременно в обоих порядках цен.",
        "",
        "| Параметр | Всего сравнений | Рост RP в обоих порядках | "
        "Рост RP и сокращение удержания в обоих порядках |",
        "|---|---:|---:|---:|",
    ]
    for axis, title in enumerate(("Топ монет", "Глубина BUY", "TP монеты", "TP биржи")):
        change = [d["differences"] for d in contrasts if d["axis"] == axis]
        wins = [d for d in change if all(F(d[o]["pct"]) > 0 for o in ORDERS)]
        faster = sum(all(F(d[o]["holding"]) < 0 for o in ORDERS) for d in wins)
        lines.append(f"| {title} | {len(change)} | {len(wins)} | {faster} |")
    first_choice = folds[0]["frozen_choice"]
    lines += [
        "",
        "Постоянный выбор, зафиксированный по первому году, — "
        f"`{first_choice}`. Со своей переходящей позицией во втором году он дал "
        f"{two(heldout_year[first_choice], 'pct')}% в среднем за месяц при охвате "
        f"{heldout_year[first_choice]['active']}/{heldout_year[first_choice]['possible']}.",
    ]
    end_positions = panels[winner]
    lines += [
        "",
        "У постоянной конфигурации на конец периода осталось "
        + " / ".join(str(end_positions[o]["open"]) for o in ORDERS)
        + " открытых позиций. С последней ценой раньше заключительной минуты — "
        + " / ".join(str(end_positions[o]["stale"]) for o in ORDERS)
        + ". "
        + "Доля этих позиций в конечном spent составляет "
        + " / ".join(
            fmt(100 * F(end_positions[o]["stale_cost"]) / F(end_positions[o]["spent"]))
            if F(end_positions[o]["spent"])
            else "—"
            for o in ORDERS
        )
        + "%.",
    ]
    lines += [
        "",
        "## Хронологическая проверка",
        "",
        (
            "Рейтинг каждого квартала зафиксирован по предшествующим месяцам. Для постоянного "
            "выбора по первому году отдельно приведены результаты той же конфигурации в каждом "
            "следующем квартале. Позиции переходят через границы окон."
        ),
        "",
        (
            "| Квартал | Выбор по предшествующей истории | Проверочный RP, % | RP постоянного "
            "выбора первого года, % |"
        ),
        "|---|---|---:|---:|",
    ]
    for fold in folds:
        k = fold["frozen_choice"]
        lines.append(
            f"| {fold['from_month']} — {fold['to_month']} | {k} | "
            f"{two(fold['scores'][k], 'pct')} | "
            f"{two(fold['scores'][folds[0]['frozen_choice']], 'pct')} |"
        )
    lines += [
        "",
        "## Устойчивость результата",
        "",
        (
            f"В архиве {archive['studies']} исследований и {archive['trajectory_count']} "
            f"траекторий. Сопоставимы {archive['paired']} двухлетних пар порядков на тех же "
            f"входах. Максимум архива по меньшему RP у `{archive['best_by_robust_rp']}`, "
            f"{fmt(archive['best_by_robust_rp_pct']['ohlc'])} / "
            f"{fmt(archive['best_by_robust_rp_pct']['olhc'])}%."
        ),
        "",
        (
            "| Поиск | Испытаний до / после объединения одинаковых результатов | PBO, % | "
            "Эффективное число испытаний OHLC / OLHC | DSR выбранного, % OHLC / OLHC |"
        ),
        "|---|---:|---:|---:|---:|",
    ]
    for kind, diagnostic in tests.items():
        code = diagnostic["aliases"][winner]
        ds = diagnostic["dsr"]
        d = [ds[o]["rows"].get(code, {}) for o in ORDERS]
        pct_d = " / ".join(
            fmt(x["effective"] * 100) if x.get("effective") is not None else "—" for x in d
        )
        lines.append(
            f"| {kind} | {diagnostic['raw']} / {diagnostic['unique']} | "
            f"{fmt(diagnostic['pbo']['pbo'] * 100)} | {fmt(ds['ohlc']['effective_trials'])} / "
            f"{fmt(ds['olhc']['effective_trials'])} | {pct_d} |"
        )
    lines += [
        "",
        (
            "PBO измеряет, как часто победитель по меньшему RP на половине кварталов опускается "
            "ниже медианы на остальных. Учтены все 70 разбиений восьми кварталов. Равенство "
            "медиане получает вес ½. Для DSR использованы 24 месячных результата закрытий, "
            "единый пик spent в каждом порядке, нулевая ставка, асимметрия и четвёртый "
            "стандартизованный момент с поправкой "
            "на перебор. Полные результаты c фактическим и эффективным числом испытаний "
            "сохранены в бинарном отчёте."
        ),
        "",
        (
            "| Длина общего календарного блока | 95% интервал меньшего RP, % | Вероятность ≥10% "
            "в обоих порядках при наблюдавшемся пике |"
        ),
        "|---:|---:|---:|",
    ]
    for b, posterior_result in sensitivity.items():
        y = posterior_result["rows"][winner]
        ci = y["rp_interval_pct"]
        lines.append(
            f"| {b} мес. | {fmt(ci[0])} … {fmt(ci[-1])} | "
            f"{fmt(100 * y['target_draws'] / posterior_result['draws'])}% |"
        )
    lines += [
        "",
        (
            "Оба порядка используют одни и те же 24 месяца ценовой истории. Неопределённость "
            "оценки будущего риска велика при восьми календарных кварталах."
        ),
        "",
        (
            "[Сделки по биржам и месяцам](EXCHANGE_TRADES.md) · [Точные "
            "результаты](comparison.bin) · [Аудит отбора](diagnostics/selection-bias.bin)"
        ),
    ]
    lines += [
        "",
        "В архиве полное покрытие во всех 150 бирже-месяцах в обоих порядках было "
        + f"у {archive['covered']} сочетаний. Лучший меньший RP среди них — "
        + fmt(archive["best_covered_pct"])
        + "%.",
    ]
    for cohort, k in archive["other_best"].items():
        lines.append(f"- {cohort}, лучший меньший средний RP {fmt(k['rp_floor'])}% у `{k['id']}`.")
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    venue_lines = [
        "# Сделки и фактическое покрытие",
        "",
        (
            f"Постоянная конфигурация `{winner}`. Порядок в каждой паре значений — OHLC / OLHC. "
            "Бирже-месяц входит в знаменатель при наличии хотя бы одной исходной записи."
        ),
        "",
        "| Биржа | Месяцев с данными | Месяцев с торговлей | BUY | SELL | Доля spent × время, % |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    p = history[winner]
    for j, v in enumerate(VENUES):
        values = []
        for o in ORDERS:
            seq = p[o]
            area = sum(F(m["cost_ms"][j]) for m in seq)
            values.append(
                [
                    sum(m["buys"][j] + m["sells"][j] > 0 for m in seq),
                    sum(m["buys"][j] for m in seq),
                    sum(m["sells"][j] for m in seq),
                    fmt(100 * area / sum(F(x) for m in seq for x in m["cost_ms"])),
                ]
            )
        pairs = [" / ".join(map(str, col)) for col in zip(*values, strict=True)]
        venue_lines.append(
            f"| {v} | {sum(bool(m['records'][j]) for m in p['ohlc'])} | " + " | ".join(pairs) + " |"
        )
    venue_lines += [
        "",
        (
            "Помесячные BUY и SELL каждой конфигурации приведены в comparison.bin. Ниже "
            "приведена разбивка постоянной конфигурации."
        ),
        "",
        "| Месяц | Биржа | Минутных записей | BUY OHLC / OLHC | SELL OHLC / OLHC |",
        "|---|---|---:|---:|---:|",
    ]
    for a, b in zip(p["ohlc"], p["olhc"], strict=True):
        for j, v in enumerate(VENUES):
            venue_lines.append(
                f"| {a['month']} | {v} | {a['records'][j]} | {a['buys'][j]} / {b['buys'][j]} "
                f"| {a['sells'][j]} / {b['sells'][j]} |"
            )
    venue_lines += [
        "",
        "[Сделки всех сопоставимых архивных конфигураций](diagnostics/historical-venue-trades.bin)",
    ]
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(venue_lines) + "\n")
    freeze(
        root / "report-receipt.json",
        dict(
            status="VERIFIED",
            publication_sha256=run.sha256(root / "publication.json"),
            trajectories=44,
            fresh=44,
            reused=0,
            files={
                f: run.sha256(root / f)
                for f in ("RESULTS.md", "EXCHANGE_TRADES.md", "comparison.bin")
            },
        ),
    )
    # The gallery requires its historical filename. Expose the same verified bytes
    # through the standard study filename without allocating a second payload.
    output = root / "results.bin"
    if not output.exists():
        os.link(root / "comparison.bin", output)
    require(output.samefile(root / "comparison.bin"), "unexpected final binary alias")
    publish_gallery(root, panels)
