"""Separate TP decisions, actual attributed fills and fully executed exits in stability runs."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.research_accounting_output import require
from scripts.research_sweep import read_json, sha256
from scripts.research_sweep_binary import engine_results
from scripts.results_viewer_jobs import _raw_frames
from scripts.run_global_tp_release import read_binary, save_binary
from scripts.run_stability import ADD_POLICIES, B_WIDTHS
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]
SCOPES = ("total", *VENUES)


@lru_cache(maxsize=1024)
def _month(day: int) -> str:
    return datetime.fromtimestamp(day * 86400, UTC).strftime("%Y-%m")


class _Exits:
    """Track the original TP claims on each live position through sale or detachment."""

    def __init__(self, episodes: list[Row], *, restart: bool = False, independent: bool = False):
        require(
            type(independent) is bool and not (independent and restart),
            "invalid independent TP cycle policy",
        )
        self.episodes = episodes
        self.restart = restart
        self.independent = independent
        self.latest: dict[str, int] = {}
        self.position: dict[str, tuple[F, F]] = {}
        self.claims: dict[str, list[int]] = {}
        self.detached: set[str] = set()
        self.detached_rp = F()
        self.starts: dict[str, list[int]] = {s: [] for s in SCOPES}
        actions: list[tuple[int, int, str]] = []
        last = -1
        for i, e in enumerate(episodes):
            t, v = e["start_ms"], e["scope"]
            require(v in self.starts and type(t) is int and t >= last, "invalid TP signal")
            require(
                self.starts[v][-1:] != [t]
                and (t != last or (v != "total" and self.starts["total"][-1:] != [t])),
                "duplicate or simultaneous global and venue TP",
            )
            last = t
            self.starts[v].append(t)
            actions.append((t, i, ""))
            for sym, when in e.get("detached", []):
                require(
                    restart
                    and v == "total"
                    and isinstance(sym, str)
                    and bool(sym)
                    and type(when) is int
                    and when >= t + 3_600_000,
                    "invalid global TP detachment",
                )
                actions.append((when, i, sym))
        # A review on an older episode precedes any new signal at the same quote.
        self.actions = deque(sorted(actions))
        self.last_phase = -1
        self.stats: dict[str, Counter[str]] = {s: Counter() for s in SCOPES}
        self.sales: Counter[int] = Counter()
        self.last: dict[int, int] = {}
        self.takeovers: Counter[int] = Counter()
        self.open_cost: dict[int, F] = defaultdict(F)
        self.pending: Counter[int] = Counter()
        self.profits: dict[str, F] = {s: F() for s in SCOPES}
        self.individual = F()
        self.coin_sales = 0
        self.buy = F()
        self.monthly: dict[str, dict[str, F]] = defaultdict(lambda: defaultdict(F))

    def advance(self, t: int) -> None:
        # In each price phase, normal fills precede TP decisions.
        require(t >= self.last_phase, "unordered TP tape")
        self.last_phase = t
        while self.actions and self.actions[0][0] < t:
            when, i, detached = self.actions.popleft()
            if detached:
                require(
                    detached not in self.detached and self.claims.get(detached, [])[-1:] == [i],
                    "detached SELL has no matching global TP owner",
                )
                self.detached.add(detached)
                self.stats["total"]["detached"] += 1
                self.monthly[_month(when // 86400000)]["global_detached"] += 1
                continue
            e = self.episodes[i]
            v = e["scope"]
            original = 0
            overlap = False
            for sym in self.position:
                if sym in self.detached or (v != "total" and sym.partition(":")[0] != v):
                    continue
                tags = self.claims.setdefault(sym, [])
                if self.independent and tags:
                    # A new cycle can claim only unassigned inventory. Global TP
                    # may additionally take over a prior venue's unfinished SELL.
                    owner = self.episodes[tags[-1]]["scope"]
                    if v != "total" or owner == "total":
                        overlap |= owner == v
                        continue
                require(
                    not tags or (v == "total" and self.episodes[tags[-1]]["scope"] != "total"),
                    "overlapping TP claims on a pending SELL",
                )
                tags.append(i)
                original += 1
            require(original == e["original"], "TP initial inventory differs from tape")
            if self.independent:
                self.latest[v] = i
                if overlap:
                    self.stats[v]["overlap_signals"] += 1

    def feed(self, event: Row) -> None:
        t = event["at"]
        self.advance(t)
        m = self.monthly[_month(t // 86400000)]
        for (symbol, buy, raw, amount), audit in zip(event["fills"], event["audit"], strict=True):
            price, delta = F(raw), F(amount)
            if buy:
                cost, qty = self.position.get(symbol, (F(), F()))
                require(delta > 0 and price > 0 and symbol not in self.claims, "invalid BUY")
                self.position[symbol] = (cost + delta, qty + delta / price)
                self.buy += delta
                m["bought"] += delta
                continue
            require(symbol in self.position, "SELL without inventory")
            cost, qty = self.position.pop(symbol)
            require(cost == -delta and price > 0, "wrong SELL principal")
            profit = (qty * price * 499 - cost * 501) / 500
            tags = self.claims.pop(symbol, [])
            if not tags:
                require(audit[0] in ("individual", "reduced"), "SELL without scope signal")
                self.individual += profit
                m["coin_rp"] += profit
                m["coin_sales"] += 1
                self.coin_sales += 1
                continue
            owner = tags[-1]
            scope = self.episodes[owner]["scope"]
            require(
                audit[0] == ("global" if scope == "total" else "venue"),
                "wrong SELL scope",
            )
            self.stats[scope]["sells"] += 1
            self.profits[scope] += profit
            kind = "global" if scope == "total" else "venue"
            m[kind + "_rp"] += profit
            m[kind + "_sales"] += 1
            if self.independent and self.latest[scope] != owner:
                # A later TP has already started, but this fill still belongs
                # to its original episode. It is a subset of sales, not another fill.
                self.stats[scope]["older_sells"] += 1
                m[kind + "_older_sells"] += 1
            if symbol in self.detached:
                self.detached.remove(symbol)
                self.stats["total"]["detached_sells"] += 1
                self.detached_rp += profit
                m["global_detached_sells"] += 1
                m["global_detached_rp"] += profit
            # A takeover advances both original inventories but realizes profit only once.
            for tag in tags:
                self.sales[tag] += 1
                self.last[tag] = t
                self.takeovers[tag] += int(tag != owner)

    def finish(self) -> Row:
        if self.actions:
            self.advance(self.actions[-1][0] + 1)
        for sym, tags in self.claims.items():
            cost, _ = self.position[sym]
            if self.independent:
                self.stats[self.episodes[tags[-1]]["scope"]]["pending_owned"] += 1
            for i in tags:
                self.pending[i] += 1
                self.open_cost[i] += cost
        for i, e in enumerate(self.episodes):
            v = e["scope"]
            require(
                self.pending[i] == e["remaining"]
                and self.open_cost[i] == F(e["remaining_spent"])
                and self.sales[i] + e["remaining"] == e["original"]
                and self.last.get(i) == e["last_fill_ms"],
                "TP remaining inventory or last execution mismatch",
            )
            counts = self.stats[v]
            counts["signals"] += 1
            kind = "global" if v == "total" else "venue"
            self.monthly[_month(e["start_ms"] // 86400000)][kind + "_signals"] += 1
            if not e["original"]:
                counts["empty"] += 1
            elif self.takeovers[i]:
                counts["taken_over"] += 1
            elif e["remaining"]:
                counts["pending"] += 1
            else:
                counts["completed"] += 1
                self.monthly[_month(self.last[i] // 86400000)][kind + "_completed"] += 1
            if self.sales[i] > self.takeovers[i]:
                counts["with_fill"] += 1
        scopes: dict[str, Row] = {
            v: dict(c, rp=str(self.profits[v])) for v, c in self.stats.items()
        }
        if self.stats["total"]["detached"]:
            scopes["total"]["detached_sells"] = self.stats["total"]["detached_sells"]
            scopes["total"]["detached_rp"] = str(self.detached_rp)
        return dict(
            restart=self.restart,
            starts=self.starts,
            scopes=scopes,
            coin_rp=str(self.individual),
            coin_sales=self.coin_sales,
            bought=str(self.buy),
            monthly={k: {x: str(y) for x, y in d.items()} for k, d in self.monthly.items()},
        )


def _packet(engine: Path) -> dict[str, Row]:
    summary = read_json(engine / "summary.json")
    path = engine / "series.bin"
    require(sha256(path) == summary["portfolio_phases_v1"]["sha256"], "wrong TP tape")
    books = {}
    for f in engine_results(engine, summary):
        restart = f.get("global_minimum_restart_v1", False)
        require(type(restart) is bool and f["id"] not in books, "invalid TP book")
        books[f["id"]] = _Exits(
            f["aggregate_cycles"]["tp_exit_episodes_v1"],
            restart=restart,
            independent=f.get("independent_minute_tp_cycles_v1", False),
        )
    for event in _raw_frames(path):
        if event["kind"] == "portfolio_phase_v1":
            books[event["config_id"]].feed(event)
    return {k: b.finish() for k, b in books.items()}


def combine(row: Row, books: dict[str, Row]) -> Row:
    data = [(books[k], w) for k, w in zip(row["cids"], row["weights"], strict=True)]
    output = {k: row[k] for k in ("id", "months", "order", "rp", "peak", "trade_hash")}
    require(len(set(row["cids"])) == len(data), "duplicate book")
    require(
        all(b["restart"] == row["id"].endswith("-restart") for b, _ in data),
        "TP restart policy mismatch",
    )
    output["scopes"] = {}
    for v in SCOPES:
        counts: Counter[str] = Counter()
        rp = F()
        detached_rp = F()
        for b, w in data:
            s = b["scopes"][v]
            rp += F(s["rp"]) * w
            detached_rp += F(s.get("detached_rp", "0")) * w
            # Copies multiply capital and fills, not the independent decisions.
            for k, x in s.items():
                if k not in ("rp", "detached_rp"):
                    per_copy = k in (
                        "sells",
                        "detached",
                        "detached_sells",
                        "older_sells",
                        "pending_owned",
                    )
                    counts[k] += x * (w if per_copy else 1)
        require(
            sorted(t for b, _ in data for t in b["starts"][v]) == row["tp"][v],
            "TP timestamps mismatch",
        )
        output["scopes"][v] = dict(counts, rp=str(rp))
        if counts["detached"]:
            output["scopes"][v]["detached_rp"] = str(detached_rp)
    output["coin_sales"] = sum(b["coin_sales"] * w for b, w in data)
    for k in ("coin_rp", "bought"):
        output[k] = str(sum(F(b[k]) * w for b, w in data))
    require(
        F(output["coin_rp"]) + sum(F(s["rp"]) for s in output["scopes"].values()) == F(row["rp"])
        and output["coin_sales"] + sum(s.get("sells", 0) for s in output["scopes"].values())
        == sum(s["sell"] for s in row["venues"].values()),
        "attributed sales do not reproduce RP and SELL count",
    )
    months = {}
    for month, want in zip(row["month_names"], row["monthly_rp"], strict=True):
        values: dict[str, F] = defaultdict(F)
        for b, w in data:
            for k, x in b["monthly"].get(month, {}).items():
                values[k] += F(x) * (1 if k.endswith(("_completed", "_signals")) else w)
        require(
            sum(values[k + "_rp"] for k in ("global", "venue", "coin")) == F(want),
            "monthly TP attribution failed",
        )
        months[month] = {k: str(x) for k, x in values.items()}
    require(
        set.union(*(set(b["monthly"]) for b, _ in data)) <= set(months),
        "TP outside study window",
    )
    output["monthly"] = months
    return output


def audit(study: Path, dest: Path, workers: int = 4) -> None:
    v = study / "verified"
    digest = sha256(v / "verified.json")
    require(read_json(study / "status.json")["receipt"] == digest, "wrong publication")
    files = read_json(v / "verified.json")["files"]
    names = [k for k in files if k[0].isdigit()]
    result = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for name, books in zip(
            names,
            pool.map(_packet, (study / Path(n).stem / "engine" for n in names)),
            strict=True,
        ):
            for row in read_binary(v / name, files[name]):
                row["month_names"] = sorted(
                    {_month(int(t[0]) // 86400000) for t in row["daily"]["total"]}
                )
                require(len(row["month_names"]) == row["months"], "wrong month coverage")
                result.append(combine(row, books))
    plan = read_json(study / "study.json")
    _check_panel(result, plan["schema"], plan.get("b_top_k"))
    save_binary(dest, dict(receipt=digest, results=result))


def _check_panel(result: list[Row], schema: str, tops: list[int] | None = None) -> None:
    keys = {(r["id"], r["order"], r["months"]) for r in result}
    if schema in ("grid-stability-v7", "grid-stability-v8", "grid-stability-v9"):
        policies = (
            tuple(f"k{k}" for k in B_WIDTHS) if schema == "grid-stability-v8" else ADD_POLICIES
        )
        if schema == "grid-stability-v9":
            if (
                not tops
                or len(tops) != 2
                or tops[0] != 18
                or tops[1] == 18
                or tops[1] not in B_WIDTHS
            ):
                raise ValueError("wrong ladder panel")
            policies = tuple(f"k{k}x{depth}" for k in tops for depth in (1, 2, 3))
        expected = {
            (f"{family}-seats-skip-portfolio-venue2-{policy}-restart", order, months)
            for family in ("B", "C", "BC11", "BC12")
            for policy in (("control",) if family == "C" else policies)
            for order in ("ohlc", "olhc")
            for months in (12, 24)
        }
        require(len(result) == len(keys) and keys == expected, "incomplete TP panel")
        return
    if schema == "grid-stability-v6":
        expected = {
            (f"{family}-seats-skip-portfolio-{level}-{cycle}", order, months)
            for family in ("B", "C", "BC12")
            for level in ("base", "venue2", "global3")
            for cycle in ("wait", "restart")
            for order in ("ohlc", "olhc")
            for months in (12, 24)
        }
        require(len(result) == len(keys) and keys == expected, "incomplete TP panel")
        return
    require(
        len(result) == len(keys) == (64 if schema == "grid-stability-v5" else 80),
        "incomplete TP panel",
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    audit(args.study, args.output)
