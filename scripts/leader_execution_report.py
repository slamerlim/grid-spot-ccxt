"""Reports for five single strategies with preposted, reserved LIMIT grids."""

from __future__ import annotations

from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import METRICS
from scripts.run_global_tp_release import ORDERS, read_binary
from scripts.run_leader_execution import LEADERS as BASES
from scripts.stability_leader_report import _line, _num
from scripts.stability_metrics import _cover
from scripts.stability_minute_report import _fmt, _table
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]
Panel = dict[tuple[str, int, str], Row]
WINDOWS = tuple(product((12, 24), ORDERS))


def _rate(row: Row, omit_best: bool = False) -> F:
    rp = F(row["rp"]) - (F(row["best_day_rp"]) if omit_best else F())
    return 100 * rp / (int(row["months"]) * F(row["peak"]))


def compare_empty(rows: list[Row], destination: Path, *, corrected: bool = True) -> None:
    """Matched controls on the same sources, clocks and global TP policy."""
    by_key = {(r["base"], r["months"], r["order"], r["stage"]): r for r in rows}
    keys = [(b, m, o) for b in BASES for m, o in WINDOWS]
    modes = ("empty-reset", "prepost")
    require(
        len(by_key) == len(rows) and by_key.keys() == {(*k, s) for k in keys for s in modes},
        "incomplete or duplicate empty-reset comparison",
    )
    pairs = [(by_key[*k, modes[0]], by_key[*k, modes[1]]) for k in keys]
    for old, new in pairs:
        require(
            old["folder"] == new["folder"]
            and old["config_id"] == new["config_id"] + "-empty-reset"
            and new["config_id"] == BASES[new["base"]]
            and all(e["original"] > 0 for e in new["episodes"]),
            "unmatched control or empty exit",
        )
    changes = [_rate(b) - _rate(a) for a, b in pairs]
    lines = [
        "# Что меняется, когда пустой TP сохраняет сетку BUY",
        "",
        (
            "**BingX · исправленные правила.** Количество определяем по шагу и минимальной "
            "сумме заявки. Проверяем обе границы суммы для BUY и агрегированного SELL."
            if corrected
            else "**Архивная проверка.** Здесь ещё применялся устаревший минимум количества "
            "BingX. Часть исполнений превысила допустимую сумму. Этот расчёт служит контролем."
        ),
        "",
        "Пять одиночных стратегий, 5 212 пар, семь бирж. Каждый период начинается без позиций. "
        "За год взяты ноябрь 2025 — октябрь 2026, за два года — ноябрь 2024 — октябрь 2026. "
        "Время UTC. В обоих порядках цен лимитные заявки исполняются при строгом пересечении.",
        "",
        "В контроле достижение цели без позиций для нового выхода сбрасывало сетку BUY и "
        "базу расчёта следующего TP. В новом режиме сохраняются обе. Измерен суммарный эффект "
        "этого изменения. В обоих режимах отсутствие котировки не запрещает глобальный TP. "
        "Для проверки порога выручку по такой позиции принимаем равной нулю, сохраняем "
        "занятые средства и ждём свежей цены для выставления SELL.",
        "",
        f"Из 20 сравнений RP к пику spent вырос в **{sum(d > 0 for d in changes)}**, "
        f"снизился в **{sum(d < 0 for d in changes)}**, совпал в **{changes.count(F())}**. "
        "Год входит в двухлетний период. Два порядка цен используют одни свечи. "
        "Эти сравнения зависимы.",
        "",
        "## Минимальный средний месячный RP в двух порядках цен",
        "",
        "Стрелка показывает переход от контроля к новому режиму. Для достижения цели "
        "в каждом из четырёх сценариев требуется минимум 10% до округления. "
        "Охват нового режима показывает минимум сочетаний биржи и месяца с фактической сделкой "
        "среди месяцев с данными.",
    ]
    _table(lines, "Стратегия", "12 мес., %", "24 мес., %", "Все четыре, %", "Охват 12", "Охват 24")
    for base in BASES:
        cells = []
        for months in (12, 24, None):
            cells.append(
                " → ".join(
                    _num(
                        min(
                            _rate(by_key[base, m, o, s])
                            for m, o in WINDOWS
                            if not months or m == months
                        ),
                        3,
                    )
                    for s in modes
                )
            )
        lines.append(
            _line(
                base,
                *cells,
                *[_coverage([by_key[base, m, o, "prepost"] for o in ORDERS]) for m in (12, 24)],
            )
        )
    lines.extend(["", *[f"- **{b}** `{name}`" for b, name in BASES.items()]])
    for m in (12, 24):
        window = [(a, b) for a, b in pairs if b["months"] == m]
        lines += [
            "",
            f"## {m} месяцев",
            "",
            "Чистый RP закрытий после обеих комиссий делим на число месяцев и на максимальный "
            "одновременный spent. Суммы в USDT. Разницу в п. п. считаем до округления.",
        ]
        _table(lines, "Стратегия", "RP за период", "Пик spent", "RP в месяц, %", "Разница, п. п.")
        for a, b in window:
            lines.append(
                _line(
                    f"{b['base']} · {b['order'].upper()}",
                    *[f"{_num(a[x])} → {_num(b[x])}" for x in ("rp", "peak")],
                    f"{_num(_rate(a), 3)} → {_num(_rate(b), 3)}",
                    _num(_rate(b) - _rate(a), 3),
                )
            )
        lines += [
            "",
            "### Исполнение",
            "",
            "Пустые TP приведены только для контроля. В двух следующих столбцах считаются "
            "сигналы с позициями. Постановка и исполнение SELL могут происходить в разные дни. "
            "BUY и SELL считаются по фактическим исполнениям.",
        ]
        _table(lines, "Стратегия", "Пустые бирж. / глоб.", "Бирж. TP", "Глоб. TP", "BUY", "SELL")
        for a, b in window:
            counts = []
            for r in (a, b):
                exits = [e for e in r["episodes"] if e["original"]]
                glob = sum(e["scope"] == "total" for e in exits)
                counts.append(
                    [
                        len(exits) - glob,
                        glob,
                        *[sum(v[x] for v in r["venues"].values()) for x in ("buy", "sell")],
                    ]
                )
            empty = [e for e in a["episodes"] if not e["original"]]
            glob = sum(e["scope"] == "total" for e in empty)
            lines.append(
                _line(
                    f"{b['base']} · {b['order'].upper()}",
                    f"{len(empty) - glob} / {glob}",
                    *[f"{x} → {y}" for x, y in zip(*counts, strict=True)],
                )
            )
        lines += [
            "",
            "### Риск и использование средств",
            "",
            "Изменение Equity включает открытые позиции. Просадка от максимума Equity "
            "и худшее суточное падение накопленного RP даны в процентах от пика spent. "
            "Удержание взвешено по затратам каждого BUY, открытые позиции учтены до конца периода.",
        ]
        _table(
            lines,
            "Стратегия",
            "Δ Equity, USDT",
            "Просадка, %",
            "Потеря RP за день, %",
            "Удержание, суток",
        )
        for a, b in window:
            lines.append(
                _line(
                    f"{b['base']} · {b['order'].upper()}",
                    " → ".join(_num(r["daily"]["total"][-1][1][0][3]) for r in (a, b)),
                    " → ".join(_num(100 * F(r["drawdown"]) / F(r["peak"])) for r in (a, b)),
                    *[f"{_num(a[x])} → {_num(b[x])}" for x in ("day_loss_pct", "exact_holding")],
                )
            )
    atomic_text(destination / "REPORT.md", "\n".join([*lines, ""]))


