"""Closed-profit supplements must match the exact published run before becoming visible."""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]
import pytest

from scripts.results_accounting import Publication, shard_descriptor
from scripts.results_accounting_profit import ProfitArchive, profit_stamp, write_profit_shard
from scripts.results_viewer_jobs import DetailCatalog


@pytest.fixture
def original(tmp_path: Path) -> tuple[Publication, list[dict[str, Any]]]:
    ids = ["control", "other"]
    ids_bytes = msgpack.packb({"shortlist": ids})
    (tmp_path / "configuration-ids.bin").write_bytes(ids_bytes)
    part = tmp_path / "original"
    part.mkdir()
    scopes = ("total", "okx", "gate")
    frames: list[dict[str, Any]] = []
    with closing(DetailCatalog(part, create=True)) as catalog:
        tables: dict[str, list[dict[str, Any]]] = {s: [] for s in scopes}
        for i, cid in enumerate(ids):
            trade_hash = hashlib.sha256(cid.encode()).hexdigest()
            perf = {}
            for scope, plus, minus in zip(scopes, (12, 5, 7), (9, 8, 1), strict=True):
                # Losing net on OKX still contains 5 of realized profit.
                overall = dict(
                    start_ms=0,
                    end_ms=30 * 86_400_000,
                    net_profit_closed=str(plus * i),
                    net_loss_closed=str(minus * i),
                )
                perf[scope] = {"overall": overall}
                tables[scope].append(
                    dict(
                        config_id=cid,
                        trade_hash=trade_hash,
                        start_ms=0,
                        end_ms=30 * 86_400_000,
                        rp=str((plus - minus) * i),
                        minutes=43_200,
                        spent_max="100",
                        spent_median="0",
                        spent_mean="20",
                    )
                )
            frames.append(
                dict(
                    id=cid,
                    trade_hash=trade_hash,
                    performance={
                        "total": perf["total"],
                        "venues": [dict(venue=s, **perf[s]) for s in scopes[1:]],
                    },
                )
            )
        for scope, rows in tables.items():
            catalog.put(
                "table", scope, 0, dict(fields=list(rows[0]), rows=[list(r.values()) for r in rows])
            )
        catalog.commit({}, complete=True)
    manifest = dict(
        schema="grid-rp-publication-v1",
        status="VERIFIED",
        ids_sha256=hashlib.sha256(ids_bytes).hexdigest(),
        venues=list(scopes[1:]),
        scenarios={"shortlist/overall/olhc": [shard_descriptor(part, tmp_path, 0, 2)]},
    )
    path = tmp_path / "publication.json"
    path.write_text(json.dumps(manifest))
    return Publication(path), frames


def test_verified_profit_only_and_signed_rp(
    tmp_path: Path, original: tuple[Publication, list[dict[str, Any]]]
) -> None:
    pub, frames = original
    root = tmp_path / "supplement"
    scenario = ("shortlist", "overall", "olhc")
    source = pub.row(*scenario, "okx", "other")
    assert profit_stamp(pub.sha256, *scenario, root) == 0
    with ProfitArchive(pub, *scenario, root=root) as archive:
        assert archive.enrich(source, "okx") is source
    path = write_profit_shard(pub, *scenario, 0, frames, root=root)
    assert profit_stamp(pub.sha256, *scenario, root) > 0
    with ProfitArchive(pub, *scenario, root=root) as archive:
        row = archive.enrich(source, "okx")
        assert row["rp"] == "-3" and Fraction(row["profit_closed"]) == 5
        assert Fraction(row["profit_30d_pct_max"]) == 5
        assert row["profit_30d_pct_median"] is None
        assert Fraction(row["profit_30d_pct_mean"]) == 25
        empty = archive.enrich(pub.row(*scenario, "total", "control"), "total")
        assert Fraction(empty["profit_closed"]) == 0
        assert archive.enrich(row, "okx") is row
        with pytest.raises(ValueError, match="trades"):
            archive.enrich(dict(source, trade_hash="0" * 64), "okx")
        with pytest.raises(ValueError, match="signed net"):
            archive.enrich(dict(source, rp="0"), "okx")
    assert write_profit_shard(pub, *scenario, 0, iter(frames), root=root) == path
    conflicting = deepcopy(frames)
    for scope in (
        conflicting[1]["performance"]["total"],
        conflicting[1]["performance"]["venues"][0],
    ):
        overall = scope["overall"]
        for k in ("net_profit_closed", "net_loss_closed"):
            overall[k] = str(Fraction(overall[k]) + 1)
    with pytest.raises(ValueError, match="Conflicting"):
        write_profit_shard(pub, *scenario, 0, conflicting, root=root)
    path.write_bytes(path.read_bytes()[:-1])
    with (
        ProfitArchive(pub, *scenario, root=root) as archive,
        pytest.raises(ValueError, match="Truncated"),
    ):
        archive.enrich(source, "okx")


@pytest.mark.parametrize(
    "mismatch", ["incomplete", "extra", "order", "trade", "calendar", "venue", "money", "partition"]
)
def test_rejects_mismatched_source_without_partial_file(
    tmp_path: Path, original: tuple[Publication, list[dict[str, Any]]], mismatch: str
) -> None:
    pub, frames = original
    last = frames[-1]
    if mismatch == "incomplete":
        frames.pop()
    elif mismatch == "extra":
        frames.append(last)
    elif mismatch == "order":
        frames.reverse()
    elif mismatch == "trade":
        last["trade_hash"] = "f" * 64
    elif mismatch == "calendar":
        last["performance"]["total"]["overall"]["end_ms"] += 60_000
    elif mismatch == "venue":
        last["performance"]["venues"].pop()
    elif mismatch == "money":
        last["performance"]["total"]["overall"]["net_profit_closed"] = "0"
    else:
        last["performance"]["total"]["overall"].update(net_profit_closed="15", net_loss_closed="12")
    root = tmp_path / "supplement"
    with pytest.raises(ValueError):
        write_profit_shard(pub, "shortlist", "overall", "olhc", 0, frames, root=root)
    assert not list(root.rglob("*.bin"))
