from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from fractions import Fraction
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from scripts.futures_portfolio_panel import (
    BAR,
    FUNDING,
    FUNDING_PERIOD,
    FX_SCHEMA,
    MINUTE,
    PANEL_SCHEMA,
    PATHS,
    VENUES,
    Panel,
    Sleeve,
    _read_sleeve,
    _select,
    _validate_funding,
    _validate_prices,
    load_panel,
    portfolio_months,
    slice_dataset,
)


def _ms(year: int, month: int) -> int:
    return int(datetime(year, month, 1, tzinfo=UTC).timestamp()) * 1000


def _ref(path: Path) -> dict[str, str]:
    with path.open("rb") as data:
        sha = hashlib.file_digest(data, "sha256").hexdigest()
    return {"path": str(path), "sha256": sha}


def _json(path: Path, value: Any) -> dict[str, str]:
    path.write_text(json.dumps(value))
    return _ref(path)


def _sleeves(start: int, end: int, rates: dict[int, Fraction]) -> list[Sleeve]:
    return [
        Sleeve(
            venue,
            f"{venue}-{base}",
            base,
            "USDt0" if venue == "bitfinex" else "USDT",
            Path(f"{venue}-{base}.json"),
            "0" * 64,
            start,
            end,
            {},
            {},
            rates,
        )
        for venue, base in product(VENUES, ("ETH", "BTC"))
    ]


def test_prefers_36_common_months_then_latest_12_and_btc() -> None:
    rates = {
        _ms(year, month): Fraction(5, 4) for year, month in product(range(2023, 2028), range(1, 13))
    }
    start, end = _ms(2023, 1), _ms(2027, 1)
    sleeves = _sleeves(start, end, rates)
    full = _select(sleeves, rates)
    assert full.boundaries[0] == _ms(2024, 1)
    assert full.boundaries[-1] == end
    assert len(full.boundaries) == 37
    assert all(sleeve.base == "BTC" for sleeve in full.sleeves)
    del rates[_ms(2025, 1)]
    fallback = _select(sleeves, rates)
    assert fallback.boundaries[0] == _ms(2026, 1)
    assert len(fallback.boundaries) == 13
    del rates[_ms(2026, 7)]
    older = _select(sleeves, rates)
    assert older.boundaries[-1] == _ms(2026, 6)


def _dataset(
    directory: Path, venue: str, trade: Path, mark: Path, funding: Path, start: int, end: int
) -> dict[str, str]:
    directory.mkdir()
    tapes: dict[str, dict[str, Any]] = {}
    for kind, tape in (("trade", trade), ("mark", mark), ("funding", funding)):
        local = directory / f"{kind}.bin"
        local.hardlink_to(tape)
        tapes[kind] = dict(_ref(local), path=local.name)
    tapes["funding"].update(coverage_start_ms=start, coverage_end_ms=end, rate_scale=10**16)
    return _json(
        directory / "dataset.json",
        dict(
            schema="grid-futures-dataset-v1",
            venue=venue,
            base="BTC",
            symbol=f"{venue}-BTC",
            settlement="USDt0" if venue == "bitfinex" else "USDT",
            start_ms=start,
            end_ms=end,
            rules_from_ms=start,
            rule_basis="snapshot",
            rules=dict(
                tick="0.1",
                lot="1",
                min_lots="1",
                min_notional="0",
                multiplier="0.001",
                taker_fee="0.001",
                liquidation_fee="0.001",
                tier_unit="quote",
                tiers=[
                    dict(
                        cap="1000",
                        initial_rate="0.1",
                        maintenance_rate="0.01",
                        maintenance_deduction="0",
                        max_leverage="10",
                    )
                ],
            ),
            **tapes,
        ),
    )


