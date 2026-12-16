"""Audit and publish the four matched TP / BUY cancellation settings."""

from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.rank_exit_report import audit_totals
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_buy_grace import PARENT, PARENT_SHA, choose, config, parent_data, prepare
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES, read_training
from scripts.tp_adaptive_report import fmt
from scripts.tp_adaptive_validation import selection_bias
from scripts.tp_buy_age_report import audit, publish_cards
from scripts.tp_fast_bayes import posterior
from scripts.tp_sell_study_report import money_paths, walk_forward
from scripts.turnover_days import frontier, ranking, score

Row = dict[str, Any]
SCHEMA = "grid-tp-buy-grace-results-v1"


def title(cfg: Row) -> str:
    rule = "до часа" if "rank_exit_v1" in cfg else "снять сразу"
    return f"TP {int(F(cfg['tp_pct']))}% · {rule}"


def contrasts(scores: Row) -> list[Row]:
    """Exact within-order treatment differences. For the interaction use cancel minus grace."""
    a, b, c, d = (config(t, g)["id"] for t, g in ((5, True), (6, True), (5, False), (6, False)))
    require(set(scores) == {a, b, c, d}, "incomplete factorial panel")
    effects = [
        ("tp_grace", "Повысить TP при отсрочке", [(b, 1), (a, -1)]),
        ("tp_cancel", "Повысить TP при немедленной отмене", [(d, 1), (c, -1)]),
        ("cancel_5", "Снять BUY сразу при TP 5%", [(c, 1), (a, -1)]),
        ("cancel_6", "Снять BUY сразу при TP 6%", [(d, 1), (b, -1)]),
        (
            "interaction",
            "Как немедленная отмена меняет эффект повышения TP",
            [(d, 1), (c, -1), (b, -1), (a, 1)],
        ),
    ]
    result = []
    for name, label, terms in effects:
        orders: Row = {}
        for o in ORDERS:
            values: Row = {}
            for k in ("pct", "rp", "holding", "min_day_share", "peak"):
                parts = [(scores[cid]["orders"][o][k], sign) for cid, sign in terms]
                values[k] = (
                    str(sum((sign * F(v) for v, sign in parts), F()))
                    if all(v is not None for v, _ in parts)
                    else None
                )
            orders[o] = values
        result.append(dict(key=name, label=label, terms=terms, orders=orders))
    return result


def archive_panel(old: Row) -> tuple[Row, set[str]]:
    receipt = run.read_json(
        verified(PARENT / "archive-receipt.json", old["archive_receipt_sha256"])
    )
    data = read_binary(PARENT / "archive.bin", receipt["sha256"])
    paths = data["paths"]
    full = {
        k for k, p in data["summary"]["rankings"].items() if all(p[o][1] == 150 for o in ORDERS)
    }
    local = money_paths(old["monthly"])
    require(
        paths.keys().isdisjoint(local)
        and len(paths) == old["archive_context"]["paired"]
        and len(full) == old["archive_context"]["fully_covered"],
        "archive roster differs",
    )
    return {**paths, **local}, full | set(old["eligible"])


def archive_summary(paths: Row, covered: set[str]) -> Row:
    require(bool(covered) and covered <= paths.keys(), "unmatched archive coverage")
    stats: Row = {}
    for cid, orders in paths.items():
        values = {}
        for order in ORDERS:
            months = orders[order]
            require(len(months) == 24, "incomplete archive calendar")
            peak = max(F(p) for _, p in months)
            require(peak > 0, "missing archive peak")
            values[order] = sum((F(rp) for rp, _ in months), F()) * 100 / (24 * peak)
        stats[cid] = values
    result: Row = {}
    for name, keys in (("all", sorted(paths)), ("covered", sorted(covered))):
        leader = max(keys, key=lambda k: min(stats[k].values()))
        result[name] = dict(
            count=len(keys),
            hits=sum(min(stats[k].values()) >= 10 for k in keys),
            best=leader,
            pct={o: str(stats[leader][o]) for o in ORDERS},
        )
    return result


