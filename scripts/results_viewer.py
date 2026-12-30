"""Compact Streamlit viewer for one completed binary GRID research run."""

from __future__ import annotations

import os
import time
import zlib
from contextlib import closing
from fractions import Fraction
from html import escape
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlencode

import pandas as pd  # type: ignore[import-untyped]
import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st

# Concurrent tabs can evict each other's modules during a Streamlit hot reload.
# Retry only bootstrap imports once, before any UI or data processing starts.
for _attempt in range(2):
    try:
        from scripts import research_sweep as runner
        from scripts import results_charts as plots
        from scripts import results_shortlist as shortlist
        from scripts import results_viewer_data as data
        from scripts import results_viewer_jobs as jobs

        break
    except (ImportError, KeyError, AttributeError):
        if _attempt:
            raise
        time.sleep(0.5)

DEFAULT_PUBLICATION = Path(
    "/opt/grid-runs/results-viewer-ssh/flat-hour-20261122-0435/final-publication.json"
)
INTEGER_COLUMNS = frozenset(
    {
        "ordinal",
        "rank",
        "positive_months",
        "hit_months",
        "buy_count",
        "sell_count",
        "winning_closures",
        "losing_closures",
        "breakeven_closures",
        "sample_months",
        "global_exits",
        "exchange_exits",
        "full_months",
        "median_pnl_months",
        "median_pnl_missing_months",
        "positive_pnl_months",
        "negative_pnl_months",
        "median_dd_months",
        "median_dd_missing_months",
    }
)
ARCHIVE_RATIOS = (
    "return_pct",
    "median_monthly_pnl_pct",
    "max_drawdown_pct",
    "median_monthly_drawdown_pct",
    "sharpe",
    "sortino",
    "sharpe_status",
    "sortino_status",
)
MAIN_COLUMNS = (
    "id",
    "step_pct",
    "tp_pct",
    "exchange_tp_pct",
    "global_tp_pct",
    "buy_floor_pct",
    *ARCHIVE_RATIOS,
)
MAIN_DEFAULT_COLUMNS = MAIN_COLUMNS[:10]
MAIN_TABLE_ROW_HEIGHT = 35
MAIN_TABLE_DOUBLE_CLICK_JS = """
export default function(component) {
  const {data, setTriggerValue} = component;
  const allowed = new Set(data.config_ids);
  function openRow(event) {
    const table = event.target.closest?.('.st-key-main_results_table');
    if (!table) return;
    const canvas = table.querySelector('canvas[data-testid="data-grid-canvas"]');
    const header = table.querySelector('.dvn-underlay > canvas:not([data-testid])');
    const scroller = table.querySelector('.dvn-scroller');
    if (!canvas || !header || !scroller) return;
    const bounds = canvas.getBoundingClientRect();
    const top = bounds.top + header.getBoundingClientRect().height;
    if (event.clientY < top || event.clientY >= bounds.bottom ||
        event.clientX < bounds.left || event.clientX >= bounds.right) return;
    const rowIndex = Math.floor((event.clientY - top + scroller.scrollTop) / data.row_height);
    if (rowIndex < 0 || rowIndex >= data.config_ids.length) return;
    // The native grid's accessibility rows follow its own header sorting and scroll.
    // Resolve the actual displayed ID; never reuse a selection from an earlier click.
    const row = canvas.querySelector(`tbody tr[aria-rowindex="${rowIndex + 2}"]`);
    if (!row) return;
    const configId = Array.from(row.querySelectorAll('td'))
      .map(cell => cell.textContent).find(value => allowed.has(value));
    if (configId) setTriggerValue('open_config_id', configId);
    else setTriggerValue('missing_config_id', true);
  }
  document.addEventListener('dblclick', openRow);
  return () => document.removeEventListener('dblclick', openRow);
}
"""
MAIN_TABLE_DOUBLE_CLICK = st.components.v2.component(
    "grid_native_table_double_click_v1", js=MAIN_TABLE_DOUBLE_CLICK_JS
)
METHODS = """
**Общий PnL** показывает изменение Equity после комиссий с учётом открытых позиций.
Для расчёта процента делим его на максимальную одновременную стоимость открытых
покупок (пик spent) и умножаем на 100. Месячный процент использует
PnL и пик spent того же месяца. Накопленный процент в месячной таблице использует
PnL и пик spent с начала истории по конец месяца. Стартовый депозит не задавался.
При нулевом пике процент не определён.

**Максимальная просадка, %** показывает наибольшее отставание общего PnL от его
исторического максимума относительно пика spent за рассматриваемый период.
Для месячной просадки исторический максимум PnL переносится между месяцами.
Подробный расчёт учитывает все точки O/H/L/C и общие продажи до сокращения графика.
На подробных траекториях для PnL, spent и текущей просадки используется одна база —
пик spent за всю историю выбранного портфеля или биржи.

**Медианы** используют полные календарные месяцы UTC с определённым значением
показателя. Каждый месяц имеет одинаковый вес. При чётном числе месяцев берём
среднее двух центральных значений. Медианы охватывают всю историю выбранной области.
Месячные просадки появляются после подробного расчёта конфигурации.

**Sharpe и Sortino** используют месячные изменения общего PnL за полные месяцы UTC.
Для Sharpe среднее делится на выборочное стандартное отклонение. Для Sortino
среднее делится на корень из суммы квадратов отрицательных изменений, поделённой
на число всех месяцев выборки. Годовой множитель — √12, безрисковая ставка
и целевая доходность — ноль. В месячных строках коэффициенты накоплены до конца
выбранного месяца. Для расчёта необходимы минимум два полных месяца и ненулевой
знаменатель.
"""


@st.cache_resource(max_entries=2, show_spinner="Проверяем опубликованные результаты…")
def archive(path: str, identity: Any) -> data.Archive:
    return data.open_archive(Path(path))


@st.cache_data(max_entries=6, show_spinner="Читаем результаты конфигураций…")
def view(path: str, identity: Any, venue: str, period: str) -> list[data.Row]:
    rows = data.read_rows(archive(path, identity), venue, period)
    medians = median_index(path, identity)
    for row in rows:
        row.update(medians[str(row["id"])][venue])
    return rows


@st.cache_resource(max_entries=2, show_spinner="Читаем медианы полных месяцев…")
def median_index(path: str, identity: Any) -> data.MedianIndex:
    saved = archive(path, identity)
    cache = os.environ.get("GRID_RESULTS_MEDIANS")
    return data.load_medians(saved, Path(cache)) if cache else data.build_medians(saved)


@st.cache_data(max_entries=8, show_spinner="Читаем выбранную конфигурацию…")
def configuration(
    path: str, identity: Any, config_id: str
) -> tuple[list[data.Row], dict[str, list[data.Row]]]:
    return data.read_configuration(archive(path, identity), config_id)


def dataframe(
    rows: list[data.Row], columns: list[str], fields: dict[str, data.Column] = data.BY_KEY
) -> pd.DataFrame:
    display: dict[str, Any] = {}
    for key in columns:
        spec = fields[key]
        values = [row.get(key) for row in rows]
        if key in ("exchange_tp_pct", "global_tp_pct") and (
            fields is data.BY_KEY or fields is shortlist.BY_KEY
        ):
            display[key] = ["выкл." if value is None else f"{float(value):g}%" for value in values]
        elif spec.kind == "number":
            display[key] = pd.array(
                [None if value is None else float(value) for value in values],
                dtype="Int64" if key in INTEGER_COLUMNS else "Float64",
            )
        elif spec.kind == "date":
            display[key] = pd.to_datetime(values, unit="ms", utc=True).tz_convert("Europe/Moscow")
        else:
            display[key] = values
    return pd.DataFrame(display)


def column_config(
    columns: list[str], fields: dict[str, data.Column] = data.BY_KEY
) -> dict[str, Any]:
    config: dict[str, Any] = {}
    for key in columns:
        spec = fields[key]
        if key in ("exchange_tp_pct", "global_tp_pct") and (
            fields is data.BY_KEY or fields is shortlist.BY_KEY
        ):
            config[key] = st.column_config.TextColumn(spec.label)
        elif spec.kind == "number":
            config[key] = st.column_config.NumberColumn(
                spec.label,
                format="%.0f%%"
                if key == "buy_floor_pct" and fields is data.BY_KEY
                else ("%.0f" if key in INTEGER_COLUMNS else "%.6f"),
            )
        elif spec.kind == "date":
            config[key] = st.column_config.DatetimeColumn(spec.label, format="DD.MM.YYYY HH:mm")
        else:
            config[key] = st.column_config.TextColumn(spec.label)
    return config


