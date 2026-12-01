# Causal GRID portfolio selection, research v1

This increment adds an isolated C++ experiment over the accepted 109 USDT
exchange/pair histories and 92 base tickers. It leaves the current restoration
job, previous results, source files, live strategy and exchange transport alone.
The command refuses heavy work until the existing closure-profit job reports
`VERIFIED`, then takes the existing research lock. Preparation can freeze small
metadata while that job runs; it does not scan candle contents.

The experiment is a capacity study. No starting deposit is supplied and no live
risk limit is recommended. It measures how much separately held venue capital
the selected trajectories would have required. That retrospective amount must
not be described as a funded replay with a predetermined wallet constraint.

## Frozen comparison

The baseline is the exact published LIMIT control from
`/opt/grid-runs/grid-rp-accounting-limit-20261130-Dj662h82/`:

- Geometric step 10%, depth 50%, ordinary coin TP 2.5%, venue TP 11.5%, global
  TP 7.5%, reduced to 7.375% after 180 days of its cycle.
- First entry and reentry after an aggregate exit wait below the anchor; no
  immediate seed is added. Preserve the saved 70-day/15.75% initial-entry rule,
  its 4% special TP, entry-sampled 30-day first-coin-TP restriction and the
  six-day late-third-BUY rule with its 21-day pause.
- BUY size is the actual minimum allowed by the saved pair rules at that price,
  including amount-step rounding. It is not a universal 5 USDT order. Fees are
  the existing assumed 0.2% in USDT on each side. Only pair, venue or global TP
  can close a position; rank changes and EOF cannot force a sale.

There are six top sizes, `K = 5, 10, 20, 40, 80, 92`, two scores and three
spacing policies. These 36 configurations run on both original windows and both
`OHLC`/`OLHC` paths: 144 selection trajectories, plus four unchanged controls.
The year is `[2025-11-01, 2026-11-01)` UTC. The full-history window is
`[1656936300000, 1794841500000)` Unix milliseconds. Each window starts separately;
positions carry continuously within it.

The launcher runs the four controls first and compares their trade hashes,
exact PnL, remaining acquisition cost, peak acquisition cost, fees, fill counts,
realized/unrealized results and ending positions against the published parent.
It refuses the selection matrix on a mismatch. The original control ID is
retained because it participates in trade hashes. Detailed chart-dependent
statistics are not part of this equivalence assertion; controls and candidates
use the new run's same monthly reporting convention.

## Selection and allocation

Decisions occur at UTC hour boundaries and use completed observations strictly
before the boundary. No full-history volatility, future listings or future
strategy profit enters a ranking. A cache may contain later hours, but the
reader cannot return them for an earlier decision.

`E` counts observed venues containing an asset and `P` counts observed
exchange/pair listings containing it as either base or quote over the preceding
30 days. `W = E × P`. The observation roster is deliberately broader than the
109 trading histories: among seven named venues, select archive filenames
whose base or quote is one of the 92 traded base tickers. Freeze that roster
before replay. Filename/ticker identity is an explicit assumption, not proof of
historical spot listings; distinct assets sharing a ticker require an explicit
identity mapping. Non-USDT observation sources never become trading candidates.

Hourly close features are seven-day return volatility `sigma7`, seven-day
directionality `T7 = |sum(r)| / sum(|r|)` and 30-day close drawdown `DD30`.
Seven-day features require 168 consecutive hourly returns / 169 closes; the
drawdown window requires 720 closes. Missing or invalid observations remain
missing. A market without sufficient causal features cannot get an invented
score. Invalid topology-only records are counted and skipped; invalid trading
records stop feature preparation.

- `sigma`: `S0 = sigma7`.
- `protected`: `S1 = sigma7 × (1 − T7) / (1 + DD30 / max(sigma7, 1e-8))`.
- `fixed`: retain the baseline 10% spacing on the same ranked top.
- `raw`: allocate relative ceilings using `w = W`.
- `sqrt`: use `w = floor(sqrt(W) × 1e6) / 1e6`, converted to an exact rational
  before allocation comparisons.

