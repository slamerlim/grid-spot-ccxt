"""Exact paired comparison of a sticky coin TP and a single resting BUY after rank exit."""

from __future__ import annotations

from contextlib import closing
from fractions import Fraction as F
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.rank_exit_holding import load_holding
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery, uid
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_rank_exit import BUY_POLICIES, TOTAL
from scripts.run_tp_minute import freeze
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_model import InsufficientEvidence, improvement, predict
from scripts.tp_adaptive_panel import DAY_MS, VENUES
from scripts.tp_adaptive_report import fmt, pair_score, two
from scripts.tp_adaptive_validation import selection_bias
from scripts.tp_buy_age_report import archived_comparison, audit, publish_cards
from scripts.tp_fast_bayes import posterior
from scripts.tp_minute_report import coverage
from scripts.tp_sell_study_report import money_paths, walk_forward

Row = dict[str, Any]
score = partial(pair_score, holding_only=True)
BUY_LABELS = {
    "cancel": "снять",
    "ranked": "час при вытеснении",
    "ranked_or_missing": "час в обоих случаях",
}


def terms(cfg: Row) -> tuple[int, int, str]:
    rule = cfg.get("rank_exit_v1", {})
    return (
        cfg["portfolio_selection_v1"]["top_k"],
        rule.get("lower_tp_points", 0),
        rule.get("resting_buy", "cancel"),
    )


def interaction_order(st: Row, history: Row) -> Row:
    singles = {c["id"] for c in st["required"]["single"]}
    prefix = ["2024-11", "2024-12", *(f"2025-{i:02d}" for i in range(1, 11))]
    require(
        set(history) == singles
        and len(history) == 10
        and all(
            set(p) == set(ORDERS) and all([m["month"] for m in p[o]] == prefix for o in ORDERS)
            for p in history.values()
        ),
        "interaction design requires only the registered first twelve months",
    )
    options = {c["id"]: c for c in st["interactions"]}
    configs = {c["id"]: c for c in [*st["required"]["single"], *options.values()]}
    require(len(options) == 8 and len(configs) == 18, "incomplete design")
    labels = sorted(configs)
    levels = [terms(configs[c]) for c in labels]
    # BUY policies are nominal. Sharing a family adds covariance beyond the shared surface.
    x = np.asarray(
        [[cut / 2, *(float(mode == p) for p in BUY_POLICIES)] for _, cut, mode in levels]
    )
    families = np.asarray([k for k, _, _ in levels])
    meta: Row = dict(
        seed=st["seed"],
        training_ids=sorted(singles),
        training_end_exclusive="2025-11-01",
        objectives=st["objectives"],
    )
    try:
        names, _, y, ok, draws, p, length = predict(
            history,
            len(prefix),
            st["seed"],
            design=(labels, x),
            families=families,
            holding_only=True,
        )
        anchors = y[[names.index(c) for c in st["controls"]]].min(axis=1)
        ref = anchors.min(axis=0) - np.maximum(np.ptp(anchors, axis=0), 1.0)
        front = y[ok].min(axis=1)
        robust = draws.min(axis=2)
        gain = improvement(robust, front, ref).mean(axis=0) * p
        require(bool(np.all(np.isfinite(gain))), "nonfinite interaction score")
        ordered = sorted(options, key=lambda c: (-gain[labels.index(c)], c))
        diagnostics = {}
        for cid in ordered:
            i = labels.index(cid)
            diagnostics[cid] = dict(
                expected_improvement=float(gain[i]),
                activity_probability=float(p[i]),
                target_fraction=float(np.mean(robust[:, i, 0] >= 10)),
                rp_interval=np.quantile(robust[:, i, 0], [0.025, 0.5, 0.975]).tolist(),
                holding_days_interval=np.quantile(-robust[:, i, 1], [0.025, 0.5, 0.975]).tolist(),
            )
        meta.update(
            method="paired hierarchical Matern GP and constrained expected hypervolume improvement",
            length=length,
            training_eligible=int(ok.sum()),
            draws=len(draws),
            reference=ref.tolist(),
            predictions=diagnostics,
        )
    except (InsufficientEvidence, np.linalg.LinAlgError, FloatingPointError) as err:
        ordered = sorted(options)
        meta.update(method="exhaustive registered order", reason=str(err))
    return dict(**meta, configurations=[options[c] for c in ordered])