def monthly_chart(
    rows: list[data.Row], keys: tuple[str, ...], title: str, *, bars: bool = False
) -> go.Figure:
    months = [str(row["month"]) for row in rows]
    fig = plots.figure(height=320, x_title="Месяц (UTC)", title=title)
    fig.update_xaxes(type="category", categoryorder="array", categoryarray=months, tickangle=-45)
    for key in keys:
        exact = [Fraction(v) if (v := row.get(key)) is not None else None for row in rows]
        plots.add_series(
            fig,
            months,
            [float(v) if v is not None else None for v in exact],
            name=data.BY_KEY[key].label,
            kind="bar" if bars else "line",
            exact=exact,
            labels=months,
            showlegend=len(keys) > 1,
        )
        if bars:
            colors = ["#c74343" if v is not None and v < 0 else "#17875d" for v in exact]
            fig.update_traces(
                marker_color=colors, selector={"type": "bar", "name": data.BY_KEY[key].label}
            )
    return fig


def open_double_clicked_configuration(
    config_id: object, rows: list[data.Row], venue: str, period: str | None = None
) -> bool:
    if type(config_id) is not str or config_id not in {str(row["id"]) for row in rows}:
        return False
    if period is None:
        st.session_state["detail_scope"] = venue
        st.query_params["config"] = config_id
    else:
        context = {
            key: st.query_params[key]
            for key in ("group", "order", "units")
            if key in st.query_params
        }
        st.query_params.from_dict(
            {**context, "config": config_id, "scope": venue, "period": period}
        )
    return True


def metric_text(value: data.Scalar, suffix: str = "") -> str:
    return "Недоступно" if value is None else f"{float(value):,.4f}{suffix}"


def show_leader_shortcut(row: data.Row, key: str) -> None:
    del key
    st.link_button(f"Подробнее: {row['id']}", f"?config={row['id']}")


def show_medians(row: data.Row) -> None:
    columns = st.columns(2)
    for container, key in zip(
        columns,
        (
            "median_monthly_pnl_pct",
            "median_monthly_drawdown_pct",
        ),
        strict=True,
    ):
        value = metric_text(row[key], " %")
        if key == "median_monthly_drawdown_pct" and row[key] is None:
            value = str(row["median_drawdown_status"])
        container.metric(data.BY_KEY[key].label, value)
    st.caption(
        f"Полных месяцев UTC: {row['full_months']}. "
        f"PnL: учтено {row['median_pnl_months']}, пропущено {row['median_pnl_missing_months']}. "
        + (
            f"Просадка: учтено {row['median_dd_months']}, "
            f"пропущено {row['median_dd_missing_months']}."
            if row.get("median_dd_months") is not None
            else "Просадка: ещё не рассчитано."
        )
    )


def detail_root() -> Path:
    return Path(os.environ.get("GRID_DETAIL_ROOT", str(jobs.DEFAULT_ROOT)))


def detail_stamp(job: Path) -> tuple[data.Stamp, ...]:
    saved = jobs.status(job)
    result = jobs._checked_attempt(job, saved["result_dir"])
    return tuple(
        data.stamp(path)
        for path in (
            job / "status.json",
            result / "receipt.json",
            result / "details.bin",
            result / "details.sqlite",
        )
    )


