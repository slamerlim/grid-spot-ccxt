from __future__ import annotations

import hashlib
import struct

import pytest

from grid.live.selection import ObservedStream

HOUR = 3_600_000


def bits(price: float) -> int:
    return int(struct.unpack("<I", struct.pack("<f", price))[0])


def feature_bytes(stream: ObservedStream, at: int) -> bytes:
    feature = stream.at(at)
    return struct.pack(
        "<qQQIIddd",
        feature.available_ms,
        feature.E,
        feature.P,
        feature.anchor_bits,
        feature.flags,
        feature.sigma7,
        feature.T7,
        feature.DD30,
    )


# Exact outputs from the frozen eager Python accumulator, selection.py SHA256
# 4136455afac0bd3d745694c396f35e2ed2db847458882cfe5df160282e60cdfa.
# Existing C++ feature fixtures remain the independent numerical reference.
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("interleaved", "53b976256ab71cc5897369331a7356072e553337bb51e077dd690746e0026b51"),
        ("boundaries", "7e481a96f17f6e0388db938d9777b9eaff20e04bdfe033e9f7344e400e63039f"),
    ],
)
def test_bulk_and_eager_queries_preserve_every_feature_byte(mode: str, expected: str) -> None:
    stream = ObservedStream()
    digest = hashlib.sha256()
    for hour in range(1, 1001):
        if hour % 97 == 0:
            continue
        stream.close(hour * HOUR, bits(100 + (hour % 19 - 9) / 10))
        if mode == "interleaved":
            query = hour <= 24 or hour == 768 or (hour > 768 and hour % 17 == 0)
        else:
            query = hour in (1, 2, 168, 169, 170, 171, 719, 720, 721, 722, 999, 1000)
        if query:
            # Include both exact expiry boundaries and one millisecond later.
            # Repeating the same query must not merge a pending prefix twice.
            for at in (hour * HOUR, hour * HOUR + 1, hour * HOUR + 1):
                digest.update(feature_bytes(stream, at))
    assert digest.hexdigest() == expected


def test_invalid_close_after_query_and_expired_refill_preserve_feature_bytes() -> None:
    stream = ObservedStream()
    digest = hashlib.sha256()
    for hour in range(1, 180):
        stream.close(hour * HOUR, bits(100 + (hour % 19 - 9) / 10))
    digest.update(feature_bytes(stream, 179 * HOUR))
    for at, close_bits in (
        (179 * HOUR, bits(90)),
        (180 * HOUR, 0),
        (180 * HOUR, 0x7F800000),
    ):
        with pytest.raises(ValueError):
            stream.close(at, close_bits)
    stream.close(180 * HOUR, bits(95))
    digest.update(feature_bytes(stream, 180 * HOUR))
    digest.update(feature_bytes(stream, 1000 * HOUR))
    # A query can expire all retained history without changing the latest
    # observed timestamp. Both eager and lazy heads must refill from empty.
    stream.close(181 * HOUR, bits(96))
    digest.update(feature_bytes(stream, 181 * HOUR))
    stream.close(182 * HOUR, bits(97))
    digest.update(feature_bytes(stream, 182 * HOUR))
    assert digest.hexdigest() == "eabb0db158d116f83f7d67679b5859e885debdcfe9f122b8b2986cfa1825b444"


# Frozen adaptive eager-suffix baseline, selection.py SHA256
# 300a1de592131509dcf30abbb08c533c5c273c96d31c112dcf52e3a03f8f242a.
def test_suffix_heads_can_expire_further_and_drain_before_the_next_query() -> None:
    stream = ObservedStream()
    digest = hashlib.sha256()
    for at in (0, 100 * HOUR):
        digest.update(feature_bytes(stream, at))
    for hour in range(1, 1006):
        stream.close(hour * HOUR, bits(100 + (hour % 19 - 9) / 10))
    # Both windows have expired rows without an intervening query. This gap
    # drains all weekly returns before any stale aggregate head is consumed.
    stream.close(1200 * HOUR, bits(95))
    digest.update(feature_bytes(stream, 1200 * HOUR))
    digest.update(feature_bytes(stream, 1920 * HOUR))
    digest.update(feature_bytes(stream, 1920 * HOUR + 1))
    # Refill after a query has emptied both windows, preserving the existing
    # admission of closes earlier than that query but later than the last close.
    for hour, price in ((1201, 96), (1202, 97)):
        stream.close(hour * HOUR, bits(price))
        digest.update(feature_bytes(stream, hour * HOUR))
    assert digest.hexdigest() == "d4f8ca0e69b0b2c1860e68a5559812b649e4b6ab82d619d0800ddb73b80e12ed"


def test_suffix_heads_preserve_exact_features_with_changing_query_cadence() -> None:
    stream = ObservedStream()
    digest = hashlib.sha256()
    for hour in range(1, 2001):
        if hour % 97 == 0:
            continue
        stream.close(hour * HOUR, bits(100 + (hour % 19 - 9) / 10))
        if hour < 50 or hour % 37 == 0 or 1000 <= hour <= 1500:
            digest.update(feature_bytes(stream, hour * HOUR))
            digest.update(feature_bytes(stream, hour * HOUR + 1))
    for at in (2000 * HOUR, 2168 * HOUR, 2168 * HOUR + 1, 2720 * HOUR, 2720 * HOUR + 1):
        digest.update(feature_bytes(stream, at))
    assert digest.hexdigest() == "84d80b164df59a3419213510228e057b849f3c7d41789dc443c366d11b78b5e9"
