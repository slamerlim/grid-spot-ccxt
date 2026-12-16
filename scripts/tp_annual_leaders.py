"""Select exact annual RP leaders and bind their original recipes to the continuous replay."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from fractions import Fraction as F
from functools import cache
from pathlib import Path
from typing import Any

import msgpack

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS
from scripts.run_tp_exit_repricing import descriptor
from scripts.run_tp_minute import freeze
from scripts.tp_sell_roster import POLICIES, RUNS, historical_plan

Row = dict[str, Any]
PARENT = RUNS / "tp-sell-policy-24m-20261208-r2"
EDITION = "0c7f917225729f655559734eb83a41a5e196a01bb329978272b43f42a3767226"
ANNUAL = "2025-11-01 — 2026-10-31"
BASELINE = RUNS / "annual-matrix-10h-20261202.mhshkOKM"
STANDARD = RUNS / "ps-k20-global-tp-20261205-7SiC3NQg"
EXIT_FLAGS = (
    "reprice_sell_on_scope_tp_v1",
    "keep_accepted_sell_on_scope_tp_v1",
    "review_pending_sell_once_after_hour_v1",
    "review_pending_sell_once_after_day_v1",
    "reprice_on_each_observation_v1",
    "hourly_pending_sell_reprice_v1",
    "pending_sell_reprice_minutes_v1",
)
OBSERVERS = (
    "record_tp_signals_v1",
    "record_tp_sell_wait_v1",
    "record_exit_episodes_v1",
    "record_month_end_reserves_v1",
    "record_monthly_holding_v1",
)


def policy_plan(plan: Row, policy: str) -> Row:
    if policy == "original":
        return dict(plan)
    require(policy in POLICIES, "unknown exit policy")
    out = {k: v for k, v in plan.items() if k not in EXIT_FLAGS}
    if policy == "keep":
        out["keep_accepted_sell_on_scope_tp_v1"] = True
    else:
        out["reprice_sell_on_scope_tp_v1"] = True
        if policy == "once60":
            out["review_pending_sell_once_after_hour_v1"] = True
    return out


def select(rows: list[Row], threshold: bool) -> list[Row]:
    require(bool(rows), "empty annual publication")
    worst = [min(F(v["pct"]) for v in r["paths"].values()) for r in rows]
    best = max(worst)
    return [
        dict(r, winner=s == best, at_target=threshold and s >= 10)
        for r, s in zip(rows, worst, strict=True)
        if s == best or (threshold and s >= 10)
    ]


def annual_book() -> tuple[list[Row], Row]:
    gallery = Gallery(DEFAULT, edition=EDITION)
    paired: dict[tuple[str, str, str, int], Row] = {}
    counts: Row = {}
    with closing(gallery.connect()) as db:
        files = {
            s["study"]: {"path": s["doc"], "sha256": s["sha"]}
            for s in db.execute("select study,doc,sha from sources")
        }
        for row in db.execute(
            "select * from cases where pairs in (109,5212) and period=? "
            "order by study,scenario,cid",
            (ANNUAL,),
        ):
            n = row["pairs"]
            study = row["study"]
            info = counts.setdefault(study, dict(pairs=n, rows=0, scored=0, complete_pairs=0))
            info["rows"] += 1
            order = row["price_order"]
            if order not in ORDERS:
                continue
            card = gallery.blob(db, row["card"])
            stats = card["scopes"]["total"]["stats"]
            if stats.get("rp") is None or not stats.get("spent_max") or F(stats["spent_max"]) <= 0:
                require(n == 109, "missing annual financial data in wide publication")
                continue
            pct = 100 * F(stats["rp"]) / 12 / F(stats["spent_max"])
            if stats.get("monthly_rp_pct") is not None:
                require(pct == F(stats["monthly_rp_pct"]), "annual RP/peak differs from saved card")
            scenario = row["scenario"].removesuffix("/" + order)
            key = (study, scenario, row["cid"], n)
            entry = paired.setdefault(
                key,
                dict(
                    study=study,
                    scenario=scenario,
                    cid=row["cid"],
                    pairs=n,
                    publication=files[study],
                    paths={},
                ),
            )
            require(order not in entry["paths"], "duplicate annual path")
            entry["paths"][order] = dict(
                pct=str(pct),
                rp=stats["rp"],
                peak=stats["spent_max"],
                uid=row["uid"],
                trade_hash=card["trade_hash"],
            )
            info["scored"] += 1
    lanes: dict[str, list[Row]] = defaultdict(list)
    for row in paired.values():
        if set(row["paths"]) == set(ORDERS):
            lanes[row["study"]].append(row)
            counts[row["study"]]["complete_pairs"] += 1
        else:
            require(row["pairs"] == 109, "unpaired annual wide result")
    nominations = [
        item
        for study, rows in lanes.items()
        for item in select(rows, counts[study]["pairs"] == 5212)
    ]
    nwide = [r for r in nominations if r["pairs"] == 5212]
    require(
        sum(s["complete_pairs"] for s in counts.values() if s["pairs"] == 5212) == 8899
        and len(nwide) == 91
        and sum(r["at_target"] for r in nwide) == 79,
        "annual catalog population or ranking differs",
    )
    return nominations, counts


@cache
def document(path: str, sha: str) -> Row:
    return run.read_json(verified(Path(path), sha))


@cache
def roster(path: str, sha: str) -> Row:
    rows = msgpack.unpackb(verified(Path(path), sha).read_bytes(), raw=False)
    indexed = {c["id"]: c for c in rows}
    require(len(indexed) == len(rows), "ambiguous archived configuration")
    return indexed


@cache
def native_source(path: str, sha: str, key: str) -> tuple[Row, Row]:
    root, pub = Path(path).parent, document(path, sha)
    if (root / "runs" / key / "verified.json").is_file():
        return historical_plan(root, pub, key)
    receipt = verified(root / key / "verified.json", pub["groups"][key])
    ex = run.read_json(receipt)["execution"]
    require(
        ex["exit_code"] == 0 and not ex["resource_error"] and not ex["cancelled"],
        "failed original execution",
    )
    return document(ex["command"][-1], ex["plan_sha256"]), descriptor(receipt)


def recipe(row: Row, template: Row, hourly_features: Row) -> tuple[Row, Row, Row]:
    file = row["publication"]
    pub = document(file["path"], file["sha256"])
    root = Path(file["path"]).parent
    cid, lane = row["cid"], row["scenario"]
    if pub.get("groups"):
        year_key = lane + "/ohlc"
        long_key = lane.replace("annual", "continuous") + "/ohlc"
        plans = [
            native_source(file["path"], file["sha256"], k)
            for k in (year_key, long_key, long_key.removesuffix("ohlc") + "olhc")
        ]
        configs = [next(c for c in plan["configurations"] if c["id"] == cid) for plan, _ in plans]
        require(configs[0] == configs[1] == configs[2], "annual/continuous parameters differ")
        year, long, other = (p for p, _ in plans)
        drop = {
            "start_ms",
            "end_ms",
            "output_dir",
            "selection_features",
            "configurations",
            "runtime_limits",
            "intraminute_order_v1",
            "resume",
            "threads",
        }
        require(
            {k: v for k, v in year.items() if k not in drop}
            == {k: v for k, v in long.items() if k not in drop}
            == {k: v for k, v in other.items() if k not in drop}
            and long.get("selection_features") == other.get("selection_features")
            and long["sources"] == template["sources"]
            and [year["start_ms"], year["end_ms"]] == list(WINDOWS["annual"])
            and [long["start_ms"], long["end_ms"]] == list(WINDOWS["continuous"]),
            "unmatched annual and continuous inputs",
        )
        return (
            long,
            configs[0],
            {
                k: ref
                for k, (_, ref) in zip(
                    ("annual", "continuous_ohlc", "continuous_olhc"), plans, strict=True
                )
            },
        )
    opts: Row = {}
    evidence: Row = {}
    if "parameters_sha256" in pub:
        cfg = roster(str(root / "matrix-parameters.bin"), pub["parameters_sha256"])[cid]
        require(
            pub["matrix_template_sha256"] == run.sha256(BASELINE / "matrix-template.json"),
            "annual matrix source template differs",
        )
    elif "leader_parameters" in pub:
        cfg = pub["leader_parameters"]
        if row["pairs"] == 109:
            require(pub["fill_crossing_v1"] == "distinct_float32", "early crossing policy lost")
            opts.update(selection_control_v1=True, fill_crossing_v1=pub["fill_crossing_v1"])
    else:
        st = document(str(root / "study.json"), pub["study_sha256"])
        if "first" in st and "extension" in st:
            cfg = next(c for c in st[lane] if c["id"] == cid)
            require(Path(st["parent"]).parent == BASELINE, "unbound annual neighborhood")
        elif "arms" in st:
            arm = lane.split("/")[0]
            spec = st["arms"][arm]
            cfg = roster(str(root / "inputs" / (arm + ".bin")), spec["roster_sha256"])[cid]
            require(arm == "risk", "unknown selected wide profile mode")
        else:
            require(root == STANDARD, "unrecognized annual archive")
            cfg = next(c for c in st["configurations"] if c["id"] == cid)
        evidence["study_sha256"] = pub["study_sha256"]
    require(cfg["id"] == cid, "wrong annual configuration")
    return dict(template, **opts), cfg, evidence


def needs_features(cfg: Row) -> bool:
    return any(
        k in cfg
        for k in (
            "portfolio_selection_v1",
            "volatility_first_buy_v1",
            "volatility_spacing_v1",
            "weekly_first_buy_v1",
        )
    )


def normalized(plan: Row, cfg: Row, limits: Row, standard_features: Row) -> Row:
    out = {
        k: v
        for k, v in plan.items()
        if k
        not in (
            "sources",
            "output_dir",
            "resume",
            "configurations",
            "start_ms",
            "end_ms",
            "intraminute_order_v1",
        )
    }
    out.update(
        start_ms=WINDOWS["continuous"][0],
        end_ms=WINDOWS["continuous"][1],
        threads=32,
        scheduler="dynamic",
        balance_statistics="summary",
        trace=False,
        wide_control_risk_v1=True,
        runtime_limits=limits,
        **dict.fromkeys(OBSERVERS, True),
    )
    if needs_features(cfg):
        out.setdefault("selection_features", standard_features)
    else:
        out.pop("selection_features", None)
    if "portfolio_selection_v1" not in cfg:
        out.pop("selection_review_minutes", None)
    else:
        out.setdefault("selection_review_minutes", 60)
    return out


def identity(plan: Row, cfg: Row) -> str:
    params = dict(cfg)
    for key in ("step_pct", "tp_pct", "exchange_tp_pct", "global_tp_pct", "grid_depth_pct"):
        if params.get(key) is not None:
            params[key] = str(F(params[key]))
    params.setdefault("grid_depth_pct", "60")
    return _digest([plan, params])


def prepare(root: Path) -> Row:
    from scripts.tp_annual_transfer import transfers

    root.mkdir(parents=True, exist_ok=True)
    inputs = root / "inputs"
    inputs.mkdir(exist_ok=True)
    fixed = run.read_json(PARENT / "study.json")
    require(
        fixed["records"] == EXPECTED["continuous"]
        and fixed["window"] == list(WINDOWS["continuous"]),
        "parent study differs",
    )
    checked = document(
        str(BASELINE / "publication.json"), run.sha256(BASELINE / "publication.json")
    )
    template = document(str(BASELINE / "matrix-template.json"), checked["matrix_template_sha256"])
    featpub = run.read_json(STANDARD / "publication.json")
    feats = document(str(STANDARD / "study.json"), featpub["study_sha256"])["features"][
        "continuous"
    ]
    source_count = len(template["sources"])
    require(
        source_count == 5212 and len({s["venue"] for s in template["sources"]}) == 7,
        "wrong source roster",
    )
    limits = fixed["limits"]
    old: Row = {}
    for b, row in fixed["bases"].items():
        ref = fixed["references"][row["family"] + "/ohlc"]
        plan = document(ref["path"], ref["sha256"])
        require(plan["sources"] == template["sources"], "different parent source rules")
        for mode in POLICIES:
            key = identity(
                policy_plan(normalized(plan, row["config"], limits, feats), mode), row["config"]
            )
            old.setdefault(key, b + "|" + mode)
    noms, inventory = annual_book()
    early, missing = transfers(noms)
    recipes = [(r, *recipe(r, template, feats)) for r in noms]
    for r, cfg, flags in early:
        recipes.append((r, dict(template, **flags), cfg, r["publication"]))
    origins: list[Row] = []
    profiles: Row = {}
    cases: Row = {}
    plans: Row = {}
    for row, raw, cfg, provenance in recipes:
        base = normalized(raw, cfg, limits, feats)
        baseid = identity(base, cfg)
        profiles.setdefault(baseid, dict(config=cfg, template=_digest(base), modes={}))
        row = dict(row, base=baseid, evidence=provenance)
        origins.append(row)
        for mode in ("original", *POLICIES):
            plan = policy_plan(base, mode)
            sig = _digest(plan)
            token = identity(plan, cfg)
            plans[sig] = plan
            profiles[baseid]["modes"][mode] = token
            if token not in cases:
                cases[token] = dict(config=cfg, plan=sig, policy=mode, reuse=old.get(token))
    refs = {}
    for s, small in plans.items():
        # Avoid serializing the large identical source roster once per configuration.
        file = inputs / (s + ".json")
        data = dict(small, sources=template["sources"])
        freeze(file, data)
        refs[s] = descriptor(file)
    if not (root / "study.json").exists():
        run.write_json(root / "legacy-inventory.json", missing)
    freeze(root / "legacy-inventory.json", missing)
    return freeze(
        root / "study.json",
        dict(
            schema="grid-annual-leaders-24m-v1",
            gallery_edition=EDITION,
            period=list(WINDOWS["continuous"]),
            records=fixed["records"],
            pairs=source_count,
            source_sha256=_digest(template["sources"]),
            parent=descriptor(PARENT / "study.json"),
            binary=fixed["binary"],
            limits=limits,
            inventory=inventory,
            legacy_inventory=descriptor(root / "legacy-inventory.json"),
            nominations=origins,
            bases=profiles,
            cases=cases,
            templates=refs,
        ),
    )
