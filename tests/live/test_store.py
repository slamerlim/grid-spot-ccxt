from __future__ import annotations

import errno
import gc
import hashlib
import os
import struct
import subprocess
import sys
import weakref
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

from grid.live import store as live_store
from grid.live.store import _INDEX, SignedInt, Store, StoreError, decode, encode, identity, restore


def opened(directory: Path) -> Store:
    result = Store(directory)
    result.replay(lambda _: None)
    return result


def lookup(store: Store, key: str) -> dict[str, Any]:
    record = store.lookup(key)
    assert isinstance(record, dict)
    return record


def fdpath(fd: int) -> Path:
    return Path(os.readlink(f"/proc/self/fd/{fd}"))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "00"),
        (False, "01"),
        (True, "02"),
        (-1, "03ffffffffffffffff"),
        (SignedInt(1), "030100000000000000"),
        (1, "040100000000000000"),
        (0.5, "05000000000000e03f"),
        ("001", "0603000000303031"),
        ([], "0700000000"),
        ({}, "0800000000"),
        ("1.25", "090002000000010000007d"),
        ("0", "09000000000000000000"),
    ],
)
def test_native_codec_literal_vectors(value: Any, expected: str) -> None:
    raw = bytes.fromhex(expected)
    assert encode(value) == raw
    assert decode(raw) == value
    assert encode(decode(raw)) == raw
    assert identity(value) == hashlib.sha256(raw).hexdigest()


def test_dictionary_strings_keep_native_tags_and_child_depth_refusal() -> None:
    value: Any = {"b": "1.25", "a": "xyz"}
    wire = bytes.fromhex("08020000000100000061060300000078797a0100000062090002000000010000007d")
    assert encode(value) == wire and decode(wire) == value
    for _ in range(31):
        value = {"n": value}
    assert decode(encode(value)) == value
    with pytest.raises(StoreError, match="binary depth bound"):
        encode({"n": value})
    malformed: Any = "\ud800"
    for _ in range(33):
        malformed = {"n": malformed}
    with pytest.raises(StoreError, match="binary depth bound"):
        encode(malformed)


def test_monitor_reuses_only_exact_current_command_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monitor = live_store.MonitorSnapshot()
    work = tmp_path / "work"
    workspace = live_store.lock_paper_workspace(work)
    commands: dict[str, dict[str, Any]] = {
        "z": dict(id="z", status="queued", proof=[1, 2]),
        "a": dict(id="a", status="queued", proof=[1, 2]),
    }
    payload = dict(heartbeat_ms=1, status=dict(commands=commands))
    encoded = live_store._encode
    encoded_rows: list[str] = []

    def track(value: Any, depth: int, *args: Any, **kwargs: Any) -> bytes:
        if depth == 3:
            encoded_rows.append(value["id"])
        return encoded(value, depth, *args, **kwargs)

    monkeypatch.setattr(live_store, "_encode", track)

    def save(*rows: str) -> None:
        monitor.publish(work, payload, workspace=workspace)
        assert encoded_rows == list(rows)
        encoded_rows.clear()
        assert (work / "monitor.bin").read_bytes() == encode(payload)
        assert live_store.read_snapshot(work, "monitor.bin", workspace=workspace) == payload

    try:
        save("a", "z")
        payload["heartbeat_ms"] = 2
        save()
        # A nested edit changes the wire type even if it compares equal in Python.
        commands["z"]["proof"][0] = True
        removed = commands.pop("a")
        save("z")
        save()
        commands["a"] = removed
        save("a")
    finally:
        os.close(workspace.fd)


def test_monitor_preserves_grid_types_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monitor = live_store.MonitorSnapshot()
    work = tmp_path / "work"
    workspace = live_store.lock_paper_workspace(work)
    path = work / "monitor.bin"
    commands: dict[str, Any] = {"a": {"id": SignedInt(1)}, "b": {"id": 1}}
    payload: dict[str, Any] = dict(status=dict(commands=commands))
    try:
        monitor.publish(work, payload, workspace=workspace)
        prior = path.read_bytes()
        assert prior == encode(payload)
        saved = live_store.read_snapshot(work, "monitor.bin", workspace=workspace)
        assert type(saved["status"]["commands"]["a"]["id"]) is SignedInt

        nested: Any = "value"
        for _ in range(32):
            nested = [nested]
        commands["a"] = {"nested": nested}
        with pytest.raises(StoreError, match="binary depth bound"):
            monitor.publish(work, payload, workspace=workspace)
        assert path.read_bytes() == prior

        del commands["a"]
        payload["status"]["extra"] = "x" * len(prior)
        with monkeypatch.context() as small:
            small.setattr(live_store, "RECORD_LIMIT", len(prior))
            with pytest.raises(StoreError, match="binary record bound"):
                monitor.publish(work, payload, workspace=workspace)
        assert path.read_bytes() == prior
        assert not (work / "monitor.bin.partial").exists()
    finally:
        os.close(workspace.fd)


def test_dictionary_string_size_refuses_before_the_next_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("grid.live.store.RECORD_LIMIT", 30)
    with pytest.raises(StoreError, match="binary record bound"):
        encode({"a": "x" * 20, "b": object()})


@pytest.mark.parametrize("invalid_key", [True, False])
def test_dictionary_key_failure_precedes_length_and_value_access(invalid_key: bool) -> None:
    events: list[str] = []

    class Observed(dict[str, Any]):
        def __iter__(self) -> Any:
            events.append("iterate")
            try:
                yield "a"
                if invalid_key:
                    yield 1
                raise LookupError("key iteration failed")
            finally:
                events.append("closed")

        def __len__(self) -> int:
            raise AssertionError("length inspected before key validation")

        def __getitem__(self, key: str) -> Any:
            raise AssertionError("value inspected before key validation")

    error = StoreError if invalid_key else LookupError
    reason = "binary object keys must be strings" if invalid_key else "key iteration failed"
    with pytest.raises(error, match=reason):
        encode(Observed())
    assert events == ["iterate", "closed"]


