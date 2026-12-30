"""P12 review inputs come only from the verified, market-major binary records."""

import hashlib
import json
import struct
from pathlib import Path

import pytest

from grid.instruments import INSTRUMENT_POLICY_SHA256
from scripts import market_features as mf
from scripts.results_accounting import HOUR

START = 1730419200000
END = START + 4 * HOUR
MARKET = "gate:BTC/USDT"


def _table(path: Path, data: bytes) -> mf.Row:
    path.write_bytes(data)
    return dict(path=str(path), sha256=hashlib.sha256(data).hexdigest())


def _plan(root: Path, guard: str = "") -> tuple[mf.Row, mf.Row]:
    ids = ["gate:BTC3L/USDT", MARKET]
    sources = [
        dict(id=s, trade=True, venue="gate", base=s[5:-5], path=s, sha256="1" * 64, records=10)
        for s in ids
    ]
    # Include an earlier hour in GRIDWIN1. The auxiliary byte table has no warmup.
    parts = []
    digest = "a" * 64
    for i, (lo, hi) in enumerate([(-1, 2), (2, 4)]):
        meta = dict(
            start_ms=START + lo * HOUR,
            end_ms=START + hi * HOUR,
            bar_minutes=15,
            plan_sha256=digest,
            instrument_policy_sha256=INSTRUMENT_POLICY_SHA256,
            sources=sources,
            trade_source_ids=ids,
            observed_bars_v1=True,
            usdt_listings_v1=True,
            ticker_resets_v1=[],
            token_units_v1=[],
            asset_identity_v1=[],
        )
        raw = json.dumps(meta).encode()
        header = struct.pack("<8sIIQII", b"GRSFTR01", len(raw), 40, 4 * (hi - lo), 2, 0)
        # Only the exact hourly frames are review inputs. Other quarters are distinct.
        records = bytes(40 * 4 * (hi - lo))
        for h in range(lo, hi):
            flags = (15, 15, 0, 0, 0)[h]
            records += struct.pack("<IIIIddd", 2, 2, 0, flags, 0.5, 0.1, 0.2)
            records += bytes(120)
        part = _table(root / f"part-{i}", header + raw + records)
        parts.append(dict(part, plan_sha256=digest))
    windows = b"GRIDWIN1" + b"0" * 64 + bytes([0] * 5 + [0, 8, 1, 0, 0])
    windows += b"".join(struct.pack("<dd", 0.5, v) for v in [0.0] * 6 + [0.125, 0, 0, 0.25])
    mm = dict(sigma_days=90, wick_rank=True, wick_signal="either", wick_days=60)
    if guard:
        mm["rank_guard"] = guard
        fmt, bits = b"GRIDSHD1", [1, 2, 4, 7]
    else:
        mm["density_floor_pct"] = 20
        fmt, bits = b"GRIDDEN1", [1, 0, 1, 0]
    cfg = dict(id="profile", mr_v1=mm, portfolio_selection_v1=dict(score="protected"))
    plan = dict(
        start_ms=START + HOUR,
        end_ms=END,
        sources=sources,
        selection_review_minutes=60,
        asset_identity_v1=[],
        token_units_v1=[],
        configurations=[cfg],
        selection_features=dict(parts=parts),
        windows_features_v1=_table(root / "windows", windows),
    )
    order = hashlib.sha256("".join(s + "\n" for s in ids).encode()).hexdigest().encode()
    signal = _table(root / "signals", fmt + order + bytes(4) + bytes(bits))
    plan["shadow_flags_v1" if guard else "wick_density_v1"] = dict(
        signal, start_ms=START, end_ms=END
    )
    return plan, dict(cfg, selection_review_minutes=60, selection_bar_minutes=15)


def test_hourly_inputs_across_parts_and_actual_zeros(tmp_path: Path) -> None:
    plan, card = _plan(tmp_path)
    folder = tmp_path / "features"
    mf.prepare(plan, folder)
    data = mf.read(folder, MARKET, card, START, END)
    assert data["Волатильность за 90 суток"] == (
        "%",
        list(range(START, END, HOUR)),
        [12.5, 0, None, 25],
    )
    assert data["Тренд за 7 суток"][2] == [10, 10, None, None]
    assert data["Просадка за 30 суток (DD30)"][2] == [20, 20, None, None]
    assert data["Число пар"][2] == data["Число бирж"][2] == [2] * 4
    assert data["Частые проколы за 60 суток"][2] == [1, 0, 0, 0]
    assert data["Частые проколы за сутки"][2] == [1, 0, 1, 0]
    assert not any("protected" in label or "BUY" in label for label in data)
    assert mf.read(folder, "gate:BTC3L/USDT", card, START, END) == {}
    assert mf.read(folder, MARKET, card, START + 1, START + HOUR) == {}
    short = mf.read(folder, MARKET, card, START + 1, START + 2 * HOUR)
    assert short["Тренд за 7 суток"] == ("%", [START + HOUR], [10])


@pytest.mark.parametrize("guard", ["either", "upper", "decline"])
def test_only_configured_signals(tmp_path: Path, guard: str) -> None:
    plan, card = _plan(tmp_path, guard)
    folder = tmp_path / "features"
    mf.prepare(plan, folder)
    data = mf.read(folder, MARKET, card, START, END)
    assert "Частые проколы за сутки" not in data
    if guard == "decline":
        assert data["Последнее закрытие ниже первого за 7 суток"][2] == [0, 0, 1, 1]
        assert "5 верхних теней за 60 суток" not in data
    else:
        assert data["5 верхних теней за 60 суток"][2] == [1, 0, 0, 1]
    if guard == "either":
        assert data["5 нижних теней за 60 суток"][2] == [0, 1, 0, 1]
    else:
        assert "5 нижних теней за 60 суток" not in data


def test_mismatched_replay_and_corruption(tmp_path: Path) -> None:
    plan, card = _plan(tmp_path)
    folder = tmp_path / "features"
    mf.prepare(plan, folder)
    with pytest.raises(ValueError, match="policy"):
        mf.read(folder, MARKET, dict(card, id="other"), START, END)
    (folder / mf.TAPE).write_bytes(b"broken")
    with pytest.raises(ValueError, match="block changed"):
        mf.read(folder, MARKET, card, START, END)
    (tmp_path / "signals").write_bytes(b"broken")
    with pytest.raises(ValueError, match="checksum"):
        mf.prepare(plan, tmp_path / "other")
    assert not (tmp_path / "other").exists()
