"""Verify the leader comparison and publish its exact results and venue activity."""

from __future__ import annotations

import argparse
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _verified_results
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery, uid
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_leaders import ARMS, PARENT, REPORT, SCHEMA, prepare
from scripts.run_tp_minute import REVIEW_MINUTES, freeze
from scripts.top_cadence_report import atomic_text
from scripts.tp_exit_reprice_report import md_row
from scripts.tp_minute_report import analyze, coverage, fmt, wait_metrics
from scripts.venue_seats_report import VENUES

Row = dict[str, Any]
Panel = dict[str, dict[str, Row]]
LABELS = {
    "A6/signal": "Общий топ-10 · TP 6% · на сигнале",
    "A6/minute": "Общий топ-10 · TP 6% · каждую минуту",
    "A6/15min": "Общий топ-10 · TP 6% · каждые 15 минут",
    "D4/signal": "Места биржам · топ-10 · TP 4% · на сигнале",
    "D4/minute": "Места биржам · топ-10 · TP 4% · каждую минуту",
    "D4/15min": "Места биржам · топ-10 · TP 4% · каждые 15 минут",
    "D3/signal": "Места биржам · топ-10 · TP 3% · на сигнале",
    "D4-top12/signal": "Места биржам · топ-12 · TP 4% · на сигнале",
}
BASELINES = {
    "A6/15min": "A6/minute",
    "D4/15min": "D4/signal",
    "D3/signal": "D4/signal",
    "D4-top12/signal": "D4/signal",
}


def audit(root: Path) -> tuple[Panel, Row]:
    pub = run.read_json(root / "publication.json")
    verified(root / "study.json", pub["study_sha256"])
    study = prepare(root)
    keys = {f"{arm}/{o}" for arm in ARMS for o in ORDERS}
    require(
        pub["status"] == "VERIFIED"
        and pub["schema"] == SCHEMA
        and (pub["cases"], pub["total_cases"]) == (8, 16)
        and set(pub["groups"]) == keys
        and pub["reused_controls"] == study["reused_controls"]
        and pub["parent"] == study["parent"],
        "incomplete experimental publication",
    )
    old = run.read_json(verified(PARENT / "report-receipt.json", REPORT))
    saved = read_binary(PARENT / "comparison.bin", old["files"]["comparison.bin"])
    cover = coverage()
    require(saved["months"] == cover["months"], "control and candidate calendars differ")
    cases: Panel = {label: {} for label in LABELS}
    for case, binding in study["reused_controls"].items():
        family, tp, policy, order = case.split("/")
        row = saved["rows"][case]
        require(
            row["money"]["trade_hash"] == binding["trade_hash"]
            and row["money"]["pairs"] == binding["pairs"],
            "control trade or pair hash differs",
        )
        cases[f"{family}{tp}/{policy}"][order] = row
    for key in sorted(keys):
        family, policy, order = key.split("/")
        stage = root / "runs" / key
        rc = run.read_json(verified(stage / "verified.json", pub["groups"][key]))
        ex = rc["execution"]
        configs = study["configs"][family + "/" + policy]
        require(
            rc["identity"]
            == dict(study=pub["study_sha256"], scenario=key, first=0, end=len(configs))
            and rc["records"] == study["records"]
            and rc["cases"] == len(configs)
            and ex["binary_sha256"] == study["binary"]["sha256"]
            and ex["exit_code"] == 0
            and not ex["cancelled"]
            and not ex["resource_error"],
            "unbound group execution",
        )
        engine = Path(ex["result_dir"])
        ref = study["references"][family + "/" + order]
        expected = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
        actual = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
        expected.update(configurations=configs, output_dir=str(engine), resume=actual["resume"])
        interval = REVIEW_MINUTES[policy]
        if interval:
            expected["pending_sell_reprice_minutes_v1"] = interval
        require(
            type(actual["resume"]) is bool and actual == expected,
            "replay differs from its bound leader inputs",
        )
        sm = run.read_json(verified(engine / "summary.json", ex["summary_sha256"]))
        require(
            sm["execution_model"] == "limit_orders_v1"
            and sm["intraminute_order_v1"] == order.upper()
            and sm["reprice_sell_on_scope_tp_v1"] is True
            and sm["record_tp_sell_wait_v1"] is True
            and sm["record_tp_signals_v1"] is True
            and sm["audit"]["source_sha256_verified"]
            and sm.get("pending_sell_reprice_minutes_v1", 0) == interval,
            "incorrect execution evidence",
        )
        bindings = read_binary(stage / "results.bin", rc["results_sha256"])
        require(set(bindings) == {c["id"] for c in configs}, "unexpected compact index")
        frames = _verified_results(
            dict(sm, statistics_calendar_scope="venue_own_observed_span_v1"),
            configs,
            actual["sources"],
            full_history=False,
            expected_records=study["records"],
            binary_sha256=ex["binary_sha256"],
            statistics_required=True,
            result_dir=engine,
        )
        for cfg, frame in zip(configs, frames, strict=True):
            cid = cfg["id"]
            require(
                bindings[cid]
                == dict(
                    config_id=cid, trade_hash=frame["trade_hash"], pairs=frame["pair_fingerprint"]
                )
                and frame["id"] == cid,
                "native and compact hashes differ",
            )
            selection = cfg["portfolio_selection_v1"]
            require(
                frame["portfolio_selection"]["top_k"] == selection["top_k"]
                and bool(frame["portfolio_selection"].get("one_per_venue")) == (family == "D")
                and F(frame["exchange_tp_pct"]) == F(cfg["exchange_tp_pct"]),
                "candidate parameters differ in engine results",
            )
            label = f"{family}{int(F(cfg['exchange_tp_pct']))}"
            if selection["top_k"] == 12:
                label += "-top12"
            label += "/" + policy
            require(label in BASELINES and order not in cases[label], "unexpected or repeated case")
            row = analyze(frame, cover, family, policy, fresh=True)
            row["record"] = uid(root.name, key, cid)
            cases[label][order] = row
    require(all(set(paths) == set(ORDERS) for paths in cases.values()), "missing price order")
    return cases, cover


