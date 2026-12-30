"""R14. Matched single-family changes on the four verified leaders."""

from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts import stability_leader_stats as stats
from scripts import stability_validation as sv
from scripts.research_accounting_output import require
from scripts.research_sweep_statistics import month_end
from scripts.results_accounting import DAY
from scripts.run_global_tp_release import ORDERS, WINDOWS, save_binary
from scripts.stability_families import ARMS, CONTROLS
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_model import improvement, predict

Row = dict[str, Any]
FACTORS = {
    "depth": "Глубина BUY, %",
    "cap": "Число докупок",
    "coin": "TP монеты, %",
    "review": "Интервал рейтинга, мин",
}
ROSTER = {k: (ctrl.number, ctrl.config()["id"]) for k, ctrl in CONTROLS.items()}
ROSTER.update({a.family: (a.number, a.config()["id"]) for a in ARMS})


def _settings() -> dict[str, Row]:
    arms = {}
    for k, ctrl in CONTROLS.items():
        cfg = ctrl.config()
        arms[k] = dict(
            base=k,
            depth=int(cfg["grid_depth_pct"]),
            cap=0,
            coin=int(F(cfg["tp_pct"])),
            review=ctrl.review,
        )
    for a in ARMS:
        arms[a.family] = dict(arms[a.parent], **{a.change: a.value})
    return arms


