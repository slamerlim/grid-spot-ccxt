from contextlib import closing
from pathlib import Path

import pytest

from scripts.build_results_gallery import finish, import_case
from scripts.results_gallery import Gallery, Writer
from scripts.tp_fast_metrics import episode_stats
from scripts.tp_fast_report import signed_episodes
from tests.research.test_results_gallery import sample


def test_calendar_minutes_and_unfinished_exits_are_separate(tmp_path: Path) -> None:
    t, m, b = sample()
    t["gate"], m["gate"] = dict(t["total"]), list(m["total"])
    start = m["total"][0][0]
    signals = [
        dict(
            scope="total",
            start_ms=start,
            last_fill_ms=start + 2000,
            original=1,
            remaining=0,
            remaining_spent="0/1",
        ),
        dict(
            scope="total",
            start_ms=start + 60000,
            last_fill_ms=start + 3 * 60000 + 1000,
            original=3,
            remaining=0,
            remaining_spent="0/1",
        ),
        dict(
            scope="gate",
            start_ms=start,
            last_fill_ms=None,
            original=1,
            remaining=1,
            remaining_spent="201/2",
        ),
    ]
    expected, stats = signed_episodes(
        dict(
            aggregate_cycles=dict(
                tp_exit_episodes_v1=signals, monthly_tp_signals_v1=[[start, [2, 1]]]
            )
        ),
        ["gate"],
        start,
        start + 500000,
    )
    assert stats["total"] == dict(
        signals=2,
        completed=2,
        unfinished=0,
        empty=0,
        median_minutes="1",
        max_minutes=2,
        same_minute=1,
        open_positions=0,
        remaining_spent="0",
    )
    assert stats["gate"]["max_minutes"] is None and stats["gate"]["remaining_spent"] == "201/2"
    stage = tmp_path / "stage"
    stage.mkdir()
    w = Writer(stage)
    source = tmp_path / "publication.json"
    source.write_text('{"status":"VERIFIED"}')
    w.source("study", source)
    import_case(w, "study", "new/ohlc", t, m, b, {}, episodes=expected)
    w.close()
    out = tmp_path / "published"
    edition = finish(stage, None, out)
    g = Gallery(out / "current.json", edition=edition.name)
    with closing(g.connect()) as db:
        _, rows = g.page(db, "", {}, "rp")
        info = g.blob(db, rows[0]["card"])
        for k in ("total", "gate"):
            assert episode_stats(info["scopes"][k]["exit_episodes"]) == stats[k]


def test_mismatched_or_unbacked_exit_is_rejected() -> None:
    wrong = dict(
        scope="gate",
        start_ms=60000,
        last_fill_ms=None,
        original=1,
        remaining=1,
        remaining_spent="0",
    )
    with pytest.raises(ValueError):
        episode_stats([wrong])
    with pytest.raises(ValueError):
        signed_episodes(
            dict(
                aggregate_cycles=dict(tp_exit_episodes_v1=[], monthly_tp_signals_v1=[[0, [0, 1]]])
            ),
            ["gate"],
            0,
            120000,
        )