def ranking(cases: Panel) -> list[Row]:
    rows = []
    for label, paths in cases.items():
        rp = min(F(paths[o]["money"]["pct"]) for o in ORDERS)
        days = max(F(paths[o]["days"]) for o in ORDERS)
        share = max(F(paths[o]["largest_share"]) for o in ORDERS)
        active = min(paths[o]["coverage"] for o in ORDERS)
        require(all(paths[o]["possible"] == 150 for o in ORDERS), "venue coverage differs")
        rows.append(
            dict(
                label=label,
                rp=str(rp),
                days=str(days),
                largest_share=str(share),
                active=active,
                gap=str(max(F(), 10 - rp)),
                meets_goal=rp >= 10 and active == 150,
            )
        )
    return sorted(
        rows,
        key=lambda r: (
            not r["meets_goal"],
            -r["active"],
            F(r["days"]),
            F(r["largest_share"]),
            -F(r["rp"]),
        ),
    )


def reports(root: Path, cases: Panel, cover: Row) -> None:
    ranks = ranking(cases)
    best_rp = max(ranks, key=lambda r: F(r["rp"]))
    full = [r for r in ranks if r["active"] == 150]
    best_full = max(full, key=lambda r: F(r["rp"]))
    first = ranks[0]
    outcome = (
        f"Цель достигнута. С учётом удержания и концентрации лидирует {LABELS[first['label']]}."
        if first["meets_goal"]
        else "Цель 10% в обоих порядках при полном охвате остаётся открытой."
    )
    lines = [
        "# Двухлетнее сравнение правил выхода и отбора пар",
        "",
        "1 ноября 2024 — 31 октября 2026 UTC, непрерывный пустой старт. "
        "5 212 пар, семь бирж, 2 849 453 500 записей на траекторию. "
        "Восемь новых траекторий и восемь архивных контролей. "
        "Порядок чисел в строках — O→H→L→C / O→L→H→C.",
        "",
        "До этого опыта в [исходном каталоге](/opt/grid-runs/results-viewer-ssh/catalog/"
        "237e213a0e6df67931108e82d60cd65ffd14bf0a811ca52ea7f4691fd6dd408f/index.sqlite) "
        "сопоставлены 3 924 двухлетних варианта в обоих порядках. "
        "Ни один не достиг 10% в обоих порядках. "
        "Девять сравнений показали активность во всех 150 доступных бирже-месяцах. "
        "Общий топ-10 с TP 6% и минутным пересмотром лидировал по меньшему RP двух порядков. "
        "Вариант с местами для бирж, TP 4% и пересмотром на сигнале лидировал "
        "по этому RP и по скорости оборота среди вариантов с полным охватом.",
        "",
        "**" + outcome + "**",
        "",
        f"Лучший результат по меньшему RP двух порядков — {LABELS[best_rp['label']]}, "
        f"{fmt(best_rp['rp'])}% в месяц. Среди вариантов с полным охватом — "
        f"{LABELS[best_full['label']]}, {fmt(best_full['rp'])}%. "
        f"До цели при полном охвате {fmt(best_full['gap'])} п. п.",
        "",
        "Месячный RP равен чистому результату всех закрытий после обеих комиссий, "
        "делённому на 24 и на максимальный одновременный spent, в процентах. "
        "Время удержания взвешено по стоимости покупок. Открытый остаток учитывается до конца "
        "наблюдения. Доля биржи измерена по вложенной сумме, умноженной на время.",
        "",
        "| Вариант | Средний RP, % | До цели в худшем порядке, п. п. | Удержание, сут. | "
        "Активные из 150 | Самая большая доля биржи, % | Карточки |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    deltas = [
        "",
        "## Изменение к собственному контролю",
        "",
        "| Вариант | Контроль | Δ RP, п. п. | Δ удержания, сут. | Δ активных бирже-месяцев |",
        "|---|---|---:|---:|---:|",
    ]
    money = [
        "",
        "## Вложения и закрытия",
        "",
        "| Вариант | Порядок | RP за 24 месяца | RP / 24 | Пик spent | spent на конец | "
        "Открыто позиций | Из них со старой ценой | Биржевые / глобальные TP | "
        "Ожидание исполненных SELL после TP, мин | Ожидают SELL на конец |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    venues = [
        "# Сделки, удержание и остатки по биржам",
        "",
        "Активным считается месяц с исполненной покупкой или продажей. "
        "Доступность определяется исходными записями каждой биржи. "
        "Открытый остаток приведён по стоимости покупок в USDT.",
        "",
        "| Вариант | Порядок | Биржа | BUY | SELL | Активные / доступные месяцы | "
        "Удержание, сут. | Доля средств × время, % | Открыто позиций | Остаток spent |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    months = [
        "",
        "## Исполненные BUY / SELL за каждый месяц UTC",
        "",
        "Прочерк — в архиве нет цен биржи за этот месяц. 0/0 — цены были, сделок не было.",
        "",
        md_row("Вариант", "Порядок", "Месяц", *VENUES.values()),
        md_row(*(["---"] * 10)),
    ]
    joined = " / ".join
    for label, paths in cases.items():
        vs = [paths[o] for o in ORDERS]
        gap = next(r["gap"] for r in ranks if r["label"] == label)
        links = joined(
            f"[{o.upper()}](http://127.0.0.1:8888/module1/backtesting/?record={v['record']})"
            for o, v in zip(ORDERS, vs, strict=True)
        )
        lines.append(
            md_row(
                LABELS[label],
                joined(fmt(v["money"]["pct"]) for v in vs),
                fmt(gap),
                joined(fmt(v["days"]) for v in vs),
                joined(str(v["coverage"]) for v in vs),
                joined(f"{VENUES[v['largest']]} {fmt(v['largest_share'])}" for v in vs),
                links,
            )
        )
        if label in BASELINES:
            references = [BASELINES[label]]
            if label == "A6/15min":
                references.append("A6/signal")
            if label == "D4/15min":
                references.append("D4/minute")
            for ref in references:
                pairs = [(v, cases[ref][o]) for o, v in zip(ORDERS, vs, strict=True)]
                deltas.append(
                    md_row(
                        LABELS[label],
                        LABELS[ref],
                        joined(fmt(F(v["money"]["pct"]) - F(b["money"]["pct"])) for v, b in pairs),
                        joined(fmt(F(v["days"]) - F(b["days"])) for v, b in pairs),
                        joined(str(v["coverage"] - b["coverage"]) for v, b in pairs),
                    )
                )
        for o, v in zip(ORDERS, vs, strict=True):
            head = [LABELS[label], o.upper()]
            m, wait = v["money"], v["wait"]["total"]
            money.append(
                md_row(
                    *head,
                    fmt(m["rp"]),
                    fmt(m["mean_rp"]),
                    fmt(m["peak_spent"]),
                    fmt(v["spent"]),
                    v["open"],
                    v["stale"],
                    f"{v['venue_tp']} / {v['global_tp']}",
                    fmt(wait_metrics(wait)["filled_minutes"]),
                    wait["open_positions"],
                )
            )
            for venue, name in VENUES.items():
                s = v["venues"][venue]
                venues.append(
                    md_row(
                        *head,
                        name,
                        s["buys"],
                        s["sells"],
                        f"{s['active']} / {s['available']}",
                        fmt(s["days"]),
                        fmt(s["share"]),
                        s["open"],
                        fmt(s["spent"]),
                    )
                )
            for i, month in enumerate(cover["months"]):
                cells = [v["venues"][venue]["months"][i] for venue in VENUES]
                months.append(
                    md_row(*head, month, *(f"{b}/{s}" if n else "—" for n, b, s, _ in cells))
                )
    lines += (
        deltas
        + money
        + ["", "[Помесячные сделки и остатки по всем биржам](EXCHANGE_TRADES.md)", ""]
    )
    atomic_text(root / "RESULTS.md", "\n".join(lines))
    atomic_text(root / "EXCHANGE_TRADES.md", "\n".join(venues + months + [""]))
    save_binary(root / "comparison.bin", dict(rows=cases, ranking=ranks, months=cover["months"]))
    freeze(
        root / "report-receipt.json",
        dict(
            status="VERIFIED",
            trajectories=16,
            fresh=8,
            reused=8,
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
        results = {
            r["uid"]: r for r in db.execute("select * from cases where study=?", (root.name,))
        }
        require(len(results) == 8, "incomplete gallery publication")
        for label in BASELINES:
            for o in ORDERS:
                case = cases[label][o]
                record = results[case["record"]]
                card = gallery.blob(db, record["card"])
                stats = card["scopes"]["total"]["stats"]
                require(
                    record["tp"] is not None
                    and record["price_order"] == o
                    and record["pairs"] == 5212
                    and card["trade_hash"] == case["money"]["trade_hash"]
                    and F(stats["monthly_rp_pct"]) == F(case["money"]["pct"])
                    and F(stats["rp"]) == F(case["money"]["rp"])
                    and F(stats["spent_max"]) == F(case["money"]["peak_spent"])
                    and set(card["scopes"]) == {"total", *VENUES},
                    "gallery differs from the audited result",
                )
                for venue, amounts in case["venues"].items():
                    stored = card["scopes"][venue]["stats"]
                    require(
                        (stored["buy_count"], stored["sell_count"])
                        == (amounts["buys"], amounts["sells"])
                        and F(stored["rp"]) == F(amounts["rp"])
                        and F(stored["spent"]) == F(amounts["spent"]),
                        f"gallery trade counts or balances differ for {venue}",
                    )
    path = root / "streamlit-publication.json"
    # An already published study may also appear in a later, larger gallery edition.
    token = run.read_json(path)["edition"] if path.exists() else edition.name
    require(
        len(token) == 64 and all(c in "0123456789abcdef" for c in token), "invalid gallery edition"
    )
    verified(DEFAULT.parent / token / "manifest.json", token)
    freeze(
        path,
        dict(
            status="VERIFIED",
            edition=token,
            new_cases=8,
            publication_sha256=run.sha256(root / "publication.json"),
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--publish-gallery", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    cases, availability = audit(root)
    reports(root, cases, availability)
    if args.publish_gallery:
        publish_gallery(root, cases)