For each selected asset, obtain the smallest positive cost `m_a` of a complete
valid ladder among spacings 1–10%. Calculate `lambda = max(m_a / w_a)` and its
relative ceiling `cap_a = lambda × w_a`. Use the densest complete ladder that
fits this ceiling at its actual anchor, including minimum quantities and BUY
fees. Never truncate a ladder to make it fit or enlarge a minimum order.
The ceiling is a relative capacity convention, not a supplied deposit.

Only one venue can hold a given asset at a time. Existing inventory keeps its
venue until a permitted TP closes it. Leaving the top stops new BUY exposure
and cancels simulated outstanding BUY eligibility; ownership, valuation and TP
supervision remain. A ranking update does not reanchor an existing position or
free its money. The first version updates hourly without hysteresis and records
rotations, refusals and retained positions so the cost of that choice is visible.

## Storage, execution and outputs

`grid_backtest selection-features PLAN.json` prepares the feature cache. Its
versioned binary header binds the source manifest, feature contract and complete
plan; the replay receives `{path, sha256, plan_sha256}`. Sources are immutable
raw 24-byte candles. Python reads metadata and streams source hashes; feature
calculation and decisions are C++. The producer verifies source hashes again
while decoding. This first implementation deliberately spends that additional
sequential read to keep the trust boundary simple.

Fixed v1 limits are 2,048 observational sources, 256 trading sources, 100 million
records per source, five billion records in total, 131,072 hourly frames and
512 MiB of feature records plus bounded metadata. Partial failed cache files
remain available for inspection. A committed cache is never overwritten. The
OS page cache is the default disk cache; no server or custom financial database
is introduced.

The launcher uses eight replay threads by default, with an explicit range 1–32.
It preserves the existing 64 GiB worker/output caps and 32 GiB free RAM/disk
floors, one owned child and the shared heavy-job lock. These are observed
application limits, not claims of OS-enforced CPU/RSS/device isolation. It does
not change host thermal settings, services or cgroups. Optional `nice`/`ionice`
are invocation choices and do not establish hard resource guarantees.

Authoritative financial outputs remain the existing exact framed MessagePack
results. `publication.json` holds identities and checks, not a JSON financial
table. The new C++ `portfolio_selection` field includes planned ladder capacity,
relative weight ceilings, remaining positions, retained out-of-top acquisition
cost, exposure concentration and selection activity. Existing per-venue
`capital` includes outstanding BUY cash requirements; the portfolio sum does
not assume free transfers between venues. Acquisition cost, marked inventory
value and reserved BUY funds remain separate.

The read-only exporter produces `summary.csv`, `monthly.csv` and
`capacity-curve.csv`. It preserves exact financial strings rather than rounding
engine inputs/results. CSVs are derived views; each has a row count and hash.
The capacity curve compares the declared K/score/spacing cases and contains
both OHLC paths. It does not choose a winner or infer a safe live budget.

## Commands and validation

Build into a fresh directory, after coordinating available resources with the
existing worker. A build does not authorize starting competing historical work:

```sh
cmake -S cpp/backtest -B /tmp/grid-selection-build -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/grid-selection-build -j2
GRID_SWEEP_TEST_BINARY=/tmp/grid-selection-build/grid_backtest uv run --locked pytest \
  tests/research/test_portfolio_selection_study.py \
  tests/research/test_sweep_portfolio_selection.py
```

The following are reproducible commands, not claims that a historical study has
already run. Keep the output directory outside Git and choose a new directory:

```sh
uv run --locked python -m scripts.portfolio_selection_study prepare \
  --binary /tmp/grid-selection-build/grid_backtest \
  --output /opt/grid-runs/grid-portfolio-selection-NEW
uv run --locked python -m scripts.portfolio_selection_study features \
  --directory /opt/grid-runs/grid-portfolio-selection-NEW
nice -n 10 ionice -c 3 uv run --locked python -m scripts.portfolio_selection_study run \
  --directory /opt/grid-runs/grid-portfolio-selection-NEW
uv run --locked python -m scripts.portfolio_selection_study export \
  --directory /opt/grid-runs/grid-portfolio-selection-NEW \
  --output /opt/grid-runs/grid-portfolio-selection-NEW/export
```