def _pair(cases: list[Row]) -> str:
    return " / ".join(_num(_rate(c)) for c in cases)


def _coverage(cases: list[Row]) -> str:
    return f"{min(c['active'] for c in cases)}/{cases[0]['available']}"


def _peak(row: Row, scope: str, metric: str) -> F:
    # Verified highs of daily bars on days with observations for this scope.
    return F(row["scopes"][scope]["extremes"][metric]["high"][0])


def _overview(panel: Panel) -> list[str]:
    groups = {b: [panel[b, m, o] for m, o in WINDOWS] for b in BASES}
    worst = {b: min(map(_rate, cases)) for b, cases in groups.items()}
    full = [b for b, cases in groups.items() if all(c["active"] == c["available"] for c in cases)]
    passed = [b for b in full if worst[b] >= 10]
    lines = [
        "# Пять стратегий с заранее выставленной сеткой BUY",
        "",
        f"Порог 10% в каждом из четырёх сценариев прошли **{sum(x >= 10 for x in worst.values())} "
        f"из 5**. Торговали во всех доступных месяцах каждой биржи **{len(full)} из 5**. "
        f"Оба условия выполнили **{', '.join(passed) or '0 из 5'}**.",
        "",
        "Рейтинг по меньшему из четырёх средних месячных RP. Чистый результат закрытий "
        "после обеих комиссий делим на число месяцев и на одновременный пик spent портфеля. "
        "Порог проверяем до округления. Порядок в ячейках — OHLC / OLHC. Для охвата считаем "
        "каждый месяц каждой биржи с данными. Достаточно одного BUY или SELL. Показываем "
        "меньший охват двух порядков.",
    ]
    _table(
        lines,
        "База",
        "12 мес., %",
        "24 мес., %",
        "Минимум, %",
        "Без лучшего дня, %",
        "Охват 12",
        "Охват 24",
    )
    for b in sorted(BASES, key=lambda k: -worst[k]):
        pair = groups[b]
        lines.append(
            _line(
                b,
                _pair(pair[:2]),
                _pair(pair[2:]),
                _num(worst[b], 3),
                _num(min(_rate(c, True) for c in pair)),
                _coverage(pair[:2]),
                _coverage(pair[2:]),
            )
        )
    if full:
        leader = max(full, key=worst.__getitem__)
        lines += [
            "",
            f"При полном охвате лучший минимум RP у **{leader}** ({_num(worst[leader], 3)}%).",
        ]
    lines += [
        "",
        "При исключении лучшего дня вычитаем только его RP, сохраняя пик spent. "
        "В следующей таблице для каждой метрики выбран худший из четырёх сценариев. "
        "Убыток за день и максимальная просадка Equity от исторического максимума даны "
        "в процентах от пика spent. Срок от BUY до SELL или конца периода взвешен по стоимости "
        "покупок. Для каждой биржи считаем долю дней с SELL среди дней с данными и берём "
        "минимум по биржам. Ориентиры — до 7 суток и от 30% дней.",
    ]
    _table(
        lines,
        "База",
        "Убыток RP за день, %",
        "Просадка Equity, %",
        "Удержание, сут.",
        "Дни с SELL, %",
        "Пик spent",
        "Пик quote_used",
    )
    for b, cases in groups.items():
        lines.append(
            _line(
                b,
                _num(max(F(c["day_loss_pct"]) for c in cases)),
                _num(max(100 * F(c["drawdown"]) / F(c["peak"]) for c in cases)),
                _num(max(F(c["exact_holding"]) for c in cases)),
                _num(min(c["sell_pct"] for c in cases)),
                _num(max(F(c["peak"]) for c in cases)),
                _num(max(_peak(c, "total", "quote_used") for c in cases)),
            )
        )
    lines += [
        "",
        "Пик spent — максимальная одновременная стоимость открытых покупок. Пик quote_used "
        "— наибольший из дневных максимумов резерва под LIMIT BUY. Оба в USDT. "
        "Они могут приходиться на разные моменты и сценарии. Их не складываем. "
        "В знаменатель RP входит только пик spent.",
        "",
        "[Все 20 сценариев](EXECUTION.md) · [Сделки и TP](VENUES.md) · "
        "[Экстремумы](EXTREMES.md) · [Статистическая проверка](STATS.md)",
        "",
        "## Условия расчёта",
        "",
        "Пять одиночных стратегий на 5 212 парах с известными правилами. "
        "Пустой старт 1 ноября 2025 и отдельно 1 ноября 2024. Конец обоих периодов "
        "31 октября 2026 UTC. Два года рассчитаны непрерывно. Окна перекрываются. "
        "Оба порядка цен моделируют одни и те же свечи.",
        "",
        *(f"- **{b}** — `{name}`" for b, name in BASES.items()),
        "",
        "В prepost все доступные уровни BUY заранее выставлены с резервом средств. "
        "Ограничения одной покупкой в минуту нет. На одной точке цены могут исполниться "
        "несколько ранее принятых заявок при строгом пересечении их уровней. "
        "После биржевого или глобального TP ожидающие LIMIT SELL пересматриваются по "
        "свежей минутной цене. Циклы TP независимы. До исполнения SELL его spent занят.",
        "",
        "## Ограничения модели",
        "",
        "На бирже несколько уровней могут исполниться за одно падение, если хватило "
        "встречных продаж. Новый LIMIT BUY, отправленный уже после падения, при наличии "
        "продавцов может сразу исполниться по ценам не выше лимита, в том числе частично. "
        "Свечи не показывают очередь, доступные объёмы или фактические цены сделок. "
        "Полное исполнение по ценам уровней и применимость правил ко всей истории "
        "остаются допущениями.",
    ]
    return lines


