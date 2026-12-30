"""One bounded worker for the native owner; no strategy or accounting in Python."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from grid.instruments import INSTRUMENT_POLICY_SHA256


class NativeError(RuntimeError):
    pass


def _verify_instrument_policy(sdk: ctypes.CDLL) -> None:
    try:
        digest = sdk.grid_runtime_instrument_policy_sha256
    except AttributeError as error:
        raise NativeError("native instrument policy is missing, rebuild the runtime") from error
    digest.argtypes = []
    digest.restype = ctypes.c_char_p
    if digest() != INSTRUMENT_POLICY_SHA256.encode("ascii"):
        raise NativeError("native instrument policy mismatch, rebuild the runtime")


class Owner:
    def __init__(self, library: Path, directory: Path, configuration: dict[str, Any]) -> None:
        if not library.is_absolute() or not directory.is_absolute():
            raise NativeError("absolute native library and state paths required")
        self.library = library
        self.configuration = dict(configuration)
        with library.open("rb") as source:
            self.configuration["native_library_sha256"] = hashlib.file_digest(
                source, "sha256"
            ).hexdigest()
        self._sdk = ctypes.CDLL(str(library))
        _verify_instrument_policy(self._sdk)
        self._sdk.grid_runtime_open.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        self._sdk.grid_runtime_open.restype = ctypes.c_void_p
        self._sdk.grid_runtime_call.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self._sdk.grid_runtime_call.restype = ctypes.c_char_p
        self._sdk.grid_runtime_error.argtypes = []
        self._sdk.grid_runtime_error.restype = ctypes.c_char_p
        self._sdk.grid_runtime_close.argtypes = [ctypes.c_void_p]
        self._sdk.grid_runtime_close.restype = None
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="grid-native-owner")
        self._pending = 0
        self._closed = False
        try:
            self._handle = self._worker.submit(self._open, directory).result()
        except BaseException:
            self._worker.shutdown(wait=True)
            raise

    def _error(self) -> NativeError:
        raw = self._sdk.grid_runtime_error()
        return NativeError(raw.decode("utf-8", errors="replace") if raw else "native call failed")

    def _open(self, directory: Path) -> int:
        handle = self._sdk.grid_runtime_open(
            str(directory).encode(), self._encode(self.configuration)
        )
        if not handle:
            raise self._error()
        return int(handle)

    @staticmethod
    def _encode(value: dict[str, Any]) -> bytes:
        wire = json.dumps(value, allow_nan=False, separators=(",", ":")).encode()
        if len(wire) > 16 * 1024 * 1024:
            raise NativeError("native message exceeds bound")
        return wire

    def _call(self, request: bytes) -> Any:
        result = self._sdk.grid_runtime_call(self._handle, request)
        if result is None:
            raise self._error()
        return json.loads(result)

    async def call(self, request: dict[str, Any]) -> Any:
        if self._closed or self._pending >= 64:
            raise NativeError("native owner closed or queue saturated")
        encoded = self._encode(request)
        self._pending += 1

        def finished(future: asyncio.Future[Any]) -> None:
            self._pending -= 1
            if not future.cancelled():
                future.exception()  # Retrieve errors even when the caller was cancelled.

        # Cancellation must neither cancel a financial commit nor free its queue
        # slot while the worker is still using it. Copy before leaving the loop.
        future = asyncio.get_running_loop().run_in_executor(self._worker, self._call, encoded)
        future.add_done_callback(finished)
        return await asyncio.shield(future)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await asyncio.get_running_loop().run_in_executor(
            self._worker, self._sdk.grid_runtime_close, self._handle
        )
        self._worker.shutdown(wait=True)


def load_configuration(path: Path) -> dict[str, Any]:
    if path.stat().st_size > 1024 * 1024:
        raise NativeError("configuration size bound exceeded")
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or value.get("live_enabled") is not False:
        raise NativeError("explicit disabled paper configuration required")
    if "profile_path" in value:
        profile = (path.parent / value.pop("profile_path")).resolve()
        value["profile"] = json.loads(profile.read_text())
    return value