@pytest.mark.parametrize("value", [[0, 0], (0, 2**64 - 1), [2**64 - 1, 2**64 - 1]])
def test_unsigned_pair_keeps_native_array_wire_and_fresh_values(value: Any) -> None:
    expected = list(value)
    wire = b"\x07\x02\x00\x00\x00" + b"".join(
        b"\x04" + struct.pack("<Q", item) for item in expected
    )
    assert encode(value) == wire
    first, second = decode(wire), decode(wire)
    assert type(first) is list and first == second == expected
    assert all(type(item) is int for item in first)
    first[0] = 99
    assert second == expected and list(value) == expected


@pytest.mark.parametrize("value", [SignedInt(0), SignedInt(1), -1, True, False, 1.5, "1"])
def test_pair_preserves_non_unsigned_scalar_tags(value: Any) -> None:
    wire = b"\x07\x02\x00\x00\x00" + encode(value) + encode(2)
    assert encode([value, 2]) == wire
    decoded = decode(wire)
    expected_type = SignedInt if type(value) is int and value < 0 else type(value)
    assert type(decoded[0]) is expected_type and decoded == [value, 2]


def test_pair_container_subclass_uses_its_original_iteration_contract() -> None:
    class Rows(list[int]):
        def __iter__(self) -> Any:
            return iter((3, 4))

    assert decode(encode(Rows([1, 2]))) == [3, 4]


def test_pair_buffer_subclasses_keep_scalar_read_order() -> None:
    calls: list[Any] = []

    class ObservedBytes(bytes):
        def __getitem__(self, index: Any) -> Any:
            calls.append(index)
            return super().__getitem__(index)

    class ObservedBuffer(bytearray):
        def __getitem__(self, index: Any) -> Any:
            calls.append(index)
            return super().__getitem__(index)

    wire = encode([1, 1.5])
    data: Any
    for data in (ObservedBytes(wire), ObservedBuffer(wire)):
        calls.clear()
        assert decode(data) == [1, 1.5]
        assert calls == [0, 5, 14] and bytes(data) == wire
    mutable: Any = bytearray(encode([1, 2]))
    assert decode(mutable) == [1, 2]


def test_pair_preserves_depth_truncation_and_unknown_tag_refusals() -> None:
    value: Any = [1, 2]
    for _ in range(31):
        value = [value]
    assert decode(encode(value)) == value
    with pytest.raises(StoreError, match="binary depth bound"):
        encode([value])
    wire = encode([1, 2])
    with pytest.raises(StoreError, match="binary depth bound"):
        decode(b"\x07\x01\x00\x00\x00" * 32 + wire)
    for cut in range(len(wire)):
        with pytest.raises(StoreError):
            decode(wire[:cut])
    with pytest.raises(StoreError, match="unknown binary value"):
        decode(wire[:14] + b"\xff" + wire[15:])


@pytest.mark.parametrize(
    ("limit", "reason"), [(1, "binary collection bound"), (22, "binary record bound")]
)
def test_pair_preserves_collection_and_output_bounds(
    monkeypatch: pytest.MonkeyPatch, limit: int, reason: str
) -> None:
    monkeypatch.setattr("grid.live.store.RECORD_LIMIT", limit)
    with pytest.raises(StoreError, match=reason):
        encode([1, 2])


def test_exact_strings_and_large_decimal_do_not_change_global_integer_limit() -> None:
    values = ["-0", "1.00", "001", "+1", "1e8", "0.001", "-25.125", "9" * 4096]
    for value in values:
        assert decode(encode(value)) == value
    maximum_coefficient = bytes([255]) * 2048
    value = decode(struct.pack("<BBII", 9, 0, 0, 2048) + maximum_coefficient)
    assert len(value) == 4933
    assert value[:20] == "11897314953572317650"
    assert encode(decode(encode({"é": [1], "a": "1.01"}))) == encode({"a": "1.01", "é": [1]})


def test_text_encoding_cache_is_bounded_and_retains_unicode_validation() -> None:
    from grid.live import store as module

    module._short_text.cache_clear()
    for index in range(8200):
        assert decode(encode(f"market-{index}")) == f"market-{index}"
    assert module._short_text.cache_info().currsize == 8192
    for value in ("١", "६", "²", "３", "é" * 128, "𐀀" * 129):
        raw = value.encode("utf-8")
        expected = b"\x06" + struct.pack("<I", len(raw)) + raw
        assert encode(value) == expected
        assert decode(expected) == value
    before = module._short_text.cache_info().currsize
    for _ in range(2):
        with pytest.raises(StoreError):
            encode("\ud800")
    assert module._short_text.cache_info().currsize == before


@pytest.mark.parametrize("as_key", [True, False])
def test_dictionary_text_cache_keeps_character_and_exact_type_bounds(as_key: bool) -> None:
    from grid.live import store as module

    class Text(str):
        pass

    for length in (128, 129):
        for text in ("𐀀" * length, Text("𐀀" * length)):
            module._short_text.cache_clear()
            value = {text: "value"} if as_key else {"key": text}
            assert decode(encode(value)) == value
            expected = 2 if type(text) is str and length == 128 else 1
            assert module._short_text.cache_info().currsize == expected
    before = module._short_text.cache_info().currsize
    malformed = {"\ud800": "value"} if as_key else {"key": "\ud800"}
    for _ in range(2):
        with pytest.raises(StoreError, match="invalid binary value"):
            encode(malformed)
    assert module._short_text.cache_info().currsize == before


