"""Review frames match the actual C++ closed-hour feature producer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import LiveError, Owner
from scripts import research_sweep as runner
from tests.native.test_runtime import config, market
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_sweep_portfolio_selection import decode_features, prepare_feature_plan

HOUR = 3_600_000
DAY = 24 * HOUR


@pytest.fixture
def binary() -> Path:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the frozen C++ research executable")
    executable = Path(value).resolve()
    assert executable.is_file()
    return executable


def configuration(root: Path, minutes: int = 60) -> dict[str, Any]:
    result = config(root)
    result["venues"][0]["id"] = "okx"
    result["profile"]["configuration"]["portfolio_selection_v1"]["top_k"] = 1
    result["profile"]["strategy_plan_options"]["selection_review_minutes"] = minutes
    # Invented static rules remain valid throughout these long sparse histories.
    # These tests isolate feature timing; they never authorize an account/send.
    result["rules_age_ms"] = 40 * DAY
    return result


def bars(closes: list[tuple[int, int]]) -> list[list[int]]:
    return [
        [START + hour * HOUR, struct.unpack("<I", struct.pack("<f", price))[0]]
        for hour, price in closes
    ]


def cpp_frames(
    binary: Path,
    root: Path,
    closes: list[tuple[int, int]],
    first_hour: int,
    last_hour: int,
) -> dict[int, bool]:
    # One nonempty minute in each specified hour. Both engines interpret its
    # float32 close as a completed observed hour, including the intervening gaps.
    archived = source(
        root / "prices",
        "okx",
        "A",
        [price for _, price in closes],
        [hour * 60 - 60 for hour, _ in closes],
    )
    path, _ = prepare_feature_plan(root / "feature-input", [archived], last_hour + 1)
    plan = json.loads(path.read_bytes())
    plan.update(
        schema="grid-portfolio-selection-features-v2",
        observed_bars_v1=True,
        bar_minutes=60,
        start_ms=START + first_hour * HOUR,
        end_ms=START + (last_hour + 1) * HOUR,
    )
    runner.write_json(path, plan)
    completed = subprocess.run(
        [str(binary), "selection-features", str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    receipt = json.loads(completed.stdout)
    selected: dict[int, bool] = {}
    for part in receipt["parts"]:
        part_path = Path(part["path"])
        assert hashlib.sha256(part_path.read_bytes()).hexdigest() == part["sha256"]
        raw = part_path.read_bytes()
        metadata_size = struct.unpack_from("<I", raw, 8)[0]
        metadata = json.loads(raw[32 : 32 + metadata_size])
        offset = (metadata["start_ms"] - START) // HOUR
        for index, feature in enumerate(decode_features(part_path)[archived["id"]]):
            # P12's protected score requires these four real C++ validity flags.
            selected[offset + index] = feature[3] & 15 == 15
    assert set(range(first_hour, last_hour + 1)) <= selected.keys()
    return selected


async def initialize(owner: Owner, value: dict[str, Any], closes: list[tuple[int, int]]) -> str:
    row = market(value)
    row["observed_ms"] = START
    await owner.call({"type": "market", "market": row})
    await append(owner, row["id"], closes)
    return str(row["id"])


async def append(owner: Owner, key: str, closes: list[tuple[int, int]]) -> None:
    values = bars(closes)
    await owner.call({"type": "bars", "market": key, "bars": values, "observed_ms": values[-1][0]})


async def selected(owner: Owner, hour: int, milliseconds: int = 1) -> bool:
    status = await owner.call({"type": "rank", "now_ms": START + hour * HOUR + milliseconds})
    assert status["recovery_hold"] is True
    assert not await owner.call({"type": "commands"})
    row = status["markets"][0]
    assert row["waiting"] in {"selected", "history"}
    assert row["owned"] == "0"
    return bool(row["selected"])


@pytest.mark.parametrize("restart", [False, True])
def test_hourly_window_edge_uses_closed_frame_and_survives_reopen(
    tmp_path: Path, binary: Path, restart: bool
) -> None:
    closes = [(1, 100), (2, 110), (169, 100)]
    expected = cpp_frames(binary, tmp_path, closes, 169, 170)
    assert expected == {169: True, 170: False}
    value = configuration(tmp_path)

    async def scenario() -> None:
        owner = Owner(tmp_path / "owner", value)
        try:
            await initialize(owner, value, closes)
            # Startup is already one millisecond late; no earlier rank primed a cache.
            assert await selected(owner, 169) == expected[169]
            if restart:
                await owner.close()
                owner = Owner(tmp_path / "owner", value)
            assert await selected(owner, 169, 2) == expected[169]
            # With no new close, expiry occurs at the next completed review frame.
            assert await selected(owner, 170) == expected[170]
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("minutes", [120, 240])
@pytest.mark.parametrize("restart", [False, True])
def test_long_review_startup_excludes_later_hourly_closes(
    tmp_path: Path, binary: Path, minutes: int, restart: bool
) -> None:
    closes = [(6, 100), (8, 110), (9, 100)]
    next_frame = 8 + minutes // 60
    expected = cpp_frames(binary, tmp_path, closes, 8, next_frame)
    assert expected[8] is False and expected[9] is True and expected[next_frame] is True
    value = configuration(tmp_path, minutes)

    async def scenario() -> None:
        owner = Owner(tmp_path / "owner", value)
        try:
            key = await initialize(owner, value, closes)
            # A later allocation snapshot replaces Allocation during replay.
            # Its derived review frame must survive that replacement as well
            # as the preceding raw binary history input.
            await owner.call(
                {
                    "type": "book",
                    "market": key,
                    "bid": "100",
                    "ask": "100.01",
                    "observed_ms": START + 9 * HOUR + 1,
                }
            )
            if restart:
                # Rebuild the frame solely from the durable binary bar observations.
                await owner.close()
                owner = Owner(tmp_path / "owner", value)
            assert await selected(owner, 9) == expected[8]
            assert await selected(owner, next_frame) == expected[next_frame]
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_late_close_updates_the_same_review_frame_and_replays(tmp_path: Path, binary: Path) -> None:
    before = [(6, 100), (7, 110)]
    after = [(8, 100)]
    earlier = tmp_path / "earlier"
    earlier.mkdir()
    expected_before = cpp_frames(binary, earlier, before, 8, 8)
    expected_after = cpp_frames(binary, tmp_path, before + after, 8, 8)
    assert expected_before[8] is False and expected_after[8] is True
    value = configuration(tmp_path)

    async def scenario() -> None:
        owner = Owner(tmp_path / "owner", value)
        try:
            key = await initialize(owner, value, before)
            assert await selected(owner, 8) == expected_before[8]
            await append(owner, key, after)
            assert await selected(owner, 8, 2) == expected_after[8]
            await owner.close()
            owner = Owner(tmp_path / "owner", value)
            assert await selected(owner, 8, 3) == expected_after[8]
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_sparse_month_gap_caches_only_the_latest_complete_review(
    tmp_path: Path, binary: Path
) -> None:
    initial = [(1, 100), (2, 110), (3, 100)]
    later = [(723, 100), (724, 110), (725, 100)]
    expected = cpp_frames(binary, tmp_path, initial + later, 4, 728)
    assert expected[4] is True and expected[724] is False and expected[728] is True
    value = configuration(tmp_path, 240)

    async def scenario() -> None:
        owner = Owner(tmp_path / "owner", value)
        try:
            key = await initialize(owner, value, initial)
            assert await selected(owner, 4) == expected[4]
            await append(owner, key, later)
            await owner.close()
            owner = Owner(tmp_path / "owner", value)
            assert await selected(owner, 725) == expected[724]
            assert await selected(owner, 728) == expected[728]
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_past_review_cannot_use_a_future_cached_frame(tmp_path: Path) -> None:
    value = configuration(tmp_path, 240)

    async def scenario() -> None:
        owner = Owner(tmp_path / "owner", value)
        try:
            await initialize(owner, value, [(6, 100), (8, 110), (9, 100)])
            # Clock is still at startup. A request before the retained frame
            # must refuse instead of substituting future history or its feature.
            with pytest.raises(LiveError, match="streaming feature lookahead"):
                await selected(owner, 7)
            with pytest.raises(LiveError, match="requires reopen"):
                await owner.call({"type": "commands"})
            await owner.close()
            owner = Owner(tmp_path / "owner", value)
            assert await selected(owner, 9) is False
        finally:
            await owner.close()

    asyncio.run(scenario())
