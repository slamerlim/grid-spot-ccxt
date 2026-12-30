"""Spot product admission shared with the compiled replay and paper owner."""

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_RAW = Path(__file__).with_name("instrument_policy.json").read_bytes()
INSTRUMENT_POLICY_SHA256 = hashlib.sha256(_RAW).hexdigest()
_POLICY = json.loads(_RAW)
if _POLICY["schema"] != "grid-instrument-policy-v1":
    raise ValueError("unsupported instrument policy")
_MULTIPLIER = re.compile(
    r"[0-9](?:" + "|".join(map(re.escape, _POLICY["multiplier_endings"])) + r")$"
)
_DIRECTION = tuple(_POLICY["direction_suffixes"])
_PRODUCT = re.compile(
    r"leveraged[ _-]*(?:token|etf|etp|product)|(?:[二三四五十]|[1-9])倍[多空]"
    r"|(?:-?\d+(?:\.\d+)?\s*[x×]\s*(?:long|short|bull|bear|inverse|leveraged)"
    r"|(?:long|short|bull|bear|inverse|leveraged)\s*-?\d+(?:\.\d+)?\s*[x×])",
    re.I,
)


def _explicit_leverage(venue: str, market: Mapping[str, Any]) -> bool:
    # Margin availability and limits.leverage are account features, not product flags.
    info = market.get("info")
    if not isinstance(info, Mapping):
        info = {}
    if venue == "htx" and ("etp" in str(info.get("tags", "")).lower() or info.get("underlying")):
        return True
    for row in (market, info):
        for key in (
            "leveraged",
            "isLeveraged",
            "isLeveragedToken",
            "leveragedToken",
            "isEtp",
            "isETP",
        ):
            if str(row.get(key, "")).lower() in ("true", "1", "yes"):
                return True
        for key in ("base_name", "baseName", "fullName", "name", "productType", "tags"):
            if _PRODUCT.search(str(row.get(key, ""))):
                return True
    return False


def instrument_exclusion(venue: str, base: str, market: Mapping[str, Any] | None = None) -> str:
    """Return an exclusion reason or an empty string. Explicit evidence always wins."""
    venue = _POLICY["venue_aliases"].get(venue.lower(), venue.lower())
    asset = base.upper()
    if market is not None and _explicit_leverage(venue, market):
        return "embedded_leverage"
    if asset in _POLICY["leveraged_funds"].get(venue, ()):
        return "leveraged_fund"
    if _MULTIPLIER.search(asset):
        return "embedded_leverage"
    if asset.endswith(_DIRECTION) and asset not in _POLICY["reviewed_plain"].get(venue, ()):
        return "suspect_leveraged_name"
    return ""
