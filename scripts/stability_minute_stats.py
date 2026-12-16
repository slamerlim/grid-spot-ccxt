"""R11 and R12. Matched minute-SELL evidence and single-strategy diagnostics."""

from __future__ import annotations

import math
from collections import defaultdict
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_leader_archive as archive
from scripts import stability_leader_stats as stats
from scripts import stability_validation as sv
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.stability_archive import DATES, day
from scripts.stability_independent import ARMS as INDEPENDENT
from scripts.stability_minute import ARMS, R10_SHA
from scripts.top_cadence_report import atomic_text
from scripts.venue_seats_report import VENUES

Row = dict[str, Any]
ROSTER = {a.family: (a.number, a.config()["id"]) for a in ARMS}
NEXT_ROSTER = {a.family: (a.number, a.config()["id"]) for a in INDEPENDENT}
DESIGN = {a.family: dict(stats._settings(a.base), release=int(a.release)) for a in ARMS}


def _merge(old: Row, rows: list[Row], receipt: str | None = None) -> Row:
    arms = INDEPENDENT if receipt else ARMS
    source = "stability-r12" if receipt else "stability-r11"
    roster = [(a.number, a.family, a.config()["id"]) for a in arms]
    data = archive._append(old, rows, source, roster)
    data.update(study="R12" if receipt else "R11", r10=R10_SHA)
    if receipt:
        data["r11"] = receipt
    archive._groups(data)
    controls = []

    def contrast(before: str, after: str) -> None:
        a, b = (data["labels"][name] for name in (before, after))
        label = " → ".join(name.split("/")[1] for name in (before, after))
        for start, n in ((0, 12), (2, 24)):
            controls.append(
                dict(label=label, months=n, before=a[start : start + 2], after=b[start : start + 2])
            )

    for arm in arms:
        if receipt:
            contrast(f"stability-r11/{arm.parent}", f"stability-r12/{arm.family}")
            continue
        # The three new grid probes share M07's SELL policy and change exactly one input.
        parent = "stability-r11/M07" if arm.number in (8, 9, 10) else f"stability-r10/{arm.parent}"
        contrast(parent, f"stability-r11/{arm.family}")
        if not arm.release:
            (released,) = (a for a in ARMS if a.release and a.base == arm.base)
            contrast(f"stability-r11/{arm.family}", f"stability-r11/{released.family}")
    data["controls"] = controls
    return data


def _history(base: Path, old: Row, inputs: Row) -> sv.Paths:
    """Load only monthly inputs for the deduplicated R2–R10 24-month comparisons."""
    stamps = dict(inputs, **{"stability-r10": R10_SHA})
    wanted: dict[tuple[str, str], list[tuple[str, Row]]] = {}
    panel: sv.Paths = {}
    for name, ids in old["panel"].items():
        # R11 is matched from its own full rows, including the held-pair controls.
        if old["rows"][ids[0]]["legacy"] or name.startswith("stability-r11/"):
            continue
        panel[name] = {}
        for uid in ids[2:]:
            r = old["rows"][uid]
            wanted.setdefault((r["order"], r["trade_hash"]), []).append((name, r))
    calendar: list[int] | None = None
    for study in sorted({name.split("/")[0] for name in panel}):
        folder = base / study / "verified"
        stamp = run.read_json(verified(folder / "verified.json", stamps[study]))
        for file, digest in stamp["files"].items():
            if not file.startswith("24-") or not file.endswith(".bin"):
                continue
            for row in read_binary(folder / file, digest):
                key = row["order"], row["trade_hash"]
                if row["weights"] != [1] or key not in wanted:
                    continue
                if calendar is None:
                    calendar = row["monthly_available"]
                for name, claimed in wanted.pop(key):
                    require(
                        row["months"] == claimed["months"] == 24
                        and len(row["monthly_rp"])
                        == len(row["monthly_peak"])
                        == len(calendar)
                        == 24
                        and sum(map(F, row["monthly_rp"])) == F(claimed["rp"])
                        and max(map(F, row["monthly_peak"])) == F(claimed["peak"])
                        and row["monthly_available"] == calendar
                        and len(row["monthly_active"]) == 24
                        and sum(row["monthly_active"]) == claimed["active"]
                        and sum(calendar) == claimed["possible"],
                        "historical monthly series inconsistent with R10 archive",
                    )
                    panel[name][24, row["order"]] = {
                        k: row[k]
                        for k in (
                            "months",
                            "monthly_rp",
                            "monthly_peak",
                            "monthly_active",
                            "monthly_available",
                            "rp",
                            "peak",
                        )
                    }
    require(not wanted and len(panel) == 70, "incomplete R2–R10 monthly evidence")
    return panel