def _execution(panel: Panel) -> list[str]:
    lines = [
        "# Результаты исполнения сетки",
        "",
        "Суммы в USDT. Σ пиков — сумма отдельных биржевых максимумов spent для справки. "
        "Для RP в процентах учитываем только одновременный пик spent. Ожидание SELL "
        "отсчитываем от TP и взвешиваем по стоимости позиций, включая остатки на конец "
        "периода. Прочерк означает, что оценка отсутствует.",
    ]
    for m, o in WINDOWS:
        lines += ["", f"## {m} месяцев · {o.upper()}"]
        _table(
            lines,
            "База",
            "Чистый RP",
            "Пик spent",
            "Σ пиков",
            "Пик quote_used",
            "RP/мес., %",
            "Убыток дня, %",
            "Просадка, %",
            "Удержание, сут.",
            "Ожидание SELL, сут.",
            "Охват",
        )
        for b in BASES:
            r = panel[b, m, o]
            lines.append(
                _line(
                    b,
                    _num(r["rp"]),
                    _num(r["peak"]),
                    _num(r["peak_sum"]),
                    _num(_peak(r, "total", "quote_used")),
                    _num(_rate(r), 3),
                    _num(r["day_loss_pct"]),
                    _num(100 * F(r["drawdown"]) / F(r["peak"])),
                    _num(r["exact_holding"]),
                    _fmt(r["wait_days"]),
                    _coverage([r]),
                )
            )
    return lines


