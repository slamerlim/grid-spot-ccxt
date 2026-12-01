"""Publish exact paired annual results for the selected controls and every risk policy."""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts.portfolio_risk_matrix import ORDERS, _audit_part, _policies, _policy_key, _save_binary
from scripts.portfolio_risk_output import METRICS, rankings
from scripts.research_accounting_output import require
from scripts.results_accounting import MONTH_FIELDS, _blocks, verified
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_accounting_study import WINDOWS

BASELINE = "baseline"
_FIELDS = ("total_pnl", "profit_closed", "rp")


def _calendar() -> list[int]:
    begin, end = WINDOWS["overall"]
    date = datetime.fromtimestamp(begin // 1000, UTC)
    result = []
    while int(date.timestamp()) * 1000 < end:
        result.append(int(date.timestamp()) * 1000)
        date = datetime(date.year + date.month // 12, date.month % 12 + 1, 1, tzinfo=UTC)
    require(int(date.timestamp()) * 1000 == end and len(result) == 12, "invalid annual window")
    return [*result, end]


def _checked_scores(
    table: dict[str, Any], months: list[list[Any]], risk: dict[str, Any], boundaries: list[int]
) -> list[list[Any]]:
    require([table["start_ms"], table["end_ms"]] == WINDOWS["overall"], "wrong replay window")
    positive, hits = [0] * 3, [0] * 3
    totals = [Fraction(0) for _ in METRICS]
    peak = Fraction(0)
    for slot, (raw, closed, start, end) in enumerate(
        zip(months, risk["closed_by_month"]["total"], boundaries[:-1], boundaries[1:], strict=True)
    ):
        month = dict(zip(MONTH_FIELDS, raw, strict=True))
        require(
            start == month["start_ms"] == closed[0]
            and end == month["end_ms"]
            and month["complete_month"] is True,
            "incomplete or displaced UTC month",
        )
        require(len(closed) == 3, "invalid monthly closed-profit row")
        pnl, p, rp = Fraction(month["total_pnl"]), Fraction(closed[1]), Fraction(closed[2])
        spent = Fraction(month["peak_spent"])
        require(spent >= 0 and p >= 0 and p >= rp, "invalid monthly exposure or closed profits")
        peak = max(peak, spent)
        for i, amount in enumerate((pnl, p, rp)):
            totals[i] += amount
            if amount > 0:
                positive[i] |= 1 << slot
            if spent > 0 and amount * 10 > spent:
                hits[i] |= 1 << slot
    require(peak == Fraction(table["spent_max"]), "annual and monthly peak spent disagree")
    pct = table["return_pct"]
    require(
        (peak == 0 and pct is None)
        or (peak > 0 and pct is not None and Fraction(pct) == 100 * totals[0] / peak),
        "annual percent disagrees with net PnL and spent",
    )
    expected: list[list[Any]] = [
        [positive[i], hits[i], str(totals[i])] for i in range(len(METRICS))
    ]
    for score, computed, field in zip(risk["scores"], expected, _FIELDS, strict=True):
        require(
            len(score) == 3
            and score[:2] == computed[:2]
            and Fraction(score[2]) == Fraction(table[field]) == Fraction(computed[2]),
            f"monthly, annual or ranking values disagree for {field}",
        )
    return expected


def _read_arm(
    root: Path,
    part: dict[str, Any],
    study: str,
    base: str,
    order: str,
    arm: str,
    policies: dict[str, dict[str, Any] | None],
    common_key: str,
    bounds: list[int],
) -> dict[str, dict[str, Any]]:
    first, end = part["first"], part["end"]
    require(first >= 0 and end - first == len(policies), "wrong catalog extent")
    require(arm == BASELINE or first == 0, "unexpected risk catalog offset")
    path = _audit_part(root, part)
    proof = runner.read_json(path / "verified.json")
    require(
        all(proof[k] == part[k] for k in ("index_sha256", "data_sha256")),
        "saved receipt differs from catalog",
    )
    strategies = {
        (base if key in (BASELINE, common_key) else f"{base}+{key}"): key for key in policies
    }
    cases = {}
    with closing(DetailCatalog(path)) as cat:
        identity = cat.metadata("identity")
        require(
            identity == proof["identity"]
            and identity["study"] == study
            and (identity["first"], identity["end"]) == (first, end)
            and identity["scenario"]
            in {
                f"priority/{base}/{arm}/overall/{order}/{group}"
                for group in ("shortlist", "matrix")
            },
            "catalog bound to a different comparison",
        )
        tables = (
            dict(zip(page["fields"], row, strict=True))
            for page in _blocks(cat, "table", "total", first, end)
            for row in page["rows"]
        )
        for table, binding, months, risk in zip(
            tables,
            *(_blocks(cat, k, "total", first, end) for k in ("binding", "months", "risk")),
            strict=True,
        ):
            native = risk["id"]
            require(
                native in strategies
                and native == binding["config_id"] == table["config_id"]
                and binding["trade_hash"] == table["trade_hash"],
                "unexpected strategy or trade binding",
            )
            key = strategies[native]
            policy, selected = policies[key], risk["selection"]
            require(key not in cases, "duplicate policy")
            require(
                selected is None
                if policy is None
                else isinstance(selected, dict)
                and all(selected.get(k) == v for k, v in policy.items()),
                "policy parameters differ from roster",
            )
            cases[key] = {
                "scores": _checked_scores(table, months["scopes"]["total"], risk, bounds),
                "peak_spent": table["spent_max"],
                "buy_count": table["buy_count"],
                "sell_count": table["sell_count"],
                "trade_hash": binding["trade_hash"],
                "pair_fingerprint": binding["pairs"],
            }
    require(cases.keys() == policies.keys(), "missing priority policy")
    return cases


def _compare(
    by_order: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, Any]:
    results = rankings(
        *[{key: case["scores"] for key, case in by_order[order].items()} for order in ORDERS]
    )
    for i, metric in enumerate(METRICS):
        rows = results[metric]
        baseline = next(row for row in rows if row["id"] == BASELINE)
        for row in rows:
            key = row["id"]
            row["delta_positive_months"] = row["positive_months"] - baseline["positive_months"]
            row["delta_months_above_10_pct"] = (
                row["months_above_10_pct"] - baseline["months_above_10_pct"]
            )
            amounts, deltas = {}, {}
            for order in ORDERS:
                cases = by_order[order]
                amount = Fraction(cases[key]["scores"][i][2])
                amounts[order] = str(amount)
                deltas[order] = str(amount - Fraction(cases[BASELINE]["scores"][i][2]))
            row["amounts"] = amounts
            row["delta_vs_baseline"] = deltas
    return {"orders": by_order, "rankings": results}


def publish(
    directory: Path,
    config_ids: list[str],
    policies: list[dict[str, Any]],
    parts: dict[str, dict[str, Any]],
    study_sha256: str,
    common_policy: dict[str, Any],
) -> dict[str, Any]:
    """Verify the complete paired matrix before publishing the binary report."""
    directory = directory.resolve()
    keys = {_policy_key(p): p for p in policies}
    require(
        len(keys) == len(policies) == 36
        and keys == {_policy_key(p): p for p in _policies({"id": BASELINE})},
        "incomplete risk model grid",
    )
    common_key = _policy_key(common_policy)
    require(keys.get(common_key) == common_policy, "unknown common policy")
    require(
        len(set(config_ids)) == len(config_ids) == 6 and set(parts) == set(config_ids),
        "incomplete priority configuration roster",
    )
    bounds = _calendar()
    comparisons = {}
    for cid in config_ids:
        require(set(parts[cid]) == set(ORDERS), "missing OHLC scenario")
        by_order = {}
        for order, arms in parts[cid].items():
            require(set(arms) == {BASELINE, "risk"}, "missing comparison arm")
            by_order[order] = {
                **_read_arm(
                    directory,
                    arms[BASELINE],
                    study_sha256,
                    cid,
                    order,
                    BASELINE,
                    {BASELINE: None},
                    common_key,
                    bounds,
                ),
                **_read_arm(
                    directory,
                    arms["risk"],
                    study_sha256,
                    cid,
                    order,
                    "risk",
                    dict(keys),
                    common_key,
                    bounds,
                ),
            }
        comparisons[cid] = _compare(by_order)
    data = {
        "schema": "grid-priority-risk-rankings-v1",
        "study_sha256": study_sha256,
        "scope": "total",
        "window": WINDOWS["overall"],
        "month_boundaries_ms": bounds,
        "metrics": list(METRICS),
        "policy_parameters": {BASELINE: None, **keys},
        "primary_policy": common_key,
        "configurations": comparisons,
        "comparison": "Same-calendar positive months, then same-calendar months strictly above "
        "10% of each path's monthly peak spent, then lower annual amount. "
        "Deltas compare with the same configuration and OHLC order without selection. "
        "Annual leaders selected from these data are exploratory.",
    }
    path = directory / "rankings.bin"
    checksum = _save_binary(path, data)
    verified(path, checksum)
    return {
        "schema": "grid-priority-risk-publication-v1",
        "status": "COMPLETED",
        "study_sha256": study_sha256,
        "configurations": len(config_ids),
        "policies": len(keys),
        "trajectories": len(config_ids) * (len(keys) + 1) * len(ORDERS),
        "period": list(WINDOWS["overall"]),
        "report": {"path": path.name, "sha256": checksum},
        "catalog": parts,
    }
