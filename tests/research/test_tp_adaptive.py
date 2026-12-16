from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from scripts import research_sweep as run
from scripts.run_tp_adaptive import ANCHORS, CONTROLS, GRID, SEED, config
from scripts.tp_adaptive_model import choose_round, improvement, method_identity, predict
from scripts.tp_adaptive_panel import DAY_MS, outcome, persist_training
from scripts.tp_adaptive_report import pair_score, wf_predict
from scripts.tp_adaptive_validation import cscv, dsr, selection_bias


def panel() -> dict[str, Any]:
    result = {}
    for k, d, c, v in CONTROLS + ANCHORS:
        paths = {}
        for a, o in enumerate(("ohlc", "olhc")):
            rows = []
            for i in range(24):
                t = k + d + c + v + a + i
                row = dict(
                    month=f"{2024 + (10 + i) // 12}-{1 + (10 + i) % 12:02d}",
                    rp=str((1 if i % 4 else -1) * ((k - 6) * c + i + v + a)),
                    peak=str(1500 + d * c + i),
                    opening="0",
                    purchases=[str(t + j + 1) for j in range(7)],
                    cost_ms=[str((t + j + 1) * (d + j) * DAY_MS) for j in range(7)],
                    closing=["0"] * 7,
                    buys=[1] * 7,
                    sells=[1] * 7,
                    records=[10] * 7,
                    venue_rp=["0"] * 7,
                )
                rows.append(row)
            paths[o] = rows
        result[config((k, d, c, v))["id"]] = paths
    return result


def test_integral_opening_basis_and_target() -> None:
    rows = next(iter(panel().values()))["ohlc"][:2]
    for r in rows:
        r.update(
            opening="200", rp="60", peak="300", purchases=["25"] * 7, cost_ms=[str(50 * DAY_MS)] * 7
        )
    v = outcome(rows)
    assert F(v["holding"]) == F(700, 550) and F(v["pct"]) == 20
    s = pair_score({"ohlc": rows, "olhc": rows}, 0, 2)
    assert s["goal"]
    rows[1]["buys"][1] = rows[1]["sells"][1] = 0
    assert not pair_score({"ohlc": rows, "olhc": rows}, 0, 2)["goal"]


def test_hypervolume_overlap_and_batch() -> None:
    q = np.array([[[2.0, 3.0, 4.0], [3.0, 2.0, 4.0]], [[1.0, 1.0, 1.0], [2.0, 3.0, 4.0]]])
    ref = np.zeros(3)
    front = np.array([[1.0, 2.0, 2.0], [2.0, 1.0, 2.0]])
    # Check with unit cells independently, including partial overlaps of front boxes.
    for n, j in product(range(2), range(2)):
        p = q[n, j]
        target = sum(
            all(cell[i] <= p[i] for i in range(3))
            and not any(all(cell[i] <= f[i] for i in range(3)) for f in front)
            for cell in product(range(1, 4), range(1, 4), range(1, 5))
        )
        assert improvement(q, front, ref)[n, j] == target


def test_selection_only_uses_prefix_and_freezes_seed(tmp_path: Path) -> None:
    history = panel()
    prefix = {k: {o: v[:12] for o, v in h.items()} for k, h in history.items()}
    run.write_json(tmp_path / "selection-method.json", method_identity())
    d = tmp_path / "rounds/00"
    d.mkdir(parents=True)
    months = [r["month"] for r in next(iter(prefix.values()))["ohlc"]]
    persist_training(d, dict(cases=prefix, months=months))
    a = choose_round(tmp_path, 1)
    # Mutate a physically separate later result including its denominator and eligibility.
    run.write_json(d / "full.json", dict(future=[-1000000, 10**12], coverage=0))
    assert a == choose_round(tmp_path, 1) and a["method"].endswith("qEHVI")
    assert len({tuple(x) for x in a["new"]} - set(CONTROLS + ANCHORS)) == 2
    assert len(a["predictions"]) == 81 - 8 and a["seed"] == SEED + 1
    p = next(iter(prefix.values()))
    p["ohlc"][11] = dict(p["ohlc"][11], month="2025-11")
    (d / "training.bin").unlink()
    (d / "training-receipt.json").unlink()
    persist_training(d, dict(cases=prefix, months=months))
    with pytest.raises((ValueError, RuntimeError)):
        choose_round(tmp_path, 1)


def test_gp_walkforward_and_temporal_pooling() -> None:
    history = panel()
    train = {k: {o: x[:15] for o, x in h.items()} for k, h in history.items()}
    y = wf_predict(train, 15)
    assert y["choice"] in train and len(y["gp_quantiles"]) == len(train)
    with pytest.raises((ValueError, RuntimeError)):
        wf_predict(history, 15)
    labels, idx, obs, eligible, p, prob, length = predict(train, 15, 42, 128)
    assert p.shape == (128, len(GRID), 2, 3) and obs.shape == (8, 2, 3)
    assert (
        np.isfinite(p).all() and np.all(prob[idx] == eligible) and np.all((prob >= 0) & (prob <= 1))
    )


def test_overfit_and_deflation() -> None:
    x = np.zeros((2, 2, 24, 2))
    x[:, :, :, 1] = 100
    x[0, :, :12, 0] = 1
    x[1, :, 12:, 0] = 1
    res = cscv(x, ["a", "b"])
    assert len(res["folds"]) == 70 and res["pbo"] > 0.7
    same = cscv(np.repeat(x[:1], 2, axis=0), ["a", "a2"])
    assert same["pbo"] == 0.5
    vec = np.array([[-2, 1, 3, 2, 4, -1] * 4, [0, 1, -3, 0, 1, -1] * 4], dtype=float)
    out = dsr(vec, ["a", "b"], 2)
    many = dsr(vec, ["a", "b"], 100)
    assert out["rows"]["a"]["effective"] > out["rows"]["b"]["effective"]
    assert many["rows"]["a"]["raw"] < out["rows"]["a"]["raw"]
    assert dsr(np.zeros((1, 24)), ["fixed"], 1)["defined"] == 0
    rows = {
        k: {o: [[v["rp"], v["peak"]] for v in m] for o, m in p.items()} for k, p in panel().items()
    }
    rows["same"] = next(iter(rows.values()))
    check = selection_bias(rows)
    assert check["raw"] == 9 and check["unique"] == 8 and check["pbo"]["splits"] == 70


def test_walkforward_seals_forecast_before_quarter(tmp_path: Path) -> None:
    from scripts.tp_adaptive_report import walk_forward

    full = panel()

    def project(n: int) -> dict[str, Any]:
        return {k: {o: seq[:n] for o, seq in paths.items()} for k, paths in full.items()}

    observed = []

    def release(n: int) -> dict[str, Any]:
        assert (tmp_path / "walk-forward" / f"train-{n - 3:02d}.bin").is_file()
        assert not (tmp_path / "walk-forward" / f"test-{n - 3:02d}.bin").exists()
        observed.append(n)
        return project(n)

    folds, realised = walk_forward(tmp_path, project(12), release)
    assert observed == [15, 18, 21, 24] and realised == full
    assert len(folds) == 4 and all(f["frozen_choice"] in full for f in folds)
