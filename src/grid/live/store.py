"""Single-owner raw binary journal; compatible with GRIDJ001 native records.

The journal is authoritative. Hash buckets are rebuilt, checkpoints are diagnostic,
and no read/restore operation grants exchange authority. Call from one owner thread.
"""

from __future__ import annotations

import fcntl
import hashlib
import math
import os
import stat
import struct
from array import array
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import TracebackType
from typing import Any, cast

import msgpack  # type: ignore[import-untyped]

from grid.exchange import pagination

RECORD_LIMIT = 16 * 1024 * 1024
_ACCOUNT_LIMIT = 128 * 1024 * 1024
# Expanded limits only for independent paper histories. The canonical bytes,
# ordinary messages, SDK replies and journal frame bounds stay unchanged.
_PAPER_HISTORY_LIMIT = 64 * 1024 * 1024
_PAPER_TOTAL_LIMIT = 256 * 1024 * 1024
_HEADER = struct.Struct("<8sQQ32s32s")
_INDEX_BODY = struct.Struct("<32sQQQ32s")
_INDEX = struct.Struct("<32sQQQ32s32s")
_HEAD = struct.Struct("<Q32s")
_U32 = struct.Struct("<I")
_U64 = struct.Struct("<Q")
_TAGGED_U64 = struct.Struct("<BQ")
_I64 = struct.Struct("<q")
_F64 = struct.Struct("<d")
_DECIMAL = struct.Struct("<BII")
_BYTE_TEXT = tuple(map(str, range(256)))
_UINT_PAIR = struct.Struct("<BIBQBQ")
_UINT_PAIR_VALUES = struct.Struct("<xQxQ")
_ZERO = bytes(32)
_MAGIC = b"GRIDJ001"
_BUCKETS = 65536
_FLAGS = os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
_ARTIFACTS = (
    "owner.lock",
    "lookup.bin",
    "lookup_heads.bin",
    "checkpoint.bin",
    "checkpoint.bin.partial",
    "backup.bin",
    "backup.bin.partial",
    "transactions.bin.partial",
)


def _head_digest(bucket: int, offset: int) -> bytes:
    return hashlib.sha256(b"GRID-HEAD-1" + struct.pack("<QQ", bucket, offset)).digest()


class StoreError(ValueError):
    """Corrupt, ambiguous or unavailable storage; never permission to send."""


class SignedInt(int):
    """Retain native tag 3, including positive signed integers, on re-encoding."""


MINUTE_RECORD = struct.Struct("<qffff")


class MinuteBlock(bytes):
    """Headerless crypto_1m candles. Only the Python MR input uses tag 10."""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise StoreError(reason)


def _digits(number: int) -> str:
    # Do not change the interpreter's global integer-string conversion limit.
    if number.bit_length() < 2000:
        return str(number)
    chunks = []
    while number:
        number, tail = divmod(number, 1_000_000_000)
        chunks.append(tail)
    return str(chunks[-1]) + "".join(f"{part:09d}" for part in reversed(chunks[:-1]))


def _coefficient(digits: str) -> int:
    if len(digits) <= 600:
        return int(digits)
    result = 0
    for at in range(0, len(digits), 9):
        chunk = digits[at : at + 9]
        result = result * 10 ** len(chunk) + int(chunk)
    return result


def _decimal(value: str) -> bytes | None:
    if not value or len(value) > 4096:
        return None
    if type(value) is str and value[0] not in "-0123456789":
        return None
    negative = value.startswith("-")
    digits = value[1:] if negative else value
    if not digits:
        return None
    dot = digits.find(".")
    scale = len(digits) - dot - 1 if dot >= 0 else 0
    if dot == 0 or (dot >= 0 and not scale):
        return None
    if dot >= 0:
        digits = digits[:dot] + digits[dot + 1 :]
    if not digits or not digits.isascii() or not digits.isdecimal():
        return None
    if (
        (len(digits) > scale + 1 and digits[0] == "0")
        or (scale and digits[-1] == "0")
        or (negative and not digits.strip("0"))
    ):
        return None
    number = _coefficient(digits)
    coefficient = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return struct.pack("<BBII", 9, negative, scale, len(coefficient)) + coefficient


def _text_bytes(value: str, tagged: bool) -> bytes:
    if tagged:
        decimal = _decimal(value)
        if decimal is not None:
            return decimal
    raw = value.encode("utf-8")
    _require(len(raw) <= RECORD_LIMIT, "binary string bound")
    return (b"\x06" if tagged else b"") + _U32.pack(len(raw)) + raw


# Keep a 200-market book's client IDs hot alongside the other wire literals.
_short_text = lru_cache(maxsize=8192)(_text_bytes)


def _text(value: str, tagged: bool) -> bytes:
    # Only immutable builtin strings enter this bounded wire-byte cache.
    # At most 128 Unicode characters (512 UTF-8 bytes) per entry; no mutable
    # financial state, validation result, record or ownership is cached.
    if type(value) is str and len(value) <= 128:
        return _short_text(value, tagged)
    return _text_bytes(value, tagged)


@lru_cache(maxsize=128)
def _fields(keys: tuple[str, ...]) -> tuple[tuple[str, bytes], ...]:
    """Cache only the sorted names and wire keys of recurring small dictionaries."""
    return tuple((k, _short_text(k, False)) for k in sorted(keys))


def encode(value: Any) -> bytes:
    """Encode JSON-shaped values; monetary quantities must remain exact strings.

    Ordinary nonnegative ints use tag 4, matching native parsed JSON. SignedInt
    explicitly selects tag 3. Floating values are permitted only as statistics.
    """
    return _encode(value, 0)


def _check_history(
    row: Any, size: int | None = None, *, saved: bool = False, cached: bool = False
) -> None:
    """Only bounded paper orders and executions can exceed an ordinary record."""
    if size is not None and size <= RECORD_LIMIT:
        return
    reason = "binary account record bound"
    _require(type(row) is dict and (size is None or size <= _PAPER_HISTORY_LIMIT), reason)
    if saved:
        fields = {"account", "books", "revision", "connected", "total"}
        if "archived" in row:
            fields.add("archived")
        history = {"orders", "trades"}
    else:
        fields = {"account", "venue", "balances", "revision", "complete"}
        history = {"open", "closed", "trades"}
        if "since" in row:
            fields.add("since")
        if "paper_archive" in row:
            fields.add("paper_archive")
    _require(row.keys() == (fields if cached else fields | history), reason)
    _encode({k: row[k] for k in fields}, 2, RECORD_LIMIT)
    if cached:
        # The owner supplied the two already checked immutable parts.
        return
    if saved:
        _require(type(row["orders"]) is dict, reason)
        orders = row["orders"].values()
    else:
        _require(type(row["open"]) is list and type(row["closed"]) is list, reason)
        _require(len(row["open"]) + len(row["closed"]) <= pagination.MAX_ORDERS, reason)
        orders = row["open"] + row["closed"]
    _require(_paper_rows(orders, row["trades"]), reason)


def _paper_rows(orders: Any, trades: Any) -> bool:
    return (
        len(orders) <= pagination.MAX_ORDERS
        and type(trades) is list
        and len(trades) <= pagination.MAX_TRADES
        and all(
            type(o) is dict and "id" in o and "clientOrderId" in o and "status" in o for o in orders
        )
        and all(type(t) is dict and "id" in t and "order" in t and "fees" in t for t in trades)
    )


def _account_bytes(snapshot: dict[str, Any]) -> bytes:
    raw = _encode(snapshot, 2, _PAPER_HISTORY_LIMIT)
    _check_history(snapshot, len(raw))
    return raw


def account_digest(snapshot: dict[str, Any]) -> str:
    return hashlib.sha256(_account_bytes(snapshot)).hexdigest()


