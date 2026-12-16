"""Sequential selection and financial audit for the BUY age and TP experiment."""

from __future__ import annotations

import itertools
from bisect import bisect_right
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.build_results_gallery import extend
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery, decode_curve, decode_money_curve, uid
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_buy_age import RECORDS, configuration, leader_configuration
from scripts.run_tp_minute import freeze
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_model import InsufficientEvidence, improvement, predict
from scripts.tp_adaptive_panel import DAY_MS, VENUES, monthly, read_training, source_frames
from scripts.tp_adaptive_report import fmt, pair_score, two
from scripts.tp_adaptive_validation import selection_bias
from scripts.tp_fast_bayes import posterior
from scripts.tp_fast_report import signed_episodes
from scripts.tp_minute_report import analyze, coverage
from scripts.tp_sell_study_report import money_paths, robust_set, walk_forward

Row = dict[str, Any]


def terms(cfg: Row) -> tuple[int, int, int, int, int, str]:
    age = cfg.get("addition_age_v1", {})
    return (
        cfg["portfolio_selection_v1"]["top_k"],
        int(F(cfg["step_pct"])),
        int(F(cfg["exchange_tp_pct"])),
        int(F(cfg["global_tp_pct"])),
        age.get("days", 0),
        age.get("resting_buy", ""),
    )


def coordinates(cfg: Row) -> list[float]:
    k, step, venue, glob, days, resting = terms(cfg)
    return [
        (k - 10) / 2,
        (step - 4) / 2,
        (venue - 2) / 4,
        (glob - 1) / 5,
        days / 60,
        float(resting == "keep"),
        float(resting == "cancel"),
    ]


def leader_coordinates(cfg: Row) -> list[float]:
    top, _, _, _, days, _ = terms(cfg)
    base = leader_configuration(top)
    cap = cfg.get("max_additions_v1")
    return [
        (top - 10) / 2,
        days / 60,
        float(F(cfg["tp_pct"]) - F(base["tp_pct"])),
        float(cap is not None),
        float(cap == 3),
    ]


def leader_pairs(top: int, rows: list[Row], scores: Row) -> list[Row]:
    base = leader_configuration(top)
    fields = ("addition_age_v1", "tp_pct", "max_additions_v1")
    axes = []
    for field in fields:
        singles = [c for c in rows if terms(c)[0] == top and c.get(field) != base.get(field)]
        axes.append(shortlist(singles, base, scores))
    candidates = []
    for age, tp, cap in itertools.product(*axes):
        if sum(c != base for c in (age, tp, cap)) == 2:
            candidates.append(
                leader_configuration(
                    top,
                    days=age["addition_age_v1"]["days"],
                    coin=int(F(tp["tp_pct"])),
                    additions=cap.get("max_additions_v1"),
                )
            )
    return candidates


def shortlist(rows: list[Row], control: Row, scores: Row) -> list[Row]:
    """The higher-RP and shorter-holding ends of each observed one-factor improvement."""
    ref = scores[control["id"]]
    viable = []
    for cfg in rows:
        value = scores[cfg["id"]]
        if (
            value["rp"] is not None
            and value["active"] == value["possible"]
            and (F(value["rp"]) > F(ref["rp"]) or F(value["days"]) < F(ref["days"]))
        ):
            viable.append(cfg)

    def rank(cfg: Row, by_holding: bool) -> tuple[Any, ...]:
        v = scores[cfg["id"]]
        rp, hold, share = -F(v["rp"]), F(v["days"]), F(v["concentration"])
        return (hold, share, rp, cfg["id"]) if by_holding else (rp, hold, share, cfg["id"])

    if not viable:
        return [control]
    best = [min(viable, key=lambda c: rank(c, flag)) for flag in (False, True)]
    return list({c["id"]: c for c in [control, *best]}.values())


