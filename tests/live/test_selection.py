from __future__ import annotations

import math
import struct
from dataclasses import replace
from fractions import Fraction

import pytest

from grid.live.selection import (
    _BACK,
    _FRONT,
    _NEW,
    _OLD,
    Feature,
    ObservedStream,
    _join,
    better,
    exact_price,
    protected_score,
    rank_and_limit,
)

HOUR = 3_600_000


def bits(value: float) -> int:
    return int(struct.unpack("<I", struct.pack("<f", value))[0])


def test_observed_features_match_cpp_gap_and_window_fixtures() -> None:
    # Emitted by current C++ ObservedStream, not a second Python oracle.
    closes = [(1, 100), (2, 102), (3, 100), (6, 75), (170, 95), (175, 97), (726, 98)]
    expected = [
        (1, 0.0, 0.0, 0.0),
        (9, 0.0, 0.0, 0.0),
        (15, 0.13719662640133426, 4.2773766055664158e-19, 0.019607843137254943),
        (15, 0.4796951010538099, 0.8789893426364841, 0.2647058823529411),
        (15, 0.4771767709546192, 0.13072143537817615, 0.2647058823529411),
        (9, 0.0, 0.0, 0.2647058823529411),
        (9, 0.0, 0.0, 0.0),
    ]
    stream = ObservedStream()
    for (hour, price), (flags, sigma, trend, dd) in zip(closes, expected, strict=True):
        stream.close(hour * HOUR, bits(price))
        feature = stream.at(hour * HOUR)
        assert feature.flags == flags
        assert feature.anchor_bits == bits(price)
        assert feature.available_ms == hour * HOUR
        assert feature.E == feature.P == 0
        assert feature.sigma7 == pytest.approx(sigma, rel=2e-13, abs=2e-15)
        assert pytest.approx(trend, rel=2e-13, abs=2e-15) == feature.T7
        assert dd == feature.DD30
    assert stream.at((726 + 720) * HOUR) == Feature(available_ms=(726 + 720) * HOUR)


def test_return_start_is_inclusive_and_drawdown_close_is_exclusive_at_boundary() -> None:
    stream = ObservedStream()
    for hour, price in [(1, 100), (2, 110), (3, 90)]:
        stream.add(hour * HOUR, bits(price))
    assert stream.query(169 * HOUR).flags == 15
    assert stream.query(169 * HOUR + 1).flags == 9
    assert stream.query(722 * HOUR).flags == 1
    assert stream.query(723 * HOUR).flags == 0


def test_rolling_aggregate_representation_preserves_exact_float_operations() -> None:
    # Published by the frozen pre-optimization Python accumulator. C++ tolerance
    # fixtures above remain the behavioral reference; this prevents a storage
    # optimization from also silently changing binary64 operation ordering.
    expected = {
        170: (1120521421, "0x1.47ac1810f65b7p-6", "0x1.94f69c1917637p-5"),
        721: (1120521421, "0x1.48acd7ab16dc1p-6", "0x1.94f69c1917635p-5"),
        1200: (1120324813, "0x1.5b7ff15fef3c1p-6", "0x1.9b417d10b580ep-7"),
        2000: (1120351027, "0x1.5124ba4e7b2ebp-6", "0x1.9d065b20ab70ap-7"),
    }
    stream = ObservedStream()
    for hour in range(1, 2001):
        if hour % 97 == 0:
            continue
        stream.close(hour * HOUR, bits(100 + (hour % 19 - 9) / 10))
        if hour % 7 == 0:
            stream.at(hour * HOUR + 30000)
        if hour in expected:
            anchor, sigma, trend = expected[hour]
            feature = stream.at(hour * HOUR + 30000)
            assert feature.flags == 15
            assert feature.anchor_bits == anchor
            assert feature.sigma7.hex() == sigma
            assert feature.T7.hex() == trend
            assert feature.DD30.hex() == "0x1.24482e64e85c0p-6"


def test_rolling_buffers_retain_each_required_bar_without_losing_drawdown() -> None:
    stream = ObservedStream()
    for hour in range(1, 5001):
        stream.close(hour * HOUR, bits([99, 103, 100, 97][hour % 4]))
    # Retain all observations needed for expiry using bounded scalar buffers,
    # with no Python container per historical row.
    assert all(
        type(buffer) is bytearray
        for buffer in (stream._front, stream._back, stream._old, stream._new)
    )
    assert len(stream._front) // _FRONT.size + len(stream._back) // _BACK.size == 720
    feature = stream.at(5000 * HOUR)
    assert feature.flags == 15
    assert feature.DD30 == 1 - 97 / 103
    assert feature.anchor_bits == bits(99)
    # Both prefix extrema and their old values must expire normally.
    stream.close(5721 * HOUR, bits(101))
    assert stream.at(5721 * HOUR) == Feature(
        available_ms=5721 * HOUR, anchor_bits=bits(101), flags=1
    )


def test_small_window_state_and_gap_scaled_sample_variance() -> None:
    stream = ObservedStream()
    for hour, price in [(1, 100), (2, 110), (6, 100)]:
        stream.close(hour * HOUR, bits(price))
    feature = stream.at(6 * HOUR)
    a, b = math.log(1.1), math.log(100 / 110) / 2
    assert feature.sigma7 == pytest.approx(abs(a - b) / math.sqrt(2) * math.sqrt(24))
    for hour in range(7, 5000):
        stream.close(hour * HOUR, bits(100 + hour % 7))
    assert len(stream._front) // _FRONT.size + len(stream._back) // _BACK.size == 720
    assert len(stream._new) // _NEW.size + len(stream._old) // _OLD.size == 168