def _check_aggregate(value: Any, *, sync: bool, size: int) -> None:
    # Only individual account payloads may contribute to an oversized envelope.
    # Keep metadata bounded even when malformed input uses an unexpected type.
    if sync:
        _require(
            isinstance(value, dict)
            and value.get("type") == "account_sync"
            and isinstance(value.get("snapshots"), list)
            and all(isinstance(v, dict) for v in value["snapshots"]),
            "expected account sync",
        )
        field = "snapshots"
    else:
        _require(
            isinstance(value, dict)
            and isinstance(value.get("venues"), dict)
            and all(isinstance(v, dict) for v in value["venues"].values()),
            "invalid venue snapshot",
        )
        field = "venues"
    _encode({k: v for k, v in value.items() if k != field}, 0, RECORD_LIMIT)
    if size > _ACCOUNT_LIMIT:
        for row in value[field] if sync else value[field].values():
            _check_history(row, saved=not sync)


def encode_account_sync(request: dict[str, Any]) -> bytes:
    """Permit a multi-venue read without increasing the journal record limit."""
    _require(request.get("type") == "account_sync", "expected account sync")
    expected = request.get("delivery_hashes")
    if "delivery_hashes" in request:
        _require(
            type(expected) is dict and type(request.get("snapshots")) is list,
            "invalid delivery seals",
        )
        request = dict(request)
        del request["delivery_hashes"]
    data = _encode(request, 0, _PAPER_TOTAL_LIMIT, expected=expected)
    if len(data) > RECORD_LIMIT:
        _check_aggregate(request, sync=True, size=len(data))
    return data


def pack_delivery(snapshot: dict[str, Any]) -> bytes:
    """Only plain CCXT data. This transient encoding never enters a journal."""
    # A read can contain many bounded REST pages. Stop at a row boundary
    # instead of first allocating a second copy of the entire history.
    packer = msgpack.Packer(use_bin_type=True, strict_types=True)
    out = bytearray(packer.pack_map_header(len(snapshot)))
    for key, value in snapshot.items():
        out.extend(packer.pack(key))
        if type(value) is list:
            out.extend(packer.pack_array_header(len(value)))
            for row in value:
                out.extend(packer.pack(row))
                _require(len(out) <= RECORD_LIMIT, "binary account record bound")
        else:
            out.extend(packer.pack(value))
            _require(len(out) <= RECORD_LIMIT, "binary account record bound")
    return bytes(out)


def unpack_delivery(packed: bytes) -> dict[str, Any]:
    """Decode only a bounded in-memory copy made by pack_delivery."""
    _require(type(packed) is bytes and len(packed) <= RECORD_LIMIT, "binary account record bound")
    snapshot = msgpack.unpackb(packed, raw=False)
    if type(snapshot) is not dict:
        raise ValueError("expected private account data")
    return snapshot


def private_seal(snapshot: dict[str, Any]) -> str:
    """Bind even unused SDK metadata while other venues are still yielding."""
    try:
        return "sdk:" + hashlib.sha256(pack_delivery(snapshot)).hexdigest()
    except (ValueError, TypeError, ArithmeticError, BufferError, RecursionError):
        # Preserve compact GRID decimals, signed integers and tuple support.
        return identity(snapshot)


@dataclass(frozen=True, slots=True)
class DetachedAccounts:
    """Private in-process copies only. The writer verifies the original GRID bytes."""

    header: bytes
    deliveries: tuple[tuple[bytes, str], ...]

    def unpack(self) -> tuple[dict[str, Any], list[str]]:
        request = decode(self.header)
        hashes = []
        size = len(self.header)
        for packed, seal in self.deliveries:
            # Each packed value came from the owner, never from a socket or disk.
            # Reapply canonical depth, size, key and scalar checks before admission.
            try:
                private = seal.startswith("sdk:")
                digest = hashlib.sha256(packed).hexdigest()
                if seal != ("sdk:" if private else "") + digest:
                    continue
                if private:
                    snapshot = unpack_delivery(packed)
                    if snapshot.get("ccxt_fixture") is not True:
                        continue
                    wire = _encode(snapshot, 2)
                    digest = hashlib.sha256(wire).hexdigest()
                else:
                    wire = packed
                    snapshot = _decode(wire, _PAPER_HISTORY_LIMIT, None)
                    _check_history(snapshot, len(wire))
            except (ValueError, TypeError, ArithmeticError, RecursionError):
                continue
            size += len(wire)
            _require(size <= _ACCOUNT_LIMIT, "binary record bound")
            request["snapshots"].append(snapshot)
            hashes.append(digest)
        return request, hashes


def detach_account_sync(request: dict[str, Any]) -> bytes | DetachedAccounts:
    """Detach SDK deliveries before yielding, keeping verification on the single writer."""
    expected = request.get("delivery_hashes")
    snapshots = request.get("snapshots")
    if (
        type(expected) is not dict
        or type(snapshots) is not list
        or not any(type(h) is str and h.startswith("sdk:") for h in expected.values())
    ):
        return encode_account_sync(request)
    meta = dict(request, snapshots=[])
    del meta["delivery_hashes"]
    header = encode(meta)
    deliveries = []
    size = len(header)
    for snapshot in snapshots:
        if type(snapshot) is not dict or type(snapshot.get("venue")) is not str:
            continue
        seal = expected.get(snapshot["venue"])
        if type(seal) is not str:
            continue
        try:
            packed = (
                pack_delivery(snapshot) if seal.startswith("sdk:") else _account_bytes(snapshot)
            )
        except (ValueError, TypeError, ArithmeticError, BufferError, RecursionError):
            continue
        size += len(packed)
        _require(size <= _ACCOUNT_LIMIT, "binary record bound")
        deliveries.append((packed, seal))
    return DetachedAccounts(header, tuple(deliveries))