@pytest.mark.parametrize(
    ("operation", "expected_error"),
    [
        ("encode", None),
        ("encode_unsupported", "unsupported binary value"),
        ("encode_depth", "binary depth bound"),
        ("encode_unicode", "invalid binary value"),
        ("decode", None),
        ("decode_trailing", "binary trailing bytes"),
        ("decode_incomplete", "incomplete binary value"),
        ("decode_depth", "binary depth bound"),
        ("decode_unicode", "invalid binary value"),
    ],
)
def test_codec_releases_recursive_visitor_without_waiting_for_cyclic_gc(
    operation: str, expected_error: str | None
) -> None:
    # A recursive closure can otherwise keep its output/input buffer alive
    # after return, until an unrelated cyclic collection scans the owner heap.
    large = "x" * (1024 * 1024)
    wire = b"\x06" + struct.pack("<I", len(large)) + large.encode()
    nested: Any = None
    for _ in range(33):
        nested = [nested]
    visitors: list[weakref.ReferenceType[Any]] = []

    def observe(frame: FrameType, event: str, _: Any) -> None:
        if (
            event == "call"
            and frame.f_code.co_filename == encode.__code__.co_filename
            and frame.f_code.co_name == "visit"
            and frame.f_locals.get("depth") == 0
        ):
            visitors.append(weakref.ref(frame.f_locals["visit"]))

    def invoke() -> None:
        try:
            if operation == "encode":
                assert encode(large) == wire
            elif operation == "encode_unsupported":
                encode([large, object()])
            elif operation == "encode_depth":
                encode([large, nested])
            elif operation == "encode_unicode":
                encode([large, "\ud800"])
            elif operation == "decode":
                assert decode(wire) == large
            elif operation == "decode_trailing":
                decode(wire + b"\x00")
            elif operation == "decode_incomplete":
                decode(wire[:-1])
            elif operation == "decode_depth":
                decode(b"\x07\x01\x00\x00\x00" * 33 + b"\x00")
            else:
                assert operation == "decode_unicode"
                decode(b"\x06\x01\x00\x00\x00\xff")
        except StoreError as error:
            assert str(error) == expected_error
        else:
            assert expected_error is None

    gc.collect()
    previous = sys.getprofile()
    try:
        sys.setprofile(observe)
        invoke()
    finally:
        sys.setprofile(previous)
    assert len(visitors) == 1
    # There is deliberately no gc.collect() between invocation and this check.
    assert visitors[0]() is None


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\x00\x00",
        b"\x0a",
        b"\x04\x01",
        b"\x05" + struct.pack("<d", float("nan")),
        b"\x06\x01\x00\x00\x00\xff",
        b"\x07\xff\xff\xff\xff",
        b"\x08\x02\x00\x00\x00\x01\x00\x00\x00a\x00\x01\x00\x00\x00a\x00",
        struct.pack("<BBII", 9, 2, 0, 0),
        struct.pack("<BBII", 9, 0, 4097, 0),
        struct.pack("<BBII", 9, 0, 0, 1) + b"\x00",
        b"\x07\x01\x00\x00\x00" * 33 + b"\x00",
    ],
)
def test_malformed_codec_is_refused(raw: bytes) -> None:
    with pytest.raises(StoreError):
        decode(raw)


def test_truncated_nested_record_never_decodes_a_partial_value() -> None:
    value = {
        "bars": [[3_600_000, 1120403456], [7_200_000, 1120534528]],
        "exact": ["0.001", "-25.125", "9" * 601],
        "scalars": [None, False, True, SignedInt(1), -(1 << 63), (1 << 64) - 1, 0.5, "é"],
    }
    raw = encode(value)
    assert decode(raw) == value
    assert type(decode(raw)["scalars"][3]) is SignedInt
    for length in range(len(raw)):
        with pytest.raises(StoreError):
            decode(raw[:length])


@pytest.mark.parametrize(
    "value", [1 << 64, -(1 << 63) - 1, SignedInt(1 << 63), float("inf"), {1: "x"}, object()]
)
def test_unsupported_or_out_of_range_codec_is_refused(value: Any) -> None:
    with pytest.raises(StoreError):
        encode(value)


def test_native_constructed_frame_replays_and_retains_signed_tag(tmp_path: Path) -> None:
    # Independent literal encoding: {"key":"x", "version": signed 1}.
    payload = bytes.fromhex(
        "0802000000030000006b65790601000000780700000076657273696f6e030100000000000000"
    )
    frame = (
        struct.pack(
            "<8sQQ32s32s", b"GRIDJ001", len(payload), 1, bytes(32), hashlib.sha256(payload).digest()
        )
        + payload
    )
    directory = tmp_path / "native"
    directory.mkdir()
    (directory / "transactions.bin").write_bytes(frame)
    with Store(directory) as store:
        records: list[Any] = []
        store.replay(records.append)
        assert encode(records[0]) == payload
        assert type(records[0]["version"]) is SignedInt
        assert store.lookup("x") == records[0]
        store.append({"key": "x", "version": 2})
        assert store.lookup("x") == {"key": "x", "version": 2}
    assert (directory / "transactions.bin").read_bytes().startswith(frame)
    assert Store.verify(directory)["sequence"] == 2