def choose_joint(st: Row, history: Row) -> Row:
    required = st["required"]
    configs = {cfg["id"]: cfg for group in required.values() for cfg in group}
    months = ["2024-11", "2024-12", *(f"2025-{i:02d}" for i in range(1, 11))]
    require(
        history.keys() == configs.keys()
        and all(
            set(p) == set(ORDERS) and all([m["month"] for m in p[o]] == months for o in ORDERS)
            for p in history.values()
        ),
        "joint selection requires exactly the frozen first year",
    )
    scores = {cid: pair_score(paths, 0, 12) for cid, paths in history.items()}
    leaders = "single" in required
    base_config = leader_configuration if leaders else configuration
    budget = st.get("max_joint_per_control", 2)
    candidates: dict[int, list[str]] = {10: [], 12: []}
    for k in candidates:
        if leaders:
            for c in leader_pairs(k, required["single"], scores):
                require(c["id"] not in configs, "duplicate two-factor candidate")
                configs[c["id"]] = c
                candidates[k].append(c["id"])
            continue
        base = configuration(k)
        axes = [
            shortlist([c for c in required[a] if terms(c)[0] == k and c != base], base, scores)
            for a in ("grid", "age", "tp")
        ]
        for grid, age, tp in itertools.product(*axes):
            if sum(c != base for c in (grid, age, tp)) < 2:
                continue
            c = configuration(k, terms(grid)[1], *terms(tp)[2:4], *terms(age)[4:])
            cid = c["id"]
            require(cid not in configs, "duplicate joint hypothesis")
            configs[cid] = c
            candidates[k].append(cid)
    wanted = {k: v for k, v in candidates.items() if v}
    if not wanted:
        return dict(method="no supported interaction", configurations=[], seed=st["seed"])
    labels = sorted(configs)
    coords = leader_coordinates if leaders else coordinates
    x = np.asarray([coords(configs[cid]) for cid in labels])
    selected = []
    diagnostics: Row = {}
    try:
        names, idx, y, eligible, draws, prob, length = predict(
            history, 12, st["seed"], design=(labels, x)
        )
        anchors = y[[names.index(base_config(k)["id"]) for k in candidates]].min(axis=1)
        ref = anchors.min(axis=0) - np.maximum(np.ptp(anchors, axis=0), [1, 1, 5])
        front = y[eligible].min(axis=1)
        robust = draws.min(axis=2)
        for k, options in wanted.items():
            pos = [labels.index(cid) for cid in options]
            gain = improvement(robust[:, pos, :], front, ref)
            expected = gain.mean(axis=0) * prob[pos]
            require(bool(np.all(np.isfinite(expected))), "nonfinite improvement")

            def simplest(cid: str) -> tuple[Any, ...]:
                _, step, venue, g, d, _ = terms(configs[cid])
                return (sum((step != 5, (venue, g) != (4, 2), d != 0)), cid)

            remaining = list(range(len(pos)))
            picks = []
            for _ in range(min(budget, len(pos))):
                pick = min(remaining, key=lambda i: (-expected[i], simplest(options[i])))
                if leaders and expected[pick] <= 0:
                    break
                picks.append(options[pick])
                remaining.remove(pick)
                if remaining:
                    common = improvement(
                        np.minimum(robust[:, pos, :], robust[:, pos[pick] : pos[pick] + 1, :]),
                        front,
                        ref,
                    )
                    expected = (
                        np.maximum(0, (gain - prob[pos[pick]] * common).mean(axis=0)) * prob[pos]
                    )
            diagnostics[str(k)] = dict(
                eligible_training=int(eligible.sum()),
                kernel_length=length,
                candidates=options,
                expected_gain=(gain.mean(axis=0) * prob[pos]).tolist(),
                selected=picks,
            )
            selected.extend(picks)
        method = "paired hierarchical Matern GP, constrained expected hypervolume improvement"
    except (np.linalg.LinAlgError, InsufficientEvidence, FloatingPointError) as err:
        if leaders:
            return dict(
                method="insufficient evidence for a joint setting",
                configurations=[],
                reason=str(err),
                seed=st["seed"],
                training_end_exclusive="2025-11-01",
            )
        method = "deterministic space filling"
        diagnostics["reason"] = str(err)
        seen = [labels.index(cid) for cid in history]
        for options in wanted.values():
            pool = sorted(options)
            for _ in range(min(2, len(pool))):
                cid = min(
                    pool,
                    key=lambda c: (-np.min(np.sum((x[labels.index(c)] - x[seen]) ** 2, axis=1)), c),
                )
                selected.append(cid)
                pool.remove(cid)
                seen.append(labels.index(cid))
    return dict(
        method=method,
        configurations=[configs[cid] for cid in selected],
        training_end_exclusive="2025-11-01",
        seed=st["seed"],
        diagnostics=diagnostics,
    )


