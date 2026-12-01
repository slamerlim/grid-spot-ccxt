"""Check the persisted financial tables before switching the local research viewer."""

from __future__ import annotations

import argparse
import os
import subprocess
import time
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts import research_sweep_matrix as matrix
from scripts.research_accounting_output import require
from scripts.results_accounting import HOUR, Publication, _blocks, _shard, verified
from scripts.results_viewer_jobs import DetailCatalog, _raw_frames
from scripts.run_accounting_study import BASE_PUBLICATION, BASE_PUBLICATION_SHA, LIMIT_MODEL

SERVICES = ("grid-results-detail-worker.service", "grid-results-viewer.service")
ENV_FILE = Path("/opt/grid-runs/results-viewer-ssh/accounting.env")
DETAIL_ROOT = Path("/opt/grid-runs/results-viewer-details")


def audit(path: Path) -> dict[str, Any]:
    pub = Publication(path)
    m = pub.manifest
    require(
        m["expected_configurations"] == {"shortlist": 10, "matrix": 59_367}, "unexpected roster"
    )
    original = runner.read_json(pub.root / "study.json")
    require(all(m[k] == v for k, v in original.items()), "publication and original inputs differ")
    identity = matrix._digest(original)
    limit_orders = m.get("execution_model") == LIMIT_MODEL
    template = runner.read_json(
        verified(pub.root / "matrix-template.json", m["matrix_template_sha256"])
    )
    require(len(template["sources"]) == 109 and len(m["venues"]) == 5, "unexpected markets")
    require(
        m["verified_trajectories"] == 237508 and len(m["scenarios"]) == 8, "incomplete scenarios"
    )
    checked_rows = 0
    for group, count in m["expected_configurations"].items():
        ids = list(pub.ordinals[group])
        for period in ("overall", "history"):
            for order in ("ohlc", "olhc"):
                first = 0
                for part in pub._parts(group, period, order):
                    folder = _shard(pub.root, part)
                    verified(folder / "details.bin", part["data_sha256"])
                    stop = part["end"]
                    require(first == part["first"] and first < stop <= count, "archived shard gap")
                    proof = runner.read_json(folder / "verified.json")
                    require(
                        proof["identity"]
                        == {
                            "study": identity,
                            "scenario": f"{group}/{period}/{order}",
                            "first": first,
                            "end": stop,
                        }
                        and proof["records"] == m["historical_records"][period]
                        and proof.get("execution_model") == m.get("execution_model")
                        and proof["reference_compared"]
                        == (not limit_orders and (group == "shortlist" or order == "ohlc")),
                        "archived shard from another run",
                    )
                    with closing(DetailCatalog(folder)) as cat:
                        require(
                            cat.metadata("complete") is True
                            and cat.metadata("identity") == proof["identity"]
                            and cat.metadata("committed_bytes") == part["bytes"],
                            "uncommitted shard",
                        )
                        for kind in ("months", "binding"):
                            bounds = cat.connection.execute(
                                "SELECT count(*),min(ordinal),max(ordinal) FROM records "
                                "WHERE kind=? AND scope='total'",
                                (kind,),
                            ).fetchone()
                            require(
                                bounds == (stop - first, first, stop - 1),
                                "missing monthly or trade records",
                            )
                        for scope in ("total", *m["venues"]):
                            actual: list[str] = []
                            for page in _blocks(cat, "table", scope, first, stop):
                                key = page["fields"].index("config_id")
                                actual.extend(row[key] for row in page["rows"])
                            require(
                                actual == ids[first:stop],
                                "missing or misordered indexed financial totals",
                            )
                            checked_rows += len(actual)
                            if group == "shortlist":
                                require(
                                    cat.connection.execute(
                                        "SELECT count(*) FROM records "
                                        "WHERE kind='hours' AND scope=?",
                                        (scope,),
                                    ).fetchone()[0]
                                    > 0,
                                    "missing shortlist candles",
                                )
                    first = stop
                require(first == count, "incomplete financial publication")
    require(checked_rows == 237508 * 6, "financial scope count differs")
    for src in template["sources"]:
        require(
            runner.sha256(Path(src["path"])) == src["sha256"], "source changed before activation"
        )
    require(
        runner.sha256(Path(m["matrix_binary"]["binary"])) == m["matrix_binary"]["binary_sha256"],
        "detail replay executable changed",
    )
    receipt = {
        "status": "VERIFIED",
        "publication_sha256": pub.sha256,
        "trajectories": 237508,
        "scope_totals": checked_rows,
        "sources": 109,
        "source_hashes_verified": True,
    }
    if limit_orders:
        from scripts.build_results_shortlist import write_snapshot

        require(
            template.get("execution_model") == LIMIT_MODEL
            and m["comparison_parent_sha256"] == BASE_PUBLICATION_SHA
            and Path(m["comparison_parent"]) == BASE_PUBLICATION,
            "incorrect comparison parent or model",
        )
        old = Publication(verified(BASE_PUBLICATION, BASE_PUBLICATION_SHA))
        require(
            old.ordinals == pub.ordinals
            and all(
                m[k] == old.manifest[k]
                for k in (
                    "window_utc_ms",
                    "parameters_sha256",
                    "selection_sha256",
                    "roster",
                    "historical_records",
                )
            ),
            "LIMIT comparison covers different inputs",
        )
        for period in ("overall", "history"):
            report = pub.shortlist_report(period, "total")
            require(
                set(pub.ordinals["shortlist"]) == {item["id"] for item in report["rows"]},
                "viewer shortlist differs from publication",
            )
            for item in report["rows"]:
                for order, data in item["overall"]["total"].items():
                    monthly = item["monthly"]["total"][order]
                    require(
                        sum(Fraction(month["net_usdt"]) for month in monthly)
                        == Fraction(data["total_pnl"]),
                        "viewer monthly series and selected-period PnL differ",
                    )
        digest = write_snapshot(pub.root / "comparison.bin", compare_execution(pub, old))
        receipt.update(
            comparison_file="comparison.bin", comparison_sha256=digest, execution_model=LIMIT_MODEL
        )
    return receipt


