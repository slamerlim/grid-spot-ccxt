"""Retrospective R10 single-book panel. No archive or simulator access."""

from __future__ import annotations

import math
from dataclasses import replace
from fractions import Fraction as F
from itertools import combinations, product
from pathlib import Path
from typing import Any

import numpy as np

from scripts import stability_validation as sv
from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.stability_leaders import ARMS, Arm
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_model import improvement, predict

Row = dict[str, Any]
ARMS_BY_NAME = {f"S{a.number:02}": a for a in ARMS}
CASES = tuple(product(sv.HORIZONS, ORDERS))
FACTORS = {
    "step": "Шаг, %",
    "coin": "TP монеты, %",
    "venue": "TP биржи, %",
    "depth": "Глубина, %",
    "age": "Срок докупок, сут.",
    "seats": "Резерв мест",
    "observed": "Неполные бары",
    "release": "BUY на свободных парах после биржевого TP",
    "independent": "Новый цикл TP с момента сигнала",
}


def _match(
    rows: list[Row], roster: dict[str, tuple[int, str]] | None = None, *, study: str = "R11"
) -> sv.Paths:
    if roster is None:
        study = "R10"
        roster = {k: (a.number, a.config()["id"]) for k, a in ARMS_BY_NAME.items()}
    paths: sv.Paths = {k: {} for k in roster}
    calendars: dict[int, list[int]] = {}
    for row in rows:
        key = row["family"]
        n, order = row["months"], row["order"]
        require(
            key in paths
            and type(row["number"]) is int
            and (row["number"], row["id"]) == roster[key]
            and row["buy_policy"] == "skip"
            and (n, order) in CASES
            and (n, order) not in paths[key],
            f"wrong or duplicate {study} arm",
        )
        a, b = row["monthly_active"], row["monthly_available"]
        require(
            len(row["monthly_rp"]) == len(row["monthly_peak"]) == len(a) == len(b) == n
            and calendars.setdefault(n, b) == b
            and sum(a) == row["active"]
            and sum(b) == row["available"] > 0
            and all(0 <= x <= y <= 7 for x, y in zip(a, b, strict=True))
            and sum(map(F, row["monthly_rp"])) == F(row["rp"])
            and max(map(F, row["monthly_peak"])) == F(row["peak"]) > 0
            and min(map(F, row["monthly_peak"])) >= 0
            and all(
                math.isfinite(row[f])
                for f in ("dd_pct", "shock_pct", "hold_days", "sell_pct", "best_day_pct")
            )
            and min(row["dd_pct"], row["shock_pct"], row["hold_days"]) >= 0
            and 0 <= row["sell_pct"] <= 100,
            f"inconsistent {study} monthly balances or coverage",
        )
        paths[key][n, order] = row
    require(all(len(c) == 4 for c in paths.values()), f"incomplete {study} panel")
    return paths


def _settings(a: Arm) -> Row:
    cfg = a.config()
    return dict(
        step=a.step,
        coin=a.coin,
        venue=a.venue,
        depth=a.depth,
        age=a.age,
        top=a.top,
        review=a.review,
        lower=a.lower,
        seats=int(cfg["portfolio_selection_v1"].get("one_per_venue", False)),
        observed=int(a.group != "complete"),
        restart=int(cfg.get("global_minimum_restart_v1", False)),
        departure=int("trigger" in cfg.get("rank_exit_v1", {})),
    )


def _contrasts(
    paths: sv.Paths,
    design: dict[str, Row] | None = None,
    *,
    factors: dict[str, str] = FACTORS,
) -> list[Row]:
    if design is None:
        design = {k: _settings(arm) for k, arm in ARMS_BY_NAME.items()}
    result = []
    for a, b in combinations(paths, 2):
        x, y = (design[k] for k in (a, b))
        changed = [f for f in x if x[f] != y[f]]
        if len(changed) != 1 or changed[0] not in factors:
            continue
        f = changed[0]
        if y[f] < x[f]:
            a, b, x, y = b, a, y, x
        diff = [sv._rate(paths[b][h]) - sv._rate(paths[a][h]) for h in CASES]
        result.append(dict(a=a, b=b, field=f, old=x[f], new=y[f], changes=list(map(str, diff))))
    return result