def test_owner_lock_lookup_and_derived_index_rebuild(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    with opened(directory) as store:
        with pytest.raises(StoreError):
            Store(directory)
        store.append({"key": "order", "state": "attempted", "quantity": "1.01"})
        store.append({"key": "other", "state": "waiting"})
        store.append({"key": "order", "state": "unknown", "quantity": "1.01"})
        assert lookup(store, "order")["state"] == "unknown"
        assert store.lookup("absent") is None
        store.checkpoint({"ignored": True})
    journal = (directory / "transactions.bin").read_bytes()
    (directory / "lookup.bin").write_bytes(b"broken derived index")
    (directory / "lookup_heads.bin").write_bytes(b"broken derived heads")
    (directory / "checkpoint.bin").write_bytes(b"not authoritative")
    with opened(directory) as store:
        assert store.sequence == 3
        assert lookup(store, "order")["state"] == "unknown"
    assert (directory / "transactions.bin").read_bytes() == journal


@pytest.mark.parametrize(
    "damage", ["head_zero", "head_bit", "head_truncate", "index_bit", "index_truncate"]
)
def test_online_derived_index_corruption_never_reports_missing(tmp_path: Path, damage: str) -> None:
    directory = tmp_path / "state"
    expected = {"key": "trade", "amount": "1.25"}
    with opened(directory) as store:
        store.append({"key": "previous"})
        store.append(expected)
        if damage.startswith("head"):
            target = directory / "lookup_heads.bin"
            offset = int.from_bytes(hashlib.sha256(encode("trade")).digest()[:2], "little") * 40
        else:
            target, offset = directory / "lookup.bin", _INDEX.size
        with target.open("r+b") as output:
            if damage.endswith("truncate"):
                output.truncate(_INDEX.size if damage.startswith("index") else 40)
            else:
                output.seek(offset)
                original = output.read(1)
                output.seek(offset)
                output.write(bytes(40) if damage == "head_zero" else bytes([original[0] ^ 1]))
        with pytest.raises(StoreError, match="derived"):
            store.lookup("trade")
        assert not store.healthy
        with pytest.raises(StoreError):
            store.append({"key": "trade", "amount": "2.5"})
    with opened(directory) as restored:
        assert restored.lookup("trade") == expected


def test_partial_append_refuses_recovery_without_destroying_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "state"
    store = opened(directory)
    write = os.write
    attempted = False

    def partial(fd: int, data: Any) -> int:
        nonlocal attempted
        if fdpath(fd).name == "transactions.bin":
            if attempted:
                raise OSError(errno.ENOSPC, "injected capacity failure")
            attempted = True
            return write(fd, data[:19])
        return write(fd, data)

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", partial)
        with pytest.raises(StoreError, match="append"):
            store.append({"key": "attempt", "attempted": True})
    assert not store.healthy and store.sequence == 0
    with pytest.raises(StoreError):
        store.append({"anything": "else"})
    store.close()
    original = (directory / "transactions.bin").read_bytes()
    with Store(directory) as reopened, pytest.raises(StoreError, match="header"):
        reopened.replay(lambda _: None)
    assert len(original) == 19
    assert (directory / "transactions.bin").read_bytes() == original


@pytest.mark.parametrize("boundary", ["journal_sync", "index_write", "heads_write"])
def test_complete_unacknowledged_record_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    directory = tmp_path / "state"
    store = opened(directory)
    sync, write, pwrite = os.fsync, os.write, os.pwrite

    def sync_fault(fd: int) -> None:
        sync(fd)
        if boundary == "journal_sync" and fdpath(fd).name == "transactions.bin":
            raise OSError(errno.EIO, "injected after journal sync")

    def write_fault(fd: int, data: Any) -> int:
        if boundary == "index_write" and fdpath(fd).name == "lookup.bin":
            raise OSError(errno.EIO, "injected index failure")
        return write(fd, data)

    def pwrite_fault(fd: int, data: Any, offset: int) -> int:
        if boundary == "heads_write":
            raise OSError(errno.EIO, "injected head failure")
        return pwrite(fd, data, offset)

    attempt = {"key": "order", "attempted": True, "state": "unknown"}
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", sync_fault)
        patch.setattr(os, "write", write_fault)
        patch.setattr(os, "pwrite", pwrite_fault)
        with pytest.raises(StoreError):
            store.append(attempt)
    assert not store.healthy and store.sequence == 0
    store.close()
    with opened(directory) as recovered:
        assert recovered.sequence == 1
        assert recovered.lookup("order") == attempt


def test_short_writes_and_interruptions_are_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with opened(tmp_path / "state") as store:
        write, pread = os.write, os.pread
        attempts = reads = 0

        def short_write(fd: int, data: Any) -> int:
            nonlocal attempts
            attempts += 1
            if attempts % 3 == 0:
                raise InterruptedError
            return write(fd, data[:7])

        def short_read(fd: int, length: int, offset: int) -> bytes:
            nonlocal reads
            reads += 1
            if reads % 3 == 0:
                raise InterruptedError
            return pread(fd, min(length, 3), offset)

        monkeypatch.setattr(os, "write", short_write)
        monkeypatch.setattr(os, "pread", short_read)
        store.append({"key": "order", "amount": "1234.56789"})
        assert lookup(store, "order")["amount"] == "1234.56789"
        assert reads > 3


def test_process_exit_after_journal_sync_retains_unknown_attempt(tmp_path: Path) -> None:
    source = tmp_path / "state"
    script = """
import os
import sys
from pathlib import Path
from grid.live.store import Store
store = Store(Path(sys.argv[1]))
store.replay(lambda _: None)
sync = os.fsync
def crash(fd):
    sync(fd)
    if Path(os.readlink(f'/proc/self/fd/{fd}')).name == 'transactions.bin':
        os._exit(37)
os.fsync = crash
store.append({'key':'order', 'state':'unknown', 'attempted':True})
raise AssertionError('unexpected append acknowledgement')
"""
    child = subprocess.run([sys.executable, "-c", script, str(source)], check=False, timeout=10)
    assert child.returncode == 37
    with opened(source) as store:
        assert store.sequence == 1
        assert lookup(store, "order") == {"key": "order", "state": "unknown", "attempted": True}


def test_backup_binding_restore_extension_and_checkpoint(tmp_path: Path) -> None:
    source, backup, next_backup = (tmp_path / name for name in ("state", "backup", "next"))
    with opened(source) as store:
        store.append({"key": "a", "state": "attempted"})
        store.checkpoint({"a": "attempted"})
        checkpoint = (source / "checkpoint.bin").read_bytes()
        assert hashlib.sha256(checkpoint[:-32]).digest() == checkpoint[-32:]
        assert decode(checkpoint[:-32])["sequence"] == 1
        store.backup(backup)
    assert (source / "transactions.bin").read_bytes() == (backup / "transactions.bin").read_bytes()
    assert Store.verify(backup)["backup_verified"] is False
    assert Store.verify(backup, True)["backup_verified"] is True
    with opened(backup) as restored:
        assert lookup(restored, "a")["state"] == "attempted"
        restored.append({"key": "a", "state": "unknown"})
        restored.backup(next_backup)
    assert Store.verify(backup)["sequence"] == 2
    with pytest.raises(StoreError, match="receipt"):
        Store.verify(backup, True)
    assert Store.verify(next_backup, True)["sequence"] == 2


@pytest.mark.parametrize("damage", ["empty", "complete_prefix", "partial", "corrupt"])
def test_backup_refuses_rollback_and_corruption(tmp_path: Path, damage: str) -> None:
    source, backup = tmp_path / "state", tmp_path / "backup"
    with opened(source) as store:
        store.append({"key": "a", "state": "attempted"})
        prefix_size = (source / "transactions.bin").stat().st_size
        store.append({"key": "a", "state": "unknown"})
        store.backup(backup)
    journal = backup / "transactions.bin"
    raw = journal.read_bytes()
    broken = {
        "empty": b"",
        "complete_prefix": raw[:prefix_size],
        "partial": raw[:-1],
        "corrupt": raw[:-1] + bytes([raw[-1] ^ 1]),
    }[damage]
    journal.write_bytes(broken)
    with pytest.raises(StoreError):
        Store.verify(backup, True)
    with Store(backup) as store, pytest.raises(StoreError):
        store.replay(lambda _: None)
    assert journal.read_bytes() == broken


def test_receipt_absence_partial_publication_and_missing_journal(tmp_path: Path) -> None:
    source = tmp_path / "state"
    with opened(source) as store:
        store.append({"key": "a"})
    assert Store.verify(source)["backup_verified"] is False
    with pytest.raises(StoreError, match="receipt"):
        Store.verify(source, True)
    (source / "backup.bin.partial").write_bytes(b"interrupted publication")
    with pytest.raises(StoreError, match="publication"):
        Store.verify(source, True)
    with Store(source) as store, pytest.raises(StoreError, match="publication"):
        store.replay(lambda _: None)
    (source / "transactions.bin").unlink()
    with pytest.raises(StoreError, match="missing journal"):
        Store(source)
    assert not (source / "transactions.bin").exists()


@pytest.mark.parametrize("target", ["backup.bin", "transactions.bin", "backup"])
def test_backup_verification_requires_successful_publication_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    backup = tmp_path / "backup"
    with opened(tmp_path / "state") as store:
        store.append({"key": "attempted"})
        store.backup(backup)
    original = {path.name: path.read_bytes() for path in backup.iterdir()}
    sync = os.fsync

    def fail(fd: int) -> None:
        if fdpath(fd).name == target:
            raise OSError(errno.EIO, "injected sync failure")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with pytest.raises(StoreError, match="verification"):
            Store.verify(backup, True)
        assert Store.verify(backup)["backup_verified"] is False
    assert {path.name: path.read_bytes() for path in backup.iterdir()} == original
    assert Store.verify(backup, True)["backup_verified"] is True


def test_rename_success_with_failed_directory_sync_is_retained_and_reverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup = tmp_path / "backup"
    sync = os.fsync

    def fail(fd: int) -> None:
        if fdpath(fd) == backup and (backup / "backup.bin").exists():
            raise OSError(errno.EIO, "injected after publication rename")
        sync(fd)

    with opened(tmp_path / "state") as store:
        store.append({"key": "attempted"})
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail)
            with pytest.raises(StoreError, match="publication"):
                store.backup(backup)
            assert (backup / "backup.bin").exists()
            with pytest.raises(StoreError):
                Store.verify(backup, True)
        assert Store.verify(backup, True)["backup_verified"] is True
        with pytest.raises(StoreError, match="exclusive"):
            store.backup(backup)


