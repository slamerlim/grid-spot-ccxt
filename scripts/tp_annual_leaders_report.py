"""Reconcile the paired two-year trajectories and append fresh cards to the research gallery."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.build_results_gallery import extend
from scripts.research_accounting_output import financial_rows, require
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery, uid
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary, summarize
from scripts.run_tp_minute import freeze
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES, monthly, source_frames
from scripts.tp_adaptive_report import pair_score
from scripts.tp_annual_leaders import EDITION
from scripts.tp_fast_report import signed_episodes
from scripts.tp_minute_report import coverage

Row = dict[str, Any]


def verify_previous(st: Row, values: Row) -> int:
    gallery = Gallery(DEFAULT, edition=EDITION)
    verified_count = 0
    with closing(gallery.connect()) as db:
        for r in st["nominations"]:
            if r["pairs"] != 5212:
                continue
            study, lane = r["study"], r["scenario"].replace("annual", "continuous")
            if study.startswith("top100-controls-risk-"):
                study, lane = "top100-risk-24m-20261204-v8rgm_c3", "risk"
            case = st["bases"][r["base"]]["modes"]["original"]
            for o in ORDERS:
                saved = db.execute(
                    "select * from cases where uid=? and period=? and pairs=5212",
                    (uid(study, lane + "/" + o, r["cid"]), "2024-11-01 — 2026-10-31"),
                ).fetchone()
                if saved is None:
                    continue
                card = gallery.blob(db, saved["card"])
                m = values[case][o]["money"]
                old = card["scopes"]["total"]["stats"]
                require(
                    m["trade_hash"] == card["trade_hash"]
                    and F(m["rp"]) == F(old["rp"])
                    and F(m["peak_spent"]) == F(old["spent_max"])
                    and m["buys"] == old["buy_count"]
                    and m["sells"] == old["sell_count"],
                    "original two-year control diverged from its archive",
                )
                verified_count += 1
    return verified_count


def formatted(value: Any) -> str:
    return "—" if value is None else f"{float(F(value)):.2f}"


def publish(root: Path, st: Row, plan: Row, groups: Row) -> None:
    wanted: dict[tuple[Path, str, str], Row] = defaultdict(dict)
    for k, sha in sorted(groups.items()):
        arm, o = k.rsplit("/", 1)
        for cid, token in plan["binding"][arm].items():
            wanted[root, k, sha][cid] = (token, o, None)
    for t, paths in plan["reuse"].items():
        for o, v in paths.items():
            wanted[Path(v["root"]), v["group"], v["receipt_sha256"]][v["cid"]] = (t, o, v)
    data: Row = {}
    series: Row = {}
    cover = coverage()
    for (source, k, sha), requested in wanted.items():
        stamp = run.read_json(verified(source / "runs" / k / "verified.json", sha))
        native = read_binary(source / "runs" / k / "results.bin", stamp["results_sha256"])
        seen = set()
        for frame in source_frames(source, k, sha):
            cid = frame["id"]
            if cid not in requested:
                continue
            t, o, old = requested[cid]
            binding = native[cid]
            require(
                binding["trade_hash"] == frame["trade_hash"]
                and binding["pairs"] == frame["pair_fingerprint"]
                and (
                    old is None
                    or (
                        old["trade_hash"] == binding["trade_hash"]
                        and old["pairs"] == binding["pairs"]
                    )
                ),
                "trajectory trade or pair binding differs",
            )
            totals, ms = financial_rows(frame)
            money = summarize(totals["total"], ms["total"], binding, "continuous")
            obs = monthly(frame, cover, 24)
            _, episodes = signed_episodes(frame, list(VENUES), *st["period"])
            require(o not in data.setdefault(t, {}), "duplicate supplement trajectory")
            data[t][o] = dict(
                money=money,
                episodes=episodes,
                group=k,
                source=str(source),
                receipt_sha256=sha,
                record=uid(source.name, k, cid),
            )
            series.setdefault(t, {})[o] = obs
            seen.add(cid)
        require(seen == requested.keys(), "source lacks a nominated configuration")
    require(
        data.keys() == st["cases"].keys() and all(set(v) == set(ORDERS) for v in data.values()),
        "incomplete annual leader supplement",
    )
    scores = {t: pair_score(paths, 0, 24) for t, paths in series.items()}
    for t, score in scores.items():
        require(
            score["possible"] == 150
            and all(F(score["orders"][o]["pct"]) == F(data[t][o]["money"]["pct"]) for o in ORDERS),
            "RP or coverage differs from native result",
        )
    reproduced = verify_previous(st, data)
    origins: dict[str, list[Row]] = defaultdict(list)
    for r in st["nominations"]:
        origins[r["base"]].append(r)
    lines = [
        "# Годовые лидеры в непрерывном двухлетнем бэктесте",
        "",
        "1 ноября 2024 — 31 октября 2026 UTC. Пустой старт, 5 212 пар семи бирж. "
        "В колонках указаны OHLC / OLHC. Средний месячный RP — чистый результат закрытий "
        "после обеих комиссий, делённый на 24 и на максимальный одновременный spent.",
        "",
        "Год отбора входит в двухлетнее окно. Перенос лидеров со 109 пар выделен отдельно.",
        "",
        f"С архивом совпали {reproduced} проверок исходного двухлетнего результата.",
    ]
    venues = [
        "# Сделки за два года по биржам",
        "",
        "Месяц с данными содержит хотя бы одну запись. Активность — хотя бы один BUY или SELL.",
        "",
        "| Настройка | SELL | Порядок | Биржа | BUY | SELL | Активных / с данными |",
        "|---|---|---|---|---:|---:|---:|",
    ]
    for size in (5212, 109):
        lines += [
            "",
            f"## Отбор на {size} парах",
            "",
            "| База | SELL | Средний RP, % | Удержание, суток | Активных / с данными |",
            "|---|---|---:|---:|---:|",
        ]
        trials = [
            (b, mode, t)
            for b, profile in st["bases"].items()
            if any(r["pairs"] == size for r in origins[b])
            for mode, t in profile["modes"].items()
        ]
        for b, mode, t in sorted(trials, key=lambda x: (-F(scores[x[2]]["rp"]), x)):
            name = st["bases"][b]["config"]["id"] + " · " + b[:10]
            s = scores[t]

            def both(field: str, score: Row = s) -> str:
                return " / ".join(formatted(score["orders"][o][field]) for o in ORDERS)

            lines.append(
                f"| {name} | {mode} | {both('pct')} | {both('holding')} | "
                f"{s['active']}/{s['possible']} |"
            )
            for o in ORDERS:
                months = series[t][o]
                for j, v in enumerate(VENUES):
                    buy = sum(m["buys"][j] for m in months)
                    sell = sum(m["sells"][j] for m in months)
                    active = sum(m["buys"][j] + m["sells"][j] > 0 for m in months)
                    possible = sum(m["records"][j] > 0 for m in months)
                    venues.append(
                        f"| {name} | {mode} | {o} | {v} | {buy} | {sell} | {active}/{possible} |"
                    )
    atomic_text(root / "RESULTS.md", "\n".join(lines) + "\n")
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(venues) + "\n")
    save_binary(
        root / "comparison.bin",
        dict(
            study_sha256=run.sha256(root / "study.json"),
            cases={k: data[k] for k in sorted(data)},
            scores=scores,
            monthly=series,
            nominations=st["nominations"],
            bases=st["bases"],
            original_checks=reproduced,
        ),
    )
    files = {
        k: run.sha256(root / k) for k in ("comparison.bin", "RESULTS.md", "EXCHANGE_TRADES.md")
    }
    fresh = 2 * (len(scores) - len(plan["reuse"]))
    reused = {t + "/" + o: v for t, paths in plan["reuse"].items() for o, v in paths.items()}
    pub = root / "publication.json"
    freeze(
        pub,
        dict(
            schema="grid-annual-leaders-24m-results-v1",
            status="VERIFIED",
            study_sha256=run.sha256(root / "study.json"),
            groups=groups,
            cases=fresh,
            total_cases=2 * len(scores),
            reused_controls=reused,
            results_sha256=files["comparison.bin"],
        ),
    )
    freeze(
        root / "report-receipt.json",
        dict(
            status="VERIFIED",
            publication_sha256=run.sha256(pub),
            trajectories=2 * len(scores),
            fresh=fresh,
            reused=len(reused),
            files=files,
        ),
    )
    edition = extend(pub, DEFAULT.parent)
    gallery = Gallery(DEFAULT, edition=edition.name)
    with closing(gallery.connect()) as db:
        for paths in data.values():
            for v in paths.values():
                row = db.execute(
                    "select pairs,card from cases where uid=?", (v["record"],)
                ).fetchone()
                require(row is not None and row["pairs"] == 5212, "missing published result")
                card = gallery.blob(db, row["card"])
                require(
                    card["trade_hash"] == v["money"]["trade_hash"]
                    and F(card["scopes"]["total"]["stats"]["monthly_rp_pct"])
                    == F(v["money"]["pct"]),
                    "published card differs",
                )
    freeze(
        root / "streamlit-publication.json",
        dict(
            edition=edition.name,
            publication_sha256=run.sha256(pub),
            new_cards=fresh,
            reused_cards=len(reused),
        ),
    )
