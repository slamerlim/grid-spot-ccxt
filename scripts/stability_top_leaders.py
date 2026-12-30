"""R13. Extend four verified R12 books to the top-20 / top-40 annual leader panel."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_independent as prior
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_daily_balances import Batch, replay_plan
from scripts.run_stability import current_plan
from scripts.stability_minute import READERS

Row = dict[str, Any]
PARENT = "504952fda640f02eab50f7937d9b31018d174c94b80bc3e7ed9a1c7c05776293"
GROUPS = ("complete15", "observed15", "complete60", "observed60")


@dataclass(frozen=True)
class TopArm:
    number: int
    review: int
    observed: bool
    top: int
    seats: bool

    @property
    def family(self) -> str:
        return f"P{self.number:02d}"

    @property
    def parent(self) -> str:
        return f"N{3 + 2 * self.observed + self.seats:02d}"

    @property
    def source_group(self) -> str:
        return "observed" if self.observed else "complete"

    @property
    def group(self) -> str:
        return self.source_group + str(self.review)

    def config(self) -> Row:
        c = prior.ARMS[int(self.parent[1:]) - 1].config()
        c["portfolio_selection_v1"]["top_k"] = self.top
        c["id"] = c["id"].replace("k20-", f"k{self.top}-").replace("-r15-", f"-b15-r{self.review}-")
        return c


ARMS = tuple(
    TopArm(i, *settings)
    for i, settings in enumerate(
        (
            (r, o, k, s)
            for r, o, k, s in product((15, 60), (False, True), (20, 40), (False, True))
            if (k, r) != (20, 15)
        ),
        1,
    )
)
BY_ID = {a.config()["id"]: a for a in ARMS}


def configurations(group: str) -> list[Row]:
    require(group in GROUPS, "unknown top leader group")
    return [a.config() for a in ARMS if a.group == group]


def validate_plan(plan: Row, group: str) -> None:
    require(plan["configurations"] == configurations(group), "different annual leader roster")
    a = BY_ID[plan["configurations"][0]["id"]]
    require(
        plan["selection_review_minutes"] == a.review
        and "selection_review_offset_minutes_v1" not in plan,
        "wrong top leader review",
    )
    prior.validate_plan(
        dict(
            plan, configurations=prior.configurations(a.source_group), selection_review_minutes=15
        ),
        a.source_group,
    )


def make_inputs(root: Path, binary: Path, parent: str) -> tuple[Row, dict[str, Row]]:
    require(parent == PARENT and len(BY_ID) == 12, "unexpected R12 receipt or variants")
    src = root.parent / "stability-r12"
    proof = run.read_json(verified(src / "verified/verified.json", parent))
    control = run.read_json(verified(src / "study.json", proof["study"]))
    require(
        control["schema"] == "grid-stability-v12"
        and control["binary"] == run.sha256(binary)
        and proof["trajectories"] == 40
        and control["configurations"] == [a.config() for a in prior.ARMS],
        "incompatible independent TP controls",
    )
    plans = {}
    for m, o in product((24, 12), ("ohlc", "olhc")):
        for variant in ("complete", "observed"):
            old = f"{m}-{o}-{variant}"
            folder = src / old
            receipt = run.read_json(verified(folder / "verified.json", proof["receipts"][old]))
            template = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
            require(receipt["summary"]["selection_bar_minutes"] == 15, "expected 15-minute bars")
            prior.validate_plan(template, variant)
            for review in (60, 15):
                group = variant + str(review)
                name = old + str(review)
                cfg = dict(
                    current_plan(template),
                    configurations=configurations(group),
                    resume=False,
                    selection_review_minutes=review,
                )
                validate_plan(cfg, group)
                plans[name] = replay_plan(
                    Batch(binary, cfg), root / name, len(cfg["configurations"]), READERS
                )
    manifest = dict(
        control,
        schema="grid-stability-v13",
        r12=parent,
        packets=list(plans),
        configurations=[a.config() for a in ARMS],
        retained=["N03", "N04", "N05", "N06"],
        arms=[
            dict(
                family=a.family,
                parent=a.parent,
                group=a.group,
                top=a.top,
                seats=a.seats,
                review=a.review,
                observed=a.observed,
                venue_release=True,
            )
            for a in ARMS
        ],
    )
    return manifest, plans


def report(cases: list[Row], ranking: list[Row], previous: Row, rows: list[Row]) -> str:
    from scripts.stability_leader_report import _line, _num
    from scripts.stability_minute_report import _fmt, _table, venue_tables

    controls = [r for r in previous["ranking"] if 3 <= r["number"] <= 6]
    require(len(controls) == 4 and len(cases) == 48, "wrong top leader panel")
    lines = [
        "# R13 · Годовые лидеры с топ-20 и топ-40",
        "",
        "Шаг 5%, TP монеты 8%, TP биржи 5%, глобальный TP 2%, глубина 60%. "
        "Рейтинг protected, минимальный лот, фиксированный вес. "
        "Вся история каждого окна начинается с пустых позиций на 5 212 парах. "
        "Сроки с 1 ноября 2024 или 2025 по 31 октября 2026 UTC.",
        "",
        "К четырём проверенным вариантам R12 добавлены 12 новых. Каждая строка — одна стратегия. "
        "RP после обеих комиссий делится на число месяцев и пиковый одновременный spent. "
        "В каждой ячейке сначала OHLC, затем OLHC. Цель требует 10% в каждом расчёте "
        "и сделок в каждом доступном бирже-месяце.",
    ]
    for prefix, group in (("P", ranking), ("N", controls)):
        if prefix == "N":
            lines.extend(["", "## Контроли R12 без пересчёта", ""])
        _table(lines, "№", "12 мес., %", "24 мес., %", "Минимум, %", "Охват 12", "Охват 24", "Цель")
        for r in group:
            rates = list(map(_fmt, r["rates"]))
            lines.append(
                _line(
                    f"{prefix}{r['number']:02d}",
                    " / ".join(rates[:2]),
                    " / ".join(rates[2:]),
                    _num(r["minimum"], 3),
                    f"{min(r['coverage'][:2])}/79",
                    f"{min(r['coverage'][2:])}/150",
                    "Да" if r["passes"] else "Нет",
                )
            )
    lines.extend(
        [
            "",
            "## Условия сравнения",
            "",
            "Размер бара 15 минут. Рейтинг обновляется каждые 15 или 60 минут. Для полных баров "
            "нужны все минуты, в режиме наблюдаемых берём имеющиеся данные без заполнения "
            "пропусков. Резерв выделяет по одному месту каждой бирже с подходящей парой.",
            "",
            "Правила исполнения везде одинаковые. После общего TP снимаются BUY, действующие "
            "LIMIT SELL пересматриваются при новой минутной цене. Старые позиции остаются занятыми "
            "до строгого пересечения. Новый цикл начинается сразу на свободных парах. "
            "Свечи не показывают реальную очередь, частичное исполнение и глубину стакана.",
            "",
            "Максимальные просадка, время удержания и ожидание SELL и минимальная доля дней "
            "с продажами по бирже приведены по худшему из четырёх сценариев. Время взвешено "
            "по стоимости покупок с учётом открытых остатков до конца периода.",
        ]
    )
    _table(
        lines,
        "№",
        "Топ",
        "Пересмотр, мин",
        "Бары",
        "Резерв",
        "Просадка, %",
        "Удержание, сут.",
        "Ожидание SELL, сут.",
        "Дни SELL, %",
        "Без лучшего дня, %",
    )
    for prefix, group in (("P", ranking), ("N", controls)):
        for r in group:
            idx = r["number"]
            arm = ARMS[idx - 1] if prefix == "P" else TopArm(idx, 15, idx >= 5, 20, idx % 2 == 0)
            lines.append(
                _line(
                    f"{prefix}{idx:02d}",
                    arm.top,
                    arm.review,
                    "Наблюдаемые" if arm.observed else "Полные",
                    "Да" if arm.seats else "Нет",
                    *(
                        _fmt(r[k])
                        for k in ("dd", "hold", "wait_days", "sell_days_pct", "without_best")
                    ),
                )
            )
    venue_tables(lines, rows)
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    prior.main(top=True)
