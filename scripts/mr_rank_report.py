"""Offline comparisons of verified ranking, grid width and admission policies."""

from __future__ import annotations

import json
import math
import sys
from fractions import Fraction as F
from itertools import combinations
from pathlib import Path
from statistics import NormalDist

import numpy as np
from numpy.typing import NDArray

from scripts import mr_defense_report as d
from scripts import research_sweep as run
from scripts.mr_isolation_report import PERIODS, Cases, Row
from scripts.research_accounting_output import require
from scripts.tp_adaptive_validation import dsr

Array = NDArray[np.float64]
OBJECTIVES = ("growth", "pnl", "dd", "hours", "sigma", "tail")
CAPS = (10, 20, 30, 50)
SIGNALS = ("either", "up")
NORMAL = NormalDist()
PRIOR_IDS = ("P12-D01-P7-w30-top", "P12-D11-P7-w30-half", "P12-D08-P90-w60-top")


def _path(r: Row) -> Row:
    w = r["wicks"]
    available = sum(v["available_months"] for v in r["venues"].values())
    active = sum(v["active_months"] for v in r["venues"].values())
    return dict(
        growth=float(F(r["monthly_equity_pct"])),
        pnl=float(F(r["realized_pnl"]) / (100 * r["months"])),
        rp=float(F(r["realized_profit"]) / (100 * r["months"])),
        hours=float(F(r["holding_days"]) * 24),
        dd=float(r["dd"]),
        sigma=math.sqrt(r["variance"]),
        tail=float(r["tail"]),
        buy=100 * w["wick_buys"] / r["buy_count"] if r["buy_count"] else None,
        sell=float(100 * F(w["wick_profit"]) / F(w["local_profit"]))
        if F(w["local_profit"])
        else None,
        active=active,
        available=available,
        venues=r["venues"],
        refusals=r.get("total_refusals"),
        monthly_equity=list(map(float, r["monthly_equity"])),
        monthly_pnl=list(map(float, r["monthly_pnl"])),
    )


def _robust(worst: Row) -> Row:
    """Minimax regret among qualified Pareto points, without a wick objective."""
    ids = [c for c, r in worst.items() if r["eligible"]]
    if not ids:
        return dict(front=[], choice=None, regret={})
    x = np.array([[worst[c][k] for k in OBJECTIVES] for c in ids]) * [1, 1, -1, -1, -1, -1]
    front = [i for i, r in enumerate(x) if not ((x >= r).all(1) & (x > r).any(1)).any()]
    spread = np.ptp(x, axis=0)
    gap = (x.max(axis=0) - x) / np.where(spread, spread, 1)
    order = sorted(front, key=lambda i: (gap[i].max(), gap[i].mean(), ids[i]))
    return dict(
        front=[ids[i] for i in order],
        choice=ids[order[0]],
        regret={ids[i]: float(gap[i].max()) for i in order},
    )


def _hierarchy(delta: Array) -> Row:
    """Crossed Gaussian pair and quarter effects. Integrate over variance scales.

    The four orthogonal subspaces are the grand mean, pair means, quarter
    means and interaction. The covariance is scalar on each so no MCMC is needed.
    """
    m, n = delta.shape
    require(m >= 2 and n == 8 and bool(np.isfinite(delta).all()), "invalid paired quarters")
    z = float(delta.mean())
    a, b = delta.mean(1, keepdims=True) - z, delta.mean(0, keepdims=True) - z
    var = np.square([0.25, 0.5, 1, 2, 4, 8, 16])
    pair, quarter, noise = np.meshgrid(var, var, var)
    v = noise + n * pair + m * quarter
    prior = 20**2
    loss = np.zeros_like(v)
    for scale, size, ss in (
        (v + m * n * prior, 1, m * n * z * z),
        (noise + n * pair, m - 1, n * np.sum(a * a)),
        (noise + m * quarter, n - 1, m * np.sum(b * b)),
        (noise, (m - 1) * (n - 1), np.sum((delta - z - a - b) ** 2)),
    ):
        loss += size * np.log(scale) + ss / scale
    weight = np.exp((loss.min() - loss) / 2)
    weight /= weight.sum()
    post = 1 / (1 / prior + m * n / v)
    mean = post * m * n * z / v
    mixtures = [
        (float(w), NormalDist(float(mu), math.sqrt(s)))
        for w, mu, s in zip(weight.flat, mean.flat, post.flat, strict=True)
    ]

    def cdf(x: float) -> float:
        return math.fsum(w * normal.cdf(x) for w, normal in mixtures)

    def quantile(p: float) -> float:
        lo, hi = min(0.0, z) - 200, max(0.0, z) + 200
        for _ in range(44):
            mid = (lo + hi) / 2
            if cdf(mid) < p:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2

    return dict(
        effect=float((weight * mean).sum()),
        ci95=[quantile(0.025), quantile(0.975)],
        p_positive=1 - cdf(0),
        quarters=delta.tolist(),
    )