def paired_uncertainty(panels: Row, months: list[str], effects: list[Row]) -> Row:
    result: Row = {}
    for block in (3, 6):
        rows: Row = {}
        comparisons: Row = {}
        for start in (0, 2):
            refs: dict[str, str | None] = dict.fromkeys(panels, None)
            for e in effects[start : start + 2]:
                (child, _), (control, _) = e["terms"]
                refs[child] = control
            sample = posterior(panels, months, block, references=refs)
            for k, stats in sample["rows"].items():
                rows[k] = dict(
                    interval_pct=stats["rp_interval_pct"], target_draws=stats["target_draws"]
                )
            for e in effects[start : start + 2]:
                stats = sample["rows"][e["terms"][0][0]]
                comparisons[e["key"]] = dict(
                    interval_pp=stats["delta_interval_pp"],
                    improvement_draws=stats["improvement_draws"],
                )
        result[str(block)] = dict(
            draws=sample["draws"], seed=sample["seed"], rows=rows, comparisons=comparisons
        )
    return result


def viewer_data(
    st: Row, scores: Row, panels: Row, trades: Row, evidence: Row, effects: list[Row]
) -> Row:
    base = scores[st["control"]]
    cases = []
    for cfg in st["configurations"]:
        cid = cfg["id"]
        orders = {}
        for o in ORDERS:
            q = scores[cid]["orders"][o]
            ref = base["orders"][o]
            p = panels[cid][o]
            venues = {}
            for v in VENUES:
                tr = trades[cid][o][v]
                day = q["venue_days"][v]
                venues[v] = dict(
                    buys=tr["buys"],
                    sells=tr["sells"],
                    months=tr["active"],
                    available_months=tr["available"],
                    active_days=day["active"],
                    available_days=day["available"],
                    holding=p["venues"][v]["event_holding_days"],
                )
            orders[o] = dict(
                record=evidence[cid][o]["record"],
                pct=q["pct"],
                monthly_rp=str(F(q["rp"]) / 24),
                delta_pct=str(F(q["pct"]) - F(ref["pct"])),
                delta_monthly_rp=str((F(q["rp"]) - F(ref["rp"])) / 24),
                holding=q["holding"],
                delta_holding=str(F(q["holding"]) - F(ref["holding"])),
                min_day_share=q["min_day_share"],
                active=q["active"],
                possible=q["possible"],
                peak=q["peak"],
                net_rp=q["rp"],
                margin=q["margin_pct"],
                turnover=q["monthly_turnover"],
                open_count=p["open"],
                open_cost=p["spent"],
                early_end_count=p["stale"],
                early_end_cost=p["stale_cost"],
                open_age_days=p["open_inventory"]["total"]["position_age_days"],
                grace_fills=p.get("rank_counts", {}).get("retained_buy_fills", 0),
                venues=venues,
            )
        cases.append(dict(id=cid, label=title(cfg), orders=orders, goal=scores[cid]["goal"]))
    return dict(
        schema="grid-tp-buy-grace-view-v1", control=st["control"], cases=cases, contrasts=effects
    )


def pair(group: Row, key: str, *, scale: int = 1, places: int = 2) -> str:
    return " / ".join(
        fmt(scale * F(group[o][key]), places) if group[o][key] is not None else "—" for o in ORDERS
    )


