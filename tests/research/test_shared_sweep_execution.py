"""Compare shared-policy extraction with a frozen pre-extraction C++ build."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import struct
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts import research_sweep as runner
from scripts.research_sweep_binary import FRAME_HEADER, engine_results
from scripts.results_viewer_jobs import _raw_frames

from .test_research_sweep_gap_policy import source
from .test_sweep_portfolio_selection import feature_file, observation, plan_for

PROFILE = Path(__file__).resolve().parents[2] / "research/live_profile_p12.json"
VENUES = ("okx", "htx", "gate", "xt", "bingx", "kucoin", "bitfinex")
COMMITTED_FIELDS = {
    "committed_max",
    "committed_mean",
    "committed_median",
    "rp_30d_over_committed_peak_pct",
    "rp_30d_over_committed_mean_pct",
    "rp_30d_over_committed_median_pct",
}


def assert_preserved_report(before: dict[str, Any], after: dict[str, Any]) -> None:
    """Allow only the named reporting extension, at its two specified paths."""
    projected = copy.deepcopy(after)
    old_scopes = [before["balances"]["total"], *before["balances"]["venues"]]
    new_scopes = [projected["balances"]["total"], *projected["balances"]["venues"]]
    assert len(old_scopes) == len(new_scopes)
    for old, new in zip(old_scopes, new_scopes, strict=True):
        assert not COMMITTED_FIELDS.intersection(old)
        assert set(new) == set(old) | COMMITTED_FIELDS
        peak = Fraction(new["committed_max"])
        assert peak >= Fraction(old["spent_max"]) >= 0
        if old["minutes"] == 0:
            assert peak == 0
            assert new["committed_mean"] is new["committed_median"] is None
        else:
            for name in ("mean", "median"):
                value = Fraction(new[f"committed_{name}"])
                assert peak >= value >= Fraction(old[f"spent_{name}"]) >= 0
        for name, denominator_name in (("peak", "max"), ("mean", "mean"), ("median", "median")):
            denominator = new[f"committed_{denominator_name}"]
            ratio = new[f"rp_30d_over_committed_{name}_pct"]
            if denominator is None or Fraction(denominator) == 0 or old["minutes"] == 0:
                assert ratio is None
            else:
                assert Fraction(ratio) == Fraction(old["rp_30d"]) * 100 / Fraction(denominator)
        for field in COMMITTED_FIELDS:
            del new[field]
    assert projected == before


@pytest.mark.parametrize(
    "mutation",
    [
        "none",
        "original_value",
        "missing_original",
        "extra_metric",
        "wrong_path",
        "ratio",
        "missing_new",
    ],
)
def test_report_extension_does_not_hide_other_changes(mutation: str) -> None:
    scope = {"minutes": 1, "spent_max": "4", "spent_mean": "2", "spent_median": "2", "rp_30d": "3"}
    before: dict[str, Any] = {"balances": {"total": scope, "venues": []}, "total": {"profit": "1"}}
    after = copy.deepcopy(before)
    new = after["balances"]["total"]
    new.update(
        committed_max="6",
        committed_mean="3",
        committed_median="3",
        rp_30d_over_committed_peak_pct="50",
        rp_30d_over_committed_mean_pct="100",
        rp_30d_over_committed_median_pct="100",
    )
    if mutation == "original_value":
        after["total"]["profit"] = "2"
    elif mutation == "missing_original":
        del new["spent_mean"]
    elif mutation == "extra_metric":
        new["unreviewed_metric"] = "0"
    elif mutation == "wrong_path":
        after["total"]["committed_max"] = "6"
    elif mutation == "ratio":
        new["rp_30d_over_committed_peak_pct"] = "51"
    elif mutation == "missing_new":
        del new["committed_median"]
    if mutation == "none":
        assert_preserved_report(before, after)
    else:
        with pytest.raises(AssertionError):
            assert_preserved_report(before, after)


def binaries() -> tuple[Path, Path]:
    values = [os.environ.get(k) for k in ("GRID_SWEEP_BASELINE_BINARY", "GRID_SWEEP_TEST_BINARY")]
    if not all(values):
        pytest.skip("explicit frozen baseline and candidate executables required")
    paths = tuple(Path(v) for v in values if v)
    assert len(paths) == 2 and all(p.is_file() for p in paths)
    assert paths[0].resolve() != paths[1].resolve()
    assert paths[0].read_bytes() != paths[1].read_bytes()
    return paths[0], paths[1]


def fixture(root: Path, significant: bool, order: str) -> dict[str, Any]:
    selected = json.loads(PROFILE.read_bytes())
    markets = []
    offsets = [0, 1, 2, 3, 59, 60, 61, 62, 63, 64]
    for venue in VENUES:
        for index in range(10):
            market = source(
                root / "source",
                venue,
                f"{venue.upper()}A{index}",
                [100, 94, 80, 105, 110, 100, 90, 118, 95, 130],
                offsets,
            )
            market["rules"]["min_cost"] = str(85 + index)
            if significant:
                market["rules"].pop("price_tick")
                market["rules"].update(
                    price_mode="significant", price_digits=3, max_price_decimals=8
                )
            markets.append(market)
    path = root / "features.bin"
    feature = feature_file(
        path,
        markets,
        {
            market["id"]: [observation(0.2 + index / 1000)] * 2
            for index, market in enumerate(markets)
        },
    )
    # Preserve the real profile's observed-bar policy. Values are deliberately
    # invented complete feature observations, never purported startup history.
    raw = path.read_bytes()
    header = list(struct.unpack("<8sIIQII", raw[:32]))
    metadata = json.loads(raw[32 : 32 + header[1]])
    metadata["observed_bars_v1"] = True
    metadata["bar_minutes"] = 60
    metadata["schema"] = "grid-portfolio-selection-cache-v2"
    metadata["feature_contract"] = {
        "bar_minutes": 60,
        "observations": "closed_nonempty_UTC_bars_last_observed_minute_close",
        "topology_days": 30,
        "topology_window": "completed_valid_candle_in_(decision-30d,decision]",
        "sigma": (
            "two_or_more_observed_log_returns_with_both_ends_in_7d_scaled_by_sqrt_elapsed_bars"
        ),
        "trend": "abs_sum_raw_log_returns_over_sum_absolute_raw_log_returns_7d",
        "drawdown": "observed_closes_in_(decision-30d,decision]",
        "anchor": "last_observed_close_for_ranking_only",
    }
    encoded = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode()
    frames = raw[32 + header[1] :]
    header[1] = len(encoded)
    payload = struct.pack("<8sIIQII", *header) + encoded + frames
    path.write_bytes(payload)
    feature["sha256"] = hashlib.sha256(payload).hexdigest()
    plan = plan_for(markets, root / "unused", feature, top_k=40, score="protected")
    plan.update(selected["strategy_plan_options"])
    plan.update(
        configurations=[selected["configuration"]],
        balance_statistics="daily",
        buy_age_tp_study_v1=True,
        single_daily_v1=True,
        result_output="framed_msgpack_v1",
        intraminute_order_v1=order,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
    )
    return plan


def _expected_drawdowns(plan: dict[str, Any], folder: Path, expected: dict[str, Any]) -> None:
    """Revalue the frozen fills independently. All 70 fixture markets have the same path."""
    pairs_path = folder / "pairs.jsonl"
    pairs = [json.loads(line) for line in pairs_path.read_bytes().splitlines()]
    rows = {pair["source_id"]: pair for pair in pairs}
    rows.update({venue["venue"]: venue for venue in expected["venues"]})
    rows["total"] = expected["total"]
    for row in rows.values():
        row.update(max_drawdown="0/1", max_drawdown_ms=0)
    paths = {Path(source["path"]).read_bytes() for source in plan["sources"]}
    assert len(paths) == 1
    trades: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for line in (folder / "trades.jsonl").read_bytes().splitlines():
        trade = json.loads(line)
        trades[trade["timestamp_ms"]].append(trade)
    cash: dict[str, Fraction] = defaultdict(Fraction)
    qty: dict[str, Fraction] = defaultdict(Fraction)
    peak: dict[str, Fraction] = defaultdict(Fraction)
    for start, *prices in struct.iter_unpack("<qffff", paths.pop()):
        assert len(set(prices)) == 1
        for phase, mark in enumerate(prices):
            at = start + phase * 1000
            price = Fraction(mark)
            for scope in rows:
                peak[scope] = max(peak[scope], cash[scope] + qty[scope] * price)
            for trade in trades.pop(at, []):
                name = trade["source_id"]
                sign = 1 if trade["side"] == "BUY" else -1
                for scope in (name, rows[name]["venue"], "total"):
                    qty[scope] += sign * Fraction(trade["quantity"])
                    cash[scope] -= sign * Fraction(trade["cost"]) + Fraction(trade["fee"])
            for scope, row in rows.items():
                drop = peak[scope] - cash[scope] - qty[scope] * price
                if drop > Fraction(row["max_drawdown"]):
                    row.update(
                        max_drawdown=f"{drop.numerator}/{drop.denominator}", max_drawdown_ms=at
                    )
    assert not trades
    # The pair fingerprint covers the two corrected fields as well as every original field.
    data = b"".join((json.dumps(p, separators=(",", ":")) + "\n").encode() for p in pairs)
    expected["pair_fingerprint"] = dict(
        bytes=len(data), rows=len(pairs), sha256=hashlib.sha256(data).hexdigest()
    )


def _original_series(path: Path) -> bytes:
    """Check the newer SELL replacement journal before comparing all original frame bytes."""
    result = bytearray()
    for frame in _raw_frames(path):
        if frame.get("kind") == "balance_day_v1":
            replacements, stopped = frame.pop("free_balance_v1")
            assert not stopped
            assert max(Fraction(v) for _, v in replacements) == Fraction(frame["ohlc"][6][1])
        raw = msgpack.packb(frame, use_bin_type=True)
        result.extend(FRAME_HEADER.pack(len(raw), hashlib.sha256(raw).digest()))
        result.extend(raw)
    return bytes(result)


@pytest.mark.parametrize("significant", [False, True])
@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_selected_profile_preserves_exact_research_results(
    tmp_path: Path, significant: bool, order: str
) -> None:
    before, after = binaries()
    plan = fixture(tmp_path, significant, order)
    financial = []
    for label, executable in (("before", before), ("after", after)):
        folder = tmp_path / label
        summary = runner.engine_run(
            executable, dict(plan, output_dir=str(folder / "engine")), folder
        )["summary"]
        financial.append(list(engine_results(folder / "engine", summary)))
    assert len(financial[0]) == len(financial[1])
    for original, current in zip(financial[0], financial[1], strict=True):
        _expected_drawdowns(plan, tmp_path / "before/engine", original)
        assert_preserved_report(original, current)
    # configurations.bin now also contains the validated additive fields above;
    # engine_results verifies its complete framing, file and canonical hashes.
    old, new = tmp_path / "before/engine", tmp_path / "after/engine"
    assert (old / "trades.jsonl").read_bytes() == (new / "trades.jsonl").read_bytes()
    assert (old / "series.bin").read_bytes() == _original_series(new / "series.bin")