def _encode(
    value: Any,
    initial_depth: int,
    limit: int | None = None,
    *,
    expected: dict[str, str] | None = None,
    monitor_commands: tuple[dict[str, Any], Callable[[str, Any], bytes | None]] | None = None,
) -> bytes:
    if limit is None:
        limit = RECORD_LIMIT
    out = bytearray()

    def visit(item: Any, depth: int) -> None:
        if depth > 32:
            raise StoreError("binary depth bound")
        if item is None:
            out.append(0)
        elif type(item) is bool:
            out.append(2 if item else 1)
        elif isinstance(item, int):
            signed = isinstance(item, SignedInt) or item < 0
            _require(
                -(1 << 63) <= item < (1 << 63) if signed else 0 <= item < (1 << 64),
                "binary integer range",
            )
            out.extend(struct.pack("<Bq" if signed else "<BQ", 3 if signed else 4, item))
        elif type(item) is float:
            _require(math.isfinite(item), "nonfinite binary statistic")
            out.extend(struct.pack("<Bd", 5, item))
        elif type(item) is MinuteBlock:
            count, remainder = divmod(len(item), MINUTE_RECORD.size)
            _require(count <= 1000 and not remainder, "invalid minute block")
            out.extend(struct.pack("<BI", 10, count))
            out.extend(item)
        elif isinstance(item, str):
            out.extend(_text(item, True))
        elif isinstance(item, (list, tuple)):
            _require(len(item) <= RECORD_LIMIT, "binary collection bound")
            if (
                (type(item) is list or type(item) is tuple)
                and len(item) == 2
                and depth < 32
                and type(item[0]) is int
                and type(item[1]) is int
                and 0 <= item[0] < (1 << 64)
                and 0 <= item[1] < (1 << 64)
            ):
                # The existing array-of-two-uint64 wire representation.
                out.extend(_UINT_PAIR.pack(7, 2, 4, item[0], 4, item[1]))
            else:
                out.extend(struct.pack("<BI", 7, len(item)))
                if depth == 1 and expected is not None and item is value["snapshots"]:
                    # One detached encoding per venue. A changed or invalid delivery
                    # excludes just that venue. The writer hashes the accepted
                    # bytes independently on decode for its durable receipts.
                    count_at = len(out) - 4
                    kept = 0
                    for member in item:
                        try:
                            if type(member) is not dict:
                                continue
                            seal = expected.get(member["venue"])
                            if type(seal) is not str:
                                continue
                            wire = _account_bytes(member)
                            if hashlib.sha256(wire).hexdigest() != seal:
                                continue
                        except (KeyError, ValueError, TypeError, ArithmeticError):
                            continue
                        if len(out) + len(wire) > limit:
                            raise StoreError("binary record bound")
                        out.extend(wire)
                        kept += 1
                    _U32.pack_into(out, count_at, kept)
                elif limit > RECORD_LIMIT and depth == 1:
                    for member in item:
                        before = len(out)
                        visit(member, depth + 1)
                        _check_history(member, len(out) - before)
                else:
                    for member in item:
                        # Sparse journal deltas contain many unchanged rows.
                        if depth < 32 and member is None:
                            out.append(0)
                        elif depth < 32 and type(member) is str and len(member) <= 128:
                            out.extend(_short_text(member, True))
                        else:
                            visit(member, depth + 1)
                            continue
                        if len(out) > limit:
                            raise StoreError("binary record bound")
        elif isinstance(item, dict):
            cache_keys = type(item) is dict
            for key in item:
                if type(key) is not str or len(key) > 64 or not key.isascii():
                    if not isinstance(key, str):
                        raise StoreError("binary object keys must be strings")
                    cache_keys = False
            _require(len(item) <= RECORD_LIMIT, "binary collection bound")
            out.extend(struct.pack("<BI", 8, len(item)))
            # Use the original lazy ordering for unusual keys and mapping subclasses.
            fields = (
                _fields(tuple(item))
                if cache_keys and 2 <= len(item) <= 32
                else ((k, _text(k, False)) for k in sorted(item))
            )
            if depth == 2 and monitor_commands is not None and item is monitor_commands[0]:
                # Reused rows already passed the canonical codec at depth 3.
                row_bytes = monitor_commands[1]
                for key, raw in fields:
                    out.extend(raw)
                    member = item[key]
                    if (encoded_row := row_bytes(key, member)) is None:
                        visit(member, depth + 1)
                    else:
                        out.extend(encoded_row)
                        _require(len(out) <= limit, "binary record bound")
                _require(len(out) <= limit, "binary record bound")
                return
            direct = type(item) is dict and depth < 32
            for key, raw in fields:
                out.extend(raw)
                member = item[key]
                if not direct:
                    visit(member, depth + 1)
                    continue
                if type(member) is str:
                    out.extend(
                        _short_text(member, True)
                        if len(member) <= 128
                        else _text_bytes(member, True)
                    )
                elif member is None:
                    out.append(0)
                elif type(member) is bool:
                    out.append(2 if member else 1)
                elif type(member) is int and 0 <= member < (1 << 64):
                    out.extend(_TAGGED_U64.pack(4, member))
                else:
                    visit(member, depth + 1)
                    continue
                if len(out) > limit:
                    raise StoreError("binary record bound")
        else:
            raise StoreError("unsupported binary value")
        if len(out) > limit:
            raise StoreError("binary record bound")

    try:
        visit(value, initial_depth)
    except (UnicodeError, OverflowError, struct.error) as error:
        raise StoreError("invalid binary value") from error
    finally:
        # Clear the recursive closure's self-reference on success and failure.
        visit = cast(Any, None)
    return bytes(out)


def decode(data: bytes, *, hash_items: tuple[str, list[str]] | None = None) -> Any:
    """Optionally hash each encoded item of a named top-level array during decoding."""
    return _decode(data, RECORD_LIMIT, hash_items)


def decode_account_sync(data: bytes, *, hash_items: tuple[str, list[str]]) -> dict[str, Any]:
    _require(hash_items[0] == "snapshots", "invalid account capture")
    result = _decode(data, _PAPER_TOTAL_LIMIT, hash_items)
    _require(
        isinstance(result, dict) and result.get("type") == "account_sync", "expected account sync"
    )
    if len(data) > RECORD_LIMIT:
        _check_aggregate(result, sync=True, size=len(data))
    return cast(dict[str, Any], result)


def _decode(data: bytes, limit: int, hash_items: tuple[str, list[str]] | None) -> Any:
    size = len(data)
    _require(size <= limit, "binary record bound")
    at = 0
    unsigned = _U64.unpack_from
    signed = _I64.unpack_from
    floating = _F64.unpack_from
    count_from = _U32.unpack_from
    decimal_from = _DECIMAL.unpack_from
    pair_from = _UINT_PAIR_VALUES.unpack_from if type(data) is bytes else None

    def string() -> str:
        nonlocal at
        if size - at < 4:
            raise StoreError("incomplete binary value")
        count = count_from(data, at)[0]
        at += 4
        end = at + count
        if end > size or count > RECORD_LIMIT:
            raise StoreError("incomplete binary value")
        result = data[at:end].decode("utf-8")
        at = end
        return result

    def visit(depth: int, capture: bool = False) -> Any:
        nonlocal at
        if depth > 32:
            raise StoreError("binary depth bound")
        if at >= size:
            raise StoreError("incomplete binary value")
        tag = data[at]
        at += 1
        # Read fixed-width scalars directly from the checked input buffer.
        # The wire format and rejection bounds are unchanged; no scalar slice
        # or intermediate bytes-to-int helper is needed for every history bar.
        if 3 <= tag <= 5:
            if size - at < 8:
                raise StoreError("incomplete binary value")
            if tag == 4:
                value = unsigned(data, at)[0]
            elif tag == 3:
                value = SignedInt(signed(data, at)[0])
            else:
                value = floating(data, at)[0]
                _require(math.isfinite(value), "nonfinite binary statistic")
            at += 8
            return value
        if tag == 0:
            return None
        if tag in (1, 2):
            return tag == 2
        if tag == 6:
            return string()
        if tag == 10:
            _require(size - at >= 4, "truncated minute block")
            count = count_from(data, at)[0]
            at += 4
            end = at + count * MINUTE_RECORD.size
            _require(count <= 1000 and end <= size, "invalid minute block")
            block = MinuteBlock(data[at:end])
            at = end
            return block
        if tag in (7, 8):
            if size - at < 4:
                raise StoreError("incomplete binary value")
            count = count_from(data, at)[0]
            at += 4
            if count > size - at or count > RECORD_LIMIT:
                raise StoreError("binary collection bound")
            if tag == 7:
                if capture and hash_items is not None:
                    items = []
                    view = memoryview(data)
                    for _ in range(count):
                        start = at
                        items.append(visit(depth + 1))
                        _check_history(items[-1], at - start)
                        hash_items[1].append(hashlib.sha256(view[start:at]).hexdigest())
                    return items
                if (
                    count == 2
                    and pair_from is not None
                    and depth < 32
                    and size - at >= 18
                    and data[at] == 4
                    and data[at + 9] == 4
                ):
                    first, second = pair_from(data, at)
                    at += 18
                    return [first, second]
                return [visit(depth + 1) for _ in range(count)]
            result: dict[str, Any] = {}
            previous: str | None = None
            for _ in range(count):
                key = string()
                if previous is not None and previous >= key:
                    raise StoreError("noncanonical binary keys")
                previous = key
                if capture and hash_items is None:
                    start = at
                    result[key] = visit(depth + 1)
                    _check_history(result[key], at - start, saved=True)
                elif depth == 0 and (
                    (size > RECORD_LIMIT and hash_items is None and key == "venues")
                    or (hash_items is not None and key == hash_items[0])
                ):
                    result[key] = visit(depth + 1, True)
                else:
                    result[key] = visit(depth + 1)
            return result
        if tag == 9:
            if size - at < _DECIMAL.size:
                raise StoreError("incomplete binary value")
            negative, scale, count = decimal_from(data, at)
            at += _DECIMAL.size
            if negative > 1 or scale > 4096 or count > 2048:
                raise StoreError("invalid binary decimal")
            end = at + count
            if end > size:
                raise StoreError("incomplete binary value")
            if count and not data[at]:
                raise StoreError("noncanonical binary coefficient")
            # Most account rows contain several plain zero or small whole
            # quantities. Avoid a slice, int conversion and formatting per field.
            if not negative and not scale and count <= 1:
                at = end
                return _BYTE_TEXT[data[end - 1]] if count else "0"
            coefficient = data[at:end]
            at = end
            result_string = _digits(int.from_bytes(coefficient, "big"))
            if scale:
                result_string = result_string.zfill(scale + 1)
                result_string = result_string[:-scale] + "." + result_string[-scale:]
            return ("-" if negative else "") + result_string
        raise StoreError("unknown binary value version/tag")

    try:
        value = visit(0)
    except (UnicodeError, OverflowError, struct.error) as error:
        raise StoreError("invalid binary value") from error
    finally:
        # Clear the recursive closure's self-reference on success and failure.
        visit = cast(Any, None)
    _require(at == size, "binary trailing bytes")
    return value


