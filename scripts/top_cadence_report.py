"""Reconcile the binary engine output and compare matched top-size / review experiments."""

from __future__ import annotations

import argparse
import json
import math
import struct
from collections import Counter
from datetime import UTC, datetime
from fractions import Fraction as F
from itertools import pairwise
from pathlib import Path
from statistics import stdev
from typing import Any

from scripts import research_sweep as run
from scripts.global_tp_release_report import fmt, verify_frames
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _digest, _window_records
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS, WINDOWS, read_binary, save_binary
from scripts.run_top_cadence import BASES, PARENT, SCHEDULES, TOPS, WEIGHTS, groups

Row = dict[str, Any]


def slice_rp(months: list[list[Any]]) -> Row:
    require(bool(months), "missing monthly evidence")
    net = sum((F(m[1]) for m in months), F())
    peak = max(F(m[2]) for m in months)
    return dict(
        months=len(months),
        rp=str(net),
        peak_spent=str(peak),
        pct=str(100 * net / len(months) / peak) if peak else None,
        positive_months=sum(F(m[1]) > 0 for m in months),
    )


def audit_group(
    stage: Path,
    receipt: Row,
    study: Row,
    configs: list[Row],
    features: Row,
    bar: int,
    review: int,
    window: str,
    order: str,
) -> Row:
    ex = receipt["execution"]
    plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
    work = Path(ex["result_dir"])
    summary = run.read_json(verified(work / "summary.json", ex["summary_sha256"]))
    require(
        not ex["resource_error"]
        and plan["selection_review_minutes"] == review
        and summary["selection_bar_minutes"] == bar
        and summary["selection_review_minutes"] == review
        and summary["execution_model"] == plan["execution_model"] == "limit_orders_v1"
        and not plan.get("selection_control_v1", False)
        and plan["wide_control_risk_v1"] is True,
        "different cadence, execution or risk conditions",
    )
    rows = verify_frames(
        stage,
        dict(receipt, summary_sha256=ex["summary_sha256"]),
        dict(study, configs=configs, features={window: features}),
        window,
        order,
    )
    for cfg, frame in zip(configs, engine_results(work, summary), strict=True):
        cid = cfg["id"]
        value = rows[cid]
        observed = frame["performance"]["total"]["monthly"]
        for m, raw in zip(value["monthly"], observed, strict=True):
            require(
                raw["complete_month"] is True
                and datetime.fromtimestamp(raw["start_ms"] // 1000, UTC).strftime("%Y-%m") == m[0]
                and F(m[2]) == F(raw["peak_spent"]),
                "monthly time or population differs",
            )
        value["positive_rp_months"] = sum(F(m[1]) > 0 for m in value["monthly"])
        value["mean_rp"] = str(F(value["rp"]) / len(observed))
        cycle = frame["aggregate_cycles"]["global"]
        require(
            frame["id"] == cid
            and value["buys"] == frame["total"]["buy_count"]
            and value["sells"] == frame["total"]["sell_count"]
            and value["global_completions"] == cycle["completed_count"],
            "missing trade or cycle",
        )
        if "portfolio_selection_v1" not in cfg:
            require(
                "risk" not in value and "portfolio_selection" not in frame, "unrequested selection"
            )
            continue
        rf, diagnostics = frame["portfolio_selection"], value["risk"]
        exposure = F(rf["inventory_cost_minutes"])
        outside = F(rf["draining_cost_minutes"])
        require(
            all(rf[k] == v for k, v in cfg["portfolio_selection_v1"].items())
            and 0 <= outside <= exposure
            and F(diagnostics["draining_cost_minutes"]) == outside
            and F(diagnostics["inventory_cost_minutes"]) == exposure
            and diagnostics["peak_positions"] == rf["peak_open_positions"]
            and diagnostics["rotations"] == rf["rotations"]
            and diagnostics["updates"] == rf["updates"]
            and 0 < rf["updates"] <= (plan["end_ms"] - plan["start_ms"]) // (review * 60_000),
            "risk selection diagnostics differ",
        )
        diagnostics["outside_pct"] = str(100 * outside / exposure) if exposure else None
        diagnostics["ladder_refusals"] = rf["ladder_refusals"]
    return rows


def compare(paths: Row) -> Row:
    metrics: Row = {}
    for key, four in paths.items():
        require(set(four) == {f"{w}/{o}" for w in WINDOWS for o in ORDERS}, "unpaired paths")
        p = [F(four[f"{w}/{o}"]["pct"]) for w in WINDOWS for o in ORDERS]
        metrics[key] = dict(
            rates=[str(x) for x in p],
            worst=str(min(p)),
            target=min(p) >= 10,
            splits={
                o: [
                    slice_rp(four[f"continuous/{o}"]["monthly"][:12]),
                    slice_rp(four[f"continuous/{o}"]["monthly"][12:]),
                    slice_rp(four[f"annual/{o}"]["monthly"]),
                ]
                for o in ORDERS
            },
        )
    for base in BASES:
        off = metrics[base + "/off"]
        for k in TOPS:
            for weight in WEIGHTS:
                cid = f"{base}+ps-k{k}-protected-{weight}"
                for b, r in SCHEDULES:
                    row = metrics[f"{cid}/{b}-{r}"]
                    references = {
                        "off": off,
                        "top40": metrics[f"{base}+ps-k40-protected-{weight}/{b}-{r}"],
                        "hourly": metrics[f"{cid}/60-60"],
                    }
                    if b in (15, 30):
                        references["same_bar_hourly_review"] = metrics[f"{cid}/{b}-60"]
                    row["delta_pp"] = {
                        ref: [
                            str(F(x) - F(y))
                            for x, y in zip(row["rates"], other["rates"], strict=True)
                        ]
                        for ref, other in references.items()
                    }
    return metrics


def atomic_text(path: Path, body: str) -> None:
    import os
    import tempfile

    if path.exists():
        require(path.read_text() == body, "verified report changed")
        return
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        out.write(body)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def source_coverage(study: Row, feature_plan: Row, study_sha256: str) -> Row:
    sources = run.read_json(verified(Path(study["template_path"]), study["template_sha256"]))[
        "sources"
    ]
    assets = {
        m["id"]: m.get("base_asset_id", m["base"]) for m in feature_plan["sources"] if m["trade"]
    }
    require(assets.keys() == {s["id"] for s in sources}, "feature and trading rosters differ")
    observations: Row = dict(all_roster_assets=len(set(assets.values())), study_sha256=study_sha256)
    for window, period in study["windows"].items():
        venues: Row = {}
        active = set()
        for source in sources:
            v = venues.setdefault(source["venue"], dict(admitted=0, records=0, with_prices=0))
            n = _window_records([source], (period[0], period[1]))
            v["admitted"] += 1
            v["records"] += n
            v["with_prices"] += int(n > 0)
            if n:
                active.add(assets[source["id"]])
        require(
            sum(v["records"] for v in venues.values()) == study["records"][window],
            "input coverage differs",
        )
        observations[window] = dict(
            sources=len(sources),
            with_prices=sum(v["with_prices"] for v in venues.values()),
            assets_with_prices=len(active),
            venues=venues,
        )
    return observations


def audit_real_features(feature: Row, source: Row, decision: int, bar: int) -> None:
    """Independently reconstruct the last 30 days of closed bars from raw minute bytes."""
    minute = 60_000
    span = 30 * 1440
    first = decision - span * minute
    ticks: dict[int, int] = {}
    with Path(source["path"]).open("rb") as f:
        lo, hi = 0, source["records"]
        while lo < hi:
            mid = (lo + hi) // 2
            f.seek(mid * 24)
            if struct.unpack("<q", f.read(8))[0] < first:
                lo = mid + 1
            else:
                hi = mid
        f.seek(lo * 24)
        for t, close in struct.iter_unpack("<q12xI", f.read(span * 24)):
            if t >= decision:
                break
            ticks[t] = close
    closes = []
    for t in range(first, decision, bar * minute):
        if all(i in ticks for i in range(t, t + bar * minute, minute)):
            closes.append(ticks[t + (bar - 1) * minute])
        else:
            closes.clear()
    for part in feature.get("parts", [feature]):
        with Path(part["path"]).open("rb") as f:
            magic, size, wire, frames, n, _ = struct.unpack("<8sIIQII", f.read(32))
            require(magic == b"GRSFTR01" and wire == 40, "invalid feature cache")
            meta = json.loads(f.read(size))
            if not meta["start_ms"] <= decision < meta["end_ms"]:
                continue
            require(
                n == len(meta["trade_source_ids"]) and meta.get("bar_minutes", 60) == bar,
                "feature duration changed",
            )
            row = meta["trade_source_ids"].index(source["id"])
            slot = (decision - meta["start_ms"]) // (bar * minute)
            f.seek(32 + size + 40 * (row * frames + slot))
            _, _, anchor, flags, sigma, trend, drawdown = struct.unpack("<IIIIddd", f.read(40))
            break
    else:
        raise ValueError("decision outside feature evidence")
    returns = 7 * 1440 // bar
    expected_flags = (
        (1 if closes else 0)
        | (6 if len(closes) > returns else 0)
        | (8 if len(closes) == span // bar else 0)
    )
    require(
        flags == expected_flags and anchor == (closes[-1] if closes else 0),
        "feature anchor or validity differs",
    )
    values = [struct.unpack("<f", struct.pack("<I", bits))[0] for bits in closes]
    expected_sigma = expected_trend = expected_drawdown = 0.0
    if flags & 2:
        window = values[-returns - 1 :]
        logs = [math.log(b / a) for a, b in pairwise(window)]
        absolute = math.fsum(abs(n) for n in logs)
        expected_sigma = stdev(logs) * math.sqrt(1440 / bar)
        expected_trend = abs(math.fsum(logs)) / absolute if absolute else 0.0
    if flags & 8:
        high = values[0]
        for value in values:
            high = max(high, value)
            expected_drawdown = max(expected_drawdown, 1 - value / high)
    for a, b in ((sigma, expected_sigma), (trend, expected_trend), (drawdown, expected_drawdown)):
        require(
            math.isclose(a, b, rel_tol=1e-11, abs_tol=1e-13),
            "feature score differs from raw close history",
        )


def make_report(scores: Row, paths: Row) -> str:
    ordered = sorted(scores, key=lambda k: (-F(scores[k]["worst"]), k))

    def rate_table(keys: list[str]) -> list[str]:
        lines = [
            "| Конфигурация, бар/пересмотр | Год OHLC | Год OLHC | Два года OHLC | Два года OLHC |",
            "|---|---:|---:|---:|---:|",
        ]
        for k in keys:
            lines.append(
                f"| `{k}` | " + " | ".join(fmt(v) + "%" for v in scores[k]["rates"]) + " |"
            )
        return lines

    target = sum(scores[k]["target"] for k in ordered)
    lines = [
        "# Размер топа и интервал его пересмотра",
        "",
        "5 212 пар семи бирж. Покупки и продажи проводятся по модели LIMIT. "
        "После общего сигнала закрывшиеся пары могут снова торговать. Выход монеты из топа "
        "ограничивает новые покупки. Её открытая позиция продолжает ждать TP.",
        "",
        "Показатель — чистый результат всех закрытий после обеих комиссий, разделённый "
        "на 12 или 24 и на пик одновременного spent за тот же прогон. "
        "Каждый период стартует с пустых позиций. Год заканчивается 31 октября 2026 UTC. "
        "Отбор оценивается по меньшему из четырёх процентов. Оба сценария воспроизводят "
        "допущение о порядке цен внутри минуты.",
        "",
        f"Порог 10% на всех четырёх траекториях достигнут у {target} из {len(ordered)} вариантов. "
        "Таблица упорядочена до округления.",
        "",
        *rate_table(ordered[:10]),
        "",
        "## Контроли и лучший вариант каждого режима",
        "",
    ]
    best_schedules = [next(k for k in ordered if k.endswith(f"/{b}-{r}")) for b, r in SCHEDULES]
    lines.extend(rate_table([*(b + "/off" for b in BASES), *best_schedules]))
    best_risk = next(k for k in ordered if not k.endswith("/off"))
    best_off = next(k for k in ordered if k.endswith("/off"))
    cid, schedule = best_risk.split("/")
    base, model = cid.split("+")
    bar, review = schedule.split("-")
    same_hour = cid + "/60-60"
    same_base = base + "/off"
    risk_floor, off_floor = (F(scores[v]["worst"]) for v in (best_risk, best_off))
    lines += [
        "",
        "## Выбор по среднему месячному RP",
        "",
        f"Лучший вариант с отбором — `{base}`, модель `{model}`, "
        f"бар {bar} мин, пересмотр топа каждые {review} мин. "
        f"Его нижний результат по четырём траекториям составляет {fmt(risk_floor)}%. "
        f"У лучшего контроля без отбора `{best_off.split('/')[0]}` он составляет "
        f"{fmt(off_floor)}%.",
        "",
        (
            "По принятому критерию предпочтителен этот вариант с отбором."
            if risk_floor > off_floor
            else "По принятому критерию можно оставить контроль без отбора."
        ),
        "",
        "Следующая таблица показывает, как на процент повлияли сумма закрытий и максимум "
        "одновременно вложенных средств. Изменения рассчитаны относительно той же базы "
        "и того же порядка цен.",
        "",
        "| Траектория | Сравнение | Δ среднего RP в месяц, USDT | Δ пика spent, USDT | Δ, п. п. |",
        "|---|---|---:|---:|---:|",
    ]
    for path, v in paths[best_risk].items():
        for ref, label in (
            (same_base, "к базе без отбора"),
            (same_hour, "к часовому бару и пересмотру"),
        ):
            if ref == best_risk:
                continue
            other = paths[ref][path]
            diff = [fmt(F(v[k]) - F(other[k])) for k in ("mean_rp", "peak_spent", "pct")]
            lines.append(f"| {path} | {label} | " + " | ".join(diff) + " |")
    lines += [
        "",
        "## Эффект каждого изменения",
        "",
        "В ячейках указано число сравнений, где минимум четырёх процентов вырос, "
        "сохранился и снизился. Для сравнения интервалов 15 и 30 минут используются также "
        "варианты с теми же барами и часовым пересмотром. Для 120 и 240 минут одновременно "
        "меняются длина бара и время пересмотра.",
        "",
        "| Бар/пересмотр | К часу/часу | К топ-40 | К той же базе без риска | "
        "К тому же бару с часовым пересмотром |",
        "|---|---:|---:|---:|---:|",
    ]
    for b, r in SCHEDULES:
        panel = [k for k in ordered if k.endswith(f"/{b}-{r}")]
        nums = []
        for ref in ("hourly", "top40", "off", "same_bar_hourly_review"):
            z: Counter[int] = Counter()
            for k in panel:
                s = scores[k]
                same_setting = (
                    (ref == "hourly" and (b, r) == (60, 60))
                    or (ref == "top40" and "+ps-k40-" in k)
                    or (ref == "same_bar_hourly_review" and r == 60)
                )
                if ref not in s["delta_pp"] or same_setting:
                    continue
                current = min(map(F, s["rates"]))
                old = min(F(x) - F(d) for x, d in zip(s["rates"], s["delta_pp"][ref], strict=True))
                z[(current > old) - (current < old)] += 1
            nums.append(" / ".join(str(z[i]) for i in (1, 0, -1)) if z else "—")
        lines.append(f"| {b}/{r} | " + " | ".join(nums) + " |")
    lines += [
        "",
        "## Закрытия и вложенные средства лидеров",
        "",
        "| Конфигурация | Траектория | Средний месячный RP, USDT | Пик spent, USDT | "
        "Месяцев с RP > 0 | Доля вложений вне топа по времени | Входы и выходы пар из топа |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for key in dict.fromkeys([*ordered[:3], *(b + "/off" for b in BASES)]):
        for path, row in paths[key].items():
            risk = row.get("risk", {})
            outside = risk.get("outside_pct")
            lines.append(
                f"| `{key}` | {path} | {fmt(row['mean_rp'])} | {fmt(row['peak_spent'])} | "
                f"{row['positive_rp_months']}/{len(row['monthly'])} | "
                f"{fmt(outside) + '%' if outside is not None else '—'} | "
                f"{risk.get('rotations', '—')} |"
            )
    lines += [
        "",
        "## Что меняет перенос позиций",
        "",
        "Каждый столбец использует пик spent именно своих 12 месяцев. "
        "Начало второго года непрерывного расчёта сохраняет открытые позиции и состояние сеток.",
        "",
        "| Конфигурация | Порядок | Ноя. 2024 — окт. 2025 | Ноя. 2025 — окт. 2026, с переносом | "
        "Ноя. 2025 — окт. 2026, с пустого старта |",
        "|---|---|---:|---:|---:|",
    ]
    for key in ordered[:5]:
        for order, parts in scores[key]["splits"].items():
            lines.append(
                f"| `{key}` | {order.upper()} | "
                + " | ".join(fmt(v["pct"]) + "%" if v["pct"] is not None else "—" for v in parts)
                + " |"
            )
    lines += [
        "",
        "Все точные деньги, расчёты по месяцам, хеши сделок и пар, сравнения с контролями "
        "и результаты 680 траекторий сохранены в comparison.bin. "
        "Два годовых отрезка перекрываются с периодом подбора. "
        "Результаты характеризуют указанный архив и модель исполнения.",
        "",
    ]
    return "\n".join(lines)


def publish(root: Path) -> None:
    study = run.read_json(root / "study.json")
    digest = run.sha256(root / "study.json")
    progress = run.read_json(root / "progress.json")
    require(
        progress.get("status") in ("CALCULATIONS_VERIFIED", "VERIFIED")
        and progress.get("verified") == 680,
        "unfinished study",
    )
    verified(Path(study["binary"]), study["binary_sha256"])
    verified(root / "runner.py", study["runner_sha256"])
    parent = run.read_json(verified(PARENT / "publication.json", study["parent_sha256"]))
    verified(Path(verify_frames.__code__.co_filename), parent["analysis_sha256"])
    verified(Path(groups.__code__.co_filename), study["runner_sha256"])
    for file, h in study["native"].items():
        verified(root / "native" / file, h)
    for file, h in study["accounting"].items():
        verified(Path(file), h)
    controls = read_binary(root / "controls.bin", study["controls_sha256"])
    features = {}
    input_plan = run.read_json(verified(Path(study["feature_plan"]), study["feature_plan_sha256"]))
    observed = source_coverage(study, input_plan, digest)
    if (root / "coverage.json").exists():
        require(run.read_json(root / "coverage.json") == observed, "archive coverage changed")
    else:
        run.write_json(root / "coverage.json", observed)
    for bar in {b for b, _ in SCHEDULES} - {60}:
        stamp = run.read_json(root / "features" / str(bar) / "verified.json")
        receipt = stamp["receipt"]
        parts = receipt["parts"]
        built_plan = run.read_json(
            verified(Path(parts[0]["path"]).parent / "plan.json", stamp["plan_sha256"])
        )
        require(
            stamp["study_sha256"] == digest
            and receipt["plan_sha256"]
            == _digest({k: v for k, v in built_plan.items() if k != "output_file"})
            and built_plan["sources"] == input_plan["sources"]
            and all(
                built_plan[k] == input_plan[k]
                for k in ("source_manifest_sha256", "start_ms", "end_ms")
            )
            and built_plan["bar_minutes"] == receipt["bar_minutes"] == bar
            and receipt["scanned_records"] == sum(s["records"] for s in input_plan["sources"])
            and receipt["trade_count"] == 5212,
            "cache inputs or coverage differ",
        )
        for part in parts:
            v = verified(Path(part["path"]), part["sha256"])
            require(
                v.stat().st_size <= 4 * 1024**3 and part["plan_sha256"] == receipt["plan_sha256"],
                "feature part mismatch",
            )
        features[bar] = {"parts": parts}
    for f in study["hourly"].values():
        verified(Path(f["path"]), f["sha256"])
    sample_sources = {s["id"]: s for s in input_plan["sources"] if s["trade"]}
    sample_times = (WINDOWS["annual"][0], WINDOWS["annual"][1] - 4 * 3_600_000)
    feature_checks = 0
    for bar, descriptor in [*features.items(), *((60, f) for f in study["hourly"].values())]:
        for cid in ("gate:BTC/USDT", "okx:BTC/USDT"):
            for timestamp in sample_times:
                audit_real_features(descriptor, sample_sources[cid], timestamp, bar)
                feature_checks += 1
    paths: Row = {}
    receipts = {}
    coverage = set()
    for phase, bar, review, w, o, configs in groups(study):
        name = f"{phase}/{w}/{o}"
        stage = root / "runs" / name
        rc = run.read_json(stage / "verified.json")
        require(
            rc["scenario"] == name and rc["study_sha256"] == digest and rc["cases"] == len(configs),
            "incompatible group receipt",
        )
        feature = study["hourly"][w] if bar == 60 else features[bar]
        rows = audit_group(stage, rc, study, configs, feature, bar, review, w, o)
        receipts[name] = run.sha256(stage / "verified.json")
        for cid, row in rows.items():
            if phase == "control":
                ck = f"{w}/{o}/{cid}"
                require(
                    all(row[k] == v for k, v in controls[ck].items()), "archived control mismatch"
                )
                coverage.add(ck)
            key = f"{cid}/{bar}-{review}" if "risk" in row else cid + "/off"
            four = paths.setdefault(key, {})
            require(f"{w}/{o}" not in four, "duplicate trajectory")
            four[f"{w}/{o}"] = row
    require(
        len(receipts) == 32 and len(paths) == 170 and len(coverage) == len(controls) == 16,
        "incomplete matrix or controls",
    )
    metrics = compare(paths)
    ranks = sorted(metrics, key=lambda k: (-F(metrics[k]["worst"]), k))
    save_binary(root / "comparison.bin", dict(paths=paths, metrics=metrics, order=ranks))
    atomic_text(root / "RESULTS.md", make_report(metrics, paths))
    archive = root / "archive-publication.json"
    archive_receipt = run.read_json(archive)
    require(archive_receipt["study_sha256"] == digest, "archive belongs to another study")
    verified(root / "archive.bin", archive_receipt["archive_sha256"])
    verified(root / "ARCHIVE.md", archive_receipt["report_sha256"])
    pub = dict(
        schema="grid-top-cadence-publication-v1",
        status="VERIFIED",
        study_sha256=digest,
        groups=receipts,
        paths=680,
        controls=16,
        variants=170,
        leader=ranks[0],
        eligible=sum(v["target"] for v in metrics.values()),
        analysis_sha256=run.sha256(Path(__file__)),
        financial_verifier_sha256=run.sha256(Path(verify_frames.__code__.co_filename)),
        coverage_sha256=run.sha256(root / "coverage.json"),
        raw_feature_checks=feature_checks,
        archive_sha256=run.sha256(archive),
        result_sha256=run.sha256(root / "comparison.bin"),
        report_sha256=run.sha256(root / "RESULTS.md"),
    )
    dest = root / "publication.json"
    provenance = root / "build-provenance.json"
    if provenance.is_file():
        built = run.read_json(provenance)
        require(
            built["study_sha256"] == digest and built["binary_sha256"] == study["binary_sha256"],
            "build provenance mismatch",
        )
        pub["build_provenance_sha256"] = run.sha256(provenance)
    if dest.exists():
        require(run.read_json(dest) == pub, "immutable publication differs")
    else:
        run.write_json(dest, pub)
    run.write_json(
        root / "progress.json",
        dict(status="VERIFIED", verified=680, total=680, publication_sha256=run.sha256(dest)),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    publish(parser.parse_args().root.resolve())
