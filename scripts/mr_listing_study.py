"""Frozen P12 listing experiment. Each wave is an independent, publishable GRID study."""

from __future__ import annotations

import fcntl
import hashlib
import shutil
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path

from scripts import delist_storage, rename_calendar
from scripts import mr_density as density
from scripts import mr_inputs as inputs
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_study import Row
from scripts.research_accounting_output import require

# Compare the narrowest and widest ladders before the intermediate range.
# Allocate IDs by ceiling, independently of execution order and eventual returns.
CEILINGS = (5, 9, 7)
WIDE_WAVE = 4
SPLIT_WAVES = {5: 10, 6: 5, 7: 1}
PATH_WAVE = 8
TOP_WAVE = 9
TOP_CURVES = ("log", "rank")
FAST_WAVE = 10
FAST_CURVES = ("rank2", "rank3", "rank4", "rank5")
TOP_EXPONENT = {"rank": 1, **{key: n for n, key in enumerate(FAST_CURVES, 2)}}
FLOOR_WAVE = 11
FLOOR_CURVES = ("rank3clip4", "rank3min4", "rank4min4", "rank34min4")
DENSITY_WAVE = 12
MIN4_CURVES = (*FLOOR_CURVES, "density4")
TOP_WAVES = {
    TOP_WAVE: (TOP_CURVES, 1),
    FAST_WAVE: (FAST_CURVES, 3),
    FLOOR_WAVE: (("rank3", *FLOOR_CURVES), 7),  # T07 reruns T04 as a within-wave control.
    DENSITY_WAVE: (("density4",), 12),
}
# Frozen by mr_path_design on the C/W/V archive before the first path replay.
PATH_DESIGN = (
    (50, 1),
    (50, 2),
    (50, 3),
    (50, 4),
    (30, 2),
    (20, 2),
    (9, 2),
    (15, 1),
    (9, 4),
    (9, 1),
)
SPLIT_QUEUE = "grid-listing-split-queue-v1"
SPLIT_BASE = dict(ceiling=50, source="eqb", rating="base", smooth=True)
SEATS = (1, 20, 30)
BUY_MODES = {-1: "min", 0: "av00", 1: "av01", 2: "av02"}
# Prior 10/11-case listing wave peaks scaled to 12 reached 24.37 GiB.
# Include temporary space above that estimate, separate from the runtime floor.
SPLIT_HEADROOM = delist_storage.RESERVE + 26 * 2**30


def rp_summary(data: dict[tuple[str, str], Row], wave: int = WIDE_WAVE) -> list[str]:
    """Compare exact positive-close ratios across both starts and both price orders."""
    lines = [
        "## Цель · среднемесячный RP к пику spent не ниже 10% в каждом сценарии",
        "",
        "Сумма прибыльных закрытий после комиссий делится на число месяцев "
        "и максимальный одновременный spent портфеля за всё окно. "
        "При нулевом пике оценка отсутствует. Порог проверяется до округления.",
        "",
        "| Вариант | " + " | ".join(PERIODS) + " | Минимум | Цель |",
        "|---|" + "---:|" * len(PERIODS) + "---:|---|",
    ]
    for cid in settings(wave):
        rates = [data[cid, p]["monthly_realized_profit_pct_of_peak_spent"] for p in PERIODS]
        worst = None if None in rates else min(map(Fraction, rates))
        cells = ["—" if x is None else f"{float(Fraction(x)):.3f}%" for x in [*rates, worst]]
        passed = "да" if worst is not None and worst >= 10 else "нет"
        lines.append(f"| {cid} | " + " | ".join(cells) + f" | {passed} |")
    return [*lines, "", "## Дополнительные показатели по сценариям", ""]


def allowed_steps(ceiling: int) -> range:
    if ceiling == 30:
        return range(5, 31, 5)
    if ceiling == 50:
        return range(10, 51, 10)
    require(ceiling in (3, *CEILINGS), "unknown listing scale")
    return range(3, ceiling + 1)