`run` also prepares missing features, so the separate `features` command is
optional. Busy or unfinished closure status causes a refusal; no job is killed,
resumed or reconfigured by this launcher. `run --resume` explicitly reuses
verified stages and starts an interrupted scenario from the beginning in a new
attempt directory. It does not claim checkpoint continuation. Previous failed
attempts and their logs remain intact. An incomplete feature preparation needs
a new study directory; a published study cannot be overwritten.

Use the generated `feature-execution.json` and each scenario's `execution.json`
for actual timing, binary/plan identity and observed resource measurements. A
repeat performance experiment uses the same frozen study and a new output
directory; report cold/warm-cache status honestly. Never drop the host page
cache during the other job. A small synthetic feature/test plan can use an
explicit `/dev/shm` output only after checking available memory and mount size;
it is a disposable speed experiment, not a durable result store. No whole raw
archive copy, ramfs mount or automatic tmpfs expansion is performed.

Local validation passed all six native CTest groups. The Python checks covered
the launcher, feature preparation, minimum-order cost, rotation and TP,
checkpoint continuation, corruption rejection, serial/parallel equality and
cache parity. The frozen executable and the port produced identical 40-fill
traces and exact balances in each price ordering on a synthetic five-venue
fixture. Preparation found 963 observational sources from file metadata and
the launcher refused heavy work while the restoration job was active.
Historical control equivalence, the 148 historical trajectories and speed
comparisons remain **NOT RUN**.

## Paired matrix

`python -m scripts.portfolio_risk_matrix prepare` freezes the verified LIMIT
publication, the runner, the executable and the feature input roster.
`run --wait` takes the shared research lock and verifies the LIMIT reference
separately for each period. The November 2025–October 2026 phase uses its
checksum-bound annual P admission. The four matched scenarios cover 237,508
trajectories. After their audit, `annual-publication.json` makes the annual
rankings and pair details available through `show`. Historical P gaps are
restored using the original executable before the historical comparison.
An interrupted matrix requires `--resume`. The prior-model P restoration
continues under its original request after the final matrix publication.

The launcher checks all ten special profiles on each published window and
price ordering. It selects one policy on the published control before November
2025, profiles the two arms on the same market slices, and checks output size
on representative full-window batches. The main comparison includes **475,016
trajectories**. It keeps the original 59,377 IDs in each arm, window and price
ordering. A separate sweep compares all 36 policies for each unique annual
baseline winner by net PnL, P and RP. The corresponding shared-policy result is
reused. Full-history rankings include the earlier calibration interval.

Each verified batch has a checksummed binary catalog and SQLite index. Within
each configuration, `pair_months` provides the whole-period and nonempty UTC
month rows for each source. Monetary units and base-quantity units have separate
denominators. Pair rows reconcile P, RP, PnL, fees and trade counts to the native
exchange and portfolio totals before publication. Exposure and policy evidence
live alongside the common monthly/overall outputs. Trades and policy changes
for the control and winners are in separate binary trace catalogs, with trade
bytes checked against the original digest.

`show --directory DIR --config ID --period overall --order olhc` reads the two
arms and their exact differences from a verified publication. Add `--scope okx`
or `--pair okx:BTC/USDT` to inspect narrower results. The per-metric rankings
are checksummed binary artifacts. Progress, resource measurements and immutable
receipts are small JSON documents in the study directory.

Prior observations motivate this experiment but do not certify it. In the
published LIMIT control's target year, OHLC/OLHC net PnL was approximately
0.749/−1.687 USDT despite realized profit near 22.834/22.402; marked open losses
absorbed most of the closed gains. The earlier quarterly loser-exclusion study
also failed to show a stable benefit on the selected cohort. Neither result
establishes that the proposed volatility/risk score will improve future returns.

### Targeted annual comparison alongside the matrix

The separately approved annual comparison covers the five distinct prior
absolute-profit leaders and the published control. Each has 36 risk policies
and a baseline for both price orders. Its controller uses its own exclusive
research slot, two CPUs, scheduling nice 10 or lower priority, and idle I/O.
All children inherit the CPU mask and control lock. Its native inputs and
feature cache belong to the frozen primary study. Its publications and
progress live in a separate directory. The main matrix keeps its worker.
