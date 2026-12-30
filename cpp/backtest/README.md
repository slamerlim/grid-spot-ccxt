# C++ research and execution core

The research executable is an offline C++20 component. It neither constructs
CCXT clients nor writes a trading database. It implements source scanning,
checked money arithmetic, the allocation event reducer, delayed OHLC execution,
portfolio exit coordination and streaming historical study orchestration.
Implementation is not evidence that a full historical study has passed: retain
the exact source/configuration/build identities and validation/run receipts.
Source scan throughput must not be reported as trading-backtest throughput.

## Minute balances in ranked LIMIT studies

The plan flag `minute_balances_v1: true` adds `minutes.bin.zst` to a
`balance_statistics: daily` monthly LIMIT sweep. The engine samples the same
accounting points as the daily observer, including order events and
simultaneous spent samples. It carries the last balance over quiet minutes
only within the original scope's half-open reporting window. It verifies
that every minute block reproduces the daily OHLC exactly and that minute
counts, BUY and SELL fills and positive realized profit after both fees
reconcile across the full window. The existing daily results stay available
for compatibility and independent checks. This flag is in the plan digest.
Recovery verifies the committed file prefix and restores the unfinished day.

In LIMIT sweeps, maximum drawdown includes the Equity mark immediately
before executions at each simulated O/H/L/C point. All markets sharing the
point are marked together. At that mark a crossed BUY reduces Equity by
the limit price minus the mark, times quantity, plus the fee. A SELL
reduces it by the mark minus the limit price, times quantity, plus the fee.
The engine adds those exact amounts back to the post-fill valuation to
recover the pre-fill peak. The post-fill value gives the lowest valuation
at that point. No partially revalued portfolio enters the calculation.
Spent continues to use the completed phase. Risk is reported separately
for each pair, venue and portfolio. The pair report fingerprint includes
drawdown and its timestamp, so identical trades can have different report
fingerprints across this correction.

The binary file contains one independently compressed zstd level 22 frame
per configuration, scope and UTC day, including partial days. Each has a
checksum and a 76-byte little-endian skippable header, described by Python
`struct` format `<II4sIIqIHHII32s`. The fields are magic `0x184d2a50`,
payload length 68, marker `GMR1`, zero-based configuration index, scope
(0 for the portfolio or 1 plus the index in `venue_order`), first timestamp
in ms, number of minutes, exponents of 2 and 5 in the common denominator,
uncompressed and compressed byte lengths and SHA-256 of the compressed frame.
Use the full-file SHA-256 and lengths in `summary.json` for integrity,
including headers. Standard `zstd -t` checks compressed frames.

Single-threaded replays compress on the caller. Larger minute sweeps use
up to four extra background compression workers per process. Only the
owner appends frames, in the original block, configuration and scope
order. It drains pending work before checkpoint sync and final publication.
The background queue admits up to 64 MiB of raw input plus per-job charges
within that budget. Small frames, oversized frames and queue overflow use
the synchronous path. Allow extra memory for the workers' zstd contexts,
output buffers and ordinary per-block pending results.

Each column begins with its unsigned 16-bit byte width, then one signed
little-endian two's-complement integer per minute. Zero width means all zero.
The first 36 columns store four deltas for each of the nine daily fields in
order (total PnL, realized PnL, cash, free cash, reserved cash, base value,
free base value, reserved base value and spent). For each field the deltas
are open minus previous close (start each frame from zero), high minus the
larger of open and close, the smaller of open and close minus low, and close
minus open. Then come the minute sum of positive realized profits, BUY
fill count and SELL fill count. Only the last two columns are unscaled.

New ranked GRID studies launched through `scripts.run_mr_study` request
minute output by default. Previously frozen studies retain their recorded
plan on resume. The viewer seeks to the selected portfolio or venue and UTC
days through a checksummed binary index. Its eight-block memory cache holds
decoded days. The hard-linked tapes share storage with the run. Keep the
separate `series.bin.zst` trade journal for per-market fills, principal
movements and realized results. The minute tape alone does not break down
shared venue cash or individual outstanding grid reservations by market.

The GRID results viewer also indexes audited fills and token conversions
by configuration and exchange pair in `asset-minutes/<packet>/`. The
verified event frames and their market index use checksummed Zstandard
level 22. Publication links these files into the current minute catalogue.
The running 2026-12-29 study uses a companion indexer because its launch
snapshot predates this viewer change. Future minute studies build the index
through the publication hook.

For a selected market the viewer reads only its events and the requested
one or three UTC days of original candles. A missing candle stays missing.
Events before the window establish opening quantity, spent, signed realized
PnL and cumulative positive realized profit. A SELL releases the recorded
principal, which may be smaller than the remaining basket. The accounting
uses the executed tick and lot count and both 1/500 fees. Token conversions
retain the recorded residue and cost basis. No separate account balance or
market value is inferred for a reused ticker.

The 2026-12-19 shared-core amendment adds the optional
`EngineContext::sweep_orders` path. It uses the current sweep's market rules,
geometric factors, pair parameter parser and gross basket TP in the existing
fill/cancel reducer. Complete BUY grids are planned atomically; confirmed fills
and reconciled cancellation govern one aggregate SELL. `grid_sweep_execution_tests`
exercises this path using the owner's selected P12 profile, including through the
OHLC simulator. The separate `grid_native_runtime` shared library now adds the
single binary writer, isolated venue accounts, selected-profile ranking and
confirmed-fill portfolio exits. `gridctl native` connects it to public CCXT data
and an explicit synthetic order sender. Actual exchange orders remain disabled. See
[LIVE_CORE.md](../../docs/LIVE_CORE.md) for exact evidence and remaining integration.
The older funded-mode contracts below continue to apply to their original modes.

## Offline MR comparison, 2026-12-28

The optional sweep configuration `mr_v1` runs on funded, fully posted LIMIT
grids with Equity triggers. The December comparison has ten arms per P12
and Q10, each with two independent starts and two minute paths. Each book
starts with 10,000 USDT split between seven wallets. The two controls use
the existing top 220, 2% grid, 8% local, 5% venue and 3% global TP.

* `lower` bundles three changes. The first BUY rests one step below the
  anchor. A flat grid, including one after a SELL, moves up after five elapsed
  minutes of higher valid first bids. A gap or failed price test restarts the
  timer. Failure to fund the replacement preserves all existing bids.
  Venue and global TP each need 15 continuous minutes above their Equity
  threshold. Every replay phase must qualify with a fresh active observation
  in scope. Other positions retain the last-known mark and unsellable-profit
  cap. This check cannot establish executable depth.
* `step`, `half`, `double` and `recover` also set the grid step in percent to
  `max(10, 55 - 5P)` using observed listings at admission. Keep the step until
  the next cycle. For average entry A and fractional step s, local targets
  are A(1+s), A(1+s/2), A(1+2s) and A/(1-s) before tick rounding.
* `venue-mean` varies the venue target relative to `step`. The arithmetic
  mean includes working grids with reserved BUYs and stays fixed throughout
  one confirmation attempt. Global TP retains the control percentage.
* `abn10` and `abn-eqb` change the protected score of `step` to a daily
  independent-level score with a fixed 10% or listing-based scoring step.
  Both execution paths use the same OHLC scoring convention over the prior
  90 complete UTC days after a seven-day warm-up. Missing bars remain absent.
  `abn-venue50` uses the latter score and selects the top half on each venue
  daily, rounded up. This also changes the selection frequency and breadth.