def compare_execution(pub: Publication, old: Publication) -> dict[str, Any]:
    from scripts.results_shortlist import load
    from scripts.run_accounting_study import HIST_SHA, TOP, VIEW

    history = load(VIEW / "continuous-history-v1.bin", HIST_SHA)

    scenarios = {}
    selected = []
    witness = None
    for group in ("shortlist", "matrix"):
        for period in ("overall", "history"):
            for order in ("ohlc", "olhc"):
                key = (group, period, order, "total")
                counts = {
                    "higher_pnl": 0,
                    "lower_pnl": 0,
                    "equal_pnl": 0,
                    "changed_sales": 0,
                    "changed_open_value": 0,
                }
                pairs = zip(old.rows(*key), pub.rows(*key), strict=True)
                count = 0
                for count, (before, after) in enumerate(pairs, 1):
                    cid = after["config_id"]
                    require(before["config_id"] == cid, "comparison configuration mismatch")
                    delta = Fraction(after["total_pnl"]) - Fraction(before["total_pnl"])
                    counts[
                        "higher_pnl" if delta > 0 else "lower_pnl" if delta < 0 else "equal_pnl"
                    ] += 1
                    counts["changed_sales"] += before["sell_count"] != after["sell_count"]
                    counts["changed_open_value"] += Fraction(before["base_cost_total"]) != Fraction(
                        after["base_cost_total"]
                    )
                    require("open_positions" in after, "new result omitted position count")
                    if group != "shortlist":
                        continue
                    fields = ("total_pnl", "sell_count", "base_cost_total", "spent")
                    comparison = {
                        "id": cid,
                        "period": period,
                        "order": order,
                        "before": {k: before[k] for k in fields},
                        "after": {k: after[k] for k in (*fields, "open_positions", "exit_pending")},
                    }
                    if period == "history":
                        directory = TOP / f"runs/full-{order}/rank{count:02d}/engine"
                        binding = history["rows"][count - 1]["bindings"][order]
                        require(
                            before["trade_hash"] == binding["trade_hash"],
                            "historical trades differ from comparison parent",
                        )
                        summary = runner.read_json(
                            verified(directory / "summary.json", binding["summary_sha256"])
                        )
                        rows = list(
                            _raw_frames(
                                verified(
                                    directory / "pairs.bin", summary["fingerprint"]["pairs_sha256"]
                                )
                            )
                        )
                        require(
                            len(rows) == len(pub.manifest["roster"])
                            and all(r["config_id"] == cid for r in rows)
                            and sum(Fraction(r["open_value"]) for r in rows)
                            == Fraction(before["base_cost_total"])
                            and sum(r["sell_count"] for r in rows) == before["sell_count"],
                            "old position ledger mismatch",
                        )
                        comparison["before"]["open_positions"] = sum(
                            Fraction(r["open_qty"]) > 0 for r in rows
                        )
                    selected.append(comparison)
                    if witness is None and (stamp := after["first_buy_replacement_ms"]) is not None:
                        hour = stamp // HOUR * HOUR
                        (bar,) = pub.bars(*key, cid, "base_cost_free", "hour", hour, hour + HOUR)
                        require(
                            bar[0] == hour and Fraction(bar[2]) > 0,
                            "replacement missing from hourly extremes",
                        )
                        witness = dict(
                            period=period,
                            order=order,
                            config_id=cid,
                            scope="total",
                            first_replacement_ms=stamp,
                            hour_ms=hour,
                            high=bar[2],
                            close=bar[4],
                        )
                require(count == len(pub.ordinals[group]), "incomplete model comparison")
                scenarios["/".join(key[:3])] = {"count": count, **counts}
    require(witness is not None, "no real additional BUY in shortlisted hourly results")
    return {
        "schema": "grid-limit-model-comparison-v1",
        "current": pub.sha256,
        "parent": old.sha256,
        "scenarios": scenarios,
        "shortlist": selected,
        "replacement_hour": witness,
    }


