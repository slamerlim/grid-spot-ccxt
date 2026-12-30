"""Read verified MR archives without mutating their signed simulation results."""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.delist_storage import packet_files
from scripts.mr_inputs import write
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified

Row = dict[str, Any]


def episodes(events: list[Row], result: Row) -> Row:
    groups: dict[str, Row] = {}
    for scope in ("global", "venue"):
        rows = [e for e in events if (e["scope"] == "total") == (scope == "global")]
        remaining = sum(e["remaining"] for e in rows)
        positions = sum(e["original"] for e in rows)
        spent = sum((F(e["remaining_spent"]) for e in rows), F())
        require(
            len(rows) == int(result[scope + "_tp_signals"])
            and all(0 <= e["remaining"] <= e["original"] for e in rows)
            and all(F(e["remaining_spent"]) >= 0 for e in rows)
            and (scope != "global" or spent <= F(result["spent"])),
            "unreconciled MR exit group",
        )
        groups[scope] = dict(
            signals=len(rows),
            completed=int(result[scope + "_tp_completed"]),
            positions=positions,
            remaining=remaining,
            remaining_pct=str(F(100 * remaining, positions)) if positions else None,
            spent=str(spent),
        )
    return groups


def review(root: Path) -> Row:
    from scripts.mr_signal_check import diagnose

    handoff = run.read_json(root / "handoff.json")
    status = run.read_json(verified(root / "status.json", handoff["status_sha256"]))
    require(status["status"] == "COMPLETE", "unfinished MR study")
    results = json.loads(verified(root / "results.json", status["results_sha256"]).read_bytes())
    require(len(results) == status["total"] == status["completed"], "incomplete MR results")
    packets: dict[str, dict[str, Row]] = defaultdict(dict)
    for row in results:
        name = row["packet"]
        require(Path(name).name == name and name in status["packet_hashes"], "wrong MR packet")
        packets[name][row["config_id"]] = row
    checks = diagnose(root, results)
    cases = []
    for name, configs in packets.items():
        with packet_files(root / "runs" / name, series=False) as folder:
            receipt = run.read_json(folder / "verified.json")
            summary = run.read_json(
                verified(folder / "engine/summary.json", receipt["summary_sha256"])
            )
            require(
                summary["binary_configurations"]["sha256"]
                == status["packet_hashes"][name]["configurations.bin"],
                "different MR archive",
            )
            for frame in engine_results(folder / "engine", summary):
                cid = frame["id"]
                row = configs.pop(cid)
                period = row["period"]
                stats = episodes(frame["aggregate_cycles"]["tp_exit_episodes_v1"], row)
                g, gb, v, vb = checks.pop((cid, period))
                stats["global"].update(high=g, below_close=gb)
                stats["venue"].update(high=v, below_close=vb)
                cases.append(dict(config_id=cid, period=period, **stats))
        require(not configs, "missing MR frames")
    require(not checks, "missing High observations")
    return dict(results_sha256=status["results_sha256"], scenarios=cases)


def render(doc: Row) -> str:
    rows = sorted(doc["scenarios"], key=lambda r: (r["config_id"], r["period"]))
    lines = [
        "# Подтверждения TP и остатки позиций",
        "",
        "При пересчёте по Close сохранён состав портфеля в момент сигнала на High. "
        "При пропуске оставлена исходная оценка. Минимум заявки приближённо проверен "
        "для всей позиции. Сценарии и окна пересекаются.",
        "",
        "Доля остатков рассчитана от числа исходных участий в выходах. "
        "Суммы приведены на конец окна. Переход с биржевого TP под глобальный "
        "может затронуть оба счётчика, поэтому их нельзя складывать. "
        "Открытый остаток сам по себе не показывает величину убытка.",
    ]
    for scope, title in (("global", "Глобальные TP"), ("venue", "Биржевые TP")):
        high = sum(r[scope]["high"] for r in rows)
        lost = sum(r[scope]["below_close"] for r in rows)
        lines += [
            "",
            "## " + title,
            "",
            f"На High зарегистрировано {high} сигналов. "
            f"Из них ниже порога по Close оказалось {lost}.",
            "",
            "| Вариант | Сценарий | Сигналы | Завершено | На High | "
            "Ниже цели по Close | Осталось / было | Доля, % | Остаток, USDT |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for case in rows:
            r = case[scope]
            pct = "—" if r["remaining_pct"] is None else f"{float(F(r['remaining_pct'])):.2f}"
            lines.append(
                f"| {case['config_id']} | {case['period']} | {r['signals']} | {r['completed']} "
                f"| {r['high']} | {r['below_close']} | {r['remaining']} / {r['positions']} "
                f"| {pct} | {float(F(r['spent'])):.2f} |".replace(".", ",")
            )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    folder, output = map(Path, sys.argv[1:])
    doc = review(folder)
    text = render(doc)
    write(output.with_suffix(".json"), doc)
    output.with_suffix(".md").write_text(text, encoding="utf8")
