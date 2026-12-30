"""Streamlit views for the fixed annual S08 control and its experiment."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any

import pandas as pd  # type: ignore[import-untyped]
import streamlit as st

from scripts import research_sweep as runner
from scripts import s08_comparison as study
from scripts.results_accounting import annual_rp_per_month
from scripts.results_viewer_units import choose_units


@st.fragment(run_every="30s")
def refresh_on_change(paths: tuple[Path, ...], versions: tuple[int, ...]) -> None:
    if tuple(path.stat().st_mtime_ns for path in paths) != versions:
        st.rerun()


def page_url(slug: str) -> str:
    base = str(st.get_option("server.baseUrlPath") or "").strip("/")
    path = f"/{base}/{slug}" if base else f"/{slug}"
    return path + ("?units=usdt" if st.query_params.get("units") == "usdt" else "")


def control_page() -> None:
    from scripts.results_accounting import Publication
    from scripts.results_viewer import accounting_leader_page

    root = study.public_root()
    try:
        pointer = root / "current.json"
        version = pointer.stat().st_mtime_ns
        path, _ = study.card_path(root)
        pub = Publication(path)
        if pub.manifest["leader_id"] != study.CONTROL:
            raise ValueError("Идентификатор карточки расходится с публикацией.")
        if pub.manifest.get("hourly_pending"):
            refresh_on_change((pointer,), (version,))
        accounting_leader_page(pub)
        st.link_button("Сравнить варианты шага сетки и TP", page_url(study.CONTROL + "-results"))
    except (OSError, KeyError, ValueError) as exc:
        st.error(f"Не удалось проверить публикацию контрольной конфигурации: {exc}")


PHASES = {
    "waiting_risk": "В очереди до завершения обеих серий риск-менеджмента.",
    "waiting_lock": "Ожидаем освобождения расчётного процесса.",
    "hourly": "Рассчитываем и сверяем часовые графики контроля.",
    "first": "Проверяем TP монеты от 8% до 12%.",
    "extension": "Проверяем TP монеты от 12,5% до 15%.",
    "complete": "Расчёт и сверка завершены.",
    "failed": "Расчёт остановлен. Сведения об ошибке сохранены.",
}


def comparison_page() -> None:
    root = study.public_root()
    st.title("Сравнение с исходной конфигурацией S08")
    units = choose_units()
    st.link_button("Открыть контрольную конфигурацию", page_url(study.CONTROL))
    try:
        pointers = (root / "comparison.json", root / "progress.json")
        versions = tuple(path.stat().st_mtime_ns for path in pointers)
        info, rows = study.read_report(root)
        progress = runner.read_json(root / "progress.json")
        if progress["study_sha256"] != info["study_sha256"]:
            raise ValueError("Отчёт и статус относятся к разным исследованиям.")
        ranked = study.compare_rows(rows)
        if progress["phase"] not in ("complete", "failed"):
            refresh_on_change(pointers, versions)
    except (OSError, ValueError, KeyError) as exc:
        st.error(f"Не удалось проверить результаты эксперимента: {exc}")
        return
    st.caption(
        "Ноябрь 2025 — октябрь 2026 · 5 212 пар · семь бирж · пустой старт · без риск-менеджмента."
    )
    st.write(PHASES[progress["phase"]])
    if progress["phase"] == "failed":
        st.error(progress["error"])
    st.caption(
        "Для проверки цели годовой результат закрытий после обеих комиссий делится на 12 "
        "и на годовой пик spent того же порядка цен. Цель — минимум 10% в каждом порядке."
    )
    best = ranked[0]
    hits = sum(r["target"] for r in ranked)
    st.markdown(f"**Сравнено конфигураций: {len(rows)}. Достигли цели: {hits}.**")
    if best["worst"] is not None:
        value = f"{float(best['worst']):.4f}".replace(".", ",")
        st.write(f"Лидер по меньшему результату двух порядков — {best['id']}, {value}%.")
        if not hits:
            gap = f"{float(10 - best['worst']):.4f}".replace(".", ",")
            st.write(f"До цели в этом порядке осталось {gap} п. п.")
    if info["phase"] == "baseline":
        st.caption("Пока показаны три варианта, уже проверенные в исходном годовом прогоне.")
    params = {c["id"]: c for c in study.configurations() + study.configurations(True)}
    table = []
    if units == "usdt":
        st.caption(
            "В таблице показан реализованный PnL в USDT. "
            "Порядок строк и достижение цели определяются процентом от пика spent."
        )
    else:
        st.caption(
            "Среднемесячный реализованный PnL указан в процентах от пика spent. "
            "Разница с контролем — в п. п."
        )
    for r in ranked:
        cfg = params[r["id"]]
        row: dict[str, Any] = {
            "Конфигурация": r["id"],
            "Шаг, %": float(cfg["step_pct"]),
            "TP монеты, %": float(cfg["tp_pct"]),
        }
        for n, order in enumerate(study.ORDERS):
            name = order.upper()
            if units == "usdt":
                path = r["paths"][order]
                monthly = annual_rp_per_month(path, units)
                control = annual_rp_per_month(rows[study.CONTROL][order], units)
                if monthly is None or control is None:
                    raise ValueError("В отчёте отсутствует денежный результат закрытий.")
                for field, label in (
                    ("rp", "Реализованный PnL за год"),
                    ("spent_max", "Пик spent"),
                ):
                    row[f"{label}, USDT · {name}"] = float(Fraction(path[field]))
                row[f"Среднемесячный реализованный PnL, USDT · {name}"] = float(monthly)
                row[f"К контролю, USDT · {name}"] = float(monthly - control)
            else:
                for field, label in (
                    ("rates", "Среднемесячный реализованный PnL, %"),
                    ("deltas", "К контролю, п. п."),
                ):
                    val = r[field][n]
                    row[f"{label} · {name}"] = float(val) if val is not None else None
        row["Цель в обоих порядках"] = r["target"]
        table.append(row)
    st.dataframe(pd.DataFrame(table), hide_index=True, width="stretch")
