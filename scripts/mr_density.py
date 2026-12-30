"""P12 listing-based BUY grids and verification of historical shadow studies."""

from __future__ import annotations

import sys
from fractions import Fraction
from pathlib import Path

from scripts import mr_buy_only as reference
from scripts import mr_inputs as inputs
from scripts import rename_calendar
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_study import Row, archived_wicks, full_fill_config
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

EQB_CACHE = inputs.SHARED_INPUTS / "mr-eqb-listings-v1"
LISTINGS = dict(
    schema="grid-mr-listings-v1",
    stage="density",
    plan_sha256="f91346eb7a88250ffff3bc39aa3f1734dc2b7ce2efdbbad1ae04ec4920984251",
    receipt_sha256="acee89f2f6417d495a1ecab4d8bb6824e7b9a75aabe08f8042e771264a422be0",
)
CURRENT_LISTINGS = dict(
    LISTINGS,
    delistings_sha256=rename_calendar.DELIST,
    renames_sha256=rename_calendar.RENAMES,
    plan_sha256="46dd1465ae5baba802a053f2ec9303c1bd92c255f80f2cf0be2874ece4fc50a5",
    receipt_sha256="2be3c2767da788807b5b1394f1c198f6c5494f32dd16ae3b08d6a5d24449180c",
)
LISTING_STUDY = "grid-mr-listing-study-v1"
CACHE = inputs.SHARED_INPUTS / "mr-usdt-density-v1"
META = dict(
    schema="grid-mr-density-v1",
    stage="density",
    receipt_sha256="600644a0ebd2533045472ef9d3eb4dc1f6ac7d7f7c96aeb009291d12b2d772a8",
)
SHADOW_CACHE = inputs.SHARED_INPUTS / "mr-usdt-shadow-v1"
SHADOW = dict(
    schema="grid-mr-shadow-v1",
    stage="density",
    receipt_sha256="c447e5c725e173118aba9cefa11343bfcd084136db523d7e347d5f3958c344be",
)
CONTROL = "P12-F03-R03-buy4-sell8-lift"
# Frozen trade_hash from F03 in equity-mr-open-lift-20261230-1. Only the
# digests are needed to verify the unchanged branch, never the old tapes.
TRADES = {
    "12-ohlc": "7c8ce68d4bc0ca456c326a6fb76f677e4cee89c6cb9e62dae124b0c98991fb05",
    "12-olhc": "204e9128f387153c28d626f7feeb0ba99321693372220345d40e213032c9c925",
    "24-ohlc": "b24dfa93fb8627562102d3e51ea6354686c4689f1b5ab3877dbccb9f62adf22f",
    "24-olhc": "8efe772d988a6b98effd2a367dcdfdba21e32abe731c64ccc269d709c4ed23a0",
}


def variants(control: Row) -> list[Row]:
    policy = control["mr_v1"]
    require(
        control["id"] == CONTROL
        and control["tp_pct"] == "8.0"
        and policy["local_tp"] == "fixed"
        and policy["spacing"] == "narrow"
        and policy["lift_open_grid"] is True
        and (policy["sigma_days"], policy["wick_days"], policy["wick_signal"]) == (90, 60, "either")
        and "density_floor_pct" not in policy,
        "wrong density control",
    )
    cases: list[Row] = []
    for tp, base in ((8, "F03"), (6, "F14-90-60")):
        for floor in (0, 15, 20):
            label = f"floor{floor}" if floor else "control"
            cid = f"P12-D{len(cases):02d}-{base}-{label}" if cases else CONTROL
            mr = dict(policy, density_floor_pct=floor) if floor else dict(policy)
            cases.append(dict(control, id=cid, tp_pct=f"{tp}.0", mr_v1=mr))
    return cases