def policy_steps(policy: Row) -> range:
    """Resolve BUY steps from the full policy. Several curves share the same ceiling."""
    if "path_power_v1" in policy or "top_rank_v1" in policy:
        waves = tuple(TOP_WAVES) if "top_rank_v1" in policy else (PATH_WAVE,)
        require(
            any(
                inputs.canonical(policy) in map(inputs.canonical, settings(n).values())
                for n in waves
            ),
            "invalid path scale",
        )
        minimum = 4 if policy.get("top_rank_v1", {}).get("curve") in MIN4_CURVES else 3
        return range(minimum, int(policy.get("path_power_v1", {}).get("max_pct", 50)) + 1)
    if "split_v1" not in policy:
        return allowed_steps(policy["ceiling"])
    split = policy["split_v1"]
    require(
        isinstance(split, dict)
        and split.keys() == {"buy_increment", "av_tenths", "venue_seats"}
        and all(type(x) is int for x in split.values())
        and split["buy_increment"] in SPLIT_WAVES.values()
        and split["av_tenths"] in BUY_MODES
        and split["venue_seats"] in SEATS
        and inputs.canonical(policy) == inputs.canonical(dict(SPLIT_BASE, split_v1=split)),
        "invalid split listing policy",
    )
    width = split["buy_increment"]
    return range(max(3, width), 51, width)


def settings(wave: int) -> dict[str, Row]:
    """Keep the original listing and wide experiments immutable."""
    if type(wave) is int and wave in TOP_WAVES:
        curves, offset = TOP_WAVES[wave]
        return {
            f"P12-T{index:02d}-top-{curve}-buy"
            f"{4 if curve in MIN4_CURVES else 3}to50-s20-min-sell3to9": dict(
                SPLIT_BASE,
                split_v1=dict(buy_increment=1, av_tenths=-1, venue_seats=20),
                top_rank_v1=dict(curve=curve),
            )
            for index, curve in enumerate(curves, offset)
        }
    if type(wave) is int and wave == PATH_WAVE:
        return {
            f"P12-L{index:02d}-Q{exponent}-buy3to{cap}-s20-min-sell3to9": dict(
                SPLIT_BASE,
                split_v1=dict(buy_increment=1, av_tenths=-1, venue_seats=20),
                path_power_v1=dict(max_pct=cap, exponent=exponent),
            )
            for index, (cap, exponent) in enumerate(PATH_DESIGN, 1)
        }
    if type(wave) is int and wave in SPLIT_WAVES:
        width = SPLIT_WAVES[wave]
        cases: dict[str, Row] = {}
        for seats in SEATS:
            for av, label in BUY_MODES.items():
                index = (wave - WIDE_WAVE - 1) * 12 + len(cases) + 1
                name = f"P12-V{index:02d}-buy{max(3, width)}to50-s{seats}-{label}-sell3to9"
                split = dict(buy_increment=width, av_tenths=av, venue_seats=seats)
                cases[name] = dict(SPLIT_BASE, split_v1=split)
        return cases
    if type(wave) is int and wave == WIDE_WAVE:
        controls = {
            cid: policy
            for cid, policy in settings(1).items()
            if cid.split("-")[1] in ("C00", "C02", "C04", "C21")
        }
        cases = controls.copy()
        for cid, policy in controls.items():
            if policy["ceiling"] == 3:
                continue
            for cap in (30, 50):
                index = len(cases) - len(controls) + 1
                floor = allowed_steps(cap).start
                name = f"P12-W{index:02d}-{cid.split('-')[1]}-buy{floor}to{cap}-sell8"
                cases[name] = dict(policy, ceiling=cap)
        require(len(cases) == 10, "missing wide listing control")
        return cases
    require(type(wave) is int and 1 <= wave <= len(CEILINGS), "unknown listing wave")
    ceiling = CEILINGS[wave - 1]
    block = (ceiling - 5) // 2
    result: dict[str, Row] = {}

    def add(i: int, limit: int, source: str, rating: str, *, smooth: bool = True) -> None:
        name = f"P12-C{i:02d}-buy{limit}-{source}-{rating.replace('_', '-')}-sell8"
        result[name if smooth else name + "-raw"] = dict(
            ceiling=limit, source=source, rating=rating, smooth=smooth
        )

    if wave == 1:
        add(0, 3, "usdt", "base")
    for i, rating in enumerate(("base", "sqrt_eqb", "eqb", "sqrt_usdt", "usdt")):
        offset = 1 + 6 * block + 2 * i if i < 3 else 20 + 4 * block + 2 * (i - 3)
        for index, source in enumerate(("usdt", "eqb")):
            add(offset + index, ceiling, source, rating)
    if ceiling == 9:
        add(19, 9, "eqb", "eqb", smooth=False)
    return result


def counts() -> Row:
    from scripts.mr_listing_counts import verify

    receipt = verify()
    return {k: receipt[k] for k in ("path", "sha256")}


