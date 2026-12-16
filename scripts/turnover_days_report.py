"""Verify paired fills, observed UTC days, realized returns and the sequential choices."""

from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.rank_exit_report import audit_totals
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_turnover_days import (
    PARENT,
    PARENT_SHA,
    configuration,
    depth_cases,
    next_two,
    terms,
)
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES, read_training
from scripts.tp_adaptive_report import fmt, two
from scripts.tp_adaptive_validation import selection_bias
from scripts.tp_buy_age_report import archived_comparison, audit, publish_cards
from scripts.tp_fast_bayes import posterior
from scripts.tp_minute_report import coverage
from scripts.tp_sell_study_report import money_paths, walk_forward
from scripts.turnover_days import frontier, ranking, score

Row = dict[str, Any]


def signed_design(root: Path, st: Row, stages: Row) -> None:
    history = read_training(root / "rounds/initial")["cases"]
    require(
        stages["initial"] == st["initial"] and set(history) == {c["id"] for c in st["initial"]},
        "initial design changed",
    )
    for i in range(1, 4):
        stage = f"adaptive-{i}"
        recorded = run.read_json(root / (stage + ".json"))
        require(
            recorded == next_two(st, history) and stages[stage] == recorded["configurations"],
            "adaptive choice differs from its frozen prefix",
        )
        prefix = read_training(root / "rounds" / stage)["cases"]
        require(
            history.keys().isdisjoint(prefix) and set(prefix) == {c["id"] for c in stages[stage]},
            "repeated or missing adaptive setting",
        )
        history.update(prefix)
    depth = run.read_json(root / "depth-decision.json")
    require(
        depth == depth_cases(st, history) and stages.get("depth", []) == depth["configurations"],
        "depth choice differs from its first-year evidence",
    )


def controls(st: Row, configs: Row) -> Row:
    by_family = {terms(configs[k])[0]: k for k in st["controls"]}
    refs = {}
    for k, cfg in configs.items():
        if cfg["grid_depth_pct"] != "50":
            refs[k] = configuration(*terms(cfg))["id"]
        else:
            refs[k] = None if k in st["controls"] else by_family[terms(cfg)[0]]
    return refs


def percent_pair(row: Row, field: str) -> str:
    return " / ".join(fmt(F(row["orders"][o][field]) * 100) for o in ORDERS)


def settings(cfg: Row) -> str:
    coin, k, g = terms(cfg)
    tp = "8→7" if coin == 8 else "5"
    return f"{tp} | {k} | {g} | {cfg['grid_depth_pct']}"