Local SELLs retain the trader's resting LIMIT and strict subsequent crossing.
`scripts.mr_wicks` reconciles the ledger and measures after-fee local sales
filled at the High phase with open and close at or below the limit. This is
an exposure diagnostic. A minute bar cannot tell whether an order would
have filled against the available bids. Removing these sales arithmetically
would ignore the effect of continuing to hold the inventory.

### MR shadow execution and elapsed clocks

In the GRID spot sweep every eligible, strictly crossed LIMIT fills at its
posted price for the entire accepted quantity. This includes shadow-only
crossings. A single price observation can fill multiple previously posted
and funded BUYs. A new order still requires a later crossing. The simulator
does not inspect the completed candle body to decide how much to fill.
Local, venue, portfolio and delisting SELLs all use the same fill rule.
A quantity below the current amount step that was never in the order keeps
its own basis. Forward conversions preserve the 24-decimal USDT allocation
for indivisible cost and retain the balance with the remainder.

The historical `mr_v1.wick_minimum` boolean is accepted on input for
compatibility and omitted from new execution receipts. Only **archived**
receipts with the flag used a minimum fill on the upper wick and limited
additional purchases on the lower wick. Their economics and checkpoints
belong to that build. Recompute from a fresh start when changing execution.
The ranking, spacing, signal confirmation and wick diagnostics stay separate.
This research convention cannot establish actual liquidity or queue priority.

* `carry_gaps` retains the last mark through a missing minute. A grid
  can rise at its next observed quote if the higher-bid test still holds
  and five minutes have elapsed. Scope confirmation uses elapsed time and
  the available portfolio clock, including retained marks. A failed price
  test resets the timer. A completely absent group produces no event.
  An order on a missing pair cannot fill without an actual price observation.

Prepare the second comparison with
`python -m scripts.mr_inputs --wicks PARENT NEW_ROOT BINARY` and run
`NEW_ROOT/launch`. Keep the parent's pinned feature and ABN files available.
The runner checks the eight parent plans before applying the study settings,
verifies the ledger, packs completed packets and invokes gallery publication.

### Isolating confirmation from LIMIT execution

With the completed wick study mounted, prepare a new directory using
`python -m scripts.mr_isolation WICK_STUDY NEW_ROOT BINARY` and run
`NEW_ROOT/launch`. Keep the original templates, calendars, source files and
features available. Each family keeps its lower entry, five-minute trailing,
venue wallets and 2% step. The same six arms run for both candle orders and
both start dates. The two repeated 15-minute controls must reproduce all
eight reference rows under the same execution model except for identifiers and build/packet hashes.

* `now` checks venue and global TP after each phase. `close` sets
  `mr_v1.tp_close_only` and checks only after Close. `15m` requires the
  existing 15 elapsed minutes with the retained-mark policy. Each ordinary
  grid and local TP continues to operate while confirmation is pending.
* `wick` uses the preceding shadow convention. `oc` sets
  `mr_v1.open_close_only` on a lower-entry grid. Only Open and Close can
  fill an already posted order, including a pending common exit. High and
  Low still update valuations, orders, trailing and the applicable signal
  checks. A gap never creates an execution. This stress also defers body
  crossings until an eligible point, so it measures execution sensitivity.

After verification and gallery publication, `isolation.md` and
`isolation.json` report paired differences within family, starting date and
price order. Drawdown uses UTC daily closes and the starting balance. The
separate High-to-Close diagnostic freezes holdings at the signal, uses no
later trades and approximates lot tails. It never feeds back into replay.
The historical windows overlap and cannot establish actual fill capacity.

### Independent execution, spacing and ranking checks

The resilience study uses the archived 15-minute TP controls for each
family. It changes one input per variant. `mr_v1.buy_open_close_only` or
`mr_v1.sell_open_close_only` restricts fills on that side to Open and Close.
The other side keeps the full-fill rule. These controls
and `open_close_only` are mutually exclusive. All require lower entry.
The other comparisons use 3% or 4% spacing, or 30- or 60-minute observed
bars for the protected score. The top 220 is still reviewed hourly.
Both families retain separate starting wallets and independent positions.

Use a new output root with just `features30/` and `features60/`. For each,
copy the isolation study's `features/plan.json`, changing only `bar_minutes`
and the absolute `output_file` in the new directory. Run
`grid_backtest selection-features` with that plan and save standard output
as `receipt.json` in that directory. With the verified isolation study
still available next to the new root, run
`python -m scripts.mr_resilience ISOLATION_STUDY NEW_ROOT BINARY`, then
`NEW_ROOT/launch`. After verification and publication the runner writes
`resilience.md` and `resilience.json` comparing 48 new cases with 16
existing controls. The worst rolling 30-day change uses the same initial
10,000 USDT denominator throughout. Testing the two fill sides separately
includes downstream changes in holdings and future orders. The effect is
conditional on the selected price path and the other side's fill rule.

### Matched execution checks at 3% and 4%

With the verified resilience study mounted in its original location, run
`python -m scripts.mr_steps RESILIENCE_STUDY NEW_ROOT` with a fresh sibling
directory, then `NEW_ROOT/launch`. The study reuses its parent's engine,
15-minute selection inputs, venue wallets and 3% and 4% control plans.
For each step, restrict fills to Open and Close on the BUY side, SELL
side or both sides. All thresholds, trailing and observation clocks stay
unchanged. The report combines 48 new replays with 48 existing controls,
including the matched 2% grids. The same overlapping calendar windows
are used throughout. See `steps.md` and `steps.json` after publication.

### Adaptive MR spacing and short-lived excursions

From the project directory, use a new absolute queue name and a matched
Release build. The existing MR resilience study and raw inputs must be
available at their verified locations.

```sh
python -m scripts.mr_adaptive "$queue" "$build/grid_backtest" "$build/grid_abn"
"$queue/launch"
```

The queue freezes the binaries, sources and XT rule snapshot. Reusing
the launch command resumes the same queue. Its sibling directories end
in `-a`, `-b` and `-xt`. Each runs eight funded packets with 32 total
worker slots. P12 and Q10 each have their own seven-wallet allocation of
10,000 USDT. Both paths use fresh starts in November 2024 and November 2025
and end before November 2026. Top 220, one seat per eligible venue, hourly
review of 15-minute ranking inputs, 60% depth, 8% local, 5% venue and 3%
global TP stay fixed. Preserve the 15-minute TP clocks, elapsed gap policy,
full fills on crossings, B1, delisting, token unit and identity events.
The pre-existing exclusions of leveraged instruments remain active.

Compare repeated 3% controls only within the same execution model. All other
arms use `mr_v1.trail_minimum`. To lift a flat funded grid the rounded
first order must improve continuously for five minutes. Recalculate the
grid from the lowest observed price in that interval. Retain its step.
Keep the original orders if the full replacement cannot be funded.
No replacement is allowed with an open position or a residual. The
uplift counter and first BUY within five minutes are separate diagnostics.

The flag at UTC hour t uses only observed minute bars starting in
[t − 30 days, t). For downward events count Low strictly below 97%
of Open. A return requires Close at or above that boundary. For upward
events use High strictly above 103% of Open and Close at or below the
boundary. A side qualifies with two or more returns and strictly more
returns than failures on that side. `either` combines the two decisions
with OR. A new identity, unit boundary or recorded relisting cuts off
the prior observations. The binary feature table is tied to the input
and rule epochs and checked by SHA-256. The separate frequency tables
classify observations in the following hour. They never feed the decision.

