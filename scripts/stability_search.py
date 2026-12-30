"""Whole-percentage, single-strategy follow-ups to the four R14 controls."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_families as families
from scripts import stability_independent as r12
from scripts import stability_top_leaders as r13
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_daily_balances import Batch, replay_plan
from scripts.run_stability import current_plan

SCHEMA = "grid-stability-search-v1"
Row = dict[str, Any]
Settings = dict[str, int]


def settings(cfg: Row, review: int, bar: int, group: int) -> Settings:
    result = dict(
        step=F(cfg["step_pct"]),
        coin=F(cfg["tp_pct"]),
        venue=F(cfg["exchange_tp_pct"]),
        global_tp=F(cfg["global_tp_pct"]),
        depth=F(cfg["grid_depth_pct"]),
        top=cfg["portfolio_selection_v1"]["top_k"],
        review=review,
        bar=bar,
        group=group,
        age=cfg.get("addition_age_v1", {}).get("days", 0),
        lower=cfg.get("rank_exit_v1", {}).get("lower_tp_points", 0),
        cap=cfg.get("max_additions_v1", 0),
        first_only=int(cfg.get("first_buy_only_v1", False)),
    )
    require(all(v == int(v) for v in result.values()), "non-integer strategy term")
    return {k: int(v) for k, v in result.items()}


def valid(s: Settings) -> bool:
    return (
        set(s)
        == {
            "step",
            "coin",
            "venue",
            "global_tp",
            "depth",
            "top",
            "review",
            "bar",
            "group",
            "age",
            "lower",
            "cap",
            "first_only",
        }
        and all(type(v) is int for v in s.values())
        and 1 <= s["step"] <= s["coin"] <= 10
        and max(2, s["lower"] + 1) <= s["coin"]
        and 2 <= s["venue"] <= 12
        and 1 <= s["global_tp"] <= 12
        and s["depth"] in range(30, 61, 5)
        and 8 <= s["top"] <= 92
        and s["cap"] in (0, 2, 3)
        and s["first_only"] in (0, 1)
        and not (s["cap"] and s["first_only"])
        and s["group"] > 0
        and (
            (
                s["bar"] == 30
                and s["review"] in (60, 120)
                and s["age"] in (14, 21, 30, 45, 60)
                and s["lower"] in (0, 1, 2)
            )
            or (s["bar"] == 15 and s["review"] in (15, 30, 60) and s["age"] == s["lower"] == 0)
        )
    )


def identity(s: Settings) -> tuple[int, ...]:
    return tuple(s[k] for k in sorted(s) if k != "group")


def packet_identity(s: Settings) -> tuple[int, ...]:
    # Native matrix keys omit the per-strategy 2h clock inside a 1h packet.
    return identity(dict(s, review=60) if s["bar"] == 30 else s)


@dataclass(frozen=True)
class SearchArm:
    iteration: int
    number: int
    parent: str
    settings: Settings

    @property
    def family(self) -> str:
        return f"I{self.iteration:02d}Q{self.number:02d}"

    @property
    def review(self) -> int:
        return self.settings["review"]

    @property
    def group(self) -> str:
        return "standard" if self.settings["bar"] == 30 else f"observed{self.review}"

    @property
    def seats(self) -> bool:
        return True

    @property
    def control(self) -> bool:
        original = families.CONTROLS.get(self.parent)
        return bool(
            self.iteration == 1
            and original
            and self.settings
            == settings(
                original.config(),
                original.review,
                30 if original.group == "standard" else 15,
                self.settings["group"],
            )
        )

    def config(self) -> Row:
        s = self.settings
        require(valid(s), "invalid search terms")
        if self.control:
            # Keep the original ID: it is part of the native trade hash.
            return families.CONTROLS[self.parent].config()
        name = (
            f"s{2 * s['step']:02d}-t{2 * s['coin']:02d}"
            f"-e{2 * s['venue']:02d}-g{2 * s['global_tp']:02d}"
            f"+ps-k{s['top']}-protected-fixed-venue-seats-d{s['depth']}-b{s['bar']}-r{self.review}"
        )
        cfg: Row = dict(
            step_pct=str(s["step"]),
            tp_pct=str(s["coin"]),
            exchange_tp_pct=str(s["venue"]),
            global_tp_pct=str(s["global_tp"]),
            grid_depth_pct=str(s["depth"]),
            portfolio_selection_v1=dict(
                score="protected", top_k=s["top"], weight="fixed", one_per_venue=True
            ),
            record_portfolio_phases_v1=True,
            independent_minute_tp_cycles_v1=True,
        )
        if s["age"]:
            cfg["addition_age_v1"] = dict(days=s["age"], resting_buy="cancel")
            cfg["rank_exit_v1"] = dict(lower_tp_points=s["lower"], resting_buy="ranked")
            name += f"-a{s['age']}-ranktp{s['lower']}"
        if self.review == 120:
            cfg["two_hour_review_v1"] = True
        if s["cap"]:
            cfg["max_additions_v1"] = s["cap"]
            name += f"-cap{s['cap']}"
        if s["first_only"]:
            cfg["first_buy_only_v1"] = True
            name += "-first-only"
        return dict(cfg, id=name + "-" + self.family)


def arms_for(study: Row) -> tuple[SearchArm, ...]:
    index = study["iteration"]
    arms = tuple(
        SearchArm(index, i, a["parent"], a["settings"]) for i, a in enumerate(study["arms"], 1)
    )
    require(
        study["schema"] == SCHEMA
        and type(index) is int
        and index > 0
        and 10 <= len(arms) <= 20
        and len({packet_identity(a.settings) for a in arms}) == len(arms)
        and [a.family for a in arms] == [a["family"] for a in study["arms"]]
        and [a.config() for a in arms] == study["configurations"],
        "changed search roster",
    )
    return arms


def validate_plan(plan: Row, group: str) -> None:
    require(group in families.GROUPS, "unknown search feature clock")
    review = 60 if group == "standard" else int(group[8:])
    expected = "standard" if group == "standard" else "observed"
    require(
        plan["selection_review_minutes"] == review
        and "selection_review_offset_minutes_v1" not in plan,
        "changed search cadence",
    )
    r12.validate_plan(
        dict(
            plan,
            configurations=r12.configurations(expected),
            selection_review_minutes=60 if expected == "standard" else 15,
        ),
        expected,
    )
    for c in plan["configurations"]:
        if any(
            c == a.config()
            and group == ("standard" if a.group == "standard" else f"observed{a.review}")
            for a in families.CONTROLS.values()
        ):
            continue
        cadence = 120 if c.get("two_hour_review_v1") else review
        s = settings(c, cadence, 30 if group == "standard" else 15, 1)
        prefix, n = c["id"].rsplit("-", 1)[1][1:].split("Q")
        a = SearchArm(int(prefix), int(n), "", s)
        require(a.group == group and a.config() == c, "unexpected search configuration")


class SearchPanel:
    def __init__(self, root: Path):
        self.ARMS = arms_for(run.read_json(root / "study.json"))
        self.BY_ID = {a.config()["id"]: a for a in self.ARMS}

    def configurations(self, group: str) -> list[Row]:
        return [a.config() for a in self.ARMS if a.group == group]


def make_plans(root: Path, study: Row, binary: Path) -> dict[str, Row]:
    arms = arms_for(study)
    sources = {}
    for version, digest in ((12, r13.PARENT), (13, study["r13"])):
        folder = root.parent / f"stability-r{version}"
        proof = run.read_json(verified(folder / "verified/verified.json", digest))
        prior = run.read_json(verified(folder / "study.json", proof["study"]))
        require(
            prior["binary"] == study["baseline_binary"] and study["binary"] == run.sha256(binary),
            "different executable",
        )
        sources[version] = (folder, proof)
    plans = {}
    for n, o, g in product((24, 12), ("ohlc", "olhc"), families.GROUPS):
        books = [a.config() for a in arms if a.group == g]
        if not books:
            continue
        std = g == "standard"
        folder, proof = sources[12 if std else 13]
        prior_name = f"{n}-{o}-" + ("standard" if std else "observed60")
        src = folder / prior_name
        rec = run.read_json(verified(src / "verified.json", proof["receipts"][prior_name]))
        original = run.read_json(verified(src / "plan.json", rec["plan_sha256"]))
        (r12 if std else r13).validate_plan(original, prior_name.split("-")[-1])
        plan = dict(
            current_plan(original),
            configurations=books,
            selection_review_minutes=60 if std else int(g[8:]),
            resume=False,
        )
        validate_plan(plan, g)
        name = f"{n}-{o}-{g}"
        plans[name] = replay_plan(Batch(binary, plan), root / name, 8, 4)
    require(list(plans) == study["packets"], "different search packets")
    return plans