def case_count(meta: Row) -> int:
    if meta.get("schema") == LISTING_STUDY:
        from scripts.mr_listing_study import settings

        return len(settings(meta["wave"]))
    if meta in (LISTINGS, CURRENT_LISTINGS):
        return 2
    require(meta in (META, SHADOW), "unknown density study")
    return 10 if meta == SHADOW else 6


def shadow_variants(control: Row) -> list[Row]:
    """Only the BUY ladder changes first. Then one rank treatment at a time."""
    rows: list[Row] = []
    for base in variants(control)[::3]:
        sell = int(Fraction(base["tp_pct"]))
        parent = "F03" if sell == 8 else "D03"
        rows.append(dict(base, id=f"P12-S{len(rows):02d}-{parent}-delist-sell{sell}"))
        for guard in ("", "upper", "either", "decline"):
            policy = dict(base["mr_v1"], spacing="narrow9")
            if guard:
                policy["rank_guard"] = guard
            cid = f"P12-S{len(rows):02d}-buy9to3-sell{sell}-{guard or 'listings'}"
            rows.append(dict(base, id=cid, mr_v1=policy))
    return rows


def listing_packet(plan: Row, control: Row, receipt: Row, *, current: bool = False) -> Row:
    """Other quotes supply topology only. USDT trading and venue funding stay unchanged."""
    cache, meta = (rename_calendar.CACHE, CURRENT_LISTINGS) if current else (EQB_CACHE, LISTINGS)
    eqb = run.read_json(verified(cache / "plan.json", meta["plan_sha256"]))
    require(
        plan.get("usdt_listings_v1") is True
        and eqb["market_rules_v1"] == plan["market_rules_v1"]
        and receipt["schema"] == "grid-windows-receipt-v1"
        and receipt["trade_count"] == len(plan["sources"])
        and Path(receipt["path"]) == cache / "windows.bin"
        and control["id"] == CONTROL,
        "incompatible EQB inputs",
    )
    base = dict(plan)
    del base["usdt_listings_v1"]
    if current:
        features, renames = rename_calendar.revision()
        require(
            features == run.read_json(cache / "features.json")
            and {s["id"]: s["sha256"] for s in features["sources"] if s["trade"]}
            == {s["id"]: s["sha256"] for s in plan["sources"]},
            "calendar and listing inputs differ",
        )
        base.update(
            renames_v1=renames,
            delistings_v1=features["delistings_v1"],
            observation_delistings_v1=features["observation_delistings_v1"],
        )
    policy = dict(
        spacing="narrow9",
        sigma_days=90,
        local_tp="fixed",
        lower_entry=True,
        trail_minutes=5,
        confirm_minutes=15,
        cap_reentry=True,
        lift_open_grid=True,
        trail_minimum=True,
        carry_gaps=True,
    )
    return dict(
        base,
        all_quote_listings_v1=True,
        selection_features=eqb["selection_features"],
        windows_features_v1={k: receipt[k] for k in ("path", "sha256")},
        delisting_exit_v1=True,
        configurations=[
            dict(control, id=f"P12-EQB-buy9to3-sell{tp}", tp_pct=f"{tp}.0", mr_v1=policy.copy())
            for tp in (8, 6)
        ],
    )