def _tp(row: Row, scope: str) -> list[Any]:
    starts = row["tp"][scope]
    counts = row["scopes"][scope]["tp"]
    states = [counts[k] for k in ("completed", "empty", "taken_over", "pending")]
    require(sum(states) == counts["signals"] == len(starts), "TP signals disagree")
    return [len(starts), *states, counts["sells"], _num(counts["rp"])]


def _venues(panel: Panel) -> list[str]:
    lines = [
        "# Сделки и выходы по TP",
        "",
        "BUY, SELL и чистый RP включают все исполнения на бирже. Суммы в USDT. "
        "Максимумы spent и quote_used взяты по дням с данными. Охват — месяцы хотя бы "
        "с одним исполнением из месяцев с данными. Дни SELL — дни с продажей из наблюдаемых "
        "дней. Перечисляем только пропуски торговли при наличии данных.",
        "",
        "В таблицах TP каждая биржа учитывает только свой TP. Глобальный TP указан отдельно. "
        "«Завершено» означает полное закрытие по своему TP. «Пусто» — при сигнале не было "
        "позиций для продажи. «Передано» — часть позиций продана по глобальному TP. "
        "«Открыто» — остались неисполненные заявки без такой передачи. SELL и RP по TP "
        "учтены один раз по фактическому типу выхода.",
    ]
    calendar = {m: _cover(m) for m in (12, 24)}
    for m, o in WINDOWS:
        dates = calendar[m]
        for b in BASES:
            r = panel[b, m, o]
            lines += ["", f"## {b} · {m} месяцев · {o.upper()}"]
            _table(
                lines,
                "Биржа",
                "BUY",
                "SELL",
                "Чистый RP",
                "Пик spent",
                "Пик quote_used",
                "Охват",
                "Дни SELL",
                "Месяцы без сделок",
            )
            rp = F()
            for j, v in enumerate(VENUES):
                a = r["venues"][v]
                earnings = F(r["daily"][v][-1][1][METRICS.index("rp")][3])
                rp += earnings
                missed = [
                    month
                    for month, mask, buy, sell in zip(
                        dates["months"],
                        dates["observed_day_masks"],
                        a["buy_months"],
                        a["sell_months"],
                        strict=True,
                    )
                    if mask[j] and not (buy or sell)
                ]
                require(len(missed) == a["available"] - a["active"], "wrong trading calendar")
                lines.append(
                    _line(
                        v,
                        a["buy"],
                        a["sell"],
                        _num(earnings),
                        _num(_peak(r, v, "spent")),
                        _num(_peak(r, v, "quote_used")),
                        _coverage([a]),
                        f"{a['sell_days']}/{a['days']}",
                        ", ".join(missed) or "нет",
                    )
                )
            require(rp == F(r["rp"]), "mismatched venue RP")
            _table(
                lines,
                "TP",
                "Сигналы",
                "Завершено",
                "Пусто",
                "Передано",
                "Открыто",
                "SELL по TP",
                "RP по TP",
            )
            lines.extend(_line(v, *_tp(r, v)) for v in VENUES)
            lines.append(_line("**Глобальный**", *_tp(r, "total")))
    return lines


