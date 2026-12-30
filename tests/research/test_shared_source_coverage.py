from pathlib import Path
from typing import Any

import pytest

from scripts import shared_source_coverage as shared
from scripts import stability_metrics as metrics
from scripts.research_sweep import sha256
from scripts.run_global_tp_release import WINDOWS, save_binary


@pytest.fixture
def sample(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(shared, "DIRECTORY", tmp_path / "snapshot")
    monkeypatch.setattr(shared, "EXPECTED", {"annual": 24, "continuous": 36})
    monkeypatch.setattr(shared, "VENUES", ("one", "two"))
    return dict(
        schema="grid-source-coverage-v1",
        inputs_sha256=shared.INPUTS_SHA,
        window=list(WINDOWS["continuous"]),
        records=dict(one=[[1, 0]] * 24, two=[[0, 0]] * 12 + [[0, 1]] * 12),
        coverage=dict(
            months=list(range(24)),
            venues=dict(one=[[1]] * 24, two=[[0]] * 12 + [[1]] * 12),
            observed_day_masks=[[1, 0]] * 12 + [[1, 2]] * 12,
        ),
    )


def install(sample: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Path:
    shared.DIRECTORY.mkdir()
    path = shared.DIRECTORY / "coverage.bin"
    save_binary(path, sample)
    monkeypatch.setattr(shared, "BUNDLE_SHA", sha256(path))
    return path


def test_same_windows_after_cutover(
    sample: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metrics, "coverage", lambda _: sample["coverage"])
    before = {n: metrics._cover(n) for n in (12, 24)}
    path = install(sample, monkeypatch)
    monkeypatch.setattr(metrics, "coverage", lambda _: pytest.fail("read old archive"))
    assert before == {n: metrics._cover(n) for n in (12, 24)}
    assert metrics._cover(12)["observed_day_masks"] == [[1, 2]] * 12
    path.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        metrics._cover(12)


def test_incomplete_snapshot(sample: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    shared.DIRECTORY.mkdir()
    monkeypatch.setattr(metrics, "coverage", lambda _: sample["coverage"])
    with pytest.raises(FileNotFoundError):
        metrics._cover(24)


@pytest.mark.parametrize("damage", ["roster", "month", "mask"])
def test_wrong_binding_or_count(
    sample: dict[str, Any], damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if damage == "roster":
        sample["inputs_sha256"] = "0" * 64
    elif damage == "month":
        sample["coverage"]["venues"]["one"][0] = [2]
    else:
        sample["coverage"]["observed_day_masks"][0] = [0, 0]
    install(sample, monkeypatch)
    with pytest.raises(ValueError, match="coverage"):
        metrics._cover(24)