def _packet(root: Path, name: str, meta: Row, *, archive: bool = False) -> Row:
    count = case_count(meta)
    listing = meta.get("schema") == LISTING_STUDY
    suffix = "listing" if listing else "density"
    require(name == f"{name[:7]}-{suffix}", "wrong density study")
    matrix = run.read_json(verified(root / "matrix.json", reference.MATRIX_SHA))
    reference._lift_matrix(matrix)
    plan = reference._packet(
        root, f"{name[:7]}-either", dict(batch=1, lift_open_grid=True), matrix, {}, archive=archive
    )
    receipt = run.read_json(verified(root / "density.json", meta["receipt_sha256"]))
    if listing:
        from scripts.mr_listing_study import packet

        base = listing_packet(plan, plan["configurations"][2], receipt, current=True)
        return packet(base, root, name, meta)
    if meta in (LISTINGS, CURRENT_LISTINGS):
        return dict(
            listing_packet(
                plan, plan["configurations"][2], receipt, current=meta == CURRENT_LISTINGS
            ),
            threads=count,
            audit_threads=count,
            output_dir=str(root / "runs" / name / "engine"),
        )
    shadows = meta == SHADOW
    if shadows:
        from scripts.prepare_wick_density import SHADOW_LIMITS

        table = verified(SHADOW_CACHE / "shadow_flags.bin", receipt["sha256"])
        schema, limits = "grid-shadow-flags-v1", SHADOW_LIMITS
        key, build = "shadow_flags_v1", shadow_variants
    else:
        table = verified(CACHE / "wick_density.bin", receipt["sha256"])
        schema = "grid-wick-density-v1"
        limits = dict(hours=24, minutes_at_least=30, wick_pct_strict=10)
        key, build = "wick_density_v1", variants
    require(
        receipt["schema"] == schema
        and receipt["path"] == str(table)
        and receipt["trade_source_ids"] == [s["id"] for s in plan["sources"]]
        and receipt["thresholds"] == limits,
        "wrong density table",
    )
    return dict(
        plan,
        configurations=build(plan["configurations"][2]),
        **{key: {k: receipt[k] for k in ("path", "sha256", "start_ms", "end_ms")}},
        **({"delisting_exit_v1": True} if shadows else {}),
        threads=min(count, 8),
        audit_threads=8,
        output_dir=str(root / "runs" / name / "engine"),
    )


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    source = run.read_json(verified(root / "source-study.json", reference.SOURCE_SHA))
    verified(root / "tools/verify_packets.py", source["ledger_sha256"])
    verified(root / "calendar.json", source["calendar_sha256"])
    require(run.read_json(root / "records.json") == source["records"], "changed record counts")
    frozen = root / "study.json"
    archive = frozen.exists() and archived_wicks(run.read_json(frozen)["catalogue"])
    suffix = "listing" if meta.get("schema") == LISTING_STUDY else "density"
    return {
        name: _packet(root, name, meta, archive=archive)
        for name in (f"{p}-{suffix}" for p in PERIODS)
    }


def check_packet(root: Path, name: str, rows: list[Row], plan: Row, meta: Row) -> None:
    expected = _packet(root, name, meta, archive=archived_wicks(plan["configurations"]))
    key = "shadow_flags_v1" if meta == SHADOW else "wick_density_v1"
    listing = meta.get("schema") == LISTING_STUDY
    if listing:
        require(plan["usdt_counts_v1"] == expected["usdt_counts_v1"], "changed listing counts")
    if listing or meta in (LISTINGS, CURRENT_LISTINGS):
        key = "windows_features_v1"
    require(
        _scientific_hash(plan) == _scientific_hash(expected) and plan[key] == expected[key],
        "changed density experiment",
    )
    for cfg, row in zip(expected["configurations"], rows, strict=True):
        policy, wick = full_fill_config(cfg, row)["mr_v1"], row["wicks"]
        floor = policy.get("density_floor_pct")
        steps = row["cycle_step_counts"]
        lifts = row["grid_uplifts_v1"]
        allowed = {"3", "4"} | ({str(floor)} if floor else set())
        if policy["spacing"] == "narrow9":
            allowed = {str(i) for i in range(3, 10)}
        if listing:
            from scripts.mr_listing_study import policy_steps

            allowed = {str(i) for i in policy_steps(policy["listing_study_v1"])}
            for field in ("selected_by_step", "planned_by_step"):
                totals = row[field]
                require(
                    bool(totals)
                    and totals.keys() <= allowed
                    and all(type(v) is int and v > 0 for v in totals.values()),
                    "invalid listing step totals",
                )
        require(
            row["packet"] == name
            and row["period"] == name[:7]
            and row["config_id"] == row["label"] == cfg["id"]
            and row["funding"] == cfg["venue_funding_v1"]
            and row["mr_v1"] == policy
            and row["listing_days_v1"] == 30
            and steps.keys() == row["cycle_level_counts"].keys()
            and steps.keys() <= allowed
            and sum(steps.values()) > 0
            and 0 <= lifts["raised_with_sell"] <= lifts["raised"]
            and 0 <= wick["wick_reversals"] <= wick["wick_buys"] <= row["buy_count"]
            and len(row["trade_hash"]) == 64,
            "inconsistent density result",
        )
    if meta == META:
        # The archived F03 control used minimum fills on wicks.
        if rows[0]["mr_v1"].get("wick_minimum") is True:
            require(rows[0]["trade_hash"] == TRADES[name[:7]], "F03 control trades changed")
    else:
        require(
            plan["delisting_exit_v1"] is True
            and all(0 <= r["wicks"]["delisting_sells"] <= r["sell_count"] for r in rows),
            "missing separate delisting audit",
        )