def _loss(row: Row) -> F:
    """Worst UTC close-to-close change of realized profit, normalized by this run's peak."""
    bars = row["daily"]["total"]
    start, end = WINDOWS["annual" if row["months"] == 12 else "continuous"]
    require(len(bars) == (end - start) // DAY, "incomplete R14 daily RP")
    previous = worst = F(0)
    index = 0
    for total in row["monthly_rp"]:
        opening = previous
        first = start + DAY * index
        for expected in range(first, month_end(first), DAY):
            stamp, levels = bars[index]
            require(stamp == expected, "misaligned R14 UTC calendar")
            close = F(levels[1][3])
            worst = max(worst, previous - close)
            previous = close
            index += 1
        require(previous - opening == F(total), "R14 daily and monthly RP differ")
    return 100 * worst / F(row["peak"])


def _rank(paths: sv.Paths, losses: dict[str, dict[tuple[int, str], F]]) -> list[Row]:
    ranking = sv._rank(paths, include_wait=True)
    for r in ranking:
        k = r["id"]
        for n, key in ((12, "annual"), (24, "continuous")):
            r[key] = str(min(sv._rate(paths[k][n, o]) for o in ORDERS))
        r["day_loss_pct"] = str(max(losses[k].values()))

    # A sudden realized loss is an independent criterion even when Equity rises.
    def objectives(r: Row) -> tuple[Any, ...]:
        return (
            F(r["day_loss_pct"]),
            r["dd"],
            r["shock"],
            -F(r["without_best"]),
            r["hold"],
            -r["sell"],
            r["wait_days"] is None,
            r["wait_days"] or 0,
            -F(r["worst_rp"]),
        )

    # A lexicographic pass is topological for componentwise dominance.
    ordered = sorted(ranking, key=objectives)
    for i, row in enumerate(ordered):
        score = objectives(row)
        row["pareto"] = 1 + max(
            (
                p["pareto"]
                for p in ordered[:i]
                if row["coverage"] == p["coverage"]
                and row["rp_pass"] == p["rp_pass"]
                and (other := objectives(p)) != score
                and all(a <= b for a, b in zip(other, score, strict=True))
            ),
            default=0,
        )
    return sorted(
        ordered,
        key=lambda r: (
            not r["feasible"],
            -F(r["coverage"]),
            r["pareto"],
            0 if r["rp_pass"] else -F(r["worst_rp"]),
            objectives(r),
            r["id"],
        ),
    )


def _experiment(
    paths: sv.Paths,
    design: dict[str, Row],
    losses: dict[str, dict[tuple[int, str], F]],
) -> Row:
    """Shared treatment effects plus deviations by original strategy, paired by price order."""
    names = sorted(paths)
    eligible = np.array(
        [all(c["active"] == c["available"] for c in paths[k].values()) for k in names]
    )
    labels = names.copy()
    settings = [design[k] for k in names]
    probes: list[Row] = []
    for k in CONTROLS:
        if not eligible[names.index(k)]:
            continue
        cfg = design[k]
        # Interpolate depth in valid five-point increments, or transfer one TP change.
        for field, change in (("depth", 5), ("coin", 1)):
            value = cfg[field] - change
            candidate = dict(design[k], **{field: value})
            if candidate not in settings:
                probes.append(dict(parent=k, field=field, old=cfg[field], new=value))
                labels.append(f"{k}-{field}-{value}")
                settings.append(candidate)
    coords = np.asarray(
        [
            [
                (design[s["base"]]["depth"] - s["depth"]) / 10,
                int(s["cap"] == 3),
                design[s["base"]]["coin"] - s["coin"],
                int(s["review"] != design[s["base"]]["review"]),
            ]
            for s in settings
        ]
    )
    # The annual window overlaps the last four quarters of the continuous simulation.
    weights = np.random.default_rng(sv.SEED).dirichlet(np.ones(8), sv.DRAWS)
    y = np.empty((len(names), 2, 3))
    boot = np.empty((sv.DRAWS, *y.shape))
    for i, k in enumerate(names):
        for j, order in enumerate(ORDERS):
            pair = [paths[k][n, order] for n in sv.HORIZONS]
            y[i, j] = (
                float(min(map(sv._rate, pair))),
                -max(r["dd_pct"] for r in pair),
                -float(max(losses[k][n, order] for n in sv.HORIZONS)),
            )
            samples = []
            for row in pair:
                monthly = np.array([float(100 * F(x) / F(row["peak"])) for x in row["monthly_rp"]])
                blocks = monthly.reshape(-1, 3).mean(axis=1)
                w = weights[:, -len(blocks) :]
                samples.append((w @ blocks) / w.sum(axis=1))
            boot[:, i, j, 0] = np.minimum(*samples)
            boot[:, i, j, 1:] = y[i, j, 1:]
    _, _, _, _, draws, active, length = predict(
        paths,
        24,
        sv.SEED,
        sv.DRAWS,
        design=(labels, coords),
        families=np.array([s["base"] for s in settings]),
        observations=(y, eligible, boot),
    )
    robust = draws.min(axis=2)
    robust[..., 1:] = np.minimum(0, robust[..., 1:])
    points = y.min(axis=1)
    reference = points.min(axis=0) - np.maximum(1, 0.1 * np.ptp(points, axis=0))
    target = reference.copy()
    target[0] = 10
    for criterion, ref in (("exploratory", reference), ("gain", target)):
        gains = improvement(robust[:, len(names) :], points[eligible], ref)
        for j, probe in enumerate(probes):
            probe[criterion] = float(gains[:, j].mean() * active[len(names) + j])
            probe["median_rp"] = float(np.median(robust[:, len(names) + j, 0]))
    criterion = "gain" if any(p["gain"] > 0 for p in probes) else "exploratory"
    selected = sorted((p for p in probes if p[criterion] > 0), key=lambda p: -p[criterion])[:3]
    effects = {}
    for i, k in enumerate(names):
        parent = design[k]["base"]
        if parent != k:
            delta = robust[:, i, 0] - robust[:, names.index(parent), 0]
            effects[k] = np.quantile(delta, [0.05, 0.5, 0.95]).tolist()
    return dict(
        seed=sv.SEED,
        draws=sv.DRAWS,
        length=length,
        criterion=criterion,
        candidates=probes,
        next_batch=selected,
        effects=effects,
        intervals=dict(
            zip(
                names,
                np.quantile(boot[..., 0].min(axis=2), [0.05, 0.95], axis=0).T.tolist(),
                strict=True,
            )
        ),
    )


def _terms(change: Row) -> str:
    field = change["field"]
    old = "без лимита" if field == "cap" and change["old"] == 0 else change["old"]
    return f"{FACTORS[field]} · {old} → {change['new']}"


def _report(model: Row) -> str:
    exp = model["experiment"]
    cohort = model["cohorts"]["Все"]
    bias = cohort["bias"]
    pct = stats._pct
    lines = [
        "# R14 · Стабильность четырёх семейств",
        "",
        "В каждом окне чистый RP закрытий после комиссий делим на 12 или 24 месяца и на "
        "максимальный одновременный spent. Для каждого срока показан худший порядок цен. "
        "Цель требует минимум 10% во всех четырёх сценариях и хотя бы одной сделки "
        "в каждом доступном месяце каждой биржи. Сравниваем до округления.",
        "",
        "Риски показаны по худшему сценарию относительно его пика spent. Убыток RP — "
        "самое большое снижение накопленного RP между закрытиями соседних суток UTC. "
        "Просадка — отставание Equity от предыдущего максимума. Размах — максимальная "
        "разница дневных максимума и минимума среди девяти метрик портфеля. "
        "«Без дня» исключает лучший день RP, сохраняя исходный пик.",
        "",
        "Чем меньше номер слоя Парето, тем лучше при равном охвате и выполнении порога. "
        "Учитываем также среднее время удержания и ожидания SELL с весами по стоимости "
        "покупок, включая открытые остатки. Дни SELL — наименьшая по биржам и сценариям "
        "доля дней с продажами среди дней с данными.",
        "",
        "| № | Год | Два года | Без дня | Убыток RP | Просадка | Размах | Удержание, сут. "
        "| Ждали SELL, сут. | Дни SELL | Охват | Слой | Цель |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in model["ranking"]:
        wait = "—" if r["wait_days"] is None else f"{r['wait_days']:.3f}"
        lines.append(
            f"| {r['id']} | {pct(r['annual'])} | {pct(r['continuous'])} "
            f"| {pct(r['without_best'])} | {pct(r['day_loss_pct'])} | {pct(r['dd'])} "
            f"| {pct(r['shock'])} | {r['hold']:.2f} | {wait} | {pct(r['sell'])} "
            f"| {pct(100 * F(r['coverage']))} | {r['pareto']} "
            f"| {'да' if r['feasible'] else 'нет'} |"
        )
    lines += [
        "",
        "## Изменение среднего RP к своей базе, п. п.",
        "",
        "Последний столбец показывает оценку изменения минимума по четырём сценариям "
        "из иерархической модели. Четыре предыдущих столбца — фактические разницы.",
        "",
        "| Пара | Меняем одно условие | Год OHLC | Год OLHC | Два года OHLC | Два года OLHC "
        "| Модель 5%, медиана, 95% |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for effect in model["contrasts"]:
        observed = " | ".join(f"{float(F(x)):+.3f}" for x in effect["changes"])
        estimate = " / ".join(f"{x:+.3f}" for x in exp["effects"][effect["b"]])
        lines.append(
            f"| {effect['a']} → {effect['b']} | {_terms(effect)} | {observed} | {estimate} |"
        )
    pbo = bias["pbo"]
    lines += [
        "",
        "## Поправка на подбор за 24 месяца",
        "",
        f"Различных рядов {bias['unique']} из {len(bias['aliases'])}. "
        f"PBO {pct(100 * pbo['pbo'] if pbo else None)}. На 70 разбиениях восьми кварталов "
        "проверяем, как часто лидер четырёх кварталов по худшему RP попадает в нижнюю "
        "половину на остальных. DSR учитывает разброс месячного RP при фиксированном "
        "пике и число проверок в этой серии. Более ранние поиски в поправку не входят. "
        "Прочерк означает нехватку данных.",
        "",
        "| № | Интервал RP 5–95% | DSR OHLC | DSR OLHC |",
        "|---|---:|---:|---:|",
    ]
    for r in model["ranking"]:
        k = r["id"]
        lo, hi = exp["intervals"][k]
        dsr = []
        for o in ORDERS:
            value = bias["dsr"][o]["rows"].get(bias["aliases"][k], {}).get("raw")
            dsr.append(pct(100 * value if value is not None else None))
        lines.append(f"| {k} | {pct(lo)} … {pct(hi)} | {dsr[0]} | {dsr[1]} |")
    lines += [
        "",
        "## Последовательная проверка",
        "",
        "Из непрерывного двухлетнего расчёта выбираем по уже прошедшим месяцам лучший "
        "минимум двух порядков с полным охватом. Для последующих трёх месяцев сохраняем "
        "открытые позиции и берём пик только этого квартала. Значения нельзя складывать "
        "в доходность переключения стратегий.",
        "",
        "| Обучение, мес. | Выбор | RP обучения | RP в месяц следующего квартала | Охват полный |",
        "|---:|---|---:|---:|---|",
    ]
    for f in cohort["walk"]:
        k = f["choice"]
        if k is None:
            lines.append(f"| {f['train']} | — | — | — | — |")
            continue
        held = f["held_scores"][k]
        lines.append(
            f"| {f['train']} | {k} | {pct(f['train_scores'][k]['rp'])} | {pct(held['rp'])} "
            f"| {'да' if held['covered'] else 'нет'} |"
        )
    lines += [
        "",
        "## Следующая проверка",
        "",
        "Гауссовский процесс Matérn 5/2 объединяет общий эффект каждой настройки и "
        "поправку своего семейства с равными априорными дисперсиями. Корреляция порядков "
        f"задана 0,8. Байесовский бутстрэп использует {exp['draws']} общих наборов весов "
        "кварталов с учётом перекрытия периодов. Интервалы RP условны при наблюдаемых "
        "пиках. Риски фиксированы. Данные уже участвовали в подборе, и диагностика "
        "не даёт вероятности достичь цели в будущем.",
        "",
        "Для контролей с полным охватом рассматриваем промежуточную глубину BUY и "
        "снижение TP монеты на один пункт, если его ещё не проверяли в этой серии. "
        "Приоритет даёт ожидаемое расширение границы Парето по RP, дневному убытку RP "
        "и просадке Equity с поправкой на возможный охват.",
        "",
    ]
    if exp["criterion"] == "exploratory":
        lines += [
            "Модель не выявила прироста выше 10%. Ниже только исследовательские гипотезы.",
            "",
        ]
    if not exp["next_batch"]:
        lines.append("Нет новых вариантов с положительным ожидаемым улучшением.")
    for z in exp["next_batch"]:
        lines.append(
            f"- {z['parent']} · {_terms(z)} · модельная медиана худшего RP {pct(z['median_rp'])}"
        )
    return "\n".join([*lines, ""])


def analyze_families(paths: sv.Paths, out: Path) -> None:
    require(paths.keys() == ROSTER.keys(), "wrong R14 family set")
    rows = []
    for k in sorted(paths):
        cases = paths[k]
        require(cases.keys() == set(stats.CASES), "incomplete R14 scenarios")
        for key in stats.CASES:
            row = cases[key]
            require(
                row["family"] == k and (row["months"], row["order"]) == key,
                "wrong R14 scenario",
            )
            rows.append(row)
    panel = stats._match(rows, ROSTER, study="R14")
    design = _settings()
    losses = {k: {h: _loss(r) for h, r in cases.items()} for k, cases in panel.items()}
    contrasts = []
    for a in ARMS:
        baseline, variant = panel[a.parent], panel[a.family]
        contrasts.append(
            dict(
                a=a.parent,
                b=a.family,
                field=a.change,
                old=design[a.parent][a.change],
                new=a.value,
                changes=[str(sv._rate(variant[h]) - sv._rate(baseline[h])) for h in stats.CASES],
            )
        )
    model = dict(
        study="R14",
        settings=design,
        ids={k: cid for k, (_, cid) in ROSTER.items()},
        ranking=_rank(panel, losses),
        contrasts=contrasts,
        cohorts=stats._cohorts({"Все": panel}),
        experiment=_experiment(panel, design, losses),
    )
    text = _report(model)
    out.mkdir(parents=True, exist_ok=True)
    save_binary(out / "model.bin", model)
    atomic_text(out / "MODEL.md", text)
