"""Immutable daily supplements for individual records of the research gallery."""

from __future__ import annotations

from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts import research_sweep_matrix as matrix
from scripts.free_balance_layers import read_layers
from scripts.results_accounting import DAY, METRICS, RP_30D_FIELDS, BarValues, _blocks, verified
from scripts.results_viewer_jobs import DetailCatalog

SCHEMA = "grid-daily-balances-v1"
PROFIT_SCHEMA = "grid-realised-profit-v1"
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


def _archived_profit(root: Path, key: str) -> Row | None:
    """Historical packs stay immutable. Look up only the selected record and venue."""
    path = root / "realised-v1"
    if not (path / "manifest.json").is_file():
        return None
    doc = runner.read_json(path / "manifest.json")
    if doc["schema"] != PROFIT_SCHEMA:
        raise ValueError("Неизвестный формат дневной прибыли")
    for filename in ("details.sqlite", "details.bin"):
        verified(path / filename, doc["files"][filename])
    with closing(DetailCatalog(path)) as cat:
        if not cat.metadata("complete") or cat.metadata("identity") != doc["identity"]:
            raise ValueError("Публикация дневной прибыли не завершена")
        return next(cat.rows("profit", key), None)


def checked_profit(
    row: Row, source: str, trade_hash: str, first: int, end: int, expected: str
) -> list[Fraction]:
    if row["source"] != source or row["trade_hash"] != trade_hash:
        raise ValueError("Дневная прибыль относится к другому прогону")
    gains = [Fraction()] * (end - first)
    previous = first - 1
    for day, amount in row["days"]:
        gain = Fraction(amount)
        if type(day) is not int or not previous < day < end or gain <= 0:
            raise ValueError("Некорректный ряд прибыльных закрытий")
        gains[day - first] = gain
        previous = day
    if sum(gains) != Fraction(expected):
        raise ValueError("Дневная прибыль не совпадает с итогом прибыльных закрытий")
    return gains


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
        # A single study can span hundreds of packets. Use the checked index
        # to locate this UID before reading the (much larger) financial file.
        index = verified(folder / "details.sqlite", manifest["files"]["details.sqlite"])
        with closing(matrix._readonly(index)) as connection:
            if not connection.execute(
                "SELECT 1 FROM records WHERE kind='binding' AND scope=?", (uid,)
            ).fetchone():
                continue
        verified(folder / "details.bin", manifest["files"]["details.bin"])
        with closing(DetailCatalog(folder)) as cat:
            if not cat.metadata("complete") or cat.metadata("identity") != manifest["identity"]:
                raise ValueError("Дневная публикация не завершена")
            binding = next(cat.rows("binding", uid), None)
            if binding is None:
                raise ValueError("В дневной публикации отсутствует привязка к карточке")
            if binding["source"] != publication or binding["trade_hash"] != trade_hash:
                raise ValueError("Дневной расчёт относится к другому прогону")
            summary = binding["scopes"][scope]
            if any(Fraction(summary[k]) != Fraction(stats[k]) for k in ("spent_max", "rp")):
                raise ValueError("Дневные результаты расходятся с исходной карточкой")
            for key in ("minutes", *RP_30D_FIELDS):
                if key in summary and key in stats:
                    a, b = summary[key], stats[key]
                    if a != b and (a is None or b is None or Fraction(a) != Fraction(b)):
                        raise ValueError("Дневные показатели капитала расходятся с карточкой")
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
            if stats.get("profit_closed") is not None:
                key = uid + "/" + scope
                profit = next(cat.rows("profit", key), None) or _archived_profit(root, key)
                if profit is not None:
                    summary["daily_profit"] = checked_profit(
                        profit, publication, trade_hash, first, end, stats["profit_closed"]
                    )
            if manifest["identity"].get("tp_starts"):
                signals = next(cat.rows("tp", uid), None)
                if signals is None:
                    raise ValueError("Отсутствует проверенный журнал сигналов TP")
                summary["signals"] = signals
            if scope in manifest["identity"].get("daily_funding_scopes", {}).get(uid, []):
                summary["daily_funding"] = True
            key = uid + "/" + scope
            layers = next(cat.rows("free_summary", key), None)
            if layers is not None:
                layers["catalog"] = (folder, key, manifest["files"])
                summary["free_layers"] = layers
            elif (archive := root.parent / "free-balances").is_dir():
                try:
                    layers = read_layers(archive, uid, publication, trade_hash, scope)
                except (ValueError, OSError, TypeError, KeyError):
                    # The optional supplement cannot invalidate the original verified OHLC.
                    summary["free_layers"] = {"invalid": True}
                else:
                    if layers is not None:
                        summary["free_layers"] = layers
            return summary, bars
    return None