def test_receipt_replacement_during_verification_is_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup = tmp_path / "backup"
    with opened(tmp_path / "state") as store:
        store.append({"key": "attempted"})
        store.backup(backup)
    sync = os.fsync

    def replace(fd: int) -> None:
        sync(fd)
        if fdpath(fd) == backup:
            new = backup / "replacement.bin"
            new.write_bytes((backup / "backup.bin").read_bytes())
            new.replace(backup / "backup.bin")

    monkeypatch.setattr(os, "fsync", replace)
    with pytest.raises(StoreError, match="changed|replaced|single-link"):
        Store.verify(backup, True)


def test_symlinks_hardlinks_and_traversal_refused_without_truncation(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(target, target_is_directory=True)
    with pytest.raises(StoreError):
        Store(alias / "state")
    with pytest.raises(StoreError):
        Store(target / ".." / "state")
    source = tmp_path / "source.bin"
    source.write_bytes(b"preserved immutable evidence")
    (target / "transactions.bin").write_bytes(b"")
    os.link(source, target / "lookup.bin")
    with pytest.raises(StoreError, match="single-link"):
        Store(target)
    assert source.read_bytes() == b"preserved immutable evidence"


def test_new_directory_entries_are_synced_in_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []
    sync = os.fsync

    def observe(fd: int) -> None:
        seen.append(fdpath(fd))
        sync(fd)

    monkeypatch.setattr(os, "fsync", observe)
    with opened(tmp_path / "new" / "state") as store:
        assert tmp_path in seen
        assert tmp_path / "new" in seen
        store.backup(tmp_path / "copies" / "backup")
        assert tmp_path / "copies" in seen


def test_callback_failure_poisons_owner_and_closed_store_releases_lock(tmp_path: Path) -> None:
    source = tmp_path / "state"
    with opened(source) as store:
        store.append({"key": "attempt"})

    def fail(_: Any) -> None:
        raise ValueError("invalid financial identity")

    with Store(source) as store:
        with pytest.raises(ValueError, match="identity"):
            store.replay(fail)
        assert not store.healthy
        with pytest.raises(StoreError):
            store.replay(lambda _: None)
    assert not store.healthy
    with pytest.raises(StoreError):
        store.lookup("attempt")
    store.close()
    with opened(source) as recovered:
        assert recovered.sequence == 1


@pytest.mark.parametrize("previous", [False, True])
def test_valid_old_head_cannot_hide_a_committed_trade(tmp_path: Path, previous: bool) -> None:
    directory = tmp_path / "state"
    with opened(directory) as store:
        if previous:
            store.append({"key": "trade", "amount": "0.5"})
        heads = directory / "lookup_heads.bin"
        offset = int.from_bytes(hashlib.sha256(encode("trade")).digest()[:2], "little") * 40
        with heads.open("rb") as source:
            source.seek(offset)
            old_head = source.read(40)
        store.append({"key": "trade", "amount": "1.25"})
        with heads.open("r+b") as output:
            output.seek(offset)
            output.write(old_head)
        with pytest.raises(StoreError, match="head"):
            store.lookup("trade")
        assert not store.healthy
    with opened(directory) as recovered:
        assert lookup(recovered, "trade")["amount"] == "1.25"


@pytest.mark.parametrize("operation", ["lookup", "append", "backup"])
def test_online_journal_path_replacement_is_refused(tmp_path: Path, operation: str) -> None:
    directory = tmp_path / "state"
    with opened(directory) as store:
        store.append({"key": "trade", "amount": "1.25"})
        journal = directory / "transactions.bin"
        raw = journal.read_bytes()
        journal.rename(directory / "preserved-original.bin")
        journal.write_bytes(raw)
        with pytest.raises(StoreError, match="replaced|changed"):
            if operation == "lookup":
                store.lookup("missing")
            elif operation == "append":
                store.append({"key": "another", "amount": "2.5"})
            else:
                store.backup(tmp_path / "backup")
        assert journal.read_bytes() == raw


@pytest.mark.parametrize("damage", ["prefix", "payload"])
def test_online_journal_damage_cannot_return_missing(tmp_path: Path, damage: str) -> None:
    directory = tmp_path / "state"
    with opened(directory) as store:
        store.append({"key": "first"})
        journal = directory / "transactions.bin"
        prefix = journal.stat().st_size
        store.append({"key": "trade", "amount": "1.25"})
        with journal.open("r+b") as output:
            if damage == "prefix":
                output.truncate(prefix)
            else:
                output.seek(90)
                original = output.read(1)
                output.seek(90)
                output.write(bytes([original[0] ^ 1]))
        with pytest.raises(StoreError, match="changed|checksum"):
            store.lookup("missing" if damage == "prefix" else "first")
        assert not store.healthy


def test_replaced_owner_lock_is_detected_before_append(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    with opened(directory) as store:
        store.append({"key": "trade"})
        raw = (directory / "transactions.bin").read_bytes()
        (directory / "owner.lock").rename(directory / "preserved-owner.lock")
        with opened(directory), pytest.raises(StoreError, match="replaced|changed"):
            store.append({"key": "must-not-append"})
        assert not store.healthy
        assert (directory / "transactions.bin").read_bytes() == raw


@pytest.mark.parametrize("damage", ["owner_lock", "directory"])
@pytest.mark.parametrize("operation", ["append", "checkpoint"])
def test_publication_rechecks_owner_identity_after_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, operation: str
) -> None:
    source = tmp_path / "state"
    preserved = tmp_path / "preserved-state"
    sync = os.fsync
    changed = False
    with opened(source) as store:
        store.append({"key": "original"})

        def replace(fd: int) -> None:
            nonlocal changed
            sync(fd)
            target = "transactions.bin" if operation == "append" else "checkpoint.bin.partial"
            if not changed and fdpath(fd) == source / target:
                changed = True
                if damage == "owner_lock":
                    (source / "owner.lock").rename(source / "preserved-owner.lock")
                    (source / "owner.lock").touch()
                else:
                    source.rename(preserved)
                    source.mkdir()

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", replace)
            with pytest.raises(StoreError, match="replaced"):
                if operation == "append":
                    store.append({"key": "attempt", "attempted": True})
                else:
                    store.checkpoint({"attempted": True})
        assert changed and not store.healthy
        with pytest.raises(StoreError):
            store.guard()
    retained = source if damage == "owner_lock" else preserved
    with opened(retained) as recovered:
        assert recovered.lookup("original") == {"key": "original"}
        assert recovered.sequence == (2 if operation == "append" else 1)
        if operation == "append":
            assert recovered.lookup("attempt") == {"key": "attempt", "attempted": True}
            receipt = recovered.backup(tmp_path / "recovered-backup")
            assert receipt["backup_verified"] is True and receipt["sequence"] == 2
    if operation == "append":
        with opened(tmp_path / "recovered-backup") as restored:
            assert restored.lookup("attempt") == {"key": "attempt", "attempted": True}


def test_inherited_process_cannot_use_writer_or_release_parent_lock(tmp_path: Path) -> None:
    script = """
import os
import sys
from pathlib import Path
from grid.live.store import Store, StoreError
path = Path(sys.argv[1])
store = Store(path)
store.replay(lambda _: None)
store.append({'key': 'original'})
pid = os.fork()
if pid == 0:
    assert not store.healthy
    for operation in (
        store.guard,
        lambda: store.lookup('original'),
        lambda: store.append({'key': 'inherited-attempt', 'attempted': True}),
        lambda: store.checkpoint({'unowned': True}),
        lambda: store.backup(path.parent / 'child-backup'),
    ):
        try:
            operation()
        except StoreError:
            pass
        else:
            os._exit(74)
    store.close()
    os._exit(73)
_, status = os.waitpid(pid, 0)
assert os.waitstatus_to_exitcode(status) == 73
try:
    Store(path)
except StoreError:
    pass
else:
    raise AssertionError('child close released parent ownership')
store.guard()
store.append({'key': 'parent'})
assert store.lookup('inherited-attempt') is None
assert not (path / 'checkpoint.bin').exists()
assert not (path.parent / 'child-backup').exists()
store.close()
assert Store.verify(path)['sequence'] == 2
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "state")],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert child.returncode == 0, child.stderr


def test_owner_directory_replacement_is_detected_before_lookup(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    with opened(directory) as store:
        store.append({"key": "trade"})
        directory.rename(tmp_path / "preserved-state")
        directory.mkdir()
        with pytest.raises(StoreError, match="directory replaced"):
            store.lookup("trade")
        assert not store.healthy and not list(directory.iterdir())


def test_backup_returns_verified_receipt_with_one_full_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup = tmp_path / "backup"
    verify = Store.verify
    calls: list[tuple[Path, bool]] = []

    def observed(directory: Path, require_backup_receipt: bool = False) -> dict[str, Any]:
        calls.append((directory, require_backup_receipt))
        return verify(directory, require_backup_receipt)

    with opened(tmp_path / "state") as store:
        store.append({"key": "trade", "amount": "1.25"})
        monkeypatch.setattr(Store, "verify", staticmethod(observed))
        receipt = store.backup(backup)
        assert calls == [(backup, True)]
        assert receipt == verify(backup, True)
        assert receipt["backup_verified"] is True and receipt["activated"] is False
        assert decode((backup / "backup.bin").read_bytes()) == {
            key: value for key, value in receipt.items() if key != "backup_verified"
        }


@pytest.mark.parametrize(
    "fault",
    [
        "journal_write",
        "journal_write_same_stat",
        "journal_replace",
        "receipt_write",
        "directory_replace",
        "partial",
        "rename",
    ],
)
def test_backup_publication_cannot_use_stale_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    source, backup = tmp_path / "state", tmp_path / "backup"
    rename = os.rename
    original_stat, original_fstat = os.stat, os.fstat

    def interrupted(src: str, dst: str, **kwargs: Any) -> None:
        assert dst == "backup.bin"
        if fault == "rename":
            raise OSError(errno.EIO, "injected publication rename failure")
        rename(src, dst, **kwargs)
        journal = backup / "transactions.bin"
        if fault in ("journal_write", "journal_write_same_stat"):
            before = journal.stat()
            with journal.open("r+b") as output:
                output.seek(-1, os.SEEK_END)
                original = output.read(1)
                output.seek(-1, os.SEEK_END)
                output.write(bytes([original[0] ^ 1]))
            if fault == "journal_write_same_stat":
                # Successive writes can share timestamps; require final byte validation.
                def same_times(value: os.stat_result) -> os.stat_result:
                    return (
                        before
                        if (value.st_dev, value.st_ino) == (before.st_dev, before.st_ino)
                        else value
                    )

                monkeypatch.setattr(
                    os, "stat", lambda *args, **kwargs: same_times(original_stat(*args, **kwargs))
                )
                monkeypatch.setattr(os, "fstat", lambda fd: same_times(original_fstat(fd)))
        elif fault == "journal_replace":
            raw = journal.read_bytes()
            rename(journal, backup / "preserved-original.bin")
            journal.write_bytes(raw)
        elif fault == "receipt_write":
            receipt = backup / "backup.bin"
            value = decode(receipt.read_bytes())
            value["sequence"] += 1
            receipt.write_bytes(encode(value))
        elif fault == "directory_replace":
            rename(backup, tmp_path / "preserved-backup")
            backup.mkdir()
        else:
            (backup / "backup.bin.partial").write_bytes(b"incomplete competing publication")

    with opened(source) as store:
        store.append({"key": "trade"})
        original = (source / "transactions.bin").read_bytes()
        monkeypatch.setattr(os, "rename", interrupted)
        with pytest.raises(StoreError):
            store.backup(backup)
        assert backup.is_dir()
        assert (source / "transactions.bin").read_bytes() == original
        if fault in ("partial", "rename"):
            assert (backup / "backup.bin.partial").exists()


@pytest.mark.parametrize(
    "target", ["backup.bin.partial", "backup.bin", "transactions.bin", "backup"]
)
def test_backup_return_requires_publication_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    backup = tmp_path / "backup"
    sync = os.fsync

    def fail(fd: int) -> None:
        path = fdpath(fd)
        if path.name == target and (
            target == "backup.bin.partial" or (backup / "backup.bin").exists()
        ):
            raise OSError(errno.EIO, "injected publication sync failure")
        sync(fd)

    with opened(tmp_path / "state") as store:
        store.append({"key": "trade"})
        monkeypatch.setattr(os, "fsync", fail)
        with pytest.raises(StoreError):
            store.backup(backup)
        assert backup.is_dir() and (backup / "transactions.bin").exists()
        with pytest.raises(StoreError):
            Store.verify(backup, True)


def test_corrupt_backup_candidate_is_never_reported_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup = tmp_path / "backup"
    sync = os.fsync

    def corrupt(fd: int) -> None:
        sync(fd)
        if fdpath(fd) == backup / "transactions.bin":
            with (backup / "transactions.bin").open("r+b") as output:
                output.seek(-1, os.SEEK_END)
                original = output.read(1)
                output.seek(-1, os.SEEK_END)
                output.write(bytes([original[0] ^ 1]))

    with opened(tmp_path / "state") as store:
        store.append({"key": "trade"})
        monkeypatch.setattr(os, "fsync", corrupt)
        with pytest.raises(StoreError, match="checksum"):
            store.backup(backup)
        assert (backup / "backup.bin").exists()
        with pytest.raises(StoreError, match="checksum"):
            Store.verify(backup, True)


def test_backup_verification_checks_requested_directory_after_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup, preserved = tmp_path / "backup", tmp_path / "preserved-backup"
    with opened(tmp_path / "state") as store:
        store.append({"key": "trade"})
        store.backup(backup)
    sync = os.fsync

    def replace(fd: int) -> None:
        sync(fd)
        if fdpath(fd) == backup:
            backup.rename(preserved)
            backup.mkdir()

    monkeypatch.setattr(os, "fsync", replace)
    with pytest.raises(StoreError, match="directory replaced"):
        Store.verify(backup, True)
    assert not list(backup.iterdir())
    assert Store.verify(preserved, True)["backup_verified"] is True


@pytest.mark.parametrize("name", ["transactions.bin", "backup.bin"])
def test_restore_rejects_source_replacement_while_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    backup, destination = tmp_path / "backup", tmp_path / "restore"
    with opened(tmp_path / "state") as store:
        store.append({"key": "trade"})
        store.backup(backup)

    source = backup / name
    original = source.read_bytes()
    preserved = tmp_path / "preserved.bin"
    sync = os.fsync

    def replace(fd: int) -> None:
        sync(fd)
        if fdpath(fd) == destination / "transactions.bin.partial":
            source.rename(preserved)
            source.write_bytes(original)

    monkeypatch.setattr(os, "fsync", replace)
    with pytest.raises(StoreError, match="replaced or changed"):
        restore(backup, destination)
    assert source.read_bytes() == preserved.read_bytes() == original
    assert (destination / "transactions.bin.partial").exists()
    assert not (destination / "backup.bin").exists()


def test_restore_checks_published_copy_identity_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup, destination = tmp_path / "backup", tmp_path / "restore"
    with opened(tmp_path / "state") as store:
        store.append({"key": "trade"})
        store.backup(backup)

    verify = Store.verify

    def replace(directory: Path, require_backup_receipt: bool = False) -> dict[str, Any]:
        result = verify(directory, require_backup_receipt)
        if directory == destination:
            copied = directory / "transactions.bin"
            raw = copied.read_bytes()
            copied.rename(tmp_path / "preserved.bin")
            copied.write_bytes(raw)
        return result

    monkeypatch.setattr(Store, "verify", staticmethod(replace))
    with pytest.raises(StoreError, match="replaced or changed"):
        restore(backup, destination)
    assert verify(backup, True) == verify(destination, True)


@pytest.mark.parametrize("boundary", ["partial", "published"])
def test_process_exit_during_backup_preserves_verification_boundary(
    tmp_path: Path, boundary: str
) -> None:
    source, backup = tmp_path / "state", tmp_path / "backup"
    with opened(source) as store:
        store.append({"key": "order", "state": "unknown", "attempted": True})
    script = """
import os
import sys
from pathlib import Path
from grid.live.store import Store
source, backup, boundary = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
store = Store(source)
store.replay(lambda _: None)
sync = os.fsync
def crash(fd):
    path = Path(os.readlink(f'/proc/self/fd/{fd}'))
    if boundary == 'partial' and path == backup / 'backup.bin.partial':
        os._exit(39)
    sync(fd)
    if boundary == 'published' and path == backup and (backup / 'backup.bin').exists():
        os._exit(40)
os.fsync = crash
store.backup(backup)
raise AssertionError('unexpected backup acknowledgement')
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(source), str(backup), boundary],
        check=False,
        timeout=10,
    )
    assert child.returncode == (39 if boundary == "partial" else 40)
    if boundary == "partial":
        assert (backup / "backup.bin.partial").exists()
        with pytest.raises(StoreError, match="publication"):
            Store.verify(backup, True)
        with Store(backup) as store, pytest.raises(StoreError, match="publication"):
            store.replay(lambda _: None)
    else:
        assert Store.verify(backup, True)["backup_verified"] is True
    with opened(source) as store:
        assert store.sequence == 1
        assert lookup(store, "order")["state"] == "unknown"
