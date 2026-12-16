"""Immutable daily supplements for individual records of the research gallery."""

from __future__ import annotations

from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts.results_accounting import DAY, METRICS, BarValues, _blocks, verified
from scripts.results_viewer_jobs import DetailCatalog

SCHEMA = "grid-daily-balances-v1"
BLOCK_DAYS = 56
Row = dict[str, Any]


def editions(root: Path) -> list[str]:
    pointer = root / "current.json"
    if not pointer.is_file():
        return []
    doc = runner.read_json(pointer)
    tokens = doc.get("packs")
    if (
        doc.get("schema") != SCHEMA
        or not isinstance(tokens, list)
        or not all(
            isinstance(t, str) and len(t) == 64 and all(c in "0123456789abcdef" for c in t)
            for t in tokens
        )
    ):
        raise ValueError("Некорректный индекс дневных данных")
    return tokens


def read_days(
    root: Path,
    uid: str,
    publication: str,
    trade_hash: str,
    scope: str,
    stats: Row,
) -> tuple[Row, list[tuple[int, tuple[BarValues, ...]]]] | None:
    """Resolve by verified source publication, scenario, config, order and fills."""
    for token in editions(root):
        folder = root / token
        manifest = runner.read_json(verified(folder / "manifest.json", token))
        if manifest["schema"] != SCHEMA or manifest["metrics"] != list(METRICS):
            raise ValueError("Неизвестный состав дневных показателей")
        if publication not in manifest["parents"]:
            continue
        for name in ("details.sqlite", "details.bin"):
            verified(folder / name, manifest["files"][name])
        with closing(DetailCatalog(folder)) as cat:
            if not cat.metadata("complete") or cat.metadata("identity") != manifest["identity"]:
                raise ValueError("Дневная публикация не завершена")
            binding = next(cat.rows("binding", uid), None)
            if binding is None:
                continue
            if binding["source"] != publication or binding["trade_hash"] != trade_hash:
                raise ValueError("Дневной расчёт относится к другому прогону")
            summary = binding["scopes"][scope]
            if any(Fraction(summary[k]) != Fraction(stats[k]) for k in ("spent_max", "rp")):
                raise ValueError("Дневные результаты расходятся с исходной карточкой")
            capital = Fraction(summary["capital"])
            first = summary["start_ms"] // DAY
            end = (summary["end_ms"] + DAY - 1) // DAY if summary["minutes"] else first
            bars: list[tuple[int, tuple[BarValues, ...]]] = []
            for block in _blocks(
                cat, "days", uid + "/" + scope, first // BLOCK_DAYS, (end - 1) // BLOCK_DAYS + 1
            ):
                for stamp, values in block["data"]:
                    if stamp != (first + len(bars)) * DAY or len(values) != len(METRICS):
                        raise ValueError("Нарушен календарь дневных данных")
                    # The native quote columns are relative to zero until peak funding is known.
                    for i in (METRICS.index("quote_total"), METRICS.index("quote_free")):
                        values[i] = [str(Fraction(x) + capital) for x in values[i]]
                    bars.append((stamp, tuple(tuple(v) for v in values)))
            if len(bars) != end - first:
                raise ValueError("Неполный дневной ряд")
            if manifest["identity"].get("tp_starts"):
                signals = next(cat.rows("tp", uid), None)
                if signals is None:
                    raise ValueError("Отсутствует проверенный журнал сигналов TP")
                summary["signals"] = signals
            if scope in manifest["identity"].get("daily_funding_scopes", {}).get(uid, []):
                summary["daily_funding"] = True
            return summary, bars
    return None