def pareto(scores: Row) -> list[str]:
    pts = {
        c: (F(s["rp"]), -F(s["days"]))
        for c, s in scores.items()
        if s["active"] == s["possible"] and s["rp"] is not None and s["days"] is not None
    }
    return sorted(
        c
        for c, (rp, duration) in pts.items()
        if not any(x >= rp and y >= duration and (x > rp or y > duration) for x, y in pts.values())
    )


def combined_frontier(scores: Row, archive: Row, holdings: Row) -> Row:
    known = dict(scores)
    for cid, durations in holdings.items():
        orders = archive["rankings"][cid]
        known[cid] = dict(
            rp=str(min(F(orders[o][0]) for o in ORDERS)),
            days=str(max(F(durations[o]) for o in ORDERS)),
            active=min(orders[o][1] for o in ORDERS),
            possible=150,
        )
    return {c: dict(rp=known[c]["rp"], days=known[c]["days"]) for c in pareto(known)}


def ranking(scores: Row) -> list[str]:
    # If no candidate meets the mandate, order the feasible frontier by distance to 10%.
    # Within the target prefer shorter occupation of capital. ID resolves only exact ties.
    def key(cid: str) -> tuple[Any, ...]:
        s = scores[cid]
        defined = s["rp"] is not None and s["days"] is not None
        rp, days = F(s["rp"] or 0), F(s["days"] or 0)
        if s["goal"]:
            return (0, days, -rp, cid)
        return (1, s["active"] != s["possible"], -s["active"], not defined, -rp, days, cid)

    return sorted(scores, key=key)


def exchange_rows(months: list[Row]) -> Row:
    rows = {}
    for i, venue in enumerate(VENUES):
        records = sum(m["records"][i] for m in months)
        buys = sum(m["buys"][i] for m in months)
        sells = sum(m["sells"][i] for m in months)
        active = sum(m["buys"][i] + m["sells"][i] > 0 for m in months)
        available = sum(m["records"][i] > 0 for m in months)
        require(
            all(m["records"][i] or not (m["buys"][i] or m["sells"][i]) for m in months),
            "trade in a month with no observed market",
        )
        rows[venue] = dict(
            records=records, buys=buys, sells=sells, active=active, available=available
        )
    return rows


def audit_totals(scores: Row, panels: Row, series: Row, records: int) -> Row:
    totals: Row = {}
    for cid, paths in series.items():
        s = scores[cid]
        totals[cid] = {}
        for o, months in paths.items():
            v, native = s["orders"][o], panels[cid][o]
            money = native["money"]
            rows = exchange_rows(months)
            require(
                s["possible"] == 150
                and sum(row["records"] for row in rows.values()) == records
                and sum(row["buys"] for row in rows.values()) == money["buys"]
                and sum(row["sells"] for row in rows.values()) == money["sells"]
                and sum(row["active"] for row in rows.values()) == v["active"] == native["coverage"]
                and F(v["rp"]) == F(money["rp"])
                and F(v["peak"]) == F(money["peak_spent"])
                and F(v["pct"]) == F(money["pct"])
                and sum(map(F, months[-1]["closing"]), F()) == F(native["spent"]),
                "monthly independent totals disagree with native financial or venue records",
            )
            totals[cid][o] = rows
    return totals