P counts market listings observed over the preceding 30 days in the
identity-aware topology. P can include markets outside the tradable USDT
roster. It does not measure quoted depth. The assigned step is frozen
for the cycle. The minimum lot and cost of the full ladder use this step.
When rating candidates, the new arms compare equal scores at a common
reference cost using a 3% ladder.

| Arm | Step in percent |
|---|---|
| 03, 04 | Fixed 3 or 4 |
| narrow | 4 for P=1, otherwise 3 |
| medium | max(3, 9−P) |
| wide | max(10, 55−5P) |
| down, either | 4 when flagged, otherwise 3 |
| narrow with signal | 4 when flagged or P=1, otherwise 3 |
| medium with signal | 8 when flagged, otherwise medium |

A runs 20 spacing and anchor variants including repeats. B runs 20
variants including protected score halving on the named signal, paired
step-only controls, ABN10 and ABN-EQB. A penalty leaves a pair eligible.
The XT study adds 443 unleveraged markets under a later 25 December
2026 snapshot. Its assumed minimum quantity rounds the notional up to
the quantity step, with at least one increment. Missing notionals and
three unresolved unit histories are skipped. This sensitivity check
cannot establish the historical rules. The eligible month mask uses
actual candle coverage in each universe.

Each stage checks its tapes and balances, compresses verified packets,
publishes the daily packs, reconciles the daily closes and writes
`adaptive-report.md` and `adaptive-report.json` before removing checkpoints.
XT replays the new fixed 3% control and four other candidates per profile.
First prioritize full coverage and at least 10% monthly Equity growth on
initial capital in all four scenarios. Then prioritize coverage, smaller
daily closing drawdown, less time below the peak, shorter USDT-weighted
holding and higher worst growth. The fallback can include misses.
Contiguous six-month tests and omitting three-month blocks are descriptive
checks on overlapping historical data. XT uses the same evaluation dates.

### P12 window comparison with listing-based spacing

Each P12 window study runs all 18 combinations of wick history (7, 14, 30, 60,
90 and 180 days) and protected volatility (7, 30 and 90 days). The two
start dates and both price paths give 72 trajectories. The 30/7 reference
also trades the same listing-based grid. The effective step applies to
candidate costs, tie breaks, reservation and BUY prices. Here P counts
observed markets over 30 days. The step stays with the open cycle.
The fixed portfolio weight means no E × P budget multiplier. The stored
base step is a schema field. Check actual steps in `cycle_step_counts`.

For each additional observed market after the first, decrease the initial
step by one percentage point, with a floor of 3%.

| Profile | CLI spacing | P = 1 | P = 2 | P = 3 | P = 4 | First P using 3% |
|---|---|---:|---:|---:|---:|---:|
| A | narrow | 4% | 3% | 3% | 3% | 2 |
| B | narrow5 | 5% | 4% | 3% | 3% | 3 |
| C | narrow6 | 6% | 5% | 4% | 3% | 4 |
| D | narrow7 | 7% | 6% | 5% | 4% | 5 |
| E | medium | 8% | 7% | 6% | 5% | 6 |
| F | narrow9 | 9% | 8% | 7% | 6% | 7 |
| G | narrow10 | 10% | 9% | 8% | 7% | 8 |

The earlier `wide` invocation retains max(10, 55 − 5P) percent. The A–G
comparison uses the same 18 window pairs per profile, each with a separate
30/7 reference. The six wick windows change the score penalty. Listing
history, volatility history and wick history are distinct.

The 3% observation threshold and the 3% global TP have separate purposes.
Either qualifying direction halves the protected score. Only the volatility
component changes horizon. Trend keeps seven days and drawdown keeps 30.
The original eligibility tests still apply. Use only completed nonempty
15-minute UTC bars, with both endpoints inside the volatility window.
Adjust log returns by the square root of elapsed bar intervals. A token
conversion rescales prices for returns and resets wick counts. A new
identity or relisting clears both histories.

Use the original A wick plan to prepare a single shared read-only cache
in the study's `CACHE` directory. It binds the original selection features
and rule epochs. The producer reads historical raw candles before the
first decision for warm-up. Use a fresh output directory for the study.

```sh
grid_abn "$CACHE/plan.json" "$CACHE/windows.bin" 32 --windows > "$CACHE/receipt.json"
```

Reuse the verified cache for the three studies. Create each study once.
Use the saved launchers for resumption.

```sh
mkdir -m700 "$QUEUE"
python -m scripts.mr_windows "$QUEUE-a" "$build/grid_backtest" narrow
python -m scripts.mr_windows "$QUEUE-b" "$build/grid_backtest" narrow5
python -m scripts.mr_windows "$QUEUE-c" "$build/grid_backtest" narrow6
"$QUEUE-a/launch" && "$QUEUE-b/launch" && "$QUEUE-c/launch" &&
    python -m scripts.mr_windows_report --combined "$QUEUE"
```

The report reconciles published daily outcomes and pairs each trajectory
with 30/7 under the same funding, period and price path. Inspect
`windows-report.md`, `windows-report.json` and the final `handoff.json`.
The combined report in `comparison.md` and `comparison.json` compares
each profile to A at matching horizons, period, funding and OHLC order.

For the follow-up, the same CLI prepares separate directories with suffixes
`-d` through `-g` under a new queue name. The follow-up launcher waits
for the first queue lock, verifies the completed A–C reports and publication,
then runs D–G in order. Its `extended-check.json` records both binary hashes
and the observed cross-build checkpoint match on a common historical prefix.
`python -m scripts.mr_windows_report --combined "$EXTENSION" "$QUEUE"`
checks the two build groups separately, requires matching templates, feature
inputs and venue funding, and writes the 126-row comparison under the
extension directory. The earlier 54-row comparison remains intact.

If A was already running when the engine changed, the first queue can
include a `performance-check.json` for the A to B–G transition. It binds
both executables to a nine-configuration checkpoint comparison on a
nonempty prefix and identical event stream digests. In that case the
extension proof must identify the same builds. The combined report checks
the exact executable per group and still requires identical study inputs.
An interrupted packet always resumes with its original executable.

### Paired P12 study for profiles A and E

`python -m scripts.mr_paired NEW_ROOT GRID_BACKTEST` prepares a separate
offline study. Each profile has nine configurations, two independent
starts and both OHLC orders, for 72 trajectories. The controls are
`P12-A-w030-s07` and `P12-E-w030-s07`. All arms use the same GRIDWIN1
observations with `wick_days=30`, `sigma_days=7` and `wick_signal="either"`.
The third bit (mask 4) selects the 30-day flag. All new arms use full fills on crossings.

| Arm | `mr_v1.wick_rank` | `mr_v1.spacing` for A / E |
|---|---|---|
| rank (control) | true | narrow / medium |
| none | false | narrow / medium |
| widen | false | narrow_wick / medium_wick |
| both | true | narrow_wick / medium_wick |

Ranking halves the protected score of flagged markets. Widening sets
their step to 4% for A or 8% for E. Unflagged markets retain the listing
schedule. Use the effective step for admission costs, tie breaks, funding
and orders. Freeze the step and its flag when admitting a cycle.