def write_report(root: Path, meta: Row = META) -> None:
    from scripts import mr_buy_only_report as minute
    from scripts import mr_defense_report as defense

    digest, _, data = defense._read(root, case_count(meta))
    listing = meta.get("schema") == LISTING_STUDY
    shadows = listing or meta in (SHADOW, LISTINGS, CURRENT_LISTINGS)
    risks = minute._risks(root, digest, data)
    results = []
    lines = [
        "# P12 · шаг BUY по листингам, тени и DD30" if shadows else "# P12 и частые проколы",
        "",
        "Среднемесячные проценты от 10 000 USDT. Просадка по закрытиям минут.",
        "Контроль F03 проверен по хешу сделок. Расчёт на исторических допущениях."
        if next(iter(data.values()))["mr_v1"].get("wick_minimum")
        else "F03 пересчитан с полным исполнением ордеров на тенях. Историческая симуляция.",
        "",
        "| Вариант | Период | Equity % | Реализованный PnL % | RP % | Просадка % | Защита / все |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    if shadows:
        lines[3] = "S00 и S05 повторяют F03 и D03 с выходом по объявлению. Историческая симуляция."
        lines[5] = lines[5].replace(
            "Защита / все",
            "Сетки 9…3% | SELL по делистингу | PnL, USDT | Зависший spent, USDT | Сутки",
        )
        lines[6] += "---:|---:|---:|---:|"
    if meta in (LISTINGS, CURRENT_LISTINGS):
        lines[0] = "# P12 · шаг BUY 9–3% по всем листингам EQB"
        lines[3] = "Торговля только в USDT. Рейтинг по волатильности за 90 дней без штрафа за тени."
    if listing:
        from scripts.mr_listing_study import (
            DENSITY_WAVE,
            FAST_WAVE,
            FLOOR_WAVE,
            PATH_WAVE,
            SPLIT_WAVES,
            TOP_WAVE,
            TOP_WAVES,
            WIDE_WAVE,
            rp_summary,
        )

        lines[0] = f"# P12 · листинги, рейтинг и шаг BUY · серия {meta['wave']}"
        lines[3] = "Торговля в USDT. Локальный SELL 8%. Историческая симуляция с допущениями."
        lines[2] = (
            "Среднемесячный прирост Equity, PnL и RP в процентах от 10 000 USDT. "
            "Максимальная просадка Equity внутри прогона в процентах от стартового капитала."
        )
        lines[5] = lines[5].replace("Сетки 9…3%", "Шаг BUY × число сеток")
        wave = meta["wave"]
        if wave in SPLIT_WAVES:
            width = SPLIT_WAVES[wave]
            lines[0] = f"# P12 · BUY {max(3, width)}–50% с интервалом {width} п. п."
            lines[3] = (
                "Торговля в USDT. Шаг BUY и независимый обратный TP SELL 3–9% по EQB. "
                "Топ-220 с резервом 1, 20 или 30 мест на биржу. "
                "min — минимум биржи на каждом уровне, av00, av01 и av02 — "
                "коэффициенты 0, 0,1 и 0,2. Историческая симуляция с допущениями."
            )
        if wave == PATH_WAVE:
            lines[0] = "# P12 · шаг BUY по числу листингов Q"
            lines[3] = (
                "Q — все наблюдаемые пути за 30 дней. Для Qn-buy3toM шаг BUY равен "
                "3 + округление((M − 3) / Qⁿ) в процентах, половина вверх. "
                "Топ-220, резерв до 20 мест на биржу. Минимальные BUY, независимая сетка "
                "SELL 3–9%. Историческая симуляция с допущениями."
            )
        if wave == TOP_WAVE:
            lines[0] = "# P12 · шаг BUY по листингам внутри топа"
            lines[3] = (
                "После отбора топа каждый час пересчитываем BUY как 50 − 47 × x, "
                "округляя до целого, половину вверх. Для T01 x = ln(Q/Qmin) / ln(Qmax/Qmin), "
                "для T02 x — доля активов с меньшим Q среди активов с отличным Q. "
                "Q — число путей за 30 дней. При равенстве всех Q шаг 50%. "
                "Топ-220, резерв до 20 мест на биржу. Минимальные BUY, независимая сетка "
                "SELL 3–9%. Историческая симуляция с допущениями."
            )
        if wave == FAST_WAVE:
            lines[0] = "# P12 · ускоренное сужение шага BUY по листингам внутри топа"
            lines[3] = (
                "Шаг BUY равен 3 + 47 × xⁿ с округлением половины вверх. "
                "Среди активов топа с другим числом листингов x — доля тех, у кого их больше. "
                "Для T03–T06 степень n равна 2, 3, 4 и 5 соответственно. "
                "При одном листинге или равенстве всех значений шаг 50%. "
                "Топ-220, до 20 мест на биржу, минимальный BUY, независимая сетка SELL 3–9%. "
                "Историческая симуляция с допущениями."
            )
        if wave == FLOOR_WAVE:
            lines[0] = "# P12 · минимальный шаг BUY 4% и контроль T07"
            lines[3] = (
                "Среди активов топа с другим числом листингов x — доля тех, у кого их больше. "
                "Контроль T07 повторяет формулу T04, 3 + 47 × x³. "
                "T08 заменяет только 3% на 4%. T09 использует 4 + 46 × x³, "
                "T10 — 4 + 46 × x⁴, T11 — 4 + 23 × x³ × (1 + x). "
                "Округляем один раз до целого, половину вверх. При минимальном Q шаг 50%. "
                "Топ-220 с резервом до 20 мест на биржу, минимальные ордера, независимая "
                "сетка SELL 3–9%. Историческая симуляция с допущениями."
            )
        if wave == DENSITY_WAVE:
            lines[0] = "# P12 · T12 · плотность BUY по листингам внутри топа"
            lines[3] = (
                "Среди активов топа с другим числом листингов R — доля тех, у кого их меньше. "
                "Шаг BUY равен 1 / (R / 4 + (1 − R) / 50) в процентах. "
                "Округляем один раз до целого, половину вверх. При равенстве всех Q шаг 50%. "
                "Топ-220 с резервом до 20 мест на биржу, минимальные BUY, независимый SELL 3–9%. "
                "Историческая симуляция с допущениями."
            )
        if wave in (WIDE_WAVE, PATH_WAVE, *TOP_WAVES, *SPLIT_WAVES):
            lines[2:2] = rp_summary(data, wave)
    for row, risk in zip(data.values(), risks, strict=True):
        require(Fraction(risk["dd_pct"]) >= row["dd"], "minute drawdown below daily drawdown")
        counts = row["cycle_step_counts"]
        raised = counts.get(str(row["mr_v1"].get("density_floor_pct")), 0)
        values = [
            row["monthly_equity_pct"],
            row["monthly_realized_pnl_pct_of_initial_capital"],
            row["monthly_realized_profit_pct_of_initial_capital"],
            str(100 * Fraction(row["max_drawdown"]) / Fraction(row["initial_capital"]))
            if listing
            else risk["dd_pct"],
        ]
        cid, period = row["config_id"], row["period"]
        results.append(
            dict(
                config_id=cid,
                period=period,
                minute=risk,
                cycle_step_counts=counts,
                trade_hash=row["trade_hash"],
                equity_pct=values[0],
                realized_pnl_pct=values[1],
                realized_profit_pct=values[2],
                holding_days=row["holding_days"],
            )
        )
        cells = " | ".join(f"{float(Fraction(v)):.3f}" for v in values)
        if listing:
            results[-1].update(
                selected_by_step=row["selected_by_step"],
                planned_by_step=row["planned_by_step"],
                max_drawdown_pct_of_initial_capital=values[3],
            )
        detail = f"{raised} / {sum(counts.values())}"
        if shadows:
            detail = " · ".join(str(counts.get(str(i), 0)) for i in range(9, 2, -1))
            if listing:
                detail = " · ".join(
                    f"{i}% × {counts[i]}" for i in sorted(counts, key=int, reverse=True)
                )
            wick = row["wicks"]
            results[-1].update(
                delisting_sells=wick["delisting_sells"],
                delisting_pnl=wick["delisting_pnl"],
                stuck_spent=row["stuck_spent"],
                venues=row["venues"],
                wick_buys=wick["wick_buys"],
                wick_sells=wick["wick_sells"],
            )
            detail += f" | {wick['delisting_sells']} | " + " | ".join(
                f"{float(Fraction(v)):.3f}"
                for v in (wick["delisting_pnl"], row["stuck_spent"], row["holding_days"])
            )
        lines.append(f"| {cid} | {period} | {cells} | {detail} |")
    run.write_json(root / "density-report.json", dict(results_sha256=digest, cases=results))
    (root / "density-report.md").write_text("\n".join(lines) + "\n")


def prepare(root: Path, binary: Path, *, shadows: bool | None = None) -> None:
    meta, cache = (
        (CURRENT_LISTINGS, rename_calendar.CACHE)
        if shadows is None
        else ((SHADOW, SHADOW_CACHE) if shadows else (META, CACHE))
    )
    prepare_wave(root, binary, meta, cache)


def prepare_wave(root: Path, binary: Path, meta: Row, cache: Path) -> None:
    recipe = reference.RECIPE
    source = run.read_json(verified(recipe / "source-study.json", reference.SOURCE_SHA))
    receipt = verified(cache / "receipt.json", meta["receipt_sha256"])
    root.mkdir(mode=0o700)
    if meta.get("schema") == LISTING_STUDY:
        inputs.write(root / "preparation.json", {"queue_sha256": meta["queue_sha256"]})
    (root / "tools").mkdir()
    (root / "templates").mkdir()
    for dst in ("matrix.json", "source-study.json", "tools/verify_packets.py", "calendar.json"):
        inputs.copy_study_input(recipe / dst, root / dst)
    for period in PERIODS:
        target = f"templates/{period}-either.json"
        (root / target).symlink_to(recipe / target)
    inputs.copy_study_input(receipt, root / "density.json")
    inputs.write(root / "records.json", source["records"])
    inputs.write(root / "adaptive.json", meta)
    inputs.write(root / "input-set.json", inputs.input_set(root, matched_plans(root, meta)))
    inputs.snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("mr_density NEW_ROOT GRID_BACKTEST")
    prepare(
        Path(sys.argv[1]).resolve(),
        Path(sys.argv[2]).resolve(strict=True),
    )