def step_totals(selection: Row, policy: Row | int) -> Row:
    """Hourly memberships and planning attempts have different denominators."""
    allowed = allowed_steps(policy) if isinstance(policy, int) else policy_steps(policy)
    ceiling = policy if isinstance(policy, int) else policy["ceiling"]
    totals = {}
    for field in ("selected_by_step", "planned_by_step"):
        items = selection[field]
        require(
            isinstance(items, list)
            and len(items) == (51 if ceiling > 10 else 11)
            and all(type(n) is int and n >= 0 for n in items),
            "invalid listing counters",
        )
        totals[field] = {str(i): n for i, n in enumerate(items) if n}
        require(all(int(i) in allowed for i in totals[field]), "off-scale BUY")
    return totals


def metadata(wave: int, binding: str, sidecar: Row) -> Row:
    return dict(
        density.CURRENT_LISTINGS,
        schema=density.LISTING_STUDY,
        wave=wave,
        queue_sha256=binding,
        usdt_counts_v1=sidecar,
    )


def packet(base: Row, root: Path, name: str, meta: Row) -> Row:
    from scripts.mr_listing_counts import CACHE, COUNTS_SHA256

    sidecar = dict(path=str(CACHE / "counts.bin"), sha256=COUNTS_SHA256)
    control = base["configurations"][0]
    require(
        meta == metadata(meta["wave"], meta["queue_sha256"], sidecar)
        and name[:7] in PERIODS
        and base["all_quote_listings_v1"] is True
        and base["minute_balances_v1"] is True
        and control["tp_pct"] == "8.0"
        and control["mr_v1"]["local_tp"] == "fixed"
        and control["portfolio_selection_v1"]["top_k"] == 220,
        "invalid listing control",
    )
    configs = [
        dict(control, id=cid, mr_v1=dict(control["mr_v1"], listing_study_v1=policy))
        for cid, policy in settings(meta["wave"]).items()
    ]
    result = dict(
        base,
        configurations=configs,
        usdt_counts_v1=sidecar,
        threads=min(len(configs), 10 if name.startswith("24-") else 6),
        audit_threads=8,
        output_dir=str(root / "runs" / name / "engine"),
    )
    if meta["wave"] in (FLOOR_WAVE, DENSITY_WAVE):
        from scripts.price_anomalies import load

        result["price_anomalies_v1"] = load()
    return result


def _schedule(*, split: bool = False) -> Row:
    return dict(
        schema=SPLIT_QUEUE if split else "grid-listing-queue-v1",
        usdt_counts_v1=counts(),
        periods=list(PERIODS),
        waves=[settings(n) for n in (SPLIT_WAVES if split else range(1, len(CEILINGS) + 1))],
    )


def _child(queue: Path, wave: int) -> Path:
    return queue.with_name(f"{queue.name}-w{wave}")


def plan(queue: Path, binary: Path, *, split: bool = False) -> None:
    schedule = _schedule(split=split)
    for wave, _ in enumerate(schedule["waves"], 1):
        target = _child(queue, wave)
        require(not target.is_symlink() and not target.exists(), "listing wave already exists")
    queue.mkdir(mode=0o700)
    inputs.write(queue / "listing-queue.json", schedule)
    inputs.snapshot_study(queue, binary)


def _verify_wave(root: Path, expected: int) -> None:
    status = run.read_json(root / "status.json")
    minute = run.read_json(root / "minutes-verified.json")
    asset = run.read_json(root / "assets-verified.json")
    require(
        status["status"] == "COMPLETE"
        and status["completed"] == status["total"] == minute["cases"] == expected
        and minute["results_sha256"] == status["results_sha256"] == asset["source"]
        and minute["study_sha256"] == status["study_sha256"]
        and asset["packets"].keys() == status["packet_hashes"].keys()
        and len(asset["packets"]) == minute["packets"] == len(PERIODS)
        and (root / "handoff.json").is_file()
        and run.read_json(root / "publication/status.json")["status"] == "PUBLISHED",
        "incomplete listing wave",
    )