def _experiment(paths: sv.Paths, ranking: list[Row]) -> Row:
    """Prioritize one-factor probes. Guard the joint target in each posterior draw."""
    design = {k: _settings(arm) for k, arm in ARMS_BY_NAME.items()}
    # The single R8 K10 control is already available for all four paths.
    control = _settings(replace(ARMS_BY_NAME["S15"], venue=2))
    return _proposals(paths, ranking, design, [control])


def _proposals(
    paths: sv.Paths,
    ranking: list[Row],
    observed: dict[str, Row],
    other: list[Row],
    *,
    probes: dict[str, int] | None = None,
) -> Row:
    names = sorted(paths)
    design = dict(observed)
    known = [*design.values(), *other]
    minute = "release" in next(iter(design.values())) or probes is not None

    def usable(arm: Row) -> bool:
        return bool(arm.get("release", True) and arm.get("independent", True))

    eligible_coverage = (
        max(F(r["coverage"]) for r in ranking if usable(design[r["id"]])) if minute else F(1)
    )
    neighbors: list[Row] = []
    for row in ranking:
        k = row["id"]
        arm = design[k]
        if F(row["coverage"]) != eligible_coverage or not usable(arm):
            continue
        changes = (
            list(probes.items())
            if probes is not None
            else [
                (field, arm[field] + change)
                for field, delta in (("step", 1), ("coin", 1), ("venue", 1), ("depth", 5))
                for change in (-delta, delta)
            ]
        )
        for field, new in changes:
            old = arm[field]
            cfg = dict(arm, **{field: new})
            if cfg in known or (
                probes is None
                and not (
                    1 <= cfg["step"] <= cfg["coin"] <= 8
                    and 2 <= cfg["venue"] <= 6
                    and 45 <= cfg["depth"] <= 60
                )
            ):
                continue
            label = f"{k}-{field}-{new}"
            design[label] = cfg
            known.append(cfg)
            neighbors.append(dict(parent=k, field=field, old=old, new=new))
    coordinates = np.array([list(a.values()) for a in design.values()], dtype=float)
    # One shared scale per feature, based on observed settings only.
    coordinates /= np.maximum(1, np.ptp(coordinates[: len(paths)], axis=0))
    groups = np.array([a["review"] for a in design.values()])
    y = np.empty((len(paths), 2, 3))
    eligible = []
    weights = np.random.default_rng(sv.SEED).dirichlet(np.ones(8), sv.DRAWS)
    samples = np.empty((sv.DRAWS, *y.shape))
    for i, k in enumerate(names):
        cases = paths[k]
        eligible.append(all(r["active"] == r["available"] for r in cases.values()))
        for j, order in enumerate(ORDERS):
            pair = [cases[n, order] for n in sv.HORIZONS]
            y[i, j] = [
                float(min(map(sv._rate, pair))),
                -max(r["dd_pct"] for r in pair),
                -max(r["shock_pct"] for r in pair),
            ]
            values = []
            for r in pair:
                gains = [float(100 * F(v) / F(r["peak"])) for v in r["monthly_rp"]]
                blocks = np.asarray(gains).reshape(-1, 3).mean(axis=1)
                w = weights[:, -len(blocks) :]
                values.append((w @ blocks) / w.sum(axis=1))
            samples[:, i, j, 0] = np.minimum(*values)
            samples[:, i, j, 1:] = y[i, j, 1:]
    _, _, _, ok, draws, active, length = predict(
        paths,
        24,
        sv.SEED,
        sv.DRAWS,
        design=(list(design), coordinates),
        families=groups,
        observations=(y, np.array(eligible), samples),
    )
    points = y.min(axis=1)
    front = points[ok]
    robust = draws[:, len(paths) :].min(axis=2)
    robust[..., 1:] = np.minimum(robust[..., 1:], 0)
    reference = points.min(axis=0) - np.maximum(1, 0.1 * np.ptp(points, axis=0))
    area = improvement(robust, front, reference)
    target = reference.copy()
    target[0] = 10
    gain = improvement(robust, front, target)
    for j, proposal in enumerate(neighbors):
        p = float(active[len(paths) + j])
        proposal.update(
            gain=float(gain[:, j].mean() * p),
            exploratory=float(area[:, j].mean() * p),
            median_rp=float(np.median(robust[:, j, 0])),
        )
    prefer_target = any(z["gain"] > 0 for z in neighbors)
    criterion = "gain" if prefer_target else "exploratory"
    selected: list[Row] = []
    for proposal in sorted(neighbors, key=lambda z: -z[criterion]):
        if len(selected) == 3 or proposal[criterion] <= 0:
            break
        if not any(z["field"] == proposal["field"] for z in selected):
            selected.append(proposal)
    if minute and len(selected) < 3:
        # If few draws reach 10%, keep secondary probes explicitly exploratory.
        for proposal in sorted(neighbors, key=lambda z: -z["exploratory"]):
            if len(selected) == 3 or (probes is not None and proposal["exploratory"] <= 0):
                break
            if not any(z["field"] == proposal["field"] for z in selected):
                selected.append(proposal)
    return dict(
        length=length,
        seed=sv.SEED,
        draws=sv.DRAWS,
        reference=reference.tolist(),
        criterion=criterion,
        **(dict(parent_coverage=str(eligible_coverage)) if minute else {}),
        candidates=neighbors,
        next_batch=selected,
        intervals=dict(
            zip(
                names,
                np.quantile(samples[..., 0].min(axis=2), [0.05, 0.95], axis=0).T.tolist(),
                strict=True,
            )
        ),
    )


