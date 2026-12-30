"""Statistics and next experiments for five fully reserved LIMIT ladders."""

from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts import stability_leader_stats as stats
from scripts import stability_search_stats as search
from scripts import stability_validation as sv
from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_model import predict

Row = dict[str, Any]
FIELDS = (
    "step",
    "coin",
    "venue",
    "global_tp",
    "depth",
    "top",
    "review",
    "bar",
    "age",
    "lower",
    "observed",
    "seats",
)
# A/B share the same ranking and differ only by one venue TP point.
BASES = {
    "A": (5, 7, 5, 2, 50, 16, 120, 30, 30, 0, 1, 1),
    "B": (5, 7, 4, 2, 50, 16, 120, 30, 30, 0, 1, 1),
    "C": (5, 8, 4, 1, 55, 16, 60, 30, 21, 1, 1, 1),
    "D": (5, 8, 5, 2, 60, 20, 15, 15, 0, 0, 0, 0),
    "E": (5, 8, 5, 2, 60, 40, 60, 15, 0, 0, 0, 0),
}
FACTORS = {
    "coin": "TP монеты",
    "venue": "TP биржи",
    "global_tp": "Глобальный TP",
    "depth": "Глубина BUY",
}


def _panel(rows: list[Row]) -> dict[str, Row]:
    panel: dict[str, Row] = {
        b: dict(base=b, settings=dict(zip(FIELDS, v, strict=True)), cases={})
        for b, v in BASES.items()
    }
    for row in rows:
        base = row["base"]
        path = row["months"], row["order"]
        require(
            base in panel
            and row["stage"] == "prepost"
            and path in stats.CASES
            and path not in panel[base]["cases"],
            "unexpected or duplicate prepost arm",
        )
        panel[base]["cases"][path] = row
    return panel


def _suggest(history: dict[str, Row]) -> Row:
    """Select whole-percentage neighbors after scoring the five observed ladders."""
    paths, y, gains = search._observations(history, sv.DRAWS)
    probes: dict[str, Row] = {}
    seen = {tuple(v["settings"][f] for f in FIELDS) for v in history.values()}
    for base, values in BASES.items():
        s = dict(zip(FIELDS, values, strict=True))
        for field in FACTORS:
            for move in (-1, 1):
                value = s[field] + move * (5 if field == "depth" else 1)
                cfg = {**s, field: value}
                if value < 1 or cfg["depth"] > 60 or tuple(cfg.values()) in seen:
                    continue
                seen.add(tuple(cfg.values()))
                probes[f"{base}-{field}-{value}"] = dict(
                    base=base, field=field, old=s[field], new=value, settings=cfg
                )
    names = [*paths, *probes]
    all_points = {**history, **probes}
    x = np.array([[all_points[k]["settings"][f] for f in FIELDS] for k in names], dtype=float)
    x = (x - x.min(axis=0)) / np.maximum(1, np.ptp(x, axis=0))
    families = np.array([all_points[k]["base"] for k in names])
    active = np.array(
        [all(r["active"] == r["available"] for r in c.values()) for c in paths.values()]
    )
    # Hold out all four cases of each strategy. Its results must not enter the
    # posterior, noise estimates or length choice used for its own forecast.
    validation = []
    for i, name in enumerate(paths):
        keep = np.arange(len(paths)) != i
        train = {k: history[k] for k in paths if k != name}
        targets = y[keep, :, :3]
        boot = np.repeat(targets[None], sv.DRAWS, axis=0)
        boot[..., 0] = gains[:, keep]
        _, _, _, _, predicted, _, _ = predict(
            train,
            24,
            sv.SEED,
            sv.DRAWS,
            design=(list(paths), x[: len(paths)]),
            families=families[: len(paths)],
            observations=(targets, active[keep], boot),
        )
        median = float(np.median(predicted[:, i, :, 0].min(axis=1)))
        actual = float(y[i, :, 0].min())
        validation.append(
            dict(base=name, median=median, observed=actual, error=abs(median - actual))
        )
    estimates = np.empty((sv.DRAWS, len(probes), 6))
    lengths = []
    for block in (0, 1):
        cols = slice(block * 3, block * 3 + 3)
        targets = y[:, :, cols]
        boot = np.repeat(targets[None], sv.DRAWS, axis=0)
        if block == 0:
            boot[..., 0] = gains
        _, _, _, _, draws, p, length = predict(
            history,
            24,
            sv.SEED + block,
            sv.DRAWS,
            design=(names, x),
            families=families,
            observations=(targets, active, boot),
        )
        lengths.append(length)
        estimates[..., cols] = draws[:, len(paths) :].min(axis=2)
        if block == 0:
            coverage = p[len(paths) :]
    estimates[..., 1:5] = np.minimum(0, estimates[..., 1:5])
    estimates[..., 5] = np.clip(estimates[..., 5], 0, 100)
    reference = y[active] if active.any() else y
    gain = search._benefit(reference.min(axis=1), estimates)
    require(bool(np.isfinite(gain).all()), "invalid sequential gain")
    goal = np.where(estimates[..., 0] >= 10, gain, 0)
    # Each family has the same quota. In round two prefer a complementary change.
    next_ten = []
    for base in BASES:
        pool = [j for j, c in enumerate(probes.values()) if c["base"] == base]
        best = passed = np.zeros(sv.DRAWS)
        for _ in range(2):
            priority = list(
                zip(
                    np.maximum(0, goal - passed[:, None]).mean(axis=0) * coverage,
                    np.maximum(0, gain - best[:, None]).mean(axis=0) * coverage,
                    strict=True,
                )
            )
            pick = max(pool, key=priority.__getitem__)
            pool.remove(pick)
            code = list(probes)[pick]
            next_ten.append(
                dict(
                    id=code,
                    **probes[code],
                    priority=list(map(float, priority[pick])),
                )
            )
            best = np.maximum(best, gain[:, pick])
            passed = np.maximum(passed, goal[:, pick])
    return dict(
        training=list(paths),
        leave_one_out=validation,
        lengths=lengths,
        candidates=len(probes),
        next_ten=next_ten,
    )