def historical_paths(edition: str, *, venue_counts: bool = False) -> tuple[Row, Row]:
    gallery = Gallery(DEFAULT, edition=edition)
    result: Row = {}
    rankings: Row = {}
    activity: Row = {}
    cov = coverage()
    starts = [
        int(datetime.fromisoformat(m + "-01").replace(tzinfo=UTC).timestamp()) * 1000
        for m in cov["months"]
    ]
    with closing(gallery.connect()) as db:

        @lru_cache(maxsize=2048)
        def venue_activity(venue: str, curve: int | None) -> tuple[int, int, int]:
            by_month: dict[int, tuple[int, int]] = {}
            for p in decode_curve(gallery.blob(db, curve)) if curve is not None else ():
                i = bisect_right(starts, p["ms"]) - 1
                b, s = p["buys"], p["sells"]
                require(
                    0 <= i < 24
                    and p["ms"] < 1793491200000
                    and i not in by_month
                    and all(n is not None and 0 <= n < 2**53 and n == int(n) for n in (b, s))
                    and (not (b or s) or cov["venues"][venue][i][0] > 0),
                    "invalid archived venue-month",
                )
                by_month[i] = (int(b), int(s))
            return (
                sum(b + s > 0 for b, s in by_month.values()),
                sum(b for b, _ in by_month.values()),
                sum(s for _, s in by_month.values()),
            )

        cohorts = [
            list(r)
            for r in db.execute(
                "select period,pairs,count(*) from cases "
                "group by period,pairs order by period,pairs"
            )
        ]
        rows = db.execute(
            "select study, scenario, cid, price_order, card from cases "
            "where pairs=5212 and period='2024-11-01 — 2026-10-31'"
        )
        for study, scenario, cid, order, key in rows:
            scopes = gallery.blob(db, key)["scopes"]
            scope = scopes["total"]
            points = decode_money_curve(gallery.blob(db, scope["money_curve"]))
            stats = scope["stats"]
            previous = F()
            trajectory = []
            for point in points:
                cumulative = F(point["rp"])
                trajectory.append([str(cumulative - previous), point["peak_spent"]])
                previous = cumulative
            require(
                [p["ms"] for p in points] == starts
                and previous == F(stats["rp"])
                and max(F(m[1]) for m in trajectory) == F(stats["spent_max"]),
                "archive financial mismatch",
            )
            name = "|".join((study, scenario.rsplit("/", 1)[0], cid))
            pair = result.setdefault(name, {})
            require(order not in pair, "duplicate archived order")
            pair[order] = trajectory
            active = buys = sells = 0
            counts: Row = {}
            for v in VENUES:
                a, b, s = venue_activity(v, scopes[v]["curve"])
                require(
                    (b, s) == (scopes[v]["stats"]["buy_count"], scopes[v]["stats"]["sell_count"]),
                    "archived venue trade count differs",
                )
                active += a
                buys += b
                sells += s
                if venue_counts:
                    counts[v] = dict(active=a, buys=b, sells=s)
            if venue_counts:
                activity.setdefault(name, {})[order] = counts
            require(
                (buys, sells) == (stats["buy_count"], stats["sell_count"]),
                "archived portfolio trade count differs",
            )
            rankings.setdefault(name, {})[order] = [
                str(100 * previous / 24 / F(stats["spent_max"])),
                active,
            ]
    require(
        bool(result) and all(set(row) == set(ORDERS) for row in result.values()),
        "incomplete archived pair",
    )
    robust = {
        cid: (min(F(p[o][0]) for o in ORDERS), min(p[o][1] for o in ORDERS))
        for cid, p in rankings.items()
    }
    eligible = [cid for cid in robust if robust[cid][1] == 150]

    def best(options: list[str]) -> str:
        return min(options, key=lambda cid: (-robust[cid][0], cid))

    return result, dict(
        edition=edition,
        cohorts=cohorts,
        rankings=rankings,
        paired=len(result),
        fully_covered=len(eligible),
        best=best(list(robust)),
        best_covered=best(eligible) if eligible else None,
        **({"venue_counts": activity} if venue_counts else {}),
    )


def archived_comparison(root: Path, edition: str, *, venue_counts: bool = False) -> tuple[Row, Row]:
    path = root / "archive.bin"
    stamp = root / "archive-receipt.json"
    if not stamp.exists():
        paths, stats = historical_paths(edition, venue_counts=venue_counts)
        save_binary(path, dict(paths=paths, summary=stats))
        freeze(stamp, dict(edition=edition, sha256=run.sha256(path)))
    receipt = run.read_json(stamp)
    require(receipt["edition"] == edition, "comparison archive changed")
    packed = read_binary(path, receipt["sha256"])
    require(
        not venue_counts or "venue_counts" in packed["summary"], "incomplete archive trade counts"
    )
    return packed["paths"], packed["summary"]


