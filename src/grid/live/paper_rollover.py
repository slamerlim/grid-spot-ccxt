"""Stopped-owner maintenance for finite invented accounts only."""

from __future__ import annotations

import copy
import os
import secrets
from pathlib import Path
from typing import Any

from grid.live import store
from grid.live.paper import PaperAccount, wire_id
from grid.live.reconciliation import plan
from grid.live.runtime import Allocation, Runtime, identifier, number, require


def apply_rollover(runtime: Runtime, receipt: dict[str, Any]) -> None:
    """Apply the same prefix cuts after commit and at that point in replay."""
    venue = receipt["venue"]
    for key, through in receipt["through"].items():
        a = runtime.allocations[key]
        state = a.state
        removed = through - state.get("archived_order_id", 0)
        require(
            a.market["venue"] == venue
            and 0 < removed <= len(state["orders"])
            and state["orders"][removed - 1]["id"] == through,
            "invalid paper history boundary",
        )
        state["orders"] = state["orders"][removed:]
        state["fills"] = [f for f in state["fills"] if f["order_id"] > through]
        if state["seed_id"] is not None and state["seed_id"] <= through:
            state["seed_id"] = None
        state["archived_order_id"] = through
        a.bindings = {oid: b for oid, b in a.bindings.items() if oid > through}
        a.order_start = 0
        a.advance_final_orders()
        runtime.committed_allocations[key] = copy.deepcopy(runtime._allocation(a))
    # Never forget the external ID claims or the journal's execution index.
    runtime.paper_archives[venue] = receipt["marker"]
    runtime.paper_rollovers.append({k: receipt[k] for k in ("id", "before", "after", "backup")})


def verify_archives(
    runtime: Runtime, workspace: Path, *, lease: store.PaperWorkspace | None = None
) -> None:
    if lease is None:
        lease = runtime._paper_workspace
    for receipt in runtime.paper_rollovers:
        segment = receipt["id"]
        require(bytes.fromhex(segment).hex() == segment and len(segment) == 32, "invalid segment")
        archive = workspace / "rollovers" / segment
        require(
            store.venue_hash(archive, workspace=lease) == receipt["before"],
            "paper archive mismatch",
        )
        require(store.Store.verify(archive, True) == receipt["backup"], "paper backup mismatch")
    if runtime.paper_rollovers:
        store.finish_rollover(workspace, runtime.paper_rollovers[-1], recovering=True, lease=lease)


def _cut(a: Allocation) -> int:
    state = a.state
    require(not state["reconcile_reason"], "unresolved paper allocation")
    for o in state["orders"]:
        b = a.bindings[o["id"]]
        require(
            not o["unknown"]
            and not b["cancel_attempted"]
            and (not b["attempted"] or (o["acknowledged"] and b["external_id"] is not None)),
            "unresolved paper order",
        )
    # A late BUY may still own a lot from an earlier round. Keep its entire round.
    live_round = state["round_id"]
    protected = {lot["order_id"] for lot in state["lots"]}
    if (
        a.order_start == len(state["orders"])
        and not protected
        and not state.get("mr_withdrawn")
        and state["position_cost"] == state["position_principal"] == "0"
        and state["phase"] == "grid_pending"
        and a.withdrawn_grid()
        and all(o["filled"] == "0" for o in state["orders"] if o["round_id"] == live_round)
    ):
        # Only the same owner-proven withdrawal that permits rearming can
        # release an unfilled seed. An external cancellation is insufficient.
        live_round += 1
    else:
        protected.add(state["seed_id"])
    for i, o in enumerate(state["orders"]):
        if i >= a.order_start or o["id"] in protected:
            live_round = min(live_round, o["round_id"])
            break
    through = 0
    for o in state["orders"][: a.order_start]:
        if o["round_id"] >= live_round:
            break
        through = o["id"]
    return through


