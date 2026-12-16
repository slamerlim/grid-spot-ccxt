"""Audit synchronized capital, venue execution and selection risk for the two portfolios."""

from __future__ import annotations

from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.portfolio_tp_accounting import combine, phases, synchronize
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.risk_factorial_design import GRACE, GRACE_SHA
from scripts.risk_factorial_report import get_bin
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_portfolio_tp import FIRST, SECOND, WEIGHTS, controls
from scripts.run_tp_buy_grace import PARENT, PARENT_SHA, parent_data
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.sell_days_design import bound
from scripts.sell_days_report import selection, sell_share
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES, source_frames
from scripts.tp_adaptive_validation import selection_bias
from scripts.tp_buy_grace_report import archive_panel
from scripts.tp_fast_bayes import posterior
from scripts.tp_sell_study_report import money_paths
from scripts.turnover_days import score

Row = dict[str, Any]


def archive(st: Row) -> tuple[Row, set[str]]:
    parent = run.read_json(bound(st["parent"]))
    previous = run.read_json(bound(run.read_json(bound(parent["study"]))["previous"]))
    factorial = run.read_json(bound(run.read_json(bound(previous["study"]))["previous"]))
    paths, covered = archive_panel(parent_data(PARENT, PARENT_SHA)[1])

    def add(d: Row) -> None:
        for k, p in money_paths(d["monthly"]).items():
            require(paths.setdefault(k, p) == p, "conflicting historical trajectory")
            if d["scores"][k]["active"] == 150:
                covered.add(k)

    add(parent_data(GRACE, GRACE_SHA)[1])
    for w in get_bin(factorial["result"])["waves"].values():
        doc = bound(run.read_json(bound(w))["publication"])
        block = read_binary(doc.parent / "comparison.bin", run.read_json(doc)["results_sha256"])
        for ref in block["packets"]:
            add(get_bin(ref))
    for ref in get_bin(previous["comparison"])["packets"]:
        add(get_bin(ref))
    last = get_bin(parent["comparison"])
    for ref in last["packet_results"]:
        add(get_bin(ref))
    require(
        len(paths) == last["archive"]["paired_two_year_configurations"]
        and len(covered) == last["archive"]["covered"],
        "incomplete paired archive or activity evidence",
    )
    return paths, covered


