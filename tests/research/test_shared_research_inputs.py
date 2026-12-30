"""Shared input relocation must preserve both evidence and signed output."""

import json
from pathlib import Path

import pytest

from scripts import market_rules as rules
from scripts import shared_research_inputs as shared
from scripts.research_sweep import sha256

from .test_market_rules import catalogue, notice, source


def _pin(directory: Path, paths: list[Path], monkeypatch: pytest.MonkeyPatch) -> None:
    directory.mkdir()
    index = directory / "sources.json"
    index.write_text(json.dumps({str(p): sha256(p) for p in paths}))
    for p in paths:
        (directory / sha256(p)).write_bytes(p.read_bytes())
    monkeypatch.setattr(shared, "DIRECTORY", directory)
    monkeypatch.setattr(shared, "INDEX_SHA", sha256(index))


def test_calendar_and_coverage_bytes_survive_removing_originals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original, relocated = tmp_path / "before", tmp_path / "after"
    original.mkdir()
    relocated.mkdir()
    sources = [source(tmp_path)]
    response = catalogue(tmp_path, monkeypatch)
    notices = tmp_path / "notices.json"
    notices.write_text(json.dumps([notice(tmp_path)]))
    evidence = [
        tmp_path / "baseline.json",
        response.parent / "receipt.json",
        response,
        notices,
        tmp_path / "proof.html",
    ]
    _pin(tmp_path / "bundle", evidence, monkeypatch)
    before = rules.compile_calendar(sources, [], {"events": []}, tmp_path, original)
    for p in evidence:
        assert shared.source_path(p) == p
        p.unlink()
    after = rules.compile_calendar(sources, [], {"events": []}, tmp_path, relocated)
    assert before == after
    assert (original / "rule-coverage.json").read_bytes() == (
        relocated / "rule-coverage.json"
    ).read_bytes()


@pytest.mark.parametrize("failure", ["original", "copy", "index", "wrong_path", "absent"])
def test_corruption_does_not_fall_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    path = tmp_path / "snapshot"
    path.write_bytes(b"data")
    directory = tmp_path / "bundle"
    _pin(directory, [path], monkeypatch)
    copy = directory / sha256(path)
    if failure == "original":
        path.write_bytes(b"bad")
    else:
        path.unlink()
        if failure == "copy":
            copy.write_bytes(b"bad")
        elif failure == "index":
            (directory / "sources.json").write_text("{}")
        elif failure == "wrong_path":
            with pytest.raises(FileNotFoundError):
                shared.source_path(tmp_path / "other" / path.name)
            return
        else:
            copy.unlink()
    with pytest.raises(ValueError):
        shared.source_path(path)


def test_rejects_traversal_and_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "snapshot"
    path.write_bytes(b"data")
    directory = tmp_path / "bundle"
    _pin(directory, [path], monkeypatch)
    copy = directory / sha256(path)
    alias = tmp_path / "link"
    alias.symlink_to(tmp_path, target_is_directory=True)
    for unsafe in (alias / path.name, directory / ".." / path.name):
        with pytest.raises(ValueError, match="unsafe"):
            shared.source_path(unsafe)
    path.unlink()
    path.symlink_to(copy)
    with pytest.raises(ValueError, match="unsafe"):
        shared.source_path(path)
    path.unlink()
    copy.rename(tmp_path / "another")
    copy.symlink_to(tmp_path / "another")
    with pytest.raises(ValueError, match="unsafe"):
        shared.source_path(path)