The other five arms retain the control ranking and spacing. Four replace
the 8% local TP with a function of the frozen step `s` in percentage
points. For `local_tp` values `half`, `step`, `double` and `recover` the
targets are `s/2`, `s`, `2s` and `100s/(100−s)` percent respectively.
Only the final SELL price rounds up to a valid tick. The fifth arm
keeps the 8% local TP and sets `venue_mean=true`. The venue threshold
uses the arithmetic mean of funded working grid steps, including resting
flat grids. The exact sum and count stay fixed during confirmation and
survive restart. The global TP remains 3%.

Local checks on 2026-12-29 used a separate Release build. All 10 CTest
tests passed. On 257 synthetic markets the A–G controls matched the
previous window build byte for byte in binary result files. All 18 paired
configurations produced identical results with and without selection
optimizations. Restart during a 15-minute venue confirmation preserved
the order tape, series and configuration results. Reproduce the targeted
tests with the compiled offline executable from the repository root.

```sh
ctest --test-dir "$build" -R grid_backtest_research_sweep --output-on-failure
GRID_SWEEP_TEST_BINARY="$build/grid_backtest" python -m pytest -q \
    tests/research/test_sweep_mr_windows.py tests/research/test_sweep_mr_paired.py
```

### P12-A-step-cap listing age comparison

For observed USDT features, `listing_days_v1` accepts the integers 7, 30 or 90.
Omission preserves the original 30 days. Use the same declaration in
the feature and simulation plans. Only membership in the E/P counts
changes. A completed minute end must fall in (decision − age, decision].
Trading and observation-only market stops take effect without waiting
for expiry. Observers never become order candidates through this setting.

The offline age study uses two separately bound caches. Both reuse the
same verified candles, calendars and B1 rules. Build `grid_abn` alongside
`grid_backtest`. Use a new output root and the research Python environment.

```sh
python -m scripts.mr_age "$new_root" "$build/grid_backtest"
"$new_root/launch"
```

To add L90, pass the completed L07/L30 study as a third argument.
The extension verifies both plans for each period and price path,
then replays only the four new scenarios. It pins the previous report
and compares all twelve scenarios without republishing the original eight.

```sh
python -m scripts.mr_age "$long_root" "$build/grid_backtest" "$new_root"
"$long_root/launch"
```

All three horizons use the same 7-day volatility, 30-day wick history, 30-day
drawdown, top 220, 60% depth, step-based local TP and capped reentry.
Each arm starts both price paths independently over 12 and 24 months.
The scheduler reserves each common feature mapping once. Each packet has one
strategy worker and four source audit threads for the paired study or
eight for the extension. The report `age-report.md` compares matched starts
and paths relative to L30. A period with missing data does not establish
a market's liquidity.

### Isolated ABN rankings on the A/E trading grids

Use the 30/7 A and E `rank` and `none` configurations as controls. For
each add two configurations with unique IDs and set only `mr_v1.score`
to `abn10` or `abn_eqb`. Keep the base portfolio score `protected`
and its weight `fixed`. Bind both `abn_features_v1` (GRIDABN1) and
`windows_features_v1` (GRIDWIN1) to the same source and rule history.
These additional window combinations require `spacing=narrow` or
`spacing=medium`, `wick_days=30`, `sigma_days=7`, `wick_signal=either`,
fixed local and venue targets and an explicit boolean `wick_rank`.

The ABN ranking uses the preceding 90 days of observations available at
UTC midnight. Its measurement grid uses 10% or the 10–50% listing schedule
respectively. The actual BUY grids retain A's 3–4% and E's 3–8% steps.
ABN needs an anchor, positive E and P and a nonnegative measurement.
A zero score is eligible. Missing measurements and intraday identity or
unit changes suppress the affected score. ABN does not use protected's
sigma, trend or drawdown for eligibility. These differences in available
history can change the set of candidates. At each hourly review
`wick_rank=true` halves the ABN score only for a 30-day flag (mask 4).
With `wick_rank=false` the score is unchanged.

On 2026-12-29, the direct and shared ranking paths on 257 invented
markets selected the expected different winners for the eight ABN
configurations, both alone and mixed with four protected controls.
The 18 earlier paired configurations produced byte-identical
`configurations.bin` and `series.bin` against the previous executable.

### P12-A-step-cap ranking over 90 days

The separate `rank90` study reads the completed L30 plans from the paired
L07/L30 study. It verifies the source reports, rule and observation bindings,
then changes one ranking field in each copy. The original four L30 results
remain the control. The twelve new results cover three rankings over two
independent starts and both execution paths.

* `protected90` changes only `sigma_days` from 7 to 90. Trend still uses
  7 days and drawdown uses 30 days.
* `abn10` and `abn_eqb` change only `mr_v1.score`. ABN uses 90 completed
  UTC days of minute candles even though the base plan retains
  `sigma_days=7`. Neither volatility nor trend enters ABN.
* Both ABN policies are also supported on the narrow grid with
  `cap_reentry=true`, `local_tp=step`, `wick_rank=true` and
  `wick_signal=either`. The penalty, observed USDT listings and independent
  venue balances remain those of L30. All variants retain hourly top 220
  with venue seats. The prototype's per-venue top half is a separate policy.

For an empty score cache, use the same `grid_abn` build as the replay
and the existing L30 observation plan. Skip this block when reusing a
verified score cache.

```sh
inputs=/opt/grid-runs/shared-research-inputs
cache="$inputs/mr-usdt-rank90-v1"
mkdir -m 700 "$cache" &&
  "$build/grid_abn" "$inputs/mr-usdt-listings-v1/plan.json" "$cache/scores.bin" 32 > "$cache/receipt.tmp" &&
  mv "$cache/receipt.tmp" "$cache/receipt.json"
```

Run the comparison in a fresh output directory.

```sh
python -m scripts.mr_rank90 "$new_root" "$build/grid_backtest" "$paired_age_root"
"$new_root/launch"
```

The runner verifies and publishes the new packets, then generates
`rank90-report.md` and `rank90-report.json` including the four controls.

### P12 wick defense and finalist sensitivity

The offline defense comparison repeats the three matched controls (L30,
Protected 90 and ABN10) and checks their financial and execution summaries
against the completed age and rank90 archives. It keeps the 30-day USDT
listing inputs, the B1 calendar, independent venue balances, local TP equal
to the dynamic step, and the capped first anchor after a collective SELL.
The 16 rows in `scripts/mr_defense.py` vary the volatility window, wick
lookback, upper step, admission rule and review cadence. Each uses annual
and continuous starts, both OHLC and OLHC. No change applies to live trading.

The feature plan stays hourly. For the explicitly supported A-step-cap
treatments, `mr_v1.review_minutes` permits hourly half-per-venue selection
(Protected 7/30/90 or ABN10) and daily ABN10 selection (half per venue or
top 220 with seats). Per-venue selection takes the upper half of eligible
pairs, rounded up, with no global asset limit or separate reserved seats.
ABN features still use completed days. Omitting the new field preserves
legacy daily half-per-venue selection and ordinary hourly top selection.

Use a new root and leave its sibling with the `-stress` suffix available.

```sh
python -m scripts.mr_defense "$new_root" "$build/grid_backtest" "$rank90_root" "$paired_age_root"
"$new_root/launch"
```