def _leaders(data: Row, cases: Row, previous: list[Row] | None = None) -> list[Row]:
    """Rank each study before deduplication. A repeated control can win another study."""
    pairs = set(map(tuple, data["pairs"]))
    aliases, by = data["aliases"], data["rows"]
    groups: dict[tuple[bool, bool, int, str, str], list[Row]] = defaultdict(list)

    def add(study: str, label: str, ids: tuple[str, ...]) -> None:
        r = by[ids[0]]
        single = len(ids) == 1
        require(single or ids in pairs, "unconfirmed leader pairing")
        order = r["order"] if single else ""
        key = single, r["legacy"], r["months"], study, order
        groups[key].append(dict(study=study, order=order, **archive._summary(by, ids, label)))

    for uid, c in cases.items():
        h = aliases[uid]
        require(by[h]["trade_hash"] == c["trade_hash"], "unbound archived leader")
        ids: tuple[str, ...] = (h,)
        if c["other"] in cases:
            if c["price_order"] == "olhc":
                continue
            other = cases[c["other"]]
            require(
                other["other"] == uid
                and other["study"] == c["study"]
                and other["cid"] == c["cid"]
                and other["price_order"] == "olhc",
                "incompatible archived orders",
            )
            ids = (h, aliases[c["other"]])
        add(c["study"], c["cid"] + " · " + c["scenario"].rsplit("/", 1)[0], ids)
    for key, path in data["labels"].items():
        study, label = key.split("/", 1)
        if previous is not None and study != "stability-r12":
            continue
        if study == "stability-r10":
            label += " · " + stats.ARMS_BY_NAME[label].config()["id"]
        if study == "stability-r11":
            label += " · " + ROSTER[label][1]
        if study == "stability-r12":
            label += " · " + NEXT_ROSTER[label][1]
        for i in (0, 2):
            add(study, label, tuple(path[i : i + 2]))
    result = list(previous or [])
    for key in sorted(groups):
        top = max(F(x["floor"]) for x in groups[key])
        for x in groups[key]:
            if F(x["floor"]) == top:
                result.append(dict(x, ref=f"L{len(result) + 1:02d}"))
    return result


def _leader_evidence(base: Path, out: Path, data: Row, evidence: Row, stamp: Row) -> None:
    folder = base / "archive"
    original = run.read_json(verified(folder / "manifest.json", evidence["inputs"]["archive"]))
    for file in ("details.bin", "details.sqlite"):
        verified(folder / file, original["files"][file])
    with closing(DetailCatalog(folder)) as catalog:
        cases = {r["uid"]: r for r in catalog.rows("case")}
    require(len(cases) == original["cases"], "missing historical case")
    data["leaders"] = _leaders(data, cases)
    coverage: Row = {}
    for r in evidence["rows"].values():
        possible = {v: r["venue"][v]["possible"] for v in VENUES}
        require(
            coverage.setdefault(str(r["months"]), possible) == possible
            and sum(possible.values()) == r["possible"],
            "inconsistent exchange coverage",
        )
    data["venue_months"] = coverage
    prior = base / "stability-r10/verified/checks.bin"
    _leader_days(data, out, evidence["rows"], (prior, stamp["files"]["checks.bin"]))


