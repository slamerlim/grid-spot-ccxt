from __future__ import annotations

import pytest

from scripts.mr_exit_review import episodes, render


def test_exit_audit_keeps_transfer_and_empty_signal_groups_separate() -> None:
    def event(scope: str) -> dict[str, object]:
        return {"scope": scope, "original": 4, "remaining": 1, "remaining_spent": "3/2"}

    totals = {
        "global_tp_signals": 1,
        "venue_tp_signals": 1,
        "global_tp_completed": 0,
        "venue_tp_completed": 0,
        "spent": "3/2",
    }
    events = [event("total"), event("gate")]
    groups = episodes(events, totals)
    assert groups["global"]["remaining_pct"] == "25"
    for fields in groups.values():
        fields.update(high=1, below_close=0)
    note = render({"scenarios": [dict(config_id="test", period="24-ohlc", **groups)]})
    assert note.count("1 / 4 | 25,00 | 1,50") == 2
    assert episodes(events[:1], dict(totals, venue_tp_signals=0))["venue"]["remaining_pct"] is None
    with pytest.raises(ValueError):
        episodes(events, dict(totals, spent="1"))
    with pytest.raises(ValueError):
        episodes(events, dict(totals, venue_tp_signals=0))
