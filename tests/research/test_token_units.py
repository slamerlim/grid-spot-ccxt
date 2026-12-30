"""Reviewed raw-unit boundaries cannot be borrowed by another market or source."""

import json
from pathlib import Path
from typing import Any

import pytest

from scripts import token_units
from scripts.module1_selection.audit import RECORD
from scripts.research_sweep_matrix import _digest

PUMP: dict[str, Any] = {
    "id": "gate:PUMP3L/USDT",
    "sha256": "e94239a23ad6771487c45528bf20b7257113a82b4f2a3273aabcb10668ff5ffe",
    "first_ms": 1766987940000,
    "last_ms": 1766995200000,
}


def test_boundaries_and_ratios_are_source_specific_and_not_windowed() -> None:
    route = {
        "id": "gate:ROUTE/USDT",
        "sha256": "54efab7985df50a7b60d30f1995fa53bc0875da39aabd6741c4a9a2013a8743e",
        "first_ms": 1724209200000,
        "last_ms": 1725516000000,
    }
    old, pump = token_units.token_events([PUMP, route])
    assert old["id"] == route["id"]
    assert old["suspension_ms"] < old["before_ms"]
    assert (old["old_units"], old["new_units"]) == (100, 3333)
    assert pump == {
        "id": PUMP["id"],
        "sha256": PUMP["sha256"],
        "before_ms": PUMP["first_ms"],
        "at_ms": PUMP["last_ms"],
        "suspension_ms": 1766988000000,
        "old_units": 1000,
        "new_units": 1,
        "url": "https://www.gate.com/announcements/article/48913",
    }
    # Conditional balance on KuCoin and a mixed-unit candle on XT are not supported.
    assert token_units.token_events([{"id": "kucoin:ROUTE/USDT"}, {"id": "xt:AZNX/USDT"}]) == []


def test_gate_mergers_have_distinct_announced_ratios() -> None:
    rows = json.loads(token_units.CALENDAR.read_bytes())["events"]
    matches = [r for r in rows if r["url"].endswith("/41694")]
    assert {r["id"] for r in matches} >= {"gate:ATOM3S/USDT", "gate:CAKE3S/USDT"}
    assert all((r["old_units"], r["new_units"]) == (1000, 1) for r in matches)
    for article, symbol in (("32806", "SUSHI3S"), ("41035", "ICP3S")):
        assert any(
            r["id"] == f"gate:{symbol}/USDT"
            and r["url"].endswith("/" + article)
            and (r["old_units"], r["new_units"]) == (100, 1)
            for r in rows
        )


def test_scope_of_fractional_cost_warning(tmp_path: Path) -> None:
    template = tmp_path / "route.json"
    route = next(
        e
        for e in json.loads(token_units.CALENDAR.read_bytes())["events"]
        if e["id"] == "gate:ROUTE/USDT"
    )
    plan = dict(
        schema="grid-research-sweep-plan-v1",
        execution_model="limit_orders_v1",
        start_ms=route["suspension_ms"] - 60_000,
        end_ms=1793491200000,
        sources=[
            dict(
                id=route["id"],
                sha256=route["sha256"],
                first_ms=route["before_ms"],
                last_ms=route["at_ms"],
            )
        ],
        configurations=[dict(id="A")],
    )
    template.write_text(json.dumps(plan))
    with pytest.warns(RuntimeWarning, match="gate:ROUTE/USDT.*non-decimal cost"):
        token_units.prepare_plan(template, tmp_path / "crossing")
    template.write_text(json.dumps(dict(plan, start_ms=1730419200000)))
    after = token_units.prepare_plan(template, tmp_path / "after")
    assert json.loads(after.read_bytes())["token_units_v1"] == [route]


@pytest.mark.parametrize(
    "conflict",
    [
        {"sha256": "0" * 64},
        {"first_ms": PUMP["first_ms"] + 60000},
        {"last_ms": PUMP["last_ms"] - 60000},
        {"venue": "other"},
        {"symbol": "PUMP/USDT"},
    ],
)
def test_source_changes_require_review(conflict: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="match source"):
        token_units.token_events([PUMP | conflict])


