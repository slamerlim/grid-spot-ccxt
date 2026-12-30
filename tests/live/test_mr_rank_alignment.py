"""Offline P12 ranking evidence against the C++ observed-feature producer."""

import json
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest

from grid.live.mr import HOUR, MINUTE, Minutes, cycle_inputs, listing_counts
from grid.live.selection import Feature, protected_score
from grid.live.store import MINUTE_RECORD, RECORD_LIMIT, MinuteBlock, decode, encode
from tests.research.test_asset_identity import identity, prepare
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_sweep_listing_age import _policy as usdt_policy
from tests.research.test_sweep_listing_age import _prepare as prepare_usdt
from tests.research.test_sweep_portfolio_selection import decode_features, prepare_feature_plan

AT = START + HOUR
VENUES = {"bingx", "gate"}


def test_sparse_windows_match_compiled_mr(engine: Path, tmp_path: Path) -> None:
    """Use the actual C++ producer, including a bar ending on each left edge."""
    windows = engine.with_name("grid_abn")
    if not windows.is_file():
        pytest.skip("compiled grid_abn required alongside grid_backtest")
    offsets = [60 - d * 1440 - 15 for d in (90, 70, 30, 20, 7, 5)] + [0, 15, 30, 45]
    prices = [700, 100, 250, 112, 107, 105, 100, 104, 102, 103]
    market = source(tmp_path / "raw", "gate", "ABC", prices, offsets)
    plan, binary = prepare(engine, tmp_path, [market], [])
    cpp = Feature(AT, *decode_features(binary)[market["id"]][4])
    control = tmp_path / "windows.json"
    data = tmp_path / "windows.bin"
    control.write_text(json.dumps(plan))
    result = subprocess.run(
        [windows, control, data, "1", "--windows"], capture_output=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    raw = data.read_bytes()
    assert raw[:8] == b"GRIDWIN1" and len(raw) == 72 + 24 * 17
    sigmas = (cpp.sigma7, *struct.unpack_from("<dd", raw, 72 + 24 + 16))
    assert len(set(sigmas)) == 3 and min(sigmas) > 0
    candles = list(MINUTE_RECORD.iter_unpack(Path(market["path"]).read_bytes()))
    for days, expected in zip((7, 30, 90), sigmas, strict=True):
        history = Minutes("test", 30, sigma_days=days)
        start = AT - max(30 * 1440, days * 1440 + 15) * MINUTE
        while start < AT:
            end = min(start + 1000 * MINUTE, AT)
            payload = b"".join(MINUTE_RECORD.pack(*c) for c in candles if start <= c[0] < end)
            history.append_block(MinuteBlock(payload), start, end, AT)
            start = end
        base = history.closes.at(AT)
        assert base.flags == cpp.flags == 15
        assert (base.sigma7, base.T7, base.DD30) == pytest.approx(
            (cpp.sigma7, cpp.T7, cpp.DD30), rel=2e-13
        )
        observed = history.volatility.at(AT).sigma7 if history.volatility else base.sigma7
        assert observed == pytest.approx(expected, rel=2e-13)
        assert protected_score(base, sigma=observed) == pytest.approx(
            protected_score(cpp, sigma=expected), rel=2e-13
        )


def snapshot(*rows: list[Any]) -> dict[str, Any]:
    return {"type": "mr_listings", "as_of_ms": AT, "rows": list(rows)}


def test_mixed_snapshot_matches_cpp_usdt_roster(tmp_path: Path, engine: Path) -> None:
    # The binding Gate minute is current. BingX expires exactly at the left edge.
    a = source(tmp_path, "gate", "ABC", [100], [59])
    b = source(tmp_path, "bingx", "ABC", [95], [59 - 30 * 1440])
    path, binary = prepare_feature_plan(tmp_path / "cache", [a, b], 2)
    plan = json.loads(path.read_bytes())
    plan.update(
        schema="grid-portfolio-selection-features-v2",
        bar_minutes=15,
        listing_days_v1=30,
        **usdt_policy(),
    )
    prepare_usdt(engine, path, plan)
    cpp = Feature(AT, *decode_features(binary)[a["id"]][4])
    event = snapshot(
        ["gate", "ABC/USDT", "ABC", "USDT", AT],
        ["bingx", "ABC/USDT", "ABC", "USDT", AT - 30 * 24 * HOUR],
        ["gate", "ABC/EUR", "ABC", "EUR", AT],
        ["gate", "Z/ABC", "Z", "ABC", AT],
    )
    assert listing_counts(event, VENUES)["ABC"] == 3
    assert listing_counts(event, VENUES, usdt_only=True)["ABC"] == cpp.P == 1
    event["rows"][-1][3] = "conflict"
    with pytest.raises(ValueError, match="conflicting MR listing identity"):
        listing_counts(event, VENUES, usdt_only=True)


def test_listings_count_both_legs_once_and_expire_at_thirty_days() -> None:
    edge = AT - 30 * 24 * HOUR
    request = snapshot(
        ["gate", "ABC/USDT", "ABC:one", "USDT", AT],
        ["gate", "Z/ABC", "Z", "ABC:one", edge + MINUTE],
        ["gate", "ABC/USDC", "ABC:one", "USDC", edge],
        ["gate", "ABC/ALIAS", "ABC:one", "ABC:one", AT],
        ["bingx", "ABC/USDT", "ABC:two", "USDT", AT],
        ["gate", "ABC/XYZ3S", "ABC:one", "XYZ3S", AT],
        ["gate", "XYZ3L/ABC", "XYZ3L", "ABC:one", AT],
    )
    counts = listing_counts(request, VENUES)
    assert counts == {"ABC:one": 3, "ABC:two": 1, "USDT": 2, "Z": 1}
    for spacing, steps in (("narrow", [3, 4]), ("narrow5", [3, 5]), ("narrow6", [4, 6])):
        assert [
            cycle_inputs({"spacing": spacing}, counts[k], 3)["step"] for k in ("ABC:one", "ABC:two")
        ] == steps


@pytest.mark.parametrize(
    "row",
    [
        ["gate", "ABC/USDT", "ABC", "USDT", AT],  # duplicate
        ["gate", "Y/ABC", "Y", "unrelated", AT],
        ["gate", "Y/USDT", "Y", "USD", AT],
        ["xt", "ABC/USDT", "ABC", "USDT", AT],
        ["gate", "X/USDT:USDT", "X", "USDT", AT],
        ["gate", "X/USDT", "X", "USDT", AT + MINUTE],
        ["gate", "X/USDT", "X", "USDT", AT - 1],
        ["gate", "X/USDT", "X", "USDT", True],
        ["gate", "X/X", "X", "X", AT],
        ["gate", "X/", "X", "USDT", AT],
        ["gate", "/USDT", "X", "USDT", AT],
        ["gate", "X/USDT", "X/Y", "USDT", AT],
        ["gate", "X/USDT", "X", "USDT"],
    ],
)
def test_bad_listing_evidence_rejected(row: list[Any]) -> None:
    with pytest.raises(ValueError, match="MR listing"):
        listing_counts(snapshot(["gate", "ABC/USDT", "ABC", "USDT", AT], row), VENUES)


def test_only_bounded_hourly_snapshots_are_accepted() -> None:
    row = ["gate", "ABC/USDT", "ABC", "USDT", AT - MINUTE]
    for request in (
        snapshot(),
        dict(snapshot(row), as_of_ms=AT - MINUTE),
        dict(snapshot(row), type="mr_minutes"),
        dict(snapshot(row), rows=[row] * 10_001),
        dict(snapshot(row), future=True),
    ):
        with pytest.raises(ValueError, match="MR listing"):
            listing_counts(request, VENUES)


def test_full_roster_binary_round_trip() -> None:
    # Exercise 256-byte source IDs and 128-byte asset identities at the
    # sweep's maximum roster size. Use the same codec as the owner journal.
    rows = [
        ["gate", f"{i:04}" + "X" * 120 + "/" + "Y" * 126, f"{i:04}" + "X" * 124, "Y" * 128, AT]
        for i in range(10_000)
    ]
    request = snapshot(*rows)
    encoded = encode(request)
    assert len(encoded) < RECORD_LIMIT
    restored = decode(encoded)
    assert restored == request
    assert listing_counts(restored, VENUES)["Y" * 128] == len(rows)


@pytest.mark.parametrize("different", [True, False])
def test_listing_counts_and_sparse_hourly_rank_inputs_match_cpp(
    engine: Path, tmp_path: Path, different: bool
) -> None:
    # First quarter ends with the last observed 101. The third is empty.
    # A future extreme and another venue's ticker must not leak into this hour.
    offsets = [0, 10, 15, 47, 59, 60]
    prices = [100, 101, 95, 98, 99, 5000]
    a, b = [source(tmp_path, v, "ABC", prices, offsets) for v in ("bingx", "gate")]
    other = dict(
        source(tmp_path, "gate", "Z", [100]),
        id="gate:Z/ABC",
        symbol="Z/ABC",
        quote="ABC",
        trade=False,
    )
    gate_asset = "ABC:two" if different else "ABC:one"
    _, binary = prepare(
        engine,
        tmp_path,
        [a, b, other],
        [identity("bingx", "ABC:one"), identity("gate", gate_asset)],
    )
    data = decode_features(binary)
    request = snapshot(
        ["bingx", "ABC/USDT", "ABC:one", "USDT", AT],
        ["gate", "ABC/USDT", gate_asset, "USDT", AT],
        ["gate", "Z/ABC", "Z", gate_asset, START + MINUTE],
    )
    counts = listing_counts(request, VENUES)
    stream = Minutes("test", 30)
    observed = dict(zip(offsets, prices, strict=True))
    stream.append(
        [
            [START + i * MINUTE] + ([str(observed[i])] * 4 if i in observed else [])
            for i in range(60)
        ],
        AT,
    )
    feature = stream.closes.at(AT)
    assert feature.flags == 15
    for market, asset in ((a, "ABC:one"), (b, gate_asset)):
        cpp = Feature(AT, *data[market["id"]][4])
        assert counts[asset] == cpp.P
        assert (feature.flags, feature.anchor_bits, feature.DD30) == (
            cpp.flags,
            cpp.anchor_bits,
            cpp.DD30,
        )
        assert protected_score(feature) == pytest.approx(protected_score(cpp), rel=2e-13)
