from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts.research_replay_inputs import freeze_plans, prepare, read_plan
from scripts.run_global_tp_release import read_binary
from scripts.stability_metrics import _scientific_hash


def test_replay_inputs_survive_retired_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "study"
    archive = tmp_path / "inputs.bin"
    binary = tmp_path / "engine"
    binary.write_bytes(b"build")
    build = run.sha256(binary)
    run.write_json(root / "study.json", {"binary_sha256": build})
    bars = tmp_path / "bars"
    bars.write_bytes(b"price data")
    st = bars.stat()
    source = dict(
        id="gate:X/USDT",
        path=str(bars),
        identity=[st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns],
    )
    part = tmp_path / "features.bin"
    part.write_bytes(b"ranking")
    original: dict[str, Any] = dict(
        configurations=[dict(id="control")],
        execution_model="limit_orders_v1",
        output_dir="old",
        single_daily_v1=True,
        resume=True,
        sources=[source],
        selection_features={"parts": [{"path": str(part), "sha256": run.sha256(part)}]},
    )
    for order in ("OHLC", "OLHC"):
        d = root / "runs" / order
        plan = dict(original, intraminute_order_v1=order)
        summary = dict(build_sha256=build, plan_sha256=_scientific_hash(plan))
        run.write_json(d / "plan.json", plan)
        run.write_json(d / "engine/summary.json", summary)
        run.write_json(
            d / "verified.json",
            dict(
                binary_sha256=build,
                plan_sha256=run.sha256(d / "plan.json"),
                summary=summary,
                summary_sha256=run.sha256(d / "engine/summary.json"),
            ),
        )
    with pytest.raises(ValueError, match="incomplete"):
        freeze_plans(root, archive, 3)
    assert not archive.exists()
    h = freeze_plans(root, archive, 2)
    with pytest.raises(ValueError, match="new input"):
        freeze_plans(root, archive, 2)
    root.rename(tmp_path / "offline")
    data = read_binary(archive, h)
    assert len(data["objects"]) == 1
    output = tmp_path / "out"
    path = prepare(archive, h, "OLHC", binary, output)
    restored = run.read_json(path)
    assert restored == dict(
        original, output_dir=str(output / "engine"), resume=False, intraminute_order_v1="OLHC"
    )
    with pytest.raises(FileExistsError):
        prepare(archive, h, "OLHC", binary, output)
    variant = tmp_path / "variant"
    with pytest.raises(ValueError, match="single strategy"):
        prepare(
            archive, h, "OHLC", binary, variant, strategy={"id": "other", "delay_buy_1m_v1": True}
        )
    other = {"id": "new", "tp_pct": "8"}
    p = prepare(archive, h, "OHLC", binary, variant, strategy=other)
    assert run.read_json(p)["configurations"] == [other]
    monkeypatch.setattr("scripts.research_replay_inputs.FEATURE_PARTS", tmp_path)
    backup = tmp_path / run.sha256(part)
    part.rename(backup)
    recovered = prepare(archive, h, "OHLC", binary, tmp_path / "restored")
    assert _scientific_hash(run.read_json(recovered)) == data["plans"]["OHLC"]["identity"]
    part.write_bytes(b"damaged original")
    with pytest.raises(ValueError, match="checksum"):
        prepare(archive, h, "OHLC", binary, tmp_path / "failed")
    data["plans"]["OHLC"]["plan"]["configurations"][0]["id"] = "changed"
    with pytest.raises(ValueError, match="changed replay"):
        read_plan(data, "OHLC", output)
    bars.write_bytes(b"new bars")
    with pytest.raises(ValueError, match="refresh changed"):
        prepare(archive, h, "OHLC", binary, tmp_path / "another")
    assert not (tmp_path / "another").exists()
