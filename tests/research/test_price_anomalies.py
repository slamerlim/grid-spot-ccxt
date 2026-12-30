"""A reviewed bad tick is neither a mark nor an executable price."""

import struct
from pathlib import Path
from typing import Any

import pytest

from scripts import price_anomalies as calendar

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, run_failure
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import fills
from .test_sweep_listing_study import _plan

Row = dict[str, Any]


def _example(root: Path, order: str, phases: str) -> Row:
    p = _plan(root, "base", "eqb", ceiling=50)
    p.update(start_ms=START, end_ms=START + 180000, intraminute_order_v1=order)
    events = []
    for s in p["sources"]:
        raw = Path(s["path"]).read_bytes()
        events.append(
            dict(
                id=s["id"],
                at_ms=START + 60000,
                index=1,
                phases=phases,
                raw=raw[24:48].hex(),
                previous_bits=struct.unpack("<I", raw[20:24])[0],
                sha256=s["sha256"],
                evidence_sha256="aa" * 32,
            )
        )
    rev = dict(schema=calendar.SCHEMA, events=events)
    p["price_anomalies_v1"] = dict(rev, calendar_sha256=calendar.digest(rev))
    return p


def test_previous_reference_and_peer_guards() -> None:
    prices = [1.0, 100.0, 0.01, 1.0]
    assert calendar.reject_phases(prices, [1.0] * 5, [1.0] * 2) == "HL"
    assert calendar.reject_phases(prices, [1.0] * 5, [1.0]) == ""
    assert calendar.reject_phases(prices, [1.0] * 5, [3.0] * 2) == ""
    assert calendar.reject_phases([1, 99, 0.011, 1], [1.0] * 5, [1.0] * 2) == ""


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("fast", [False, True])
def test_bad_bar_cannot_buy_and_other_bars_still_trade(
    engine: Path, tmp_path: Path, order: str, fast: bool
) -> None:
    p = _example(tmp_path, order, "OHLC")
    p.update(selection_optimizations=fast)
    prior = dict(p, output_dir=str(tmp_path / "unadjusted" / "engine"))
    del prior["price_anomalies_v1"]
    _result(engine, prior, tmp_path / "unadjusted")
    assert len(fills(tmp_path / "unadjusted")) > 1
    row = _result(engine, p, tmp_path / "full")
    assert not fills(tmp_path / "full")
    check_restart(engine, tmp_path, p, row, stop=2)


@pytest.mark.parametrize(
    "field", ["raw", "previous_bits", "phases", "id", "sha256", "index", "at_ms", "calendar_sha256"]
)
def test_reject_invalid_exception(engine: Path, tmp_path: Path, field: str) -> None:
    p = _example(tmp_path, "OHLC", "L")
    event = p["price_anomalies_v1"]["events"][0]
    if field == "calendar_sha256":
        p["price_anomalies_v1"][field] = "00" * 32
    else:
        event[field] = 0 if type(event[field]) is int else "x"
        rev = p["price_anomalies_v1"]
        rev.pop("calendar_sha256")
        rev["calendar_sha256"] = calendar.digest(rev)
    run_failure(engine, p, tmp_path / "bad")


def test_scan_uses_prior_named_asset_and_protects_rank_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hashlib import sha256

    from scripts import mr_inputs

    monkeypatch.setattr(mr_inputs, "DATASETS", tmp_path)
    start = START - START % calendar.INTERVAL
    sources = []
    for venue in ("gate", "kucoin", "htx"):
        path = tmp_path / f"{venue}.bin"
        # At the target timestamp peer markets also rise by 1000x. A detector
        # using their closes from the same minute would miss this exception.
        binary = b"".join(
            struct.pack(
                "<qffff",
                start + 60_000 * i,
                *(
                    (1, 1000, 1, 1000)
                    if i == 5 and venue == "gate"
                    else (1000,) * 4
                    if i == 5
                    else (1,) * 4
                ),
            )
            for i in range(7)
        )
        path.write_bytes(binary)
        sources.append(
            dict(
                id=f"{venue}:AAA/USDT",
                symbol="AAA/USDT",
                venue=venue,
                path=str(path),
                records=7,
                sha256=sha256(binary).hexdigest(),
            )
        )
    plan = dict(
        sources=sources,
        start_ms=start,
        end_ms=start + 420_000,
        token_units_v1=[],
        renames_v1=dict(events=[]),
        asset_identity_v1=[],
        delistings_v1=dict(events=[]),
    )
    data, evidence = calendar.build(plan)
    event = data["events"][0]
    assert event["phases"] == "HC" and event["id"] == "gate:AAA/USDT"
    assert len(data["events"]) == 3
    assert event["evidence_sha256"] == calendar.digest(evidence[0])
    rev = dict(data, calendar_sha256=calendar.digest(data))
    monkeypatch.setattr(calendar, "load", lambda: rev)
    calendar.validate(rev)
    calendar.validate_inputs(dict(plan, price_anomalies_v1=rev))
    with pytest.raises(ValueError, match="rebuild ranking"):
        calendar.validate_inputs(
            dict(plan, sources=[dict(s, records=6) for s in sources], price_anomalies_v1=rev)
        )
    unit = dict(id=event["id"], before_ms=start, at_ms=event["at_ms"])
    with pytest.raises(ValueError, match="conflicts"):
        calendar.validate_inputs(dict(plan, price_anomalies_v1=rev, token_units_v1=[unit]))
    change = dict(venue="htx", ticker="AAA", asset_id="separate", at_ms=start)
    assert not calendar.build(dict(plan, asset_identity_v1=[change]))[0]["events"]
    with pytest.raises(ValueError, match="checksum"):
        calendar.validate(dict(rev, calendar_sha256="0" * 64))