def _report(model: Row) -> str:
    pct = stats._pct
    bias = model["bias"]
    targets = [r["id"] for r in model["ranking"] if r["feasible"]]
    lines = [
        "# Пять стратегий с независимыми TP",
        "",
        "Полная сетка BUY резервируется заранее. Цель требует минимум 10% среднего месячного RP от "
        "одновременного пика spent в каждом из четырёх сценариев и сделок на каждой бирже "
        "каждый месяц с данными. Порог проверяется до округления.",
        "",
        "Условия выполнили " + ", ".join(targets) + "."
        if targets
        else "**Ни одна стратегия не прошла все условия.**",
        "",
        "Для каждого показателя берём худший сценарий. Убыток RP за сутки, просадка Equity "
        "от предыдущего максимума и наибольший внутридневной размах девяти метрик даны "
        "относительно пика spent. При исключении лучшего дня RP пик сохраняется. "
        "Слой Парето сравнивает эти риски, RP, удержание средств, время ожидания SELL и "
        "долю дней с продажей на самой редкой бирже. Слой 1 означает отсутствие превосходящего "
        "варианта при том же охвате и статусе порога RP.",
        "",
        "| База | Год | Два года | Без лучшего дня | Убыток RP | Просадка | Размах | "
        "Удержание, сут. | Ждали SELL, сут. | Дни SELL | Охват | Слой |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in model["ranking"]:
        wait = "—" if r["wait_days"] is None else f"{r['wait_days']:.3f}"
        lines.append(
            f"| {r['id']} | {pct(r['annual'])} | {pct(r['continuous'])} | {pct(r['without_best'])} "
            f"| {pct(r['day_loss_pct'])} | {pct(r['dd'])} | {pct(r['shock'])} | {r['hold']:.2f} "
            f"| {wait} | {pct(r['sell'])} | {pct(100 * F(r['coverage']))} | {r['pareto']} |"
        )
    pbo = bias["pbo"]
    lines += [
        "",
        "## Насколько результат зависит от выбора стратегии",
        "",
        f"Различных двухлетних рядов {bias['unique']} из пяти. "
        f"PBO {pct(100 * pbo['pbo'] if pbo else None)}. На 70 разбиениях восьми кварталов "
        "оцениваем, как часто лидер по меньшему RP двух порядков на четырёх кварталах "
        "попадает в нижнюю половину на других четырёх. DSR учитывает вариацию месячного "
        "RP от фиксированного пика и пять проверок внутри этой группы. Более ранние "
        "поиски в поправку не входят. Прочерк означает нехватку наблюдений.",
        "",
        "| База | Минимум RP за четыре сценария, интервал 5–95% | DSR OHLC | DSR OLHC |",
        "|---|---:|---:|---:|",
    ]
    for r in model["ranking"]:
        k = r["id"]
        dsr = []
        for order in ORDERS:
            score = bias["dsr"][order]["rows"].get(bias["aliases"][k], {}).get("raw")
            dsr.append(pct(100 * score if score is not None else None))
        lines.append(f"| {k} | {pct(r['lower'])} … {pct(r['upper'])} | {dsr[0]} | {dsr[1]} |")
    lines += [
        "",
        "## Последовательная проверка",
        "",
        "В двухлетнем прогоне выбираем по прошедшим месяцам лучший минимум RP двух "
        "порядков с полным охватом. В следующие три месяца переносим открытые позиции и "
        "используем пик этого квартала. Сами пять баз уже отбирались на этой истории. "
        "Это ретроспективная проверка устойчивости.",
        "",
        "| Обучение, мес. | Выбор | RP обучения | Месячный RP следующего квартала | Полный охват |",
        "|---:|---|---:|---:|---|",
    ]
    for fold in model["walk"]:
        k = fold["choice"]
        if k is None:
            lines.append(f"| {fold['train']} | — | — | — | — |")
            continue
        held = fold["held_scores"][k]
        lines.append(
            f"| {fold['train']} | {k} | {pct(fold['train_scores'][k]['rp'])} | {pct(held['rp'])} "
            f"| {'да' if held['covered'] else 'нет'} |"
        )
    plan = model["proposal"]
    mae = sum(v["error"] for v in plan["leave_one_out"]) / len(plan["leave_one_out"])
    lines += [
        "",
        "## Проверка модели",
        "",
        "Иерархический гауссовский процесс Matérn 5/2 объединяет общий эффект параметров "
        "с отклонениями каждой базы при равных априорных дисперсиях. Корреляция порядков "
        f"задана 0,8. Байесовский бутстрэп использует {model['draws']} общих наборов весов "
        "восьми кварталов. Год с пустого старта использует веса последних четырёх кварталов. "
        "Пики spent и измеренные риски фиксированы. Интервалы условны на этой истории.",
        "",
        "Исключаем одну базу целиком и на четырёх оставшихся оцениваем её минимальный RP. "
        f"Средняя абсолютная ошибка по пяти исключениям составила {mae:.2f} п. п. "
        "По этим данным нельзя отделить влияние резерва мест от полноты свечей.",
        "",
        "| Исключили | Измеренный минимум RP | Медиана прогноза | Абсолютная ошибка, п. п. |",
        "|---|---:|---:|---:|",
    ]
    for item in plan["leave_one_out"]:
        lines.append(
            f"| {item['base']} | {pct(item['observed'])} | {pct(item['median'])} "
            f"| {item['error']:.2f} |"
        )
    lines += [
        "",
        "## Десять гипотез для следующей серии",
        "",
        f"Из {plan['candidates']} соседних вариантов выбрано по два на базу. Меняется один "
        "параметр. Рейтинг, резерв мест и исполнение BUY и SELL сохраняются. При пяти точках "
        "гауссовский процесс помогает наметить проверки, но точный прогноз RP по новым "
        "настройкам был бы неоправданным. У D и E полнота свечей может препятствовать "
        "торговле на всех биржах.",
        "",
        "Последовательно оцениваем ожидаемое улучшение по минимуму RP, дневному убытку, "
        "просадке, размаху, удержанию и частоте продаж с поправкой на вероятность полного "
        "охвата. Сначала учитываем улучшения с RP от 10%, затем остальные. Вторая гипотеза "
        "каждой базы учитывает уже выбранную первую.",
        "",
        "| База | Параметр | Было | Проверить |",
        "|---|---|---:|---:|",
    ]
    for probe in plan["next_ten"]:
        lines.append(
            f"| {probe['base']} | {FACTORS[probe['field']]} | {probe['old']}% | {probe['new']}% |"
        )
    return "\n".join(lines) + "\n"


def analyze(rows: list[Row], destination: Path) -> None:
    panel = _panel(rows)
    model = dict(search.diagnostics(panel), selected_stage="prepost", proposal=_suggest(panel))
    destination.mkdir(parents=True, exist_ok=True)
    report = _report(model)
    save_binary(destination / "model.bin", model)
    atomic_text(destination / "STATS.md", report)
