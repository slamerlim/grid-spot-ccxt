"""R14. Matched daily extreme dates, exact follow-ups and evidenced contributions."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_global_tp_release import read_binary, save_binary
from scripts.stability_archive import DAILY, SCOPES, day
from scripts.stability_drivers import FIELDS
from scripts.stability_leader_report import _line, _num, _observed
from scripts.stability_report import _extrema
from scripts.top_cadence_report import atomic_text

Row = dict[str, Any]
Identity = tuple[int, str, str]


def _key(row: Row) -> Identity:
    return row["months"], row["order"], row["trade_hash"]


def _follow_up(extreme: Row, closes: dict[int, str]) -> list[list[Any]]:
    """Inclusive zero-based UTC day runs. A missing calendar date is censored."""
    dates = {d for k in FIELDS for lo, hi in extreme[k][1] for d in range(lo, hi + 1)}
    require(dates <= closes.keys(), "extreme outside market coverage")
    result: list[list[Any]] = []
    for i in sorted(dates):
        pair = [str(F(closes[i + n]) - F(closes[i])) if i + n in closes else None for n in (1, 7)]
        if result and i == result[-1][1] + 1 and result[-1][2:] == pair:
            result[-1][1] = i
        else:
            result.append([i, i, *pair])
    return result


def _scopes(row: Row, masks: dict[str, set[int]], saved: Row) -> Row:
    """Recheck all tied hits against the actual daily series, using the same UTC origin."""
    data = _extrema(row, masks)
    for name, scope in data.items():
        origin = scope["first_ms"]
        bars = [
            ((t - origin) // DAY, b)
            for t, b in row["daily"][name]
            if name == "total" or t in masks[name]
        ]
        for index, metric in enumerate(METRICS):
            series = scope["extremes"][metric]
            require(
                all(series[k] == saved[name][metric][k] for k in FIELDS),
                f"unmatched daily extremes in {name}/{metric}",
            )
            series["after"] = _follow_up(series, {i: b[index][3] for i, b in bars})
    return data


def _legacy(folder: Path, stamp: str, wanted: dict[str, Row]) -> Iterator[tuple[str, Row]]:
    """Fetch only selected UID frames from the original read-only spot catalogue."""
    meta = run.read_json(verified(folder / "manifest.json", stamp))
    groups: dict[str, list[str]] = defaultdict(list)
    for fname in ("details.bin", "details.sqlite"):
        verified(folder / fname, meta["files"][fname])
    with closing(DetailCatalog(folder)) as cat:
        for case in cat.rows("case"):
            uid = case["uid"]
            if uid in wanted:
                require(
                    case["pack"] in meta["identity"]["daily"]
                    and wanted[uid]["trade_hash"] == case["trade_hash"],
                    "different daily binding",
                )
                groups[case["pack"]].append(uid)
    for token, uids in sorted(groups.items()):
        pack = DAILY / token
        info = run.read_json(verified(pack / "manifest.json", token))
        for fname in ("details.bin", "details.sqlite"):
            verified(pack / fname, info["files"][fname])
        with closing(DetailCatalog(pack)) as cat:
            require(cat.metadata("complete"), "unfinished daily pack")
            bindings = {b["uid"]: b for b in cat.rows("binding")}
            for uid in uids:
                binding = bindings[uid]
                r = wanted[uid]
                require(
                    binding["trade_hash"] == r["trade_hash"]
                    and F(binding["scopes"]["total"]["rp"]) == F(r["rp"]),
                    "unmatched historical daily results",
                )
                yield (
                    uid,
                    dict(
                        months=r["months"],
                        capital={v: binding["scopes"][v]["capital"] for v in SCOPES},
                        daily={
                            v: [
                                d
                                for block in cat.rows("days", uid + "/" + v)
                                for d in block["data"]
                            ]
                            for v in SCOPES
                        },
                    ),
                )


def _attribution(driver: Row | None) -> Row:
    """Retain journal-backed detail only, including whether a mark actually set the high."""
    if not driver:
        return {}
    fields = ("equity", "rp", "spent", "widest", "peak", "sales", "venue_changes")
    return {
        e["date"]: {k: e[k] for k in fields if e.get(k)}
        for e in driver["events"]
        if any(e.get(k) for k in fields)
    }


def _event(row: Row, metric: str, kind: str) -> list[str]:
    """First date in the readable table. The binary keeps all occurrences."""
    total = row["scopes"]["total"]
    series = total["extremes"][metric]
    value, ties = series[kind]
    i = ties[0][0]
    date = day(total["first_ms"] + i * DAY)
    after = next(x[2:] for x in series["after"] if x[0] <= i <= x[1])
    effect = " / ".join(_num(x) if x is not None else "—" for x in after)
    hit = row["drivers"].get(date, {})
    evidence = hit.get("widest" if kind == "widest" else metric)
    cause = "—"
    if evidence and kind == "widest":
        if evidence.get("high_confirmed"):
            cause = evidence["pair"] + " · оценка перед SELL"
    elif evidence:
        cause = f"{evidence['pair']} ({_num(evidence['contribution'])})"
    return [date, _num(value), effect, cause]


def _render(rows: Row) -> str:
    text = [
        "# Дневные экстремумы одиночных стратегий",
        "",
        f"Проверено {len(rows)} траекторий. Для портфеля и каждой из семи бирж "
        "сохранены все даты одинаковых минимумов, максимумов, максимальных размахов, "
        "лучших и худших изменений закрытия дня по девяти метрикам. Все даты UTC.",
        "",
        "Закрытия сравниваются с предыдущим наблюдением. +1 и +7 показывают изменение "
        "той же метрики от закрытия дня события до закрытия через 1 и 7 календарных суток. "
        "Прочерк означает отсутствие наблюдения или подтверждённой причины. Для совпадений "
        "в таблице показана первая дата. Суммы в USDT.",
        "",
        "RP учитывает обе комиссии по закрытым позициям. Изменение Equity также включает "
        "переоценку остатков. Показан крупнейший подтверждённый вклад пары в дневное "
        "изменение. Одна пара может объяснять только часть движения. Пик до исполнения "
        "лимитного ордера зависит от оценки открытой позиции. Максимальная просадка "
        "движка учитывает состояние после сделок в каждой ценовой точке.",
        "",
        "В extremes.bin ключ scopes содержит дневные показатели. В extremes — low, high, "
        "widest, worst, best, локальные развороты и резкие изменения. Серии after хранят "
        "первый и последний день включительно от first_ms, затем изменения +1 и +7. "
        "Ключ drivers содержит подтверждённые вклады и разбивку закрытий по сигналам.",
    ]
    for metric, kind, title in (
        ("rp", "worst", "Худший день RP"),
        ("equity", "worst", "Худший день Equity"),
        ("equity", "widest", "Максимальный дневной размах Equity"),
    ):
        text.extend(
            [
                "",
                "## " + title,
                "",
                "| Вариант | Мес. | Порядок | Дата | Значение | +1 / +7 | Свидетельство |",
                "|---|---:|---|---|---:|---:|---|",
            ]
        )
        for r in rows.values():
            text.append(
                _line(r["label"], r["months"], r["order"].upper(), *_event(r, metric, kind))
            )
    return "\n".join(text) + "\n"


def _record(
    meta: Row,
    row: Row,
    saved: Row,
    label: str,
    driver: Row | None,
    masks: dict[str, set[int]],
) -> Row:
    if driver:
        require(
            _key(driver) == _key(meta) and all(F(driver[k]) == F(meta[k]) for k in ("rp", "peak")),
            "unmatched driver results",
        )
    scopes = _scopes(row, masks, saved)
    require(
        F(scopes["total"]["extremes"]["spent"]["high"][0]) == F(meta["peak"])
        and F(row["daily"]["total"][-1][1][1][3]) == F(meta["rp"]),
        "different portfolio peak or RP",
    )
    return dict(
        label=label,
        id=meta.get("id", meta.get("label")),
        trade_hash=meta["trade_hash"],
        months=meta["months"],
        order=meta["order"],
        scopes=scopes,
        drivers=_attribution(driver),
    )


def _save(out: Path, rows: Row) -> None:
    ordered = {k: rows[k] for k in sorted(rows)}
    save_binary(out / "extremes.bin", dict(schema="grid-family-extremes-v1", rows=ordered))
    atomic_text(out / "EXTREMES.md", _render(ordered))


def analyze_extremes(root: Path, out: Path) -> None:
    """Read originals and receipts. Write exclusively to the uncommitted R14 analysis."""
    base = root.parent
    study = run.read_json(root / "study.json")
    old = base / "stability-r12/verified"
    proof = run.read_json(verified(old / "verified.json", study["r12"]))
    archive = read_binary(old / "archive.bin", proof["files"]["archive.bin"])
    inputs = read_binary(base / "r9-evidence/evidence.bin", archive["r9"])["inputs"]
    for n in (10, 11, 12, 13):
        k = f"r{n}"
        inputs[f"stability-{k}"] = (archive if n < 12 else study)[k]
    sources: dict[str, tuple[Path, Row]] = {}
    for name, digest in inputs.items():
        if name != "archive":
            path = base / name / "verified"
            sources[name] = path, run.read_json(verified(path / "verified.json", digest))["files"]
    sources["stability-r14"] = out, {p.name: run.sha256(p) for p in out.glob("*.bin")}

    masks = _observed()
    rows: Row = {}
    drivers: dict[Identity, Row] = {}
    for folder, files in sources.values():
        if "drivers.bin" in files:
            for d in read_binary(folder / "drivers.bin", files["drivers.bin"])["rows"]:
                drivers[_key(d)] = d

    def add(uid: str, meta: Row, row: Row, saved: Row, label: str) -> None:
        require(uid not in rows, "duplicate daily evidence")
        rows[uid] = _record(meta, row, saved, label, drivers.get(_key(meta)), masks)

    winners = archive["leader_days"]
    wanted = {_key(archive["rows"][u]): u for u in winners}
    labels = {u: r["ref"] for r in archive["leaders"] for u in r["ids"]}
    legacy = {u: archive["rows"][u] for u in winners if archive["rows"][u]["source"] == "archive"}
    for uid, data in _legacy(base / "archive", inputs["archive"], legacy):
        add(uid, legacy[uid], data, winners[uid]["extremes"], labels[uid])

    for name, (folder, files) in sources.items():
        current = name in ("stability-r12", "stability-r13", "stability-r14")
        if not current and not any(archive["rows"][u]["source"] == name for u in winners):
            continue
        checks = {}
        if current:
            checks = {
                (x["summary"]["id"], x["summary"]["months"], x["summary"]["order"]): x
                for x in read_binary(folder / "checks.bin", files["checks.bin"])
            }
        for file, digest in sorted(files.items()):
            if not file.startswith(("12-", "24-")) or not file.endswith(".bin"):
                continue
            for r in read_binary(folder / file, digest):
                if r["weights"] != [1]:
                    continue
                if current:
                    c = checks.pop((r["id"], r["months"], r["order"]))
                    require(_key(c["summary"]) == _key(r), "different audited trajectory")
                    scopes = {v: c["scopes"][v]["extremes"] for v in SCOPES}
                    uid = f"{name}/{r['family']}/{r['months']}/{r['order']}"
                    add(uid, r, r, scopes, r["family"])
                elif _key(r) in wanted:
                    uid = wanted[_key(r)]
                    if archive["rows"][uid]["source"] == name and uid not in rows:
                        add(uid, archive["rows"][uid], r, winners[uid]["extremes"], labels[uid])
        require(not checks, "unmatched audit records")
    require(
        winners.keys() <= rows.keys() and sum(u.startswith("stability-r14/") for u in rows) == 48,
        "missing family or historical leader",
    )
    _save(out, rows)


def analyze_search_extremes(root: Path, out: Path) -> None:
    """Check one new batch against its own journals without rereading older studies."""
    study = run.read_json(root / "study.json")
    ids = {c["id"] for c in study["configurations"]}
    require(10 <= len(ids) == len(study["configurations"]) <= 20, "invalid search roster")
    expected = {(cid, n, o) for cid in ids for n in (12, 24) for o in ("ohlc", "olhc")}
    receipt = run.read_json(out / "drivers-receipt.json")
    evidence = read_binary(out / "drivers.bin", receipt["files"]["drivers.bin"])["rows"]
    details = read_binary(out / "checks.bin", run.sha256(out / "checks.bin"))

    def scenario(x: Row) -> tuple[str, int, str]:
        return x["id"], x["months"], x["order"]

    checks = {scenario(d["summary"]): d for d in details}
    drivers = {scenario(d): d for d in evidence}
    require(
        checks.keys() == drivers.keys() == expected
        and len(details) == len(evidence) == len(expected),
        "missing or duplicate search evidence",
    )
    rows: Row = {}
    masks = _observed()
    for packet in study["packets"]:
        require(Path(packet).name == packet, "unexpected packet name")
        path = out / (packet + ".bin")
        for r in read_binary(path, run.sha256(path)):
            k = scenario(r)
            require(k in checks and r["weights"] == [1], "unexpected search trajectory")
            check, driver = checks.pop(k), drivers.pop(k)
            uid = f"{root.name}/{r['family']}/{r['months']}/{r['order']}"
            require(
                uid not in rows
                and _key(check["summary"]) == _key(r)
                and check["summary"]["number"] == driver["arm"] == r["number"],
                "different search trajectory",
            )
            saved = {v: check["scopes"][v]["extremes"] for v in SCOPES}
            rows[uid] = _record(r, r, saved, r["family"], driver, masks)
    require(not checks and not drivers, "incomplete search packets")
    _save(out, rows)
