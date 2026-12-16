"""Reconcile original-position exit times and publish the two-year paired comparison."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _verified_results
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery, uid
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_fast import ARMS, BASES, PARENT, PARENT_SHA, SCHEMA
from scripts.run_tp_minute import freeze
from scripts.top_cadence_report import atomic_text
from scripts.tp_exit_reprice_report import md_row
from scripts.tp_fast_archive import freeze_archive
from scripts.tp_fast_bayes import posterior
from scripts.tp_fast_metrics import episode_stats
from scripts.tp_leaders_report import ranking
from scripts.tp_minute_report import analyze, coverage, fmt
from scripts.venue_seats_report import VENUES, principal_and_time

Row = dict[str, Any]
Panel = dict[str, dict[str, Row]]
BASE_NAMES = {
    "A": "Общий топ-10, TP биржи 6%",
    "D10": "Места биржам, топ-10",
    "D12": "Места биржам, топ-12",
}
SUFFIX = {
    "control": "контроль",
    "each": "каждая цена",
    "age": "каждая цена и TP 4% после 30 суток",
    "depth": "каждая цена и глубина 50%",
}


def name(label: str) -> str:
    base, variant = label.split("/")
    return (
        BASE_NAMES[base]
        + " · "
        + (
            ("контроль 1 мин" if base == "A" else "контроль на сигнале")
            if variant == "control"
            else SUFFIX[variant]
        )
    )


def original_frame(stamp: Path, sha: str, cid: str) -> Row:
    receipt = run.read_json(verified(stamp, sha))
    ex = receipt["execution"]
    directory = Path(ex["result_dir"])
    summary = run.read_json(verified(directory / "summary.json", ex["summary_sha256"]))
    require(
        ex["exit_code"] == 0
        and not ex["cancelled"]
        and not ex["resource_error"]
        and summary["processed_records"] == 2849453500
        and summary["audit"]["source_sha256_verified"],
        "unverified original financial data",
    )
    (frame,) = [v for v in engine_results(directory, summary) if v["id"] == cid]
    return frame


def signed_episodes(frame: Row, labels: list[str], start: int, end: int) -> tuple[list[Row], Row]:
    cyc = frame["aggregate_cycles"]
    rows = cyc["tp_exit_episodes_v1"]
    counts: Counter[tuple[int, str]] = Counter()
    scopes = ["total", *labels]
    for e in rows:
        t = e["start_ms"]
        require(
            start <= t < end
            and e["scope"] in scopes
            and (e["last_fill_ms"] is None or e["last_fill_ms"] < end),
            "unbound TP exit",
        )
        month = datetime.fromtimestamp(t // 1000, UTC).replace(day=1, hour=0, minute=0, second=0)
        counts[int(month.timestamp()) * 1000, e["scope"]] += 1
    signals = {
        (m, v): n
        for m, vals in cyc["monthly_tp_signals_v1"]
        for v, n in zip(scopes, vals, strict=True)
        if n
    }
    require(counts == signals, "original TP episodes do not match monthly signal counts")
    return rows, {v: episode_stats([e for e in rows if e["scope"] == v]) for v in scopes}


def audit(root: Path) -> tuple[Panel, Row]:
    pub = run.read_json(root / "publication.json")
    st = run.read_json(verified(root / "study.json", pub["study_sha256"]))
    checks = run.read_json(verified(Path(st["validation"]["path"]), st["validation"]["sha256"]))
    require(
        pub["status"] == "VERIFIED"
        and pub["schema"] == SCHEMA
        and checks["status"] == "VERIFIED"
        and checks["binary_sha256"] == st["binary"]["sha256"]
        and pub["cases"] == pub["total_cases"] == 20
        and not pub["reused_controls"]
        and set(pub["groups"]) == {f"{a}/{o}" for a in ARMS for o in ORDERS},
        "incomplete two-year exit study",
    )
    cases: Panel = {}
    cover = coverage()
    parity = 0
    for key, sha in sorted(pub["groups"].items()):
        family, policy, order = key.split("/")
        group = "/".join([family, policy])
        each = family.endswith("-each")
        configs = st["configs"][group]
        stage = root / "runs" / key
        receipt = run.read_json(verified(stage / "verified.json", sha))
        ex = receipt["execution"]
        require(
            receipt["records"] == st["records"]
            and receipt["cases"] == len(configs)
            and receipt["identity"]
            == dict(study=pub["study_sha256"], scenario=key, first=0, end=len(configs))
            and ex["binary_sha256"] == st["binary"]["sha256"]
            and ex["exit_code"] == 0
            and not ex["resource_error"]
            and not ex["cancelled"],
            "native group identity mismatch",
        )
        plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
        ref = st["references"][f"{family}/{order}"]
        expected = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
        eng = Path(ex["result_dir"])
        expected.update(configurations=configs, output_dir=str(eng), resume=plan["resume"])
        if policy == "minute":
            expected["pending_sell_reprice_minutes_v1"] = 1
        require(expected == plan and type(plan["resume"]) is bool, "run differs from approved arm")
        sm = run.read_json(verified(eng / "summary.json", ex["summary_sha256"]))
        require(
            sm["intraminute_order_v1"] == order.upper()
            and sm["record_exit_episodes_v1"]
            and bool(sm.get("reprice_on_each_observation_v1")) == each
            and sm.get("pending_sell_reprice_minutes_v1", 0) == int(policy == "minute")
            and sm["execution_model"] == "limit_orders_v1"
            and sm["record_tp_signals_v1"]
            and sm["record_tp_sell_wait_v1"],
            "wrong engine policy",
        )
        binds = read_binary(stage / "results.bin", receipt["results_sha256"])
        frames = _verified_results(
            dict(sm, statistics_calendar_scope="venue_own_observed_span_v1"),
            configs,
            plan["sources"],
            full_history=False,
            expected_records=st["records"],
            statistics_required=True,
            binary_sha256=st["binary"]["sha256"],
            result_dir=eng,
        )
        for cfg, frame in zip(configs, frames, strict=True):
            cid = cfg["id"]
            base = next(
                k
                for k, ident in BASES.items()
                if cid == ident or cid in (ident + "-age30-tp4", ident + "-d50")
            )
            variant = (
                "control"
                if not each
                else "age"
                if "holding_tp_cap_v1" in cfg
                else "depth"
                if cfg["grid_depth_pct"] == "50"
                else "each"
            )
            label = base + "/" + variant
            require(
                binds[cid]
                == dict(
                    config_id=cid, trade_hash=frame["trade_hash"], pairs=frame["pair_fingerprint"]
                )
                and frame["portfolio_selection"]["top_k"] == cfg["portfolio_selection_v1"]["top_k"]
                and bool(frame["portfolio_selection"].get("one_per_venue")) == (base != "A")
                and F(frame["grid_depth_pct"]) == F(cfg["grid_depth_pct"])
                and ("holding_tp_counts" in frame) == (variant == "age"),
                "configuration evidence differs",
            )
            episodes, scoped = signed_episodes(frame, sm["venue_order"], *st["window"])
            if not each:
                ctl = st["archived_controls"][f"{base}/{order}"]
                before = original_frame(Path(ctl["path"]), ctl["sha256"], cid)
                financial = dict(
                    frame,
                    aggregate_cycles={
                        k: v
                        for k, v in frame["aggregate_cycles"].items()
                        if k != "tp_exit_episodes_v1"
                    },
                )
                require(
                    before == financial,
                    f"control mismatch in {label}/{order}: "
                    + ", ".join(
                        k
                        for k in before.keys() | financial.keys()
                        if before.get(k) != financial.get(k)
                    ),
                )
                parity += 1
            row = analyze(frame, cover, base[0], policy, fresh=True, additional_review=each)
            row.update(
                record=uid(root.name, key, cid),
                episodes=episodes,
                episode_stats=scoped,
                venue_episodes=episode_stats([e for e in episodes if e["scope"] != "total"]),
                age_counts=frame.get("holding_tp_counts"),
            )
            dest = cases.setdefault(label, {})
            require(order not in dest, "duplicate experiment")
            dest[order] = row
    require(
        parity == 6 and len(cases) == 10 and all(set(v) == set(ORDERS) for v in cases.values()),
        "incomplete paired study",
    )
    return cases, cover


def historical(
    root: Path, *, parent: Path = PARENT, parent_sha: str = PARENT_SHA
) -> tuple[Row, list[Row]]:
    ref = freeze_archive(root, coverage(), parent=parent, parent_sha=parent_sha)
    verified(DEFAULT.parent / ref["edition"] / "manifest.json", ref["edition"])
    old = read_binary(root / "historical-comparison.bin", ref["sha256"])
    require(
        old["edition"] == ref["edition"] and len(old["paired_two_year"]) == ref["paired"],
        "wrong historical catalog",
    )
    finalists = []
    for pair in old["paired_two_year"]:
        if pair["coverage_floor"] != 150:
            continue
        directory = root.parent / pair["study"]
        publication = run.read_json(directory / "publication.json")
        paths = {}
        for order in ORDERS:
            key = pair["scenario"] + "/" + order
            frame = original_frame(
                directory / "runs" / key / "verified.json", publication["groups"][key], pair["id"]
            )
            total = frame["total"]
            principal, _ = principal_and_time(total, frame["balances"]["total"])
            cost = F(frame["portfolio_selection"]["inventory_cost_minutes"])
            rp = F(total["realized_gross"]) - F(total["fees"]) + F(total["spent"]) / 500
            require(
                100
                * rp
                / 24
                / F(total["spent_max"] if "spent_max" in total else total["peak_spent"])
                == F(pair["orders"][order]["rp_pct"]),
                "historical leader does not match",
            )
            paths[order] = str(cost / principal / 1440)
        finalists.append(dict(**pair, days=paths))
    return old, finalists


def table(*headers: str) -> list[str]:
    return [md_row(*headers), md_row(*(["---"] * len(headers)))]


def probability_percent(count: int, draws: int) -> str:
    if count == 0:
        return f"0 из {draws:,}".replace(",", " ")
    if 100 * count < draws / 10:
        return "<0,1"
    return fmt(100 * count / draws, 1)


def reports(root: Path, cases: Panel, cover: Row) -> None:
    ranks = ranking(cases)
    old, old_full = historical(root)
    bayes = {str(b): posterior(cases, cover["months"], b) for b in (3, 6)}
    prior = old["paired_two_year"]
    met = sum(r["meets_goal"] for r in ranks)
    best_old = prior[0]
    best = max(ranks, key=lambda r: F(r["rp"]))
    tradable = [r for r in ranks if r["active"] == 150]
    lines = [
        "# Общий TP и срок удержания открытой позиции",
        "",
        "Ноябрь 2024 — октябрь 2026, UTC. Пустой старт, 5 212 пар, семь бирж. "
        "В каждой траектории обработано 2 849 453 500 минутных записей. "
        "Среднемесячный RP = 100 × чистый результат закрытий за два года / 24 / "
        "максимальный одновременный spent. "
        "Обе комиссии входят в RP. Удержание учитывает стоимость и длительность всех "
        "вложений, включая открытые остатки до конца наблюдения.",
        "",
        f"До эксперимента в архиве было {old['studies']} исследований и "
        f"{old['trajectories']} сохранённых траекторий. "
        f"Сопоставимых двухлетних пар сценариев {len(prior)}, с торговлей во все 150 "
        f"доступных бирже-месяцев в обоих порядках — {len(old_full)}. "
        f"Прежний максимум по худшему порядку {fmt(best_old['rp_floor'])}%. "
        f"В новом сравнении максимум {fmt(best['rp'])}% у варианта «{name(best['label'])}». "
        f"Полное покрытие есть у {len(tradable)} из 10 вариантов. Цель по RP и активности "
        f"достигнута у {met}.",
        "",
        "Все шесть контролей совпали с архивом по каждому исходному полю, помесячным суммам "
        "и хешам сделок. "
        "В таблицах сначала указан O→H→L→C, затем O→L→H→C. Вариант «каждая цена» меняет "
        "оставшийся SELL только после проверки прежней заявки. "
        "Глубина и возрастной TP проверены отдельно при том же порядке перевыставления.",
        "",
    ]
    lines += table(
        "Вариант",
        "Средний месячный RP, %",
        "Удержание вложенной единицы, дни",
        "Активные бирже-месяцы из 150",
        "Наибольшая доля средств × время, %",
        "Карточки",
    )
    for label, paths in cases.items():
        seq = [paths[o] for o in ORDERS]
        lines.append(
            md_row(
                name(label),
                " / ".join(fmt(r["money"]["pct"]) for r in seq),
                " / ".join(fmt(r["days"]) for r in seq),
                " / ".join(str(r["coverage"]) for r in seq),
                " / ".join(VENUES[r["largest"]] + " " + fmt(r["largest_share"]) for r in seq),
                " / ".join(
                    f"[{o.upper()}](http://127.0.0.1:8888/module1/backtesting/?record={paths[o]['record']})"
                    for o in ORDERS
                ),
            )
        )
    lines += ["", "## Изменение одного правила", ""] + table(
        "Вариант", "С чем сравниваем", "Δ RP, п.п.", "Δ удержания, дни", "Δ бирже-месяцев"
    )
    for label, paths in cases.items():
        base, variant = label.split("/")
        if variant == "control":
            continue
        reference = base + ("/control" if variant == "each" else "/each")
        pairs = [(paths[o], cases[reference][o]) for o in ORDERS]
        lines.append(
            md_row(
                name(label),
                name(reference),
                " / ".join(fmt(F(a["money"]["pct"]) - F(b["money"]["pct"])) for a, b in pairs),
                " / ".join(fmt(F(a["days"]) - F(b["days"])) for a, b in pairs),
                " / ".join(str(a["coverage"] - b["coverage"]) for a, b in pairs),
            )
        )
    lines += ["", "## Закрытая прибыль, вложения и остатки", ""] + table(
        "Вариант",
        "Порядок",
        "Чистый RP, USDT",
        "RP / 24, USDT",
        "Пик spent",
        "spent на конец",
        "Покупки / продажи",
        "Открыто / с устаревшей ценой",
        "Позиции, достигшие срока / сниженные SELL",
    )
    venues = [
        "# Исполненные сделки по биржам",
        "",
        "Месяц активен при хотя бы одном исполненном BUY или SELL. Доступные месяцы "
        "определены по ценам исходного архива. "
        "Доля RP — доля биржи в чистом RP портфеля, включая убытки закрытий. Доля средств × "
        "время включает открытые остатки.",
        "",
    ]
    venues += table(
        "Вариант",
        "Порядок",
        "Биржа",
        "BUY",
        "SELL",
        "Активно / доступно",
        "Удержание, дни",
        "Средства × время, %",
        "RP, USDT",
        "Доля RP, %",
        "Открытые позиции",
        "Их spent",
    )
    monthly = [
        "",
        "## Помесячные исполнения BUY / SELL",
        "",
        "Прочерк означает отсутствие данных в этом месяце. 0/0 означает наличие данных и "
        "отсутствие сделок.",
        "",
    ]
    monthly += table("Вариант", "Порядок", "Месяц UTC", *VENUES.values())
    timings = [
        "",
        "## От сигнала до последнего SELL исходных позиций",
        "",
        "Длительность — разность календарных минут сигнала и последней продажи. Ноль "
        "означает исполнение в ту же минуту. "
        "Медиана и максимум рассчитаны по завершённым выходам с исходными позициями. "
        "Незавершённые выходы и их остаток указаны отдельно. При переходе к глобальному TP "
        "позиция остаётся в обоих исходных наборах. "
        "Суммирование их остатков даёт двойной счёт. Вновь открытая позиция относится к "
        "следующему выходу.",
        "",
    ]
    timings += table(
        "Вариант",
        "Порядок",
        "Выход",
        "Сигналы",
        "Завершено",
        "В ту же минуту",
        "Медиана, мин",
        "Максимум, мин",
        "Незавершено / пустых",
        "Осталось позиций",
        "Их spent",
    )
    for label, paths in cases.items():
        for order, v in paths.items():
            head = [name(label), order.upper()]
            m = v["money"]
            lines.append(
                md_row(
                    *head,
                    fmt(m["rp"]),
                    fmt(m["mean_rp"]),
                    fmt(m["peak_spent"]),
                    fmt(v["spent"]),
                    f"{m['buys']} / {m['sells']}",
                    f"{v['open']} / {v['stale']}",
                    " / ".join(map(str, v["age_counts"])) if v["age_counts"] is not None else "—",
                )
            )
            for k, z in {"Биржи вместе": v["venue_episodes"], **v["episode_stats"]}.items():
                timings.append(
                    md_row(
                        *head,
                        "Портфель" if k == "total" else VENUES.get(k, k),
                        z["signals"],
                        z["completed"],
                        z["same_minute"],
                        fmt(z["median_minutes"], 1),
                        z["max_minutes"] if z["max_minutes"] is not None else "—",
                        f"{z['unfinished']} / {z['empty']}",
                        z["open_positions"],
                        fmt(z["remaining_spent"]),
                    )
                )
            for k, s in v["venues"].items():
                venues.append(
                    md_row(
                        *head,
                        VENUES[k],
                        s["buys"],
                        s["sells"],
                        f"{s['active']} / {s['available']}",
                        fmt(s["days"]),
                        fmt(s["share"]),
                        fmt(s["rp"]),
                        fmt(100 * F(s["rp"]) / F(m["rp"]) if F(m["rp"]) else None),
                        s["open"],
                        fmt(s["spent"]),
                    )
                )
            for i, month in enumerate(cover["months"]):
                cells = [v["venues"][k]["months"][i] for k in VENUES]
                monthly.append(
                    md_row(*head, month, *(f"{b}/{s}" if n else "—" for n, b, s, _ in cells))
                )
    lines += [
        "",
        "## Каждый год непрерывного прогона",
        "",
        "Позиции переходят между годами. Для каждого из двух срезов использован "
        "пик spent внутри соответствующих 12 месяцев.",
        "",
    ]
    lines += table(
        "Вариант",
        "Порядок",
        "Начало года UTC",
        "Средний RP / пик, %",
        "RP, USDT",
        "Пик spent",
        "Месяцы с RP > 0",
        "Активные / доступные бирже-месяцы",
    )
    for label, paths in cases.items():
        for order, record in paths.items():
            for year, y in record["years"].items():
                lines.append(
                    md_row(
                        name(label),
                        order.upper(),
                        year,
                        fmt(y["pct"]),
                        fmt(y["rp"]),
                        fmt(y["peak_spent"]),
                        y["positive_months"],
                        f"{y['coverage']} / {y['possible']}",
                    )
                )
    lines += timings + [
        "",
        "## Сопоставимые результаты архива",
        "",
        "Все сохранённые траектории разбиты по окну и составу. "
        "Пары OHLC/OLHC сопоставлены внутри одного исследования, сценария и идентификатора. "
        "Полный бинарный рейтинг двухлетних вариантов сохранён рядом с отчётом. У отдельных "
        "сценариев и неполных месяцев нет общего двухлетнего ранга.",
        "",
    ]
    lines += table(
        "Период и число пар", "Лидер по меньшему из двух RP", "Сценарий", "RP, OHLC / OLHC, %"
    )
    for cohort, row in sorted(old["best_by_window_roster"].items()):
        lines.append(
            md_row(
                cohort,
                row["id"],
                row["scenario"],
                " / ".join(fmt(row["orders"][o]["rp_pct"]) for o in ORDERS),
            )
        )
    lines += [
        "",
        "[Помесячные сделки, доля RP, удержание и вложения по семи биржам](EXCHANGE_TRADES.md)",
        "",
    ]
    lines += [
        "",
        "## Байесовская оценка устойчивости среднего RP",
        "",
        "24 месяца разделены на восемь последовательных трёхмесячных блоков. "
        "В каждом из 65 536 расчётов у блоков общие для всех вариантов и обоих порядков "
        "случайные веса Dirichlet(1,…,1). Внутри блока порядок и результаты месяцев "
        "сохранены. Для проверки чувствительности расчёт повторён на четырёх полугодиях. "
        "Знаменатель каждой траектории — её фактический двухлетний пик spent. "
        "Модель считает блоки одного размера взаимозаменяемыми и оценивает чувствительность "
        "среднего RP к весу уже наблюдавшихся периодов. "
        "Будущий пик вложений и новые рыночные режимы за пределами этих данных неизвестны. "
        "[Метод Rubin (1981)](https://doi.org/10.1214/aos/1176345338).",
        "",
        "Показаны 95%-е интервалы для меньшего RP из двух порядков. Вероятность улучшения "
        "требует превосходства в обоих порядках при одних и тех же весах. "
        "Для каждой модификации контроль указан в таблице изменения одного правила. "
        "Выбор исходных лидеров и проверка правил использовали эту же историю.",
        "",
    ]
    lines += table(
        "Вариант",
        "Блок, мес.",
        "95% интервал среднего RP, %",
        "Вероятность RP ≥ 10% в обоих, %",
        "Вероятность улучшения в обоих, %",
        "95% интервал меньшего изменения, п.п.",
    )
    for label in cases:
        for block, report in bayes.items():
            z = report["rows"][label]
            lo, _, hi = z["rp_interval_pct"]
            ci = z.get("delta_interval_pp")
            lines.append(
                md_row(
                    name(label),
                    block,
                    f"{fmt(lo)} … {fmt(hi)}",
                    probability_percent(z["target_draws"], report["draws"]),
                    probability_percent(z["improvement_draws"], report["draws"])
                    if ci is not None
                    else "—",
                    f"{fmt(ci[0])} … {fmt(ci[2])}" if ci is not None else "—",
                )
            )
    preferred = min(tradable, key=lambda r: (F(r["days"]), F(r["largest_share"]), -F(r["rp"])))
    by_profit = max(tradable, key=lambda r: F(r["rp"]))
    previous_fastest = min(old_full, key=lambda r: max(F(v) for v in r["days"].values()))
    lines += [
        "",
        "## Выбор с учётом диверсификации",
        "",
        f"Среди вариантов с торговлей во всех 150 доступных бирже-месяцах самые короткие "
        f"сроки по худшему порядку цен у «{name(preferred['label'])}» — "
        f"{fmt(preferred['days'])} суток. Среди охваченных архивных вариантов самый "
        f"короткий срок составлял {fmt(max(F(v) for v in previous_fastest['days'].values()))} "
        f"суток. Самый высокий средний RP при полном покрытии в этой проверке у "
        f"«{name(by_profit['label'])}» — {fmt(by_profit['rp'])}% по худшему порядку.",
        "",
    ]
    if (
        all(
            F(cases["D12/depth"][o]["money"]["pct"]) > F(cases["D12/each"][o]["money"]["pct"])
            for o in ORDERS
        )
        and F(preferred["rp"]) < 10
    ):
        lines += [
            "Следующая простая проверка — топ-12 с местами для бирж, прежние SELL "
            "на сигнале и глубина BUY 50% вместо 60%. У топ-12 уменьшение глубины "
            "уже повысило RP в обоих порядках при частом пересмотре SELL. "
            "Отдельный прогон покажет, переносится ли эффект на исходный порядок выхода.",
            "",
        ]
    lines.append("")
    atomic_text(root / "RESULTS.md", "\n".join(lines))
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(venues + monthly + [""]))
    save_binary(
        root / "comparison.bin",
        dict(
            rows=cases,
            ranking=ranks,
            months=cover["months"],
            archive=run.read_json(root / "historical-comparison.json"),
            historical_full_coverage=old_full,
            bayesian_block_bootstrap=bayes,
            bayesian_method=dict(
                source_sha256=run.sha256(Path(__file__).with_name("tp_fast_bayes.py")),
                measure="monthly net closed RP / realized two-year peak spent",
                weighting="paired non-overlapping equal calendar blocks",
                reference="10.1214/aos/1176345338",
            ),
            control_matches=6,
        ),
    )
    freeze(
        root / "report-receipt.json",
        dict(
            status="VERIFIED",
            trajectories=20,
            fresh=20,
            reused=0,
            publication_sha256=run.sha256(root / "publication.json"),
            files={
                n: run.sha256(root / n)
                for n in ("RESULTS.md", "EXCHANGE_TRADES.md", "comparison.bin")
            },
        ),
    )


def publish_gallery(root: Path, cases: Panel) -> None:
    from scripts.build_results_gallery import extend

    edition = extend(root / "publication.json", DEFAULT.parent)
    gallery = Gallery(DEFAULT)
    with closing(gallery.connect()) as db:
        rows = {r["uid"]: r for r in db.execute("select * from cases where study=?", (root.name,))}
        count = sum(map(len, cases.values()))
        require(
            len(rows) == count == run.read_json(root / "publication.json")["cases"],
            "incomplete publication in Streamlit",
        )
        for paths in cases.values():
            for order, v in paths.items():
                r = rows[v["record"]]
                c = gallery.blob(db, r["card"])
                require(
                    r["price_order"] == order
                    and r["pairs"] == 5212
                    and r["tp"] is not None
                    and c["trade_hash"] == v["money"]["trade_hash"]
                    and F(c["scopes"]["total"]["stats"]["monthly_rp_pct"]) == F(v["money"]["pct"]),
                    "gallery RP or trade hash differs",
                )
                for scope, d in c["scopes"].items():
                    require(
                        episode_stats(d["exit_episodes"]) == v["episode_stats"][scope],
                        "gallery exit times differ",
                    )
                    if scope != "total":
                        s = v["venues"][scope]
                        require(
                            (d["stats"]["buy_count"], d["stats"]["sell_count"])
                            == (s["buys"], s["sells"]),
                            "gallery venue trades differ",
                        )
    stamp = root / "streamlit-publication.json"
    token = run.read_json(stamp)["edition"] if stamp.exists() else edition.name
    verified(DEFAULT.parent / token / "manifest.json", token)
    freeze(
        stamp,
        dict(
            status="VERIFIED",
            edition=token,
            new_cases=count,
            publication_sha256=run.sha256(root / "publication.json"),
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--publish-gallery", action="store_true")
    args = parser.parse_args()
    panel, cover = audit(args.root)
    reports(args.root, panel, cover)
    if args.publish_gallery:
        publish_gallery(args.root, panel)