def archive_context(archive: Row) -> Row:
    """Use the frozen gallery for annual comparisons and native event integrals where retained."""
    gallery = Gallery(DEFAULT, edition=archive["edition"])
    annual: Row = {}
    holding: Row = {}
    with closing(gallery.connect()) as db:
        rows = db.execute(
            "select study,scenario,cid,price_order,card from cases where pairs=5212 "
            "and period='2025-11-01 — 2026-10-31' order by uid"
        )
        for study, scenario, cid, order, card_id in rows:
            stats = gallery.blob(db, card_id)["scopes"]["total"]["stats"]
            value = 100 * F(stats["rp"]) / (12 * F(stats["spent_max"]))
            require(value == F(stats["monthly_rp_pct"]), "annual RP differs from saved ratio")
            name = "|".join((study, scenario.rsplit("/", 1)[0], cid))
            orders = annual.setdefault(name, {})
            require(order not in orders, "duplicate annual financial trajectory")
            orders[order] = str(value)
        require(
            bool(annual) and all(set(p) == set(ORDERS) for p in annual.values()),
            "unpaired annual cases",
        )
        for info in db.execute(
            "select distinct s.study,s.doc,s.sha from sources s join cases c using(study) "
            "where c.pairs=5212 and c.period='2024-11-01 — 2026-10-31' order by s.study"
        ):
            study, doc, digest = info
            file = Path(doc)
            binary = file.parent / "comparison.bin"
            if not file.is_file() or not binary.is_file():
                continue
            pub = run.read_json(verified(file, digest))
            if not pub.get("results_sha256"):
                continue
            payload = read_binary(binary, pub["results_sha256"])
            for cid, proof in payload.get("evidence", {}).items():
                observations = payload.get("scores", {}).get(cid, {}).get("orders", {})
                for o in ORDERS:
                    v = observations.get(o, {})
                    path = proof.get(o, {})
                    if not all(k in v for k in ("invested", "venue_cost_ms", "holding", "pct")):
                        continue
                    if not all(k in path for k in ("group", "record", "trade_hash")):
                        continue
                    key = path["group"]
                    name = "|".join((study, key.rsplit("/", 1)[0], cid))
                    require(
                        uid(study, key, cid) == path["record"] and name in archive["rankings"],
                        "historical holding has a different identity",
                    )
                    row = db.execute(
                        "select card from cases where uid=?", (path["record"],)
                    ).fetchone()
                    require(
                        row and gallery.blob(db, row[0])["trade_hash"] == path["trade_hash"],
                        "historical holding belongs to different fills",
                    )
                    if F(v["invested"]) > 0:
                        days = sum(map(F, v["venue_cost_ms"]), F()) / F(v["invested"]) / DAY_MS
                        require(
                            days == F(v["holding"])
                            and F(v["pct"]) == F(archive["rankings"][name][o][0]),
                            "historical holding or RP does not reconcile",
                        )
                        holding.setdefault(name, {})[o] = str(days)
        studies = db.execute("select count(distinct study) from cases").fetchone()[0]
    both = {c: p for c, p in holding.items() if set(p) == set(ORDERS)}
    best = min(annual, key=lambda c: (-min(map(F, annual[c].values())), c))
    return dict(
        studies=studies,
        annual=annual,
        annual_best=best,
        annual_target=sum(min(map(F, p.values())) >= 10 for p in annual.values()),
        holding=both,
    )


def frozen_context(root: Path, archive: Row) -> Row:
    parent = run.sha256(root / "archive-receipt.json")
    stamp = root / "archive-context.json"
    data = root / "archive-context.bin"
    if not stamp.exists():
        save_binary(data, archive_context(archive))
        freeze(stamp, dict(archive_receipt_sha256=parent, sha256=run.sha256(data)))
    receipt = run.read_json(stamp)
    require(receipt["archive_receipt_sha256"] == parent, "different archive source")
    value: Row = read_binary(data, receipt["sha256"])
    return value