def execute(queue: Path) -> None:
    binding = run.sha256(queue / "pinned.sha256")
    saved = run.read_json(queue / "listing-queue.json")
    split = saved.get("schema") == SPLIT_QUEUE
    schedule = _schedule(split=split)
    require(inputs.canonical(schedule) == inputs.canonical(saved), "changed listing matrix")
    roots: list[Path] = []
    completed = 0
    total = len(PERIODS) * sum(map(len, schedule["waves"]))
    for wave, cases in enumerate(schedule["waves"], 1):
        root = _child(queue, wave)
        progress = dict(wave=wave, root=str(root), completed=completed, total=total)
        status = queue / "progress.json"
        inputs.write(status, dict(progress, status="PREPARING"))
        study_wave = wave + WIDE_WAVE if split else wave
        meta = metadata(study_wave, binding, schedule["usdt_counts_v1"])
        require(not root.is_symlink(), "unexpected listing wave link")
        if root.exists() and not (root / "pinned.sha256").exists():
            require(
                run.read_json(root / "preparation.json") == {"queue_sha256": binding}
                and not (root / "runs").exists()
                and not (root / "study.json").exists(),
                "incomplete listing study with unknown owner",
            )
            root.rename(queue / f"preparation-w{wave}-{time.time_ns()}")
        if split and not (root / "runs").exists():
            free = shutil.disk_usage(queue).free
            require(
                free >= SPLIT_HEADROOM,
                f"listing wave {wave} needs {SPLIT_HEADROOM / 2**30:g} GiB free "
                f"including reserve, found {free / 2**30:.2f} GiB",
            )
        if not root.exists():
            density.prepare_wave(root, queue / "grid_backtest", meta, rename_calendar.CACHE)
        require(run.read_json(root / "adaptive.json") == meta, "different listing queue")
        inputs.write(status, dict(progress, status="RUNNING"))
        # The study launcher also checks completed studies without replaying them.
        with (root / "run.log").open("ab", buffering=0) as log:
            subprocess.run([root / "launch"], stdout=log, stderr=subprocess.STDOUT, check=True)
        size = len(cases) * len(PERIODS)
        _verify_wave(root, size)
        roots.append(root)
        completed += size
        progress.update(completed=completed)
        if split:
            # Each child writes its own report. The original cross-wave
            # analysis assumes matched C-series controls absent in this matrix.
            inputs.write(status, dict(progress, status="PUBLISHED"))
            continue
        inputs.write(status, dict(progress, status="ANALYZING"))
        out = queue / "analysis"
        subprocess.run(
            [sys.executable, "-uB", "-m", "scripts.mr_listing_analysis", "--out", out, *roots],
            check=True,
        )
        for suffix in ("json", "md"):
            require((out / f"wave-{wave}.{suffix}").is_file(), "missing listing analysis")
    inputs.write(queue / "progress.json", dict(status="COMPLETE", completed=completed, total=total))


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--split":
        plan(Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve(strict=True), split=True)
        sys.exit(0)
    variants = {
        "--wide": WIDE_WAVE,
        "--path": PATH_WAVE,
        "--top": TOP_WAVE,
        "--fast-rank": FAST_WAVE,
        "--floor4": FLOOR_WAVE,
        "--density4": DENSITY_WAVE,
    }
    if len(sys.argv) == 4 and sys.argv[1] in variants:
        wave_id = variants[sys.argv[1]]
        if wave_id == PATH_WAVE or wave_id in TOP_WAVES:
            # Same four windows. Scale the ten-case packet budget by the planned size.
            budget = (26 * len(settings(wave_id)) + 9) // 10
            require(
                shutil.disk_usage(Path(sys.argv[2]).resolve().parent).free
                >= delist_storage.RESERVE + budget * 2**30,
                "insufficient space for path study",
            )
        binding = hashlib.sha256(inputs.canonical(settings(wave_id))).hexdigest()
        density.prepare_wave(
            Path(sys.argv[2]).resolve(),
            Path(sys.argv[3]).resolve(strict=True),
            metadata(wave_id, binding, counts()),
            rename_calendar.CACHE,
        )
        sys.exit(0)
    if len(sys.argv) != 3:
        sys.exit(
            "mr_listing_study [--split] NEW_QUEUE GRID_BACKTEST | --run QUEUE "
            "| --wide ROOT GRID_BACKTEST | --path ROOT GRID_BACKTEST | --top ROOT GRID_BACKTEST "
            "| --fast-rank ROOT GRID_BACKTEST | --floor4 ROOT GRID_BACKTEST "
            "| --density4 ROOT GRID_BACKTEST"
        )
    if sys.argv[1] == "--run":
        queue = Path(sys.argv[2]).resolve(strict=True)
        with (queue / "queue.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                execute(queue)
            except Exception as exc:
                path = queue / "progress.json"
                prev = run.read_json(path) if path.exists() else {}
                inputs.write(path, dict(prev, status="INTERRUPTED", error=repr(exc)))
                raise
    else:
        plan(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(strict=True))
