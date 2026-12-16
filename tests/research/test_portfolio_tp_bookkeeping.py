from fractions import Fraction as F
from typing import Any

from scripts.portfolio_tp_accounting import combine, synchronize


def test_copy_weights_shared_fills_and_carry_across_months() -> None:
    def event(at: int, fills: list[tuple[bool, int, int]], spent: int) -> dict[str, Any]:
        return {
            "at": at,
            "spent": str(spent),
            "fills": [["gate:A", side, str(px), str(delta)] for side, px, delta in fills],
        }

    def venue(value: Any, default: Any = 0) -> list[Any]:
        return [default, default, value, default, default, default, default]

    def month(
        label: str,
        opening: int,
        closing: int,
        peak: int,
        area: int,
        buys: int,
        sells: int,
        purchased: int,
        rp: str,
    ) -> dict[str, Any]:
        return dict(
            month=label,
            opening=opening,
            closing=venue(closing),
            peak=peak,
            cost_ms=venue(area),
            buys=venue(buys),
            sells=venue(sells),
            purchases=venue(purchased),
            rp=rp,
            venue_rp=venue(rp),
            records=venue(3),
            observed_days=venue(1),
            trade_days=venue([int(buys > 0), int(sells > 0)], [0, 0]),
        )

    a = [
        month("first", 0, 20, 20, 180, 2, 0, 20, "0"),
        month("second", 20, 0, 20, 0, 0, 1, 0, "3.912"),
    ]
    b = [
        month("first", 0, 0, 10, 50, 1, 1, 10, "1.956"),
        month("second", 0, 0, 12, 60, 1, 1, 12, "2.946"),
    ]
    audit = synchronize(
        [
            [event(1, [(True, 10, 10)] * 2, 20), event(10, [(False, 12, -20)], 0)],
            [
                event(1, [(True, 10, 10)], 10),
                event(6, [(False, 12, -10)], 0),
                event(10, [(True, 12, 12)], 12),
                event(15, [(False, 15, -12)], 0),
            ],
        ],
        [0, 10, 20],
        [a, b],
    )
    assert audit["peaks"] == [["30", "40"], ["20", "24"]] and audit["peak_at"] == [1, 1]
    assert audit["matched_fills"]["1"]["gate"] == [1, 0]
    assert audit["matched_fills"]["2"]["gate"] == [2, 0]
    first, second = combine(a, b, audit["peaks"], 2)
    assert (F(first["rp"]), F(second["rp"])) == (F("3.912"), F("9.804"))
    assert first["buys"][2] == 4 and second["trade_days"][2] == [1, 1]
    assert first["records"][2] == 3 and second["opening"] == "20"
