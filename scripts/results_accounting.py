"""Read exact scope statistics and indexed OHLC blocks from a verified publication."""

from __future__ import annotations

import bisect
import hashlib
import os
from collections.abc import Iterator, Mapping
from contextlib import closing
from datetime import UTC, date, datetime
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as runner
from scripts import research_sweep_matrix as matrix
from scripts.realized_metrics import monthly_realized_pnl
from scripts.research_sweep_binary import FRAME_HEADER
from scripts.results_viewer_jobs import DetailCatalog, _ext

METRICS = (
    "equity",
    "rp",  # Legacy binary slot for signed realized PnL. Its position is immutable.
    "quote_total",
    "quote_free",
    "quote_used",
    "base_cost_total",
    "base_cost_free",
    "base_cost_used",
    "spent",
)
MONTH_FIELDS = (
    "start_ms",
    "end_ms",
    "complete_month",
    "total_pnl",
    "peak_spent",
    "spent",
    "fees",
    "realized_gross",
    "sharpe",
    "sortino",
    "sharpe_status",
    "sortino_status",
    "buy_count",
    "sell_count",
)
HOUR = 3_600_000
DAY = 24 * HOUR
BarValues = tuple[str, str, str, str]

PROFIT_BASES = {
    "profit_30d_pct_max": "spent_max",
    "profit_30d_pct_median": "spent_median",
    "profit_30d_pct_mean": "spent_mean",
}
PROFIT_FIELDS = ("profit_closed", "profit_30d", *PROFIT_BASES)
# Compact exact components shared by the gallery card and daily replay.
# Keep the denominator amounts, not six redundant percentages.
RP_30D_FIELDS = (
    "rp_30d",
    "spent_mean",
    "spent_median",
    "committed_mean",
    "committed_median",
    "committed_max",
)


def calendar_months(first: date, last: date) -> int:
    """Count the selected UTC calendar months, including months without fills."""
    if last < first:
        raise ValueError("Invalid research window")
    return (last.year - first.year) * 12 + last.month - first.month + 1