def test_starts_only_after_checking_binary_coverage_hashes_and_fx(tmp_path: Path) -> None:
    start, end = _ms(2025, 1), _ms(2026, 1)
    trade, mark, funding = (tmp_path / name for name in ("trade.bin", "mark.bin", "funding.bin"))
    for path in (trade, mark):
        with path.open("wb") as output:
            output.writelines(BAR.pack(ms, 100, 101, 99, 100) for ms in range(start, end, MINUTE))
    funding.write_bytes(
        b"".join(FUNDING.pack(ms + 1000, -9990012345) for ms in range(start, end, FUNDING_PERIOD))
    )
    refs = [_dataset(tmp_path / venue, venue, trade, mark, funding, start, end) for venue in VENUES]
    fx = dict(
        schema=FX_SCHEMA,
        base="USDt0",
        quote="USDT",
        source="https://example.invalid/fx",
        quotes=[{"timestamp_ms": _ms(2025, month), "rate": "1.25"} for month in range(1, 13)]
        + [{"timestamp_ms": end, "rate": "1.20"}],
    )
    panel_path = tmp_path / "panel.json"
    _json(panel_path, dict(schema=PANEL_SCHEMA, datasets=refs, fx=_json(tmp_path / "fx.json", fx)))
    panel = load_panel(panel_path)
    bitfinex = next(s for s in panel.sleeves if s.venue == "bitfinex")
    assert bitfinex.capital_at(start) == "80"
    assert bitfinex.fx_at(end) == Fraction(6, 5)
    sliced = slice_dataset(bitfinex, start, start + 2 * MINUTE, tmp_path / "slice")
    short = json.loads(sliced.read_text())
    assert short["funding"]["coverage_end_ms"] == start + 2 * MINUTE
    assert list(FUNDING.iter_unpack((sliced.parent / "funding.bin").read_bytes())) == [
        (start + 1000, -9990012345)
    ]
    with mark.open("rb") as source:
        assert (sliced.parent / "mark.bin").read_bytes() == source.read(2 * BAR.size)
    with pytest.raises(ValueError, match="exact USDt0"):
        bitfinex.fx_at(start + 1)
    with pytest.raises(ValueError, match="missing:"):
        # Preserve an exactly seven-record panel with a spare ETH instrument at XT.
        spare = _dataset(tmp_path / "xt-eth", "xt", trade, mark, funding, start, end)
        spare_path = Path(spare["path"])
        spare_value = json.loads(spare_path.read_text())
        spare_value.update(base="ETH", symbol="xt-ETH")
        spare = _json(spare_path, spare_value)
        _json(
            panel_path,
            dict(schema=PANEL_SCHEMA, datasets=refs[1:] + [spare], fx=_ref(tmp_path / "fx.json")),
        )
        load_panel(panel_path)
    fx["quotes"] = fx["quotes"][:-1]
    _json(panel_path, dict(schema=PANEL_SCHEMA, datasets=refs, fx=_json(tmp_path / "fx.json", fx)))
    with pytest.raises(ValueError, match="no 12 continuous common"):
        load_panel(panel_path)


def test_rejects_bad_minute_and_funding_gap_even_with_matching_hashes(tmp_path: Path) -> None:
    start = _ms(2025, 1)
    end = start + 2 * FUNDING_PERIOD + MINUTE
    trade, mark, funding = (tmp_path / name for name in ("trade.bin", "mark.bin", "funding.bin"))
    trade.write_bytes(b"".join(BAR.pack(ts, 100, 101, 99, 100) for ts in range(start, end, MINUTE)))
    mark.write_bytes(
        trade.read_bytes()[: -BAR.size] + BAR.pack(end - 2 * MINUTE, 100, 101, 99, 100)
    )
    funding.write_bytes(FUNDING.pack(start, 10) + FUNDING.pack(start + 2 * FUNDING_PERIOD, 10))
    ref = _dataset(tmp_path / "gate", "gate", trade, mark, funding, start, end)
    sleeve = _read_sleeve(tmp_path, ref, {})
    _validate_prices(sleeve, "trade")
    with pytest.raises(ValueError, match="missing minute"):
        _validate_prices(sleeve, "mark")
    with pytest.raises(ValueError, match="funding settlement"):
        _validate_funding(sleeve)


def test_portfolio_sums_same_path_exact_fx_once_and_checks_capital_and_continuity() -> None:
    start, middle, end = (_ms(2025, month) for month in range(1, 4))
    rates = {start: Fraction(2), middle: Fraction(3), end: Fraction(4)}
    sleeves = tuple(s for s in _sleeves(start, end, rates) if s.base == "BTC")
    panel = Panel(sleeves, (start, middle, end))
    reports = {}
    for sleeve in sleeves:
        scenarios = []
        for trade_path, precedence in sorted(PATHS):
            initial = sleeve.capital_at(start)
            after = "110" if sleeve.venue == "gate" and trade_path == "OHLC" else initial
            months = [
                dict(
                    start_ms=begin,
                    end_ms=finish,
                    opening_equity=opening,
                    ending_equity=ending,
                    complete=True,
                    entry_fills=1,
                    tp_fills=1,
                    liquidations=0,
                    held_ms=2 * MINUTE,
                )
                for begin, finish, opening, ending in (
                    (start, middle, initial, after),
                    (middle, end, after, after),
                )
            ]
            scenarios.append(
                dict(
                    config_id="A",
                    side="long",
                    trade_path=trade_path,
                    precedence=precedence,
                    ending_equity=after,
                    monthly=months,
                )
            )
        reports[sleeve.venue] = dict(
            venue=sleeve.venue,
            symbol=sleeve.symbol,
            settlement=sleeve.settlement,
            start_ms=start,
            end_ms=end,
            scenarios=scenarios,
        )
    rows = portfolio_months(reports, panel)
    keyed = {(r["trade_path"], r["precedence"], r["start_ms"]): r for r in rows}
    first = keyed[("OHLC", "mark_funding_before_trade", start)]
    assert first["opening_nav"] == "700" and first["ending_nav"] == "760"
    assert first["net_return"] == str(Fraction(3, 35)) and len(first["venues"]) == 7
    next_month = keyed[("OHLC", "mark_funding_before_trade", middle)]
    assert next_month["opening_nav"] == "760" and next_month["ending_nav"] == "810"
    other_path = keyed[("OLHC", "mark_funding_before_trade", middle)]
    assert other_path["opening_nav"] == "750" and other_path["ending_nav"] == "800"
    reports["gate"]["scenarios"][0]["monthly"][1]["opening_equity"] = "100"
    with pytest.raises(ValueError, match="NAV reset"):
        portfolio_months(reports, panel)
