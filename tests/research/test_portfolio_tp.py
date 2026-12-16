from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts.portfolio_tp_accounting import phases, synchronize
from tests.research.test_rank_exit import fixture
from tests.research.test_research_sweep_gap_policy import START
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import binary, result

__all__ = ["binary"]
AGE = 14 * 1440


@pytest.mark.parametrize("policy", ["ordinary", "always", "second_buy", "age14", "either", "both"])
@pytest.mark.parametrize("add,age", [(False, False), (True, False), (False, True), (True, True)])
def test_accepted_limit(tmp_path: Path, binary: Path, policy: str, add: bool, age: bool) -> None:
    last = AGE + 10 if age else 10
    cfg, ident = fixture(
        tmp_path,
        [0, 1, last, last + 1],
        [100, 89 if add else 100, 100, 120],
        ["top"] * (last // 60 + 1),
        0,
        "ranked",
    )
    row = cfg["configurations"][0]
    if policy != "ordinary":
        row["position_tp_v1"] = policy
    result(binary, cfg, tmp_path / "run")
    first = next(
        t for t in trades(tmp_path / "run") if t["source_id"] == ident and t["side"] == "SELL"
    )
    lowered = {
        "ordinary": False,
        "always": True,
        "second_buy": add,
        "age14": age,
        "either": add or age,
        "both": add and age,
    }[policy]
    basis = F(95 if add else 100)
    assert F(first["price"]) == basis * (107 if lowered else 108) / 100


def test_existing_sell_gets_deadline_quote_and_rank_does_not_stack(
    tmp_path: Path, binary: Path
) -> None:
    cfg, ident = fixture(
        tmp_path,
        [0, AGE, AGE + 1],
        [100, 107, 109],
        ["top"] + ["missing"] * (AGE // 60),
        1,
        "ranked",
    )
    cfg["configurations"][0]["position_tp_v1"] = "age14"
    result(binary, cfg, tmp_path / "run")
    t = next(t for t in trades(tmp_path / "run") if t["source_id"] == ident and t["side"] == "SELL")
    assert F(t["price"]) == 107 and t["timestamp_ms"] == START + (AGE + 1) * 60000


def test_checkpoint_with_second_buy_and_binary_phases(tmp_path: Path, binary: Path) -> None:
    cfg, ident = fixture(
        tmp_path, [0, 1, AGE, AGE + 1], [100, 89, 101, 110], ["top"] * (AGE // 60 + 1), 0, "ranked"
    )
    cfg["configurations"][0].update(position_tp_v1="both", record_portfolio_phases_v1=True)
    cfg.update(balance_statistics="summary", trace=False)
    normal = result(binary, cfg, tmp_path / "run")
    tape = tmp_path / "run/engine/series.bin"
    rows = list(phases(tape, normal["id"]))
    assert [F(fill[3]) for phase in rows for fill in phase["fills"] if fill[0] == ident] == [
        100,
        90,
        -190,
    ]
    pause, restored = tmp_path / "pause", tmp_path / "restored"
    run.engine_run(
        binary,
        dict(cfg, output_dir=str(pause / "engine"), stop_after_blocks=2),
        pause,
        expected_codes=(3,),
    )
    restored.mkdir()
    assert result(binary, run.copy_checkpoint(binary, pause, restored), restored) == normal
    assert tape.read_bytes() == (restored / "engine/series.bin").read_bytes()


def test_simultaneous_sale_and_buy_do_not_create_a_peak() -> None:
    def event(at: int, side: bool, cost: int, spent: int) -> dict[str, Any]:
        return {"at": at, "fills": [["gate:A", side, "10", str(cost)]], "spent": str(spent)}

    streams = [[event(1, True, 10, 10), event(5, False, -10, 0)], [event(5, True, 20, 20)]]

    def month(cost: int, peak: int, area: int, sells: int) -> dict[str, Any]:
        return dict(
            opening="0",
            closing=[0, 0, cost, 0, 0, 0, 0],
            peak=str(peak),
            cost_ms=[0, 0, area, 0, 0, 0, 0],
            buys=[0, 0, 1, 0, 0, 0, 0],
            sells=[0, 0, sells, 0, 0, 0, 0],
            trade_days=[[0, 0], [0, 0], [1, sells], [0, 0], [0, 0], [0, 0], [0, 0]],
        )

    books = [[month(0, 10, 40, 1)], [month(20, 20, 100, 0)]]
    assert synchronize(streams, [0, 10], books)["peaks"] == [["20", "40"]]
    books[1][0]["peak"] = "19"
    with pytest.raises(ValueError, match="monthly peak"):
        synchronize(streams, [0, 10], books)