def _env(data: bytes) -> None:
    tmp = ENV_FILE.with_suffix(".tmp")
    with tmp.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, ENV_FILE)
    fd = os.open(ENV_FILE.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def activate(path: Path, proof: dict[str, Any]) -> None:
    path = path.resolve()
    require(
        path.name == "publication.json"
        and path.parent.parent == Path("/opt/grid-runs")
        and path.parent.name.startswith("grid-rp-accounting-"),
        "invalid production path",
    )
    # Release only the directory traversal needed for the read-only publication.
    subprocess.run(["setfacl", "-m", "u:grid-backtest:--x", str(path.parent)], check=True)
    sha = proof["publication_sha256"]
    for name in (
        "publication.json",
        "matrix-template.json",
        "configuration-ids.bin",
        "matrix-parameters.bin",
        "builds/matrix-grid_backtest",
        "catalog/matrix/overall/ohlc/000000/details.bin",
        *(
            ("shortlist-parameters.bin", "comparison.bin")
            if proof.get("execution_model") == LIMIT_MODEL
            else ()
        ),
    ):
        subprocess.run(
            ["runuser", "-u", "grid-backtest", "--", "test", "-r", str(path.parent / name)],
            check=True,
        )
    previous = ENV_FILE.read_bytes() if ENV_FILE.exists() else None
    active = DETAIL_ROOT / "active.json"
    from urllib.request import urlopen

    from scripts import results_viewer_jobs as jobs

    switched = False
    try:
        # Share the same lock as the browser when checking for an unfinished detail job.
        while True:
            with jobs._requests_lock(DETAIL_ROOT):
                if not active.exists() or (
                    jobs.status(jobs._job(DETAIL_ROOT, runner.read_json(active)["job_id"]))[
                        "status"
                    ]
                    not in jobs.LIVE
                ):
                    _env(
                        f"GRID_RESULTS_ACCOUNTING={path}\nGRID_RESULTS_ACCOUNTING_SHA256={sha}\n".encode()
                    )
                    switched = True
                    subprocess.run(["systemctl", "restart", "--no-block", *SERVICES], check=True)
                    break
            time.sleep(5)
        for _ in range(60):
            worker = runner.read_json(DETAIL_ROOT / "worker.json")
            if worker.get("accounting_sha256") == sha and worker.get(
                "accounting_publication"
            ) == str(path):
                try:
                    with urlopen(
                        "http://127.0.0.1/module1/backtesting/_stcore/health", timeout=2
                    ) as response:  # nosec B310
                        if response.read(32).strip() == b"ok":
                            return
                except OSError:
                    pass
            time.sleep(1)
        raise RuntimeError("New worker or HTTP endpoint did not become ready")
    except BaseException:
        if switched:
            if previous is None:
                ENV_FILE.unlink(missing_ok=True)
            else:
                _env(previous)
            subprocess.run(["systemctl", "restart", *SERVICES], check=True)
        raise


def publish(path: Path, activate_viewer: bool) -> None:
    result = audit(path)
    runner.write_json(path.parent / "release-audit.json", result)
    if activate_viewer:
        activate(path, result)
        runner.write_json(path.parent / "viewer-release.json", {**result, "status": "ACTIVE"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("publication", type=Path)
    parser.add_argument("--activate", action="store_true")
    args = parser.parse_args()
    publish(args.publication, args.activate)