def write_reports(root: Path, st: Row, result: Row, bias: Row) -> None:
    scores, configs = result["scores"], result["configs"]
    ranks, full = result["ranks"], result["eligible"]
    best, fastest, widest = result["highest_covered_rp"], result["fastest"], result["widest"]
    ctx = result["archive_context"]
    lines = [
        "# Оборот капитала и торговые дни на семи биржах",
        "",
        "Ноябрь 2024 — октябрь 2026 UTC. Каждая настройка прошла 2 849 453 500 исходных записей "
        "5 212 пар с пустого старта. Первое число соответствует O→H→L→C, второе O→L→H→C.",
        "",
        f"Цель 10% среднего месячного RP в обоих порядках и торговлю каждый доступный месяц "
        f"показали **{sum(s['goal'] for s in scores.values())} из {len(scores)}** настроек. "
        f"Полный месячный охват сохранили {len(full)}.",
        "",
        "Чистый RP включает обе комиссии закрытой позиции. Средний месячный процент равен "
        "100 × RP / 24 / пик одновременного spent. Удержание — интеграл занятой себестоимости "
        "по времени, делённый на купленную себестоимость. Открытый остаток занимает средства "
        "до конца периода.",
    ]
    for label, k in (
        ("Наибольший RP при полном месячном охвате", best),
        ("Быстрее всего освобождает капитал", fastest),
        ("Наиболее регулярная торговля", widest),
    ):
        if k:
            s = scores[k]
            lines.extend(
                [
                    "",
                    f"**{label}** · `{k}`. RP {two(s, 'pct')}% в месяц, удержание "
                    f"{two(s, 'holding')} суток, наименьшая доля торговых дней "
                    f"{percent_pair(s, 'min_day_share')}%.",
                ]
            )
    if best:
        delta = F(scores[best]["rp"]) - F(ctx["previous_best"])
        lines.extend(
            [
                "",
                f"Прежний двухлетний лидер при полном охвате — "
                f"`{ctx['previous_best_id']}`, {fmt(ctx['previous_best'], 3)}% в худшем "
                f"порядке. Изменение у лучшего в этой серии {fmt(delta, 3)} п. п.",
            ]
        )
    if scores[ranks[0]]["goal"]:
        lines.extend(["", f"Кратчайшее удержание среди достигших цели у `{ranks[0]}`."])
    lines.extend(
        [
            "",
            "## Все рассчитанные варианты",
            "",
            "| Настройка | TP монеты, % | Мест | Шаг BUY, % | Глубина, % | RP в месяц, % | "
            "Удержание, сутки | Дни торговли наименее активной биржи, % | Активных бирже-месяцев |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for k in ranks:
        s = scores[k]
        lines.append(
            f"| `{k}` | {settings(configs[k])} | {two(s, 'pct')} | {two(s, 'holding')} | "
            f"{percent_pair(s, 'min_day_share')} | {s['active']}/{s['possible']} |"
        )
    lines.extend(
        [
            "",
            "## Откуда берётся результат",
            "",
            "Маржа закрытий равна чистому RP, делённому на закрытую себестоимость. Оборот равен "
            "закрытой себестоимости за месяц, делённой на пик spent. Их произведение совпало "
            "с месячным процентом RP для каждой траектории.",
            "",
            "| Настройка | Чистый RP, USDT | Пик spent, USDT | Маржа закрытий, % | Оборот за месяц "
            "| Стоимость открытых позиций, USDT | Возраст открытых позиций, сутки |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for k in ranks:
        s = scores[k]
        residual = result["open_inventory"][k]

        cost = " / ".join(fmt(residual[o]["total"]["cost"]) for o in ORDERS)
        age = " / ".join(fmt(residual[o]["total"]["position_age_days"]) for o in ORDERS)
        lines.append(
            f"| `{k}` | {two(s, 'rp')} | {two(s, 'peak')} | {two(s, 'margin_pct')} | "
            f"{two(s, 'monthly_turnover')} | {cost} | {age} |"
        )
    lines.extend(
        [
            "",
            "Возраст открытой позиции отсчитан от её первого BUY. При усреднении весом служит "
            "остаточная себестоимость. "
            "Показатель общего удержания учитывает время каждой отдельной докупки.",
            "",
            "## Сопоставление с контролями",
            "",
            "Для глубины 40% и 45% контроль имеет те же параметры и глубину 50%. "
            "Остальные сравнения относятся к исходному контролю того же семейства.",
            "",
            "| Изменение | Контроль | Δ RP, п. п. | Δ удержания, сутки | Δ торговых дней, п. п. |",
            "|---|---|---:|---:|---:|",
        ]
    )
    for k in ranks:
        ref = result["references"][k]
        if ref is None:
            continue

        changes = []
        for field, scale in (("pct", 1), ("holding", 1), ("min_day_share", 100)):
            diff = [
                F(scores[k]["orders"][o][field]) - F(scores[ref]["orders"][o][field])
                for o in ORDERS
            ]
            changes.append(" / ".join(fmt(scale * d) for d in diff))
        lines.append(f"| `{k}` | `{ref}` | " + " | ".join(changes) + " |")
    lines.extend(
        [
            "",
            "## Устойчивость и архив",
            "",
            f"Двухлетний архив для того же состава содержит {ctx['paired']} пар траекторий. "
            f"Полный месячный охват имели {ctx['fully_covered']}, "
            f"цели достигли {ctx['two_year_targets']}. За год прошли порог "
            f"{ctx['annual_targets']} из {ctx['annual_pairs']} вариантов. "
            "Дневная активность измерена в этом эксперименте. Для прежних прогонов сохранён "
            "помесячный учёт.",
            "",
            "Следующие настройки образуют границу Парето по RP, удержанию и доле торговых дней. "
            "По каждому показателю взят худший из двух порядков цен.",
            "",
        ]
    )
    lines.extend("- `" + k + "`" for k in result["pareto"])
    lines.extend(
        [
            "",
            "Последовательный выбор использует только первые 12 месяцев. "
            "Иерархический гауссовский процесс Матерна объединяет два семейства и два порядка "
            "цен. После каждой пары измерений обновляется ожидаемое улучшение по RP и удержанию.",
            "",
            "| Отложенный квартал | Выбор на дату начала | RP, % в месяц | Удержание, сутки | "
            "Дни торговли, % | Охват месяцев |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for fold in result["folds"]:
        k = fold["choice"]
        s = fold["scores"][k]
        lines.append(
            f"| {fold['months'][0]} … {fold['months'][-1]} | `{k}` | {two(s, 'pct')} | "
            f"{two(s, 'holding')} | "
            f"{percent_pair(s, 'min_day_share')} | {s['active']}/{s['possible']} |"
        )
    hits = sum(f["scores"][f["choice"]]["goal"] for f in result["folds"])
    lines.extend(
        [
            "",
            f"Цель пройдена в обоих порядках в {hits} из 4 отложенных кварталов. "
            "Выбранные для исследования семейства уже изучались на этом периоде.",
            "",
            "| Панель | Наблюдений | Различных финансовых траекторий | PBO | "
            "DSR лидера, OHLC / OLHC |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    winner = best or ranks[0]
    for name, b in bias.items():
        alias = b["aliases"].get(winner)
        d = [b["dsr"][o]["rows"].get(alias, {}).get("raw") for o in ORDERS]
        ds = " / ".join(fmt(None if v is None else 100 * v) for v in d)
        lines.append(
            f"| {name} | {b['raw']} | {b['unique']} | "
            f"{fmt(100 * F(b['pbo']['pbo_exact']))}% | {ds}% |"
        )
    lines.extend(
        [
            "",
            "PBO сравнивает обучение и проверку на 70 разбиениях восьми кварталов. "
            "DSR проверяет Sharpe месячного RP после поправки на перебор. Доля достижений цели "
            "оценена парным байесовским бутстрэпом с общими весами блоков календаря "
            "и наблюдаемым пиком spent.",
            "",
        ]
    )
    for block, model in result["bayes"].items():
        row = model["rows"][winner]
        low, _, high = row["rp_interval_pct"]
        lines.append(
            f"- Блок {block} мес. · 95% интервал меньшего RP {fmt(low)}–{fmt(high)}%, "
            "доля выборок с 10% в обоих порядках "
            f"{fmt(F(100 * row['target_draws'], model['draws']))}%."
        )
    lines.extend(
        [
            "",
            "[Сделки и покрытие по биржам](EXCHANGE_TRADES.md) · "
            "[Точные результаты](comparison.bin)",
        ]
    )
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    exchanges = [
        "# Исполненные сделки, удержание и наблюдаемые дни",
        "",
        "В каждой ячейке показаны O→H→L→C / O→L→H→C. День входит в знаменатель, если на бирже "
        "есть хотя бы одна исходная запись. Торговым считается день с исполненным BUY или SELL. "
        "Стоимость открытых позиций и их возраст относятся к концу периода.",
    ]
    exchanges.extend(
        [
            "",
            "## Двухлетний архив на тех же 5 212 парах",
            "",
            f"Из {ctx['paired']} вариантов в обоих порядках цен торговали:",
            "",
            "| Биржа | Хотя бы раз | Каждый наблюдаемый месяц | Месяцев с данными |",
            "|---|---:|---:|---:|",
        ]
    )
    for v, row in ctx["venue_activity"].items():
        exchanges.append(f"| {v} | {row['some']} | {row['full']} | {row['available']} |")
    for k in ranks:
        exchanges.extend(
            [
                "",
                f"## {k}",
                "",
                "| Биржа | Исходных записей | Месяцев со сделкой / доступных | BUY | SELL | "
                "Дней с BUY | Дней с SELL | Дней со сделкой | Дней с данными | "
                "Доля дней, % | Удержание, суток | Остаток, USDT | Возраст остатка, суток |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for v in VENUES:
            x = [result["exchanges"][k][o][v] for o in ORDERS]
            d = [scores[k]["orders"][o]["venue_days"][v] for o in ORDERS]
            h = [result["open_inventory"][k][o][v] for o in ORDERS]

            def pair(rows: list[Row], f: str) -> str:
                return " / ".join(str(m[f]) for m in rows)

            ratio = " / ".join(
                fmt(F(100 * m["active"], m["available"])) if m["available"] else "—" for m in d
            )
            holding = " / ".join(
                fmt(result["panels"][k][o]["venues"][v]["event_holding_days"]) for o in ORDERS
            )
            exchanges.append(
                f"| {v} | {x[0]['records']} | {x[0]['active']} и {x[1]['active']} "
                f"из {x[0]['available']} | {pair(x, 'buys')} | {pair(x, 'sells')} | "
                f"{pair(d, 'buy_days')} | {pair(d, 'sell_days')} | "
                f"{pair(d, 'active')} | {d[0]['available']} | {ratio} | {holding} | "
                + " / ".join(fmt(m["cost"]) for m in h)
                + " | "
                + " / ".join(fmt(m["position_age_days"]) for m in h)
                + " |"
            )
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(exchanges) + "\n")


def publish(root: Path, st: Row, groups: Row, stages: Row) -> None:
    signed_design(root, st, stages)
    series, panels, evidence, configs = audit(root, dict(st, required=stages), groups, [])
    receipt = run.read_json(root / "runs-verified.json")
    require(
        receipt["groups"] == groups
        and len(configs) * 2 == receipt["trajectories"]
        and 12 <= len(configs) <= 16,
        "incomplete final trajectories",
    )
    scores = {k: score(p, 0, 24) for k, p in series.items()}
    trades = audit_totals(scores, panels, series, st["records"])
    for k, p in scores.items():
        for o in ORDERS:
            require(
                panels[k][o]["open_inventory"]["total"]["cost"] == str(F(panels[k][o]["spent"])),
                "open residual costs differ",
            )
            require(
                all(p["orders"][o]["venue_days"][v]["available"] > 0 for v in VENUES),
                "missing observed exchange in full window",
            )
    eligible = [
        k
        for k, s in scores.items()
        if s["active"] == s["possible"] and s["day_share"] is not None and s["rp"] is not None
    ]
    best = min(
        eligible,
        key=lambda k: (-F(scores[k]["rp"]), F(scores[k]["days"]), -F(scores[k]["day_share"]), k),
        default=None,
    )
    fastest = min(
        eligible,
        key=lambda k: (F(scores[k]["days"]), -F(scores[k]["day_share"]), -F(scores[k]["rp"]), k),
        default=None,
    )
    widest = min(
        eligible,
        key=lambda k: (-F(scores[k]["day_share"]), F(scores[k]["days"]), -F(scores[k]["rp"]), k),
        default=None,
    )
    refs = controls(st, configs)
    folds = walk_forward(root, series, ranker=ranking, scorer=score)
    bayes = {str(n): posterior(panels, coverage()["months"], n, references=refs) for n in (3, 6)}
    old, archive = archived_comparison(root, st["archive_edition"], venue_counts=True)
    local = money_paths(series)
    covered = {
        k: p for k, p in old.items() if all(archive["rankings"][k][o][1] == 150 for o in ORDERS)
    }
    require(old.keys().isdisjoint(local), "overlapping run identities")
    bias = {
        "local": selection_bias(local),
        "all_covered": selection_bias({**covered, **{k: local[k] for k in eligible}}),
        "archive_and_local": selection_bias({**old, **local}),
    }
    parent_pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    parent = read_binary(PARENT / "comparison.bin", parent_pub["results_sha256"])
    context = dict(
        paired=len(old),
        fully_covered=len(covered),
        two_year_targets=sum(
            all(F(p[o][0]) >= 10 for o in ORDERS) for p in archive["rankings"].values()
        ),
        annual_pairs=len(parent["archive_context"]["annual"]),
        annual_targets=parent["archive_context"]["annual_target"],
    )
    prior = parent["combined_frontier"]
    archived_best = max(F(v["rp"]) for v in prior.values())
    old_best = archive["best_covered"]
    require(
        archived_best == min(F(archive["rankings"][old_best][o][0]) for o in ORDERS),
        "archive frontier and published leader disagree",
    )
    venue_activity = {}
    month_counts = coverage()["venues"]
    for v in VENUES:
        available = sum(row[0] > 0 for row in month_counts[v])
        counts = [
            min(path[o][v]["active"] for o in ORDERS) for path in archive["venue_counts"].values()
        ]
        venue_activity[v] = dict(
            some=sum(n > 0 for n in counts), full=counts.count(available), available=available
        )
    context.update(
        previous_best=str(archived_best),
        previous_best_id=old_best,
        previous_frontier=prior,
        venue_activity=venue_activity,
    )
    save_binary(root / "selection-bias.bin", bias)
    result = dict(
        schema="grid-turnover-days-comparison-v1",
        study_sha256=run.sha256(root / "study.json"),
        runner_sha256=run.sha256(root / "runner.json"),
        initial_runner_sha256=run.sha256(root / "initial-source.json")
        if (root / "initial-source.json").is_file()
        else None,
        ledger_sha256=run.sha256(root / "runs-verified.json"),
        source_days_sha256=st["daily_coverage"]["sha256"],
        archive_receipt_sha256=run.sha256(root / "archive-receipt.json"),
        bias_sha256=run.sha256(root / "selection-bias.bin"),
        archive_context=context,
        configs=configs,
        monthly=series,
        panels=panels,
        evidence=evidence,
        exchanges=trades,
        scores=scores,
        eligible=eligible,
        open_inventory={k: {o: panels[k][o]["open_inventory"] for o in ORDERS} for k in scores},
        highest_covered_rp=best,
        fastest=fastest,
        widest=widest,
        pareto=frontier(scores),
        ranks=ranking(scores),
        folds=folds,
        bayes=bayes,
        references=refs,
    )
    save_binary(root / "comparison.bin", result)
    write_reports(root, st, result, bias)
    publish_cards(root, groups, scores, evidence, "grid-turnover-days-results-v1")