def audit(root: Path, st: Row, groups: Row, joint: list[Row]) -> tuple[Row, Row, Row, Row]:
    all_stages = {**st["required"], **({"joint": joint} if joint else {})}
    series: Row = {}
    panels: Row = {}
    evidence: Row = {}
    configs: Row = {}
    checked = set()
    cov = coverage(st.get("daily_coverage"))
    for stage, cases in all_stages.items():
        folder = root / "rounds" / stage
        saved = run.read_json(folder / "verified.json")
        plan = run.read_json(verified(folder / "study.json", saved["manifest_sha256"]))
        prefix = read_training(folder)
        require(
            plan["study_sha256"] == run.sha256(root / "study.json")
            and [c for batch in plan["configs"].values() for c in batch] == cases,
            "execution configuration order differs",
        )
        for key, sha in saved["groups"].items():
            checked.add(key)
            require(groups[key] == sha, "group changed after training")
            arm, order = key.rsplit("/", 1)
            receipt = run.read_json(verified(root / "runs" / key / "verified.json", sha))
            bindings = read_binary(root / "runs" / key / "results.bin", receipt["results_sha256"])
            ex = receipt["execution"]
            actual = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
            ref = st["references"][order]
            template = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
            require(
                actual
                == dict(
                    template,
                    configurations=plan["configs"][arm],
                    output_dir=ex["result_dir"],
                    resume=actual["resume"],
                    review_pending_sell_once_after_hour_v1=True,
                    record_tp_sell_wait_v1=True,
                )
                and ex["binary_sha256"] == st["binary"]["sha256"]
                and receipt["records"] == RECORDS
                and receipt["identity"]
                == dict(
                    study=saved["manifest_sha256"],
                    scenario=key,
                    first=0,
                    end=len(plan["configs"][arm]),
                ),
                "real execution differs from frozen terms",
            )
            for cfg, f in zip(plan["configs"][arm], source_frames(root, key, sha), strict=True):
                cid = cfg["id"]
                require(
                    f["id"] == cid
                    and bindings[cid]
                    == dict(config_id=cid, trade_hash=f["trade_hash"], pairs=f["pair_fingerprint"])
                    and order not in evidence.setdefault(cid, {}),
                    "changed or duplicate trajectory",
                )
                path = monthly(f, cov, 24)
                require(path[:12] == prefix["cases"][cid][order], "changed training months")
                obs = analyze(f, cov, "D", "once60", fresh=True, additional_review=True)
                if "daily_coverage" in st:
                    from scripts.turnover_days import open_inventory

                    obs["open_inventory"] = open_inventory(
                        f["portfolio_selection"]["end_positions"], st["window"][1]
                    )
                _, eps = signed_episodes(f, list(VENUES), *st["window"])
                obs["episodes"] = eps
                if "rank_exit_v1" in cfg:
                    counts = f["rank_counts"]
                    require(
                        f["rank_exit_v1"] == cfg["rank_exit_v1"]
                        and set(counts)
                        == {"offers", "missing_offers", "retained_buy_fills", "reduced_tp_closures"}
                        and all(type(v) is int and v >= 0 for v in counts.values())
                        and counts["retained_buy_fills"] <= counts["offers"]
                        and counts["missing_offers"] <= counts["offers"]
                        and counts["retained_buy_fills"] <= f["total"]["buy_count"]
                        and counts["reduced_tp_closures"] <= f["total"]["sell_count"],
                        "unbound rank-exit counts",
                    )
                    obs["rank_counts"] = counts
                for j, venue in enumerate(VENUES):
                    venue_stats = obs["venues"][venue]
                    purchased = sum(F(m["purchases"][j]) for m in path)
                    area = sum(F(m["cost_ms"][j]) for m in path)
                    require(purchased == F(venue_stats["principal"]), "venue purchase cost differs")
                    venue_stats["event_holding_days"] = (
                        str(area / purchased / DAY_MS) if purchased else None
                    )
                panels.setdefault(cid, {})[order] = obs
                series.setdefault(cid, {})[order] = path
                evidence[cid][order] = dict(
                    record=uid(root.name, key, cid), group=key, receipt_sha256=sha, **bindings[cid]
                )
                configs[cid] = cfg
    require(
        checked == groups.keys()
        and len(configs) == sum(map(len, st["required"].values())) + len(joint)
        and all(set(p) == set(ORDERS) for p in evidence.values()),
        "incomplete final ledger",
    )
    return series, panels, evidence, configs