The frozen launcher checks each packet, packs the lossless tapes and
publishes the verified main series. The report reads daily observations
from those packs. It compares three coverage screens and applies Pareto
selection to each candidate's worst risks across four scenarios. The first
finalist minimizes the worse rank on the two wick shares. The second
prioritizes short cost-weighted holding among the remaining candidates.
The launcher runs four separate sensitivity variants in the sibling root,
restricting fills to Open/Close on only one side at a time. Each stage has
its own publication, `defense-report.md`, JSON selection receipt and
`handoff.json`. The stress report also compares the finalists to their
unmodified results. Relaunch the original frozen launcher for recovery.
Wick dependence measures sensitivity to candle extrema under assumed fills
and cannot establish market liquidity or actual execution quality.

### Broader P12 listing schedules

For each of the 7-day and 30-day wick windows, compare eight additional
`mr_v1.spacing` schedules with the existing `wide` control. Use the
protected score, `sigma_days=7`, `wick_rank=true`, `wick_signal=either`,
the minimum confirmed anchor and fixed TP targets. The new schedules
require `step_pct=3` and `grid_depth_pct=60`. Here P is the observed
listing count when a grid starts. Steps are percentages.

| Schedule | P = 1 | P = 2 | P = 3 | P = 4 | P = 5 | P = 6 | P = 7 | P = 8 | P ≥ 9 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `single15`, `single20`, `single25`, `single30` | 15, 20, 25, 30 respectively | 3 | 3 | 3 | 3 | 3 | 3 | 3 | 3 |
| `ramp15` | 15 | 10 | 5 | 3 | 3 | 3 | 3 | 3 | 3 |
| `ramp20` | 20 | 15 | 10 | 5 | 3 | 3 | 3 | 3 | 3 |
| `ramp25` | 25 | 20 | 15 | 10 | 5 | 3 | 3 | 3 | 3 |
| `ramp30` | 30 | 25 | 20 | 15 | 10 | 5 | 3 | 3 | 3 |
| `wide` (base 10%) | 50 | 45 | 40 | 35 | 30 | 25 | 20 | 15 | 10 |

All paths use the actual schedule step to price the ladder, reserve the
complete order amounts and fees per venue and place the BUYs. A cycle
keeps its step through hourly reviews and restarts. The next cycle
uses the new P. A `single` or `ramp` profile also works by itself.

Local checks on 2026-12-29 used 257 invented markets. Both window packets
agreed with and without ranking and ladder caches. For P from 1 through
9 the selected steps, fee-inclusive costs, quote reservations and cycle
counts matched independent calculations. All eight new profiles resumed
with identical order tapes and series after the listing count changed.
The `wide` control matched the preceding binary in both windows.

### P12 ranked BUY with an independent local exit

The F01–F24 study requires explicit `mr_v1.local_tp=fixed`. A new BUY
grid uses the observed listing count and, in ranked variants, the current
one-based selection rank. The two inputs have equal weight. For maximum
step M, listing count P, rank r and group size N, the step in percent is
`3 + round_half_up((M-3) * ((7-min(P,7))/6 + (r-1)/max(1,N-1))/2)`.
F21–F24 use the selected half of each venue for r and N, before wallet
allocation, with M of 4, 5, 7 and 10. A single selected pair has zero rank
penalty. Funding priority remains unique across the selected roster and
each exchange pays for its own whole grids. A funded cycle retains its
step through reviews and restart. The local SELL target applies the
configured 4%, 6% or 8% to the aggregate cost per unit after each BUY,
subject to the existing price and lot rules. The two scope triggers retain
their original settings.

With `cap_reentry`, the final execution of a local, venue or portfolio SELL
sets the next grid's price ceiling to the execution price. A sub-lot keeps
its quantity and cost and cannot bypass the ceiling. A recreated grid uses the lower of the observed quote and the current ceiling.
The ceiling follows the empty grid until the first BUY fills. Losing a rank,
waiting for a wallet or cancelling BUYs during another TP cannot lift it.
Only a confirmed trail can raise it, using the minimum during the five-minute
hold. A real market-rule change resets that hold even just after recovery.
Restoring a checkpoint alone preserves elapsed time and the observed low.
Unit changes scale the anchor and a new listing identity clears it.

Prepare from the compact seed containing study.json, calendar.json,
tools/verify_packets.py and the original per-packet plan files. Both
batches start empty in each window and each price order. They use the
original archive and verified feature tables. They require no old trades,
graphs or checkpoints.

```sh
python -m scripts.mr_buy_only "$first" "$build/grid_backtest" "$seed" "$matrix" 1
python -m scripts.mr_buy_only "$second" "$build/grid_backtest" "$seed" "$matrix" 2
"$first/launch" && "$second/launch" &&
  python -m scripts.mr_buy_only_report "$first" "$second"
```

Each launch verifies the frozen plan, reconciles the ledger, publishes
minute balances and writes a checked report before removing checkpoints.
The combined report reuses both verified minute risk calculations. The
return, signed realized PnL and positive-only RP share the initial 10,000
USDT denominator. Drawdowns use minute closing Equity relative to its
previous peak. Only the continuous 24-month series enters temporal folds.

### P12 wide BUY scales with a fixed SELL target

The independent fourth listing experiment replays C00 (fixed 3%) and
C02, C04 and C21 (3–5%). W01/W02, W03/W04 and W05/W06 repeat those
three dynamic controls respectively with BUY steps drawn from
{5, 10, 15, 20, 25, 30}% and {10, 20, 30, 40, 50}%. The ordinary three
listing waves keep their original settings and order.

For each eligible asset count observed EQB paths including other quote
currencies over the preceding 30 days. Only USDT markets trade. Before
top selection let L and H be the counts of assets with strictly fewer
and strictly more paths. An asset moves down from the largest step by
`round_half_up((number_of_bands - 1) * L / (L + H))` bands. A uniform
universe takes the largest step. Ties share one step. In ascending path
count order limit narrowing to one band per additional path. Freeze the
step for the funded cycle. Ranking uses the protected 90-day score,
optionally weighted by the square root of all paths or only USDT paths.

The study keeps 60% depth, independent local TP of 8%, the five-minute
trailing rule and SELL-based reentry. It uses the same separate venue
wallets and eligibility rules in every paired scenario. Each of the four
packets starts empty. Existing `step_pct` and `spacing` template fields
stay unchanged. The effective ladder comes from `mr_v1.listing_study_v1`.

```sh
python -m scripts.mr_listing_study --wide "$new_root" "$build/grid_backtest"
"$new_root/launch"
```

The packet audit checks selected, planned and executed cycle steps against
the exact allowed set. The primary wide-study threshold is 10% in each
of the four scenarios. Divide after-fee profitable closes by calendar months
and the simultaneous portfolio peak spent for that entire scenario.
Compare the exact ratio before rounding. The original December 30 study
has this evaluation in `rp-report.md`. New wide studies also show it first
in `density-report.md`. The common `ranking.json` keeps its separate
start-capital metrics for compatibility.
The listing report uses the maximum intraphase
Equity loss divided by initial capital. Minute-close drawdown relative to
peak Equity remains available under `minute` in `density-report.json`.
Run `tests/research/test_mr_listing_study.py` and
`tests/research/test_sweep_listing_study.py` with the built executable
in `GRID_SWEEP_TEST_BINARY`.

### Original MR study preparation

Use a fresh absolute output path for each archive. From the repository root
with the research tools on PATH and the Python sources on PYTHONPATH, the
preparation and replay sequence is