def _leader_days(data: Row, out: Path, records: Row, prior: tuple[Path, str] | None = None) -> None:
    wanted = {uid for x in data["leaders"] for uid in x["ids"]}
    by = data["rows"]
    identity = {(by[u]["months"], by[u]["order"], by[u]["trade_hash"]): u for u in wanted}
    daily = dict(data.get("leader_days", {}))

    def record(uid: str, scopes: Row, impacts: Row) -> None:
        # Preserve every tied day for levels, ranges and the largest close-to-close moves.
        require(F(scopes["total"]["spent"]["high"][0]) == F(by[uid]["peak"]), "changed peak")
        daily[uid] = dict(
            events=impacts,
            extremes={
                v: {
                    m: {e: series[m][e] for e in ("low", "high", "worst", "best", "widest")}
                    for m in METRICS
                }
                for v, series in scopes.items()
            },
        )

    for uid in sorted(wanted & records.keys()):
        row = records[uid]
        observations = row["observations"]
        scopes = {v: row["venue"][v]["extremes"] for v in VENUES}
        scopes["total"] = row["extremes"]
        record(uid, scopes, observations)
    current = out / "checks.bin"
    sources = [prior] if prior else []
    sources.append((current, run.sha256(current)))
    for source, digest in sources:
        for item in read_binary(source, digest):
            r = item["summary"]
            key = r["months"], r["order"], r["trade_hash"]
            if key not in identity or identity[key] in daily:
                continue
            series = {v: item["scopes"][v]["extremes"] for v in ("total", *VENUES)}
            impacts = {}
            for x in item["scopes"]["total"]["events"]:
                i = str((x["first_ms"] - DATES[r["months"]]) // DAY)
                impacts[i] = dict(
                    change=[str(F(x["delta_rp"]) + F(x["delta_open"])), x["delta_rp"]],
                    after7=[x["equity_after"][1]],
                    activity=x["activity"],
                )
            record(identity[key], series, impacts)
    require(daily.keys() == wanted, "missing leader extrema")
    data["leader_days"] = daily


def _leader_report(d: Row) -> str:
    lines = [
        "\n## Первые места каждого исследования",
        "",
        "Сравнение по меньшему RP двух порядков внутри каждого исследования и срока. "
        "Сохранили все равные первые места и повторы контролей в разных исследованиях. "
        "В общем рейтинге одинаковые траектории учитываются один раз.",
        "",
    ]
    rows: list[tuple[str, Row, Row]] = []
    for legacy, single, title in (
        (False, False, "После исправления BUY"),
        (True, False, "Прежние правила BUY"),
        (True, True, "Отдельные порядки без второго сценария"),
    ):
        lines.extend(
            [
                "### " + title,
                "",
                "| № | Мес. | Исследование | Вариант | RP, % | Охват |",
                "|---|---:|---|---|---:|---:|",
            ]
        )
        for x in d["leaders"]:
            if (x["legacy"], bool(x["order"])) != (legacy, single):
                continue
            group = [d["rows"][uid] for uid in x["ids"]]
            ref = x["ref"]
            name = x["name"].replace("|", "\\|")
            value = archive._f(x["floor"]) + (" " + x["order"].upper() if single else "")
            active = min(t["active"] for t in group)
            lines.append(
                f"| {ref} | {x['months']} | {x['study']} | {name} | {value} | "
                f"{active}/{group[0]['possible']} |"
            )
            rows.extend(
                (ref + " " + r["order"].upper(), r, d["leader_days"][uid])
                for r, uid in zip(group, x["ids"], strict=True)
            )
        lines.append("")
    return "\n".join(lines + _leader_tables(d, rows)) + "\n"


def _leader_tables(d: Row, rows: list[tuple[str, Row, Row]]) -> list[str]:
    lines: list[str] = []
    lines.extend(
        [
            "### Сделки лидеров по биржам",
            "",
            "В каждой ячейке указаны BUY / SELL и число активных месяцев из доступных в скобках. "
            "Учитываются только исполнения на днях с данными.",
            "",
            "| № | Мес. | " + " | ".join(VENUES.values()) + " |",
            "|---|---:|" + "---:|" * 7,
        ]
    )
    for ref, r, _ in rows:
        possible = d["venue_months"][str(r["months"])]
        amounts = " | ".join(
            f"{x['buy']} / {x['sell']} ({x['active']}/{possible[v]})"
            for v, x in ((v, r["venues"][v]) for v in VENUES)
        )
        lines.append(f"| {ref} | {r['months']} | {amounts} |")
    lines.extend(
        [
            "",
            "### Дневные экстремумы портфеля",
            "",
            "Изменения в процентах от одновременного пика spent. На первом дне "
            "худшего изменения Equity показываем вклад закрытий и изменение стоимости "
            "открытых позиций, далее изменение Equity за следующие семь дней. "
            "Прочерк означает отсутствие данных. В archive.bin сохранены все даты "
            "экстремумов девяти показателей портфеля и отдельных бирж.",
            "",
            "| № | RP мин. | RP макс. | Пик spent | Падение Equity | Δ RP | "
            "Δ открытых | Δ за 7 дн. | Макс. размах |",
            "|---|---:|---:|---|---:|---:|---:|---:|---:|",
        ]
    )
    for ref, r, detail in rows:
        t = detail["extremes"]["total"]
        scale = 100 / F(r["peak"])
        base = DATES[r["months"]]

        def dated(x: list[Any], scale: F = scale, start: int = base) -> str:
            return archive._f(scale * F(x[0])) + " · " + day(start + x[1][0][0] * DAY)

        edge = t["equity"]["worst"]
        event = detail["events"].get(str(edge[1][0][0]))
        effect = ["—"] * 3
        if event:
            eq, rp = map(F, event["change"][:2])
            require(eq == F(edge[0]), "wrong worst equity day")
            effect[:2] = [archive._f(rp * scale), archive._f((eq - rp) * scale)]
            if event["after7"] and event["after7"][0] is not None:
                effect[2] = archive._f(scale * F(event["after7"][0]))
        metric = max(METRICS, key=lambda m: F(t[m]["widest"][0]))
        peak = day(base + t["spent"]["high"][1][0][0] * DAY)
        lines.append(
            "| "
            + " | ".join(
                [
                    ref,
                    dated(t["rp"]["worst"]),
                    dated(t["rp"]["best"]),
                    peak,
                    dated(edge),
                    *effect,
                    metric + " " + dated(t[metric]["widest"]),
                ]
            )
            + " |"
        )
    return lines


def _model(paths: sv.Paths, history: sv.Paths, controls: sv.Paths | None = None) -> Row:
    panel = {**(controls or {}), **paths}
    ranking = sv._rank(panel, include_wait=True)
    for r in ranking:
        for n, name in ((12, "annual"), (24, "continuous")):
            r[name] = str(min(sv._rate(panel[r["id"]][n, o]) for o in ORDERS))
    combined = {**history, **panel}
    require(
        len(combined) == len(history) + len(paths) + len(controls or {})
        and len({tuple(c[24, o]["monthly_available"]) for c in combined.values() for o in ORDERS})
        == 1
        and len({tuple(c[12, o]["monthly_available"]) for c in panel.values() for o in ORDERS})
        == 1,
        "incompatible historical panel",
    )
    if controls:
        roster = {**ROSTER, **NEXT_ROSTER}
        design = {k: dict(cfg, independent=0) for k, cfg in DESIGN.items()}
        design.update({a.family: dict(DESIGN[a.parent], independent=1) for a in INDEPENDENT})
        groups = {"Все": paths, "R11": controls, "R11 и R12": panel, "R2–R12": combined}
    else:
        roster, design = ROSTER, DESIGN
        groups = {
            "Все": paths,
            "Возврат BUY": {a.family: paths[a.family] for a in ARMS if a.release},
            "Пауза BUY": {a.family: paths[a.family] for a in ARMS if not a.release},
            "R2–R11": combined,
        }
    return dict(
        study="R12" if controls else "R11",
        ids={k: v[1] for k, v in roster.items()},
        settings=design,
        ranking=ranking,
        contrasts=stats._contrasts(panel, design),
        cohorts=stats._cohorts(groups),
        experiment=stats._proposals(panel, ranking, design, []),
    )


def analyze(rows: list[Row], root: Path, out: Path) -> None:
    paths = stats._match(rows, ROSTER)
    require(
        all(
            r["wait_days"] is None or math.isfinite(r["wait_days"]) and r["wait_days"] >= 0
            for r in rows
        ),
        "invalid R11 SELL waiting time",
    )
    folder = root.parent / "stability-r10/verified"
    stamp = run.read_json(verified(folder / "verified.json", R10_SHA))
    old = read_binary(folder / "archive.bin", stamp["files"]["archive.bin"])
    data = _merge(old, rows)
    historical = read_binary(root.parent / "r9-evidence/evidence.bin", archive.R9_SHA)
    _leader_evidence(root.parent, out, data, historical, stamp)
    history = _history(root.parent, old, historical["inputs"])
    _write(out, data, _model(paths, history))


def _write(out: Path, data: Row, model: Row) -> None:
    out.mkdir(parents=True, exist_ok=True)
    save_binary(out / "archive.bin", data)
    save_binary(out / "model.bin", model)
    atomic_text(out / "ARCHIVE.md", archive._report(data) + _leader_report(data))
    atomic_text(out / "MODEL.md", stats._report(model))


def _prior(folder: Path, stamp: Row, old: Row) -> sv.Paths:
    """Use verified packet series for monthly inputs and reconciled waits for exposure."""
    from scripts.stability_minute_report import _wait_days

    files, study = stamp["files"], old["study"]
    require(study in ("R11", "R12"), "unexpected minute control")
    cases = read_binary(folder / "ranking.bin", files["ranking.bin"])["cases"]
    lookup = {(c["id"], c["months"], c["order"]): c for c in cases}
    inputs = []
    for name in stamp["receipts"]:
        filename = name + ".bin"
        for row in read_binary(folder / filename, files[filename]):
            row.pop("daily")
            case = lookup.pop((row["id"], row["months"], row["order"]))
            label = f"stability-{study.lower()}/{row['family']}/{row['months']}/{row['order']}"
            control = old["rows"][old["aliases"][label]]
            require(
                case["trade_hash"] == row["trade_hash"] == control["trade_hash"]
                and all(F(row[x]) == F(control[x]) for x in ("rp", "peak")),
                f"unmatched {study} control",
            )
            wait = _wait_days(case["wait"])
            row["wait_days"] = float(F(wait)) if wait is not None else None
            inputs.append(row)
    require(
        not lookup and len(cases) == len(inputs) == stamp["trajectories"], f"incomplete {study}"
    )
    return stats._match(inputs, ROSTER if study == "R11" else NEXT_ROSTER, study=study)


def analyze_independent(rows: list[Row], root: Path, out: Path, parent: str) -> None:
    paths = stats._match(rows, NEXT_ROSTER, study="R12")
    require(
        all(
            r["wait_days"] is None or math.isfinite(r["wait_days"]) and r["wait_days"] >= 0
            for r in rows
        ),
        "invalid R12 SELL waiting time",
    )
    folder = root.parent / "stability-r11/verified"
    stamp = run.read_json(verified(folder / "verified.json", parent))
    old = read_binary(folder / "archive.bin", stamp["files"]["archive.bin"])
    require(old["study"] == "R11" and old["r10"] == R10_SHA, "incompatible minute control")
    controls = _prior(folder, stamp, old)
    data = _merge(old, rows, parent)
    data["leaders"] = _leaders(data, {}, old["leaders"])
    data["leader_days"] = old["leader_days"]
    data["venue_months"] = old["venue_months"]
    _leader_days(data, out, {})
    inputs = read_binary(root.parent / "r9-evidence/evidence.bin", archive.R9_SHA)["inputs"]
    history = _history(root.parent, old, inputs)
    model = _model(paths, history, controls)
    model["r11"] = parent
    _write(out, data, model)