def publish(root: Path, st: Row, proofs: list[Row]) -> None:
    books: Row = {}
    first = proofs[0]
    terms = {c["id"]: c for c in st["cases"]}
    evidence: Row = {}
    for arm, p in zip((FIRST, SECOND), proofs, strict=True):
        d = get_bin(p["data"])
        require(books.keys().isdisjoint(d["monthly"]), "duplicate configuration")
        books.update(d["monthly"])
        for order in ORDERS:
            key = f"{arm}/once60/{order}"
            for frame in source_frames(root, key, p["groups"][key]):
                cid = frame["id"]
                require(
                    frame.get("position_tp_v1") == terms[cid].get("position_tp_v1"),
                    "reported TP rule differs",
                )
                evidence.setdefault(cid, {})[order] = d["evidence"][cid][order]
    require(books.keys() == terms.keys() and len(terms) == 12, "missing conditional TP results")
    a, b = [c["id"] for c in controls()]
    dates = [m["month"] for m in books[a]["ohlc"]]
    edges = [
        int(datetime.strptime(m, "%Y-%m").replace(tzinfo=UTC).timestamp()) * 1000 for m in dates
    ] + [st["window"][1]]
    require(len(edges) == 25 and edges[0] == st["window"][0], "unexpected two-year window")
    audits: Row = {}
    for o in ORDERS:
        key = f"{FIRST}/once60/{o}"
        receipt = run.read_json(
            verified(root / "runs" / key / "verified.json", first["groups"][key])
        )
        ex = receipt["execution"]
        directory = Path(ex["result_dir"])
        summary = run.read_json(verified(directory / "summary.json", ex["summary_sha256"]))
        ref = summary["portfolio_phases_v1"]
        tape = verified(directory / "series.bin", ref["sha256"])
        require(
            ref["file"] == "series.bin" and tape.stat().st_size == ref["bytes"],
            "phase file length mismatch",
        )
        pair = [books[k][o] for k in (a, b)]
        obs = synchronize([phases(tape, k) for k in (a, b)], edges, pair)
        audits[o] = dict(**obs, file=descriptor(tape))
        for w in WEIGHTS:
            books.setdefault(f"portfolio-1x{w}", {})[o] = combine(pair[0], pair[1], obs["peaks"], w)
    scores = {k: score(p, 0, 24) for k, p in books.items()}
    decision = selection(scores)
    folds = []
    for n in st["folds"]:
        train = selection({k: score(p, 0, n) for k, p in books.items()})
        choice = train["shortest_at_target"] or train["highest_covered_rp"]
        require(choice is not None, "no eligible training configuration")
        folds.append(dict(months=n, choice=choice, held=score(books[choice], n, n + 3)))
    paths, covered = archive(st)
    newpaths = money_paths(books)
    for k, v in newpaths.items():
        require(paths.setdefault(k, v) == v, "replayed archived monthly cash trajectory changed")
        if scores[k]["active"] == scores[k]["possible"] == 150:
            covered.add(k)
    panels = {
        k: {
            o: dict(
                money=dict(
                    monthly=[[v["month"], v["rp"], v["peak"]] for v in p[o]],
                    peak_spent=scores[k]["orders"][o]["peak"],
                    pct=scores[k]["orders"][o]["pct"],
                )
            )
            for o in ORDERS
        }
        for k, p in books.items()
    }
    parents = {k: next((c for c in (a, b) if k != c and k.startswith(c)), None) for k in books}
    parents["portfolio-1x2"] = "portfolio-1x1"
    bootstrap = {
        str(w): posterior(panels, dates, w, draws=8192, seed=st["seed"], references=parents)
        for w in (3, 6)
    }
    diagnostics = root / "selection-bias.bin"
    bias = {
        label: selection_bias(p)
        for label, p in (("all", paths), ("covered", {k: paths[k] for k in sorted(covered)}))
    }
    save_binary(diagnostics, bias)
    out = root / "comparison.bin"
    save_binary(
        out,
        dict(
            scores=scores,
            monthly=books,
            phase_audits=audits,
            evidence=evidence,
            decision=decision,
            walk_forward=folds,
            posterior=bootstrap,
            selection_bias=descriptor(diagnostics),
        ),
    )
    lines = [
        "# Два независимых портфеля и условия TP монеты",
        "",
        "Ноябрь 2024 — октябрь 2026 UTC. Обе комиссии учтены в RP закрытий. "
        "Средний месячный процент равен 100 × RP / 24 / пик одновременного spent.",
        "",
        "| Конфигурация | RP OHLC, % | RP OLHC, % | Удержание, суток¹ "
        "| Биржа-месяцы | Дни с SELL на наименее активной бирже¹, % |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for k, s in sorted(scores.items(), key=lambda x: -F(x[1]["rp"])):
        r = [float(F(s["orders"][o]["pct"])) for o in ORDERS]
        share = sell_share(s)
        if share is None:
            raise ValueError("missing observed days")
        lines.append(
            f"| {k} | {r[0]:.4f} | {r[1]:.4f} | {float(F(s['days'])):.3f} "
            f"| {s['active']}/{s['possible']} | {float(100 * share):.2f} |"
        )
    lines += [
        "",
        "¹ Худший из двух порядков. Открытый остаток учитывается до конца окна. "
        "Копии торгуют независимо по минимальным лотам с "
        "собственными TP. Объём доступной ликвидности неизвестен.",
        "",
        "Цель в обоих порядках и полностью покрытый календарь достигнуты "
        f"у {decision['target_hits']} из {len(scores)} вариантов. "
        f"Кратчайшее удержание среди прошедших — {decision['shortest_at_target']}.",
        "",
        "## Одновременная занятость капитала",
        "",
        "| Пропорция | Порядок | Чистый RP | Пик общего spent | Первое достижение "
        "пика, UTC | RP при раздельном резервировании пиков, % | Совпавшие BUY / SELL¹ |",
        "|---|---|---:|---:|---|---:|---:|",
    ]
    for w in WEIGHTS:
        k = f"portfolio-1x{w}"
        for o in ORDERS:
            row = scores[k]["orders"][o]
            den = F(scores[a]["orders"][o]["peak"]) + w * F(scores[b]["orders"][o]["peak"])
            matching = audits[o]["matched_fills"][str(w)].values()
            at = audits[o]["peak_at"][w - 1]
            when = datetime.fromtimestamp(at // 1000, UTC).isoformat()
            lines.append(
                f"| 1:{w} | {o.upper()} | {float(F(row['rp'])):.4f} "
                f"| {float(F(row['peak'])):.4f} | {when} | "
                f"{float(100 * F(row['rp']) / (24 * den)):.4f} | "
                f"{sum(x[0] for x in matching)} / {sum(x[1] for x in matching)} |"
            )
    lines += [
        "",
        "¹ Исполнения двух стратегий на той же бирже, паре, стороне, цене и фазе. "
        "При 1:2 вторая копия топ-16 повторяет также все исполнения первой копии топ-16.",
        "",
        "## Торговля по биржам",
        "",
        "| Конфигурация | Порядок | Биржа | BUY | SELL | "
        "Месяцы с торгами / с данными | Дни с SELL / с данными |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for k, p in books.items():
        for o in ORDERS:
            for j, v in enumerate(VENUES):
                buy, sell = [sum(m[f][j] for m in p[o]) for f in ("buys", "sells")]
                active = sum(bool(m["buys"][j] + m["sells"][j]) for m in p[o])
                possible = sum(bool(m["records"][j]) for m in p[o])
                day = scores[k]["orders"][o]["venue_days"][v]
                lines.append(
                    f"| {k} | {o.upper()} | {v} | {buy} | {sell} | "
                    f"{active}/{possible} | {day['sell_days']}/{day['available']} |"
                )
    lines += [
        "",
        "## Ретроспективные проверки",
        "",
        "Оба года использовались при первоначальном выборе баз. "
        "В каждом квартале выбор сделан по предыдущим месяцам. "
        "Квартальный RP нормирован на собственный пик "
        "квартала. Позиции переходят через границы периодов.",
        "",
    ]
    for f in folds:
        lines.append(
            f"- После {f['months']} месяцев — {f['choice']}, следующие три "
            f"месяца {float(F(f['held']['rp'])):.3f}% в среднем, худший порядок."
        )
    for label, q in bias.items():
        lines += [
            "",
            f"CSCV для {label} — {q['unique']} различных траекторий, PBO "
            f"{100 * q['pbo']['pbo']:.2f}% по {q['pbo']['splits']} разбиениям.",
        ]
        for k in (a, b, "portfolio-1x1", "portfolio-1x2"):
            alias = q["aliases"].get(k)
            if alias is not None:
                vals = [q["dsr"][o]["rows"].get(alias, {}) for o in ORDERS]
                lines.append(
                    f"- {k}, DSR OHLC / OLHC — " + " / ".join(str(v.get("raw")) for v in vals) + "."
                )
    lines += [
        "",
        "Байесовское перевзвешивание календарных блоков с фиксированным наблюдавшимся пиком spent.",
        "",
    ]
    for k in ("portfolio-1x1", "portfolio-1x2"):
        rates = [100 * bootstrap[str(w)]["rows"][k]["target_draws"] / 8192 for w in (3, 6)]
        lines.append(
            f"- {k}, обе цели в {rates[0]:.1f}% трёхмесячных "
            f"и {rates[1]:.1f}% шестимесячных перевзвешиваний."
        )
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    freeze(
        root / "publication.json",
        dict(
            status="VERIFIED",
            study=descriptor(root / "study.json"),
            decision=descriptor(root / "decision.json"),
            comparison=descriptor(out),
            selection_bias=descriptor(diagnostics),
            report=descriptor(root / "RESULTS.md"),
            final_sources=descriptor(root / "final-inputs/input-verification.json"),
            packets=[descriptor(root / "packets" / a / "receipt.json") for a in (FIRST, SECOND)],
            configurations=12,
            native_trajectories=24,
            portfolio_ratios=2,
            records_per_trajectory=st["records"],
        ),
    )
