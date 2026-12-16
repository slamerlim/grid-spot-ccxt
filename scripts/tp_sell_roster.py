"""Reconstruct the approved two-year SELL comparisons from immutable research publications."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import msgpack

from scripts import research_sweep as run
from scripts.build_results_gallery import iter_table
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS, read_binary
from scripts.run_tp_adaptive import config
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze

Row = dict[str, Any]
RUNS = Path("/opt/grid-runs")
BAYES = RUNS / "tp-bayes-24m-20261208"
CADENCE = RUNS / "top-cadence-20261206-7i1ek251"
REPRICE = RUNS / "tp-sell-reprice-24m-20261208-pQoBd6Lh"
OLD = RUNS / "top100-risk-24m-20261204-v8rgm_c3"
PARENTS = {
    BAYES: "629eab3dbf16a7f21d92bbbb65c2f68d955f9d5306b81f2328cc42187ee12e05",
    CADENCE: "d3aeb60bd8977bc45bfd70c51d740cd16d75462caac32a73301a019589cff428",
    REPRICE: "e1473f933501182e63343507a867ae51a50f2d9e41c7647a628a76bf6a9c3955",
    OLD: "e20c5cc6fc1a51b6185162c9127f4ba8f8c2b8d424a77c182e123ab39a998285",
}
MAIN = ((10, 50, 8, 4), (11, 50, 7, 5), (12, 50, 6, 4))
POLICIES = ("keep", "signal", "once60")
OPEN_IDS = ("s06-t16-e08-g06+ps-k5-protected-sqrt", "s06-t16-e08-g16-d55+ps-k10-sigma-raw")


def historical_plan(root: Path, pub: Row, key: str) -> tuple[Row, Row]:
    stamp = verified(root / "runs" / key / "verified.json", pub["groups"][key])
    ex = run.read_json(stamp)["execution"]
    require(
        ex["exit_code"] == 0 and not ex["cancelled"] and not ex["resource_error"],
        "archived run failed",
    )
    plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
    return plan, descriptor(stamp)


def select_open(pub: Row, history: Row) -> dict[str, Row]:
    """Tie breaks use the exact ratios and then the unchanged configuration ID."""
    orders: Row = defaultdict(dict)
    for key, parts in pub["shards"].items():
        arm, order = key.split("/")
        for part in parts:
            folder = OLD / part["directory"]
            verified(folder / "details.bin", part["data_sha256"])
            verified(folder / "details.sqlite", part["index_sha256"])
            with closing(DetailCatalog(folder)) as cat:
                require(cat.metadata("complete") is True, "uncommitted old result")
                for r in iter_table(cat, "total"):
                    cid = r["config_id"]
                    ar = history["|".join((OLD.name, arm, cid))][order]
                    require(
                        F(ar["pct"]) == 100 * F(r["rp"]) / 24 / F(r["spent_max"]),
                        "archived RP mismatch",
                    )
                    orders[cid][order] = dict(
                        active=ar["active"],
                        pct=ar["pct"],
                        pending=r["exit_pending"],
                        hash=r["trade_hash"],
                    )
    require(
        len(orders) == 3700 and all(set(row) == set(ORDERS) for row in orders.values()),
        "incomplete old matrix",
    )
    pool = {k: v for k, v in orders.items() if all(r["pending"] for r in v.values())}

    def rank(k: str, coverage_first: bool) -> tuple[Any, ...]:
        a = -min(r["active"] for r in pool[k].values())
        p = -min(F(r["pct"]) for r in pool[k].values())
        return (a, p, k) if coverage_first else (p, a, k)

    chosen = tuple(min(pool, key=lambda k: rank(k, priority)) for priority in (True, False))
    require(
        len(pool) == 2370 and chosen == OPEN_IDS,
        "pending exit shortlist differs from agreed evidence",
    )
    return {k: pool[k] for k in chosen}


def prepare(root: Path) -> Row:
    parents = {
        d: run.read_json(verified(d / "publication.json", sha)) for d, sha in PARENTS.items()
    }
    receipt = run.read_json(BAYES / "report-receipt.json")
    require(receipt["publication_sha256"] == PARENTS[BAYES], "unbound parent analysis")
    prior = read_binary(BAYES / "comparison.bin", receipt["files"]["comparison.bin"])
    historic = read_binary(
        BAYES / "diagnostics/historical-venue-trades.bin", prior["archive"]["trades_sha256"]
    )
    require(len(historic) == 3946 and len(prior["scores"]) == 22, "parent archive changed")
    st = run.read_json(verified(BAYES / "study.json", parents[BAYES]["study_sha256"]))
    root.joinpath("inputs").mkdir(exist_ok=True)
    refs: Row = {}
    bases: Row = {}
    reference_inputs = run.read_json(
        verified(Path(st["templates"]["ohlc"]["path"]), st["templates"]["ohlc"]["sha256"])
    )["sources"]

    def template(family: str, order: str, plan: Row) -> None:
        key = family + "/" + order
        require(
            plan["sources"] == reference_inputs
            and len(reference_inputs) == 5212
            and plan["intraminute_order_v1"] == order.upper()
            and plan["execution_model"] == "limit_orders_v1"
            and [plan["start_ms"], plan["end_ms"]] == list(WINDOWS["continuous"]),
            "mismatched study window, sources or execution",
        )
        base = {
            k: v
            for k, v in plan.items()
            if k not in ("configurations", "resume", "output_dir", "hourly_pending_sell_reprice_v1")
        }
        base.update(
            reprice_sell_on_scope_tp_v1=True,
            record_exit_episodes_v1=True,
            record_month_end_reserves_v1=True,
            record_monthly_holding_v1=True,
            record_tp_sell_wait_v1=True,
            record_tp_signals_v1=True,
            runtime_limits=st["limits"],
            threads=32,
            scheduler="dynamic",
        )
        require(
            not any(
                base.get(k)
                for k in (
                    "review_pending_sell_once_after_day_v1",
                    "reprice_on_each_observation_v1",
                    "pending_sell_reprice_minutes_v1",
                )
            ),
            "unmatched archived review schedule",
        )
        path = root / "inputs" / (family + "-" + order + ".json")
        freeze(path, base)
        refs[key] = descriptor(path)

    def add(group: str, family: str, cfg: Row, source: Row, *, original: int = 0) -> None:
        token = family + "|" + cfg["id"]
        require(token not in bases, "duplicate effective base")
        bases[token] = dict(
            group=group, family=family, config=cfg, origin=source, original_k=original
        )

    for o in ORDERS:
        ref = st["templates"][o]
        template("seats", o, run.read_json(verified(Path(ref["path"]), ref["sha256"])))
    for original, d, coin, venue in MAIN:
        parent_id = config((original, d, coin, venue))["id"]
        for k in (original, 8, 9):
            source = {o: prior["sources"][parent_id][o] for o in ORDERS}
            add(
                "main",
                "seats",
                config((k, d, coin, venue)),
                dict(root=str(BAYES), id=parent_id, paths=source),
                original=original,
            )

    money = read_binary(CADENCE / "comparison.bin", parents[CADENCE]["result_sha256"])
    cached: dict[tuple[str, str], tuple[Row, Row]] = {}
    frequent = 0
    for label, paths in sorted(money["paths"].items()):
        counts = [
            paths["continuous/" + o]["global_completions"]
            + int(paths["continuous/" + o]["exit_pending"])
            for o in ORDERS
        ]
        if min(counts) < 10:
            continue
        cid, cadence = label.split("/")
        bar, review = cadence.split("-")
        family = f"b{bar}-r{review}"
        ref_paths = {}
        for o in ORDERS:
            key = family + "/continuous/" + o
            if (family, o) not in cached:
                cached[family, o] = historical_plan(CADENCE, parents[CADENCE], key)
                template(family, o, cached[family, o][0])
            plan, ref = cached[family, o]
            cfg = next(c for c in plan["configurations"] if c["id"] == cid)
            ref_paths[o] = dict(
                **ref, config=cfg, trade_hash=paths["continuous/" + o]["trade_hash"]
            )
        require(
            ref_paths["ohlc"]["config"] == ref_paths["olhc"]["config"],
            "cadence policy changed between orders",
        )
        add(
            "frequent",
            family,
            ref_paths["ohlc"]["config"],
            dict(root=str(CADENCE), id=cid, paths=ref_paths, global_signals=counts),
        )
        frequent += 1
    require(frequent == 13, "incomplete cadence selection")
    cid = "s10-t16-e10-g04+ps-k10-protected-fixed"
    refs_dense = {}
    for o in ORDERS:
        plan, ref = historical_plan(REPRICE, parents[REPRICE], "dense/signal/" + o)
        template("dense", o, plan)
        refs_dense[o] = ref
        (cfg,) = plan["configurations"]
        require(cfg["id"] == cid, "unknown dense control")
    add(
        "frequent",
        "dense",
        cfg,
        dict(
            root=str(REPRICE),
            id=cid,
            paths=refs_dense,
            archived_groups=["dense/signal", "dense/hourly"],
        ),
    )
    old = run.read_json(verified(OLD / "study.json", parents[OLD]["study_sha256"]))
    selected = select_open(parents[OLD], historic)
    old_inputs = run.read_json(verified(OLD / "inputs/selection.json", old["selection_sha256"]))
    inputs = run.read_json(verified(Path(old_inputs["source_template"]), old["template_sha256"]))
    feat = run.read_json(verified(OLD / "feature-receipt.json", old["feature_receipt_sha256"]))
    fc = {k: feat[k] for k in ("path", "plan_sha256", "sha256")}
    config_inputs = msgpack.unpackb(
        verified(OLD / "inputs/risk.bin", old["arms"]["risk"]["sha256"]).read_bytes(), raw=False
    )
    for o in ORDERS:
        template(
            "pending",
            o,
            dict(
                inputs,
                start_ms=st["window"][0],
                end_ms=st["window"][1],
                intraminute_order_v1=o.upper(),
                selection_features=fc,
                wide_control_risk_v1=True,
                balance_statistics="summary",
                trace=False,
            ),
        )
    for cid in selected:
        (cfg,) = [c for c in config_inputs if c["id"] == cid]
        add("pending", "pending", cfg, dict(root=str(OLD), id=cid, paths=selected[cid]))
    require(
        len(bases) == 25 and sorted(b["group"] for b in bases.values()).count("main") == 9,
        "wrong study roster",
    )
    binary = descriptor(root / "build/grid_backtest")
    checks = run.read_json(root / "validation.json")
    require(
        checks["status"] == "VERIFIED" and checks["binary_sha256"] == binary["sha256"],
        "unverified executable",
    )
    for name, sha in checks["evidence"].items():
        verified(root / name, sha)
    return freeze(
        root / "study.json",
        dict(
            schema="grid-sell-policy-24m-v1",
            parents={d.name: h for d, h in PARENTS.items()},
            binary=binary,
            validation=descriptor(root / "validation.json"),
            window=st["window"],
            records=EXPECTED["continuous"],
            limits=st["limits"],
            references=refs,
            bases=bases,
            policies=list(POLICIES),
            cases=150,
            seed=20261208,
            training_months=12,
            fold_ends=[12, 15, 18, 21],
            archive=prior["archive"]["edition"],
            parent_comparison_sha256=receipt["files"]["comparison.bin"],
            coverage_months=150,
        ),
    )
