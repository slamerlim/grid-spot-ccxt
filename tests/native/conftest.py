from __future__ import annotations

import os
from pathlib import Path

import pytest
import pytest_socket


@pytest.fixture(autouse=True)
def local_async_sockets() -> None:
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)


@pytest.fixture
def library() -> Path:
    path = os.environ.get("GRID_NATIVE_LIBRARY")
    if path is None:
        pytest.skip("set GRID_NATIVE_LIBRARY to the locally built C++ runtime")
    result = Path(path).resolve()
    assert result.is_file()
    return result
