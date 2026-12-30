"""Offline sensitivity study using a later, explicitly assumed XT rule snapshot."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from grid.instruments import instrument_exclusion
from scripts.mr_inputs import canonical, link_calendar, reviewed_events, write
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest, _window_records
from scripts.results_accounting import verified
from scripts.run_global_tp_release import WINDOWS
from scripts.stability_metrics import _cover

Row = dict[str, Any]
SNAPSHOT = Path("/opt/grid_mr/markets/20261225/xt.json.gz")
SNAPSHOT_SHA = "9385c6dfee10ba369cd1f7efe2050dc19582b825e0198c95754cf7fe58f488d1"
SOURCE_SHA = "4563831e8ee68c8d340f46c9ddc5df1acc7e69482445ac9144911e97d867855a"
MASK_SHA = "39a4500cd837c15bd3ba1dbf38c7813cfb4e5ef0da699d2b9908a9592db21081"
SOURCE_COUNT = 5655
ADDED = 443
RECORDS = {"annual": 1767258433, "continuous": 2904029926}


def inventory(sources: list[Row]) -> str:
    return _digest(sorted((s["id"], s["sha256"]) for s in sources))


def source_count(plan: Row) -> int:
    """Only the exact separately verified XT sub-study may exceed the old 5212 inputs."""
    if len(plan.get("sources", [])) != SOURCE_COUNT:
        return 5212
    require(
        plan["configurations"]
        and all(c["id"].endswith("-xt") and c.get("mr_v1") for c in plan["configurations"])
        and inventory(plan["sources"]) == SOURCE_SHA,
        "unrecognized extended XT experiment",
    )
    return SOURCE_COUNT


def coverage(masks: list[list[int]], count: int, root: Path) -> list[list[int]]:
    """The extension adds three XT months. Reproduce the frozen UTC mask from its receipt."""
    if count == 5212:
        return masks
    require(count == SOURCE_COUNT and len(masks) in (12, 24), "wrong XT study")
    full: list[list[int]] = json.loads((root / "xt-assumptions.json").read_bytes())[
        "observed_day_masks"
    ]
    require(_digest(full) == MASK_SHA, "XT coverage differs from verified timestamps")
    return full[-len(masks) :]


def _rules(market: Row) -> Row:
    # No separate min amount is reported for these pairs. At least one
    # amount increment and the full notional are enforced at each level.
    amount = market["limits"]["amount"]
    cost = market["limits"]["cost"]
    require(
        market["spot"]
        and market["quote"] == "USDT"
        and amount["min"] is None
        and amount["max"] is None
        and cost["max"] is None,
        "unexpected XT constraints",
    )
    fields = dict(
        price_tick=market["precision"]["price"],
        amount_tick=market["precision"]["amount"],
        min_cost=cost["min"],
    )
    require(all(v and Decimal(str(v)) > 0 for v in fields.values()), "missing minimum or tick")
    return dict(
        price_mode="tick",
        min_amount="0",
        **{k: format(Decimal(str(v)).normalize(), "f") for k, v in fields.items()},
    )


def _additions(features: Row, snapshot: Path) -> tuple[list[Row], Row]:
    import numpy as np

    with gzip.open(verified(snapshot, SNAPSHOT_SHA)) as stream:
        data = json.load(stream)
    require(data["venue"] == "xt" and data["precisionMode"] == 4, "unexpected XT snapshot")
    markets = [m for m in data["markets"] if m["spot"] and m["quote"] == "USDT"]
    spot = {m["base"]: m for m in markets}
    require(len(spot) == len(markets), "ambiguous XT snapshot")
    from scripts.token_units import CALENDAR

    excluded = {e["id"]: e["reason"] for e in json.loads(CALENDAR.read_bytes())["excluded"]}
    masks = _cover(24)["observed_day_masks"]
    first, end = WINDOWS["continuous"]
    added: list[Row] = []
    skipped = {}
    for s in features["sources"]:
        if s["venue"] != "xt" or s["quote"] != "USDT" or s["trade"]:
            continue
        k = s["id"]
        market = spot.get(s["base"])
        if not market:
            skipped[k] = "no_market"
            continue
        reason = instrument_exclusion("xt", s["base"], market)
        if reason or k in excluded or not market["limits"]["cost"]["min"]:
            skipped[k] = reason or excluded.get(k) or "no_minimum_cost"
            continue
        path = verified(Path(s["path"]), s["sha256"])
        require(path.stat().st_size == s["records"] * 24, "XT candle count mismatch")
        bars = np.memmap(path, mode="r", dtype=[("ms", "<i8"), ("ohlc", "<f4", 4)])
        stamps = bars["ms"]
        window = stamps[stamps.searchsorted(first) : stamps.searchsorted(end)]
        if not window.size:
            skipped[k] = "no_candles"
            continue
        for day in np.unique(window // 86400000):
            t = datetime.fromtimestamp(int(day) * 86400, UTC)
            masks[(t.year - 2024) * 12 + t.month - 11][-1] |= 1 << (t.day - 1)
        added.append(
            dict(
                id=k,
                path=s["path"],
                venue="xt",
                symbol=market["symbol"],
                rules=_rules(market),
                records=s["records"],
                bytes=path.stat().st_size,
                sha256=s["sha256"],
                first_ms=int(stamps[0]),
                last_ms=int(stamps[-1]),
            )
        )
        require(k == "xt:" + market["symbol"], "ambiguous XT symbol")
        s["trade"] = True
    require(
        len(added) == ADDED and _digest(masks) == MASK_SHA,
        "XT coverage mismatch",
    )
    return added, dict(
        snapshot_sha256=SNAPSHOT_SHA,
        snapshot_at=data["fetched"],
        ccxt=data["ccxt"],
        assumption="later_spot_terms_at_start",
        observed_day_masks=masks,
        skipped=skipped,
        added=[s["id"] for s in added],
    )


def extend(root: Path, snapshot: Path) -> None:
    """Promote already verified topology sources. Keep all original replay terms untouched."""
    features = json.loads((root / "features/plan.json").read_bytes())
    added, evidence = _additions(features, snapshot)
    features["source_manifest_sha256"] = _digest(features["sources"])
    features["output_file"] = str(root / "features/features.bin")
    write(root / "features/plan.json", features)
    write(root / "xt-assumptions.json", evidence)
    calendar = json.loads((root / "calendar.json").read_bytes())
    calendar["xt_snapshot_sha256"] = SNAPSHOT_SHA
    calendar["events"].extend(
        dict(
            id=s["id"],
            at_ms=WINDOWS["continuous"][0],
            rules=s["rules"],
            sha256=s["sha256"],
            assumed=sorted(set(s["rules"]) - {"price_mode"}),
            block_buy=False,
            cancel=False,
        )
        for s in added
    )
    link_calendar(root / "calendar.json", canonical(calendar))
    original = json.loads((root / "templates/24-ohlc.json").read_bytes())["sources"]
    sources = sorted(original + added, key=lambda s: s["id"])
    require(
        inventory(sources) == SOURCE_SHA
        and [s["id"] for s in sources] == sorted(s["id"] for s in features["sources"] if s["trade"])
        and reviewed_events(sources) == features["token_units_v1"],
        "extended XT input mismatch",
    )
    rules = dict(policy="B1", sha256=_digest(calendar), events=calendar["events"])
    for path in sorted((root / "templates").glob("*.json")):
        plan = json.loads(path.read_bytes())
        require(plan["sources"] == original, "different XT baseline")
        write(path, dict(plan, sources=sources, market_rules_v1=rules))
    counts = {k: _window_records(sources, span) for k, span in WINDOWS.items()}
    require(counts == RECORDS, "wrong XT record counts")
    old = json.loads((root / "records.json").read_bytes())
    ledger = root / "tools/verify_packets.py"
    text = ledger.read_text()
    # Bind the exact input roster and window counts. Keep the financial
    # checks and cumulative fill/cash assertions byte-for-byte unchanged.
    for match, new, expected in [
        (inventory(original), SOURCE_SHA, 1),
        ("== 5212", f"== {SOURCE_COUNT}", 2),
        *((str(old[k]), str(counts[k]), 1) for k in counts),
    ]:
        require(text.count(match) == expected, "unexpected MR ledger version")
        text = text.replace(match, new)
    ledger.write_text(text)
    write(root / "records.json", counts)