def rank_settings(scores: Row, configs: Row, controls: dict[int, Row] | None = None) -> list[str]:
    def rank(cid: str) -> tuple[Any, ...]:
        s = scores[cid]
        k, step, venue, g, days, _ = terms(configs[cid])
        changes = sum((step != 5, venue != 4, g != 2, days != 0))
        if controls:
            changes = sum(
                configs[cid].get(f) != controls[k].get(f)
                for f in ("addition_age_v1", "tp_pct", "max_additions_v1")
            )
        return (
            not s["goal"],
            -s["active"],
            s["rp"] is None,
            F(s["days"] or 0),
            F(s["concentration"] or 0),
            -F(s["rp"] or 0),
            changes,
            k,
            cid,
        )

    return sorted(scores, key=rank)


def report(
    root: Path,
    study: Row,
    configs: Row,
    panels: Row,
    series: Row,
    scores: Row,
    order: list[str],
    best: str | None,
    folds: list[Row],
    bayes: Row,
    bias: Row,
    archive: Row,
) -> None:
    winner = order[0]

    def show(cid: str) -> str:
        s = scores[cid]
        return (
            f"`{cid}`, RP {two(s, 'pct')}%, удержание {two(s, 'holding')} суток, "
            f"охват {s['active']}/{s['possible']}, максимальная доля биржи "
            f"{two(s, 'concentration')}%"
        )

    lines = [
        "# Возраст докупок, индивидуальный TP и число докупок"
        if "single" in study["required"]
        else "# Сетка BUY, возраст докупок и пороги TP",
        "",
        "Ноябрь 2024 — октябрь 2026 UTC. Начальные позиции пусты. В каждом варианте "
        "5 212 пар, семь бирж и 2 849 453 500 архивных записей. В каждой ячейке "
        "сначала OHLC, затем OLHC.",
        "",
        "Средний месячный RP равен 100 × сумме чистых результатов закрытий после обеих комиссий "
        "/ 24 / максимальному одновременному spent. Удержание равно интегралу spent "
        "по календарному "
        "времени, делённому на сумму цен приобретения. Остатки учтены до конца периода.",
        "",
        f"**По согласованному приоритету** — {show(winner)}.",
        "",
        f"Цель и полное покрытие в обоих порядках достигнуты у "
        f"**{sum(s['goal'] for s in scores.values())} из {len(configs)}**.",
    ]
    if best is not None:
        lines += ["", f"**Максимальный меньший RP при полном покрытии** — {show(best)}."]
    lines += [
        "",
        f"В архиве {archive['paired']} сопоставимых двухлетних вариантов. "
        f"На всех доступных бирже-месяцах торговали {archive['fully_covered']}. "
        "Для каждого архивного результата сверены количество BUY и SELL по биржам и чистый RP.",
    ]
    for label, ref_id in (
        ("Максимальный RP в архиве", archive["best"]),
        ("Максимальный архивный RP при полном охвате", archive["best_covered"]),
    ):
        if ref_id:
            pair = archive["rankings"][ref_id]
            lines += [
                "",
                f"{label} — `{ref_id}`, "
                + " / ".join(fmt(pair[o][0]) for o in ORDERS)
                + "%, "
                + " / ".join(str(pair[o][1]) for o in ORDERS)
                + " активных бирже-месяцев из 150.",
            ]
    comparison_ids = list(dict.fromkeys([winner, *([best] if best else []), *study["controls"]]))
    if "single" in study["required"]:
        lines += [
            "",
            f"Сохранено {sum(row[2] for row in archive['cohorts'])} исходов "
            "по всем периодам и составам. Архивное сравнение выше использует тот же "
            "двухлетний период, состав рынка и оба порядка цен.",
            "",
            "| Контроль или лидер | Чистый RP закрытий, OHLC / OLHC | "
            "Пик spent, OHLC / OLHC | Остаток spent в конце | Из него на парах "
            "с рано закончившимися ценами |",
            "|---|---:|---:|---:|---:|",
        ]
        for cid in comparison_ids:

            def money(key: str, row: Row = panels[cid]) -> str:
                return " / ".join(fmt(row[o]["money"][key]) for o in ORDERS)

            ending = " / ".join(fmt(panels[cid][o]["spent"]) for o in ORDERS)
            stale = " / ".join(fmt(panels[cid][o]["stale_cost"]) for o in ORDERS)
            lines.append(
                f"| `{cid}` | {money('rp')} | {money('peak_spent')} | {ending} | {stale} |"
            )
    for cid in comparison_ids:
        k = terms(configs[cid])[0]
        ref = next(c for c in study["controls"] if terms(configs[c])[0] == k)
        s = scores[cid]
        if cid != ref:
            delta = " / ".join(
                fmt(F(s["orders"][o]["pct"]) - F(scores[ref]["orders"][o]["pct"])) for o in ORDERS
            )
            lines += ["", f"Разница RP у `{cid}` относительно своего контроля — {delta} п. п."]
    if "single" in study["required"]:
        lines += [
            "",
            "Первая покупка открывает позицию. Лимит в две или три докупки "
            "разрешает соответственно три или четыре исполнения BUY до полного закрытия. "
            "По истечении возраста снимается оставшийся BUY. Открытые позиции ждут TP.",
            "",
            "| Настройка | Возраст, суток | TP монеты | Докупок | Средний RP, OHLC / OLHC, % |",
            "|---|---:|---:|---:|---:|",
        ]
        for cid, c in configs.items():
            lines.append(
                f"| `{cid}` | {terms(c)[4]} | {int(F(c['tp_pct']))}% | "
                f"{c.get('max_additions_v1', 'без лимита')} | {two(scores[cid], 'pct')} |"
            )
    for k in () if "single" in study["required"] else (10, 12):
        lines += [
            "",
            f"## Топ-{k}. Биржевой и глобальный TP",
            "",
            "Ячейка содержит меньший RP из двух порядков в процентах. Звёздочка означает "
            "пропуск торгов в доступном бирже-месяце хотя бы в одном порядке.",
            "",
            "| TP биржи / глобальный TP | 1% | 2% | 3% | 4% | 5% | 6% |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for v in range(2, 7):
            row = [scores[configuration(k, venue=v, global_tp=g)["id"]] for g in range(1, 7)]
            lines.append(
                f"| {v}% | "
                + " | ".join(fmt(s["rp"]) + ("*" if s["active"] != 150 else "") for s in row)
                + " |"
            )
    lines += [
        "",
        "## Все настройки",
        "",
        "| Конфигурация | RP, % | Удержание, сутки | Бирже-месяцы | Концентрация, % | "
        "Биржевые TP | Завершены / открыты OHLC · OLHC | Глобальные TP | Завершены / "
        "открыты OHLC · OLHC | "
        "Открытые позиции в конце |",
        "|---|---:|---:|---:|---:|---:|---|---:|---|---:|",
    ]
    venue_lines = [
        "# Сделки и удержание по биржам",
        "",
        "Охват считает один месяц при наличии хотя бы одной архивной записи. "
        "В числитель входит месяц с исполненным BUY или SELL. Открытые остатки "
        "учтены до конца наблюдения. Помесячные данные сохранены в comparison.bin.",
        "",
        "| Конфигурация | Порядок | Биржа | Записей | BUY | SELL | Активные / доступные месяцы | "
        "Удержание, суток | RP закрытий | Биржевые TP | Завершены / открыты |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for cid in order:
        s = scores[cid]
        observations = panels[cid]

        def counts(field: str, obs: Row = observations) -> str:
            return " / ".join(str(obs[o][field]) for o in ORDERS)

        def exits(venues: tuple[str, ...], obs: Row = observations) -> str:
            return " · ".join(
                " / ".join(
                    str(sum(obs[o]["episodes"][v][field] for v in venues))
                    for field in ("completed", "unfinished")
                )
                for o in ORDERS
            )

        lines.append(
            f"| `{cid}` | {two(s, 'pct')} | {two(s, 'holding')} | {s['active']}/{s['possible']} | "
            f"{two(s, 'concentration')} | {counts('venue_tp')} | {exits(VENUES)} | "
            f"{counts('global_tp')} | {exits(('total',))} | {counts('open')} |"
        )
        for o in ORDERS:
            path = series[cid][o]
            for j, venue in enumerate(VENUES):
                e = observations[o]["episodes"][venue]
                b = sum(m["buys"][j] for m in path)
                sells = sum(m["sells"][j] for m in path)
                seen = sum(m["records"][j] > 0 for m in path)
                active = sum(m["buys"][j] + m["sells"][j] > 0 for m in path)
                r = sum(F(m["venue_rp"][j]) for m in path)
                venue_lines.append(
                    f"| `{cid}` | {o.upper()} | {venue} | {sum(m['records'][j] for m in path)} | "
                    f"{b} | {sells} | {active}/{seen} | "
                    f"{fmt(observations[o]['venues'][venue]['event_holding_days'])} | "
                    f"{fmt(r)} | {e['signals']} | {e['completed']} / {e['unfinished']} |"
                )
    for cid in comparison_ids if "single" in study["required"] else [winner]:
        venue_lines += [
            "",
            f"## Сделки по месяцам · `{cid}`",
            "",
            "| Месяц UTC | Биржа | Исходных записей | BUY OHLC / OLHC | SELL OHLC / OLHC |",
            "|---|---|---:|---:|---:|",
        ]
        for a, other in zip(series[cid]["ohlc"], series[cid]["olhc"], strict=True):
            require(
                a["month"] == other["month"] and a["records"] == other["records"],
                "coverage differs by order",
            )
            for j, venue in enumerate(VENUES):
                venue_lines.append(
                    f"| {a['month']} | {venue} | {a['records'][j]} | "
                    f"{a['buys'][j]} / {other['buys'][j]} | {a['sells'][j]} / {other['sells'][j]} |"
                )
    lines += [
        "",
        "## Последовательная проверка по кварталам",
        "",
        "| Следующий квартал | Выбрано по прошлому | Средний RP, % | Удержание, суток | Охват |",
        "|---|---|---:|---:|---:|",
    ]
    for fold in folds:
        cid = fold["choice"]
        s = fold["scores"][cid]
        lines.append(
            f"| {' … '.join([fold['months'][0], fold['months'][-1]])} | `{cid}` | "
            f"{two(s, 'pct')} | {two(s, 'holding')} | {s['active']}/{s['possible']} |"
        )
    lines += [
        "",
        "## Неопределённость и отбор",
        "",
        "Оба порядка цен используют одну историю. В байесовской оценке календарные блоки общие, "
        "пик spent зафиксирован. Интервал относится к меньшему RP и этим наблюдаемым условиям.",
        "",
        "| Вариант | Блок, мес. | 95% интервал RP, % | Доля выборок с RP ≥10% в обоих порядках | "
        "95% интервал разницы RP с контролем, п. п. |",
        "|---|---:|---:|---:|---:|",
    ]
    for cid in comparison_ids:
        for size, trial in bayes.items():
            item = trial["rows"][cid]
            a, _, b = item["rp_interval_pct"]
            delta_band = "контроль"
            if "delta_interval_pp" in item:
                lower, _, upper = item["delta_interval_pp"]
                delta_band = f"{fmt(lower)} … {fmt(upper)}"
            lines.append(
                f"| `{cid}` | {size} | {fmt(a)} … {fmt(b)} | "
                f"{fmt(F(100 * item['target_draws'], trial['draws']))}% | {delta_band} |"
            )
    lines += [
        "",
        "| Панель | Сравнений | Разных траекторий | PBO | DSR выбранного OHLC / OLHC |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, tests in bias.items():
        alias = tests["aliases"][winner]
        dsr = [tests["dsr"][o]["rows"].get(alias, {}).get("effective") for o in ORDERS]
        lines.append(
            f"| {name} | {tests['raw']} | {tests['unique']} | {fmt(100 * tests['pbo']['pbo'])}% | "
            + " / ".join(fmt(100 * x, 4) + "%" if x is not None else "—" for x in dsr)
            + " |"
        )
    lines += [
        "",
        "PBO проверяет ранг победителя на оставленных кварталах. DSR учитывает перебор и "
        "асимметрию месячных результатов. Двухлетнее окно уже использовалось при выборе контролей. "
        "Проверка ретроспективная. [Сделки по биржам](EXCHANGE_TRADES.md) · "
        "[Точные результаты и помесячные данные](comparison.bin)",
    ]
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(venue_lines) + "\n")


def publish(root: Path, st: Row, groups: Row, joint: list[Row]) -> None:
    series, panels, evidence, configs = audit(root, st, groups, joint)
    scores = {cid: pair_score(paths, 0, 24) for cid, paths in series.items()}
    for cid, s in scores.items():
        require(
            s["possible"] == 150
            and all(
                F(s["orders"][o]["pct"]) == F(panels[cid][o]["money"]["pct"])
                and s["orders"][o]["active"] == panels[cid][o]["coverage"]
                for o in ORDERS
            ),
            "independent monthly RP or coverage differs from native totals",
        )
    anchors = {terms(configs[cid])[0]: configs[cid] for cid in st["controls"]}

    def rank(s: Row) -> list[str]:
        return rank_settings(s, configs, anchors if "single" in st["required"] else None)

    order = rank(scores)
    eligible = [c for c in order if scores[c]["active"] == 150]
    best = max(eligible, key=lambda c: F(scores[c]["rp"])) if eligible else None
    folds = walk_forward(root, series, ranker=rank)
    families = {terms(configs[cid])[0]: cid for cid in st["controls"]}
    refs = {cid: families[terms(cfg)[0]] for cid, cfg in configs.items()}
    bayes = {
        str(b): posterior(
            panels,
            coverage()["months"],
            b,
            references={k: (v if k != v else None) for k, v in refs.items()},
        )
        for b in (3, 6)
    }
    local = money_paths(series)
    old, archive = archived_comparison(root, st["archive_edition"])
    require(not (set(old) & set(local)), "archive identity collision")
    bias = {"local": selection_bias(local), "archive_and_local": selection_bias({**old, **local})}
    save_binary(root / "selection-bias.bin", bias)
    save_binary(
        root / "comparison.bin",
        dict(
            schema="grid-leader-additions-comparison-v1"
            if "single" in st["required"]
            else "grid-buy-age-tp-comparison-v1",
            study_sha256=run.sha256(root / "study.json"),
            ledger_sha256=run.sha256(root / "runs-verified.json"),
            decision_sha256=run.sha256(root / "joint-decision.json"),
            configs=configs,
            monthly=series,
            scores=scores,
            evidence=evidence,
            panels=panels,
            ranks=order,
            pareto=robust_set(scores),
            choice=order[0],
            highest_covered_rp=best,
            folds=folds,
            bayes=bayes,
            archive=archive,
            archive_receipt_sha256=run.sha256(root / "archive-receipt.json"),
            bias_sha256=run.sha256(root / "selection-bias.bin"),
        ),
    )
    report(root, st, configs, panels, series, scores, order, best, folds, bayes, bias, archive)
    publish_cards(
        root,
        groups,
        scores,
        evidence,
        "grid-leader-additions-results-v1"
        if "single" in st["required"]
        else "grid-buy-age-tp-results-v1",
    )


def publish_cards(
    root: Path,
    groups: Row,
    scores: Row,
    evidence: Row,
    schema: str,
    *,
    reused_controls: Row | None = None,
) -> None:
    files = {
        n: run.sha256(root / n) for n in ("RESULTS.md", "EXCHANGE_TRADES.md", "comparison.bin")
    }
    count = 2 * len(scores)
    reused = reused_controls or {}
    pub = root / "publication.json"
    freeze(
        pub,
        dict(
            schema=schema,
            status="VERIFIED",
            study_sha256=run.sha256(root / "study.json"),
            groups=groups,
            cases=count - len(reused),
            total_cases=count,
            reused_controls=reused,
            results_sha256=files["comparison.bin"],
        ),
    )
    freeze(
        root / "report-receipt.json",
        dict(
            status="VERIFIED",
            publication_sha256=run.sha256(pub),
            trajectories=count,
            fresh=count - len(reused),
            reused=len(reused),
            files=files,
        ),
    )
    edition = extend(pub, DEFAULT.parent)
    gallery = Gallery(DEFAULT, edition=edition.name)
    with closing(gallery.connect()) as db:
        for cid, paths in evidence.items():
            for o, r in paths.items():
                row = db.execute(
                    "select pairs,card from cases where uid=?", (r["record"],)
                ).fetchone()
                require(row is not None and row["pairs"] == 5212, "missing gallery card")
                card = gallery.blob(db, row["card"])
                require(
                    card["trade_hash"] == r["trade_hash"]
                    and F(card["scopes"]["total"]["stats"]["monthly_rp_pct"])
                    == F(scores[cid]["orders"][o]["pct"]),
                    "gallery result differs from native trajectory",
                )
    freeze(
        root / "streamlit-publication.json",
        dict(edition=edition.name, publication_sha256=run.sha256(pub), cases=count),
    )