def identity(value: Any) -> str:
    return hashlib.sha256(encode(value)).hexdigest()


def _close(fd: int) -> None:
    if fd >= 0:
        with suppress(OSError):
            os.close(fd)


@dataclass(frozen=True, slots=True)
class PaperWorkspace:
    path: Path
    fd: int
    device: int
    inode: int

    def check(self) -> None:
        try:
            current = self.path.lstat()
        except OSError as error:
            raise StoreError("supervised workspace unavailable") from error
        _require(
            stat.S_ISDIR(current.st_mode)
            and current.st_dev == self.device
            and current.st_ino == self.inode,
            "supervised workspace changed",
        )


def _directory(
    path: Path,
    *,
    create: bool = False,
    exclusive: bool = False,
    workspace: PaperWorkspace | None = None,
) -> int:
    _require(
        path.is_absolute() and ".." not in path.parts,
        "absolute non-traversing runtime directory required",
    )
    _require(not create or path != Path("/"), "root runtime directory refused")
    if workspace is None:
        parts = path.parts[1:]
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    else:
        workspace.check()
        parts = path.relative_to(workspace.path).parts
        _require(bool(parts) or not exclusive, "exclusive backup destination required")
        fd = os.dup(workspace.fd)
    try:
        for index, name in enumerate(parts):
            if create:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    _require(
                        not exclusive or index < len(parts) - 1,
                        "exclusive backup destination required",
                    )
                else:
                    os.fsync(fd)  # Persist the new child's entry in its parent.
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | _FLAGS, dir_fd=fd)
            _close(fd)
            fd = child
        return fd
    except BaseException:
        _close(fd)
        raise


def _writable(path: Path) -> None:
    resolved = path.resolve()
    for root in ("/opt/datasets", "/opt/module1_n", "/opt/module_1_multi"):
        _require(not resolved.is_relative_to(root), "runtime cannot write an immutable input tree")


def _same_directory(path: Path, expected: int) -> None:
    current = _directory(path)
    try:
        before, after = os.fstat(expected), os.fstat(current)
        _require(
            (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino),
            "runtime directory replaced or changed",
        )
    finally:
        _close(current)


def _regular(fd: int) -> os.stat_result:
    result = os.fstat(fd)
    _require(
        stat.S_ISREG(result.st_mode) and result.st_nlink == 1,
        "regular single-link runtime file required",
    )
    return result