def report(rows: list[dict[str, Any]], destination: Path) -> None:
    panel = {(r["base"], r["months"], r["order"]): r for r in rows}
    require(
        len(panel) == len(rows)
        and panel.keys() == {(b, m, o) for b in BASES for m, o in WINDOWS}
        and all(r["stage"] == "prepost" for r in rows),
        "incomplete prepost panel",
    )
    path = destination / "extremes.bin"
    tape = read_binary(path, run.sha256(path))
    require(
        tape["schema"] == "grid-leader-execution-extremes-v1" and len(tape["rows"]) == len(panel),
        "wrong execution journal",
    )
    for key, row in panel.items():
        record = tape["rows"][f"{row['id']}/{row['months']}/{row['order']}"]
        require(
            record["trade_hash"] == row["trade_hash"]
            and all(row[k] == record[k] for k in ("id", "months", "order", "base", "stage"))
            and F(record["scopes"]["total"]["extremes"]["spent"]["high"][0]) == F(row["peak"]),
            "unmatched execution journal",
        )
        panel[key] = dict(row, scopes=record["scopes"])
    files = {
        "REPORT.md": _overview(panel),
        "EXECUTION.md": _execution(panel),
        "VENUES.md": _venues(panel),
    }
    for name, lines in files.items():
        atomic_text(destination / name, "\n".join([*lines, ""]))