def test_invalid_event_or_overlap_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (pump,) = token_units.token_events([PUMP])
    path = tmp_path / "actions.json"
    monkeypatch.setattr(token_units, "CALENDAR", path)
    for events in [
        [pump, pump],
        [pump | {"old_units": True}],
        [pump | {"new_units": 10**12 + 1}],
        [pump | {"before_ms": pump["at_ms"]}],
        [pump | {"suspension_ms": pump["at_ms"] + 60000}],
        [pump | {"suspension_ms": pump["before_ms"] + 1}],
        [pump | {"url": "https://www.gate.com.evil.invalid/article/48913"}],
    ]:
        path.write_text(json.dumps({"schema": "grid-token-units-v1", "events": events}))
        with pytest.raises(ValueError, match="Invalid token unit"):
            token_units.token_events([PUMP])


def test_new_features_and_replay_bind_only_traded_sources(tmp_path: Path) -> None:
    # The helper reads endpoints. The engine is responsible for full SHA-256 validation.
    raw = tmp_path / "bars.bin"
    data = RECORD.pack(PUMP["first_ms"], 1, 1, 1, 1) + RECORD.pack(PUMP["last_ms"], 2, 2, 2, 2)
    raw.write_bytes(data)
    sources = [
        dict(id=PUMP["id"], sha256=PUMP["sha256"], path=str(raw), records=2, trade=True),
        dict(id="bitfinex:SUN/USD", sha256="0" * 64, records=3, trade=False),
    ]
    manifest = _digest(sources)
    span = dict(start_ms=1766988000000, end_ms=1766998800000)
    base = tmp_path / "original.json"
    original = json.dumps(
        dict(
            schema=token_units.FEATURE_SCHEMA,
            sources=sources,
            source_manifest_sha256=manifest,
            bar_minutes=30,
            **span,
        )
    )
    base.write_text(original)
    feature = token_units.prepare_plan(base, tmp_path / "features")
    bound = json.loads(feature.read_bytes())
    assert bound["sources"] == sources
    assert bound["token_units_v1"] == token_units.token_events([PUMP])
    part = Path(bound.pop("output_file"))
    part.touch()
    digest = _digest(bound)
    receipt = tmp_path / "receipt.json"
    parts = [dict(path=str(part), sha256="1" * 64, plan_sha256=digest)]
    result = dict(
        schema="grid-portfolio-selection-feature-receipt-v2",
        plan_sha256=digest,
        source_manifest_sha256=manifest,
        parts=parts,
        scanned_records=5,
        frame_count=6,
        bar_minutes=30,
        trade_count=1,
    )
    receipt.write_text(json.dumps(result))
    replay = tmp_path / "old-replay.json"
    replay.write_text(
        json.dumps(
            dict(
                schema="grid-research-sweep-plan-v1",
                execution_model="limit_orders_v1",
                resume=True,
                configurations=[dict(id="A")],
                sources=[PUMP],
                selection_features={"path": "old.bin"},
                **span,
            )
        )
    )
    output = tmp_path / "replay"
    with pytest.raises(ValueError, match="--features"):
        token_units.prepare_plan(replay, output)
    out = token_units.prepare_plan(replay, output, [feature, receipt])
    plan = json.loads(out.read_bytes())
    assert plan["selection_features"] == {"parts": parts}
    assert plan["token_units_v1"] == bound["token_units_v1"]
    assert plan["output_dir"] == str(output / "engine") and plan["resume"] is False
    assert base.read_text() == original and raw.read_bytes() == data
    with pytest.raises(FileExistsError):
        token_units.prepare_plan(base, tmp_path / "features")
    receipt.write_text(json.dumps(dict(result, plan_sha256="0" * 64)))
    with pytest.raises(ValueError, match="Stale"):
        token_units.prepare_plan(replay, tmp_path / "stale", [feature, receipt])
    assert not (tmp_path / "stale").exists()
