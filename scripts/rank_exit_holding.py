"""Recover occupied principal directly from the verified two-year archives without replay."""

from __future__ import annotations

from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.build_results_gallery import iter_table
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_tp_minute import freeze
from scripts.venue_seats_report import principal_and_time

Row = dict[str, Any]


def collect(st: Row, archive: Row) -> Row:
    gallery = Gallery(DEFAULT, edition=st["archive_edition"])
    ref = st["references"][ORDERS[0]]
    sources = run.read_json(verified(Path(ref["path"]), ref["sha256"]))["sources"]
    target = "2024-11-01 — 2026-10-31"
    observations: Row = {}
    with closing(gallery.connect()) as db:
        roster = {
            (a, s, c): (o, card)
            for a, s, c, o, card in db.execute(
                "select study,scenario,cid,price_order,card from cases "
                "where pairs=5212 and period=?",
                (target,),
            )
        }
        docs = list(
            db.execute(
                "select distinct s.study,s.doc,s.sha from sources s join cases c using(study) "
                "where c.period=? and c.pairs=5212 order by s.study",
                (target,),
            )
        )

        def add(
            study: str,
            stage: str,
            cid: str,
            metrics: Row,
            bal: Row,
            minutes: F | None,
            trade_hash: str,
        ) -> None:
            order, card = roster[study, stage, cid]
            require(stage.split("/")[-1] == order, "archived price order differs")
            key = "|".join((study, stage.rsplit("/", 1)[0], cid))
            detail = gallery.blob(db, card)
            stats = detail["scopes"]["total"]["stats"]
            principal, sampled = principal_and_time(metrics, bal)
            require(
                trade_hash == detail["trade_hash"]
                and (metrics["buy_count"], metrics["sell_count"])
                == (stats["buy_count"], stats["sell_count"])
                and F(metrics["realized_gross"]) - F(metrics["fees"]) + F(metrics["spent"]) / 500
                == F(stats["rp"])
                and 100 * F(stats["rp"]) / 24 / F(stats["spent_max"])
                == F(archive["rankings"][key][order][0])
                and principal > 0
                and order not in observations.setdefault(key, {}),
                "archived holding does not bind to the financial trajectory",
            )
            if minutes is not None:
                require(
                    minutes >= 0 and abs(minutes - sampled) <= principal,
                    "event and minute capital-time disagree",
                )
            observations[key][order] = dict(
                principal=str(principal),
                sampled_days=str(sampled / principal / 1440),
                days=str(minutes / principal / 1440) if minutes is not None else None,
            )

        for study, doc, sha in docs:
            root = Path(doc).parent
            pub = run.read_json(verified(Path(doc), sha))
            stages = {s for a, s, _ in roster if a == study}
            for stage, digest in pub.get("groups", {}).items():
                if stage not in stages:
                    continue
                paths = [root / "runs" / stage / "verified.json", root / stage / "verified.json"]
                stamp = next(p for p in paths if p.is_file())
                ex = run.read_json(verified(stamp, digest))["execution"]
                plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
                directory = Path(ex["result_dir"])
                summary = run.read_json(verified(directory / "summary.json", ex["summary_sha256"]))
                require(
                    plan["sources"] == sources
                    and plan["execution_model"] == "limit_orders_v1"
                    and plan["intraminute_order_v1"].lower() == stage.split("/")[-1]
                    and summary["processed_records"] == st["records"]
                    and summary["audit"]["source_sha256_verified"],
                    "archive source identity, period or scenario differs",
                )
                for frame in engine_results(directory, summary):
                    risk = frame.get("portfolio_selection", {})
                    m = (
                        F(risk["inventory_cost_minutes"])
                        if "inventory_cost_minutes" in risk
                        else None
                    )
                    clock = frame["aggregate_cycles"].get("monthly_holding_v1")
                    if clock:
                        exact = sum((F(v[1]) for _, venues in clock for v in venues), F()) / 60000
                        require(m is None or exact == m, "two event observers disagree")
                        m = exact
                    add(
                        study,
                        stage,
                        frame["id"],
                        frame["total"],
                        frame["balances"]["total"],
                        m,
                        frame["trade_hash"],
                    )
            shards = [
                (s, root / part["directory"], part)
                for s, parts in (pub.get("scenarios") or pub.get("shards") or {}).items()
                if s in stages
                for part in parts
            ]
            if pub.get("verified_cases_sha256"):
                members = run.read_json(
                    verified(root / "verified-cases.json", pub["verified_cases_sha256"])
                )["cases"]
                unique = {
                    x["directory"]: x
                    for x in members.values()
                    if Path(x["directory"]).is_relative_to(root)
                }
                shards.extend(
                    (x["identity"]["scenario"], Path(path), x)
                    for path, x in sorted(unique.items())
                    if x["identity"]["scenario"] in stages
                )
            if shards:
                metadata = run.read_json(verified(root / "study.json", pub["study_sha256"]))
                template = Path(
                    "/opt/grid-runs/annual-matrix-10h-20261202.mhshkOKM/matrix-template.json"
                )
                require(
                    run.read_json(verified(template, metadata["template_sha256"]))["sources"]
                    == sources,
                    "archived shards have different sources",
                )
            for stage, folder, part in shards:
                verified(folder / "details.bin", part["data_sha256"])
                verified(folder / "details.sqlite", part["index_sha256"])
                with closing(DetailCatalog(folder)) as catalog:
                    require(catalog.metadata("complete") is True, "uncommitted historical shard")
                    risk_by_id = {x["id"]: x["selection"] for x in catalog.rows("risk", "total")}
                    for total, binding in zip(
                        iter_table(catalog, "total"), catalog.rows("binding", "total"), strict=True
                    ):
                        cid = total["config_id"]
                        require(
                            binding["config_id"] == cid
                            and total["trade_hash"] == binding["trade_hash"],
                            "archived table binding differs",
                        )
                        risk = risk_by_id.pop(cid, {})
                        minutes = (
                            F(risk["inventory_cost_minutes"])
                            if "inventory_cost_minutes" in risk
                            else None
                        )
                        add(study, stage, cid, total, total, minutes, binding["trade_hash"])
                    require(not risk_by_id, "unmatched risk evidence")
    require(
        set(observations) == set(archive["rankings"])
        and all(set(v) == set(ORDERS) for v in observations.values()),
        "incomplete archived holding audit",
    )
    return observations


def load_holding(root: Path, st: Row, archive: Row) -> Row:
    receipt = root / "archive-holding.json"
    path = root / "archive-holding.bin"
    parent = run.sha256(root / "archive-receipt.json")
    if not receipt.exists():
        save_binary(path, collect(st, archive))
        freeze(
            receipt,
            dict(
                archive_receipt_sha256=parent,
                edition=st["archive_edition"],
                data_sha256=run.sha256(path),
            ),
        )
    stamp = run.read_json(receipt)
    require(
        stamp["archive_receipt_sha256"] == parent and stamp["edition"] == st["archive_edition"],
        "foreign holding archive",
    )
    result: Row = read_binary(path, stamp["data_sha256"])
    return result
