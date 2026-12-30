"""Materialize reviewed public spot announcements for one replay's exact roster.

This is the reproducible offline part of collecting notices. The checked-in table
contains only extracted numerical facts, not cached HTML or executable parsers.
No observed "before" value is extended backwards to an unobserved date.
"""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

SOURCE = Path(__file__).resolve().parents[1] / "research" / "market_rules_notices_v1.json"
HOSTS = {
    "gate": "www.gate.com",
    "kucoin": "www.kucoin.com",
    "okx": "www.okx.com",
    "htx": "www.htx.com",
    "xt": "xtsupport.zendesk.com",
    "bitfinex": "www.bitfinex.com",
    "bingx": "bingx.com",
}
RULES = {"amount_tick", "price_tick", "min_amount", "min_cost", "max_amount", "max_cost"}


def _bytes(data: object) -> bytes:
    return (json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


def _write(path: Path, data: bytes) -> None:
    if path.exists() and path.read_bytes() == data:
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def collect(source: Path, roster: Path, output: Path) -> dict[str, dict[str, object]]:
    facts = json.loads(source.read_bytes())
    if facts["schema"] != "grid-spot-rule-notices-v1" or facts["coverage"].keys() != HOSTS.keys():
        raise ValueError("unrecognized spot rule facts")
    ids = {s["id"] for s in json.loads(roster.read_bytes())["sources"]}
    if {s.split(":")[0] for s in ids} != HOSTS.keys():
        raise ValueError("expected all seven spot venues")
    snapshots = output / "evidence"
    snapshots.mkdir(parents=True, exist_ok=True)
    seen = set()
    notices = []
    for table in facts["notices"]:
        uri = urlsplit(table["url"])
        venue = next((v for v, host in HOSTS.items() if uri.netloc == host), None)
        if uri.scheme != "https" or not venue:
            raise ValueError("unrecognized notice host")
        date = datetime.strptime(table["effective_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        if not datetime(2024, 11, 1, tzinfo=UTC) <= date < datetime(2026, 11, 1, tzinfo=UTC):
            raise ValueError("outside study")
        policy = table["order_policy"]
        if policy not in {"preserve", "cancel", "cancel_off_tick"}:
            raise ValueError("unknown order handling")
        keys = table["fields"]
        if keys[0] != "base" or len(set(keys)) != len(keys):
            raise ValueError("ambiguous columns")
        if any(k.removeprefix("previous_") not in RULES for k in keys[1:]):
            raise ValueError("unknown rule")
        evidence = _bytes(
            {
                "source_format": facts["source_format"],
                "survey_date_utc": facts["survey_date_utc"],
                **table,
            }
        )
        digest = hashlib.sha256(evidence).hexdigest()
        path = snapshots / f"{digest}.json"
        _write(path, evidence)
        for row in table["rows"]:
            pair = f"{venue}:{row[0]}/USDT"
            props = dict(zip(keys[1:], row[1:], strict=True))
            if any(
                not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", x) or not x.strip("0.")
                for x in props.values()
            ):
                raise ValueError(f"invalid decimal: {pair}")
            changes = {k: v for k, v in props.items() if k in RULES}
            previous = {k[9:]: v for k, v in props.items() if k.startswith("previous_")}
            if not changes or not previous.keys() <= changes.keys():
                raise ValueError("orphan previous value")
            for key in changes:
                ident = (pair, date, key)
                if ident in seen:
                    raise ValueError(f"duplicate notice for {ident}")
                seen.add(ident)
            if pair not in ids:
                continue
            record = {
                "id": pair,
                "effective_ms": int(date.timestamp()) * 1000,
                "url": table["url"],
                "cancel": policy == "cancel",
                "changes": changes,
                "previous": previous,
                "evidence_path": str(path.relative_to(output)),
                "evidence_sha256": digest,
            }
            if policy == "cancel_off_tick":
                record["cancel_off_tick"] = True
            notices.append(record)
    notices.sort(key=lambda r: (r["id"], r["effective_ms"], r["url"]))
    coverage = {}
    for venue, review in facts["coverage"].items():
        rows = [n for n in notices if n["id"].startswith(venue + ":")]
        coverage[venue] = {
            **review,
            "complete": False,
            "archive_pairs": sum(s.startswith(venue + ":") for s in ids),
            "pairs_with_notices": len({n["id"] for n in rows}),
            "notices": len({n["url"] for n in rows}),
            "updates": len(rows),
        }
    _write(output / "coverage.json", _bytes(coverage))
    _write(output / "notices.json", _bytes(notices))
    return coverage


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    coverage = collect(args.source, args.plan, args.output)
    print(json.dumps({v: data["updates"] for v, data in coverage.items()}))


if __name__ == "__main__":
    main()