def _exists(directory: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _unchanged(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        bool(before.st_dev == after.st_dev)
        and bool(before.st_ino == after.st_ino)
        and bool(before.st_size == after.st_size)
        and bool(before.st_mtime_ns == after.st_mtime_ns)
        and bool(before.st_ctime_ns == after.st_ctime_ns)
        and bool(before.st_nlink == after.st_nlink)
    )


def _same_file(directory: int, name: str, expected: os.stat_result) -> None:
    current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    _require(
        stat.S_ISREG(current.st_mode) and _unchanged(expected, current),
        "runtime file replaced or changed",
    )


def _read(fd: int, length: int, offset: int) -> bytes:
    out = bytearray()
    while len(out) < length:
        try:
            chunk = os.pread(fd, length - len(out), offset + len(out))
        except InterruptedError:
            continue
        _require(bool(chunk), "incomplete journal/checkpoint read")
        if not out and len(chunk) == length:
            return chunk
        out.extend(chunk)
    return bytes(out)


def _write(fd: int, data: bytes, offset: int | None = None) -> None:
    view = memoryview(data)
    while view:
        try:
            count = os.write(fd, view) if offset is None else os.pwrite(fd, view, offset)
        except InterruptedError:
            continue
        _require(0 < count <= len(view), "binary storage write failed")
        view = view[count:]
        if offset is not None:
            offset += count


def _atomic(directory: int, name: str, data: bytes) -> None:
    fd = os.open(
        name + ".partial", os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=directory
    )
    try:
        _write(fd, data)
        os.fsync(fd)
    finally:
        _close(fd)
    os.rename(name + ".partial", name, src_dir_fd=directory, dst_dir_fd=directory)
    os.fsync(directory)


def _receipt(sequence: int, chain: bytes, length: int) -> dict[str, Any]:
    return {
        "version": SignedInt(1),
        "sequence": sequence,
        "chain": chain.hex(),
        "bytes": length,
        "activated": False,
    }


def _read_receipt(
    directory: int, required: bool
) -> tuple[dict[str, Any] | None, int, os.stat_result | None]:
    try:
        fd = os.open("backup.bin", os.O_RDONLY | _FLAGS, dir_fd=directory)
    except FileNotFoundError:
        _require(not required, "missing backup publication receipt")
        return None, -1, None
    try:
        before = _regular(fd)
        _require(0 < before.st_size <= 4096, "invalid backup receipt size")
        value = decode(_read(fd, before.st_size, 0))
        _require(_unchanged(before, _regular(fd)), "backup receipt changed during verification")
        _require(
            isinstance(value, dict)
            and set(value) == {"version", "sequence", "chain", "bytes", "activated"}
            and isinstance(value["version"], int)
            and not isinstance(value["version"], bool)
            and value["version"] == 1
            and type(value["sequence"]) is int
            and type(value["bytes"]) is int
            and isinstance(value["chain"], str)
            and len(value["chain"]) == 64
            and all(char in "0123456789abcdef" for char in value["chain"])
            and value["activated"] is False,
            "invalid backup publication receipt",
        )
        return value, fd, before
    except BaseException:
        _close(fd)
        raise


def _frame(
    fd: int, offset: int, sequence: int, previous: bytes, length: int
) -> tuple[Any, int, bytes]:
    _require(length - offset >= _HEADER.size, "incomplete journal header")
    header = _read(fd, _HEADER.size, offset)
    magic, count, seq, prior, checksum = _HEADER.unpack(header)
    _require(
        magic == _MAGIC and seq == sequence and prior == previous,
        "journal version, sequence or chain mismatch",
    )
    end = offset + _HEADER.size + count
    _require(count <= RECORD_LIMIT and end <= length, "incomplete or excessive journal frame")
    payload = _read(fd, count, offset + _HEADER.size)
    _require(hashlib.sha256(payload).digest() == checksum, "journal checksum mismatch")
    chain = hashlib.sha256(header)
    chain.update(payload)
    return decode(payload), end, chain.digest()


@dataclass(frozen=True, slots=True)
class _Backup:
    destination: Path
    directory_id: tuple[int, int]
    journal: os.stat_result
    receipt: os.stat_result
    expected: dict[str, Any]

    def check(self) -> None:
        directory = -1
        try:
            directory = _directory(self.destination)
            held = os.fstat(directory)
            _require((held.st_dev, held.st_ino) == self.directory_id, "backup directory changed")
            _same_file(directory, "transactions.bin", self.journal)
            _same_file(directory, "backup.bin", self.receipt)
            _require(not _exists(directory, "backup.bin.partial"), "incomplete backup publication")
            _same_directory(self.destination, directory)
        except OSError as error:
            raise StoreError("backup publication changed") from error
        finally:
            _close(directory)

    def verify(self) -> dict[str, Any]:
        verified = Store.verify(self.destination, True)
        _require(
            verified == self.expected | {"backup_verified": True}, "backup verification mismatch"
        )
        self.check()
        return verified


@dataclass(frozen=True, slots=True)
class _BackupPrefix:
    source: Path
    source_id: tuple[int, int]
    destination: Path
    expected: dict[str, Any]
    workspace: PaperWorkspace | None

    def copy_and_verify(self) -> tuple[_Backup, dict[str, Any]]:
        backup = self.copy()
        return backup, backup.verify()

    def copy(self) -> _Backup:
        """Publish exactly the captured prefix while the owner may append."""
        parent = source = directory = fd = -1
        try:
            parent = _directory(self.source)
            source = os.open("transactions.bin", os.O_RDONLY | _FLAGS, dir_fd=parent)
            original = _regular(source)
            length = int(self.expected["bytes"])
            _require(
                (original.st_dev, original.st_ino) == self.source_id and original.st_size >= length,
                "backup source replaced or shortened",
            )
            _writable(self.destination)
            directory = _directory(
                self.destination, create=True, exclusive=True, workspace=self.workspace
            )
            os.fsync(source)
            fd = os.open(
                "transactions.bin",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS,
                0o600,
                dir_fd=directory,
            )
            for offset in range(0, length, 65536):
                _write(fd, _read(source, min(65536, length - offset), offset))
            os.fsync(fd)
            os.fsync(directory)
            before = _regular(fd)
            _atomic(directory, "backup.bin", encode(self.expected))
            held = os.fstat(directory)
            published = os.stat("backup.bin", dir_fd=directory, follow_symlinks=False)
            _require(_unchanged(before, _regular(fd)), "backup journal changed during publication")
            _same_file(directory, "transactions.bin", before)
            _require(not _exists(directory, "backup.bin.partial"), "incomplete backup publication")
            _same_directory(self.destination, directory)
            return _Backup(
                self.destination, (held.st_dev, held.st_ino), before, published, self.expected
            )
        except OSError as error:
            raise StoreError("backup publication failed") from error
        finally:
            _close(fd)
            _close(directory)
            _close(source)
            _close(parent)


class Store:
    """Synchronous, sole-writer storage. Failures retain artifacts for inspection."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._pid = os.getpid()
        self._directory = self._lock = self._journal = self._index = self._heads = -1
        self._sequence = self._end = self._index_end = 0
        self.backup_sequence: int | None = None
        self._previous = _ZERO
        # The disposable index is rebuilt on every open. A valid slot from
        # another journal or an earlier open must never pass as a fill proof.
        self._index_key_bytes = os.urandom(32)
        self._expected_heads = array("Q", [0]) * _BUCKETS
        self._journal_stat: os.stat_result | None = None
        self._lock_stat: os.stat_result | None = None
        self._healthy, self._replayed, self._closed = True, False, False
        try:
            _writable(self.directory)
            self._directory = _directory(self.directory, create=True)
            if not _exists(self._directory, "transactions.bin"):
                _require(
                    not any(_exists(self._directory, name) for name in _ARTIFACTS),
                    "missing journal in existing runtime directory",
                )
            self._lock = self._open("owner.lock", os.O_RDWR | os.O_CREAT)
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_stat = _regular(self._lock)
            self._journal = self._open("transactions.bin", os.O_RDWR | os.O_CREAT | os.O_APPEND)
            self._index = self._open("lookup.bin", os.O_RDWR | os.O_CREAT)
            self._heads = self._open("lookup_heads.bin", os.O_RDWR | os.O_CREAT)
            # Both aliases are checked before either derived file is truncated.
            os.ftruncate(self._index, 0)
            os.ftruncate(self._heads, 0)
            # Valid checksums for empty buckets distinguish absence from zeroed data.
            _write(
                self._heads,
                b"".join(_HEAD.pack(0, _head_digest(bucket, 0)) for bucket in range(_BUCKETS)),
            )
            os.fsync(self._directory)
        except BaseException as error:
            self.close()
            if isinstance(error, OSError):
                raise StoreError("cannot acquire/open binary store") from error
            raise

    def _open(self, name: str, flags: int) -> int:
        fd = os.open(name, flags | _FLAGS, 0o600, dir_fd=self._directory)
        try:
            _regular(fd)
            return fd
        except BaseException:
            _close(fd)
            raise

    @property
    def sequence(self) -> int:
        return self._sequence

    @property
    def healthy(self) -> bool:
        return self._healthy and not self._closed and self._pid == os.getpid()

    def _ready(self) -> None:
        _require(self.healthy and self._replayed, "storage requires healthy replay")

    def guard(self) -> None:
        """Recheck current file ownership before using in-memory financial state."""
        self._ready()
        self._guard_journal()

    def _guard_journal(self) -> None:
        """Detect out-of-owner writes/rotation before trusting a derived lookup."""
        try:
            _require(
                self._pid == os.getpid(), "binary owner cannot be inherited by another process"
            )
            _same_directory(self.directory, self._directory)
            expected = self._journal_stat
            _require(expected is not None, "journal has no verified baseline")
            assert expected is not None
            _require(
                expected.st_size == self._end and _unchanged(expected, _regular(self._journal)),
                "journal changed outside owner",
            )
            _same_file(self._directory, "transactions.bin", expected)
            assert self._lock_stat is not None
            _same_file(self._directory, "owner.lock", self._lock_stat)
        except BaseException:
            self._healthy = False
            raise

    def _index_digest(self, offset: int, data: bytes) -> bytes:
        return hashlib.blake2s(_U64.pack(offset) + data, key=self._index_key_bytes).digest()

    def _index_record(self, record: Any, offset: int, sequence: int) -> None:
        if not isinstance(record, dict):
            return
        if "key" in record:
            self._index_key(record["key"], record.get("input"), offset, sequence)
        for key, receipt in record.get("fill_receipts", {}).items():
            self._index_key(key, receipt, offset, sequence)

    def _index_key(self, name: str, receipt: Any, offset: int, sequence: int) -> None:
        _require(isinstance(name, str), "journal lookup key must be a string")
        key = hashlib.sha256(encode(name)).digest()
        # Derived exclusively from a synced append or a verified replay frame.
        # Bind the complete immutable trade to its key, journal position and
        # index slot. Do not cache amounts, balances or mutable order status.
        proof = _ZERO
        if isinstance(receipt, dict) and receipt.get("type") == "fill" and "trade" in receipt:
            proof = hashlib.sha256(encode(receipt["trade"])).digest()
        bucket = int.from_bytes(key[:2], "little")
        previous = self._head(bucket)
        end = _regular(self._index).st_size
        _require(end == self._index_end, "invalid derived index size")
        body = _INDEX_BODY.pack(key, offset, sequence, previous, proof)
        _write(self._index, body + self._index_digest(end, body))
        _write(self._heads, _HEAD.pack(end + 1, _head_digest(bucket, end + 1)), bucket * _HEAD.size)
        self._expected_heads[bucket] = end + 1
        self._index_end += _INDEX.size

    def _head(self, bucket: int) -> int:
        _require(
            _regular(self._heads).st_size == _BUCKETS * _HEAD.size, "invalid derived heads size"
        )
        offset, checksum = _HEAD.unpack(_read(self._heads, _HEAD.size, bucket * _HEAD.size))
        _require(checksum == _head_digest(bucket, offset), "derived head checksum mismatch")
        _require(offset == self._expected_heads[bucket], "stale derived head")
        return int(offset)

    def replay(self, callback: Callable[[Any], None]) -> None:
        _require(self.healthy and not self._replayed, "healthy unreplayed store required")
        receipt_fd = -1
        try:
            _require(
                not _exists(self._directory, "backup.bin.partial"),
                "incomplete backup publication cannot be restored",
            )
            before = _regular(self._journal)
            published, receipt_fd, receipt_stat = _read_receipt(self._directory, False)
            anchor = published["bytes"] if published else 0
            valid_anchor = published is None or (anchor == 0 and published == _receipt(0, _ZERO, 0))
            _require(anchor <= before.st_size, "journal is shorter than published backup")
            while self._end < before.st_size:
                record, end, chain = _frame(
                    self._journal, self._end, self._sequence + 1, self._previous, before.st_size
                )
                callback(record)
                self._index_record(record, self._end, self._sequence + 1)
                self._sequence += 1
                self._end, self._previous = end, chain
                if published and end == anchor:
                    valid_anchor = published == _receipt(self._sequence, chain, end)
            _require(
                valid_anchor and _unchanged(before, _regular(self._journal)),
                "journal changed or backup anchor mismatch",
            )
            _same_file(self._directory, "transactions.bin", before)
            if receipt_stat is not None:
                _require(_unchanged(receipt_stat, _regular(receipt_fd)), "backup receipt changed")
                _same_file(self._directory, "backup.bin", receipt_stat)
            self._journal_stat = before
            self._guard_journal()
            self.backup_sequence = published["sequence"] if published else None
            self._replayed = True
        except BaseException as error:
            self._healthy = False
            if isinstance(error, OSError):
                raise StoreError("binary replay failed") from error
            raise
        finally:
            _close(receipt_fd)

    def append(self, record: Any) -> None:
        self._ready()
        if isinstance(record, dict) and "key" in record:
            _require(isinstance(record["key"], str), "journal lookup key must be a string")
        _require(self._sequence < (1 << 64) - 1, "journal sequence bound")
        payload = encode(record)
        frame = (
            _HEADER.pack(
                _MAGIC,
                len(payload),
                self._sequence + 1,
                self._previous,
                hashlib.sha256(payload).digest(),
            )
            + payload
        )
        try:
            self._guard_journal()
            _write(self._journal, frame)
            os.fsync(self._journal)
            after = _regular(self._journal)
            _require(after.st_size == self._end + len(frame), "journal changed during append")
            _same_file(self._directory, "transactions.bin", after)
            self._index_record(record, self._end, self._sequence + 1)
            _require(_unchanged(after, _regular(self._journal)), "journal changed during append")
            _same_file(self._directory, "transactions.bin", after)
            self._previous = hashlib.sha256(frame).digest()
            self._sequence += 1
            self._end += len(frame)
            self._journal_stat = after
            # The lock or directory may have changed while the append was
            # syncing. A durable frame is retained, but cannot grant authority
            # unless its owner and configured path still match at publication.
            self._guard_journal()
        except BaseException as error:
            self._healthy = False
            if isinstance(error, OSError):
                raise StoreError("binary append failed") from error
            raise

    def lookup(self, key: str) -> Any | None:
        return self._lookup(key, proof_only=False)

    def trade_digest(self, key: str) -> str | None:
        """Read a checked fill receipt without decoding its allocation snapshots."""
        return cast(str | None, self._lookup(key, proof_only=True))

    def _lookup(self, key: str, *, proof_only: bool) -> Any | None:
        self._ready()
        _require(isinstance(key, str), "journal lookup key must be a string")
        try:
            self._guard_journal()
            digest = hashlib.sha256(encode(key)).digest()
            length = _regular(self._index).st_size
            _require(length == self._index_end, "invalid derived index size")
            bucket = int.from_bytes(digest[:2], "little")
            next_entry = self._head(bucket)
            while next_entry:
                offset = next_entry - 1
                _require(
                    offset < length and offset % _INDEX.size == 0, "invalid derived index chain"
                )
                raw = _read(self._index, _INDEX.size, offset)
                found, at, sequence, next_entry, proof, checksum = _INDEX.unpack(raw)
                _require(
                    checksum == self._index_digest(offset, raw[: _INDEX_BODY.size])
                    and int.from_bytes(found[:2], "little") == bucket,
                    "derived index checksum/bucket mismatch",
                )
                _require(not next_entry or next_entry - 1 < offset, "cyclic derived index")
                if found != digest:
                    continue
                if proof_only:
                    _require(proof != _ZERO, "missing derived fill receipt")
                    self._guard_journal()
                    return proof.hex()
                header = _read(self._journal, _HEADER.size, at)
                record, _, _ = _frame(self._journal, at, sequence, header[24:56], self._end)
                if isinstance(record, dict) and key in record.get("fill_receipts", {}):
                    self._guard_journal()
                    return {"key": key, "input": record["fill_receipts"][key]}
                if isinstance(record, dict) and record.get("key") == key:
                    self._guard_journal()
                    return record
            self._guard_journal()
            return None
        except BaseException as error:
            self._healthy = False
            if isinstance(error, OSError):
                raise StoreError("binary lookup failed") from error
            raise

    def checkpoint(self, snapshot: Any) -> None:
        self._ready()
        data = encode(
            {
                "version": SignedInt(1),
                "sequence": self._sequence,
                "chain": self._previous.hex(),
                "state": snapshot,
            }
        )
        try:
            self._guard_journal()
            _atomic(self._directory, "checkpoint.bin", data + hashlib.sha256(data).digest())
            self._guard_journal()
        except OSError as error:
            raise StoreError("checkpoint publication failed") from error

    def backup(
        self, destination: Path, *, workspace: PaperWorkspace | None = None
    ) -> dict[str, Any]:
        try:
            verified = self._capture_backup(destination, workspace=workspace).copy().verify()
            self._guard_journal()
        except OSError as error:
            raise StoreError("backup publication failed") from error
        return verified

    def _capture_backup(
        self, destination: Path, *, workspace: PaperWorkspace | None = None
    ) -> _BackupPrefix:
        """Capture the end and digest while the sole writer owns the journal."""
        self._ready()
        self._guard_journal()
        current = self._journal_stat
        assert current is not None
        return _BackupPrefix(
            self.directory,
            (current.st_dev, current.st_ino),
            Path(destination),
            _receipt(self._sequence, self._previous, self._end),
            workspace,
        )

    @staticmethod
    def verify(directory: Path, require_backup_receipt: bool = False) -> dict[str, Any]:
        """Verify journal integrity; explicit backup verification also syncs publication."""
        directory = Path(directory)
        parent = fd = receipt_fd = -1
        try:
            parent = _directory(directory)
            _require(
                not require_backup_receipt or not _exists(parent, "backup.bin.partial"),
                "incomplete backup publication",
            )
            published, receipt_fd, receipt_stat = _read_receipt(parent, require_backup_receipt)
            fd = os.open("transactions.bin", os.O_RDONLY | _FLAGS, dir_fd=parent)
            before = _regular(fd)
            at = sequence = 0
            previous = _ZERO
            anchor = published["bytes"] if published else 0
            valid_anchor = published is None or (anchor == 0 and published == _receipt(0, _ZERO, 0))
            _require(anchor <= before.st_size, "journal is shorter than published backup")
            while at < before.st_size:
                _, at, previous = _frame(fd, at, sequence + 1, previous, before.st_size)
                sequence += 1
                if published and at == anchor:
                    valid_anchor = published == _receipt(sequence, previous, at)
            result = _receipt(sequence, previous, at)
            _require(
                valid_anchor and (not require_backup_receipt or published == result),
                "backup publication receipt mismatch",
            )
            if require_backup_receipt:
                os.fsync(receipt_fd)
                os.fsync(fd)
                os.fsync(parent)
            _require(_unchanged(before, _regular(fd)), "journal changed during verification")
            _same_file(parent, "transactions.bin", before)
            if receipt_stat is not None:
                _require(_unchanged(receipt_stat, _regular(receipt_fd)), "backup receipt changed")
                _same_file(parent, "backup.bin", receipt_stat)
            _require(
                not require_backup_receipt or not _exists(parent, "backup.bin.partial"),
                "incomplete backup publication",
            )
            _same_directory(directory, parent)
            result["backup_verified"] = require_backup_receipt
            return result
        except OSError as error:
            raise StoreError("binary verification failed") from error
        finally:
            _close(receipt_fd)
            _close(fd)
            _close(parent)

    def close(self) -> None:
        self._closed = True
        for name in ("_heads", "_index", "_journal", "_lock", "_directory"):
            fd = getattr(self, name)
            setattr(self, name, -1)
            _close(fd)

    def __enter__(self) -> Store:
        _require(self.healthy, "closed or unhealthy store")
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def publish(
    directory: Path, name: str, payload: dict[str, Any], *, workspace: PaperWorkspace | None = None
) -> None:
    """Atomic single-writer snapshots for disposable monitoring and mock venue state."""
    _publish(directory, name, encode(payload), workspace)


class MonitorSnapshot:
    """Reuse canonical command rows from one supervisor's previous publication."""

    def __init__(self) -> None:
        self._commands: dict[str, tuple[bytes, bytes]] = {}

    def publish(
        self, directory: Path, payload: dict[str, Any], *, workspace: PaperWorkspace
    ) -> None:
        status = payload.get("status") if type(payload) is dict else None
        commands = status.get("commands") if type(status) is dict else None
        previous = self._commands
        current: dict[str, tuple[bytes, bytes]] = {}
        if type(commands) is dict:
            pack = msgpack.Packer(use_bin_type=True, strict_types=True).pack

            def row_bytes(key: str, row: Any) -> bytes | None:
                if type(key) is not str or type(row) is not dict:
                    return None
                try:
                    # Compare fresh exact bytes, including distinctions such as True and 1.
                    token: bytes = pack(row)
                    cell = previous.get(key)
                    if cell is None or cell[0] != token:
                        cell = token, _encode(row, 3)
                except (ValueError, TypeError, OverflowError, RecursionError):
                    # The normal codec still handles GRID-specific types and bounds.
                    return None
                current[key] = cell
                return cell[1]

            data = _encode(payload, 0, monitor_commands=(commands, row_bytes))
        else:
            data = encode(payload)
        _publish(directory, "monitor.bin", data, workspace)
        self._commands = current


@dataclass(slots=True)
class VenueHistory:
    """One publication's immutable comparison keys and their canonical GRID bytes."""

    orders: dict[str, bytes]
    trades: list[bytes]
    encoded: dict[bytes, bytes]
    pending: list[bytes]
    expanded: bool
    parts: tuple[bytes, bytes] | None = None

    def compose(self) -> tuple[bytes, bytes]:
        if self.parts is None:
            orders = bytearray(b"\x08" + _U32.pack(len(self.orders)))
            for cid in sorted(self.orders):
                orders.extend(_text(cid, False))
                orders.extend(self.encoded[self.orders[cid]])
                _require(len(orders) <= _PAPER_HISTORY_LIMIT, "binary account record bound")
            trades = bytearray(b"\x07" + _U32.pack(len(self.trades)))
            for trade in self.trades:
                trades.extend(self.encoded[trade])
                _require(
                    len(orders) + len(trades) <= _PAPER_HISTORY_LIMIT, "binary account record bound"
                )
            self.parts = bytes(orders), bytes(trades)
        return self.parts


type VenueParts = dict[str, VenueHistory]


def capture_history(row: dict[str, Any], previous: VenueHistory | None) -> VenueHistory | None:
    """Detach exact paper rows, including nested fees, before yielding to other tasks."""
    orders, trades = row["orders"], row["trades"]
    if (
        type(orders) is not dict
        or type(trades) is not list
        or len(orders) > min(RECORD_LIMIT, pagination.MAX_ORDERS)
        or len(trades) > min(RECORD_LIMIT, pagination.MAX_TRADES)
        or any(type(cid) is not str for cid in orders)
    ):
        return None
    # These immutable local packets do double duty as exact comparison keys
    # and detached worker inputs. Only the canonical GRID bytes reach disk.
    pack = msgpack.Packer(use_bin_type=True, strict_types=True).pack
    size = 0

    def capture(value: Any) -> bytes:
        nonlocal size
        if type(value) is not dict:
            raise TypeError
        data: bytes = pack(value)
        size += len(data)
        if size > _PAPER_HISTORY_LIMIT:
            raise OverflowError
        return data

    try:
        by_id = {cid: capture(order) for cid, order in orders.items()}
        executions = list(map(capture, trades))
    except (ValueError, TypeError, OverflowError, RecursionError):
        # Preserve the regular encoder's handling of subclasses, large or
        # otherwise unusual input, including explicit signed integer tags.
        return None
    if previous and previous.orders == by_id and previous.trades == executions:
        return previous
    old = previous.encoded if previous else {}
    cells: dict[bytes, bytes] = {}
    pending: list[bytes] = []
    for key in dict.fromkeys((*by_id.values(), *executions)):
        if key in old:
            cells[key] = old[key]
        else:
            pending.append(key)
    return VenueHistory(by_id, executions, cells, pending, _paper_rows(orders.values(), trades))


def _encode_rows(rows: list[bytes]) -> list[bytes]:
    parts = []
    size = 0
    for packet in rows:
        # Only capture_history produces these packets. Reapply the original
        # depth, scalar and collection checks to every previously unseen row.
        row = msgpack.unpackb(packet, raw=False, strict_map_key=False)
        wire = _encode(row, 4, _PAPER_HISTORY_LIMIT)
        size += len(wire)
        _require(size <= _PAPER_HISTORY_LIMIT, "binary account record bound")
        parts.append(wire)
    return parts


def _venue_fragments(
    venues: dict[str, Any], parallel: Callable[..., list[Any]] | None, history: VenueParts | None
) -> tuple[list[bytes], int]:
    _require(isinstance(venues, dict), "invalid venue snapshot")
    _require(all(isinstance(k, str) for k in venues), "binary object keys must be strings")
    _require(len(venues) <= RECORD_LIMIT, "binary collection bound")
    keys = sorted(venues)
    if history is None:
        jobs = [(venues[k], 2, _PAPER_HISTORY_LIMIT) for k in keys]
        rows = [_encode(*job) for job in jobs] if parallel is None else parallel(_encode, jobs)
        parts = [[row] for row in rows]
    else:
        # Only detached changes visit the encoder. No cached value bypasses
        # the complete sorted map, ordered trade list or envelope limits.
        changed = [h for h in history.values() if h.pending]
        batches = [(h.pending,) for h in changed]
        chunks = (
            [_encode_rows(*batch) for batch in batches]
            if parallel is None
            else parallel(_encode_rows, batches)
        )
        for h, encoded in zip(changed, chunks, strict=True):
            h.encoded.update(zip(h.pending, encoded, strict=True))
            h.pending.clear()
        parts = []
        for k in keys:
            row = venues[k]
            orders, trades = history[k].compose()
            fields = row.keys() | {"orders", "trades"}
            _require(
                all(isinstance(field, str) for field in fields),
                "binary object keys must be strings",
            )
            values = {"orders": orders, "trades": trades}
            fragments = [b"\x08", _U32.pack(len(fields))]
            for field in sorted(fields):
                fragments.append(_text(field, False))
                fragments.append(values[field] if field in values else _encode(row[field], 3))
            parts.append(fragments)
    _require(len(parts) == len(keys), "binary account record bound")
    key_bytes = [_text(k, False) for k in keys]
    sizes = [sum(map(len, part)) for part in parts]
    size = 5 + sum(map(len, key_bytes)) + sum(sizes)
    _require(size <= _PAPER_TOTAL_LIMIT, "binary record bound")
    for k, row_size in zip(keys, sizes, strict=True):
        if row_size > RECORD_LIMIT:
            _check_saved(venues[k], row_size, history[k] if history else None)
    fragments = [b"\x08", _U32.pack(len(keys))]
    for key, part in zip(key_bytes, parts, strict=True):
        fragments.append(key)
        fragments.extend(part)
    return fragments, size


def _check_saved(row: dict[str, Any], size: int | None, history: VenueHistory | None) -> None:
    if history is not None:
        _require(history.expanded, "binary account record bound")
    _check_history(row, size, saved=True, cached=history is not None)


def _venue_checksum(fragments: list[bytes]) -> str:
    digest = hashlib.sha256()
    for fragment in fragments:
        digest.update(fragment)
    return digest.hexdigest()


def venue_digest(venues: dict[str, Any]) -> str:
    fragments, _ = _venue_fragments(venues, None, None)
    return _venue_checksum(fragments)


def prepare_venues(
    directory: Path,
    run_id: str,
    venues: dict[str, Any],
    parallel: Callable[..., list[Any]] | None = None,
    *,
    _history: VenueParts | None = None,
    workspace: PaperWorkspace | None = None,
) -> Callable[[], None]:
    """Prepare exact bytes off the writer, returning the owner-only publication."""
    _require(isinstance(run_id, str), "invalid venue snapshot")
    body, size = _venue_fragments(venues, parallel, _history)
    # The three fixed keys are in canonical order. Do not expose a generic
    # pre-encoded value tag to untrusted requests or journal inputs.
    header = (
        b"\x08"
        + _U32.pack(3)
        + _text("digest", False)
        + _text(_venue_checksum(body), True)
        + _text("run_id", False)
        + _text(run_id, True)
        + _text("venues", False)
    )
    _require(
        len(header) + size <= _PAPER_TOTAL_LIMIT and len(header) <= RECORD_LIMIT,
        "binary record bound",
    )
    if len(header) + size > _ACCOUNT_LIMIT:
        for key, row in venues.items():
            _check_saved(row, None, _history[key] if _history else None)
    # Join the complete image once, retaining the already encoded history
    # without copying it into intermediate venue bodies or digest inputs.
    data = b"".join((header, *body))
    return lambda: _publish(directory, "venue.bin", data, workspace)


def _publish(directory: Path, name: str, data: bytes, workspace: PaperWorkspace | None) -> None:
    _require(name in {"monitor.bin", "venue.bin", "input.bin"}, "invalid snapshot name")
    if workspace is None:
        _writable(directory)
    fd = _directory(directory, create=True, workspace=workspace)
    try:
        _atomic(fd, name, data)
        if workspace is not None and directory == workspace.path:
            workspace.check()
        else:
            _same_directory(directory, fd)
    finally:
        _close(fd)


def read_snapshot(
    directory: Path, name: str, *, workspace: PaperWorkspace | None = None
) -> dict[str, Any]:
    _require(name in {"monitor.bin", "venue.bin", "input.bin"}, "invalid snapshot name")
    parent = _directory(directory, workspace=workspace)
    fd = -1
    try:
        fd = os.open(name, os.O_RDONLY | _FLAGS, dir_fd=parent)
        result, _ = _read_snapshot(fd, _PAPER_TOTAL_LIMIT if name == "venue.bin" else RECORD_LIMIT)
        if workspace is not None:
            workspace.check()
        return result
    finally:
        _close(fd)
        _close(parent)


def _read_snapshot(fd: int, limit: int) -> tuple[dict[str, Any], os.stat_result]:
    before = _regular(fd)
    _require(0 < before.st_size <= limit, "binary snapshot length")
    result = _decode(_read(fd, before.st_size, 0), limit, None)
    _require(isinstance(result, dict) and _unchanged(before, _regular(fd)), "invalid snapshot")
    if before.st_size > RECORD_LIMIT:
        _check_aggregate(result, sync=False, size=before.st_size)
    return cast(dict[str, Any], result), before


def lock_paper_workspace(directory: Path, *, create: bool = True) -> PaperWorkspace:
    _writable(directory)
    fd = _directory(directory, create=create)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _same_directory(directory, fd)
        held = os.fstat(fd)
        return PaperWorkspace(directory, fd, held.st_dev, held.st_ino)
    except BaseException:
        _close(fd)
        raise


def recover_paper_snapshots(
    workspace: PaperWorkspace,
    session: str,
    validate: Callable[[dict[str, Any], dict[str, Any] | None], None],
) -> None:
    """Complete a proven venue image and archive interrupted session files."""
    workspace.check()
    directory, locked = workspace.path, workspace.fd
    # The new session is published later. Even a complete pending input
    # belongs to the prior session and must never become the active packet.
    for snapshot in ("monitor.bin", "input.bin"):
        name = snapshot + ".partial"
        try:
            pending = os.stat(name, dir_fd=locked, follow_symlinks=False)
        except FileNotFoundError:
            continue
        _require(
            stat.S_ISREG(pending.st_mode) and pending.st_nlink == 1,
            "regular single-link interrupted snapshot required",
        )
        archived = snapshot + ".interrupted-" + session
        _require(not _exists(locked, archived), "interrupted snapshot archive already exists")
        os.rename(name, archived, src_dir_fd=locked, dst_dir_fd=locked)
        os.fsync(locked)
    name = "venue.bin.partial"
    if _exists(locked, name):
        fd = -1
        try:
            fd = os.open(name, os.O_RDONLY | _FLAGS, dir_fd=locked)
            current = (
                read_snapshot(directory, "venue.bin", workspace=workspace)
                if _exists(locked, "venue.bin")
                else None
            )
            candidate, before = _read_snapshot(fd, _PAPER_TOTAL_LIMIT)
            for row in candidate["venues"].values():
                _check_history(row, saved=True)
            validate(candidate, current)
            os.fsync(fd)
            _same_file(locked, name, before)
            _same_directory(directory, locked)
            os.rename(name, "venue.bin", src_dir_fd=locked, dst_dir_fd=locked)
            os.fsync(locked)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError, AttributeError) as error:
            raise StoreError("interrupted venue snapshot requires recovery") from error
        finally:
            _close(fd)


