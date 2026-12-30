"""The dictionary encoder must have the same wire and bounds as ordinary child values."""

from __future__ import annotations

import struct
from typing import Any

import pytest

from grid.live import store


def test_open_clients_keep_scalar_bytes_and_enforce_child_bounds() -> None:
    class Text(str):
        pass

    ids = [f"client-{i}" for i in range(3600)]
    ids.extend(["1", "1.00", "00", "-0.125", "王" * 128, "𐀀" * 129, Text("special")])
    expected = struct.pack("<BI", 7, len(ids)) + b"".join(map(store.encode, ids))
    store._short_text.cache_clear()
    assert store.encode(ids) == store.encode(tuple(ids)) == expected
    assert store._short_text.cache_info().hits == len(ids) - 2
    with pytest.raises(store.StoreError, match="depth"):
        store._encode(ids, 32)
    with pytest.raises(store.StoreError, match="record bound"):
        store._encode([ids[0], object()], 0, limit=5 + len(store.encode(ids[0])) - 1)
    with pytest.raises(store.StoreError, match="invalid binary value"):
        store.encode(["\ud800"])


def test_sparse_delta_keeps_null_wire_bytes_and_checks_each_child() -> None:
    rows = [None, {"id": 2, "filled": "1"}, None, None]
    expected = struct.pack("<BI", 7, 4) + b"\0" + store.encode(rows[1]) + b"\0\0"
    assert store.encode(rows) == store.encode(tuple(rows)) == expected
    assert store.decode(expected) == rows
    assert store._encode([None], 31, limit=6) == struct.pack("<BIB", 7, 1, 0)
    with pytest.raises(store.StoreError, match="depth"):
        store._encode([None], 32)
    with pytest.raises(store.StoreError, match="record bound"):
        store._encode([None, object()], 0, limit=5)


def test_reused_field_names_never_freeze_values_or_scalar_tags() -> None:
    data: dict[str, Any] = {"z": None, "a": "100"}
    prefix = b"\x08\x02\0\0\0\x01\0\0\0a" + store.encode("100") + b"\x01\0\0\0z"
    for value in (None, True, False, 0, 1, 2**64 - 1, -1, store.SignedInt(1), "0.01", [1, 2]):
        data["z"] = value
        assert store.encode(data) == prefix + store.encode(value)
    for invalid in (2**64, -(2**63) - 1, float("inf"), object()):
        data["z"] = invalid
        with pytest.raises(store.StoreError):
            store.encode(data)


@pytest.mark.parametrize("value", [True, None, 2**64 - 1])
def test_scalar_bounds_hold_before_the_next_field(
    monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    nested: Any = {"a": value, "b": value}
    for _ in range(32):
        nested = [nested]
    with pytest.raises(store.StoreError, match="depth"):
        store.encode(nested)
    limit = struct.calcsize("<BII") + len("a") + len(store.encode(value)) - 1
    monkeypatch.setattr(store, "RECORD_LIMIT", limit)
    with pytest.raises(store.StoreError, match="record bound"):
        store.encode({"a": value, "b": object()})


def test_only_small_builtin_fields_are_retained() -> None:
    class Text(str):
        pass

    store._fields.cache_clear()
    for i in range(200):
        store.encode({str(i): False, "other": True})
    before = store._fields.cache_info()
    assert 0 < before.currsize <= 128
    for data in (
        {Text("a"): 0, "b": 1},
        {"a" * 65: 0, "b": 1},
        {"é": 0, "b": 1},
        {str(i): i for i in range(33)},
    ):
        assert store.decode(store.encode(data)) == data
    assert store._fields.cache_info() == before