def write_report(root: Path, st: Row, result: Row, bias: Row) -> None:
    configs, scores, panels = result["configs"], result["scores"], result["panels"]
    ranks, frontier, best = result["ranks"], result["pareto"], result["highest_covered_rp"]
    controls = {terms(configs[c])[0]: c for c in st["controls"]}
    archive = result["archive"]
    lines = [
        "# Выход из почасового топа",
        "",
        "Ноябрь 2024 — октябрь 2026 UTC. В каждой ячейке сначала O→H→L→C, затем O→L→H→C. "
        "Каждая траектория начинается с пустых позиций и обрабатывает 2 849 453 500 записей "
        "по 5 212 парам семи бирж.",
        "",
        "Средний месячный RP равен 100 × чистый RP всех закрытий / 24 / пик одновременного spent. "
        "RP включает обе комиссии. Удержание измерено в сутках на каждый вложенный USDT. "
        "Открытые позиции занимают капитал вплоть до конца периода. Для полного покрытия "
        "требуется BUY или SELL в каждом из 150 бирже-месяцев с данными в обоих порядках цен.",
        "",
        "Цель ≥10% в обоих порядках и полный охват достигнуты у "
        f"**{sum(v['goal'] for v in scores.values())} "
        f"из {len(configs)}** настроек.",
    ]
    if best:
        s = scores[best]
        lines.extend(
            [
                "",
                f"Максимальный RP при полном покрытии у `{best}`. "
                f"Средний RP {two(s, 'pct')}%, удержание {two(s, 'holding')} суток. "
                f"До цели в худшем порядке {fmt(max(0, 10 - F(s['rp'])), 3)} п. п.",
            ]
        )
    if result["choice"]:
        cid = result["choice"]
        lines.extend(
            [
                "",
                f"Кратчайшее удержание среди достигших цели у `{cid}`, "
                f"{two(scores[cid], 'holding')} суток.",
            ]
        )
    lines.extend(
        [
            "",
            "## Все 18 настроек",
            "",
            "Снижение индивидуального TP вступает в силу при первом выходе из топа и действует до "
            "полного закрытия позиции. Часовая отсрочка может сохранить одну уже стоящую докупку. "
            "«При вытеснении» требует оценку, «в обоих случаях» допускает её отсутствие.",
            "",
            "| Настройка | Снижение TP, п. п. | Оставшийся BUY | RP/пик spent в месяц, % | "
            "Δ RP, п. п. | Удержание, сутки | Δ удержания, сутки | Активные бирже-месяцы | "
            "Исполнено отсроченных BUY | Закрытия со сниженным TP |",
            "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for cid in ranks:
        family, cut, policy = terms(configs[cid])
        s = scores[cid]
        ref = scores[controls[family]]["orders"]
        diff = {
            k: " / ".join(fmt(F(s["orders"][o][k]) - F(ref[o][k]), 3) for o in ORDERS)
            for k in ("pct", "holding")
        }
        counts = {
            k: " / ".join(str(panels[cid][o].get("rank_counts", {}).get(k, 0)) for o in ORDERS)
            for k in ("retained_buy_fills", "reduced_tp_closures")
        }
        lines.append(
            f"| `{cid}` | {cut} | {BUY_LABELS[policy]} | {two(s, 'pct')} | {diff['pct']} | "
            f"{two(s, 'holding')} | {diff['holding']} | {two_int(s, 'active')}/150 | "
            f"{counts['retained_buy_fills']} | {counts['reduced_tp_closures']} |"
        )
    lines += [
        "",
        "## Совместный выбор по RP и удержанию",
        "",
        "На границе Парето находятся варианты с полным охватом, для которых ни один другой "
        "вариант одновременно не улучшает меньший RP и не сокращает большее удержание при "
        "строгом улучшении хотя бы одного показателя.",
        "",
    ]
    lines += [
        f"- `{c}` · RP {fmt(scores[c]['rp'], 3)}% · удержание {fmt(scores[c]['days'], 3)} суток."
        for c in frontier
    ]
    lines += [
        "",
        "## Сопоставление с прежними прогонами",
        "",
        f"Сверены {archive['paired']} пар исторических траекторий на том же составе и периоде. "
        f"Полный охват имели {archive['fully_covered']}. В галерее всех составов и периодов "
        f"проверена принадлежность {sum(x[2] for x in archive['cohorts'])} результатов.",
        "",
        "| Архив | Конфигурация | RP, % | Активные бирже-месяцы |",
        "|---|---|---:|---:|",
    ]
    for title, name in (
        ("Максимальный RP", archive["best"]),
        ("Максимальный RP при полном охвате", archive["best_covered"]),
    ):
        if name:
            pair = archive["rankings"][name]
            lines.append(
                f"| {title} | `{name.replace('|', ' / ')}` | "
                + " / ".join(fmt(pair[o][0], 3) for o in ORDERS)
                + " | "
                + " / ".join(str(pair[o][1]) for o in ORDERS)
                + " |"
            )
    context = result["archive_context"]
    year_id = context["annual_best"]
    year = context["annual"][year_id]
    lines.extend(
        [
            "",
            f"За ноябрь 2025 — октябрь 2026 на 5 212 парах рассмотрены "
            f"{len(context['annual'])} пар годовых траекторий. Цель в обоих порядках достигнута "
            f"у {context['annual_target']}. Лучший годовой вариант — `{year_id}`, "
            + " / ".join(fmt(year[o], 3) for o in ORDERS)
            + "%.",
            "",
            f"У {len(context['holding'])} архивных двухлетних сравнений проверено точное "
            "удержание по событиям. У остальных "
            f"{archive['paired'] - len(context['holding'])} сохранено удержание по минутным "
            "балансам. В точный рейтинг удержания входят варианты с обоими событийными "
            "интегралами. Год и два года оцениваются раздельно.",
        ]
    )
    points: dict[tuple[F, F], list[str]] = {}
    for c, point in result["combined_frontier"].items():
        points.setdefault((F(point["rp"]), F(point["days"])), []).append(c)
    lines.extend(
        [
            "",
            "Среди двухлетних вариантов с подтверждённым удержанием и полным охватом "
            "остались следующие различные сочетания RP и удержания на границе Парето.",
            "",
        ]
    )
    for (rp, days), names in sorted(points.items(), reverse=True):
        name = min(names, key=lambda c: (c not in configs, c))
        lines.append(
            f"- `{name}` · {fmt(rp, 3)}% · {fmt(days, 3)} суток · настроек с такими "
            f"значениями {len(names)}."
        )
    improvements = result["paired_improvements"]
    lines.extend(
        [
            "",
            f"У {len(improvements)} из 16 изменений относительно своего контроля "
            "средний RP вырос в обоих порядках цен, удержание одновременно сократилось "
            "или осталось прежним, полный охват сохранён.",
        ]
    )
    if improvements:
        lines.extend(
            [
                "",
                "На обоих порядках этот результат дали "
                + ", ".join(f"`{c}`" for c in improvements)
                + ".",
            ]
        )
    lines += [
        "",
        "## Последовательная проверка",
        "",
        "Порядок восьми совместных настроек определён по первым 12 месяцам одиночных тестов. "
        "Модель объединяет информацию двух контролей и обоих порядков цен.",
        "",
        "| Проверочный квартал | Предварительный выбор | RP, % | Удержание, сутки | Покрытие |",
        "|---|---|---:|---:|---:|",
    ]
    for fold in result["folds"]:
        c = fold["choice"]
        s = fold["scores"][c]
        lines.append(
            f"| {fold['months'][0]} … {fold['months'][-1]} | `{c}` | {two(s, 'pct')} | "
            f"{two(s, 'holding')} | {two_int(s, 'active')}/{s['possible']} |"
        )
    lines += [
        "",
        "## Неопределённость результата",
        "",
        "Байесовский блочный бутстрэп использует общие веса календарных блоков для обоих порядков, "
        "пик spent зафиксирован на фактическом уровне. Интервал разницы парный. "
        "Эти оценки условны на наблюдаемой истории.",
        "",
        "| Вариант | Блок, мес. | 95% интервал меньшего RP, % | Обе цели, % выборок | "
        "95% интервал изменения к контролю, п. п. |",
        "|---|---:|---:|---:|---:|",
    ]
    for c in dict.fromkeys([*controls.values(), *frontier, *([best] if best else [])]):
        for n, experiment in result["bayes"].items():
            row = experiment["rows"][c]
            lo, _, hi = row["rp_interval_pct"]
            diff_band = row.get("delta_interval_pp")
            delta = f"{fmt(diff_band[0])} … {fmt(diff_band[2])}" if diff_band else "контроль"
            lines.append(
                f"| `{c}` | {n} | {fmt(lo)} … {fmt(hi)} | "
                f"{fmt(F(100 * row['target_draws'], experiment['draws']))} | {delta} |"
            )
    lines.extend(
        [
            "",
            "| Панель | Сравнений | Траекторий | PBO | DSR при полном переборе OHLC / OLHC | "
            "DSR при эффективном числе испытаний OHLC / OLHC |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for name, tests in bias.items():
        c = result["choice"] or best
        alias = tests["aliases"].get(c)
        vals = {}
        for k in ("raw", "effective"):
            dsr = [tests["dsr"][o]["rows"].get(alias, {}).get(k) for o in ORDERS]
            vals[k] = " / ".join(fmt(100 * x, 3) + "%" if x is not None else "—" for x in dsr)
        lines.append(
            f"| {name} | {tests['raw']} | {tests['unique']} | {fmt(100 * tests['pbo']['pbo'])}% | "
            f"{vals['raw']} | {vals['effective']} |"
        )
    lines += [
        "",
        "PBO измеряет, как часто победитель по обучающим кварталам опускается ниже медианы "
        "на отложенных. DSR относится к выбранной выше конфигурации и учитывает множественный "
        "перебор. В истории уже отбирали базовые конфигурации, поэтому проверка ретроспективная. "
        "[Сделки по биржам](EXCHANGE_TRADES.md) · [Точные результаты](comparison.bin)",
    ]
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    exchange = [
        "# Торговая активность по биржам",
        "",
        "Число записей и доступность измерены на фактическом составе. Слева OHLC, справа OLHC. "
        "Помесячные BUY, SELL и покрытие для всех вариантов сохранены в comparison.bin.",
        "",
    ]
    for c in ranks:
        exchange.extend(
            [
                f"## {c}",
                "",
                "| Биржа | Записей | Активных месяцев | Месяцев с данными | BUY | SELL | "
                "Удержание вложенного USDT, суток |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for v in VENUES:
            a, b = [result["exchanges"][c][o][v] for o in ORDERS]
            hold = " / ".join(fmt(panels[c][o]["venues"][v]["event_holding_days"]) for o in ORDERS)
            exchange.append(
                f"| {v} | {a['records']} | {a['active']} / {b['active']} | {a['available']} | "
                f"{a['buys']} / {b['buys']} | {a['sells']} / {b['sells']} | {hold} |"
            )
        exchange.append("")
    for which in ("best_covered", "best"):
        name = archive[which]
        if name is None or (which == "best" and name == archive["best_covered"]):
            continue
        exchange.extend(
            [
                f"## Архивный лидер {name}",
                "",
                "| Биржа | Месяцев с данными | Активных месяцев | BUY | SELL |",
                "|---|---:|---:|---:|---:|",
            ]
        )
        by_order = archive["venue_counts"][name]
        for venue in VENUES:
            available = result["exchanges"][ranks[0]][ORDERS[0]][venue]["available"]
            trade_columns = [
                " / ".join(str(by_order[o][venue][k]) for o in ORDERS)
                for k in ("active", "buys", "sells")
            ]
            exchange.append(f"| {venue} | {available} | " + " | ".join(trade_columns) + " |")
        exchange.append("")
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(exchange) + "\n")


def two_int(s: Row, name: str) -> str:
    return " / ".join(str(s["orders"][o][name]) for o in ORDERS)


def publish(root: Path, st: Row, groups: Row, stages: Row) -> None:
    series, panels, evidence, configs = audit(root, dict(st, required=stages), groups, [])
    require(len(configs) * len(ORDERS) == TOTAL, "missing factorial paths")
    scores = {c: score(p, 0, 24) for c, p in series.items()}
    exchanges = audit_totals(scores, panels, series, st["records"])
    ordered = ranking(scores)
    frontier = pareto(scores)
    best = (
        min(frontier, key=lambda c: (-F(scores[c]["rp"]), F(scores[c]["days"]), c))
        if frontier
        else None
    )
    families = {terms(configs[c])[0]: c for c in st["controls"]}
    refs = {
        c: (None if c in st["controls"] else families[terms(cfg)[0]]) for c, cfg in configs.items()
    }
    bayes = {str(n): posterior(panels, coverage()["months"], n, references=refs) for n in (3, 6)}
    folds = walk_forward(root, series, ranker=ranking, scorer=score)
    local = money_paths(series)
    old, archive = archived_comparison(root, st["archive_edition"], venue_counts=True)
    context = frozen_context(root, archive)
    occupied = load_holding(root, st, archive)
    exact = {
        c: {o: v[o]["days"] for o in ORDERS}
        for c, v in occupied.items()
        if all(v[o]["days"] is not None for o in ORDERS)
    }
    require(
        all(exact.get(c) == v for c, v in context["holding"].items()),
        "native holdings differ from previously published integrals",
    )
    context = dict(context, holding=exact)
    require(set(old).isdisjoint(local), "duplicate archive identities")
    covered = {
        c: p for c, p in old.items() if all(archive["rankings"][c][o][1] == 150 for o in ORDERS)
    }
    covered.update({c: p for c, p in local.items() if scores[c]["active"] == 150})
    improvements = []
    for c in ordered:
        ref = refs[c]
        if (
            ref is not None
            and scores[c]["active"] == 150
            and all(
                F(scores[c]["orders"][o]["pct"]) > F(scores[ref]["orders"][o]["pct"])
                and F(scores[c]["orders"][o]["holding"]) <= F(scores[ref]["orders"][o]["holding"])
                for o in ORDERS
            )
        ):
            improvements.append(c)
    bias = {
        n: selection_bias(paths)
        for n, paths in (
            ("local", local),
            ("all_covered", covered),
            ("archive_and_local", {**old, **local}),
        )
    }
    save_binary(root / "selection-bias.bin", bias)
    result = dict(
        schema="grid-rank-exit-comparison-v1",
        study_sha256=run.sha256(root / "study.json"),
        runner_sha256=run.sha256(root / "runner.json"),
        ledger_sha256=run.sha256(root / "runs-verified.json"),
        decision_sha256=run.sha256(root / "joint-decision.json"),
        configs=configs,
        monthly=series,
        scores=scores,
        evidence=evidence,
        panels=panels,
        exchanges=exchanges,
        ranks=ordered,
        pareto=frontier,
        combined_frontier=combined_frontier(scores, archive, context["holding"]),
        paired_improvements=improvements,
        choice=ordered[0] if scores[ordered[0]]["goal"] else None,
        highest_covered_rp=best,
        folds=folds,
        bayes=bayes,
        archive=archive,
        archive_context=context,
        archive_holding_receipt_sha256=run.sha256(root / "archive-holding.json"),
        archive_receipt_sha256=run.sha256(root / "archive-receipt.json"),
        bias_sha256=run.sha256(root / "selection-bias.bin"),
    )
    save_binary(root / "comparison.bin", result)
    write_report(root, st, result, bias)
    publish_cards(root, groups, scores, evidence, "grid-rank-exit-results-v1")