@st.cache_data(max_entries=8, show_spinner="Проверяем подробный расчёт…")
def detail_bundle(
    path: str, identity: Any, job_path: str, stamps: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    job = Path(job_path)
    receipt = jobs.verified_receipt(job, archive(path, identity))
    if receipt is None:
        raise ValueError("Подробный расчёт ещё не завершён")
    with closing(jobs.DetailCatalog(Path(receipt["result_dir"]))) as catalog:
        rows = list(catalog.rows("configuration"))
    if len(rows) != 1 or rows[0]["id"] != receipt["config_id"]:
        raise ValueError("Неверная конфигурация в подробностях")
    jobs.verify_drawdowns(rows[0])
    return rows[0], receipt


@st.cache_data(max_entries=16, show_spinner=False)
def detail_rows(result_dir: str, kind: str, scope: str | None, stamps: Any) -> list[dict[str, Any]]:
    with closing(jobs.DetailCatalog(Path(result_dir))) as catalog:
        return list(catalog.rows(kind, scope))


@st.cache_data(max_entries=6, show_spinner=False)
def completed_overlays(
    path: str, identity: Any, root_path: str, completed_stamp: Any, venue: str, period: str
) -> dict[str, data.Row]:
    saved = archive(path, identity)
    root = Path(root_path)
    completed = runner.read_json(root / "completed.json")
    result = {}
    for job_id, entry in completed.items():
        if entry["parent_hashes"] != list(saved.source_hashes):
            continue
        job = jobs._job(root, job_id)
        if job != jobs.job_for(root, saved, entry["config_id"]):
            continue
        raw, _ = detail_bundle(path, identity, str(job), detail_stamp(job))
        totals, months = configuration(path, identity, raw["id"])
        data.apply_drawdowns(totals, months, raw["detail"])
        row = totals[("total", *saved.venues).index(venue)]
        result[raw["id"]] = {
            key: value
            for key, value in row.items()
            if key.startswith("median_d") or key == "median_monthly_drawdown_pct"
        }
        if period != "overall":
            month = next((row for row in months[venue] if row["month"] == period), None)
            if month is None:
                raise ValueError("Месяц отсутствует в подробностях выбранной биржи")
            result[raw["id"]].update(
                {key: month[key] for key in ("max_drawdown", "max_drawdown_pct", "max_drawdown_ms")}
            )
    return result


def dismiss_detail_confirmation() -> None:
    st.session_state.pop("confirm_detail_intent", None)


@st.dialog("Запустить подробный бэктест?", on_dismiss=dismiss_detail_confirmation)
def confirm_detail(
    path: str, identity: Any, config_id: str, resume: bool = False, restart: bool = False
) -> None:
    saved = archive(path, identity)
    totals, _ = configuration(path, identity, config_id)
    params = totals[0]
    st.write(
        f"Конфигурация **{config_id}**: шаг {float(cast(Any, params['step_pct'])):g}%, "
        f"TP монеты {float(cast(Any, params['tp_pct'])):g}%."
    )
    common = dataframe([params], ["exchange_tp_pct", "global_tp_pct"]).iloc[0]
    st.write(f"TP биржи: {common['exchange_tp_pct']} · Глобальный TP: {common['global_tp_pct']}")
    st.write(f"Нижняя граница BUY: {float(cast(Any, params['buy_floor_pct'])):g}%")
    st.write(
        f"Все {saved.source_count:,} пар, {len(saved.venues)} бирж, вся исходная история. "
        "Будут рассчитаны месячные просадки, графики и итоги пар."
    )
    st.caption("Расчёт продолжится после закрытия браузера. Полный журнал сделок не сохраняется.")
    if restart:
        st.caption(
            "Новый расчёт с начала истории. Прежние попытки и контрольные точки сохраняются."
        )
    elif resume:
        st.caption(
            "Используем последнюю доступную совместимую контрольную точку; "
            "при её отсутствии начнём сначала."
        )
    st.caption("Биржи: " + ", ".join(venue.upper() for venue in saved.venues))
    st.caption(
        "История UTC: "
        + str(pd.to_datetime(params["start_ms"], unit="ms", utc=True))
        + " — "
        + str(pd.to_datetime(params["end_ms"], unit="ms", utc=True))
        + " (конец не включён)"
    )
    yes, no = st.columns(2)
    if yes.button("Да", type="primary", key="confirm_detail_yes"):
        try:
            jobs.submit(detail_root(), saved, config_id, resume=resume, restart=restart)
        except (OSError, ValueError) as error:
            st.error(str(error))
        else:
            dismiss_detail_confirmation()
            st.rerun()
    if no.button("Нет", key="confirm_detail_no"):
        dismiss_detail_confirmation()
        st.rerun()


def duration_text(seconds: Any) -> str:
    if seconds is None:
        return "Оценивается"
    minutes = max(0, int(seconds)) // 60
    return f"{minutes // 60} ч {minutes % 60:02d} мин"


@st.fragment(run_every=1)
def detail_progress(path: str, identity: Any, config_id: str) -> None:
    root = detail_root()
    if not (root / "worker.json").exists():
        st.info("Worker подробных расчётов ещё не настроен.")
        return
    try:
        job = jobs.job_for(root, archive(path, identity), config_id)
        current = jobs.progress(job)
    except (OSError, ValueError) as error:
        st.error(f"Не удалось прочитать состояние: {error}")
        return
    state = current["status"]
    labels = {
        "NOT_CALCULATED": "Ещё не рассчитано",
        "QUEUED": "Запуск принят",
        "RUNNING": "Выполняется",
        "STOPPING": "Сохраняем контрольную точку",
        "PAUSED": "Остановлено с сохранением",
        "INTERRUPTED": "Расчёт прерван",
        "COMPLETE": "Подробности рассчитаны и проверены",
        "FAILED": "Ошибка расчёта",
        "RESOURCE_LIMIT": "Достигнут предел ресурсов",
        "BLOCKED": "Запуск заблокирован",
    }
    st.write("**" + labels.get(state, state) + "**")
    if current.get("error"):
        st.error(current["error"])
    if state == "COMPLETE":
        marker = str(data.stamp(job / "status.json"))
        if st.session_state.get("detail_seen_" + config_id) != marker:
            st.session_state["detail_seen_" + config_id] = marker
            st.rerun()
        return
    if state in jobs.LIVE:
        observed = current.get("progress", {})
        stages = {
            "RUNNING": "Расчёт стратегии",
            "AUDITING": "Проверка источников",
            "VERIFYING": "Заключительная проверка и сверка",
            "CHECKPOINTING": "Сохранение контрольной точки",
            "RESTORING": "Восстановление",
            "PUBLISHING": "Проверка и сохранение бинарных подробностей",
        }
        st.caption(stages.get(observed.get("status"), "Подготовка / проверка источников"))
        processed, total = observed.get("processed_records", 0), observed.get("input_records", 0)
        if total:
            st.progress(
                min(1.0, processed / total),
                text=f"{processed:,} / {total:,} записей · {processed / total:.2%}",
            )
        elapsed = time.time() - current.get(
            "started_unix", current.get("created_unix", time.time())
        )
        left, center, right = st.columns(3)
        left.metric("Прошло", duration_text(elapsed))
        center.metric(
            "Осталось расчёта", duration_text(observed.get("estimated_replay_remaining_seconds"))
        )
        rate = observed.get("record_rate_per_second")
        right.metric("Записей / с", "Оценивается" if rate is None else f"{rate:,.0f}")
        if observed.get("last_ms"):
            st.caption(
                "История: "
                + str(
                    pd.to_datetime(observed["last_ms"], unit="ms", utc=True).tz_convert(
                        "Europe/Moscow"
                    )
                )
            )
        resource_keys = (
            ("rss_bytes", "RAM worker"),
            ("available_bytes", "Свободная RAM"),
            ("free_disk_bytes", "Свободный диск"),
            ("artifact_bytes", "Артефакты"),
        )
        st.caption(
            " · ".join(
                f"{label}: {observed[key] / 1024**3:.2f} GiB"
                for key, label in resource_keys
                if key in observed
            )
        )
        checkpoint = observed.get("latest_checkpoint_unix")
        st.caption(
            "Контрольная точка: "
            + (
                str(pd.to_datetime(checkpoint, unit="s", utc=True).tz_convert("Europe/Moscow"))
                if checkpoint
                else "пока не сохранена"
            )
        )
        if state != "STOPPING" and st.button("Остановить с сохранением", key="detail_stop"):
            jobs.stop(job)
            st.rerun(scope="fragment")
    else:
        resume = state != "NOT_CALCULATED"
        label = (
            "Рассчитать подробности и графики"
            if not resume
            else "Продолжить"
            if current.get("checkpoint_available")
            else "Повторить расчёт"
        )
        if st.button(label, type="primary", key="detail_start"):
            st.session_state["confirm_detail_intent"] = {"config_id": config_id, "resume": resume}
            st.rerun()
        if (
            resume
            and current.get("checkpoint_available")
            and st.button("Пересчитать с начала", key="detail_restart")
        ):
            st.session_state["confirm_detail_intent"] = {
                "config_id": config_id,
                "resume": True,
                "restart": True,
            }
            st.rerun()


def trajectory_chart(
    rows: list[dict[str, Any]], kind: str, title: str, peak_spent: Fraction
) -> go.Figure:
    records = []
    for row in rows:
        fields = (
            ("first_ms", 0, "first"),
            ("last_ms", 1, "last"),
            (kind + "_min_ms", 2 if kind == "pnl" else 4 if kind == "spent" else 6, "min"),
            (kind + "_max_ms", 3 if kind == "pnl" else 5 if kind == "spent" else 7, "max"),
        )
        for timestamp, order, suffix in fields:
            value = row["detail"]["dd_" + suffix] if kind == "dd" else row[kind + "_" + suffix]
            moment = (
                row["detail"][timestamp]
                if kind == "dd" and suffix in ("min", "max")
                else row[timestamp]
            )
            records.append(
                {
                    "time": moment,
                    "order": row["detail"]["orders"][order],
                    "value": 100 * Fraction(value) / peak_spent,
                }
            )
    points = pd.DataFrame(records).drop_duplicates("order").sort_values("order")
    points["time"] = pd.to_datetime(points["time"], unit="ms", utc=True)
    points["utc"] = points["time"].dt.strftime("%Y-%m-%d %H:%M:%S.%f").str[:-3]
    fig = plots.figure(height=340, title=title, y_title="Доля пика spent за всю историю, %")
    plots.add_series(
        fig,
        points["time"].tolist(),
        points["value"].astype(float).tolist(),
        name=title,
        exact=points["value"].tolist(),
        labels=points["utc"].tolist(),
        showlegend=False,
    )
    return fig


def configuration_body(path: str, identity: Any, config_id: str) -> None:
    try:
        overall, monthly = configuration(path, identity, config_id)
    except (OSError, ValueError, KeyError) as error:
        st.error(f"Не удалось прочитать конфигурацию: {error}")
        return
    detailed, receipt, stamps = None, None, None
    root = detail_root()
    if (root / "worker.json").exists():
        try:
            job = jobs.job_for(root, archive(path, identity), config_id)
            if jobs.status(job)["status"] == "COMPLETE":
                stamps = detail_stamp(job)
                detailed, receipt = detail_bundle(path, identity, str(job), stamps)
                data.apply_drawdowns(overall, monthly, detailed["detail"])
        except (OSError, ValueError, KeyError) as error:
            st.error(f"Подробности не прошли проверку: {error}")
    st.subheader(config_id)
    first = overall[0]
    params = dataframe(
        [first], ["step_pct", "tp_pct", "exchange_tp_pct", "global_tp_pct", "buy_floor_pct"]
    )
    st.caption(" · ".join(f"{data.BY_KEY[key].label}: {params.iloc[0][key]}" for key in params))
    with st.expander("Стратегия и правила"):
        st.write(
            f"Покупки идут минимальными допустимыми лотами пары. Шаг сетки — "
            f"{params.iloc[0]['step_pct']}%, нижняя граница — {params.iloc[0]['buy_floor_pct']}% "
            "от основы сетки. Лимит BUY округляется вниз до шага цены. Покупка "
            "исполняется по цене лимита, когда наблюдаемая цена опускается строго ниже."
        )
        st.write(
            f"После покупок движок заново считает среднюю цену всей позиции. "
            f"Цель продажи — на {params.iloc[0]['tp_pct']}% выше средней, с округлением вверх "
            "до шага цены. Если рынок поднимается строго выше цели, позиция продаётся целиком "
            "по цене лимита. Комиссия составляет 0,2% при покупке и 0,2% при продаже."
        )
        st.write(
            f"Биржевой TP — {params.iloc[0]['exchange_tp_pct']}. Глобальный TP — "
            f"{params.iloc[0]['global_tp_pct']}. После сделок отдельных монет движок "
            "проверяет включённые цели: сначала портфель, затем биржи. Цель достигнута, "
            "когда чистый результат цикла с учётом комиссии закрытия достигает заданной "
            "доли от пика spent этого цикла. Открытые остатки на конце истории "
            "оцениваются по последней цене."
        )
    venue = st.selectbox(
        "Детализация",
        tuple(monthly),
        key="detail_scope",
        format_func=lambda name: "Весь портфель" if name == "total" else name.upper(),
    )
    selected = overall[tuple(monthly).index(venue)]
    show_medians(selected)
    st.caption(f"Общий PnL / пик spent за всю историю {metric_text(selected['return_pct'], ' %')}.")
    detail_progress(path, identity, config_id)
    intent = st.session_state.get("confirm_detail_intent")
    if intent and intent["config_id"] == config_id:
        confirm_detail(path, identity, config_id, intent["resume"], intent.get("restart", False))
    month_tab, total_tab, pair_tab, method_tab = st.tabs(
        ["Месяцы и графики", "Итоги по биржам", "Итоги пар", "Расчёт показателей"]
    )
    with month_tab:
        rows = monthly[venue]
        if not rows:
            st.info("За выбранный период биржи нет месячных записей.")
        else:
            from scripts.results_shortlist_detail import equity_chart, equity_points

            points = equity_points(
                [{"month": record["month"], "net_usdt": record["total_pnl"]} for record in rows],
                dict(selected),
            )
            if points and any(value is not None for _, value in points):
                st.markdown("**Equity · накопленный чистый результат, %**")
                plots.draw_chart(equity_chart({"Архивный прогон": points}))
                st.caption(
                    "Старт — 0%. Каждая точка показывает накопленный результат с комиссиями "
                    "и переоценкой открытых позиций на последнее наблюдение месяца. База всех "
                    "точек — пик spent за историю выбранной биржи или портфеля."
                )
            else:
                st.caption("При нулевом пике spent процент для Equity не определён.")
            columns = [
                key
                for key in ("month", "cumulative_return_pct", *ARCHIVE_RATIOS, "complete_month")
                if key in rows[0]
            ]
            st.caption(
                f"{len(rows)} месяцев. Общий PnL показан в процентах от пика spent. "
                "Sharpe и Sortino накоплены до конца месяца. Неполные месяцы отмечены в таблице."
            )
            st.dataframe(
                dataframe(rows, columns),
                column_config=column_config(columns),
                hide_index=True,
                width="stretch",
                height=330,
                key="configuration_months",
            )
            charts: tuple[tuple[tuple[str, ...], str, bool], ...] = (
                (
                    ("cumulative_return_pct",),
                    "Общий PnL с начала периода / пик spent к концу месяца, %",
                    False,
                ),
                (("return_pct",), "Общий PnL за месяц / пик spent месяца, %", True),
                (("sharpe", "sortino"), "Накопленные Sharpe / Sortino", False),
            )
            if detailed is not None:
                charts += (
                    (("max_drawdown_pct",), "Месячная просадка / пик spent месяца, %", True),
                )
            for start in range(0, len(charts), 2):
                for container, (keys, title, bars) in zip(
                    st.columns(min(2, len(charts) - start)), charts[start : start + 2], strict=True
                ):
                    with container:
                        plots.draw_chart(monthly_chart(rows, keys, title, bars=bars))
            if receipt is not None:
                scope = "all" if venue == "total" else "venue:" + venue
                series = detail_rows(receipt["result_dir"], "series", scope, stamps)
                st.caption(
                    "Подробная траектория: начало, конец и экстремумы каждого интервала "
                    "в исходном порядке. Торговые расчёты и просадки используют все события."
                )
                peak = Fraction(cast(Any, selected["peak_spent"]))
                if series and peak == 0:
                    st.info("Пик spent равен нулю. Проценты для траектории не определены.")
                elif series:
                    for kind, title in (
                        ("pnl", "Общий PnL с начала периода"),
                        ("spent", "Стоимость открытых покупок — spent"),
                        ("dd", "Текущая просадка от исторического максимума PnL"),
                    ):
                        plots.draw_chart(trajectory_chart(series, kind, title, peak))
    with total_tab:
        columns = ["scope", *(key for key in ARCHIVE_RATIOS if key in first)]
        st.dataframe(
            dataframe(overall, columns),
            column_config=column_config(columns),
            hide_index=True,
            width="stretch",
            key="configuration_totals",
        )
    with method_tab:
        st.markdown(METHODS)
    with pair_tab:
        if receipt is None:
            st.info("Итоги всех пар появятся после подробного расчёта.")
        else:
            pairs = detail_rows(
                receipt["result_dir"], "pair", None if venue == "total" else venue, stamps
            )
            pair_rows = [
                data._row(dict(row, id=row["config_id"]), i) for i, row in enumerate(pairs)
            ]
            for row in pair_rows:
                # All markets have the same quote; retain the venue and base for identification.
                row["source_id"] = str(row["source_id"]).partition("/")[0]
            query = st.text_input("Найти пару", key="detail_pair_search").strip().casefold()
            pair_rows = [row for row in pair_rows if query in str(row["source_id"]).casefold()]
            columns = ["source_id", "return_pct", "max_drawdown_pct", "last_price_ms"]
            st.caption(
                f"Показано {len(pair_rows):,} из {len(pairs):,} пар. "
                "Заголовки столбцов поддерживают сортировку."
            )
            st.dataframe(
                dataframe(pair_rows, columns),
                column_config=column_config(columns),
                hide_index=True,
                width="stretch",
                height=520,
            )


def show_leaders(rows: list[data.Row]) -> None:
    ranked = [row for row in rows if row["return_pct"] is not None]
    if not ranked:
        st.info("Нет конфигураций с определённым PnL / пик spent за всю историю.")
        return
    # Archive rows are in canonical order, which also resolves exact ties.
    best = max(ranked, key=lambda row: cast(Fraction, row["return_pct"]))
    worst = min(ranked, key=lambda row: cast(Fraction, row["return_pct"]))
    for container, row, title in zip(
        st.columns(2), (best, worst), ("Максимальный PnL, %", "Минимальный PnL, %"), strict=True
    ):
        with container:
            st.metric(f"{title} · {row['id']}", metric_text(row["return_pct"], " %"))
            show_leader_shortcut(row, f"return_pct_leader_{title}_{row['id']}")
    st.caption(
        "Сравнение по общему PnL / пик spent портфеля за всю историю. "
        "Учитываются все конфигурации с определённым процентом."
    )


def show_median_pnl_leaders(rows: list[data.Row]) -> None:
    ranked = data.median_pnl_leaders(rows)
    if ranked is None:
        st.info("Нет конфигураций с месячным PnL % за каждый полный месяц UTC.")
        return
    best, worst, comparable_count = ranked
    for container, row, title in zip(
        st.columns(2),
        (best, worst),
        ("Наибольшая медиана месячного PnL", "Наименьшая медиана месячного PnL"),
        strict=True,
    ):
        with container:
            st.metric(
                f"{title} · {row['id']}",
                metric_text(row["median_monthly_pnl_pct"], " %"),
            )
            st.caption(
                f"Полных месяцев UTC: {row['full_months']}; "
                f"учтено {row['median_pnl_months']}, "
                f"пропущено {row['median_pnl_missing_months']}."
            )
            show_leader_shortcut(row, f"monthly_pnl_leader_{title}_{row['id']}")
    st.caption(
        f"Сравнение охватывает {comparable_count:,} из {len(rows):,} конфигураций: "
        "только те, где PnL % определён за каждый полный месяц UTC. "
        "Фильтры таблицы на этот выбор не влияют."
    )


def table_controls(
    rows: list[data.Row],
    fields: dict[str, data.Column],
    available: list[str],
    options: tuple[str, ...],
    defaults: tuple[str, ...],
) -> tuple[list[data.Row], list[str]]:
    def label(key: str) -> str:
        return fields[key].label

    # A connected session may still have filters or sorting from an older publication.
    if "selected_filters" in st.session_state:
        saved_filters = st.session_state["selected_filters"]
        retained = [key for key in saved_filters if key in available]
        if retained != saved_filters:
            st.session_state["selected_filters"] = retained
    if "sort_column" in st.session_state and st.session_state["sort_column"] not in available:
        st.session_state["sort_column"] = available[0]

    filters: list[tuple[str, str, data.Scalar, data.Scalar]] = []
    with st.sidebar:
        st.subheader("Фильтры")
        selected = st.multiselect(
            "Поля для фильтрации", available, format_func=label, key="selected_filters"
        )
        try:
            for key in selected:
                spec = fields[key]
                choices = data.TEXT_OPERATORS if spec.kind == "text" else data.OPERATORS
                op = st.selectbox(spec.label, choices, key="operator_" + key)
                if op in ("Нет значения", "Есть значение"):
                    filters.append((key, op, None, None))
                    continue
                text = st.text_input(
                    "Значение",
                    key="value_" + key,
                    placeholder="2024-01-01" if spec.kind == "date" else None,
                )
                upper = st.text_input("До", key="upper_" + key) if op == "Между" else ""
                if text.strip() and (op != "Между" or upper.strip()):
                    filters.append(
                        (
                            key,
                            op,
                            data.parse_value(text, spec),
                            data.parse_value(upper, spec) if op == "Между" else None,
                        )
                    )
            filtered = data.filter_rows(rows, filters)
        except (ValueError, TypeError) as error:
            st.error(str(error))
            st.stop()
        st.divider()
        sort_key = st.selectbox("Сортировать по", available, format_func=label, key="sort_column")
        descending = st.checkbox("По убыванию", value=False, key="sort_descending")
        visible_options = [key for key in options if key in available]
        if "visible_columns" in st.session_state:
            cleaned = [key for key in st.session_state["visible_columns"] if key in visible_options]
            if cleaned != st.session_state["visible_columns"]:
                st.session_state["visible_columns"] = cleaned or [
                    key for key in defaults if key in visible_options
                ]
            default_columns: list[str] | None = None
        else:
            default_columns = [key for key in defaults if key in visible_options]
        visible = st.multiselect(
            "Столбцы таблицы",
            visible_options,
            default=default_columns,
            format_func=label,
            key="visible_columns",
        )
    filtered = data.sort_rows(filtered, sort_key, descending)
    return filtered, visible


def show_grid(
    filtered: list[data.Row],
    visible: list[str],
    venue: str,
    fields: dict[str, data.Column] = data.BY_KEY,
    *,
    leader_id: str = "",
    control_id: str = "",
    period: str | None = None,
) -> None:
    # Keep the native grid, including header sorting, resizing, search and scrolling.
    # Its fixed ID column lets the double-click bridge follow browser-side sorting.
    table_columns = ["id", *(key for key in visible if key != "id")]
    settings = column_config(table_columns, fields)
    settings["id"] = st.column_config.TextColumn(data.BY_KEY["id"].label, pinned=True)
    if leader_id:
        settings["role"] = st.column_config.TextColumn(fields["role"].label, width=142)
    frame = dataframe(filtered, table_columns, fields)
    if leader_id and not frame.empty:

        def color_role(row: Any) -> list[str]:
            is_winner = row["id"] == leader_id
            is_control = row["id"] == control_id
            styles = []
            for column in row.index:
                if is_control and (not is_winner or column == "role"):
                    styles.append("background-color: #dbeafe; color: #173568")
                elif is_winner:
                    styles.append("background-color: #d1fae5; color: #124933")
                else:
                    styles.append("")
            return styles

        frame = frame.style.apply(color_role, axis=1)
    with st.container(key="main_results_table"):
        st.dataframe(
            frame,
            key="main_results_dataframe",
            column_config=settings,
            hide_index=True,
            width="stretch",
            height=(MAIN_TABLE_ROW_HEIGHT * (len(filtered) + 1) + 6) if leader_id else 640,
            row_height=MAIN_TABLE_ROW_HEIGHT,
            on_select="ignore",
        )
    event = MAIN_TABLE_DOUBLE_CLICK(
        key="main_results_table_double_click",
        data={
            "config_ids": [str(row["id"]) for row in filtered],
            "row_height": MAIN_TABLE_ROW_HEIGHT,
        },
        height=0,
        on_open_config_id_change=lambda: None,
        on_missing_config_id_change=lambda: None,
    )
    if event.missing_config_id:
        st.warning("Верните столбец «Конфигурация» в таблицу, чтобы открыть строку двойным кликом.")
    if event.open_config_id:
        if open_double_clicked_configuration(event.open_config_id, filtered, venue, period):
            st.rerun()
        st.warning("Строка изменилась после выбора. Повторите двойной клик.")


@st.cache_data(max_entries=2, show_spinner=False)
def read_shortlist(path: str, stamp: data.Stamp, sha256: str) -> dict[str, Any]:
    return shortlist.load(Path(path), sha256)


def save_shortlist_selection() -> None:
    st.query_params.from_dict(
        {
            "scope": st.session_state["shortlist_venue"],
            "period": st.session_state["shortlist_period"],
        }
    )


def shortlist_page(path: Path) -> None:
    from scripts.results_shortlist_detail import show_detail

    st.title("GRID — 10 лучших конфигураций")
    try:
        ranking_sha = os.environ["GRID_RESULTS_SHORTLIST_SHA256"]
        ranking = read_shortlist(str(path), data.stamp(path), ranking_sha)
    except (OSError, KeyError, TypeError, ValueError, zlib.error) as error:
        st.error(f"Не удалось открыть публикацию первой десятки: {error}")
        return
    calendar = ranking["rows"][0]["monthly"]
    venues = ["total", *sorted(set(calendar) - {"total"})]
    venue = st.query_params.get("scope", "total")
    period = st.query_params.get("period", "overall")
    selected = st.query_params.get("config")
    year_label = shortlist.period_label("overall", ranking["window"])
    choices = {"overall": year_label, "history": "Вся история"}
    if period in {r["month"] for r in calendar["total"]["olhc"]}:
        st.info(
            f"Ссылка на отдельный месяц открывает период «{year_label}». "
            "Месяцы показаны в карточке."
        )
        period = "overall"
        st.query_params.from_dict({**st.query_params.to_dict(), "period": period})
    if venue not in venues or period not in choices:
        st.warning("Выбранный период или биржа отсутствует в этой публикации.")
        st.link_button("Открыть опубликованный период", "./")
        return
    if selected:
        back = escape("?" + urlencode({"scope": venue, "period": period}), quote=True)
        st.html(f'<a href="{back}" target="_self">← К десятке</a>')
    else:
        for key, value in (("shortlist_venue", venue), ("shortlist_period", period)):
            if st.session_state.get(key) != value:
                st.session_state[key] = value
        left, right = st.columns(2)
        left.selectbox(
            "Результат",
            venues,
            key="shortlist_venue",
            on_change=save_shortlist_selection,
            format_func=lambda v: "Весь портфель" if v == "total" else v.upper(),
        )
        right.selectbox(
            "Период",
            list(choices),
            key="shortlist_period",
            on_change=save_shortlist_selection,
            format_func=choices.__getitem__,
        )
    report = ranking
    label = year_label
    if period == "history":
        history_path = os.environ.get("GRID_RESULTS_HISTORY")
        if not history_path:
            st.info("Итоги всей истории для этой десятки готовятся.")
            return
        try:
            report = read_shortlist(
                history_path,
                data.stamp(Path(history_path)),
                os.environ["GRID_RESULTS_HISTORY_SHA256"],
            )
            if report["ranking_publication_sha256"] != ranking_sha:
                raise ValueError("История относится к другой десятке конфигураций")
            first = pd.Timestamp(report["history_start_ms"], unit="ms", tz="UTC")
            last = pd.Timestamp(report["history_end_exclusive_ms"] - 1, unit="ms", tz="UTC")
            label = f"Вся история · {first:%d.%m.%Y} — {last:%d.%m.%Y}"
        except (OSError, KeyError, TypeError, ValueError, zlib.error) as error:
            st.error(f"Не удалось открыть всю историю: {error}")
            return
    profiles = {row["id"]: row for row in report["rows"]}
    if selected and selected not in profiles:
        st.warning("Эта конфигурация не входит в опубликованную десятку.")
        return
    control_id = ranking["control_id"]
    records = (profiles[selected] if selected else report["rows"][0])["monthly"][venue]["olhc"]
    if note := shortlist.coverage_note(records, "overall", report["window"]):
        st.info(note)
    if selected:
        show_detail(
            profiles[selected],
            control_id=control_id,
            scope=venue,
            period_label=label,
            start_label=shortlist.month_label(report["window"][0]),
            ranking_label=year_label.lower(),
        )
        return
    scope_name = "Весь портфель" if venue == "total" else venue.upper()
    st.caption(f"{scope_name} · {label} UTC · пустой старт")
    if not records:
        st.info("В выбранном периоде у этой биржи нет наблюдений.")
        return
    st.write(
        "Общий PnL показан в процентах от пика одновременно вложенных средств (spent) "
        "за выбранный период. Для месячной медианы у каждого месяца свой пик."
    )
    st.caption(
        "Доли прибыльных месяцев и месяцев выше +10% рассчитаны по полным месяцам "
        "выбранной области. Месяц засчитывается при выполнении условия в обоих порядках цен. "
        "Пустая ячейка означает, что показатель не определён."
    )
    st.caption(
        f"Места и отметка лидера — за {year_label.lower()}, по всему портфелю с пустого старта. "
        "Зелёный — лидер. Голубой — контроль."
    )
    leader_id = report["rows"][0]["id"]
    if control_id not in profiles:
        st.caption(f"Контроль занимает место {report['control_rank']} в общем рейтинге.")
    rows = shortlist.table_rows(report, venue, "overall")
    columns = tuple(shortlist.BY_KEY)
    filtered, visible = table_controls(rows, shortlist.BY_KEY, list(columns), columns, columns[:9])
    st.caption(
        f"Показано {len(filtered)} из 10. Двойной клик открывает карточку за выбранный период."
    )
    if not visible:
        st.info("Выберите столбцы таблицы в боковой панели.")
        return
    # Keep the role column visible even if all optional columns are hidden.
    visible = list(dict.fromkeys(["role", *visible]))
    show_grid(
        filtered,
        visible,
        venue,
        shortlist.BY_KEY,
        leader_id=leader_id,
        control_id=control_id,
        period=period,
    )


@st.cache_resource(max_entries=1, show_spinner="Проверяем публикацию…")
def accounting_publication(
    path: str, stamp: tuple[data.Stamp, data.Stamp], checksum: str | None = None
) -> Any:
    from scripts.results_accounting import Publication, open_publication, verified

    publication = Path(path)
    if checksum is not None:
        return Publication(verified(publication, checksum))
    return open_publication(publication)


@st.cache_resource(max_entries=1, show_spinner="Читаем финансовые итоги…")
def accounting_rows(
    path: str,
    stamp: tuple[data.Stamp, data.Stamp],
    profit_stamps: tuple[int, ...],
    matrix_peak_jobs: tuple[str, ...],
    group: str,
    period: str,
    order: str,
    scope: str,
    units: str,
) -> list[data.Row]:
    from scripts.results_accounting import (
        base_free_peak,
        base_free_peaks,
        display_rows,
        window_months,
    )
    from scripts.results_accounting_view import table_row

    pub = accounting_publication(path, stamp)
    months = window_months(*pub.manifest["window_utc_ms"][period])
    rows: list[data.Row] = []
    for source_group in ("matrix", "shortlist") if group == "all" else (group,):
        if source_group == "shortlist":
            peaks = base_free_peaks(pub, period, order, scope)
        else:
            peaks = {
                cid: peak
                for cid in matrix_peak_jobs
                if (peak := base_free_peak(pub, source_group, period, order, scope, cid))
                is not None
            }
        rows.extend(
            table_row(row, units, peaks.get(row["config_id"]), months=months)
            for row in display_rows(pub, source_group, period, order, scope)
        )
    return rows


@st.cache_data(show_spinner=False, max_entries=24)
def limit_shortlist(path: str, sha256: str, period: str, scope: str) -> dict[str, Any]:
    from scripts.results_accounting import Publication, verified

    return Publication(verified(Path(path), sha256)).shortlist_report(period, scope)


def accounting_card(
    pub: Any,
    *,
    group: str,
    period: str,
    scope: str,
    order: str,
    units: str,
    cid: str,
    report: dict[str, Any] | None = None,
    show_rp: bool = True,
) -> None:
    from scripts import results_accounting
    from scripts import results_accounting_view as av
    from scripts.results_shortlist_detail import comparative_summary
    from scripts.results_shortlist_strategy import strategy_rules

    limit_orders = pub.manifest.get("execution_model") == "limit_orders_v1"
    fields = av.fields(units)
    profile = None
    parameters = pub.manifest.get("leader_parameters")
    try:
        raw = results_accounting.display_row(pub, group, period, order, scope, cid)
    except (KeyError, ValueError):
        st.error("Этой конфигурации нет в выбранном наборе.")
        return
    st.subheader(f"Конфигурация {cid}")
    if show_rp:
        from scripts.results_rp_cards import hourly_panel

        hourly_panel(pub, group, period, order, scope, cid)
    if report is not None:
        profile = next(p for p in report["rows"] if p["id"] == cid)
        if profile["bindings"][order]["trade_hash"] != raw["trade_hash"]:
            raise ValueError("Сделки опубликованной десятки и карточки различаются.")
        st.caption(f"Место {profile['rank']} в годовой десятке портфеля")
        parameters = profile["parameters"]
    elif parameters is not None and parameters.get("id") != cid:
        raise ValueError("Описание стратегии привязано к другой конфигурации.")
    if limit_orders:
        st.caption(f"Открытых позиций на конец периода · {raw['open_positions']}")
        st.caption(
            "При общем TP выставляется фиксированный LIMIT SELL. До исполнения монеты "
            "остаются в позиции. При замене SELL монеты освобождаются после отмены "
            "и переходят в used после принятия нового ордера."
        )
    months = results_accounting.window_months(*pub.manifest["window_utc_ms"][period])
    projected = av.table_row(raw, units, months=months)
    detail_cols = [
        k
        for k in dict.fromkeys([*av.profit_columns(units), *fields])
        if k != "id" and k not in av.BALANCE_COLUMNS and (k != "profit_30d" or units == "usdt")
    ]
    if raw.get("profit_closed") is None:
        st.caption(
            "Сумма прибыльных закрытий RP не подтверждена в архиве. Поля RP оставлены пустыми."
        )
    st.dataframe(
        dataframe([projected], detail_cols, fields),
        column_config=column_config(detail_cols, fields),
        hide_index=True,
        width="stretch",
    )
    lo, hi = int(raw["start_ms"]), int(raw["end_ms"])
    if lo < hi:
        obs_start, obs_end = pd.to_datetime([lo, hi - 1], unit="ms", utc=True)
        st.caption(
            f"Доступные наблюдения · {obs_start:%d.%m.%Y %H:%M} — {obs_end:%d.%m.%Y %H:%M} UTC"
        )
    for denom, label in (
        ("spent_max", "Пик spent равен"),
        ("spent_median", "Медиана spent равна"),
        ("spent_mean", "Средний spent равен"),
    ):
        if raw.get(denom) is not None and not Fraction(raw[denom]):
            st.caption(f"{label} нулю. Проценты от этой базы не определены.")
    primary_charts = st.container()
    free_peak = results_accounting.base_free_peak(pub, group, period, order, scope, cid)
    av.spot_balance_table(raw, units, free_peak)
    av.financial_charts(pub, group, period, order, scope, cid, raw, units, primary=primary_charts)
    if pub.manifest.get("leader_parameters"):
        from scripts.results_gallery_view import venue_table

        st.subheader("Биржи и TP", anchor="execution")
        venue_table(
            {v: pub.row(group, period, order, v, cid) for v in pub.manifest["venues"]}, units
        )
    st.subheader("Стратегия", anchor="strategy")
    if parameters is not None:
        with st.expander("Стратегия и правила"):
            if pub.manifest.get("entry_model") == "immediate_seed_limit_v1":
                rules = strategy_rules(parameters, limit_orders=True, immediate_seed=True)
            elif pub.manifest.get("crossing_policy") == "distinct_float32":
                rules = strategy_rules(parameters, limit_orders=True, strict_crossing=True)
            elif limit_orders:
                rules = strategy_rules(parameters, limit_orders=True)
            else:
                rules = strategy_rules(parameters)
            for title, body in rules:
                st.markdown(f"**{title}**\n\n{body}")
    else:
        st.caption(
            "Минимальный лот пары. Комиссия каждой стороны — 0,2%. После обычных "
            "сделок проверяются глобальный и биржевые TP."
        )
    if profile is not None:
        with st.expander("Итоги десятки для обоих порядков цен"):
            st.dataframe(
                comparative_summary(profile, scope, units), hide_index=True, width="stretch"
            )
            st.caption(
                "Средняя и медианная доходность рассчитаны по полным месяцам UTC с "
                "определённым процентом. Доля учтённых месяцев — от всех полных месяцев."
            )


def accounting_leader_page(pub: Any, initial_order: str = "ohlc") -> None:
    from scripts.results_accounting import annual_rp_per_month
    from scripts.results_shortlist_detail import ORDERS
    from scripts.results_viewer_units import choose_units

    group, period = "shortlist", "overall"
    cid = pub.manifest["leader_parameters"]["id"]
    if list(pub.ordinals[group]) != [cid]:
        raise ValueError("Главная карточка должна содержать одну заявленную конфигурацию.")
    first, end = map(int, pub.manifest["window_utc_ms"][period])
    start_day = pd.Timestamp(first, unit="ms", tz="UTC")
    last_day = pd.Timestamp(end - 1, unit="ms", tz="UTC")
    st.title("GRID — результаты бэктеста")
    st.caption(
        f"{start_day:%d.%m.%Y} — {last_day:%d.%m.%Y} UTC · "
        "Строгое пересечение LIMIT-цены · пустой старт"
    )
    if pub.manifest.get("entry_model") == "immediate_seed_limit_v1":
        st.caption(
            f"Исходная конфигурация {cid} · {pub.manifest['source_count']:,} пар · "
            f"{len(pub.manifest['venues'])} бирж · риск-менеджмент отключён".replace(",", " ")
        )
    scopes = {"total": "Весь портфель", **{v: v.upper() for v in pub.manifest["venues"]}}
    orders = ("ohlc", "olhc")
    scope_col, order_col, units_col = st.columns(3)
    scope = scope_col.selectbox("Результат", list(scopes), format_func=scopes.__getitem__)
    order = order_col.selectbox(
        "Порядок цен", orders, index=orders.index(initial_order), format_func=ORDERS.__getitem__
    )
    with units_col:
        units = choose_units()

    from scripts.build_results_gallery import holding_stats
    from scripts.results_gallery_view import nav, order_summary
    from scripts.results_rp_cards import hourly_panel

    hourly_panel(pub, group, period, order, scope, cid)
    nav()
    rows = {o: dict(pub.row(group, period, o, scope, cid)) for o in orders}
    for row in rows.values():
        row.update(holding_stats(row))
        row["monthly_rp_usdt"] = annual_rp_per_month(row, "usdt")
        row["monthly_rp_pct"] = annual_rp_per_month(row)
    order_summary(rows, units, scope, annual_control=True)
    st.caption(
        "Среднемесячный реализованный PnL учитывает все 12 месяцев. "
        "Просадка показывает наибольшее падение общего PnL от предыдущего максимума."
    )

    accounting_card(
        pub,
        group=group,
        period=period,
        scope=scope,
        order=order,
        units=units,
        cid=cid,
        show_rp=False,
    )


def accounting_page(path: Path) -> None:
    from scripts import results_accounting
    from scripts import results_accounting_view as av
    from scripts.results_shortlist_detail import ORDERS

    # A source reload may leave instances of the previous reader in Streamlit's resource cache.
    stamp = (data.stamp(path), data.stamp(Path(results_accounting.__file__)))
    pub = accounting_publication(str(path), stamp)
    manifest = pub.manifest
    limit_orders = manifest.get("execution_model") == "limit_orders_v1"
    scopes = {"total": "Весь портфель", **{v: v.upper() for v in manifest["venues"]}}
    options = {
        "group": av.GROUPS,
        "period": av.PERIODS,
        "scope": scopes,
        "order": ORDERS,
        "units": av.UNITS,
    }
    selection = {k: st.query_params.get(k, next(iter(v))) for k, v in options.items()}
    group = selection["group"]
    cid = st.query_params.get("config")
    if cid and group == "all":
        group = "shortlist" if cid in pub.ordinals["shortlist"] else "matrix"
    if "order" not in st.query_params and group != "shortlist":
        selection["order"] = "ohlc"
    if any(value not in options[k] for k, value in selection.items()):
        st.error("Ссылка содержит неизвестную область, период или сценарий.")
        st.link_button("Открыть таблицу", "./")
        return
    period, scope, order, units = (selection[k] for k in ("period", "scope", "order", "units"))
    st.title("GRID — результаты бэктеста")
    if cid:
        if os.environ.get("GRID_RESULTS_HOME"):
            st.html(f'<a href="./?units={units}" target="_self">← На главную</a>')
        else:
            back = escape("?" + urlencode(selection), quote=True)
            st.html(f'<a href="{back}" target="_self">← К таблице</a>')

    def select() -> None:
        updated = {**selection, **{k: st.session_state["acc_" + k] for k in active}}
        if updated["group"] != selection["group"]:
            updated["order"] = "olhc" if updated["group"] == "shortlist" else "ohlc"
        if cid:
            updated["config"] = cid
        st.query_params.from_dict(updated)

    active = ["units"] if cid else list(options)
    columns = st.columns(len(active))
    for column, name in zip(columns, active, strict=True):
        widget = "acc_" + name
        if st.session_state.get(widget) != selection[name]:
            st.session_state[widget] = selection[name]
        column.selectbox(
            {
                "group": "Конфигурации",
                "period": "Период",
                "scope": "Результат",
                "order": "Порядок цен",
                "units": "Единицы",
            }[name],
            list(options[name]),
            format_func=options[name].__getitem__,
            key=widget,
            on_change=select,
        )
    first, end = map(int, manifest["window_utc_ms"][period])
    start_day = pd.Timestamp(first, unit="ms", tz="UTC")
    last_day = pd.Timestamp(end - 1, unit="ms", tz="UTC")
    st.caption(
        f"{av.GROUPS[group]} · {scopes[scope]} · {start_day:%d.%m.%Y} — "
        f"{last_day:%d.%m.%Y} UTC · {ORDERS[order]} · пустой старт"
    )
    if limit_orders:
        st.caption(
            "Лимитные ордера · резерв по принятому количеству · "
            "исполнение общих TP после пересечения цены"
        )
    else:
        st.caption(
            "Архивная модель общего TP · при сигнале позиция закрывается по наблюдаемой цене."
        )
    fields = av.fields(units)
    report = None
    if group == "shortlist" and limit_orders:
        report = limit_shortlist(str(path), pub.sha256, period, scope)
    elif group == "shortlist":
        expected = manifest["history_sha256" if period == "history" else "shortlist_sha256"]
        env = "GRID_RESULTS_HISTORY" if period == "history" else "GRID_RESULTS_SHORTLIST"
        profile_path = Path(os.environ[env])
        report = read_shortlist(str(profile_path), data.stamp(profile_path), expected)
    if cid:
        accounting_card(
            pub,
            group=group,
            period=period,
            scope=scope,
            order=order,
            units=units,
            cid=cid,
            report=report,
        )
        return
    with st.expander("Состав портфеля и параметры исследования"):
        roster = pd.DataFrame(manifest["roster"])[
            ["venue", "symbol", "first_ms", "last_ms"]
        ].rename(
            columns={
                "venue": "Биржа",
                "symbol": "Пара",
                "first_ms": "Начало данных UTC",
                "last_ms": "Конец данных UTC",
            }
        )
        for k in ("Начало данных UTC", "Конец данных UTC"):
            roster[k] = pd.to_datetime(roster[k], unit="ms", utc=True)
        st.write(
            f"{len(roster)} пар на {len(scopes) - 1} биржах. Допущены проверенные пары с "
            "непрерывной минутной историей. Исключены пары с 60 последовательными "
            "минутами одинаковой цены O=H=L=C. Для каждой пары используется один снимок "
            "правил."
        )
        st.dataframe(roster, hide_index=True, width="stretch")
        if ranges := manifest.get("configuration_ranges"):
            st.write("Значения параметров матрицы")
            st.table(
                pd.DataFrame(
                    [
                        {
                            "Параметр": data.BY_KEY[
                                "buy_floor_pct" if k == "grid_depth_pct" else k
                            ].label,
                            "Значения": ", ".join(
                                ("−" if k == "grid_depth_pct" else "") + str(v) for v in values
                            ),
                        }
                        for k, values in ranges.items()
                    ]
                )
            )
    with st.expander("Как читать прибыль, spent и резерв"):
        st.write(
            "RP — сумма только прибыльных закрытий после комиссий покупки и продажи. "
            "Реализованный PnL включает также убытки от закрытий. "
            "При закрытиях на +10 и −4 после комиссий RP равен 10, а реализованный PnL равен 6. "
            "Общий PnL показывает изменение Equity с учётом открытых позиций."
        )
        st.write(
            "Для расчёта RP за 30 дней делим RP за период на его длительность в сутках "
            "и умножаем на 30. Среднемесячный реализованный PnL равен реализованному PnL "
            "за период, делённому на число календарных месяцев."
        )
        st.write(
            "Spent — закупочная стоимость открытых позиций без "
            "комиссий. Для среднего и медианы каждая минута, включая нулевые значения, "
            "имеет одинаковый вес. Пик учитывает все состояния, в том числе перед общей "
            "продажей."
        )
        st.write(
            "Расчётная потребность в капитале определяется отдельно по биржам задним "
            "числом. В quote_used учитывается ближайший активный BUY каждой пары по цене "
            "заявки. Количество монет под SELL оценивается по последней известной цене. "
            "Средства под биржевые и глобальный TP повторно не резервируются."
        )
    source_groups = ("matrix", "shortlist") if group == "all" else (group,)
    profit_stamps = tuple(
        results_accounting.profit_stamp(pub.sha256, g, period, order) for g in source_groups
    )
    jobs = (
        results_accounting.matrix_peak_jobs(pub, period, order) if "matrix" in source_groups else ()
    )
    rows = accounting_rows(
        str(path), stamp, profit_stamps, jobs, group, period, order, scope, units
    )
    lead = control = ""
    shortlist_columns = ["rank", "role", "hit_months_pct", "positive_months_pct"]
    balance_columns = ["equity", "max_drawdown", *av.BALANCE_COLUMNS]
    defaults = [*av.profit_columns(units), *balance_columns]
    if report is not None:
        summary = {r["id"]: r for r in shortlist.table_rows(report, scope, "overall")}
        if set(summary) != {r["id"] for r in rows}:
            raise ValueError("Состав новой публикации расходится с годовой десяткой.")
        # Keep the ten original rankings/comparative metrics without modifying shared cached rows.
        rows = [{**summary[r["id"]], **r} for r in rows]
        lead, control = report["rows"][0]["id"], report["control_id"]
        fields = {**shortlist.BY_KEY, **fields}
        defaults = [*shortlist_columns, *defaults]
    # Migrate automatic layouts (including sessions that switch between the matrix and shortlist).
    # Preserve the user's own selection of optional columns.
    old = ["rp", "monthly_rp", *av.RP_RATES, "spent_max", "spent_median", "spent_mean", "total_pnl"]
    previous = st.session_state.get("visible_columns")
    if previous is not None and "base_cost_free" in previous:
        previous = list(
            dict.fromkeys("base_cost_free_max" if k == "base_cost_free" else k for k in previous)
        )
        st.session_state["visible_columns"] = previous
    if previous is not None and previous != defaults:
        automatic = [
            prefix + old + tail
            for prefix in ([], ["rank", "role"])
            for tail in ([], ["equity", *av.BALANCE_COLUMNS])
        ]
        previous_balances = ["equity", "max_drawdown", "rp", *av.BALANCE_COLUMNS]
        for prefix in ([], shortlist_columns):
            automatic.append(prefix + previous_balances)
            for display_units in av.UNITS:
                automatic.append(prefix + av.profit_columns(display_units) + balance_columns)
        if previous in automatic:
            st.session_state["visible_columns"] = defaults
    all_cols = tuple(fields)
    optional_cols = tuple(k for k in all_cols if k != "monthly_rp")
    filtered, visible = table_controls(rows, fields, list(all_cols), optional_cols, tuple(defaults))
    st.caption(
        f"Показано {len(filtered):,} из {len(rows):,}. Двойной клик открывает карточку. "
        "Фильтры и сортировка в боковой панели применяются ко всему набору."
    )
    st.caption(
        "RP учитывает только прибыльные закрытия после обеих комиссий. "
        "Реализованный PnL учитывает и убыточные закрытия. "
        "Если в архиве нет подтверждённой суммы прибыльных закрытий, поля RP пусты. "
        "При нулевом знаменателе пустым остаётся соответствующий процент."
    )
    if units == "pct":
        st.caption(
            "Денежные показатели даны в процентах от пика spent за период. Для процентов "
            "RP за 30 дней и среднемесячного реализованного PnL знаменатель указан в заголовке."
        )
    # Paginate after exact sorting and filtering to bound browser memory for the full matrix.
    size = 250
    if len(filtered) > size:
        pages = (len(filtered) + size - 1) // size
        page_key = "accounting_table_page"
        if not 1 <= st.session_state.get(page_key, 1) <= pages:
            st.session_state[page_key] = 1
        page = int(st.number_input("Страница", 1, pages, step=1, key=page_key))
        filtered = filtered[(page - 1) * size : page * size]
    if lead:
        visible = list(dict.fromkeys(["role", *visible]))
    visible = ["monthly_rp", *visible]
    show_grid(filtered, visible, scope, fields, leader_id=lead, control_id=control, period=period)
    with st.expander("Что означают столбцы таблицы"):
        st.write(
            "Для цели +10% в месяц в десятке смотрите долю месяцев выше порога и долю "
            "прибыльных месяцев в обоих порядках цен. Вклад открытых позиций виден в "
            "общем PnL. Для base_cost_free показан максимум по всем часам выбранного периода."
            if report is not None
            else "Для оценки результата смотрите общий PnL и максимальную просадку. "
            "Доходность отдельных месяцев показана в карточке конфигурации. "
            "Максимум base_cost_free появляется после подробного расчёта конфигурации."
        )
        ordered = dict.fromkeys(["id", *visible, *fields])
        st.table(
            [{"Столбец": fields[k].label, "Когда смотреть": av.COLUMN_HELP[k]} for k in ordered]
        )


def main() -> None:
    st.set_option("client.disableDataExport", True)
    st.set_page_config(page_title="GRID — результаты", page_icon="📊", layout="wide")
    plots.auto_scale(key="grid_chart_scale")
    from scripts.s08_comparison import CONTROL, public_root

    if not _gallery_only() and (public_root() / "current.json").is_file():
        from scripts.s08_view import comparison_page, control_page

        st.navigation(
            [
                st.Page(home_page, title="GRID", default=True),
                st.Page(control_page, title=CONTROL, url_path=CONTROL),
                st.Page(
                    comparison_page, title="Сравнение вариантов", url_path=CONTROL + "-results"
                ),
            ],
            position="hidden",
        ).run()
    else:
        home_page()


def _gallery_only() -> bool:
    """A compact installation has no legacy matrix or separate control pages."""
    return bool(os.environ.get("GRID_RESULTS_GALLERY")) and not (
        os.environ.get("GRID_RESULTS_ACCOUNTING") or os.environ.get("GRID_RESULTS_HOME")
    )


def home_page() -> None:
    if (pointer := os.environ.get("GRID_RESULTS_GALLERY")) and (
        _gallery_only() or not st.query_params.get("config") or st.query_params.get("record")
    ):
        from scripts import results_gallery_view
        from scripts.s08_comparison import card_path, public_root

        def native_card(kind: str, order: str, source: str, digest: str) -> None:
            if kind == "s08":
                path, sha = card_path(public_root())
            elif kind == "leader":
                path = Path(os.environ["GRID_RESULTS_HOME"])
                sha = os.environ["GRID_RESULTS_HOME_SHA256"]
            else:
                raise ValueError("Неизвестная архивная карточка")
            if path != Path(source) or sha != digest:
                raise ValueError("Ссылка на часовую карточку относится к другой публикации")
            pub = accounting_publication(
                str(path), (data.stamp(path), data.stamp(Path(__file__))), digest
            )
            accounting_leader_page(pub, initial_order=order)

        try:
            results_gallery_view.page(Path(pointer), native_card)
        except (OSError, ValueError, TypeError, KeyError, zlib.error) as error:
            st.error(f"Не удалось прочитать архив результатов: {error}")
        return
    if home := os.environ.get("GRID_RESULTS_HOME"):
        from scripts import results_accounting

        try:
            stamp = (data.stamp(Path(home)), data.stamp(Path(results_accounting.__file__)))
            pub = accounting_publication(home, stamp, os.environ["GRID_RESULTS_HOME_SHA256"])
            cid = st.query_params.get("config")
            if not cid or cid == pub.manifest["leader_parameters"]["id"]:
                accounting_leader_page(pub)
                return
        except (OSError, ValueError, TypeError, KeyError, ZeroDivisionError, zlib.error) as error:
            st.error(f"Не удалось открыть проверенную главную карточку: {error}")
            return
    if accounting_path := os.environ.get("GRID_RESULTS_ACCOUNTING"):
        try:
            accounting_page(Path(accounting_path))
        except (OSError, ValueError, TypeError, KeyError, zlib.error) as error:
            st.error(f"Не удалось загрузить выбранные проверенные результаты: {error}")
        return
    if shortlist_path := os.environ.get("GRID_RESULTS_SHORTLIST"):
        shortlist_page(Path(shortlist_path))
        return
    st.title("GRID — результаты конфигураций")
    path = str(Path(os.environ.get("GRID_RESULTS_PUBLICATION", str(DEFAULT_PUBLICATION))).resolve())
    try:
        identity = (
            data.signature(Path(path)),
            data.stamp(Path(__file__)),
            data.stamp(Path(data.__file__)),
            data.stamp(Path(jobs.__file__)),
        )
        saved = archive(path, identity)
    except (OSError, ValueError, KeyError) as error:
        st.error(f"Не удалось открыть результаты: {error}")
        st.stop()
    st.caption(
        f"{len(saved.entries):,} конфигураций · {saved.source_count:,} пар · "
        f"{len(saved.venues)} бирж · исследовательская симуляция · полный прогон завершён"
    )
    st.caption(
        f"Источник: {saved.publication.parent.name} · SHA-256 исследования: "
        f"{saved.source_hashes[0]}"
    )
    if saved.flat_hour_study:
        st.info(
            "Исследование с часовым фильтром: исключены пары с 60 подряд минутами "
            "одинаковой цены O=H=L=C. Официальные архивы не проверялись; "
            "устаревшие цены на участках короче часа всё ещё возможны."
        )
    if selected_config := st.query_params.get("config"):
        st.link_button("← Все конфигурации", "./")
        if selected_config not in {row[1] for row in saved.entries}:
            st.error("Неизвестная конфигурация")
            return
        configuration_body(path, identity, selected_config)
        return
    try:
        portfolio_overall = view(path, identity, "total", "overall")
        show_leaders(portfolio_overall)
        show_median_pnl_leaders(portfolio_overall)
    except (OSError, ValueError, KeyError) as error:
        st.error(f"Не удалось прочитать итоги: {error}")
        st.stop()
    left, right = st.columns(2)
    venue = left.selectbox(
        "Результат",
        ("total", *saved.venues),
        format_func=lambda name: "Весь портфель" if name == "total" else name.upper(),
        key="selected_venue",
    )
    periods = ("overall", *saved.scope_months[venue])
    if st.session_state.get("selected_period") not in periods:
        st.session_state["selected_period"] = "overall"
    period = right.selectbox(
        "Период",
        periods,
        format_func=lambda name: "Вся история" if name == "overall" else name,
        key="selected_period",
    )
    try:
        rows = view(path, identity, venue, period)
        completed = detail_root() / "completed.json"
        if completed.exists():
            overlays = completed_overlays(
                path, identity, str(detail_root()), data.stamp(completed), venue, period
            )
            for row in rows:
                row.update(overlays.get(str(row["id"]), {}))
    except (OSError, ValueError, KeyError) as error:
        st.error(f"Не удалось прочитать таблицу: {error}")
        st.stop()
    available = [key for key in MAIN_COLUMNS if any(key in row for row in rows)]

    filtered, visible = table_controls(
        rows, data.BY_KEY, available, MAIN_COLUMNS, MAIN_DEFAULT_COLUMNS
    )
    st.caption(f"Показано {len(filtered):,} из {len(rows):,} конфигураций. Даты — по Москве.")
    st.caption(
        "Медианы — по полным месяцам UTC всей истории выбранного портфеля / биржи. "
        "Месячные просадки добавляются после подробного расчёта выбранной конфигурации."
    )
    if period != "overall":
        st.caption("Общий PnL, % — за выбранный месяц. Sharpe и Sortino накоплены до его конца.")
    if not visible:
        st.info("Выберите хотя бы один столбец в боковой панели.")
        return
    show_grid(filtered, visible, venue)
    st.caption(
        "Отображение округлено. Фильтры и сортировка в боковой панели используют точные значения."
    )
    st.caption(
        "Один клик выделяет ячейку; двойной клик по строке открывает итоги, месячную таблицу "
        "и графики конфигурации. Точная сортировка и фильтрация всех полей — в боковой панели."
    )
    with st.expander("Как считаются проценты, медианы, Sharpe и Sortino"):
        st.markdown(METHODS)


if __name__ == "__main__":
    main()
