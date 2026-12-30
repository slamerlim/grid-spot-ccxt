"""The reviewed facts retain the distinction between a tick and a minimum."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts.collect_market_rules import HOSTS, SOURCE, collect


def _plan(root: Path) -> Path:
    path = root / "plan.json"
    sources = [{"id": f"{venue}:TEST/USDT"} for venue in HOSTS]
    sources += [{"id": pair} for pair in ("kucoin:SHM/USDT", "gate:SNTR/USDT", "okx:OL/USDT")]
    path.write_text(json.dumps({"sources": sources}))
    return path


def test_facts_preserve_only_admitted_pairs_and_known_fields(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    coverage = collect(SOURCE, plan, tmp_path)
    first = (tmp_path / "notices.json").read_bytes()
    assert len(coverage) == 7 and not any(c["complete"] for c in coverage.values())
    assert coverage["bingx"]["updates"] == 0
    events = {n["id"]: n for n in json.loads(first)}
    assert set(events) == {"kucoin:SHM/USDT", "gate:SNTR/USDT", "okx:OL/USDT"}
    sntr = events["gate:SNTR/USDT"]
    assert sntr["effective_ms"] == 1750406400000
    assert not sntr["cancel"] and sntr["changes"] == {"price_tick": "0.00001"}
    shm = events["kucoin:SHM/USDT"]
    assert shm["effective_ms"] == 1780653600000
    assert shm["changes"] == {"price_tick": "0.00000001", "amount_tick": "1", "min_amount": "1000"}
    assert "min_amount" not in shm["previous"]
    assert events["okx:OL/USDT"]["cancel_off_tick"] is True
    for event in events.values():
        raw = (tmp_path / event["evidence_path"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == event["evidence_sha256"]
        assert json.loads(raw)["url"] == event["url"]
    collect(SOURCE, plan, tmp_path)
    assert first == (tmp_path / "notices.json").read_bytes()


@pytest.mark.parametrize("failure", ["duplicate", "invalid decimal", "unrecognized notice host"])
def test_invalid_source_cannot_replace_output(tmp_path: Path, failure: str) -> None:
    source = tmp_path / "wrong.json"
    facts = json.loads(SOURCE.read_bytes())
    fact = facts["notices"][0]
    if failure == "duplicate":
        facts["notices"].append(fact)
    elif failure == "invalid decimal":
        fact["rows"][0][1] = "0.000"
    else:
        fact["url"] = "https://unverified.example/ticks"
    source.write_text(json.dumps(facts))
    plan = _plan(tmp_path)
    with pytest.raises(ValueError, match=failure):
        collect(source, plan, tmp_path)
    assert not (tmp_path / "notices.json").exists()