def reports(root: Path, result: Row, bias: Row) -> None:
    view = result["view"]
    cases = view["cases"]
    names = {c["id"]: c["label"] for c in cases}
    scores = result["scores"]
    available = [c for c in cases if scores[c["id"]]["active"] == scores[c["id"]]["possible"]]
    winner = max(available, key=lambda c: F(scores[c["id"]]["rp"]), default=None)
    fast = min(available, key=lambda c: F(scores[c["id"]]["days"]), default=None)
    lines = [
        "# Индивидуальный TP и отмена докупки",
        "",
        "Непрерывный расчёт за ноябрь 2024 — октябрь 2026 UTC с пустого старта. "
        "В каждой ячейке сначала O→H→L→C, затем O→L→H→C. Все 5 212 пар семи бирж участвовали. "
        "На траекторию приходится 2 849 453 500 исходных записей. Проверены шесть новых "
        "траекторий и две траектории сохранённого контроля.",
        "",
        "Почасовой топ-12 с местами для бирж, шаг BUY 4%, глубина 40%, биржевой TP 4%, "
        "глобальный TP 2%. "
        "Докупить можно в первые 30 суток позиции. При вытеснении из рейтинга принятый BUY "
        "снимается сразу "
        "или сохраняется на срок до часа при действующей оценке. Новые BUY вне топа блокируются. "
        "Позиция закрывается только по TP. Правила LIMIT и комиссия 0,2% на сторону общие.",
        "",
        "Средний месячный RP равен 100 × чистый RP закрытий после обеих комиссий / 24 / пик "
        "одновременного spent. "
        "Удержание равно интегралу spent по календарному времени, делённому на сумму "
        "стоимости покупок. "
        "Открытые остатки занимают средства до конца периода.",
        "",
        f"Цель 10% в обоих порядках при торговле в каждом доступном бирже-месяце достигнута у "
        f"**{sum(c['goal'] for c in cases)} из 4**. Полный охват имеют {len(available)} из 4.",
        "",
        "| Настройка | RP в месяц, % | Δ RP к контролю, п. п. | Удержание, сутки | Δ "
        "удержания, сутки | "
        "Активных бирже-месяцев из 150 | Минимальная доля торговых дней, % |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for c in cases:
        o = c["orders"]
        lines.append(
            f"| {c['label']} | {pair(o, 'pct', places=3)} | {pair(o, 'delta_pct', places=3)} | "
            f"{pair(o, 'holding')} | {pair(o, 'delta_holding')} | "
            f"{pair(o, 'active', places=0)} | "
            f"{pair(o, 'min_day_share', scale=100)} |"
        )
    if winner and fast:
        lines.extend(
            [
                "",
                f"Наибольший меньший RP при полном охвате у **{winner['label']}**. "
                f"Кратчайшее удержание в более медленном сценарии у **{fast['label']}**. "
                "Граница Парето по RP, удержанию и доле дней на наименее активной бирже включает "
                + ", ".join(names[k] for k in result["pareto"])
                + ".",
            ]
        )
    lines.extend(
        [
            "",
            "## Сопоставление изменений",
            "",
            "| Изменение | Δ месячного RP, п. п. | Δ удержания, сутки | Δ минимальной доли "
            "торговых дней, п. п. |",
            "|---|---:|---:|---:|",
        ]
    )
    for e in view["contrasts"]:
        o = e["orders"]
        lines.append(
            f"| {e['label']} | {pair(o, 'pct', places=3)} | {pair(o, 'holding')} | "
            f"{pair(o, 'min_day_share', scale=100)} |"
        )
    lines.extend(
        [
            "",
            "| Настройка | Чистый RP за 24 месяца | Пик spent | Маржа закрытий, % | Оборот "
            "за месяц | "
            "Исполнено докупок в отсрочку | Открытых позиций | Себестоимость на конец | Из "
            "неё на парах с ранней последней ценой | "
            "Возраст открытых позиций, сутки |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for c in cases:
        o = c["orders"]
        lines.append(
            "| "
            + c["label"]
            + " | "
            + " | ".join(
                pair(o, k, places=0 if k in ("grace_fills", "open_count") else 2)
                for k in (
                    "net_rp",
                    "peak",
                    "margin",
                    "turnover",
                    "grace_fills",
                    "open_count",
                    "open_cost",
                    "early_end_cost",
                    "open_age_days",
                )
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "Возраст открытых позиций взвешен по остаточной себестоимости и отсчитывается "
            "от первого BUY позиции. "
            "Пара отмечена как рано закончившаяся, если её последняя цена предшествует "
            "последней минуте периода.",
            "",
            "## Отбор и устойчивость",
            "",
            "Иерархический гауссовский процесс Матерна использовал общую поверхность и "
            "отклонения двух правил BUY "
            "с зависимыми порядками цен. Последовательность получена по первым 12 месяцам. "
            "Исследованные семейства "
            "уже выбирались на этой истории. В порядке расчёта прошли "
            + ", ".join(names[k] for k in result["sequence"])
            + ".",
            "",
            "| Отложенный квартал | Выбрано по прошлому | RP в месяц, % | Удержание, сутки "
            "| Активных / доступных бирже-месяцев |",
            "|---|---|---:|---:|---:|",
        ]
    )
    for f in result["folds"]:
        s = f["scores"][f["choice"]]
        o = s["orders"]
        lines.append(
            f"| {f['months'][0]} … {f['months'][-1]} | {names[f['choice']]} | "
            f"{pair(o, 'pct')} | {pair(o, 'holding')} | {pair(o, 'active', places=0)} из "
            f"{s['possible']} |"
        )
    hits = sum(f["scores"][f["choice"]]["goal"] for f in result["folds"])
    lines.extend(
        [
            "",
            f"Обе цели RP и месячный охват достигнуты в {hits} из 4 отложенных кварталов. "
            "При выборе "
            "сначала требуется полное месячное покрытие. Среди достигших 10% предпочтение "
            "получает кратчайшее удержание, "
            "среди остальных — наибольший RP при лучшем доступном покрытии.",
            "",
            "| Изменение | Блок, мес. | 95% интервал меньшей прибавки RP, п. п. | Доля "
            "выборок с ростом в обоих порядках |",
            "|---|---:|---:|---:|",
        ]
    )
    for block, sampler in result["bayes"].items():
        for e in view["contrasts"][:4]:
            item = sampler["comparisons"][e["key"]]
            lo, _, hi = item["interval_pp"]
            lines.append(
                f"| {e['label']} | {block} | {fmt(lo)} … {fmt(hi)} | "
                f"{fmt(F(100 * item['improvement_draws'], sampler['draws']))}% |"
            )
    lines.extend(
        [
            "",
            "Для повторных байесовских выборок используются общие веса блоков и фактический "
            "пик spent каждой траектории.",
            "",
            "| Панель | Сравнений | Различных финансовых траекторий | PBO | DSR лидера по "
            "RP, OHLC / OLHC |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for name, b in bias.items():
        cid = winner["id"] if winner else result["control"]
        alias = b["aliases"].get(cid)
        vals = [b["dsr"][o]["rows"].get(alias, {}).get("raw") for o in ORDERS]
        ds = " / ".join(fmt(v * 100) if v is not None else "—" for v in vals)
        lines.append(
            f"| {name} | {b['raw']} | {b['unique']} | {fmt(F(b['pbo']['pbo_exact']) * 100)}% "
            f"| {ds}% |"
        )
    for key, label in (("all", "Все сопоставимые"), ("covered", "С полным месячным охватом")):
        bucket = result["archive"][key]
        ohlc, olhc = (fmt(bucket["pct"][o]) for o in ORDERS)
        lines.extend(
            [
                "",
                f"{label}. В {bucket['count']} сравнениях порог 10% в обоих порядках "
                f"достигнут {bucket['hits']} раз. Максимальный меньший RP у "
                f"`{bucket['best']}` ({ohlc}% / {olhc}% в месяц).",
            ]
        )
    lines.extend(
        [
            "",
            "PBO оценивает падение ранга на 70 разбиениях восьми кварталов. DSR относится к "
            "Sharpe "
            "месячных результатов после поправки на перебор. Независимые дни торговли для "
            "старых публикаций "
            "с помесячным учётом не восстанавливаются.",
            "",
            "[Сделки по биржам](EXCHANGE_TRADES.md) · [Точные результаты](comparison.bin)",
        ]
    )
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    markets = [
        "# Фактические сделки по биржам",
        "",
        "В каждой ячейке первым показан OHLC, вторым OLHC. Доступен день с хотя бы одной "
        "исходной записью биржи. Активен день с исполненным BUY или SELL. Периоды без цен "
        "учитываются в календарном удержании открытых средств.",
    ]
    for c in cases:
        markets.extend(
            [
                "",
                "## " + c["label"],
                "",
                "| Биржа | BUY | SELL | Активных месяцев | Месяцев с данными | Дней со "
                "сделкой | Дней с данными | Удержание, сутки |",
                "|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for v in VENUES:
            o = {x: c["orders"][x]["venues"][v] for x in ORDERS}
            markets.append(
                f"| {v} | {pair(o, 'buys', places=0)} | {pair(o, 'sells', places=0)} | "
                f"{pair(o, 'months', places=0)} | "
                f"{o['ohlc']['available_months']} | {pair(o, 'active_days', places=0)} | "
                f"{o['ohlc']['available_days']} | {pair(o, 'holding')} |"
            )
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(markets) + "\n")


def publish(root: Path, st: Row, stages: Row, groups: Row) -> None:
    frozen, history = prepare(root)
    ledger = run.read_json(root / "runs-verified.json")
    require(
        frozen == st
        and len(groups) == 6
        and ledger["groups"] == groups
        and ledger["fresh"] == 6
        and ledger["reused"] == 2
        and ledger["total"] == 8
        and ledger["study_sha256"] == run.sha256(root / "study.json")
        and ledger["decisions"] == [run.sha256(root / (n + ".json")) for n in stages],
        "incomplete sealed experiment",
    )
    for name, cases in stages.items():
        decision = choose(st, history)
        require(
            run.read_json(root / (name + ".json")) == decision
            and [c["id"] for c in cases] == [decision["choice"]],
            "choice differs from its frozen first-year prefix",
        )
        history.update(read_training(root / "rounds" / name)["cases"])
    series, panels, evidence, configs = audit(root, dict(st, required=stages), groups, [])
    _, old = parent_data(PARENT, PARENT_SHA)
    ctrl = st["control"]
    require(
        ctrl not in series and st["reused_control"] == old["evidence"][ctrl],
        "control was repeated or changed",
    )
    for collection, field in (
        (series, "monthly"),
        (panels, "panels"),
        (evidence, "evidence"),
        (configs, "configs"),
    ):
        collection[ctrl] = old[field][ctrl]
    require(
        configs == {c["id"]: c for c in st["configurations"]} and len(configs) == 4,
        "factorial roster mismatch",
    )
    scores = {k: score(p, 0, 24) for k, p in series.items()}
    require(scores[ctrl] == old["scores"][ctrl], "published control score changed")
    trades = audit_totals(scores, panels, series, st["records"])
    for cid, s in scores.items():
        for o in ORDERS:
            q = s["orders"][o]
            p = panels[cid][o]
            require(
                F(p["open_inventory"]["total"]["cost"]) == F(p["spent"])
                and all(
                    q["venue_days"][v]["available"]
                    == scores[ctrl]["orders"][o]["venue_days"][v]["available"]
                    > 0
                    for v in VENUES
                ),
                "open principal or daily observation windows differ",
            )
    effects = contrasts(scores)
    folds = walk_forward(root, series, ranker=ranking, scorer=score)
    bayes = paired_uncertainty(panels, [m["month"] for m in series[ctrl]["ohlc"]], effects)
    archived, covered = archive_panel(old)
    new = money_paths(series)
    require(
        archived[ctrl] == new[ctrl] and (archived.keys() & new.keys()) == {ctrl},
        "control identity or historical cohort differs",
    )
    all_paths = {**archived, **new}
    covered.update(k for k, s in scores.items() if s["active"] == s["possible"])
    bias = {
        "все сопоставимые": selection_bias(all_paths),
        "полный месячный охват": selection_bias(
            {k: p for k, p in all_paths.items() if k in covered}
        ),
    }
    save_binary(root / "selection-bias.bin", bias)
    view = viewer_data(st, scores, panels, trades, evidence, effects)
    result = dict(
        schema="grid-tp-buy-grace-comparison-v1",
        study_sha256=run.sha256(root / "study.json"),
        runner_sha256=run.sha256(root / "runner.json"),
        ledger_sha256=run.sha256(root / "runs-verified.json"),
        control=ctrl,
        configs=configs,
        scores=scores,
        exchanges=trades,
        monthly=series,
        evidence=evidence,
        sequence=[cases[0]["id"] for cases in stages.values()],
        panels=panels,
        pareto=frontier(scores),
        folds=folds,
        bayes=bayes,
        bias_sha256=run.sha256(root / "selection-bias.bin"),
        view=view,
        archive_edition=st["archive_edition"],
        archive=archive_summary(all_paths, covered),
        historical_pairs=len(archived),
        covered_total=len(covered),
    )
    if (root / "first-runner.json").is_file():
        result["first_runner_sha256"] = run.sha256(root / "first-runner.json")
    save_binary(root / "comparison.bin", result)
    reports(root, result, bias)
    publish_cards(
        root,
        groups,
        scores,
        evidence,
        SCHEMA,
        reused_controls={ctrl + "/" + o: p for o, p in evidence[ctrl].items()},
    )