def restore(source: Path, destination: Path) -> dict[str, Any]:
    """Drill a verified copy into an exclusive directory. Never activate or edit the backup."""
    parent = fd = receipt_fd = directory = out = -1
    try:
        parent = _directory(source)
        fd = os.open("transactions.bin", os.O_RDONLY | _FLAGS, dir_fd=parent)
        published, receipt_fd, receipt = _read_receipt(parent, True)
        assert published is not None and receipt is not None
        held = os.fstat(parent)
        original = _Backup(source, (held.st_dev, held.st_ino), _regular(fd), receipt, published)
        expected = original.verify()
        _writable(destination)
        directory = _directory(destination, create=True, exclusive=True)
        out = os.open(
            "transactions.bin.partial",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS,
            0o600,
            dir_fd=directory,
        )
        for offset in range(0, expected["bytes"], 65536):
            _write(out, _read(fd, min(65536, expected["bytes"] - offset), offset))
        os.fsync(out)
        # Keep the source bound across the copy. The independent read below
        # verifies the published destination against this exact receipt.
        original.check()
        _atomic(directory, "backup.bin", encode(published))
        os.rename(
            "transactions.bin.partial",
            "transactions.bin",
            src_dir_fd=directory,
            dst_dir_fd=directory,
        )
        os.fsync(directory)
        target = os.fstat(directory)
        copied = _Backup(
            destination,
            (target.st_dev, target.st_ino),
            _regular(out),
            os.stat("backup.bin", dir_fd=directory, follow_symlinks=False),
            published,
        )
        result = copied.verify()
        original.check()
        return result
    except OSError as error:
        raise StoreError("backup restore failed") from error
    finally:
        for handle in (out, receipt_fd, fd, parent, directory):
            _close(handle)