def _retire(runtime: Runtime, venue: str, row: dict[str, Any], segment: str) -> dict[str, Any]:
    account = PaperAccount(runtime.config, venue)
    require(
        row["connected"] is True and row["account"] == account.account, "paper account unavailable"
    )
    account.total = {k: number(val) for k, val in row["total"].items()}
    account.orders, account.trades = row["orders"], row["trades"]
    prior = row.get("archived", {})
    for name, values in (("orders", list(account.orders.values())), ("trades", account.trades)):
        highest = prior.get(name, 0) + len(values)
        require(
            all(0 < int(r["id"]) <= highest and str(int(r["id"])) == r["id"] for r in values)
            and len({r["id"] for r in values}) == len(values),
            "invalid paper sequence",
        )
    require(
        all(wire_id(venue, cid) == o["clientOrderId"] for cid, o in account.orders.items()),
        "paper client mismatch",
    )
    allocations = [(k, a) for k, a in runtime._items() if a.market["venue"] == venue]
    reports, _ = plan(
        runtime,
        dict(
            venue=venue,
            account=account.account,
            revision=row["revision"],
            complete=True,
            balances=account.balances(),
            trades=account.trades,
            open=[o for o in account.orders.values() if o["status"] == "open"],
            closed=[o for o in account.orders.values() if o["status"] != "open"],
        ),
        allocations,
    )
    require(not reports, "reconcile paper activity before rollover")
    through = {k: last for k, a in allocations if (last := _cut(a))}
    require(bool(through), "no settled paper rounds")
    orders = account.orders.copy()
    retired = set()
    for key, cutoff in through.items():
        for oid, b in runtime.allocations[key].bindings.items():
            if oid <= cutoff and b["attempted"]:
                retired.add(orders.pop(b["client_id"])["id"])
    last_trade = dict(prior.get("last_trade", {}))
    retained = []
    for t in account.trades:
        if t["order"] in retired:
            symbol = t["symbol"]
            last_trade[symbol] = max(last_trade.get(symbol, 0), t["timestamp"])
        else:
            retained.append(t)
    removed = len(account.trades) - len(retained)
    marker = dict(
        id=segment,
        orders=prior.get("orders", 0) + len(retired),
        trades=prior.get("trades", 0) + removed,
        last_trade=last_trade,
    )
    row.update(archived=marker, orders=orders, trades=retained, revision=row["revision"] + 1)
    return dict(through=through, marker=store.identity(marker), orders=len(retired), trades=removed)


def rollover(runtime: Runtime, workspace: Path, request: dict[str, Any]) -> dict[str, Any]:
    venue = identifier(request, "venue")
    actor, reason = identifier(request, "actor"), identifier(request, "reason")
    require(
        request.get("confirmed") is True and bool(actor.strip() and reason.strip()),
        "confirm paper rollover",
    )
    require(
        venue in runtime._venue_orders and venue not in runtime.fixture_venues,
        "invented venue required",
    )
    require(
        not any(c["venue"] == venue for c in runtime.commands.values()), "pending paper commands"
    )
    try:
        lease = store.lock_paper_workspace(workspace, create=False)
    except BlockingIOError as error:
        raise store.StoreError("paper workspace already owned") from error
    try:
        if store._exists(lease.fd, "venue.bin.partial"):
            raise store.StoreError("recover the interrupted venue image before rollover")
        return _rollover(runtime, lease, venue, actor, reason)
    finally:
        os.close(lease.fd)


def _rollover(
    runtime: Runtime, lease: store.PaperWorkspace, venue: str, actor: str, reason: str
) -> dict[str, Any]:
    workspace = lease.path
    verify_archives(runtime, workspace, lease=lease)
    before = store.venue_hash(workspace, workspace=lease)
    image = store.read_snapshot(workspace, "venue.bin", workspace=lease)
    rows = image["venues"]
    require(
        image["run_id"] == runtime.run_id
        and image["digest"] == store.venue_digest(rows)
        and rows.keys() == runtime._venue_orders.keys()
        and all(
            row["account"] == v["account"]
            and (store.identity(row["archived"]) if "archived" in row else None)
            == runtime.paper_archives.get(v["id"])
            for v in runtime.config["venues"]
            for row in (rows[v["id"]],)
        ),
        "invalid paper generation",
    )
    segment = secrets.token_hex(16)
    next_rows = dict(rows)
    next_rows[venue] = dict(rows[venue])
    result = _retire(runtime, venue, next_rows[venue], segment)
    archive = workspace / "rollovers" / segment
    backup = runtime.store.backup(archive, workspace=lease)
    store.prepare_venues(archive, runtime.run_id, rows, workspace=lease)()
    require(
        store.venue_hash(archive, workspace=lease) == before, "paper archive verification failed"
    )
    stage = archive / "next"
    store.prepare_venues(stage, runtime.run_id, next_rows, workspace=lease)()
    after = store.venue_hash(stage, workspace=lease)
    saved = store.read_snapshot(stage, "venue.bin", workspace=lease)
    require(
        saved["run_id"] == runtime.run_id
        and saved["venues"] == next_rows
        and saved["digest"] == store.venue_digest(next_rows),
        "paper staging verification failed",
    )
    receipt = dict(
        type="paper_rollover",
        id=segment,
        venue=venue,
        actor=actor,
        reason=reason,
        before=before,
        after=after,
        backup=backup,
        **result,
    )
    runtime._guard_owner()
    require(store.venue_hash(workspace, workspace=lease) == before, "paper account changed")
    runtime._commit(receipt, [])
    apply_rollover(runtime, receipt)
    runtime._venue_orders[venue] -= result["orders"]
    store.finish_rollover(workspace, receipt, lease=lease)
    return dict(
        venue=venue,
        archive=str(archive),
        backup=backup,
        orders=result["orders"],
        trades=result["trades"],
        allocations=len(result["through"]),
    )
