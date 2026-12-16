"""Instrument the five pinned TP-only research executables for the published ten."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from scripts.research_accounting_output import require
from scripts.research_sweep import sha256, write_json

REPO = Path(__file__).resolve().parents[1]
CPP = REPO / "cpp/backtest"
# Git object ID of the common sweep.cpp ancestor.
BASE_BLOB = "31bb074a3af23e140b3a34270e98ab6eb65e4178"  # pragma: allowlist secret
HIST = Path("/opt/grid-runs/grid-ten-history-range-20261127-iRwpza9w")
CONTROL = HIST.parent / "grid-tp-only-coin-reentry95-20261127"
CONFLICT = re.compile(
    r"^<<<<<<< frozen\n(.*?)^\|\|\|\|\|\|\| base\n(.*?)^=======\n(.*?)^>>>>>>> observer\n",
    re.S | re.M,
)


def replace_once(text: str, old: str, new: str) -> str:
    require(text.count(old) == 1, f"unknown pinned C++ integration point: {old[:90]}")
    return text.replace(old, new, 1)


def instrument(source: Path, ancestor: Path) -> str:
    merge = subprocess.run(
        [
            "git",
            "merge-file",
            "-p",
            "--diff3",
            "-L",
            "frozen",
            "-L",
            "base",
            "-L",
            "observer",
            str(source),
            str(ancestor),
            str(CPP / "sweep.cpp"),
        ],
        capture_output=True,
        text=True,
    )
    require(
        0 < merge.returncode <= 127 and CONFLICT.search(merge.stdout) is not None,
        "unexpected merge failure",
    )
    frozen_tp = re.search(
        r"        if \(pair.metrics.buys != before_buys\) \{\n(.*?)        \}\n"
        r"        if \(pair.quantity.sign\(\) > 0 && !pair.sell_deferred",
        source.read_text(),
        re.S,
    )
    if not frozen_tp:
        raise ValueError("missing frozen individual TP policy")
    tp_body = frozen_tp[1]
    # A refused first lot has no fill. Its early return must also end the
    # event-observation snapshot established by the common engine.
    end_early = (
        "if (limit_orders && balance_enabled) balance_after_point();\n                return;"
    )

    def resolve(m: re.Match[str]) -> str:
        frozen, base, observer = m.groups()
        if not base and any(
            token in observer
            for token in (
                "accepted_sell_lots",
                "start_limit_scope(",
                "config.balance_report",
                'limit_orders = execution_model == "limit_orders_v1"',
            )
        ):
            return observer + frozen
        if (
            "invalid checkpoint position" in base
            and "invalid checkpoint SELL reservation" in observer
        ):
            return (
                frozen.replace(
                    "admission_enabled && last_bits",
                    "(admission_enabled || limit_accounting) && last_bits",
                )
                + observer[observer.index("        require(accepted_sell_lots") :]
            )
        if "cutoff_dirty" in base and frozen.startswith(base):
            return observer + frozen[len(base) :]
        if "half_percent" in base and frozen == base.replace("half_percent", "quarter_percent"):
            return observer.replace("half_percent", "quarter_percent")
        if "venue_cycles[venue].observe(" in base and "venue_exit_blocked(venue)" in observer:
            return replace_once(
                frozen,
                "!global_exit &&",
                "!global_exit && (!limit_orders || !venue_exit_blocked(venue)) &&",
            )
        if "const auto* prepared" in base and "balance_order_dirty" in observer:
            return frozen + "        pair.balance_order_dirty = true;\n"
        if (
            "place_buy_grid(pair, source, price, timestamp" in frozen
            and "balance_sell_event" in observer
        ):
            return (
                observer.splitlines(keepends=True)[0]
                + frozen
                + "            if (limit_orders && !exit_scope)\n"
                "                observe_profile_buy_order(pair, source, *current_mark,"
                " timestamp);\n"
            )
        if (
            "const bool seed = pair.started || !delay_first_entry" in frozen
            and "seed_limit_price" in observer
        ):
            start = observer[: observer.index("        if (!pair.started")]
            start = re.sub(
                r"(?<=const auto set_sell_after_buy = \[&\] \{\n).*?"
                r"(?=            if \(limit_orders\) accept_individual_sell)",
                lambda _: tp_body,
                start,
                count=1,
                flags=re.S,
            )
            piece = replace_once(
                frozen, "            const auto price = Float32Price{bits}.exact();\n", ""
            )
            piece = replace_once(
                piece,
                "            const auto lots = seed ? source.rules.minimum(coefficient,",
                "            const auto observed = Float32Price{bits}.exact();\n"
                "            const auto price = seed ? seed_limit_price(source, observed)"
                " : observed;\n"
                "            const auto seed_cost = seed ? seed_coefficient(source, price,"
                " coefficient) : coefficient;\n"
                "            const auto lots = seed ? source.rules.minimum(seed_cost,",
            )
            piece = piece.replace(
                "cap_first_lot && coefficient * lots", "cap_first_lot && seed_cost * lots"
            )
            piece = replace_once(piece, "return;", end_early)
            return start + replace_once(
                piece,
                "            if (seed) fill(pair, source, timestamp, true, price, lots,"
                " coefficient);",
                "            if (seed) {\n"
                "                if (limit_orders && balance_enabled)\n"
                "                    balance_seed_order(pair, source, lots * seed_cost,"
                " coefficient, timestamp);\n"
                "                fill(pair, source, timestamp, true, price, lots, seed_cost);\n"
                "                if (limit_orders) set_sell_after_buy();\n"
                "            }\n"
                "            observe_profile_buy_order(pair, source, coefficient, timestamp);",
            )
        if (
            "source.first_lot_cost_limit" in frozen
            and "if (limit_orders) set_sell_after_buy();" in observer
        ):
            return (
                replace_once(frozen, "return;", end_early)
                + "            if (limit_orders) set_sell_after_buy();\n"
            )
        if tp_body in frozen and "!limit_orders && pair.metrics.buys" in observer:
            return observer.replace(
                "&& bits >= pair.sell_bits", "&& !pair.sell_deferred && bits >= pair.sell_bits"
            )
        if (
            "const auto timestamp =" in base
            and "price_phase" in frozen
            and "price_phase" in observer
        ):
            return frozen
        if "point(r.source" in base and "balance_sync_order" in observer:
            dispatch = observer[
                observer.index(
                    "                    if (limit_orders && balance_hourly) balance_consume_mark"
                ) : observer.index("                        point(r.source")
            ]
            return replace_once(
                frozen,
                "                    point(r.source",
                dispatch + "                        point(r.source",
            ) + (
                "                    if (balance_enabled) sync_profile_order(pairs[r.source],"
                " sources[r.source]);\n"
            )
        raise ValueError(f"Unrecognized change to frozen observer integration: {base[:140]}")

    code = CONFLICT.sub(resolve, merge.stdout)
    require(
        "<<<<<<<" not in code and "sync_profile_order(pairs[r.source]" in code, "unmerged strategy"
    )
    code = code.replace(
        "    bool low_before_high = false;\n    std::string id,", "    std::string id,", 1
    )
    first, last = code.index("    void prepare_limit_reentry("), code.index("    void close_scope(")
    require(
        first < last and "void sync_limit_reentry(" in code[first:last], "missing reentry callbacks"
    )
    code = code[:first] + '    #include "sweep_pinned_orders.inc"\n' + code[last:]
    code = replace_once(
        code,
        "if (limit_orders && balance_enabled) balance_order_event(pair, source, coefficient,"
        " timestamp);",
        "observe_profile_buy_order(pair, source, coefficient, timestamp);",
    )
    # The published profiles have immediate coin TP and no forced exits.
    # Other archived experiments with different timing or forced sales need their own model.
    code = replace_once(
        code,
        "if (configurations.back().limit_orders) configurations.back().require_current_quotes"
        " = true;",
        "if (configurations.back().limit_orders) {\n"
        "            require(!defer_coin_sell_after_buy && !maintenance.old_loss_exit &&"
        " !monthly_guard.aged_exit,\n"
        '                    "incompatible sale policy for pinned LIMIT replay");\n'
        "            configurations.back().require_current_quotes = true;\n        }",
    )
    code = code.replace(
        "balance_sync_order(pairs[i], sources[i]);", "sync_profile_order(pairs[i], sources[i]);"
    )
    marker = "            auto moved = source.rules.round(pair.anchor * stale_first_buy_factor);"
    require(code.count(marker) == 1, "unknown delayed-entry repricing path")
    code = code.replace(marker, "            pair.balance_order_dirty = true;\n" + marker)
    return code


def build_one(
    out: Path, ancestor: Path, name: str, old_file: Path, parent: Path, expected: str
) -> dict[str, Any]:
    require(sha256(old_file) == expected, "changed frozen C++ source")
    target = out / name
    target.mkdir(exist_ok=True)
    patched = target / "sweep.cpp"
    patched.write_text(instrument(old_file, ancestor))
    original = parent / "build"
    src = parent / "code/cpp/backtest"
    flags = dict(
        line.split(" = ", 1)
        for line in (original / "CMakeFiles/grid_research.dir/flags.make").read_text().splitlines()
        if " = " in line
    )
    args = [
        "/usr/bin/c++",
        *shlex.split(flags["CXX_DEFINES"]),
        *shlex.split(flags["CXX_INCLUDES"]),
        *shlex.split(flags["CXX_FLAGS"]),
        "-iquote",
        str(src),
        "-iquote",
        str(CPP),
    ]
    with (target / "build.log").open("w") as log:
        for item in (patched, CPP / "study.cpp"):
            subprocess.run(
                [*args, "-c", str(item), "-o", str(target / (item.name + ".o"))],
                check=True,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        objects = [
            target / f.name if f.name in ("study.cpp.o", "sweep.cpp.o") else f
            for f in sorted((original / "CMakeFiles/grid_research.dir").glob("*.cpp.o"))
        ]
        exe = target / "grid_backtest"
        subprocess.run(
            [
                "/usr/bin/c++",
                "-O3",
                "-DNDEBUG",
                str(original / "CMakeFiles/grid_backtest.dir/main.cpp.o"),
                "-o",
                str(exe),
                *map(str, objects),
                "-lcrypto",
                "-pthread",
            ],
            check=True,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    return {
        "binary": str(exe),
        "binary_sha256": sha256(exe),
        "execution_models": ["legacy", "limit_orders_v1"],
        "include_sha256": {p.name: sha256(p) for p in sorted(CPP.glob("sweep_*.inc"))},
        "parent_sweep_sha256": expected,
        "sweep_sha256": sha256(patched),
        "objects_sha256": {str(p): sha256(p) for p in objects},
    }


def build(out: Path, matrix_binary: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    ancestor = out / "baseline-sweep.cpp"
    ancestor.write_bytes(subprocess.check_output(["git", "cat-file", "blob", BASE_BLOB], cwd=REPO))
    records = json.loads((HIST / "builds/receipt.json").read_bytes())
    inputs = [
        (
            r["binary_sha256"],
            Path(r["binary"]).parent / "sweep.cpp",
            Path(r["old_binary"]).parents[1],
            r["sweep_sha256"],
        )
        for r in records
    ]
    orig = CONTROL / "code/cpp/backtest/sweep.cpp"
    inputs.append((sha256(CONTROL / "build/grid_backtest"), orig, CONTROL, sha256(orig)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        builds = list(pool.map(lambda a: build_one(out, ancestor, a[0], a[1], a[2], a[3]), inputs))
    matrix_copy = out / "matrix-grid_backtest"
    shutil.copy2(matrix_binary, matrix_copy)
    write_json(
        out / "builds.json",
        {
            **{a[0]: b for a, b in zip(inputs, builds, strict=True)},
            "matrix": {"binary": str(matrix_copy), "binary_sha256": sha256(matrix_copy)},
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("matrix_binary", type=Path)
    args = parser.parse_args()
    build(args.output.resolve(), args.matrix_binary.resolve())