def test_lookahead_duplicate_and_bad_price_are_rejected_before_observation() -> None:
    stream = ObservedStream()
    stream.close(HOUR, bits(100))
    for ms, price_bits in [
        (HOUR, bits(101)),
        (HOUR + 1, bits(102)),
        (2 * HOUR, -1),
        (2 * HOUR, 0),
        (2 * HOUR, True),
        (2 * HOUR, 0x7F800000),
        (2 * HOUR, 2**32 + bits(100)),
    ]:
        with pytest.raises(ValueError):
            stream.close(ms, price_bits)
    with pytest.raises(ValueError, match="lookahead"):
        stream.at(HOUR - 1)
    assert stream.at(HOUR).anchor_bits == bits(100)


def test_exact_float32_price_retains_dyadic_value() -> None:
    assert exact_price(bits(100.1)) == Fraction(13120307, 131072)


def test_scoring_ties_and_venue_seats_preserve_ranking_order_and_count() -> None:
    assert protected_score(Feature(sigma7=0.2, T7=0.5, DD30=0.1)) == pytest.approx(1 / 15)
    assert protected_score(Feature()) == 0
    assert better(0.1, Fraction(1), "a", 0.1, Fraction(2), "b")
    assert better(0.1, Fraction(1), "a", 0.1, Fraction(1), "b")
    candidates = [
        (0.9, "a", "v1"),
        (0.8, "b", "v1"),
        (0.7, "c", "v2"),
        (0.6, "d", "v3"),
        (0.5, "e", "v4"),
    ]

    def key(x: tuple[float, str, str]) -> tuple[float, Fraction, str]:
        return (-x[0], Fraction(1), x[1])

    def venue(x: tuple[float, str, str]) -> str:
        return x[2]

    assert [x[1] for x in rank_and_limit(candidates, 3, True, key, venue)] == ["a", "c", "d"]
    assert [x[1] for x in rank_and_limit(candidates, 3, False, key, venue)] == ["a", "b", "c"]
    assert [x[1] for x in rank_and_limit(candidates, 5, True, key, venue)] == list("abcde")


def test_unchanged_drawdown_join_reuses_exact_immutable_head() -> None:
    prefix = (103.0, 97.0, 97 / 103)
    assert _join(prefix, (100.0, 100.0, 1.0)) is prefix
    assert _join((100.0, 100.0, 1.0), prefix) is prefix


def test_expired_history_refills_at_an_earlier_still_valid_close() -> None:
    stream = ObservedStream()
    for hour, price in [(1, 100), (2, 110), (3, 90)]:
        stream.close(hour * HOUR, bits(price))
    assert stream.at(1000 * HOUR) == Feature(available_ms=1000 * HOUR)
    # A query expires retained windows but does not advance the last observed
    # close. Preserve this existing accepted sequence without inventing a new
    # timestamp restriction or resurrecting expired drawdown observations.
    stream.close(4 * HOUR, bits(95))
    assert stream.at(4 * HOUR) == Feature(available_ms=4 * HOUR, anchor_bits=bits(95), flags=1)
    stream.close(5 * HOUR, bits(96))
    expected = ObservedStream()
    for hour, price in [(3, 90), (4, 95), (5, 96)]:
        expected.close(hour * HOUR, bits(price))
    assert stream.at(5 * HOUR) == expected.at(5 * HOUR)
    assert stream.at(725 * HOUR) == Feature(available_ms=725 * HOUR)


@pytest.mark.parametrize("width", [HOUR, 60000 * 2**96])
def test_arbitrary_integer_timestamps_and_empty_stack_epoch_reset(width: int) -> None:
    stream = ObservedStream(width)
    origin = 2**256 * width
    stream.close(origin, bits(100))
    assert stream.at(origin) == Feature(available_ms=origin, anchor_bits=bits(100), flags=1)
    stream.at(origin + 31 * 24 * HOUR)
    next_close = origin + (2**128 * width)
    stream.close(next_close, bits(101))
    assert stream.at(next_close) == Feature(available_ms=next_close, anchor_bits=bits(101), flags=1)
    # Even after another far-future query, the next observation may still
    # precede that query. Buffer offsets must restart at zero, not overflow.
    stream.at(next_close + 2**160 * width)
    stream.close(next_close + width, bits(102))
    assert stream.at(next_close + width) == Feature(
        available_ms=next_close + width, anchor_bits=bits(102), flags=1
    )


@pytest.mark.parametrize(("width", "observations"), [(60000, 10085), (HOUR, 745)])
def test_huge_epoch_matches_nonzero_offsets_through_window_transfers(
    width: int, observations: int
) -> None:
    ordinary, shifted = ObservedStream(width), ObservedStream(width)
    origin = 2**256 * width
    for index in range(1, observations + 1):
        at = index * width
        close_bits = bits(100 + (index % 19 - 9) / 10)
        ordinary.close(at, close_bits)
        shifted.close(origin + at, close_bits)
        # Minute data crosses the inclusive weekly-return boundary; hourly
        # data crosses both weekly and exclusive monthly-close boundaries.
        # Exact feature equality exercises nonzero packed offsets, transfers
        # and expiry without narrowing absolute timestamps to machine integers.
        if index % 31 == 0 or index >= observations - 5:
            expected = ordinary.at(at)
            actual = shifted.at(origin + at)
            assert actual.available_ms == origin + expected.available_ms
            assert replace(actual, available_ms=expected.available_ms) == expected