def window_months(start_ms: int, end_ms: int) -> int:
    """Accounting windows use an exclusive end, unlike the gallery date labels."""
    if end_ms <= start_ms:
        raise ValueError("Empty research window")
    return calendar_months(
        datetime.fromtimestamp(start_ms // 1000, UTC).date(),
        datetime.fromtimestamp((end_ms - 1) // 1000, UTC).date(),
    )


# Compatibility for readers of historical publications.
monthly_rp = monthly_realized_pnl


def annual_rp_per_month(scope: Mapping[str, Any], units: str = "pct") -> Fraction | None:
    """Mean of the twelve calendar months, as net quote profit or a share of peak spent."""
    peak = Fraction(scope["spent_max"])
    if peak < 0:
        raise ValueError("Negative peak spent")
    monthly = monthly_realized_pnl(scope, 12)
    if units == "usdt":
        return monthly
    if units != "pct":
        raise ValueError("Unknown display units")
    return 100 * monthly / peak if peak and monthly is not None else None


def profit_metrics(profit_closed: Fraction, scope: Mapping[str, Any]) -> dict[str, str | None]:
    """Scale the sum of positive net closures to 30 days and the three spent bases."""
    minutes = scope["minutes"]
    if (
        type(minutes) is not int
        or minutes < 0
        or profit_closed < 0
        or (not minutes and profit_closed)
    ):
        raise ValueError("Invalid closed profit or calendar duration")

    def encoded(value: Fraction) -> str:
        return f"{value.numerator}/{value.denominator}"

    monthly = profit_closed * 43_200 / minutes if minutes else None
    values: dict[str, str | None] = {
        "profit_closed": encoded(profit_closed),
        "profit_30d": encoded(monthly) if monthly is not None else None,
    }
    for name, base in PROFIT_BASES.items():
        spent = Fraction(scope[base]) if scope[base] is not None else None
        if spent is not None and spent < 0:
            raise ValueError("Negative spent in closed-profit scope")
        values[name] = encoded(monthly * 100 / spent) if monthly is not None and spent else None
    return values


def _blocks(cat: DetailCatalog, kind: str, scope: str, first: int, end: int) -> Iterator[Any]:
    boundary = cat.metadata("committed_bytes")
    # Consecutive opens, closes and reserves often encode identical fractions.
    decode = lru_cache(maxsize=1024)(_ext) if kind in ("hours", "days") else _ext
    for offset, size, checksum in cat.connection.execute(
        "SELECT offset,size,sha256 FROM records WHERE kind=? AND scope=? AND ordinal>=? "
        "AND ordinal<? ORDER BY ordinal",
        (kind, scope, first, end),
    ):
        if offset < 0 or offset + FRAME_HEADER.size + size > boundary:
            raise ValueError("invalid committed accounting frame")
        payload = matrix._read_payload(cat.handle, offset, size, checksum)
        raw = matrix._verified_payload_bytes(payload, checksum)
        data = msgpack.unpackb(raw, raw=False, ext_hook=decode)
        yield dict(zip(cat.fields[kind], data, strict=True))


def _file_version(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=512)
def _verified(path: Path, version: tuple[int, int, int, int, int], expected: str) -> None:
    if runner.sha256(path) != expected:
        raise ValueError(f"Accounting checksum mismatch: {path.name}")
    if _file_version(path) != version:
        raise ValueError(f"Accounting file changed during checksum: {path.name}")


def verified(path: Path, checksum: str) -> Path:
    _verified(path, _file_version(path), checksum)
    return path


def _shard(path: Path, descriptor: dict[str, Any]) -> Path:
    directory = path / str(descriptor["directory"])
    verified(directory / "details.sqlite", descriptor["index_sha256"])
    if (directory / "details.bin").stat().st_size != descriptor["bytes"]:
        raise ValueError("Accounting data size changed")
    return directory


class Publication:
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.root = self.path.parent
        self.manifest = runner.read_json(path)
        if (
            self.manifest.get("status") != "VERIFIED"
            or self.manifest.get("schema") != "grid-rp-publication-v1"
        ):
            raise ValueError("Требуется проверенная публикация результатов RP")
        self.sha256 = runner.sha256(self.path)
        source = verified(self.root / "configuration-ids.bin", self.manifest["ids_sha256"])
        groups = msgpack.unpackb(source.read_bytes(), raw=False)
        self.ordinals = {
            group: {cid: i for i, cid in enumerate(ids)} for group, ids in groups.items()
        }
        for group, ids in groups.items():
            if len(self.ordinals[group]) != len(ids) or not ids:
                raise ValueError("Repeated or empty accounting configuration roster")

    def _parts(self, group: str, period: str, order: str) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self.manifest["scenarios"][f"{group}/{period}/{order}"])

    def _locate(self, group: str, period: str, order: str, cid: str) -> tuple[Path, int]:
        ordinal = self.ordinals[group][cid]
        parts = self._parts(group, period, order)
        i = bisect.bisect_right(parts, ordinal, key=lambda r: r["first"]) - 1
        if i < 0 or not parts[i]["first"] <= ordinal < parts[i]["end"]:
            raise ValueError("Accounting index configuration is outside published range")
        return _shard(self.root, parts[i]), ordinal

    def rows(self, group: str, period: str, order: str, scope: str) -> Iterator[dict[str, Any]]:
        for part in self._parts(group, period, order):
            with closing(DetailCatalog(_shard(self.root, part))) as cat:
                for page in _blocks(cat, "table", scope, part["first"], part["end"]):
                    for values in page["rows"]:
                        yield dict(zip(page["fields"], values, strict=True))

    def row(
        self, group: str, period: str, order: str, scope: str, config_id: str
    ) -> dict[str, Any]:
        path, ordinal = self._locate(group, period, order, config_id)
        with closing(DetailCatalog(path)) as cat:
            (start,) = cat.connection.execute(
                "SELECT max(ordinal) FROM records WHERE kind='table' AND scope=? AND ordinal<=?",
                (scope, ordinal),
            ).fetchone()
            (page,) = _blocks(cat, "table", scope, start, start + 1)
            row = dict(zip(page["fields"], page["rows"][ordinal - start], strict=True))
            if row["config_id"] != config_id:
                raise ValueError("Financial table points to a different configuration")
            return row

    def months(
        self, group: str, period: str, order: str, scope: str, config_id: str
    ) -> Iterator[dict[str, Any]]:
        from datetime import UTC, datetime

        path, ordinal = self._locate(group, period, order, config_id)
        with closing(DetailCatalog(path)) as cat:
            (item,) = _blocks(cat, "months", "total", ordinal, ordinal + 1)
            for values in item["scopes"][scope]:
                row = dict(zip(MONTH_FIELDS, values, strict=True))
                row["month"] = datetime.fromtimestamp(row["start_ms"] // 1000, tz=UTC).strftime(
                    "%Y-%m"
                )
                yield row

    def shortlist_report(self, period: str, scope: str) -> dict[str, Any]:
        """Project the ten retained parameter sets using only this publication's finances."""
        from scripts.build_results_shortlist import MONTHS, score

        parameters = msgpack.unpackb(
            verified(
                self.root / "shortlist-parameters.bin", self.manifest["shortlist_parameters_sha256"]
            ).read_bytes(),
            raw=False,
        )
        ids = list(self.ordinals["shortlist"])
        if [c["id"] for c in parameters] != ids:
            raise ValueError("Shortlist parameters differ from the replay roster")
        profiles = []
        for cfg in parameters:
            cid = cfg["id"]
            track: list[tuple[Fraction, Fraction]] = []
            monthly: dict[str, Any] = {}
            overall: dict[str, Any] = {}
            bindings: dict[str, Any] = {}
            for order in ("olhc", "ohlc"):
                annual = list(self.months("shortlist", "overall", order, "total", cid))
                if tuple(m["month"] for m in annual) != MONTHS or not all(
                    m["complete_month"] for m in annual
                ):
                    raise ValueError("Incomplete ranking calendar for LIMIT replay")
                track.extend((Fraction(m["total_pnl"]), Fraction(m["peak_spent"])) for m in annual)
                months = (
                    annual
                    if (period, scope) == ("overall", "total")
                    else self.months("shortlist", period, order, scope, cid)
                )
                monthly[order] = []
                for m in months:
                    peak = Fraction(m["peak_spent"])
                    monthly[order].append(
                        dict(
                            m,
                            net_usdt=m["total_pnl"],
                            peak_spent_usdt=m["peak_spent"],
                            return_pct=str(100 * Fraction(m["total_pnl"]) / peak) if peak else None,
                        )
                    )
                row = self.row("shortlist", period, order, scope, cid)
                overall[order] = dict(row, peak_spent=row["spent_max"])
                bindings[order] = {"trade_hash": row["trade_hash"]}
            profiles.append(
                dict(
                    id=cid,
                    parameters=cfg,
                    monthly={scope: monthly},
                    overall={scope: overall},
                    bindings=bindings,
                    score=score(tuple(track)),
                )
            )
        profiles.sort(key=lambda r: r["id"])
        profiles.sort(key=lambda r: r["score"], reverse=True)
        for rank, profile in enumerate(profiles, 1):
            profile["rank"] = rank
        return {"rows": profiles, "control_id": self.manifest["control_id"]}

    def _series_dir(self, group: str, period: str, order: str, cid: str) -> Path | None:
        if group == "shortlist":
            if self.manifest.get("hourly_pending"):
                return None
            return self._locate(group, period, order, cid)[0]
        from scripts.results_accounting_jobs import completed

        return completed(self, period, order, cid)

    def has_bars(self, group: str, period: str, order: str, config_id: str) -> bool:
        return self._series_dir(group, period, order, config_id) is not None

    def bars(
        self,
        group: str,
        period: str,
        order: str,
        scope: str,
        config_id: str,
        metric: str,
        timeframe: str,
        start_ms: int,
        end_ms: int,
    ) -> Iterator[tuple[int, str, str, str, str]]:
        for stamp, (values,) in self.metric_bars(
            group, period, order, scope, config_id, (metric,), timeframe, start_ms, end_ms
        ):
            yield stamp, *values

    def metric_bars(
        self,
        group: str,
        period: str,
        order: str,
        scope: str,
        config_id: str,
        metrics: tuple[str, ...],
        timeframe: str,
        start_ms: int,
        end_ms: int,
    ) -> Iterator[tuple[int, tuple[BarValues, ...]]]:
        """Read the requested series together from each verified hourly block."""
        if (
            not metrics
            or any(m not in METRICS for m in metrics)
            or timeframe not in ("day", "hour")
            or start_ms >= end_ms
        ):
            raise ValueError("Invalid OHLC request")
        data_dir = self._series_dir(group, period, order, config_id)
        if data_dir is None:
            return
        capital = (
            Fraction(self.row(group, period, order, scope, config_id)["capital"])
            if any(m in ("quote_free", "quote_total") for m in metrics)
            else Fraction()
        )
        indices = [METRICS.index(m) for m in metrics]
        offsets = [capital if m in ("quote_free", "quote_total") else 0 for m in metrics]
        step = DAY if timeframe == "day" else HOUR
        first = start_ms // step * step
        previous: int | None = None
        candles: list[list[Fraction]] = []

        def values_at_close() -> tuple[BarValues, ...]:
            return tuple(
                (str(o + shift), str(h + shift), str(low + shift), str(c + shift))
                for (o, h, low, c), shift in zip(candles, offsets, strict=True)
            )

        with closing(DetailCatalog(data_dir)) as cat:
            for block in _blocks(
                cat, "hours", scope, first // (168 * HOUR), (end_ms - 1) // (168 * HOUR) + 1
            ):
                for t, values in block["data"]:
                    if not first <= t < end_ms:
                        continue
                    current = t // step * step
                    if current != previous:
                        if previous is not None:
                            yield previous, values_at_close()
                        previous = current
                        candles = [list(map(Fraction, values[i])) for i in indices]
                    else:
                        for candle, i in zip(candles, indices, strict=True):
                            h, low, c = map(Fraction, values[i][1:])
                            candle[1] = max(candle[1], h)
                            candle[2] = min(candle[2], low)
                            candle[3] = c
        if previous is not None:
            yield previous, values_at_close()


def open_publication(path: Path) -> Publication:
    expected = os.environ.get("GRID_RESULTS_ACCOUNTING_SHA256")
    if expected:
        verified(path, expected)
    return Publication(path)


@lru_cache(maxsize=512)
def _stored_base_free_peak(
    directory: Path, publication_sha: str, scope: str, start: int, end: int
) -> tuple[int, Fraction] | None:
    """First UTC hour attaining the exact peak, including within-hour order transitions."""
    if start >= end:
        return None
    first = start // HOUR
    last = (end - 1) // HOUR
    expected = first
    best = None
    metric = METRICS.index("base_cost_free")
    number = lru_cache(maxsize=1024)(Fraction)
    with closing(DetailCatalog(directory)) as cat:
        for block in _blocks(cat, "hours", scope, first // 168, last // 168 + 1):
            for timestamp, values in block["data"]:
                if timestamp != expected * HOUR or expected > last:
                    raise ValueError("Пропуск или повтор в часовой истории свободных монет")
                high = number(values[metric][1])
                if high < 0:
                    raise ValueError("Отрицательная стоимость свободных монет")
                if best is None or high > best[1]:
                    best = (timestamp, high)
                expected += 1
    if expected != last + 1:
        raise ValueError("Неполная часовая история свободных монет")
    return best


def base_free_peak(
    pub: Publication, group: str, period: str, order: str, scope: str, cid: str
) -> tuple[int, Fraction] | None:
    directory = pub._series_dir(group, period, order, cid)
    if directory is None:
        return None
    row = pub.row(group, period, order, scope, cid)
    return _stored_base_free_peak(directory, pub.sha256, scope, row["start_ms"], row["end_ms"])


def base_free_peaks(
    pub: Publication, period: str, order: str, scope: str
) -> dict[str, tuple[int, Fraction]]:
    return {
        cid: peak
        for cid in pub.ordinals["shortlist"]
        if (peak := base_free_peak(pub, "shortlist", period, order, scope, cid)) is not None
    }


def matrix_peak_jobs(pub: Publication, period: str, order: str) -> tuple[str, ...]:
    """Return the completed matrix replays whose catalogs supply the selected peaks."""
    from scripts import results_accounting_jobs as accounting_jobs
    from scripts import results_viewer_jobs as jobs

    root = Path(os.environ.get("GRID_DETAIL_ROOT", str(jobs.DEFAULT_ROOT)))
    ready: list[str] = []
    for status_file in (root / "jobs").glob("*/status.json"):
        state = jobs.status(status_file.parent)
        if (
            state.get("status") == "COMPLETE"
            and state.get("action") == accounting_jobs.ACTION
            and state.get("publication_sha256") == pub.sha256
            and state.get("period") == period
            and state.get("order") == order
        ):
            cid = state["config_id"]
            if accounting_jobs._job(pub, period, order, cid, root) != status_file.parent:
                raise ValueError("Идентификатор задачи не соответствует подробному расчёту")
            ready.append(cid)
    return tuple(sorted(ready))


def profit_stamp(publication_sha: str, group: str, period: str, order: str) -> int:
    from scripts.results_accounting_profit import profit_stamp as sidecar_stamp

    return sidecar_stamp(publication_sha, group, period, order)


def display_rows(
    pub: Publication, group: str, period: str, order: str, scope: str
) -> Iterator[dict[str, Any]]:
    rows = pub.rows(group, period, order, scope)
    if not profit_stamp(pub.sha256, group, period, order):
        yield from rows
        return
    from scripts.results_accounting_profit import ProfitArchive

    with ProfitArchive(pub, group, period, order) as archive:
        for row in rows:
            yield archive.enrich(row, scope)


def display_row(
    pub: Publication, group: str, period: str, order: str, scope: str, cid: str
) -> dict[str, Any]:
    row = pub.row(group, period, order, scope, cid)
    if "profit_closed" in row:
        return row
    if profit_stamp(pub.sha256, group, period, order):
        from scripts.results_accounting_profit import ProfitArchive

        with ProfitArchive(pub, group, period, order) as archive:
            row = archive.enrich(row, scope)
    if group == "matrix" and "profit_closed" not in row:
        from scripts import results_accounting_jobs as accounting_jobs
        from scripts import results_viewer_jobs as jobs

        root = Path(os.environ.get("GRID_DETAIL_ROOT", str(jobs.DEFAULT_ROOT)))
        job_id = key_digest(accounting_jobs.ACTION, pub.sha256, period, order, cid)
        if (jobs._job(root, job_id) / "status.json").is_file():
            directory = accounting_jobs.completed(pub, period, order, cid)
            if directory is not None:
                index = pub.ordinals["matrix"][cid]
                with closing(DetailCatalog(directory)) as catalog:
                    (page,) = _blocks(catalog, "table", scope, index, index + 1)
                    (record,) = page["rows"]
                detail = dict(zip(page["fields"], record, strict=True))
                if any(detail[k] != value for k, value in row.items()):
                    raise ValueError("Финансовая строка подробного расчёта расходится с исходной")
                # Earlier detail jobs kept the native frame, including both sides of closed PnL.
                # It is already a single configuration bound to this job and trade history.
                if (
                    "profit_closed" not in detail
                    and (directory.parent / "execution.json").is_file()
                ):
                    from scripts.research_accounting_output import financial_rows
                    from scripts.research_sweep_binary import engine_results

                    attempt = directory.parent
                    execution = runner.read_json(attempt / "execution.json")
                    if execution["binary_sha256"] != pub.manifest["matrix_binary"]["binary_sha256"]:
                        raise ValueError(
                            "Исполняемый файл подробного расчёта расходится с исходным"
                        )
                    engine = attempt / "engine"
                    summary = runner.read_json(
                        verified(engine / "summary.json", execution["summary_sha256"])
                    )
                    (native,) = engine_results(engine, summary)
                    if native["id"] != cid or native["trade_hash"] != row["trade_hash"]:
                        raise ValueError("Сделки подробного расчёта расходятся с исходными")
                    recovered: dict[str, Any] = financial_rows(native)[0][scope]
                    if any(recovered[k] != value for k, value in detail.items()):
                        raise ValueError(
                            "Данные закрытий расходятся с проверенной финансовой строкой"
                        )
                    return recovered
                return detail
    return row


def shard_descriptor(directory: Path, root: Path, first: int, end: int) -> dict[str, Any]:
    return dict(
        directory=str(directory.relative_to(root)),
        first=first,
        end=end,
        bytes=(directory / "details.bin").stat().st_size,
        data_sha256=runner.sha256(directory / "details.bin"),
        index_sha256=runner.sha256(directory / "details.sqlite"),
    )


def key_digest(*fields: str) -> str:
    return hashlib.sha256(msgpack.packb(fields, use_bin_type=True)).hexdigest()