```sh
python -m scripts.mr_inputs "$FEATURE_PLAN" "$FINGERPRINTS_ZIP" "$ROOT/features"
grid_backtest selection-features "$ROOT/features/plan.json" > "$ROOT/features/receipt.json"
python -m scripts.mr_inputs --bind "$REFERENCE_STUDY" "$ROOT"
grid_abn "$ROOT/abn/plan.json" "$ROOT/abn/scores.bin" 16 > "$ROOT/abn/receipt.json"
cp "$(command -v grid_backtest)" "$ROOT/grid_backtest"
python -m scripts.run_mr_study "$ROOT" && python -m scripts.auto_publish_gallery "$ROOT"
```

The reference study supplies the frozen funded templates, rule calendar
and pinned verifier. The archive comparison checks timestamps on both
sides of each reviewed conversion and records changed boundaries in
`features/boundaries.json`. Keep the prepared inputs and engine immutable
for resume. A verified packet contributes ten rows. Ranking requires all
four paths for a strategy. Retain checkpoints until all eight archives pass.

### MR scheduling and validation

The MR runner distributes 32 compute slots over the remaining independent
packets. Readers keep their own cursors, venue wallets and ordered fill streams.
The windows study assigns three slots to each annual packet and five to
each two-year packet. It can start one independent verifier for each of
the eight packets as that packet releases its compute slots. Other MR
studies retain up to three verifiers. The parent alone saves receipts, packs output
and updates the study. One packet at a time reserves disk space for packing.
The scheduler drains admitted work before releasing the study lock. Financial
summaries are eligible for publication only after all eight checks pass.

With identical read-only selection files in every plan, the MR scheduler
counts up to 10 GiB of their shared pages once against its 90 GiB budget.
For matching windows studies with 14.17 GiB of identical selection files,
it counts 13 GiB once. All eight 20 GiB reservations therefore require
69 GiB plus the 32 GiB host reserve. Matching paths, digests and distinct
regular file identities are required. Each GRIDWIN1 table is charged in full.
Individual engines retain full RSS checks. A packet exceeding its initial
quota can wait for a larger reservation. The study service also enforces
a 90 GiB memory ceiling. Legacy runs retain the original reservation policy.

The minute launcher reserves 8 GiB for one multithreaded Zstd stream at a
time. A financial file of 32 MiB or more gets up to 32 native workers, limited
by the CPU affinity mask and the number of 16 MiB jobs. The encoder uses
level 22, 8 MiB history and a frame checksum. Each archive must decode to
the original length and SHA-256. Container sizes can differ between encoder
settings. Separate wick tables can share memory credit for identical selection
parts. The shared writer serializes study progress and published results.

The financial verifier indexes checked frame offsets and assigns every fill
of a strategy to the same process in journal order. It checks the per-frame
digest again on consumption. Parallelism is bounded by the remaining packet
count, available CPUs and eight workers per packet. Only audited packets can
be packed. The two temporary recovery files stay in place with lengths and
digests bound to the archive manifest. Whole-study archive verification,
successful publication and a checked adaptive report precede their retirement.
The reader also accepts individually compressed recovery files from prior runs.

The December study's optional `continuation.json` binds the immutable study
digest and the original and optimized builds to disjoint sets of whole packets.
Each attempt keeps the binary recorded in its start receipt.
Resume via the pinned continuation launcher when this file is present.
The original emitted plan travels with the validated checkpoint prefix.
The gallery checks each result against the build assigned to that packet.

### Ranked minute replay and checkpoint continuation, 2026-12-29

The ordinary build rejects checkpoints from other executables. A dedicated
offline continuation build accepts only the additional SHA-256 payloads
explicitly enumerated at compile time by `GRID_RESUME_PAYLOADS`. Each digest
covers the previous executable identity, plan, source cursors, accounting
state and journal hashes. All scientific plan, integrity, state and prefix
checks still apply. No runtime override exists. Checkpoint copies carry the
series and minute prefixes from the same snapshot. If either is corrupt,
try the previous snapshot. A zero-byte minute prefix is valid before the
first day closes.

For the approved R01–R12 transition, the four completed packets kept their
original receipts. The other four stopped at blocks 968, 925, 1816 and 1731
in annual OHLC, annual OLHC, two-year OHLC and two-year OLHC order. Both
executables independently continued private copies for 12 blocks across
midnight UTC. The full configuration streams, header fields other than
executable identity, trade journals and minute tapes matched. The comparison
is bound to the study through `continuation.json` and `optimized/parity.json`.
The production continuation uses the new executable's own checkpoints at
980, 937, 1828 and 1743. It assigns eight strategy threads per active packet.
The rollback copies are under
`/opt/grid-builds/rank-perf-20261229/originals/`. The original continuation
launcher is `optimized/launch`. The 2026-12-30 recovery of 24-OLHC uses
`/opt/grid-builds/finish-perf-20261229/final/launch` and the unchanged
continuation executable. It reproduced block 1743 and its two journals
byte for byte before resuming. Only that packet has a 2100-second checkpoint
interval, an execution control excluded from the scientific fingerprint.
The publication hook includes the market indexer.

### Minute checkpoint recovery and output timing, 2026-12-30

New builds stream exact histogram entries in bounded chunks. The remaining
state still has the 256 MiB configuration bound. Readers check the chunk
and observation counts, monotonic values, complete payload fingerprint,
committed prefixes and the restored accounting. Earlier inline histograms
remain readable. Snapshots with pending partial sales belong to the historical engine.
Recovery rejects incompatible execution state. Fallback rebuilds the asset
identity mapping as of the earlier cursor and reports both errors if neither
snapshot is admissible.

In minute runs, `minute_compression` in progress and summary counts queued
and synchronous frames in the current process. Its owner wait measures time
getting the result in output order, excluding the write and digest update.
Workers release raw frames upon encoding, even if earlier frames are pending.

On the active host, a six-day 12-ohlc-either sample used 5,212 sources,
26,009,031 in-window records, eight configurations and four strategy workers.
Initial CPU sampling identified repeated ladder reconstruction and inline
compression. Empty, previously refused ladders can reuse their exact cost
under unchanged terms. The venue wallet and rank priority are checked on
every retry. Successful admission still builds the complete grid. The
derived cache is cold after restore. The sample avoided 7,709,086 rebuilds.

| Measurement in seconds | Original | Optimized |
| --- | ---: | ---: |
| Replay | 104.75 | 23.89 |
| Strategy worker CPU | 237.98 | 57.54 |
| Sum of worker waits at block boundaries | 176.68 | 34.04 |
| Process wall time including full input checks | 245.66 | 125.91 |

The three output files matched byte for byte. The eight-packet concurrency
check exercised all 32 logical CPUs while the older job was active. Results
of two optimization stages matched across 24 output files. CPU sampling,
process timings and output hashes are retained under
`/opt/grid-builds/rank-perf-20261229/`. Wall time depends on concurrent
load and file caches. The sample excludes the outer financial audit and
archive publication. It cannot predict the full-study speedup.

Two bounded P12 comparisons on 2026-12-28 covered 58,275,483 annual-window
records and 9,261,706 two-year-window records. Both the binary series and
the ten serialized strategy states matched byte for byte in each comparison.
Strategy wall times changed from 85.14 to 14.77 seconds and from 26.61 to
2.54 seconds respectively. These measurements exclude source verification
and publication. They describe those specific prefixes only.