def _sharpe(r: Array) -> Array:
    sd = r.std(-1, ddof=1)
    out: Array = np.full(sd.shape, np.nan)
    np.divide(r.mean(-1), sd, out=out, where=sd > 0)
    return out


def _bias(returns: Array, ids: list[str]) -> Row:
    # 8 quarters, train on four. Average over training ties and mid-rank test ties.
    hits = []
    for quarters in combinations(range(8), 4):
        train = np.isin(np.arange(24) // 3, quarters)
        inside, outside = _sharpe(returns[:, train]), _sharpe(returns[:, ~train])
        if np.isfinite(inside).all() and np.isfinite(outside).all():
            winners = outside[inside == inside.max()]
            mid = (outside < winners[:, None]).mean(1) + 0.5 * (outside == winners[:, None]).mean(1)
            hits.append(float((mid < 0.5).mean() + 0.5 * (mid == 0.5).mean()))
    stats = dsr(returns, ids, len(ids))
    rows = stats["rows"]
    leader = max(rows, key=lambda c: rows[c]["sr_monthly"]) if rows else None
    return dict(
        splits=len(hits),
        pbo=sum(hits) / 70 if len(hits) == 70 else None,
        dsr=stats,
        leader=leader,
        winner_dsr=rows[leader]["raw"] if leader else None,
    )


def _validation(panel: Array, ids: list[str]) -> Row:
    """One continuous history. Never add the overlapping 12-month cold start."""
    require(
        panel.shape == (len(ids), 2, 24, 2) and bool(np.isfinite(panel).all()), "bad rank panel"
    )
    growth = panel[:, :, :, 0]
    start = 100 + np.cumsum(growth, axis=2) - growth
    require(bool((start > 0).all()), "nonpositive starting Equity")
    returns = growth / start
    bias = {order: _bias(returns[:, j], ids) for j, order in enumerate(("OHLC", "OLHC"))}
    walk: list[Row] = []
    for stop in (12, 15, 18, 21):
        score = _sharpe(returns[:, :, :stop]).min(1)
        if not np.isfinite(score).all():
            walk.append(dict(train_months=stop, leader=None))
            continue
        i = int(score.argmax())
        test = panel[i, :, stop : stop + 3].mean(1)
        walk.append(
            dict(
                train_months=stop,
                leader=ids[i],
                growth=test[:, 0].tolist(),
                pnl=test[:, 1].tolist(),
                train_min_sr=float(score[i]),
            )
        )
    return dict(bias=bias, walk=walk)


def _gp(widths: dict[tuple[int, str], str], worst: Row) -> Row:
    """Matérn 3/2. Prioritize one new measurement, not an automatic trading decision."""

    def point(s: tuple[int, str]) -> tuple[float, float]:
        return math.log(s[0] / 10), float(s[1] == "up")

    def kernel(x: Array, y: Array) -> Array:
        r = np.sqrt(3 * ((x[:, None, :] - y[None, :, :]) ** 2).sum(2))
        return (1 + r) * np.exp(-r)

    def fit(x: Array, y: Array, t: Array) -> tuple[Array, Array]:
        k = kernel(x, t)
        b = np.linalg.solve(kernel(x, x) + 0.01 * np.eye(len(x)), k)
        mu = y.mean(0) + b.T @ (y - y.mean(0))
        sd = np.sqrt(np.maximum(0, 1 - (b * k).sum(0)))[:, None] * y.std(0)
        return mu, sd

    x = np.array([point(s) for s in widths])
    y = np.array([[worst[c][k] for k in ("growth", "dd", "hours")] for c in widths.values()])
    diff, base = [], []
    for cap in CAPS:
        test = np.array([s[0] == cap for s in widths])
        pred, _ = fit(x[~test], y[~test], x[test])
        diff.extend(abs(y[test] - pred))
        base.extend(abs(y[test] - y[~test].mean(0)))
    candidates = [(k, s) for k in (5, 7, 15, 25, 40) for s in SIGNALS]
    mu, sd = fit(x, y, np.array([point(s) for s in candidates]))
    priorities = []
    for j, (k, signal) in enumerate(candidates):
        # EI for worst-scenario Equity. DD and holding reported separately.
        gain = float(mu[j, 0] - y[:, 0].max())
        scale = float(sd[j, 0])
        ei = (
            gain * NORMAL.cdf(gain / scale) + scale * NORMAL.pdf(gain / scale)
            if scale
            else max(0.0, gain)
        )
        priorities.append(
            dict(
                cap=k,
                signal=signal,
                extrapolation=k < min(CAPS),
                mean=mu[j].tolist(),
                sd=sd[j].tolist(),
                ei=ei,
            )
        )
    return dict(
        metrics=["growth", "dd", "hours"],
        mae=np.mean(diff, 0).tolist(),
        baseline_mae=np.mean(base, 0).tolist(),
        acquisition=sorted(priorities, key=lambda r: -r["ei"]),
    )


def _paired(cases: Row, links: list[tuple[str, str]]) -> Row:
    """Each contrast shares calendar blocks. Average orders within each block."""
    out: Row = dict(pairs=links)
    for metric, key in (("growth", "monthly_equity"), ("pnl", "monthly_pnl")):
        changes = np.array(
            [
                [np.subtract(cases[b][p][key], cases[a][p][key]) for p in ("24-ohlc", "24-olhc")]
                for a, b in links
            ]
        )
        out[metric] = _hierarchy(changes.mean(1).reshape(len(links), 8, 3).mean(2))
    return out


def prior_effect(study: Row, data: Cases, cases: Row) -> Row:
    """Keep the prior queue out of the tested roster and the model search."""
    meta = study["adaptive"]
    path = Path(meta["prior"])
    require(path.is_absolute(), "prior archive needs an absolute path")
    sha, prior, old = d._read(path, 16)
    require(
        sha == meta["prior_results_sha256"]
        and prior["adaptive"]["stage"] == "defense"
        and prior["adaptive"]["templates"] == meta["templates"]
        and all(
            study[k] == prior[k]
            for k in (
                "windows",
                "records",
                "calendar_sha256",
                "capital",
                "policy",
                "delisting_mode",
                "tp_freshness_v1",
            )
        ),
        "unmatched funding-order archive",
    )
    base = {c["id"]: c for c in prior["catalogue"]}
    links = []
    controls: Row = {}
    deltas: Row = {}
    for src, c in zip(PRIOR_IDS, study["catalogue"][:3], strict=True):
        dst = c["id"]
        require(dict(c, id=src) == base[src] and src not in cases, "changed funding-order control")
        links.append((src, dst))
        controls[src] = {}
        deltas[src] = {}
        for p in PERIODS:
            a, b = old[src, p], data[dst, p]
            require(
                a["funding"] == b["funding"]
                and all(
                    a["venues"][v]["available_months"] == b["venues"][v]["available_months"]
                    for v in d.VENUES
                ),
                "unmatched funding-order inputs",
            )
            left = controls[src][p] = _path(a)
            right = cases[dst][p]
            deltas[src][p] = {
                k: right[k] - left[k]
                for k in (*OBJECTIVES, "rp", "active", "refusals", "buy", "sell")
                if left[k] is not None and right[k] is not None
            }
    return dict(
        results_sha256=sha,
        controls=controls,
        deltas=deltas,
        paired=_paired(cases | controls, links),
    )


def analyze(catalogue: list[Row], data: Cases) -> Row:
    ids = [c["id"] for c in catalogue]
    widths = {
        (m["max_step_pct"], m["wick_signal"]): c["id"]
        for c in catalogue[4:]
        if (m := c["mr_v1"])["spacing"] == "ranked"
    }
    require(
        len(set(ids)) == len(ids) == 12
        and set(widths) == {(k, s) for k in CAPS for s in SIGNALS}
        and [c["mr_v1"].get("venue_half", False) for c in catalogue[:4]] == [False, True] * 2,
        "invalid ranking design",
    )
    scores = _metrics(ids, data)
    pairs = {
        "half_minus_top": [(ids[0], ids[1]), (ids[2], ids[3])],
        "up_minus_either": [(widths[k, "either"], widths[k, "up"]) for k in CAPS],
        "either_minus_control": [(ids[2], widths[k, "either"]) for k in CAPS],
    }
    return dict(
        **scores,
        paired={name: _paired(scores["cases"], links) for name, links in pairs.items()},
        gp=_gp(widths, scores["worst"]),
    )


def _metrics(ids: list[str], data: Cases) -> Row:
    """Common four-scenario scores. Contrasts and GP inputs depend on the experiment."""
    cases, worst = {}, {}
    for c in ids:
        require(
            all(data[c, p]["funding"] == data[ids[0], p]["funding"] for p in PERIODS),
            "unmatched venue balances",
        )
        r = d._score(c, data)
        cases[c] = {p: _path(data[c, p]) for p in PERIODS}
        worst[c] = dict(
            growth=float(r["growth"]),
            pnl=float(r["pnl"]),
            rp=float(r["rp"]),
            dd=float(r["dd"]),
            hours=24 * float(r["hold"]),
            sigma=math.sqrt(r["variance"]),
            tail=float(r["tail"]),
            eligible=r["screens"][0],
        )
    panel = np.array(
        [
            [
                [
                    [e, p]
                    for e, p in zip(
                        cases[c][order]["monthly_equity"],
                        cases[c][order]["monthly_pnl"],
                        strict=True,
                    )
                ]
                for order in ("24-ohlc", "24-olhc")
            ]
            for c in ids
        ]
    )
    return dict(cases=cases, worst=worst, robust=_robust(worst), **_validation(panel, ids))


def _fmt(x: float | None) -> str:
    return "—" if x is None else f"{x:.2f}".replace(".", ",")


def render(report: Row) -> str:
    ids = list(report["cases"])
    front = report["robust"]
    note = (
        f"По совокупности показателей выбран **{front['choice']}**."
        if front["choice"]
        else "Ни один вариант не прошёл оба условия."
    )
    lines = [
        "# P12. Отбор пар и размер шага",
        "",
        note + " Нужны рост Equity в среднем от 10% за месяц и сделки на каждой бирже "
        "в каждом месяце с данными во всех четырёх сценариях.",
        "",
        "Для каждого критерия берём худшее значение за год и два в OHLC и OLHC. "
        "Среди прошедших отбор минимизируем наибольшее отставание от лучшего "
        "в долях диапазона критерия. Учитываем рост Equity, реализованный PnL, "
        "просадку, удержание, разброс месячного PnL и средний убыток худших 5% дней.",
        "",
        "Фронт Парето — " + (", ".join(front["front"]) or "нет подходящих вариантов") + ".",
        "",
        "## Сценарии",
        "",
        "Первые четыре варианта сравнивают общий топ и верхнюю половину каждой биржи "
        "при двух настройках рейтинга. В остальных восьми вариантах рейтинг учитывает "
        "90 суток, а штраф за возвратные проколы — 60 суток. Чем меньше листингов "
        "USDT за 30 суток и чем ниже место в топе, тем шире шаг. Оба фактора "
        "имеют одинаковый вес. Контроль этой серии — " + ids[2] + ".",
        "",
        "Equity учитывает открытые позиции. Реализованный PnL включает убытки, "
        "RP суммирует прибыльные закрытия после комиссий. Все три приведены в среднем "
        "за календарный месяц в процентах от 10 000 USDT. DD измеряет просадку от "
        "пика дневных закрытий Equity с учётом старта. σ — разброс месячного PnL "
        "в процентных пунктах. Удержание взвешено по стоимости до продажи или конца окна. "
        "Покрытие — бирже-месяцы со сделкой из доступных. Тени показаны как доля "
        "покупок и доля прибыли локальных продаж. Они служат для диагностики. "
        "Исполнение на свечах и часть правил B1 основаны на допущениях.",
        "",
        "| Вариант | Сценарий | Equity % | PnL % | RP % | DD % | Часы | σ | "
        "Покрытие | BUY на тени % | RP на тени % |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cid in ids:
        for p, r in report["cases"][cid].items():
            values = " | ".join(_fmt(r[k]) for k in ("growth", "pnl", "rp", "dd", "hours", "sigma"))
            lines.append(
                f"| {cid} | {p} | {values} | {r['active']}/{r['available']} | "
                f"{_fmt(r['buy'])} | {_fmt(r['sell'])} |"
            )
    if "prior" in report:
        lines += [
            "",
            "## Очерёдность финансирования",
            "",
            "Из результата новой очереди по рейтингу вычтен архивный результат "
            "при порядке источников. Три сопоставления при тех же настройках, "
            "балансах и календарях. Изменения процентов указаны в п. п. "
            "Отказы считают повторные запросы на выделение денег. "
            "Версии движка различаются, поэтому сравнение зависит от того, "
            "насколько удалось сохранить прочую логику исполнения.",
            "",
            "| Архив → серия | Сценарий | Δ Equity | Δ PnL | Δ RP | Δ DD | Δ часов | "
            "Δ активных бирже-месяцев | Δ отказов |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for source, current in report["prior"]["paired"]["pairs"]:
            for p, z in report["prior"]["deltas"][source].items():
                shifts = " | ".join(_fmt(z[k]) for k in ("growth", "pnl", "rp", "dd", "hours"))
                lines.append(
                    f"| {source} → {current} | {p} | {shifts} | "
                    f"{z['active']} | {z.get('refusals', '—')} |"
                )
    lines += [
        "",
        "## Парные различия",
        "",
        "Для статистики используем только непрерывные 24 месяца. В байесовской модели "
        "усредняем парную разницу двух порядков сначала за месяц, затем по восьми "
        "неперекрывающимся трёхмесячным блокам. Учитываем общие эффекты пары настроек "
        "и блока. Средний эффект имеет нормальное априорное распределение "
        "с центром 0 и σ 20 п. п., случайные эффекты и шум — нормальные со шкалой "
        "от 0,25 до 16 п. п. с равным весом каждого удвоения. Мало блоков и общая "
        "история ограничивают точность выводов.",
        "",
        "| Изменение | Показатель | Разница в месяц, п. п. | 95% интервал | P(рост), % |",
        "|---|---|---:|---:|---:|",
    ]
    labels = {
        "queue": "Очередь по рейтингу − порядок источников",
        "half_minus_top": "Половина − общий топ",
        "up_minus_either": "Только вверх − обе стороны",
        "either_minus_control": f"Обе стороны − контроль {ids[2]}",
    }
    for name, z in report["paired"].items():
        for metric, label in (("growth", "Equity"), ("pnl", "PnL")):
            a = z[metric]
            lo, hi = a["ci95"]
            lines.append(
                f"| {labels[name]} | {label} | {_fmt(a['effect'])} | "
                f"{_fmt(lo)} … {_fmt(hi)} | {_fmt(100 * a['p_positive'])} |"
            )
    lines += [
        "",
        "## Риск подгонки и проверка по времени",
        "",
        "Sharpe рассчитан по месячной доходности к Equity на начало месяца при нулевой "
        "безрисковой ставке. PBO — доля из 70 разбиений, в которых лучший за четыре блока "
        "на оставшихся четырёх оказался в нижней половине рейтинга. Середина при "
        "равенстве даёт половину балла. DSR корректирует "
        "Sharpe лидера на число вариантов только этой серии. Предыдущий подбор параметров "
        "и зависимость месяцев могут сделать оценки оптимистичными.",
        "",
    ]
    for order, b in report["bias"].items():
        lines.append(
            f"- {order} · PBO {_fmt(b['pbo'])} · DSR {_fmt(b['winner_dsr'])} "
            f"для {b['leader'] or '—'}."
        )
    lines += [
        "",
        "Каждые три месяца выбираем лидера по меньшему Sharpe двух порядков на прошедшем "
        "интервале. Затем показываем его фактические месячные приросты в среднем за "
        "следующие три месяца в OHLC и OLHC. Продолжаем сохранённые траектории. "
        "Эта ретроспективная проверка не моделирует переключение портфеля.",
        "",
    ]
    for w in report["walk"]:
        t = w["train_months"]
        test = f"Месяцы {t + 1}–{t + 3}"
        if w["leader"]:
            rates = [" / ".join(map(_fmt, w[k])) for k in ("growth", "pnl")]
            lines.append(f"- {test} · {w['leader']} · Equity {rates[0]}% · PnL {rates[1]}%.")
        else:
            lines.append(f"- {test} · Sharpe не определён.")
    gp = report["gp"]
    lines += [
        "",
        "## Следующий эксперимент",
        "",
        "Гауссовский процесс с ядром Матерна 3/2 использует логарифм потолка шага и "
        "направление проколов. Сортируем по ожидаемому улучшению худшего роста Equity "
        "над лучшим из восьми вариантов с переменным потолком. Для просадки и времени "
        "также показаны прогнозы худшего сценария. Покрытие и риск требуют нового "
        "прогона. Для 5% и 7% модель выходит за проверенные границы.",
        "",
        "Средняя абсолютная ошибка прогноза Equity при исключении по одному потолку "
        f"равна {_fmt(gp['mae'][0])} п. п., у среднего остальных вариантов "
        f"{_fmt(gp['baseline_mae'][0])} п. п.",
        "Модель не превзошла простое среднее. Порядок кандидатов предварительный."
        if gp["mae"][0] >= gp["baseline_mae"][0]
        else "",
        "",
        "| Потолок | Проколы | Equity % | ± σ | DD % | Часы | Улучшение, п. п. |",
        "|---:|---|---:|---:|---:|---:|---:|",
    ]
    for r in gp["acquisition"]:
        label = "обе стороны" if r["signal"] == "either" else "вверх"
        g, dd, h = r["mean"]
        lines.append(
            f"| {r['cap']}% | {label} | {_fmt(g)} | {_fmt(r['sd'][0])} | "
            f"{_fmt(dd)} | {_fmt(h)} | {_fmt(r['ei'])} |"
        )
    return "\n".join(lines) + "\n"


def write_report(root: Path) -> None:
    digest, study, data = d._read(root, 12)
    require(study["adaptive"]["stage"] == "rank", "wrong ranking study")
    report = dict(results_sha256=digest, **analyze(study["catalogue"], data))
    if "prior" in study["adaptive"]:
        report["prior"] = prior_effect(study, data, report["cases"])
        report["paired"]["queue"] = report["prior"]["paired"]
    content = render(report)
    json.dumps(report, allow_nan=False)
    run.write_json(root / "rank-report.json", report)
    (root / "rank-report.md").write_text(content, encoding="utf-8")


if __name__ == "__main__":
    write_report(Path(sys.argv[1]))