def _pct(x: Any) -> str:
    return sv._pct(x, 3).replace(".", ",")


def _report(results: Row) -> str:
    exp = results["experiment"]
    cohort = results["cohorts"]["Все"]
    study = results.get("study", "R10")
    minute = study in ("R11", "R12", "R13")
    factors = results.get("factors", FACTORS)
    wait_desc = (
        " В R11 добавлено среднее время ожидания SELL от первого сигнала TP "
        "до продажи или конца периода, взвешенное по стоимости позиции."
        if minute
        else ""
    )
    if study == "R12":
        wait_desc += (
            " M01–M14 — сохранённые контроли R11. Для N01–N10 расчёт следующего "
            "TP начинается с текущего сигнала. Непроданные позиции остаются в spent."
        )
    if study == "R13":
        wait_desc = (
            " Ожидание SELL — время от первого сигнала TP до продажи или конца периода, "
            "взвешенное по стоимости позиции. Включены только N03–N06 из R12 и P01–P12. "
            "Бар рейтинга всегда 15 минут. Изменяется частота пересмотра рейтинга."
        )
    lines = [
        "# Стабильность одиночных стратегий " + results.get("study", "R10"),
        "",
        "Для каждого старта с пустыми позициями и каждого порядка OHLC и OLHC считаем "
        "100 × чистый RP закрытий / число месяцев / одновременный пик spent. В таблице "
        "минимумы по обоим порядкам за 12 и 24 месяца и худшие значения по всем четырём "
        "сценариям. Оба окна заканчиваются в октябре 2026 UTC и перекрываются.",
        "",
        "Порог 10% и покрытие всех доступных бирже-месяцев проверяются до округления. "
        "Слои Парето сравниваются при одинаковом покрытии и выполнении порога. "
        "Чем ниже номер, тем лучше. Критерии включают RP, RP без лучшего дня при прежнем "
        "пике, просадку Equity, наибольший дневной размах любой из девяти метрик портфеля, "
        "удержание на единицу затрат и минимальную долю дней с продажей на бирже среди "
        "дней с данными. Просадка и размах делятся на пик spent." + wait_desc,
        "",
        "| № | Год | Два года | Без дня | Покрытие | Слой | Просадка | Размах | "
        "Суток | Дни SELL | Интервал RP 5–95% |" + (" Ожидание SELL, сут. |" if minute else ""),
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|" + ("---:|" if minute else ""),
    ]
    for r in results["ranking"]:
        k = r["id"]
        lo, hi = exp["intervals"][k]
        wait = "—" if r.get("wait_days") is None else f"{r['wait_days']:.3f}"
        lines.append(
            f"| {k} | {_pct(r['annual'])} | {_pct(r['continuous'])} | {_pct(r['without_best'])} "
            f"| {_pct(100 * F(r['coverage']))} | {r['pareto']} | {_pct(r['dd'])} "
            f"| {_pct(r['shock'])} | {r['hold']:.2f} | {_pct(r['sell'])} "
            f"| {_pct(lo)} … {_pct(hi)} |" + (f" {wait} |" if minute else "")
        )
    lines.extend(
        [
            "",
            "## Наблюдаемые изменения одного параметра",
            "",
            "Разница среднего RP в процентных пунктах при прочих равных. "
            + ("Для переключателей " if minute else "Для резерва и неполных баров ")
            + "0 означает выключено, 1 означает включено.",
            "",
            "| Пара | Условие | 12 OHLC | 12 OLHC | 24 OHLC | 24 OLHC |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for row in results["contrasts"]:
        values = " | ".join(f"{float(F(x)):+.3f}" for x in row["changes"])
        lines.append(
            f"| {row['a']} → {row['b']} | {factors[row['field']]} "
            f"{row['old']} → {row['new']} | {values} |"
        )
    lines.extend(
        [
            "",
            "## Поправка на подбор",
            "",
            "Диагностика за 24 месяца. PBO оценивает, как часто победитель по меньшему RP "
            "двух порядков на четырёх трёхмесячных блоках оказывается в нижней половине на "
            "оставшихся четырёх. Используем все 70 разбиений, ничьи делят вес. Идентичные пары "
            "месячных RP и пиков учитываются один раз. DSR оценивает отношение среднего "
            "месячного RP к его разбросу с поправкой на число настроек в группе. "
            "В каждой траектории пик spent фиксирован. Прочерк означает нехватку данных.",
            "",
            "| Группа | Настроек | Различных рядов | PBO | Лучший RP за 24 мес. | "
            "Его DSR OHLC / OLHC |",
            "|---|---:|---:|---:|---|---|",
        ]
    )
    for group, summary in results["cohorts"].items():
        b, k = summary["bias"], summary["leader"]
        pbo = b["pbo"]
        dsr = []
        for order in ORDERS:
            v = b["dsr"][order]["rows"].get(b["aliases"][k], {}).get("raw")
            dsr.append("—" if v is None else ">99,999%" if v > 0.99999 else _pct(100 * v))
        title = study if minute and group == "Все" else group
        lines.append(
            f"| {title} | {len(b['aliases'])} | {b['unique']} | "
            f"{_pct(100 * pbo['pbo'] if pbo else None)} | {k} | {' / '.join(dsr)} |"
        )
    lines.extend(
        [
            "",
            "## Последовательная проверка",
            "",
            (f"В группе {study} каждые три месяца " if minute else "Каждые три месяца ")
            + "выбираем наибольший худший RP среди полностью активных "
            "к дате выбора стратегий с положительным пиком. Показываем следующие три месяца "
            "при переносе позиций с пиком только этого квартала. Для сравнения тот же RP "
            "приведён к пику всех 24 месяцев, который известен лишь задним числом. "
            "Такое сравнение не входит в отбор.",
            "",
            "| Обучение, мес. | Выбор | RP обучения | За квартал от пика квартала | "
            "От пика двух лет | Полное покрытие |",
            "|---:|---|---:|---:|---:|---|",
        ]
    )
    for fold in cohort["walk"]:
        k = fold["choice"]
        if k is None:
            lines.append(f"| {fold['train']} | — | — | — | — | — |")
            continue
        held = fold["held_scores"][k]
        lines.append(
            f"| {fold['train']} | {k} | {_pct(fold['train_scores'][k]['rp'])} "
            f"| {_pct(held['rp'])} | {_pct(fold['fixed_peak_rp'])} "
            f"| {'да' if held['covered'] else 'нет'} |"
        )
    lines.extend(
        [
            "",
            "Исходные настройки уже отбирались на этих данных. Перенос позиций, пересечение "
            "окон, зависимость месячных закрытий и малые размеры групп ограничивают интерпретацию. "
            "Срезы нельзя складывать в результат переключения стратегий. PBO и DSR не измеряют "
            "вероятность достичь цели 10% в будущем.",
            "",
            "## Следующие одиночные проверки",
            "",
            "Иерархический гауссовский процесс Matérn 5/2 объединяет общую зависимость и "
            "поправки для частот пересмотра рейтинга. Корреляция порядков в модели задана 0,8. "
            f"Байесовский бутстрэп использует {exp['draws']} общих наборов весов трёхмесячных "
            "блоков, включая общий последний год. Интервалы в начале отчёта условны при "
            "наблюдаемых пиках, просадках и размахах. Оцениваем расширение области Парето "
            "по RP, просадке и размаху с поправкой на возможное покрытие. "
            + (
                (
                    "Для топ-30 или интервала 30 минут берём варианты с наибольшим покрытием "
                    if study == "R13"
                    else "Берём только варианты N01–N10 с наибольшим покрытием "
                    if study == "R12"
                    else "Берём варианты с ранним возвратом BUY и наибольшим покрытием "
                )
                + f"({_pct(100 * F(exp['parent_coverage']))}). "
                if minute
                else "Контроли должны иметь полную активность. "
            )
            + "Меняем по одному параметру, сохраняя остальные правила.",
            "",
        ]
    )
    if not exp["next_batch"]:
        lines.append("По текущим наблюдениям нет подходящих новых сравнений.")
    else:
        if exp["criterion"] == "exploratory":
            lines.append(
                "В выборках нет положительного улучшения при пороге 10%. Предложения "
                "ниже исследуют наблюдаемую границу Парето. Целевой порог сохраняется."
            )
        else:
            lines.append("Приоритет определён ожидаемым улучшением выше 10% по выборкам модели.")
        lines.append("")
        for z in exp["next_batch"]:
            label = f"- {z['parent']} · {factors[z['field']]} · {z['old']} → {z['new']}"
            if minute:
                label += f" · медиана модели для худшего RP {_pct(z['median_rp'])}"
                if not z["gain"] and exp["criterion"] == "gain":
                    label += " · дополнительная проверка без выигрыша выше порога"
            lines.append(label)
        lines.extend(["", "Это гипотезы. Их результат требует отдельного сравнения с контролем."])
    return "\n".join([*lines, ""])


def _cohorts(groups: dict[str, sv.Paths]) -> Row:
    cohorts = {}
    for name, panel in groups.items():
        walk = sv._walk(panel)
        for fold in walk:
            if k := fold["choice"]:
                start = fold["train"]
                fold["fixed_peak_rp"] = str(
                    min(
                        100
                        * sum(map(F, panel[k][24, o]["monthly_rp"][start : start + 3]))
                        / 3
                        / F(panel[k][24, o]["peak"])
                        for o in ORDERS
                    )
                )
        leader = min(panel, key=lambda k: (-min(sv._rate(panel[k][24, o]) for o in ORDERS), k))
        cohorts[name] = dict(bias=sv._bias(panel), walk=walk, leader=leader)
    return cohorts


def analyze(rows: list[Row], out: Path) -> None:
    paths = _match(rows)
    ranking = sv._rank(paths)
    for r in ranking:
        for n, name in zip(sv.HORIZONS, ("annual", "continuous"), strict=True):
            r[name] = str(min(sv._rate(paths[r["id"]][n, o]) for o in ORDERS))
    groups = {
        "Все": paths,
        "Стандартные": {k: paths[k] for k, a in ARMS_BY_NAME.items() if a.group == "standard"},
        "15 мин": {k: paths[k] for k, a in ARMS_BY_NAME.items() if a.review == 15},
        "15 мин, полные": {k: paths[k] for k, a in ARMS_BY_NAME.items() if a.group == "complete"},
        "15 мин, с пропусками": {
            k: paths[k] for k, a in ARMS_BY_NAME.items() if a.group == "observed"
        },
    }
    results = dict(
        ids={k: a.config()["id"] for k, a in ARMS_BY_NAME.items()},
        ranking=ranking,
        contrasts=_contrasts(paths),
        cohorts=_cohorts(groups),
        experiment=_experiment(paths, ranking),
    )
    text = _report(results)
    out.mkdir(parents=True, exist_ok=True)
    save_binary(out / "model.bin", results)
    atomic_text(out / "MODEL.md", text)