The subsequent optimization keeps the same arithmetic and price order.
When a resting grid holds no inventory, a full candle strictly clear of the
BUY and trailing boundaries needs only a mark. Apply the current phase mark
before any mid-candle scope reset and process subsequent phases normally.
For open positions without a fill, reuse the value and exact scope deltas
calculated for that same price phase. Source reads validate the same 24 bytes,
retain the positive finite OHLC and timestamp checks and hash the full file.
Only consumers requesting the original record need an extra raw copy.

Two independent rechecks of the annual P12 and Q10 OHLC ledgers ran together
in 76.7 seconds. Their individual elapsed times were 72.2 and 76.2 seconds.
All 20 rows and financial hashes matched. This measurement excludes packing
and publication.

The second performance pass compared the previous optimized executable with
the new build under concurrent load. Each pair had the same inputs, thread
count and stopping block. Times below are seconds for bounded replay prefixes.
Process time includes loading, validation and the final checkpoint.

| Window and path | Records | Threads | Strategy before / after | Process before / after |
| --- | ---: | ---: | ---: | ---: |
| Annual P12 OHLC | 116,278,063 | 4 | 29.54 / 24.07 | 140.46 / 109.08 |
| Two-year Q10 OLHC | 81,281,029 | 5 | 19.45 / 13.68 | 90.60 / 69.19 |

The journals and all ten configuration states matched byte for byte in each
pair. These elapsed times depend on concurrent disk and CPU use. They do not
measure an entire study or imply a fixed speedup on another archive.

## Build and verify

Requires a C++20 GCC/Clang compiler, CMake >=3.20, and existing OpenSSL >=3
development headers/library. OpenSSL supplies SHA-256 and bounded exact integer
operations; no downloaded/vendored framework is used. On the current host:

```sh
/opt/grid-tools/module1/bin/cmake -S cpp/backtest -B /opt/grid-builds/module1/debug -DCMAKE_BUILD_TYPE=Debug -DGRID_PYTHON=/opt/grid-tools/module1-py312/bin/python
/opt/grid-tools/module1/bin/cmake --build /opt/grid-builds/module1/debug -j2
/opt/grid-tools/module1/bin/ctest --test-dir /opt/grid-builds/module1/debug --output-on-failure
```

For a portable optimized build use `-DCMAKE_BUILD_TYPE=Release` with a distinct
build directory. For the small test workload use `-DGRID_SANITIZE=ON` and Debug.
Project warnings are errors. Neither fast math nor native-CPU flags are enabled.
`GRID_PYTHON` is optional for standalone builds; omitting it skips the independent
Python parity gate and must not be reported as passing that gate. The reference
uses the actual existing Python financial functions, reducer and simulator.
Comparisons cover every quantized financial field and complete allocation state.
Standalone synthetic integration tests use temporary generated archives only.

## Decimal and integer contract

All command inputs/financial outputs are decimal strings. Original float32
observations remain exact binary rationals. No binary floating-point arithmetic
is used in financial operations or order/price comparisons.

* Ledger primitives use signed 64-bit currency units, with explicit decimal
  scales per operand and checked 128-bit intermediate products. A product that
  is not representable in the destination currency is rejected, never rounded.
  Scale counts are 0–18; overflow is a controlled error.
* The shared allocation reducer uses bounded wide `Units` coefficients. The new
  runtime uses base/token quantum `1e-96` and quote quantum `1e-192`; archived
  int64 interfaces retain checked narrowing. Binary storage preserves exact
  coefficients; quantities and fees never pass through floating-point money.
* The frozen initial research profile uses price scale 8, amount scale 4 and
  quote/cost scale 12. Thus every submitted `price * amount` is exactly
  representable. Quote fee quantum is `1e-8`. Other profiles are supported only
  when each actual posting is provably representable. A third-token conversion
  does not justify silently rounding its quote cost.
* Exact rational helpers cover minimum lots, geometric powers, fees, tick
  rounding, basket targets and per-bar NAV. Reduced fractions fitting signed
  64-bit components use 128-bit intermediates; larger results use OpenSSL
  BIGNUM. No precision is discarded when switching representations. BIGNUM
  values are capped at 131,072 bits (including checked intermediate products).
  Decimal input is bounded to 96 mantissa digits and exponent -96..96;
  geometric index is 1..10,000, with at most 256 requested levels. An arithmetic
  bound violation rejects the request; it never falls back to `double`.
* The implemented market precision mode is explicit constant tick size.
  Significant-digit venue precision is **not implemented**. The math CLI has
  explicit minima and known-unbounded maxima; the C++ `Market` API supports
  finite maxima. It must not be used to assert unknown historical venue limits.
* `BASE`/`QUOTE` identify the allocation currencies. Any other fee currency
  requires an explicit positive quote-per-token conversion. Fees preserve the
  existing forecast settlement-rounding reserve. A minimum BUY that becomes
  unsellable after fees is rejected; its amount is never increased to make it fit.
* Python planner operations explicitly using rounded arithmetic are reproduced
  with a bounded 96-significant-digit, half-even helper: grid powers/divisions,
  aggregate TP target intermediates, the minimum-BUY floor and weighted seed/lot
  prices. This preserves even Python's one-tick boundary effect after recurring
  division and multiplication; regression fixtures cover two discovered cases.
  Ledger postings, proportional cost flooring and fee quantization remain exact.
  This is a declared planner compatibility subset, not a general Decimal runtime;
  exponent/subnormal contexts outside its bounds are rejected. Other rational
  diagnostics may use `numerator/denominator`. Fixture success does not certify
  every possible 96-digit input or every unsupported venue precision mode.

## Source contract

Sources are nonempty regular files containing `<qffff` little-endian 24-byte
records: UTC-millisecond int64 and four IEEE754 float32 prices, OHLC. The decoder
checks positive minute-aligned timestamps no later than `253402300740000`,
positive finite prices and consistent OHLC ranges. The streaming reader checks
strict chronology, counts duplicate/out-of-order/invalid records, and records
gaps between accepted records without interpolation. There are at most 16
rejection examples in memory; every gap may stream separately. Its input buffer
is 98,304 bytes. No entire archive/candle series is retained.

Files open `O_RDONLY|O_NOFOLLOW|O_CLOEXEC|O_NONBLOCK`; nonregular files and final
symlinks are rejected. SHA-256 covers all source bytes, including invalid rows.
Size/device/inode/mtime/ctime on both descriptor and path are checked at EOF.
An expected SHA-256 mismatch or source mutation invalidates the entire result.
An early-stopped reader has `complete=false`; it is not a verified source scan.
Structural scanning intentionally continues after invalid records for diagnostics.
Study replay requires zero rejected records, nonempty per-source selected
coverage and completed expected-hash verification before publishing any result.

Finite-positive IEEE754 bit ordering avoids converting prices to rounded decimal
strings. Half-ULP is the larger adjacent finite-value spacing divided by two,
including powers of two, subnormals and maximum finite. It is an explicit
nearest-rounding collection assumption, not recovered original precision.
Strict BUY eligibility is `low + radius < limit`; strict SELL eligibility is
`high - radius > limit`. Touch assumptions compare exact centers inclusively.

The decoder deliberately represents all positive finite float32 values. This
extends the Python decoder's supported decimal domain: the smallest float32
subnormals expand to more than 96 Decimal digits and Python rejects them. They
are explicitly incompatible with the frozen financial price tick and cannot
become a valid order price. This is not blanket source-decoder parity.

## CLI v1

