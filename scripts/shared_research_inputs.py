"""Read immutable research evidence without changing paths in signed plans."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from pathlib import Path

from scripts.research_sweep import sha256

DIRECTORY = Path("/opt/grid-runs/shared-research-inputs/spot-5212-v2")
INDEX_SHA = "836c13672c091424173072435e32bb1863eaf3ff06f200fa5923f748e1e7431f"


def _regular(path: Path) -> bool:
    if ".." in path.parts or path.resolve() != path.absolute():
        raise ValueError("unsafe research input path")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ValueError("expected a regular research input")
    return True


def source_path(path: Path) -> Path:
    """Use the shared copy only for a missing file with an exact pinned path."""
    present = _regular(path)
    index = DIRECTORY / "sources.json"
    if not _regular(index):
        if DIRECTORY.exists():
            raise ValueError("missing shared input index")
        if present:
            return path
        raise FileNotFoundError(path)
    raw = index.read_bytes()
    if hashlib.sha256(raw).hexdigest() != INDEX_SHA:
        raise ValueError("shared input index changed")
    sources = json.loads(raw)
    key = str(path.absolute())
    if key not in sources:
        if present:
            return path
        raise FileNotFoundError(path)
    digest = sources[key]
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid shared input digest")
    candidate = path if present else DIRECTORY / digest
    if not _regular(candidate) or sha256(candidate) != digest:
        raise ValueError(f"missing or changed research input {path}")
    return candidate