def _venue_file(parent: int) -> tuple[str, os.stat_result]:
    fd = os.open("venue.bin", os.O_RDONLY | _FLAGS, dir_fd=parent)
    try:
        before = _regular(fd)
        _require(0 < before.st_size <= _PAPER_TOTAL_LIMIT, "binary snapshot length")
        digest = hashlib.sha256()
        for start in range(0, before.st_size, 1048576):
            digest.update(_read(fd, min(before.st_size - start, 1048576), start))
        _same_file(parent, "venue.bin", before)
        return digest.hexdigest(), before
    finally:
        _close(fd)


def venue_hash(directory: Path, *, workspace: PaperWorkspace | None = None) -> str:
    parent = _directory(directory, workspace=workspace)
    try:
        digest, _ = _venue_file(parent)
        _same_directory(directory, parent)
        return digest
    finally:
        _close(parent)


def finish_rollover(
    workspace: Path,
    receipt: dict[str, Any],
    *,
    recovering: bool = False,
    lease: PaperWorkspace | None = None,
) -> None:
    """Only a journaled, verified successor can replace its exact predecessor."""
    stage = workspace / "rollovers" / receipt["id"] / "next"
    _writable(workspace)
    source = dest = -1
    try:
        source = _directory(stage, workspace=lease)
        if recovering and not _exists(source, "venue.bin"):
            # A consumed stage stays empty. The supervisor checks the current
            # generation even after later account activity changed the bytes.
            return
        dest = _directory(workspace, workspace=lease)
        after, staged = _venue_file(source)
        before, current = _venue_file(dest)
        _require(after == receipt["after"] and before == receipt["before"], "paper switch mismatch")
        _same_directory(workspace, dest)
        _same_directory(stage, source)
        _same_file(source, "venue.bin", staged)
        _same_file(dest, "venue.bin", current)
        os.rename("venue.bin", "venue.bin", src_dir_fd=source, dst_dir_fd=dest)
        os.fsync(dest)
        os.fsync(source)
        _require(
            venue_hash(workspace, workspace=lease) == after, "paper switch verification failed"
        )
    finally:
        _close(dest)
        _close(source)