Success exits 0; invalid input/arithmetic/IO exits 2 with a JSON error on stderr.
Usage errors also exit 2. Stdout is deterministic JSON except `--gaps`, which
emits one gap JSON line per gap followed by the summary. Redirect outputs only
outside the immutable dataset, never into `/opt/datasets/`.

```text
grid_backtest scan SOURCE [EXPECTED_SHA256] [--gaps]
grid_backtest decode HEX_24_BYTES
grid_backtest math-grid ANCHOR SPACING PRICE_TICK INDEX...
grid_backtest math-buy PRICE <MARKET> <BUY_FEE> <SELL_FEE> SPACING NET_TARGET AVAILABLE_QUOTE
grid_backtest math-tp OWNED COST <MARKET> <SELL_FEE> SPACING NET_TARGET
grid_backtest trace TRACE_TSV
grid_backtest bars BAR_TSV
grid_backtest replay STUDY_TSV
grid_backtest compare-reference CONFIG_JSON

MARKET = PRICE_TICK AMOUNT_TICK BUY_MIN_AMOUNT BUY_MIN_COST SELL_MIN_AMOUNT SELL_MIN_COST
FEE = CURRENCY RATE INCREMENT CONVERSION_OR_- MAX_SETTLEMENTS
```

`math-grid` returns `{"prices":[...]}`. BUY/TP objects use the corresponding
Python plan field names except `market_generation` (there is no exchange metadata
generation in this primitive CLI). Fee objects contain `currency` and `amount`.
All numeric plan fields are strings. The three unrounded diagnostic fields may
contain exact ratios as documented above. A scan is labeled `UNVERIFIED SOURCE`;
valid bytes and a filename do not prove spot identity, fees or provenance.

The versioned trace protocol starts `GRID_MODULE1_TRACE\t1`; the Python reference
drivers `grid.research.module1_lifecycle --export CASE` and
`grid.research.module1_bars --export CASE` export its exact configuration and
event/raw-bar rows. `trace` emits a complete transition JSON object per event;
`bars` emits complete financial state and execution counters per bar. Baseline
bar parity requires source tick compatibility and consecutive observations.

Study inputs start `GRID_MODULE1_REPLAY\t1`, with explicit `SOURCE`, `CONFIG`,
`FEE_RULE` and `REPLAY_CONFIG` rows. `scripts/module1_study.py` exports the frozen
experiment contract; `study_tests.py` is a self-contained small synthetic example.
Unknown/duplicate fields, unsupported research switches, mixed quotes, duplicate
markets and unrepresentable financial postings fail explicitly. The current
historical study supports separately funded allocations sharing one explicitly
declared native quote currency and QUOTE fees only.
Every source is read and hashed in full even when the replay window selects a
subset. The merger retains one next bar per source and evaluates portfolio
decisions after the entire equal-timestamp group, without forward-filled marks.

For optional live progress, set `GRID_BACKTEST_PROGRESS_PATH` to a writable JSON
sidecar path. The engine atomically replaces it approximately once per second,
with `stage`, `processed`, `total`, `unit`, `replayed_candles`, `timestamp_ms` and
`updated_at`. `processed / total` counts complete source records traversed,
including records outside a selected replay window, because full source hashing
and validation remain mandatory. `replayed_candles` counts only the selected
window. Final `complete` follows source verification and successful result output.
An unavailable progress destination does not change replay results. The sidecar
is display telemetry; the worker's exit code and validated receipt establish
whether a run passed.

`compare-reference` is a separate, explicitly unfunded research mode for the
owner-requested exact comparison with audited `module1_n` revision 3. It accepts
that engine's JSON configuration, uses the same native quote units, 0.2% fee per
side, O/H/L/C event ordering, idle BUY adjustment, quantity precision, averaging
and chart aggregation. It writes compatible 72-byte `trades.bin`, 144-byte
`series.bin`, and `summary.json` artifacts into a fresh result directory. Its
summary identifies `grid-current-comparison`, `audited_grid_compatibility_v1`
and `unfunded_not_live`; timing and these identity fields are excluded from
financial parity comparisons. Negative results remain negative. It does not
provide finite cash, the funded minimum-lot policy, delayed order reconciliation
or portfolio exits, and cannot be used as a live mode.

The implementation in `comparison.cpp` is adapted from the user's frozen
`/opt/module1_n/src/backtest.cpp`, source SHA-256
`196f65c5df6af76aca65ac8c67be7db91e57ca32039313773d877c1c8b3d765e`.
It retains reference `long double` arithmetic only inside this separate namespace
to preserve numerical behavior; the funded engine retains exact financial
arithmetic. `vendor/json.hpp` is the unchanged MIT-licensed nlohmann JSON 3.10.5
header, including its copyright and license, SHA-256
`e832d339d9e0c042e7dff807754769d778cf5d6ae9730ce21eed56de99cb5e86`.
The comparison executable has no runtime dependency on or subprocess call to
the audited engine. It refuses result/progress paths inside `/opt/module1_n`
or the dataset directories, and refuses overwriting existing result artifacts.

`grid_backtest_comparison` includes manually calculated accounting cases,
negative returns, precision modes, gaps and exclusive date windows. Optionally
configure `-DGRID_COMPARISON_REFERENCE=/path/to/frozen-reference-copy` to compare
all financial summary fields and every trade/chart byte against the audited
binary. The copy must be outside the immutable audited project; the expected
binary hash is pinned in `comparison_tests.py`. This establishes compatibility,
not independent verification of the shared strategy's economic assumptions.

On a missing-bar gap, the simulator advances the boundary clock before handling
due cancellations; old observations cannot become artificially fresh. After the
first completed post-gap bar it refreshes planning only for entirely known
modeled state, without clearing reconciliation or fee halts. New orders always
wait a future bar. This is declared synthetic scheduling, not exchange evidence.
The configured strategy freshness tolerance still applies: with a 60-second
maximum age, a boundary observation exactly 60 seconds old remains admissible
(`age <= maximum`). Portfolio marks independently require the current group.

Study JSON uses `grid-module1-replay-v1`. Raw and exit-adjusted NAV remain distinct;
unknown owned-asset marks remain null. Residual inventory remains owned, with its
raw value and zero estimated liquidation proceeds. The benchmark is the existing
funded buy-and-hold counterfactual, not evidence of an achievable LIMIT fill.
Actual full-history receipts and comparative returns are generated separately;
the executable itself makes no profitability or live-readiness claim.

Study configuration and trace files have a 1 MiB byte bound. Study JSON is capped
at 32 MiB, including every cycle event; exceeding a bound rejects the result
without truncating evidence. `nav_curve` retains the first observed group, the
first observed group of each new UTC day and the final observed group (at most
100,000 samples). Drawdown statistics use every observed group. Declared-window
gaps, source endpoint coverage and `terminal_assessment` remain separate, so the
last known curve point is not mistaken for an unobserved terminal valuation.
Utilization is explicitly sampled original-funding utilization; ordinary basket
SELLs, portfolio exits and allocation round advances have separate counters.
Each allocation/exchange/portfolio `metrics.planning_notice_counts` map retains
the existing bounded planner diagnostics, including budget, minimum-lot,
staleness and reconciliation-related notices. Exchange/portfolio counts sum
their allocations. These count emitted synthetic transition notices, not elapsed
inactive time or one observation per candle; repeated acknowledgements may emit
the same notice. Do not convert them into durations or eligibility probabilities.
