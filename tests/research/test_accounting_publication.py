"""Only a healthy viewer and detail worker may replace the previous publication."""

from __future__ import annotations

import os
import subprocess
import time
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import publish_accounting_study as release
from scripts import research_sweep as runner
from scripts.results_accounting import verified


def test_checksum_detects_atomic_replacement_with_equal_size_and_timestamp(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.json"
    receipt.write_bytes(b"old")
    checksum = runner.sha256(receipt)
    assert verified(receipt, checksum) == receipt
    old = receipt.stat()
    replacement = tmp_path / "receipt.tmp"
    replacement.write_bytes(b"new")
    os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
    replacement.replace(receipt)
    new = receipt.stat()
    assert (new.st_size, new.st_mtime_ns) == (old.st_size, old.st_mtime_ns)
    with pytest.raises(ValueError, match="Accounting checksum mismatch"):
        verified(receipt, checksum)
    assert verified(receipt, runner.sha256(receipt)) == receipt


@pytest.mark.parametrize("outcome", ["healthy", "restart_refused", "wrong_worker"])
@pytest.mark.parametrize("existing", [False, True])
def test_activate_publication_or_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool, outcome: str
) -> None:
    pub = Path("/opt/grid-runs/grid-rp-accounting-test/publication.json")
    env = tmp_path / "accounting.env"
    old = b"GRID_RESULTS_ACCOUNTING=/previous/publication.json\n"
    if existing:
        env.write_bytes(old)
    monkeypatch.setattr(release, "ENV_FILE", env)
    monkeypatch.setattr(release, "DETAIL_ROOT", tmp_path)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    sha = "a" * 64
    runner.write_json(
        tmp_path / "worker.json",
        {
            "accounting_sha256": "incorrect" if outcome == "wrong_worker" else sha,
            "accounting_publication": str(pub),
        },
    )

    def command(args: list[str], *, check: bool) -> None:
        assert check
        if "--no-block" in args and outcome == "restart_refused":
            raise subprocess.CalledProcessError(1, args)

    commands = Mock(side_effect=command)
    monkeypatch.setattr(subprocess, "run", commands)
    monkeypatch.setattr("urllib.request.urlopen", lambda url, timeout: BytesIO(b"ok"))
    if outcome == "healthy":
        release.activate(pub, {"publication_sha256": sha})
        assert env.read_text().splitlines() == [
            f"GRID_RESULTS_ACCOUNTING={pub}",
            f"GRID_RESULTS_ACCOUNTING_SHA256={sha}",
        ]
    else:
        with pytest.raises((subprocess.CalledProcessError, RuntimeError)):
            release.activate(pub, {"publication_sha256": sha})
        assert (env.read_bytes() if env.exists() else None) == (old if existing else None)
        commands.assert_called_with(["systemctl", "restart", *release.SERVICES], check=True)
