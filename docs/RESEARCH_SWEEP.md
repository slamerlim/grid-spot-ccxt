# Interview research sweep

Current viewer: the earlier HTTP UI described in historical sections below was
replaced by the read-only SSH Streamlit table; Nginx is disabled and masked.
See [current access and controls](BACKTEST_UI.md). Existing result artifacts and
CLI financial behavior are preserved.

This implements the owner's 2026-11-19 approved plan, based on
[the completed interview](RESEARCH_INTERVIEW_2026-11-19.md). It is a separate
research policy, not a change to funded accounting or the live trading core.

The owner subsequently approved all decisions for the expanded exchange/global-TP
matrix on 2026-11-20. The final section of
[the interview](RESEARCH_INTERVIEW_2026-11-19.md) records those answers. The
423,360-configuration extension is implemented as a separate bounded workflow;
its contract, binary storage and current validation limits are documented at
the end of this page. The completed historical evidence below belongs to the
original 540-configuration study. It does not certify a new expanded full run.

## Original 540-configuration contract

The strict roster consists of every archived spot USDT pair on OKX, HTX,
Gate, XT, BingX, KuCoin and Bitfinex, with each source's full available history.
The owner's subsequent filtered research plan admits every pair whose agreed
spot, precision, minimum quantity and minimum cost rules are established, and
retains a reason for each exclusion. It still requires all seven venues and the
full available history of every admitted pair. Strict preparation remains
available separately.
Grid steps 0.5–10% and TP 2–15%, both at 0.5 percentage-point increments,
produce 540 independent configurations. Configurations share immutable input
blocks, never financial state. Parallel work is across configurations.

The first observed price creates one minimum BUY. Lower theoretical levels
follow the unrounded geometric sequence. BUY rounds down, SELL rounds up;
duplicate BUY prices are skipped, not grounds to reject a pair/configuration.
An already valid price gets no additional tick. Waiting BUY requires a strictly
lower observed price; SELL requires a strictly higher one. Modelled execution
is full at the order price. TP is above quantity-weighted average cost, before
fees. Fees are exactly 0.2% of each trade's cost, charged in USDT. There is no
cash limit, reservation model, partial execution or global sale.

After SELL the next BUY and the 60% lower boundary use the executed SELL price.
Growth alone does not raise the BUY ladder. No artificial boundary level is
inserted. Holdings remain owned below the boundary and at EOF. Paid BUY fees
remain in the result; an unexecuted SELL creates no fee. `spent` is open cost
without fees; portfolio peaks use simultaneous sums. Net PnL includes marked
open inventory. Percentage return divides net PnL by peak simultaneous spent,
without annualization. Monetary drawdown starts with a zero PnL baseline.

The adapter emits O/H/L/C in four common phases, with synthetic offsets of
0/1/2/3 seconds. Those are declared ordering labels, not recovered trade times.
Missing records generate no trading events. Carried valuations retain the
actual last observation time. One dated rule snapshot applies to all history;
these results are assumption-based, not certified historical executions.

## Interfaces and ownership

`grid_backtest research-sweep PLAN_JSON` consumes
`grid-research-sweep-plan-v1`. Sources include immutable paths, SHA-256, record
counts/endpoints and exact minimum/precision rules; configurations contain an
ID, decimal-string `step_pct` and `tp_pct`. `full` requires all 540 combinations
and all seven venues, and rejects diagnostic windows/record caps. It accepts
either a strict-ready preparation or a ready seven-venue selection verified
against its immutable audited parent.

The Python job entry point is:

```sh
python -m scripts.research_sweep worker --request REQUEST.json --output NEW_DIRECTORY
```

The direct CLI also accepts `prepare`, `collect`, `select`, `validate`, `calibrate`,
`endurance`, `rehearsal`, `full`, `resume` and `chart`, with `--output`, an
optional `--source-output` referring to a retained previous job, and `--binary`.
The normal executable is
`/opt/grid-builds/module1/research-sweep-release/grid_backtest`.
CLI and UI share `/opt/grid-runs/.research-heavy.lock`; UI delegates one inherited
lock to its owned child. Old research runs and derived charts use the same gate.
There is no new six-hour timeout and no automatic resume at service startup.

Job receipts preserve readiness/blockers, executable identity and completed
stage evidence. A complete run requires matching validation, calibration,
endurance and rehearsal receipts. A strict preparation with unresolved required
rules cannot admit a full run; a ready selected manifest explicitly identifies
the admitted roster and every excluded source. Diagnostic subsets never replace
the declared roster.
`study-manifest.json` binds the source/rule manifest hash, complete 540-row
configuration matrix, declared assumptions and calculation/source-code identities.
Retained `admission.json` preserves prerequisite evidence across a stopped job.
Resource limits have the distinct terminal status `RESOURCE_LIMIT`.
Live progress includes observed resource samples, completed records, recent
record throughput and the latest checkpoint time. Full-history ETA is an
updating estimate from observed throughput, excluding future final verification;
diagnostic windows do not claim an ETA from the full archive's record count.

Engine artifacts are `summary.json`, `pairs.jsonl`, `pairs.index.json`,
`series.jsonl`, `progress.json` and two checkpoint generations. Financial strings
retain exact ratios; only presentation converts/rounds them. Full event dumps
are restricted to small validation fixtures. Detailed pair charts replay the
frozen source/configuration and must reproduce the exact pair result and hash.

Checkpoints commit at common block boundaries, retain next unprocessed source
positions and output commit offsets, and bind source/rule/configuration/build
identity. A resumed job preserves the earlier directory. Uncommitted output
tails cannot be counted twice. Committed output prefixes are hashed before
continuation; a damaged latest checkpoint may fall back to the previous valid
generation. A changed rule, parameter, source or executable cannot resume it.

## Verification and experiments

The independent Python Fraction oracle covers the interview policy rather than
reusing the old funded reducer. Exact trade/state comparisons cover strict
equality, minimum sizing, geometric rounding, collapsed levels, fees, local
reset, gaps, EOF, portfolio peaks and significant-digit pricing. Tests compare
thread counts/block sizes and interruption/recovery. Existing Python and C++
regression suites remain required.

Calibration freezes a deterministic, venue-balanced set of at most 64 pairs,
the earliest seven-day window with maximal source-span overlap, and one bounded
workload before comparing settings. The sequence is 1/2/4/8/16/24/32 workers at
4 MiB, then 1/4/16 MiB buffers at the chosen worker count, three rotating repeats.
Choose the fastest median with matching exact outputs; within 5%, prefer fewer
workers and smaller buffers. Retained OS cache is disclosed; no cache eviction
or host tuning is performed. Blocks additionally stop after 64 timestamp groups.
The calibration report explicitly notes that a small 64-pair workload may not
fill any tested buffer; such measurements cannot establish a benefit from
unexercised buffer capacity. A preceding 8-pair, 24-hour smoke run uses all 540
configurations. The historical stages have not run on this installation yet.

Resource defaults are 64 GiB worker RSS, at least 32 GiB available RAM and free
disk, and at most 64 GiB of job artifacts (owner amendment on 2026-11-21).
Previously prepared studies retain their original bound. The full-roster synthetic endurance
test lasts an observed hour. Historical rehearsal uses seven calendar days;
full execution uses all records without a deadline or profit-based selection.

## Evidence

As of 2026-11-19, the separate calculation engine, preparation/collection,
checkpoint recovery, CLI and existing web integration are implemented. No
complete historical sweep, calibrated production speed or observed full-roster
hour is claimed.

The complete audit read **6,314 files / 113,258,323,464 bytes /
4,719,096,811 records**, with zero structural, chronology or price failures.
Gaps remain in the inputs and report. Seven bounded public catalogue GETs
completed, one per venue, with no private calls. The immutable
[source manifest](/opt/grid-runs/research-sweep-20261119/preparation/manifest.json)
has SHA-256 `4d3da838cf827e5b9ca8b9bcea02a9f4610e7eaa8532a2795793e802c45665c2`.
The original scanner used for that audit is retained byte-for-byte; subsequent
scanner changes add the independently checked C++ fallback. Original datasets
were not changed.

| Venue | Sources | Complete rules | Blocked |
|---|---:|---:|---:|
| OKX | 493 | 0 | 493 |
| HTX | 626 | 626 | 0 |
| Gate | 2,443 | 2,006 | 437 |
| XT | 982 | 16 | 966 |
| BingX | 795 | 0 | 795 |
| KuCoin | 909 | 802 | 107 |
| Bitfinex | 66 | 0 | 66 |
| Total | 6,314 | 3,450 | 2,864 |

The nonoverlapping causes are 600 missing matching metadata entries, 1,705
unknown minimum quantities, 558 unknown minimum costs, and one unconfirmed spot
market. Unknown minima are not assumed zero; delisted histories are not removed.
All individual reasons are in
[blockers.json](/opt/grid-runs/research-sweep-20261119/preparation/blockers.json).
This does not prove the missing rules are impossible to recover.

Validation evidence under
[`verification/`](/opt/grid-runs/research-sweep-20261119/verification) records:

- Release CTest **12/12**; ASan/UBSan C++ checks **5/5** and an independent
  instrumented replay matching **1,931 trades**.
- Fraction comparisons at 1/2/4 workers and different block sizes; a separate
  complete 540-configuration fixture checked **4,320 pair states**, with matching
  full-matrix results at 4 and 32 workers.
- **10 recovery checks**: exact uninterrupted/resumed output, discarded
  uncommitted tail, previous-generation fallback, source/output corruption,
  changed rules/TP, insufficient RSS/disk, and actual SIGTERM continuation.
- **75 focused sweep tests**, **91 UI/paired/chart tests** and **5 child-helper
  tests** passed. Ruff, formatting, mypy, JavaScript syntax and Bandit passed.
- The full Python run had **1,999 passed, 7 skipped, 3 failed**. Two failures
  come from pre-existing QUOTE→USDT synthetic-fixture changes versus frozen
  codec hashes; one totals fixture expects USD/BTC despite now providing USDT.
  Those unrelated changes were preserved. This is not a green full regression
  suite; details and baseline evidence are in `verification-summary.json`.

The release binary is
`/opt/grid-builds/module1/research-sweep-release/grid_backtest`, SHA-256
`be8723f358624f1d81ce7302b8d9dc51bb1a1f7ff97031bfa0bf7048649caf1c`.
Historical calibration is **BLOCKED** because three venues have no pair with
complete mandatory rules. Endurance, historical rehearsal and full replay have
saved **BLOCKED** receipts for their missing prerequisites; they were not
replaced by reduced-universe or invented-rule performance claims. The next
step is resolving the listed metadata and rerunning preparation, then the
existing staged CLI/UI workflow.

The existing UI service was updated and restarted. Its actual HTTP worker
completed the Fraction/recovery validation and returned the expected blocked
historical-calibration receipt. The saved preparation, validation and blockers
are visible in Research 540. This installation's existing Nginx listener is
loopback-only and was preserved; use the existing SSH/IDE forwarding to
`http://127.0.0.1:8765` (or localhost `/module1/backtesting/`). No public proxy
exposure was added or claimed by this change.

## Filtered seven-venue admission (2026-11-19)

The latest owner-approved plan permits excluding archived pairs only when an
agreed model rule is unknown. A fresh byte audit read all **6,314** original
sources and found no data, chronology or price blockers. The preserved
[strict preparation](/opt/grid-runs/research-sweep-20261119/filtered-preparation-20261119/preparation/manifest.json)
has SHA-256 `d919c539e9eaeafda8172fe9a64a0d9826175b2a192b694ca3b896f0f7e189a4`.
It remains BLOCKED because it contains all 1,522 pairs without complete rules.
The separate [selected manifest](/opt/grid-runs/research-sweep-20261119/filtered-selection-final-20261119/preparation/manifest.json)
has SHA-256 `3a74eaac4925798c3d332d64f8473f62522a6a0fadc460a29eaccb5505638152`
and is READY with no data blockers. It admits **4,792 pairs, 4,173,223,584
records and 100,157,366,016 source bytes** across seven venues:

| Venue | Admitted | Excluded |
|---|---:|---:|
| OKX | 483 | 10 |
| HTX | 626 | 0 |
| Gate | 2,006 | 437 |
| XT | 16 | 966 |
| BingX | 795 | 0 |
| KuCoin | 802 | 107 |
| Bitfinex | 64 | 2 |

All 1,522 exclusions retain their pair ID, source hash and precise reason in
the selected manifest: 910 unknown minimum quantities, 600 absent matching
market entries, 11 unknown minimum costs and one unconfirmed spot identity.
The original strict manifest and every original dataset byte are untouched.

The public-rule recovery used saved CCXT snapshots plus two bounded Bitfinex
public GETs. The latter saved both the official `pub:info:pair` minimum-size
table and `pub:list:pair:exchange` exchange-pair list; only pair IDs present in
both were considered. The raw response hashes are
`b40c5189c0ba7afdc169e4ab0515af5431960a8e7d9f22d6a59a6a0a73e9d1fa`
and `48dda4f7847e5343f5d7db3c4e977d0e7c2134ff237dba0806088d2088a12e0a`.
The [Bitfinex Configs reference](https://docs.bitfinex.com/reference/rest-public-conf)
defines those fields; its [minimum-order help page](https://support.bitfinex.com/hc/en-us/articles/115003283709-What-is-the-minimum-order-size-on-Bitfinex)
describes the pair-specific size rule. Treating that published size rule as the
complete minimum-order restriction for ordinary exchange LIMIT orders is an
explicit research-model interpretation; it is not a live-order certification.
The original BingX studies used `minQty` and `minNotional` from the
[spot reference](https://github.com/BingX-API/api-ai-skills/blob/main/skills/spot-market/api-reference.md).
For new studies see the BingX spot LIMIT notional revision of 2026-12-17 below.
The [OKX instrument guide](https://www.okx.com/docs-v5/en/)
provides spot `minSz`, `lotSz`, and `tickSz`, while the
[RPI change log](https://my.okx.com/docs-v5/log_en/) explicitly exempts non-RPI
orders from the RPI minimum notional.

`select` is available in the same CLI and Research 540 web workflow. It writes
READY only with at least one admitted pair per venue, verifies the complete
partition against the audited parent, and rejects altered counts, reasons,
rules, source hashes or data findings. All subsequent stage receipts bind the
selected manifest, calculation-code and binary hashes; the earlier strict-roster
validation is not admitted as proof for this new roster. The historical stages
must complete in order before publication of a full-history result.

The selected-roster [validation receipt](/opt/grid-runs/research-sweep-20261119/filtered-validation-formatted-20261119/receipt.json)
is PASS (SHA-256 `aec45c9c4ff7d52e9b304171d8731e25646588c84e9868440f0471f11e98d8fb`).
It binds selection SHA-256 `3a74eaac4925798c3d332d64f8473f62522a6a0fadc460a29eaccb5505638152`,
implementation identity `d8d7b530c137676d970524ecf4cfc6c70a558aaec1a195b8c03a9c4e4ce85bbd`
and release binary SHA-256 `be8723f358624f1d81ce7302b8d9dc51bb1a1f7ff97031bfa0bf7048649caf1c`.
The exact serial/parallel fixtures and ten recovery checks passed. Release CTest
passed 12/12 and ASan/UBSan CTest 5/5 for the unchanged C++ engine. These are
calculation checks, not substitutes for the pending measured historical stages.
The new full Python suite reports **2,035 passed, 7 skipped and the same 3
pre-existing fixture failures** as the earlier baseline: two frozen manual-codec
hash expectations against changed synthetic quote fixtures and one paired totals
expectation of USD/BTC groups against USDT-only fixtures. The complete
[test log](/opt/grid-runs/research-sweep-20261119/filtered-selection-final-20261119/pytest-full.log)
retains the comparisons; no new failure was observed. Ruff, mypy and JavaScript
syntax checks passed.

The running web service completed its `select` action on a byte-identical copy
of the audited preparation. Its saved
[READY selection](/opt/grid-runs/backtest-ui/sweep-20261119T094715Z-09b70867/preparation/manifest.json)
has the same 4,792/1,522 partition. Its own manifest hash differs because its
audited parent path and creation time differ; CLI evidence is therefore not
silently reused for a web job. The research UI remains on loopback behind its
existing proxy configuration.

The approved sequence is running as transient local unit
`grid-research-sweep-filtered-r2-20261119.service`. Its
[stage script](/opt/grid-runs/research-sweep-20261119/filtered-selection-final-20261119/run-stages.sh)
runs calibration, observed one-hour endurance, seven-day rehearsal and then the
full history only after each preceding command exits successfully. The unit has
private networking, a read-only system tree except `/opt/grid-runs/`, a 68 GiB
memory ceiling and no automatic restart/resume. Each stage retains its own
receipt and logs under `/opt/grid-runs/research-sweep-20261119/`; an interrupted
stage still requires an explicit compatible resume action. The
[calibration receipt](/opt/grid-runs/research-sweep-20261119/filtered-calibrate-r2-20261119/receipt.json)
is PASS (SHA-256 `e063bae2ba7ed3a17d07ad4ae964b7bc6951e8938a5015dcaa118e470f49a211`).
Three comparable worker-count repeats selected **32 calculation threads**:
median replay time was 3.91 s versus 4.31 s with 24 threads, with identical
exact result fingerprints across all tested counts. Three buffer repeats then
selected a **1 MiB block**, with median replay time 4.07 s at 32 threads.
The 32-thread calculation process reported 239 MiB RSS in its first worker
measurement. These short, warm-cache timings are not a full-roster throughput
forecast. The observed one-hour full-roster synthetic endurance stage is now
running with the calibrated settings; historical rehearsal and full replay
remain pending. This is not a completed historical result.
Its first 15-minute checkpoint was published as a 1.62 GiB
`checkpoint.latest.json` after 1,360,938 processed records and 38 complete
blocks. The saved header has 4,792 source cursors, the expected plan and binary
hashes, and a 38,156,126-byte committed series prefix whose SHA-256 was checked
independently against the saved prefix hash. The worker continued afterward.

Before publishing a final research report, run the independent streaming
publication audit after the full job completes:

```bash
/opt/grid-tools/module1-py312/bin/python -m scripts.research_sweep_verify \
  --job /opt/grid-runs/research-sweep-20261119/filtered-full-r2-20261119 \
  --selection /opt/grid-runs/research-sweep-20261119/filtered-selection-final-20261119/preparation/manifest.json \
  --output /opt/grid-runs/research-sweep-20261119/filtered-full-r2-20261119/publication-audit.json \
  --rehash-sources
```

It independently checks prerequisite receipt hashes, the exact 540-member
matrix, all admitted source identities and final close prices, every
configuration/pair row and offset, exact pair-to-venue/global sums, complete
record coverage, and source SHA-256 when requested. Omitting
`--rehash-sources` produces `STRUCTURE_VERIFIED`, not a final publication
status. It does not claim to reconstruct every trade from a final hash alone;
a detailed selected-pair chart
uses the existing exact replay and compares that pair's trade hash. The auditor
is separate from the calculation-code identity and cannot change an ongoing
study. The audit also accepts a compatible completed `resume` job, using that
job's output path as `--job`. Its five offline tests, Ruff and mypy checks
passed. The exact rollup
checks also passed against all 540 configurations of a retained calibration
result (64 pairs each). A C++ engine
`COMPLETE` receipt alone is not the final independently verified report.

The first calibration attempt was deliberately stopped while investigating a
3.2 GiB smoke-chart file; its CANCELLED receipt and checkpoint are retained.
Inspection showed that the C++ chart already caps output at 2,000 time bins
per configuration and scope, retaining first/last and extrema. The observed
6,125,760 lines averaged 548 bytes; the cap for this eight-scope smoke chart
is about 8.64 million lines. The size does not scale with the full record
count, so the same verified code and roster were restarted in the `r2` unit.
The first attempt is not counted as a passed stage.

## Optimization workflow (2026-11-19)

This section supersedes the earlier running-stage status, not its retained
measurements. The original rehearsal was stopped directly at the C++ worker.
Its verified checkpoint covers 4,414,898 records and all 540 configurations;
the old full-history job had not started. The wrapper recorded FAIL because
exit code 3 denotes an explicit checkpoint stop, not successful completion.
The original executable, source snapshot, plan and profile are preserved in
[`optimization-baseline-20261119/`](/opt/grid-runs/research-sweep-20261119/optimization-baseline-20261119).
Its `stop-receipt.json` records the independently checked checkpoint payload
and committed series prefix. New binaries must not continue that checkpoint.

The optimization comparison retains the same 4,792-pair selected manifest and
540 configurations. `scripts.research_sweep_benchmark` requires a new matching
validation receipt and holds the shared heavy-work lock. It compares the
unchanged baseline executable with candidate static and dynamic configuration
scheduling, then compares 1/4/16 MiB buffers with the selected scheduler. All
runs use 32 calculation threads. Every set has three rotations so each variant
occupies each execution-order position once; OS cache is retained, not evicted.
Background host processes are not stopped. Each trial records the 1/5/15-minute
load averages before and after execution; the report records CPU count/affinity.
The earliest maximal-span-coverage seven-day window is frozen before returns
are read. For this manifest it is `[1794182400000, 1794787200000)` UTC ms.

The default workload cap is 2,097,152 source records; replay stops before a
timestamp group that would exceed the cap, preserving complete groups. The first 64 actual timestamp
groups form a fixed financial-state warmup; the next group begins at
`1794186240000` for this manifest. Candidate blocks end exactly at that warmup
boundary. Candidate diagnostics report the later measured interval separately;
old-versus-new speedup and settings selection use total replay time including
the identical warmup prefix, because the frozen old executable cannot report
that separate interval. Initial/final source audits and result publication are
reported in wall time, outside replay time. A buffer trial must fill at least
two measured input blocks; otherwise calibration fails instead of selecting an
unexercised capacity. The candidate permits up to 4,096 timestamp groups per
block; the original executable retains its actual 64-group limit.

Exact comparison includes summary accounting, every pair result and trade
hash, and per-scope chart rows, including first-extreme times. Technical block
counts and timing fields do not enter the financial fingerprint. Failed or
mismatching outputs remain intact. Successful duplicate pair/chart outputs and
completed benchmark checkpoints are removed only after their hashes and exact
fingerprint are recorded in `compaction.json`. Detailed financial outputs from
the first baseline and selected candidate remain available; their checkpoints
are unnecessary for completed diagnostic runs. Scheduler-phase candidate
outputs are compacted before the buffer phase to bound storage.

The original rehearsal processed about 500 records/s. At that rate the three
2.1-million-record baseline repetitions alone would take about 3.5 hours;
this is an estimate, not a measured optimization result. The 18 executions
also re-audit the 100 GB sources before and after replay, approximately 3.6 TB
of logical reads. This correctness overhead is visible separately. At review,
free disk was about 49 GiB, only about 17 GiB above the required floor. Benchmark,
smoke, synthetic endurance, rehearsal and final outputs all consume that same
free space. Every stage rechecks existing resource limits; insufficient space
must leave RESOURCE_LIMIT and cannot be represented as a completed stage.
Original datasets and earlier retained runs are never removed by compaction.

After the final candidate is frozen and local C++/Python, differential and
recovery checks pass, this is the ordered CLI workflow. Use a new candidate
build directory and new output names; these commands describe the workflow and
are not evidence that the stages have run:

```bash
set -euo pipefail
cd /opt/grid
grid_python=/opt/grid-tools/module1-py312/bin/python
grid_binary=/opt/grid-builds/module1/research-sweep-opt-final/grid_backtest
grid_runs=/opt/grid-runs/research-sweep-20261119
grid_selected="$grid_runs/filtered-selection-final-20261119"
grid_baseline="$grid_runs/optimization-baseline-20261119/grid_backtest"

"$grid_python" -m scripts.research_sweep_differential fixtures \
  --baseline "$grid_baseline" --candidate "$grid_binary" \
  --output "$grid_runs/optimization-final-differential"
"$grid_python" -m scripts.research_sweep validate --binary "$grid_binary" \
  --source-output "$grid_selected" --output "$grid_runs/optimization-final-validate"
"$grid_python" -m scripts.research_sweep_benchmark \
  --baseline-binary "$grid_baseline" --binary "$grid_binary" \
  --source-output "$grid_runs/optimization-final-validate" \
  --output "$grid_runs/optimization-final-benchmark" --max-records 2097152
"$grid_python" -m scripts.research_sweep calibrate --binary "$grid_binary" \
  --threads 32 --source-output "$grid_runs/optimization-final-validate" \
  --benchmark-output "$grid_runs/optimization-final-benchmark" \
  --output "$grid_runs/optimization-final-calibrate"

grid_source_job="$grid_runs/optimization-final-calibrate"
for grid_stage in endurance rehearsal full; do
  grid_output="$grid_runs/optimization-final-$grid_stage"
  "$grid_python" -m scripts.research_sweep "$grid_stage" --binary "$grid_binary" \
    --source-output "$grid_source_job" --output "$grid_output"
  grid_source_job="$grid_output"
done
"$grid_python" -m scripts.research_sweep_verify \
  --job "$grid_runs/optimization-final-full" \
  --selection "$grid_selected/preparation/manifest.json" \
  --output "$grid_runs/optimization-final-full/publication-audit.json" \
  --rehash-sources
```

The short calibration still runs its eight-pair smoke and bounded 64-pair
measurements. `--threads 32` fixes its candidate count; the sequential pilot
still fixes work volume. `--benchmark-output` accepts only a PASS receipt with
the same preparation, code, candidate executable, source count and 540-config
matrix. It preserves short-calibration results separately and adopts the
full-roster scheduler/buffer settings. Each later stage checks the benchmark
receipt hash and those settings again. The code identity now includes the
exact-unit implementation and benchmark/differential scripts, so earlier
validation or calibration receipts cannot admit this changed implementation.
An explicit `resume` must reference an interrupted job of this exact candidate;
there is no automatic resume after interruption or a resource stop.

The CLI and UI progress retain nested timing and resource diagnostics. The
benchmark/calibration/UI focused tests currently pass 47 checks; Ruff, mypy and
JavaScript syntax were checked locally. The fresh full Python regression with
an isolated `GRID_RESEARCH_HEAVY_LOCK` finished with **2,070 passed, 7 skipped
and the same three pre-existing fixture failures in 622.47 seconds**:
[`optimization-python-isolated-20261119T140417Z/`](/opt/grid-runs/research-sweep-20261119/optimization-python-isolated-20261119T140417Z).
Those failures are `test_manual_codec` False/True and the paired USD/BTC totals
expectation against USDT fixtures. There are no additional failures relative
to the retained baseline. The original concurrent suite attempt remains in
[`optimization-python-regression-20261119T135720Z/`](/opt/grid-runs/research-sweep-20261119/optimization-python-regression-20261119T135720Z):
it had 23 additional worker/HTTP/timeout failures while a separate diagnostic
held the global heavy-work lock. The isolated repeat removed those conflicts
without a source change. A new failure still blocks advancement. The external
`optimization-final-run-stages.sh` contains the subsequent command chain but
has not been started. No completed optimization benchmark or new historical
result is claimed by this section.

The optimized executable SHA-256 is
`70021888218af5e7fcbd9ae8163ff0ba2a03d230d502f444ceea3b5927782b4c`.
It is preserved in `research-sweep-opt-final` and installed atomically at the
existing CLI/UI default executable path; `optimization-final-install.json`
binds both versions and the retained original. This does not continue any old
checkpoint or pass the new full-roster measurement gates.

Amounts use exact lot units and monetary coefficients with denominators made
from powers of two and five. Source audit includes the exact binary32 price
denominators; pair increments and the 1/500 fee determine sufficient monetary
scales. Nothing is rounded to integer USDT. Checked signed 128-bit operations
promote to bounded big integers on overflow. Geometric prices, average cost,
TP and order rounding retain the existing exact rational implementation.
Price-only events avoid unchanged spent/fee/realized calculations. Shared input
blocks contain prepared timestamp groups and immutable valuation coefficients.
Parallel checkpoint producers stream canonical state in bounded chunks through
the existing worker pool; one writer preserves order and atomic publication.
The maximum serialization allowance is 609 MiB with 32 producers. Incremental
output hashes avoid repeated full-prefix reads during normal checkpoint saves;
recovery still verifies the complete committed prefix.

Final local evidence:

- Release CTest **13/13**, ASan/UBSan CTest **6/6**, and an instrumented dynamic
  replay matching **1,612 trades / 24 pair states** against Fraction.
- [`optimization-final-differential-r2-20261119/receipt.json`](/opt/grid-runs/research-sweep-20261119/optimization-final-differential-r2-20261119/receipt.json):
  **16/16** exact old/new/Fraction scenarios including all 540 configurations,
  numeric extremes, static/dynamic 32-thread operation, graphs and first-extreme
  dates, and an exercised warmup boundary with more than 64 groups in a block.
- [`optimization-final-validate/receipt.json`](/opt/grid-runs/research-sweep-20261119/optimization-final-validate/receipt.json):
  matching validation PASS, including **12 recovery checks**. A 4,096-market
  synthetic fixture produces configuration lines larger than two 1 MiB queue
  chunks, proving actual backpressure and exact resume. An injected file-size
  limit makes the checkpoint writer fail inside a write syscall; producers
  terminate without deadlock and no successful report is published.
- [`optimization-stage2-real64-benchmark-20261119/receipt.json`](/opt/grid-runs/research-sweep-20261119/optimization-stage2-real64-benchmark-20261119/receipt.json):
  one fixed retained-cache comparison on 64 real pairs × 540 configurations,
  **65,504 records**. Baseline replay **79.691 s**, removal of redundant rational
  work **25.316 s**, exact-unit version **15.561 s** (5.12× baseline). All exact
  fingerprints, including **1,058,400 graph rows**, match. This is preliminary
  evidence, not the required repeated 4,792-pair calibration. Output writing
  consumed 13.173 s of that small exact-unit replay.

The complete benchmark/recalibration/endurance/rehearsal/full chain is prepared
but has not started. With about 41–42 GiB free and the unchanged 32 GiB free-disk
floor, retained stages cannot all fit. The read-only
[`disk-retention-proposal-20261119.json`](/opt/grid-runs/research-sweep-20261119/disk-retention-proposal-20261119.json)
lists exact successful diagnostic files and hashes for possible lossless archival.
The storage choice is pending; no prior diagnostics have been archived or removed.

## Approved follow-up: on-demand charts and ten-minute endurance

The owner subsequently freed disk space without authorizing changes to old
artifacts, and approved a new acceleration pass. The former accelerated binary
and sources are preserved at
`/opt/grid-runs/research-sweep-20261119/optimization-next-baseline-20261119/`.
The completed `optimization-final-rehearsal` remains the measured baseline:
45,459,351 rows on 4,792 pairs and all 540 configurations, 448.127 s replay,
264.339 s initial audit, 237.342 s final audit and 143.092 s final pair output.
Replay includes 125.587 s chart output; its series occupied 6,848,313,916 bytes.
These timings overlap where stated and must not be added twice.

New CLI/UI research jobs explicitly use `chart_mode=on_demand`. This removes
series accumulation and writing from the main calculation, while preserving all
exact financial values, first timestamps of extrema, holding durations and
trade hashes. Internal validation plans and old missing-field plans retain
`eager` behavior. A requested aggregate chart replays the selected configuration
on the original entire roster and horizon, checks every pair plus venue/global
results, and caches the verified chart. The existing pair replay is retained.
Absent precomputed charts are explicitly marked, not represented as empty data.

The new acceptance policy is `optimized-600s-v1`: at least 600 seconds of
full-roster/full-matrix synthetic endurance, at least two published checkpoints,
and passing independent recovery checks. Checkpoints are requested every 120
seconds in that stage. This replaces the previous hourly gate for this chain;
it is not a claim of one-hour endurance. The seven-day rehearsal and full-history
stage remain required, with fresh state for the new build. Every receipt binds
the policy, selected manifest, code and executable. Older evidence cannot pass
the new gate merely by sharing a directory or parameter count.

Technical comparisons use the current candidate only. A bounded process-owned
batch audits sources before and after all members, preserves immutable input
identity between members and starts fresh state each time. All financial rows
are hashed even when duplicate detailed output is suppressed. A retained member
also undergoes independent semantic verification. No member is published as
complete until the batch's final hash audit succeeds. Queue, input block and
reader settings are measured in three alternating repetitions; the resource
limits and exact financial contract remain unchanged. Optional `GRID_LTO=ON`
enables checked compiler interprocedural optimization without fast-math.

The first checked on-demand executable is
`/opt/grid-builds/module1/research-sweep-on-demand/grid_backtest`, SHA-256
`559e8c256c7c6531241494bff86773c26a88252280bbc0474cd799c778a13715`.
It uses LTO without fast-math and was installed at the existing research UI
default executable path. The retained source identity is
`1c99a993904506aab6826cd006efc4923ad5a0b20bb19645405c251097037f72`.

Local evidence for this build:

- Release and LTO CTest: **13/13 each**, retained in
  `optimization-next-local-checks/`.
- `optimization-next-final-differential/receipt.json`: **16 exact comparisons**
  against the retained accelerated baseline and independent Fraction reference,
  including fine minimum-cost boundaries and all 540 configurations.
- `optimization-next-validate/receipt.json`: PASS, including **13 recovery and
  failure checks** and eager/on-demand financial equality.
- `optimization-next-python-regression/receipt.json`: **2,109 passed, 7 skipped**;
  the same three pre-existing failures remain (two legacy manual-codec fixtures
  and the real paired-totals fixture). Their assertions match the earlier
  baseline. The final runner changes additionally passed 64 focused tests,
  Ruff and mypy; this is not a claim that the full suite is green.
- `optimization-next-python-regression/actual-charts-final-r2/receipt.json`:
  actual C++ aggregate replay matches eager chart bins, exact financial results
  and hashes, preserves the original time window, and reuses the checked cache.

The three-repeat LTO probe used 64 real pairs and a small fixed workload;
replay medians were 0.270 s without LTO and 0.247 s with LTO. These short timings
select the candidate, not a reliable full-study speedup claim. Source-audit
probes with 4/8/16/32 readers favored 32 on the same retained-cache subset.
The full-roster settings batch in `optimization-next-benchmark/` passed all
36 members: 654,360 source rows each, including 286,901 fixed warmup rows and
367,459 measured rows. Exact pair and aggregate fingerprints match, and the
largest blocks filled at least twice in the measured portion. Selected settings
are 32 calculation threads, dynamic configuration scheduling, 16 MiB input blocks,
4,096 records per source reader, 4,096 timestamp groups and 32 audit readers.
Median replay was 6.794 s versus 7.887 s for static scheduling with the same
16 MiB/4,096 settings. A 16,384-record reader was within 5%, so the smaller
reader was retained. These are fixed short-workload comparisons, not full-history
forecasts. Environment notes record the research UI startup during repetition
zero and unrelated host work during the final repetition; the OS cache was
retained and the host was not isolated.

The prepared `optimization-next-chain/` applies the common 32 GiB output budget
across endurance, rehearsal and full stages by passing each stage the remaining
budget. No old artifacts are removed. New endurance, rehearsal and full-history
results must be reported from their actual receipts; the prepared chain alone
is not evidence that they ran or passed.

Timing limitations remain explicit: input decoding, exact price preparation and
timestamp merging share one combined timer; trade and metric CPU work is not
instrumented with per-event clocks. Big-integer input memory is estimated, while
the worker's actual RSS is checked independently. Artifact sizes are periodically
reconciled with the filesystem. Checkpoint publication still occurs at a common
safe boundary, with bounded parallel preparation and one ordered writer.

The first full-roster synthetic endurance exposed an additional measured cost:
an 18,516-sample user-space profile attributed about 54% to per-trade OpenSSL
digest-provider lookup, including shared locks. Reusing the context alone did
not avoid that lookup. The worker was deliberately interrupted directly and
saved an intact checkpoint after 107,023 rows; the chain stopped before rehearsal
or full history. Its failed wrapper receipt records the requested exit code 3,
not successful endurance. These artifacts remain in `optimization-next-chain/`.

The narrow follow-up binds SHA256 to each thread's context once, then resets
that context with a null algorithm argument; the digest bytes remain unchanged.
It also publishes RUNNING before the first block. The replacement executable is
`/opt/grid-builds/module1/research-sweep-on-demand-r2/grid_backtest`, SHA-256
`51804346020bd83ef10688bc3e76debbfa718ddc4a70393ccc5287df7fdc5e49`, with source
identity `55a50a338ee09b942c2decc2324b18cee238119d086bea702d0ca3e3b5e681b9`.
It passed CTest 13/13 and a fresh `optimization-next-r2-validate` including all
13 recovery checks. A separate 513-step chained binary-payload probe matches
both the former implementation and independent SHA256. The actual threaded
speedup still requires the replacement workload and profile.

The new `optimization-next-r2-{benchmark,calibrate,chain}` artifacts bind the
replacement identity. Earlier checkpoints are not resumed with it. The old
local Python suite remains applicable to unchanged Python code, while the
engine-dependent validation and performance gates are repeated for this binary.

The R2 full-roster settings batch passed all 36 members and chose the same
32/dynamic/16 MiB/4,096-reader settings. Median replay (including the identical
warmup) fell from 6.793593403 s to 3.127485718 s, or 2.172 times faster on this
654,360-row workload. `optimization-next-r2-comparison.json` binds both receipts:
all 2,587,680 canonical pair rows and aggregate/configuration hashes are exactly
identical. This is separate from the pending seven-day overall speed comparison.
The 14 bound implementation files are copied under the R2 executable's `source/`
directory, each checked against the validated study manifest.

The R2 dense synthetic profile confirms that provider lookup and its shared locks
are gone: trade hashing accounts for about 0.8% of samples. Its first block now
spends about 91% in intermediate rational normalization while preparing BUY
levels. This is a deliberately dense synthetic workload, not a whole-history
profile. R2 was explicitly stopped directly at the C++ worker and published its
fourth checkpoint after 3,526,936 rows and 464.871 seconds; its wrapper FAIL is
the expected diagnostic exit 3. It did not pass the 600-second gate or start
rehearsal/full history. All artifacts remain in `optimization-next-r2-chain/`.

The final narrow follow-up computes fixed-tick BUY rounding by exact integer
product and floor division, avoiding normalization of two unused intermediate
fractions. It normalizes the final order price once. Conservative bit-size
checks fall back to the old calculation on local copies; neither the 131,072-bit
bound nor immutable shared operands are relaxed. Significant-digit Bitfinex
rounding remains on its previous path.

The R3 executable is
`/opt/grid-builds/module1/research-sweep-on-demand-r3/grid_backtest`, SHA-256
`7612a717178a2f6d01b19c3c339cd0c777fb317b8ce31ae63c578df9126070a1`, with source
identity `c9849829d404d98c74f50da62cb03dc0633c2939113d5f7fd583632b04157a62`.
It passes CTest 13/13 and the focused integer tests under ASan/UBSan. These include
all 20 steps and 184 levels, tick neighbors/equality, native-to-big promotion,
valid large-intermediate fallback, genuine bound refusal and concurrent reads.
`optimization-next-r3-validate` passes all six primary checks and 13 recovery/
failure checks. `optimization-next-r3-rounding-differential.json` records exact
R2/R3 equality for the six retained fixtures, including all 540 configurations,
charts, extrema dates and trade hashes. Fourteen bound source files are retained
beside the binary. Fresh benchmark, calibration and chain evidence use the
`optimization-next-r3-` prefix; prior checkpoints are never resumed by this build.

The R3 full-roster benchmark passes all 36 members with the same 654,360 rows
and exact 2,587,680 pair-row fingerprint as R1/R2. Its selected median replay is
2.753052884 seconds (R2: 3.127485718; R1: 6.793593403), with 32 dynamic workers,
16 MiB blocks, 4,096 source-buffer records and 32 audit readers. These are short
warm-cache measurements on a shared host; they do not establish full-history
throughput. `optimization-next-r3-comparison.json` binds the three receipts.
Fresh short calibration passes, and R3 is installed atomically at the UI's
existing default executable path. The R3 chain now requires the saved exact
seven-day baseline comparison, including full pair-file hashes, before starting
the full-history stage. Nine offline driver checks cover this additional gate
and the cumulative output budget. Current stage status remains in
`optimization-next-r3-chain/progress.json`; a running stage is not a completed
research result.

The R3 endurance profile (`optimization-next-r3-chain/profile/analysis.json`)
contains 18,607 samples at 49 Hz over 12 seconds, with no lost samples and about
31.6 active CPUs. Provider-fetch/shared-lock symbols are absent. It samples
blocks 7–14; the older profiles sampled the first block, so their percentage
breakdowns must not be treated as matched speed measurements. Canonical trade
rendering/hashing and exact accounting now account for most sampled work.
The separately retained first-block comparison verifies equal normalized plans,
all declared source hashes/rules, 540 configurations and the identical 107,023-row
boundary: R1 strategy time was 223.845755780 seconds and R3 11.965716533 seconds.
The observed 18.707-fold reduction applies only to that dense synthetic block,
not to the real-history study. Both profiles and failed/interrupted prior runs
remain intact.

R3 endurance is complete: 4,792 sources × 540 configurations, 28,748,994
synthetic records, 607.831857389 seconds of replay and five published checkpoints.
Engine wall time was 615.133313834 seconds; the wrapper including fixture
generation took 669.674 seconds. Checkpoint work totaled 35.651 seconds, and the
reported final worker RSS was about 3.18 GiB. All 13 fresh recovery checks remain
bound through the validation receipt. This passes the amended ten-minute gate,
not the superseded one-hour test. The chain proceeded to the real seven-day
rehearsal using the same selected settings.

The R3 real seven-day rehearsal and its independent comparison now pass.
All 45,459,351 window records were processed for 4,792 pairs and 540
configurations. Every aggregate/venue financial value, extrema date, counter
and trade hash matches the preserved `optimization-final-rehearsal` baseline.
The 2,587,680 canonical pair rows are byte-identical (1,867,291,464 bytes,
SHA-256 `b50c46c397beacdfd55c4c3f26eaff4746f76cba90f92d518d3ada3167a3c537`).
The saved proof is `optimization-next-r3-chain/rehearsal-comparison.json`.

Measured replay time fell from 448.127 to 137.506 seconds (3.259 times faster),
engine wall time from 1,099.486 to 200.758 seconds (5.477 times faster), and
wrapper wall time from 1,104.228 to 202.531 seconds (5.452 times faster).
Initial full-source audit took 28.875 seconds and final full-hash verification
25.346 seconds; final output took about 7.899 seconds. The former 6,848,313,916
bytes of eager chart series are absent. These measurements use the same history
and exact outputs on the existing shared host; they are not cold-cache or
isolated-device benchmarks. Separate fixture tests establish eager/deferred
graph equality; the seven-day comparison checks financial results, not graphs.

After that comparison passed, the chain started a fresh full-history run at
`optimization-next-r3-chain/full/`: 4,173,223,584 source records, 4,792 pairs,
seven venues and 540 configurations. Its plan has no window, row or duration
cutoff, uses 32 dynamic calculation workers and on-demand charts, and requests
checkpoints every 900 seconds. It retains the common chain output budget and
resource guards. Full replay completed with all 4,173,223,584 records and all
2,587,680 pair/configuration result rows. The independent audit rehashed every
source and reported `VERIFIED`; the additional publication gate also reported
`VERIFIED`. The full wrapper took 10,734.492 seconds (2 h 58 min 54 s), followed
by 179.856 seconds of independent verification. Full-stage start to verified
publication was about 3 h 1 min 55 s, ending on 2026-11-19 at 23:19:29 Moscow
time. Eleven checkpoints were published. Final worker RSS was about 3.17 GiB;
this is the final observation, not a recorded peak. Full-stage engine artifacts
occupy 5,973,026,166 bytes; the complete new chain remains within its 32 GiB
budget. No resource-limit or duration-stop status was reported.

The additional publication gate ran as
`grid-research-sweep-next-r3-publication-20261119.service`. It waited for that
owned chain without a deadline and compared the independent auditor's pair-file
SHA and row count with the engine fingerprint, also checking byte count and
summary/executable/manifest bindings. This closes a gap where the auditor
calculated the pair SHA but did not compare it with the engine's saved value.
The gate reads metadata and small identity files only; it does not reread the
pair file or historical sources and does not alter the frozen running build.
Its 16 offline success/failure checks pass, including owner exit/PID reuse,
missing reports, changed identities and hash/count mismatches. Waiting status
is `optimization-next-r3-chain/final-publication-progress.json`; the final
completion proof is `optimization-next-r3-chain/final-publication.json` with
status `VERIFIED`. The internal chain status alone is not that additional proof.
The final pair-file SHA-256 is
`a70279d4ff7b191d81c4c884ddaea68a013874db692cf1fbe1034567fc55da54`,
with 2,587,680 rows and 1,893,806,220 bytes, matching both engine and independent
auditor. Both owned systemd processes exited successfully. The numerical
results remain an assumption-based research simulation; on-demand chart series
have not been generated for all configurations.

## Expanded exchange/global TP matrix (2026-11-20)

The new `aggregate_tp_v1` research mode implements the seven completed owner
decisions. It preserves the source roster, source bytes, minimum-buy rules,
per-pair TP, strict ordinary order crossings and exact 0.2% fees of the original
study. It changes only the new research configuration and aggregate exits.

The full Cartesian product has 20 grid steps, 27 per-pair TP values, 28 exchange
TP choices and 28 global TP choices: **423,360 configurations**. Each aggregate
axis contains disabled plus 2–15% in 0.5 percentage-point increments. Within a
configuration, one exchange percentage applies independently to every venue.
Configuration order is grid step, pair TP, exchange TP, global TP, with disabled
before enabled values. The off/off members keep their original `sXX-tXX` IDs;
other members add the two aggregate-axis identifiers. No profitability ranking
or candidate pruning is applied.

At each common O/H/L/C point, ordinary pair buys and sells finish first. The
engine observes the lifetime metrics and attained peak simultaneous `spent` of
each current scope cycle before checking aggregate exits. Global TP has priority;
only when it does not trigger are individual exchange TPs evaluated. Equality
triggers these aggregate exits; ordinary pair BUY/SELL crossings remain strict.

The aggregate target uses that cycle's net realized result, marked open result,
paid fees and the estimated fee for closing every remaining position, relative
to the cycle's attained peak `spent`. It never uses a future capital maximum or
current `spent` as the denominator. For example, a 1,000 USDT cycle peak and
100 USDT after all closing fees meet a 10% target even if only 600 USDT is still
invested. A cycle with zero attained peak cannot trigger. The comparison uses
exact scaled integers and cross multiplication; it does not divide fractions
or rescan the portfolio at every point.

An aggregate exit sells every open position in its scope immediately at its
last known exact source price, including a stale quote or a pair whose history
has already ended. This is an explicit new research assumption. Such a trade
records both its execution time and `quote_timestamp_ms`; it does not make the
quote fresh. Its fee is charged once. Ordinary sales in the same point are
already accounted for and cannot be sold again by a higher scope.

After an exchange exit, only that exchange's cycle baselines and peak reset;
the global cycle retains its accumulated result. A global exit resets all scope
cycles. Every pair in the exited scope, including an already empty pair, waits
for its next actual observation and then buys a fresh minimum lot at that price.
The next O/H/L/C phase qualifies if that pair has an observation there. A pair
with no later observation cannot rebuy from its retained quote. Lifetime totals,
fees, peaks, drawdowns, dates and trade hashes never reset. Completed-cycle
counts increase only for cycles which previously had nonzero peak `spent`;
resetting a venue which has not started trading does not invent a completed
trading cycle. Scope baselines and pending pair reseeds are checkpointed.

### Bounded execution and interfaces

The expanded CLI actions are `matrix-prepare`, `matrix-validate`,
`matrix-calibrate`, `matrix-endurance`, `matrix-rehearsal`, `matrix-full`,
`matrix-resume` and `matrix-chart`. They use the existing research worker and
heavy-job lock. The research UI code supports the same action family and
bounded result pages; deployment status is separate from these local changes.
The separate default executable is
`/opt/grid-builds/module1/research-sweep-monthly-v5/grid_backtest`; the earlier
`research-sweep-tp-v2` executable,
540-configuration workflow and retained results remain separate.

For example, preparation over the existing admitted seven-venue roster is:

```sh
/opt/grid-tools/module1-py312/bin/python -m scripts.research_sweep matrix-prepare \
  --source-output /opt/grid-runs/research-sweep-20261119/filtered-selection-final-20261119 \
  --output /opt/grid-runs/tp-matrix-prepare \
  --threads 32 --scheduler dynamic --block-bytes 16777216 \
  --reader-buffer-records 4096 --audit-threads 32 --batch-size 1024 \
  --numa-interleave-nodes 1,5
```

The NUMA option explicitly interleaves this worker's memory over the selected
allowed memory nodes. It is disabled by default for portable execution. It does
not set CPU affinity or change the host policy; the node list and launcher hash
are bound to the study and checkpoint compatibility.

This is a command example, not evidence that those stages have run. Subsequent
stages receive a fresh output directory and the preceding job through
`--source-output`. Matching validation, calibration, endurance and rehearsal
receipts are required before `matrix-full`. Settings, code, executable, rule
snapshot and source manifest are bound by `matrix-study.json`; old 540-stage
receipts cannot satisfy the expanded study's gates.

The default batch contains **1,024 configurations**, giving 414 batches for the
complete matrix. The CLI accepts 1–8,192 configurations per batch subject to the
existing memory limits; it never places all 423,360 pair-state sets in RAM.
Inside a batch, 32 persistent calculation workers own configurations and share
two bounded immutable source buffers. `matrix_batch` is a distinct C++ mode:
it requires all seven venues and full source histories and rejects history
windows, record caps and duration stops. The Python rehearsal explicitly uses
a diagnostic seven-calendar-day window instead.

Calibration runs three short repetitions over up to 64 venue-balanced sources,
at most 65,536 records, and **540 deterministic representative configurations**.
Those representatives cover every original grid-step/pair-TP combination and
every value on both new axes; they are not all 423,360 interactions. The current
calibration retains the requested technical settings and does not claim an
unmeasured optimum. The owner subsequently required the load stage to process
**all 423,360 configurations**, superseding its earlier 540-representative load
policy. The `complete-matrix-600s-v2` gate runs every configuration in bounded
batches on the same complete deterministic synthetic price history (96 bars
per source before declared gaps), using every admitted pair ID, venue and rule.
It requires at least 600 seconds of summed observed complete-batch replay time,
two durable checkpoints and exact uninterrupted/resumed equivalence of a full
batch. Recovery-probe time is excluded from the 600 seconds. It does not demand
600 seconds for each of the 414 batches. Counts, batch intervals, record coverage,
source identity and compressed result checksums are verified before acceptance.
Old 540-representative load receipts cannot satisfy this policy. Historical
rehearsal and full replay also process **all 423,360 configurations**. No hourly
endurance pass is implied by this minimum ten-minute gate.

Each batch commits its results and receipt in one SQLite transaction. Only
newly generated, marked scratch belonging to that successfully committed batch
is removed after payload readback. Failed or uncommitted batch artifacts remain
available. Prior study outputs and original datasets are never cleanup targets.
An explicit resume copies the verified committed catalog and resumes the
compatible unfinished batch from a saved checkpoint. It does not rerun committed
configurations or resume automatically after reboot. The same RSS, available
RAM, free disk and artifact limits apply; the current 64 GiB artifact limit covers the
current job's catalog and scratch, not every retained earlier research job.

### Binary results and details on demand

`results.sqlite` stores an indexed row per configuration, containing financial
totals for the portfolio and every venue, scope-cycle state, extrema and dates,
trade hashes and the per-configuration fingerprint of every pair result. It
does not retain billions of detailed pair rows. Result pages are limited to
200 configurations; Python does not load the full matrix into one JSON object.

The payload uses positional MessagePack fields with zlib level 3 compression.
Exact monetary values remain canonical rational strings inside the binary
payload; no conversion to floating point or rounding is introduced. Trade
digests use 32 raw bytes. SQLite supplies the ordinal/configuration indexes and
atomic batch commit. A SHA-256 of each uncompressed payload detects corruption;
decoding has a fixed per-configuration bound. Publication verifies complete
ordinal/configuration coverage and committed batch receipts before marking the
catalog complete.

A storage-only test on the **540 real financial summaries from the completed
original full run** is retained in
[`tp-codec-kmae316c/measurement.json`](/opt/grid-runs/tp-codec-kmae316c/measurement.json):

| Representation | Bytes |
|---|---:|
| Canonical JSON | 3,346,546 |
| Positional MessagePack before compression | 2,274,209 |
| Compressed payloads, zlib level 3 | 1,076,960 |
| Complete SQLite file in this test | 1,728,512 |

Every value survived exact encode/decode comparison; the measured combined
encode/decode time was about 0.081 seconds. Three compression-only repetitions
also compared levels 1, 3 and 6. This test used the old financial results with
aggregate fields explicitly null. Linear expansion at those same row sizes
would occupy about 1.36 GB of SQLite storage for 423,360 rows; it is only a size
estimate. New aggregate-cycle fields and different result magnitudes can change
the actual size. This measurement neither ran the new strategies nor measures
their historical runtime.

`matrix-chart --config-id ID --scope all|venue:VENUE|pair:SOURCE_ID` reconstructs
one selected configuration over the original complete source roster and its
original historical window. Even a requested single-pair graph needs the whole
roster because its exits depend on the exchange and portfolio. The replay must
match every configuration financial result, cycle state, trade hash and pair
fingerprint before returning details. Selected-pair series include aggregate
exit effects at their actual simulation times; the detailed pair result retains
its last quote date separately. Verified generated graphs and details are
cached for repeated views.

### Validation and remaining performance limits

The C++ focused tests cover exact equality after all fees, global-over-venue
priority, immediate stale/EOF closing, delayed reseeding, venue-only cycle reset,
checkpoint restoration, compact fingerprints, full-roster selected-pair graphs
and admission limits. Release/LTO CTest passes 13/13. The retained
[`tp-offoff-parity-pulhrkw2/verification.json`](/opt/grid-runs/tp-offoff-parity-pulhrkw2/verification.json)
compares all 540 original configurations on eight short synthetic sources
covering seven venues: the old R3 executable, the new legacy mode and the new
matrix off/off mode produce identical financial values, all 4,320 pair rows and
trade hashes. This is a short correctness comparison, not a full-history speed
measurement.

Fresh CLI preparation and validation are saved under
[`tp-matrix-accepted-__ydp2mt`](/opt/grid-runs/tp-matrix-accepted-__ydp2mt/validate/receipt.json).
The accepted roster contains 4,792 sources and the manifest declares all 423,360
configurations. The independent Fraction check covers eight synthetic sources
and eight configurations: 64 pair results and 24,536 trades match at one and
32 threads and after checkpoint continuation. Compact fingerprints and binary
round trips preserve every compared financial value. The focused Python research
sweep suite passes 195 tests; Ruff, formatting, and strict targeted mypy pass.
The [complete Python suite](/opt/grid-runs/tp-full-python-suite-y9px1a38/result.json)
reports 2,132 passed, seven skipped and the same three pre-existing failures:
the two manual-codec historical byte-hash expectations and the paired-totals
USD/BTC-versus-USDT fixture expectation. The full suite is not labelled green.

The [short real-source calibration](/opt/grid-runs/tp-matrix-accepted-__ydp2mt/calibrate/receipt.json)
used 64 sources, 540 representative configurations and 65,504 records per repeat,
with 32 dynamic workers, 16 MiB blocks, 4,096-record readers and 32 audit readers.
All three result fingerprints match. Median engine replay time was 0.271 seconds;
median wrapper time was 1.005 seconds. This is a small warm-cache integration
measurement, not a reliable full-history runtime estimate or proof of an optimal
thread/buffer setting. It retains the requested settings without profit-based
selection.

The engine reuses maintained financial sums, skips aggregate trigger work when
disabled, and walks positions only when an aggregate exit actually occurs.
The common reader prepares venue-presence masks once; workers with graphs off
skip metric/trigger work for venues without an observation. Empty chart/trace
output passes are skipped. These optimizations preserve eager chart observations
and all original off/off values. No precision relaxation or `fast-math` is used.

A material finalization cost remains: to retain an exact replay-verifiable
pair fingerprint, C++ still renders and hashes canonical pair rows even when it
does not save those rows. Across the full expanded matrix this covers about
2.03 billion rows. Binary storage removes their retained disk cost but does not
remove that computation. Full source identity audits also remain before and
after each batch. The expanded strategy runtime and resource peaks have not
been measured on complete history; no old 540-run acceleration factor is claimed
for the new workload. At this documentation update, the expanded 600-second
endurance, all-configuration seven-day rehearsal and full-history run have not
been performed. Their gates remain required before new complete results can be
published.

## Performance follow-up: aggregate matrix, 2026-11-20

The owner requested a complete performance investigation and explicitly excluded
further UI work. This follow-up changes the research calculation, CLI orchestration
and local validation helpers. Baseline executable/source copies, profiles and
every measurement are retained under
[`tp-perf-opt-5b8crt0c`](/opt/grid-runs/tp-perf-opt-5b8crt0c).
Original histories, snapshots, old runs and trading rules are retained.

The investigation covered source reads and verification, timestamp merging,
price-only accounting, ordinary/aggregate trades, numeric conversion, scheduling,
report generation, binary storage and checkpoint save/restore. Two different
profiles matter: ordinary historical observations spend most CPU on price and
metric updates, while a volatile synthetic stream spends much more on orders,
exact grid arithmetic and trade text. Increasing input buffering cannot remove
those computation costs. A full-roster probe used about 31.5 worker CPUs with
roughly 1.2% of worker capacity waiting at block boundaries.

The implemented changes are:

- Cache the trade-dependent cash basis and the current drawdown threshold.
  Price observations retain exact valuations and first extrema dates while
  avoiding repeated subtraction of unchanged financial values.
- Cache the aggregate-cycle baseline contribution to its TP threshold. Preserve
  inclusive crossing, exit fees, ordinary/global/venue ordering and all resets.
- Keep checked native integer paths small enough for compiler inlining; retain
  the same overflow promotion, exact division and bounded BIGNUM fallback.
- Prepare fixed-tick product components once per shared grid step/precision.
  A bounded per-worker cache also reuses exact levels and strict float32 cutoffs
  for repeated anchors. Only native canonical prices enter that cache; wide
  values and significant-digit rules retain the exact fallback.
- Render native integers in decimal chunks and native Rational components
  directly, avoiding BIGNUM materialization and temporary strings. Reuse bounded
  immutable numeric trade text across equal monetary-scale/amount-tick groups.
  Config/source identity, timestamps, sequence and both hashes are still produced
  for every actual trade. Cached and uncached results are compared explicitly.
- Serialize canonical pair rows directly into reusable buffers. In compact matrix
  runs, each worker hashes its own exact pair bytes. The summary now binds their
  ordered metadata with `pairs_fingerprints_sha256` and
  `pairs_hash_scope=per_configuration`; it does not invent `pairs_sha256` for an
  absent combined file. Individual pair fingerprints and all trade hashes retain
  their original bytes. Retained pair files still have their full SHA-256.
- Save only independent checkpoint financial state, reconstructing derived
  values on restore. Restore and verify configurations in bounded groups on the
  existing worker pool; preserve ordered checkpoint/prefix hashes, source checks
  and previous-generation fallback. Restore progress and elapsed time are exposed
  through CLI artifacts.
- Wait for child completion instead of adding a fixed half-second delay. Matrix
  workers read the saved summary and suppress its duplicate stdout serialization.
- Generate the synthetic load histories from their 48 immutable byte templates,
  bounded by 64 MiB. Each source still gets its own file, unchanged raw bytes,
  timestamps, gaps and SHA-256. This changes fixture preparation, not the
  independent Fraction calculation.

All caches are disposable, bounded and private to a calculation thread. None
contains shared mutable financial state or is required for recovery. Runtime
memory/disk floors, exact arithmetic, source admission and durable publication
remain enforced. Full histories and the full matrix's states are not loaded
into RAM. The final quantitative report and fresh admission receipts are stored
with this follow-up; short benchmark speedups are not a full-history duration
claim. Necessary exact valuation, per-trade hashes and source-integrity work
remain part of the calculation.

Fresh comparison uses three alternating repetitions with new states and warm
file caches. The final executable is
`b887867df28aa7c205ad673b27e5e9cc653b37ccbb1afcb211f1dc70eec87d6b`.
All exact configuration values, cycle states, pair fingerprints and trade hashes
match the retained pre-optimization executable in each measured workload.

| Work measured | Before, median | After, median | Ratio |
|---|---:|---:|---:|
| Strategy, 64 real-source prefixes, 1,006,077 bars × 540 configurations | 7.359 s | 4.616 s | 1.59× |
| Strategy, volatile synthetic stream, 64 markets × 540 configurations | 1.103 s | 0.461 s | 2.39× |
| Pair-result preparation, 4,792 markets × 540 configurations | 1.672 s | 0.144 s | 11.61× |

These rows measure their named components. Whole-process medians, input and
result fingerprints are retained in
[`final-measurements.json`](/opt/grid-runs/tp-perf-opt-5b8crt0c/final-measurements.json).
The complete synthetic-source preparation, including file writes, improved from
0.387 to 0.085 seconds on 512 sources × 2,048 bars; all bytes and metadata match.
An intermediate save-only comparison reduced checkpoint bytes by 16% and save
time by 19%; its exact conditions are in `checkpoint-measurements.json`.

The large recovery check used **1,024 configurations × 4,792 markets**. Each build
resumed its own checkpoint. The optimized continuation processed the same
129,386 records and reproduced all original exact results and trade hashes.
Its total continuation time was 23.63 seconds versus 68.67 seconds before;
the new restore stage itself took 14.00 seconds. Observed RSS was about 3.8 GiB.
See [the bound recovery receipt](/opt/grid-runs/tp-perf-opt-5b8crt0c/final-batch1024-verification.json).

Fresh validation passes 13 CTest tests, 196 focused Python tests, 13 independent
recovery/fault checks and two ASan/UBSan tests. The Fraction validation compares
one and 32 threads, checkpoint continuation, both derived caches disabled and a
wide-money-scale cache bypass.

The fresh full-roster load test completed **605.72 seconds of replay** on
4,792 synthetic markets and 540 representative configurations, processing
10,473,784 records and saving five checkpoints. Restore and continuation passed:
the restored process advanced to 10,580,806 records; restore itself took 8.07
seconds. This is the approved ten-minute test, not an hour-long soak or a replay
of all 423,360 configurations. The executable and every bound code file were
rechecked against the final validation/calibration receipts.

During strategy calculation, the load test used an average 30.98 worker CPUs;
block-boundary waiting was 2.40% of their capacity. Input decoding, preparation
and merging took 5.79 seconds, checkpoint saves 27.32 seconds (4.51% of replay),
and pair-result publication 0.13 seconds. Load/recovery RSS remained below 2.7
GiB, and available memory and disk stayed above their required floors. These
are observed synthetic-load timings, not an isolated throughput benchmark;
ASan/UBSan tests overlapped roughly its first 107 seconds.

The final CPU profile still contains exact order/grid arithmetic, valuations,
trade hashing and object allocation. Those costs are not a claim that every
possible future optimization has been exhausted. Full input histories remain
streamed and the full expanded historical matrix has not started.
The completed [performance report](/opt/grid-runs/tp-perf-opt-5b8crt0c/PERFORMANCE_REPORT.json)
and [load/recovery receipt](/opt/grid-runs/tp-perf-opt-5b8crt0c/acceptance-final/endurance/receipt.json)
retain the measured scope, resource observations and compatible identities.

### Проверка точности и отбор следующих ускорений

В этой серии рассмотрены 40 предложений. Из десяти реализованных пробных изменений в рабочем варианте оставлены четыре: короткий путь переоценки без сделки, заранее вычисляемый точный порог общего TP, создание текста ошибки только при отказе и одно последовательное обновление SHA вместо двух. Для проверки диапазона целых сохранён вспомогательный метод определения их разрядности. Дополнительно выбран явный режим распределения памяти между NUMA-узлами 1 и 5 этого сервера; переносимый режим запуска по умолчанию сохранён. Новые исследования допускают до 64 GiB артефактов; предел RSS 64 GiB и минимальные свободные память и диск по 32 GiB сохраняются. Старые планы и контрольные точки не переписаны; лимиты новых исследований входят в их идентификатор.

Безопасность изменения и полезность для скорости проверялись отдельно. Для каждого пробного этапа выполнялись три чередующихся запуска предыдущей и следующей сборки с одинаковыми входами и свежим состоянием. Во всех этих сравнениях совпали все поля результатов конфигураций, включая точные деньги, даты экстремумов, состояния циклов, хеши сделок и контрольные отпечатки результатов пар. Совпадение с предыдущей сборкой дополняется независимым Fraction-эталоном и проверками восстановления; одна только одинаковая прибыль недостаточна.

В таблицах коэффициент больше 1 означает ускорение расчёта, меньше 1 — замедление. Это отношение медианного времени предыдущей сборки к новой. Например, 1,17× означает примерно на 17% больше работы за секунду, а сокращение времени — примерно на 14,5%. Коэффициенты отдельных этапов нельзя перемножать: это измерения соседних накопительных вариантов, а итоговый выбранный набор проверялся отдельно.

| Проверенное изменение | Условие сохранения результата | Реальные 64 пары / частые сделки на 64 парах | Решение |
|---|---|---:|---|
| Короткий путь цены без сделки | Вход уже состоялся, нет пересечения BUY/SELL, количество и денежное основание неизменны. При движении цены сохраняются переоценка, длительность удержания и первые даты экстремумов | 1,085× / 1,012× | Оставлено |
| Точный порог общего TP | Граница пересчитывается после сделки, нового пика `spent`, сброса и восстановления. Срабатывание при равенстве и порядок глобального/биржевого выхода сохраняются | 1,092× / 0,992× | Оставлено |
| Повторное использование коэффициентов денежных масштабов | Повторно используется только результат умножения на точно одинаковые коэффициенты; единичный коэффициент проверяется точно | 0,990× / 0,994× | Удалено из выбранного варианта: выигрыша нет |
| Отложенное создание строки ошибки | Все проверки и причины отказа остаются; строка создаётся только при отрицательном результате проверки | 1,028× / 1,175× | Оставлено |
| Постоянный точный множитель глубины 0,4 | Значение равно прежнему; объект отдельный для каждого потока, без совместного изменяемого состояния | 1,012× / 1,043× | Не оставлено: преимущество меньше принятого порога 5% |
| Запись времени и номера сделки прямо в строку | Десятичные байты знаковых/беззнаковых чисел должны полностью совпадать с прежними | 1,019× / 0,983× | Не оставлено: нет устойчивого выигрыша |
| Передача уже вычисленных стоимости и комиссии общей продажи | Используются ровно значения той же сделки, цены и денежного масштаба | 0,933× / 1,009× | Не оставлено: замедление реального участка |
| Одно обновление SHA для предыдущего хеша и JSON | Обе цепочки хешей сохраняются; в SHA поступают прежние байты в прежнем порядке; trace исключает служебный префикс | 1,055× / 1,034× | Оставлено |
| Прямой расчёт фиксированного SELL в тиках | Только точная арифметика и прежнее округление вверх; значащие цифры Bitfinex остаются на прежнем пути; большие промежуточные значения переходят к прежнему расчёту | 0,939× / 1,000× | Не оставлено. Дополнительное сравнение на 4 792 парах также показало замедление |
| 64-битный алгоритм сокращения подходящих дробей | Применяется только при попадании обоих целых в диапазон, иначе прежний алгоритм | Около 1,000× / 1,007×; первый реальный замер имел пересечение с компиляцией и не принят как доказательство выигрыша | Не оставлено: полезного ускорения бэктеста не показано |

Прямой SELL ускорил изолированный числовой микротест в 8,72 раза, а сокращение дробей — в 2,04 раза. Это не улучшило весь бэктест. Отдельное сравнение выбранной сборки с добавлением прямого SELL на 4 792 парах × 1 024 конфигурации дало 5,640 → 6,519 секунды расчёта, то есть 0,865× и увеличение времени примерно на 15,6%. Финансовые результаты совпали, но такое изменение не включено.

Для нового порога TP дополнительно выполнено 36 550 прямых сравнений с прежним точным условием. Они покрыли 12 000 обращений к уже вычисленной границе, знаковые денежные основания, нулевой и отрицательный порог, равенство и соседние значения, восстановление поверх устаревшего кэша и значения у предела 131 072 бит. В 103 случаях прежний алгоритм отказывал по числовому пределу; новый отказал так же, включая текст ошибки. Это проверка фактического внутреннего `Cycle` без добавления тестового API в производственный код.

Выбранные четыре изменения отдельно сопоставлены с исходной сборкой v3:

| Одинаковая работа | Было / стало: расчёт | Ускорение расчёта | Было / стало: весь процесс |
|---|---:|---:|---:|
| Реальные 64 пары, 1 006 077 записей, 540 конфигураций | 4,424 / 3,780 с | 1,170× | 4,971 / 4,257 с |
| Частые сделки: 64 синтетические пары, 119 205 записей, 540 конфигураций | 7,421 / 6,316 с | 1,175× | 7,803 / 6,703 с |
| Реальные 4 792 пары всех семи бирж, 1 044 187 записей, 1 024 распределённые конфигурации | 7,223 / 6,648 с | 1,087× | 10,919 / 10,210 с |

Последний случай обработал восемь полностью заполненных блоков по 16 MiB, включал фиксированный предварительный участок и оба режима точности цены. Состояния всех конфигураций совпали. Это короткие замеры с тёплым файловым кэшем; они не устанавливают скорость полной истории всех 423 360 конфигураций. Сравнения PGO и машинного кода `znver3` завершены: для полного состава сохранена переносимая сборка. Технические сравнения завершены: сохранены 32 потока, динамическая очередь, блоки 16 MiB, исходные буферы по 4 096 записей, 32 потока аудита и пакеты по 1 024 конфигурации. Выбрано явное распределение памяти по NUMA-узлам 1 и 5. Два варианта расположения полей и увеличение пакета отклонены по результатам измерений.

Остальные 30 предложений:

| Предложение | Что требуется для безопасности | Эффект и решение на этом этапе |
|---|---|---|
| Отдельная оптимизация точности Bitfinex | Проверить переходы значащих цифр вверх и вниз, соседние float32, прежние цены BUY/SELL и хеши | Отдельного замера нет; прежний точный путь сохранён |
| Кэш минимального лота | Ключ включает цену, все правила количества/стоимости и масштаб; большие значения проверяются как прежде | Выигрыш неизвестен; не добавлен без подтверждённой необходимости |
| Размер и включение существующих кэшей | Кэш — только производные данные; выключение не меняет результаты и восстановление | Новое отключение обоих кэшей дало 0,9996× на полном составе, результаты совпали; существующие кэши сохранены |
| Параллельная обработка независимых цепочек SHA | Не менять зависимости внутри одной цепочки и порядок байтов каждой сделки | Выигрыш неизвестен; отдельная реализация не добавлена |
| Размещение памяти по NUMA | Не менять владельца состояния и порядок событий; отдельно проверить задержки и RSS | Чередование памяти между узлами 1 и 5 дало 1,387× расчёта и 1,149× всего процесса. Результаты трёх повторов совпали; добавлен явный параметр с проверкой узлов и хеша launcher. Переносимый режим по умолчанию сохранён |
| Изменение расположения полей состояния | Два подготовленных варианта меняют только порядок объявления полей, сохраняя вычисления и сериализацию; нужны те же проверки результатов и ASan/UBSan | Оба варианта дали точное совпадение; скорость 0,939× и 1,008× на 4 792 парах. Отклонены: замедление либо выигрыш меньше 5% |
| Более 32 расчётных потоков | Сохранять единственного владельца каждой конфигурации и ограниченные очереди | 32 физических ядра уже используются почти полностью; новые потоки без доказанного выигрыша не добавлены |
| Увеличение пакета конфигураций | Одна конфигурация должна дать прежний результат при любом пакете; учитывать три поколения контрольной точки и весь каталог | Один пакет 2 048 вместо двух по 1 024: 1,039× расчёта и 1,048× всего процесса, RSS 3,71 → 7,25 GB. Результаты совпали; оставлены 1 024, поскольку выигрыш меньше 5%, а память почти удвоилась |
| Бинарные или сжатые контрольные точки | Точно сохранять целые, масштабы, большие числа и порядок вывода; проверить повреждение, нехватку диска и атомарную публикацию | Численного выигрыша нет; формат не меняется до измерения реального ограничения |
| Повторное использование аудита источников | Повторно использовать только доказанную неизменность; размер и дата файла не заменяют полный SHA | На прежнем полном прогоне аудиты занимали около 0,4% времени расчёта; обязательные проверки сохранены |
| SHA источника одновременно с чтением | Должен быть проверен каждый исходный байт, включая пропущенные начальные и конечные участки | Для оконного чтения это не автоматическая замена полного аудита; отдельного выигрыша нет, не внедрено |
| Переработка Python-каталога и обёртки | Сохранить точные строки денег, контрольные суммы, транзакции и возобновление без дублей | Ранее упаковка 540 строк занимала 0,044 с, распаковка 0,028 с; новой переработки без существенного выигрыша нет |
| Сборка PGO | Профиль готовится на отдельной нагрузке; те же точные флаги, проверка всех результатов и аварийных путей | 1,390× на реальных 64 парах, 1,178× при частых сделках, но 0,987× на 4 792 парах; не выбрана для полного состава |
| SIMD | Сохранять точные сравнения, строгие/нестрогие границы, проверку переполнения и порядок событий | Выигрыш неизвестен; новый вычислительный путь не добавлен |
| Совместный расчёт одинакового начала траекторий | До разделения совпадает всё состояние; при разных TP разделяются сетки, деньги, циклы, даты и собственные хеши | Высокая сложность доказательства, измерений нет; не внедрено |
| GPU | Нужен эквивалент точных широких целых и проверки очередей/передачи состояния | Подходящий вычислительный GPU здесь не установлен; ускорение не измерено и не реализовано |
| Несколько машин | Одинаковые источники/сборки и независимые пакеты, защита от повторной публикации | Дополнительных машин в этой работе нет; выигрыш неизвестен |
| Деньги в float/double либо дополнительное округление | Такое изменение не сохраняет точные пороги и финансовые значения | Отклонено независимо от скорости |
| Пропуск цен или timestamps | Может пропустить покупку, продажу или экстремум и изменить дальнейшую историю | Отклонено как изменение результата |
| Более редкая проверка общего TP | Меняет первую точку выхода и последующие входы | Отклонено как изменение торговой логики |
| Сокращение матрицы или истории | Уменьшает заявленный охват исследования | Отклонено; это сокращение работы, а не эквивалентное ускорение |
| Экстремумы только по точкам графика | Может скрыть пик вложений, просадку и дату первого достижения | Отклонено как потеря качества итоговых метрик |
| Пропуск общих показателей при неизменном контуре | Нужны точные признаки изменения; сделки и выходы учитываются даже при взаимном сокращении дельт; время и графики продолжаются | Отдельного выигрыша нет; после выбранных ускорений не добавлено |
| Кэш денежных значений сделки вместе с её текстом | Полный ключ количества, цены и масштаба, прежняя проверка больших промежуточных значений | Дополнительная память не обоснована текущими попаданиями кэша; не внедрено |
| Специальное деление комиссии на 500 | Сохранить требование нулевого остатка и все числовые пределы | Отдельно не измерено; константа уже видна компилятору в обычном числовом пути |
| Размеры исходных и общих буферов | Не менять порядок и полноту записей; учитывать фактическую память декодированных данных и безопасные границы остановки | Буфер чтения 16 384 дал только 1,009× против 4 096; оставлен 4 096. Общие блоки 1/4/32/64 MiB дали 0,203× / 0,556× / 0,948× / 0,841× против 16 MiB; оставлены 16 MiB. Все результаты совпали |
| Число потоков аудита | Все исходные записи и SHA проверяются полностью независимо от параллельности | Во всех сравнениях явно заданы 32 проверяющих потока. Новая отдельная серия 4/8/16/32 не проводилась; прежние полные проверки сохранены |
| Статическое и динамическое распределение конфигураций | Конфигурация остаётся у одного работника во время обработки блока; порядок событий/вывода детерминирован | Статическое распределение дало 0,953× расчёта и 0,959× всего процесса; сохранена динамическая очередь |
| Машинный код под конкретный CPU | Те же точные операции; бинарный файл применяется только на совместимом процессоре, универсальная сборка сохраняется | `znver3`: 1,022× / 0,969× / 1,065× на реальных 64 парах, частых сделках и полном составе. Разброс повторов полного состава перекрывается, выигрыш неодинаков; сохранена переносимая сборка |
| Удаление одного или обоих хешей сделок | Ухудшает возможность независимой проверки и аудита восстановления | Отклонено независимо от возможного ускорения |

Профиль выбранной переносимой сборки на полном составе показал 1,27 инструкции за такт и 46,71% промахов относительно общего счётчика `cache-references`. Аппаратные события измерялись с мультиплексированием примерно 83,3% времени. Эти общие события нельзя автоматически называть промахами последнего уровня кэша или ожиданием DRAM. Два небольших варианта порядка полей были измерены и отклонены; новая архитектура состояния не вводилась.

Технические настройки сравнивались на одинаковых записях, по три чередующихся повтора с новым состоянием. Проверка больших общих буферов обработала минимум два заполненных блока крупнейшего размера; проверка исходных буферов — 3 889 247 записей, причём 59 из 64 источников содержали не менее двух буферов по 16 384 записи. Короткие источники сохранены. Для пакетов сравнивались одни и те же 2 048 конфигураций целиком и двумя последовательными частями; показатели всего процесса включают Python-обёртку.

Выбранный режим NUMA отдельно сократил расчёт с 6,668 до 4,808 с, а весь процесс с 10,160 до 8,841 с. Это дополнительное измерение поверх выбранного кода. Его коэффициент нельзя перемножать с предыдущими таблицами и выдавать за итоговый результат. Полностью собранный вариант сравнен отдельно, результаты приведены ниже.

Итоговая сборка v4 с выбранным NUMA-режимом проверена против сохранённой v3 в новой серии из трёх чередующихся повторов без одновременной компиляции или тестов. Исполняемый файл: `/opt/grid-builds/module1/research-sweep-tp-opt-v4/grid_backtest`, SHA-256 `7488bbf6d8cb985b827572242585721324c9dea36830bb771308391f57d6f23e`. Во всех повторах полностью совпали состояния конфигураций, точные финансовые числа, даты и хеши.

| Одинаковая работа | Расчёт v3 → v4 | Ускорение расчёта | Весь процесс v3 → v4 | Ускорение всего процесса |
|---|---:|---:|---:|---:|
| Реальные 64 пары × 540 конфигураций | 4,533 → 3,662 с | 1,238× | 4,966 → 4,178 с | 1,189× |
| 64 пары с частыми сделками × 540 конфигураций | 7,481 → 6,254 с | 1,196× | 7,858 → 6,649 с | 1,182× |
| Все 4 792 пары × 1 024 конфигурации, фиксированное окно | 7,280 → 4,805 с | 1,515× | 10,669 → 8,957 с | 1,191× |

На полном составе это примерно на 34,0% меньше времени расчёта и на 16,0% меньше времени всего процесса. Это измерение фиксированного окна; полная история всех 423 360 конфигураций здесь не выполнялась. [Данные итогового сравнения](/opt/grid-runs/tp-opt-v4-fxdqy_fb/measure-final-selected/measurements.json).

Финальная локальная проверка выбранной сборки прошла: 13 CTest, 215 целевых Python-тестов, Ruff, mypy, два теста ASan/UBSan, независимый Fraction-эталон, сравнение с сохранённой сборкой и 13 проверок отказов/восстановления. Прямые проверки порога TP повторены на финальном коде: 36 550 сравнений без расхождений.

Свежая последовательность CLI завершилась успешно: prepare — READY, validate и короткая calibrate — PASS; каждый процесс завершился с кодом 0. [Свидетельство CLI](/opt/grid-runs/tp-opt-v4-fxdqy_fb/final-cli-chain/chain.json).

Дополнительный независимый Fraction-эталон проверил 14 источников и 12 конфигураций: 168 результатов пар/конфигураций и 32 586 сделок в каждом из трёх вариантов исполнения, без расхождений. [Свидетельство эталона](/opt/grid-runs/tp-opt-v4-fxdqy_fb/extra-oracle-final/receipt.json).

Новая нагрузочная проверка, семидневная репетиция и полная расширенная история в эту проверку оптимизаций не входили; прежние условия допуска полного запуска сохраняются.

Источник результатов этой серии: `/opt/grid-runs/tp-opt-v4-fxdqy_fb/`. Таблицы десяти отдельных изменений находятся в `measure-*/measurements.json`, итоговый выбранный набор — в `measure-selected/measurements.json`, отрицательный результат SELL на полном составе — в `measure-selected-sell/measurements.json`. Полный список оценок — [40 предложений с доказательствами и решениями](/opt/grid-runs/tp-opt-v4-fxdqy_fb/candidate-decision-evidence.json). Финальные проверки относятся к указанному SHA-256 v4; результаты промежуточных сборок не подменяют эти свидетельства.

Восстановление дополнительно проверено на всех 4 792 источниках и 1 024 конфигурациях, с обработкой 1 613 346 записей. Непрерывный расчёт точно совпал с остановкой после первого блока, продолжением до второго и последующим завершением. Обе версии контрольной точки сохранены; повреждение последней в отдельной копии привело к успешному восстановлению предыдущей с теми же результатами. Проверены все состояния конфигураций, финансовые числа, даты и отпечатки пар/сделок. Максимальный наблюдённый RSS составил 4 117 319 680 байт (3,84 GiB), общий размер новых артефактов после проверки — 23 109 027 316 байт. Исходные файлы, исполняемый файл и привязанные версии кода не изменились. Подробности — [свидетельство полного состава при восстановлении](/opt/grid-runs/tp-opt-v4-fxdqy_fb/final-fullroster-recovery/receipt.json); это проверка ограниченного окна, без заявления о полном историческом прогоне матрицы.

### Monthly and final statistics for the complete TP matrix

The owner requested immediate monthly and final spent, PnL, profit factor and
Sharpe/Sortino for every configuration, separately for the portfolio and each
of the seven venues. These now belong to the primary binary catalog, under
`performance.total` and `performance.venues`, rather than a chart replay.
Each scope contains `overall` and a chronological `monthly` array. New plans
use `statistics_mode=monthly_v1`; the exact definition is bound in the study's
`statistics_policy`. Existing financial totals and trade hashes keep their
original meaning. Earlier study receipts/checkpoints cannot certify this build.

The accepted definitions are:

- UTC calendar months. Monthly `total_pnl` is the change in cumulative net
  marked PnL during that month, including paid fees and open-position marks.
  First/last partial months remain in financial totals and are flagged.
- `spent_open` and `spent` are opening and ending cost of open positions;
  `peak_spent` is the maximum simultaneous exposure within the month, with
  its first date. Overall spent is ending exposure, with the lifetime peak.
  Monthly spent values must not be summed as a capital requirement.
- Profit factor groups each completed pair position, including closures from
  venue/global exits, by its sale month. Each closed net result includes all
  buy fees of that position and its sell fee. Positive net results and the
  absolute negative results are accumulated separately. Open positions do
  not contribute until closed; an earlier month's buy fees remain earlier
  paid fees while their allocation to a later closure is retained for PF.
  No closures or no losses yields null plus an explicit reason, never infinity.
- The owner selected **monthly**, not daily, Sharpe/Sortino observations and
  confirmed cumulative ratios from history start in each monthly row. Only
  complete calendar months enter this sample. Overall ratios use the same
  complete-month sample for the whole run. A partial month does not enter it.
- Observations are monthly changes in net marked PnL. Dividing every observation
  by one fixed positive capital reference would cancel in these ratios, so no
  fictional funded account or changing spent denominator is introduced.
  Risk-free rate and target are zero; annualization uses 12 observations.
  Sharpe uses sample standard deviation. Sortino uses downside RMS over all
  observations, including zeros for nonnegative changes. Insufficient months,
  zero variance and absent downside have explicit unavailable statuses.
- Financial sums, the sample count, sums and squared sums, downside squared
  sums, PF and the squared risk ratios are exact. Only the displayed square
  root is truncated to 24 decimal places; the exact basis is also stored.
  None of these report values changes trading or TP decisions.

The statistical definitions were checked against
[Sharpe's original explanation](https://web.stanford.edu/~wfsharpe/art/sr/SR.htm)
and the [Sortino calculation explanation](https://www.cmegroup.com/education/files/rr-sortino-a-sharper-ratio.pdf).
The fixed-capital unfunded reporting convention and monthly cumulative window
are the owner's research choices, not a claim of funded NAV returns.

On price-only observations there is one calendar-boundary check. Monthly
exposure peaks are inspected only in scopes with a BUY at that common point;
closing-result accumulation runs only on SELL. Month boundaries carry the
existing last mark without inventing trades. No full daily series or trade log
is retained for these metrics. Completed month states are bounded per active
configuration batch and included in exact checkpoint recovery.

Report generation runs across the existing configuration workers. The binary
codec removes repeated monthly field names and stores arbitrary-size signed
integer numerators/denominators in variable-length bytes before compression.
It preserves the exact decoded result and existing catalogs remain readable.
Publication checks calendar/exposure continuity, sums of monthly money and
counts, closed-result PF and exact cumulative risk moments/ratios. Source
histories, the 423,360 configurations and the agreed trading assumptions remain
unchanged. The artifact cap is 64 GiB; existing RSS/free RAM/free disk bounds
remain active. No web-interface work is included.

The load-coverage correction is implemented under `complete-matrix-600s-v2`.
The superseded 540-configuration worker was stopped directly, retaining its
1,484,597,297-byte checkpoint and failed/interrupted receipt; it is not accepted
as evidence for the expanded load gate. New checks reject a sampled catalog,
missing configurations or batches, shortened source processing, changed source
rosters, and insufficient/nonfinite observed replay duration. A compiled-engine
test checks the two-checkpoint recovery path against uninterrupted monthly and
financial results. The focused Python suite passed **232 tests**, with Ruff
and mypy passing on the changed Python files. The C++ executable is unchanged
from the monthly-v5 build already covered by 13 release CTests and two sanitizer
checks. Fresh preparation, validation and calibration are bound to the amended
policy; the new complete-matrix load is running and real seven-day rehearsal is
queued behind its successful completion. Current state is recorded in
[the owned chain status](/opt/grid-runs/tp-monthly-v5-6_1xwrvi/complete-matrix-chain-status.json)
and [load progress](/opt/grid-runs/tp-monthly-v5-6_1xwrvi/complete-matrix-run/endurance/progress.json).
Neither a complete load nor the new weekly rehearsal is claimed yet.

### Selected 4,480 configurations and streaming binary results (2026-11-21)

The owner replaced the current study with exactly 4,480 combinations: grid
steps 1–10% by 1, pair TP 2–8% by 1, and independently off or 2–8% by 1 for
exchange and global TP. The depth remains **60%**. There are 3,430 combinations
with both common TP enabled, 490 exchange-only, 490 global-only and 70 controls
with both disabled. No axis or admitted source was removed implicitly. The
canonical configuration IDs are preserved; a separate study ordinal determines
the five batches: 1,024 / 1,024 / 1,024 / 1,024 / 384.

`--configuration-plan` reads a versioned explicit configuration list. Its
SHA-256, canonical ordinals and exact parameters belong to the immutable study
identity and all subsequent gates. The canonical 423,360-element matrix remains
available for compatibility; it no longer dictates a selected study's completion
count. `--artifact-root` permits the whole selected chain, including retained
recovery files, to share the 64 GiB artifact budget. The 64 GiB RSS and 32 GiB
free RAM/disk limits remain active during C++ and Python result processing.

The previous controller and worker were stopped directly, retaining the
2,949,182,013-byte checkpoint and original artifacts. The old executable and
relevant sources were copied before edits. New checkpoints are never restored
by a different executable. The new release executable SHA-256 is
`a188997ceb10985f45ff93e0c4be6113ec45c15602449174a48c718262aab133`;
the study SHA-256 is
`b67db023f08ed2f7223b8cd5564e10134610048a12220b97b3a8609e0b6b3d06`.

Production matrix plans now use `result_output=framed_msgpack_v1`. C++ prepares
at most four configuration reports concurrently and streams ordered frames
through the existing bounded serializer, with a declared buffer budget below
1 GiB. It does not construct one JSON array containing every monthly report.
`configurations.bin` starts with `GRIDMP1\n`; each frame is a little-endian
uint64 payload length, 32-byte SHA-256 and one MessagePack map. The frame bound
is 16 MiB. Canonical configuration hashes retain the old report byte meaning.

Python validates frames and the whole transport file incrementally, verifies
each configuration's accounting/months, and uses the existing exact positional
codec with zlib level 3. The final `results.bin` starts with `GRIDRB2\n` and has
the same length/checksum framing around compressed positional records. Its
checksum covers the uncompressed positional bytes; bounded decoding additionally
requires a complete zlib stream without trailing data. Arbitrary-size signed
integers and exact ratios are preserved. `results.sqlite` contains configuration
IDs, dense/canonical ordinals, offsets, lengths, checksums, batch receipts and
metadata; it contains no financial payload column. Small production
`summary.json` and `execution.json` contain descriptors, identities and timings,
not financial tables. The old small JSON engine path remains for compatibility
and independent controls; old SQLite BLOB catalogs remain readable unchanged.

Each batch exhausts the verified input iterator before publication. Binary
bytes are flushed and fsynced before the SQLite transaction commits its index,
batch receipt and committed prefix length/hash together. A crash cannot publish
an uncommitted tail. Resume backs up the index and copies only its verified
committed binary prefix into a new output. Final admission independently
re-reads all financial records, checks their canonical engine fingerprints and
rehashes sources before marking the catalog complete. Source/rule/code/binary
and selected-list identities are checked again before publication.

Observed validation for this implementation:

- 13 release CTests; two ASan/UBSan CTests and a separate binary-calendar replay
  under both sanitizers passed.
- 250 focused Python tests passed. The 18 binary tests cover exact selected
  coverage/five batches, a stream above 128 MiB, rollback, hard crashes before
  and after index commit, cancellation, truncation, corruption, disk failure
  and legacy catalog reads.
- Full Python regression: **2,202 passed, seven skipped, three pre-existing
  failures**, with no new failures. The two manual-codec actual/expected hashes
  match the retained baseline exactly; the paired-totals test retains the same
  USD/BTC expectation against USDT fixtures. The full suite is not green.
  This full-suite run preceded the final optional exact-record fixture flag;
  default fixture bytes were independently proved unchanged on 48 patterns
  at 24 and 32,000 minutes. The final focused run covers the added branch.
- Repository Ruff and mypy on all 240 application/test source files passed;
  changed scripts/tests also passed strict targeted checks and formatting.
- Independent Fraction, sequential/parallel, recovery and old-build controls
  agree on all compared trades, hashes, finances and calendar statistics.
- A real C++ binary report with **1,024 configurations × 64 months × eight
  scopes** produced 456,484,788 transport bytes and 75,872,563 final binary
  bytes, with a 3,570-byte JSON summary. Every row was checked during streaming
  publication. Four independent controls checked 32 pair outcomes, 13,846
  trades and 2,048 monthly scope rows. Observed peak RSS was 498,925,568 bytes
  for C++ and 587,198,464 bytes for Python.
- All 4,792 original source hashes were rechecked. The short real calibration
  used 64 pairs, 1,024 selected configurations, 65,504 records and 32 dynamic
  workers. Three warm-cache repetitions had identical fingerprints and replay
  times 0.283 / 0.299 / 0.289 seconds. This small integration measurement ran
  alongside the bounded source rehash and is not a full-history time estimate.

Evidence and preserved inputs are under
[`exact-records-r2`](/opt/grid-runs/tp-selected-bin-v086fr43/exact-records-r2/verification/local-gates.json).
The owned [controller](/opt/grid-runs/tp-selected-bin-v086fr43/exact-records-r2/run-selected-chain.py)
has started the selected-matrix load on **all 4,480 configurations and all
4,792 admitted pair/rule identities**, initially exactly 1,024 synthetic records
per source (4,907,008 total input records per configuration), retaining gaps.
The earlier attempt used a minute-count fixture that produced fewer records
on gapped sources and was safely stopped with its checkpoint before admission.
The explicit exact-record fixture option fixes that mismatch; tests cover
1 / 1,024 / 2,048 / 32,000 records on every source. The stopped attempt remains
under the parent directory and does not count toward the corrected load gate.
The policy `selected-matrix-600s-binary-v3` doubles input up to 32,000 bars if
complete selected-matrix replay totals less than 600 seconds. It then requires
two checkpoints and exact recovery of a full batch. Only after those conditions
pass does the controller run the seven-day rehearsal and then every source's
full history. It stops on failure or resource limits and does not automatically
resume an interrupted worker. Final publication requires independent complete
financial/source checks and the committed binary hash.

Current state is in
[`chain-status.json`](/opt/grid-runs/tp-selected-bin-v086fr43/exact-records-r2/chain-status.json)
and [load progress](/opt/grid-runs/tp-selected-bin-v086fr43/exact-records-r2/stages/endurance/progress.json).
Neither the new load, rehearsal nor full history is claimed complete here.
The 1–3 day duration remains a target to be revised from actual measurements;
there is no automatic history/configuration reduction. Trading semantics,
fees, datasets and the web interface were not changed by this increment.

### Owner amendment: proceed directly after recovery (2026-11-21)

The owner explicitly canceled the seven-day rehearsal for this selected study
and requested full history immediately after the remaining checks. This
supersedes the rehearsal prerequisite above for this run only. The immutable
[`rehearsal-waiver.json`](/opt/grid-runs/tp-selected-bin-v086fr43/exact-records-r2/rehearsal-waiver.json)
records the exact instruction and binds it to the study, code, executable and
selected configuration list. Rehearsal status is **WAIVED_BY_OWNER**, not PASS.

All five load batches have completed, covering 4,480 configurations and all
4,792 admitted pairs/rules with 4,907,008 synthetic records per configuration.
The complete-batch replay totaled 2,251.324 seconds; publication/audit brought
the load calculation to 2,282.468 seconds. Exact financial/monthly binary checks
and the repeated synthetic-source hashes passed. Recovery of a full batch is
still running; two durable checkpoints and exact comparison against its
uninterrupted baseline remain mandatory before full history may start.

The new owned controller
[`run-selected-chain-without-rehearsal.py`](/opt/grid-runs/tp-selected-bin-v086fr43/exact-records-r2/run-selected-chain-without-rehearsal.py)
adopted the same running research CLI and C++ recovery process. No signal was
sent to either calculation process. The prior monitoring parent was retired;
the handoff is recorded in
[`scheduling-handoff.json`](/opt/grid-runs/tp-selected-bin-v086fr43/exact-records-r2/scheduling-handoff.json).
Its remaining stage order is `endurance -> full`. The small run-specific full
entry point checks the matching validation, calibration and endurance receipts,
minimum duration, both checkpoints and exact full-size recovery before invoking
the unchanged `_execute_batches` under the existing heavy-worker lock. Its
admission receipt carries the waiver separately; no rehearsal evidence is
invented. Twenty-two admission/handoff checks passed, including rejection of
changed identities, missing evidence and insufficient recovery; the unchanged
full executor receives no time-window limit.

Trading code, executable, study identity and earlier artifacts remain unchanged.
The full run still covers every available source record for all 4,480 selected
configurations on 32 calculation workers. Its final publication still requires
the independent financial/source audit and committed binary size/hash checks.
The forecast observer now uses actual full-run progress; it no longer waits
for a rehearsal which the owner has canceled. Full history is not yet claimed
started or complete by this scheduling amendment.

### Gap-free own-history selection (owner approval, 2026-11-22)

`select --history-policy gap_free_own_span` derives a separate immutable
`grid-research-sweep-selection-v2` manifest from the verified seven-venue
selection. It re-reads every parent source with bounded parallel readers,
validates record structure and timestamps across read boundaries, and checks
the complete SHA-256. Missing minutes exclude the whole exchange/symbol;
duplicates, time regressions, changed files or incomplete audits block readiness.
No history is filled, shortened or rewritten. There is no minimum duration.
The original selection command and seven-venue admissions retain their rules.

The actual repeated audit completed in 75.25 seconds and reproduced the
approved counts exactly:

| Venue | Included | Excluded |
|---|---:|---:|
| BingX | 114 | 681 |
| Gate | 38 | 1,968 |
| HTX | 619 | 7 |
| KuCoin | 411 | 391 |
| OKX | 462 | 21 |
| Bitfinex | 0 | 64 |
| XT | 0 | 16 |
| Total | 1,644 | 3,148 |

The retained sources contain 1,599,348,160 records (38,384,355,840 bytes).
The manifest records each exclusion, each original audit/hash, each retained
source's own span, complete UTC days/months, and 43 endings before the archive's
last calendar day. Short continuous histories remain included and identifiable.
Publication checks the parent and source identities again, checks that the
auditor did not change, and uses exclusive atomic publication with `fsync`.

- [Selection manifest](/opt/grid-runs/gap-free-selection-20261122-5hk483e3/selection/preparation/manifest.json)
- [Frozen 4,480-configuration study](/opt/grid-runs/gap-free-selection-20261122-5hk483e3/study-final/matrix-study.json)
- [Manifest-bound validation](/opt/grid-runs/gap-free-selection-20261122-5hk483e3/validate/receipt.json)
- [Previous-result compatibility audit](/opt/grid-runs/gap-free-selection-20261122-5hk483e3/compatibility-receipt.json)
- [Final verification and limitations](/opt/grid-runs/gap-free-selection-20261122-5hk483e3/verification.json)

The new study preserves canonical configuration IDs and five batches of
1,024 / 1,024 / 1,024 / 1,024 / 384 configurations. Python and C++ bind the
exact declared five-venue roster, source IDs, source/rule hashes and build
identity. Changed or shortened configuration metadata is rejected even when
the displayed list still contains 4,480 rows. Old checkpoints and admission
receipts are not reusable for this study. Bounded synthetic diagnostics carry
their distinct effective roster explicitly.

For this policy only, an aggregate TP requires a price from the current common
O/H/L/C phase for every open position in its scope. An open position whose
history ended suppresses that scope's aggregate trigger; ordinary trades and
other eligible venue exits continue. Empty expired sources do not block an
exit. Counts are updated incrementally and rebuilt from inventory on recovery,
without scanning all positions at every price. The independent Fraction oracle
checks the same rule. Legacy studies retain their historical quote convention.

Five-venue tests verified the portfolio plus five exchange scopes, exact trades,
financial totals, binary roundtrips, sequential/32-thread equality and checkpoint
recovery. The manifest-bound short validation compared 19,601 trades for eight
configurations on six invented pairs with all five venues; this is a correctness
test, not a full-roster load test. Detailed single-configuration replay now
preserves the same roster and quote policy. Every one of the old 4,480 binary
frames remains readable: 35,840 total and 3,834,880 monthly scope rows were
decoded, and the old binary/index SHA-256 values remained unchanged.

Final focused validation passed **229 tests**; Release CTest passed **13/13**,
and ASan/UBSan passed the same **13/13** plus **20/20** gap-policy integration
tests. Ruff, formatting and mypy passed (240 application/test files and 12
targeted files). The full Python regression finished in 617.82 seconds with
**2,198 passed and two existing manual-codec failures**. Their actual and
expected hashes match the preserved earlier regression exactly; the full suite
is not green. That broader run started before final parent-study metadata
hardening; the final focused run covers the resulting implementation and added
tamper cases. The final receipt binds evidence to the immutable study and build.

These 1,644 pairs are **candidates**, with admission explicitly pending price,
token-identity and historical-rule review. Continuity alone does not prove
price provenance, historical trading rules or real intraminute order. No new
full-history matrix run or deployment is started by this preparation step.
The existing binary format and Streamlit venue discovery are reused; old
datasets, manifests and published results remain untouched.

### Applying abnormal-asset exclusions (owner reminder, 2026-11-22)

The 1,644-pair gap-only selection above is superseded for new research preparation
by [the reviewed manifest](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/selection/preparation/manifest.json)
and [its 4,480-configuration study](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/study/matrix-study.json).
All original files and historical results remain unchanged.

A second independent complete scan read 1,599,348,160 records and matched every
SHA-256 and file identity. It found no missing/duplicate/unordered minutes or
invalid OHLC values, but found unmodeled unit changes and uncertain prices.
For example Gate DATA3L and SOXL3L jump about 1,000-fold after the announced
1,000:1 consolidation; maintaining the previous token quantity would fabricate
profit. Continuous timestamps during the trading halt do not establish fresh trades.

The applied conservative review excludes a whole exchange+pair when any of
these conditions is present, independently of prior backtest results:

- A symmetric ratio >=2 for previous-close/next-open, consecutive closes, or
  high/low within one minute.
- At least 1,440 consecutive identical flat OHLC records, or 60 identical
  nonflat records; runs include read-block boundaries.
- Identified leveraged tokens, tokenized equities/funds, or token rebases whose
  quantity/corporate-action/credit behavior the replay does not implement.

There are 596 price-screen exclusions and 241 unsupported-asset exclusions,
with 88 overlaps: **749 additional exclusions, 895 retained sources**. The new
roster is BingX 50, Gate 9, HTX 276, KuCoin 304, OKX 256, with 1,068,138,807
records (25,635,331,368 bytes). The earlier 3,148 gap exclusions remain excluded
through the immutable parent chain. No minimum history length is introduced.

These thresholds also exclude potentially genuine crashes or low-activity
markets. The resulting universe is a declared conservative subset, not an
unbiased representation of all markets or independently certified market data.

`select --history-policy gap_free_own_span --exclusion-review REVIEW.json`
publishes `grid-research-sweep-selection-v3`. Its verifier checks the v2 parent,
complete source decisions and their SHA-256, linked evidence hashes, exact
partition, unchanged included rules/records, and five-venue coverage. It rejects
unknown/duplicate/missing decisions, retained exclusion reasons and altered
artifacts. Existing manifests cannot be overwritten. `matrix-prepare` binds the
new roster while preserving canonical configuration IDs and 32-worker settings.

Full replay and full replay resume now refuse unresolved research admission
even if technical test receipts exist. Rehearsal resume cannot silently use a
missing window as full history. The current historical-rule snapshot decision
and the reproduced own-exchange-calendar Sharpe/Sortino defect remain pending;
the new selection does not claim those issues are fixed. No full run was started.

Verification: 193 focused Python/integration tests passed in 7.82 seconds;
Ruff/formatting and mypy passed for five targeted files. The new study's short
synthetic validation passed exact Fraction comparisons with 1/32 threads,
binary roundtrips and checkpoint recovery. A direct full-admission check was
refused for the pending review before any engine launch (the existing job
wrapper records this expected `Blocked` exception as `FAIL`). This is not a
full-roster backtest. See [verification](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/verification.json)
and the [complete exclusion decisions](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/exclusion-review.json).

### Current public CCXT rules for the reviewed roster (owner decision, 2026-11-22)

The owner chose the most recent available public CCXT rules instead of
reconstructing historical rule changes before the next run. A separate CCXT
4.5.93 environment collected dated public spot catalogues for BingX, Gate, HTX,
KuCoin and OKX on 2026-11-21 UTC. The production Python environment and lockfile
were not changed. The immutable
[v4 selection manifest](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/current-rules-selection-job/preparation/manifest.json)
(SHA-256 `0539b4545525f2d37a3e4e4e2f43e11ed4ff35c71c2357163318493848f1229c`)
binds each pair's current rule snapshot and its hash, the reviewed v3 parent,
and the unchanged source files. Its full source-hash audit passed.

The v4 selection is READY with **881 pairs**: BingX 38, Gate 9, HTX 274,
KuCoin 304 and OKX 256. Relative to the reviewed 895-pair roster, 14 pairs
are additionally excluded because the current public catalogue marks them
inactive (12 BingX, two HTX). Their reasons remain in the manifest. The
included files contain 1,065,649,146 records and 25,575,579,504 bytes;
the original files and earlier results remain untouched. Two retained OKX
price ticks changed against the previous snapshot: CORE/USDT from 0.00001 to
0.000001, and SOPH/USDT from 0.000001 to 0.0000001.

`CURRENT_PUBLIC_RULES_ASSUMPTION` means one contemporary rule snapshot is
applied to each pair's entire archive. This is an assumption-based historical
simulation, **not** verification of the rules in force at each historical date.
The v3 manifest remains blocked under its separate
`PENDING_HISTORICAL_RULES_AND_STATISTICS_REVIEW` readiness; its old receipts
cannot admit or resume the v4 study.

For this gap-free selection, monthly Sharpe/Sortino and monthly medians use
each venue's own observed history. Months before that venue has observations
are not treated as zero-return months; the portfolio retains its portfolio
calendar. The engine marks this policy
`venue_own_observed_span_v1`, and the independent validator and viewer follow
the same marker. Legacy result calendars remain readable as recorded.

As recorded on 2026-11-22, the new
[4,480-configuration study](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/current-rules-matrix-r2/prepare/matrix-study.json)
uses 32 calculation threads and has matching [preparation](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/current-rules-matrix-r2/prepare/receipt.json),
[validation](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/current-rules-matrix-r2/validate/receipt.json)
and [calibration](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/current-rules-matrix-r2/calibrate/receipt.json)
receipts. Their statuses are READY, PASS and PASS, respectively. The three
short calibration repeats produced identical fingerprints. The owner waived
the weekly rehearsal. The [complete-matrix load](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/current-rules-matrix-r2/endurance/receipt.json)
finished with all 4,480 configurations, 725.7 seconds of replay and two
checkpoints; the full-size-batch recovery matched the uninterrupted result.
The [full-history run](/opt/grid-runs/reviewed-selection-20261122-1mgj2aww/current-rules-matrix-r2/full/receipt.json)
then completed on the same study and build in 14,779.97 seconds (4 h 6 min
20 s). Its binary catalog contains all 4,480 configurations in five batches;
each processed all 1,065,649,146 selected source records. The final receipt
reports full source SHA-256 re-verification and independent financial/monthly
checks for every configuration. `results.bin` is 342,361,949 bytes, with
`results.sqlite` holding the index. These are assumption-based historical
results under the dated current-rule snapshot, not certified historical-rule
performance.

### One-hour flat-price filter for the next study (owner decision, 2026-11-22)

The owner chose a further, separate selection derived from the 881-source v4
manifest. Exclude the entire exchange+pair when its own history contains **60
consecutive one-minute records with identical `O=H=L=C` prices**. Count runs
across reader-block boundaries and through the final record. The earlier
gap-free, abnormal-price and unsupported-asset exclusions remain in force;
no price series is trimmed, filled or rewritten. The rule is independent of
backtest profit.

The derived immutable v5 manifest confirmed **109 of 881 parent sources** and **70,628,589
records**: BingX 15, Gate 5, HTX 11, KuCoin 26 and OKX 52. It excludes 772 parent
sources, including all 26 previously discussed long flat HTX cases. The
manifest binds the v4 manifest and complete-audit hashes and records an explicit
reason for every exclusion. See [the selection manifest](/opt/grid-runs/flat-hour-20261122-0435/selection/preparation/manifest.json).

Keep all **4,480 canonical configuration IDs**, the same dated public CCXT
rule snapshot and trading assumptions, 32 calculation threads and binary
results. The owner subsequently waived another load test and explicitly requested
the full backtest immediately. The controller records `matrix-endurance` as
`WAIVED_BY_OWNER`; a new code-bound prepare, validation and short calibration
passed before the full run. No weekly rehearsal was run. The
[full receipt](/opt/grid-runs/flat-hour-20261122-0435/direct-matrix/full/receipt.json)
reports `COMPLETE` for all 4,480 configurations and 70,628,589 records per
configuration, with 109 source hashes reverified and all financial/monthly
results independently checked. The five binary-index batches cover ordinals
0–4,479 without gaps, including the final 384 configurations. The run took
1,019.09 seconds; `results.bin` is 182,641,330 bytes. The
[separate publication](/opt/grid-runs/results-viewer-ssh/flat-hour-20261122-0435/final-publication.json)
and its own median index are active in the SSH viewer and detail worker.
The 881-source publication, its medians, earlier manifests and all original
datasets remain preserved and separate.

No official exchange archive comparison is part of this filter. An unchanged
price can reflect real trading, and a stale price can persist for less than an
hour. The resulting study is a conservative assumption-based subset, not proof
that every retained minute has a fresh traded price or that the historical
CCXT rules were unchanged.

### Variable BUY depth and 59,367 configurations (2026-11-22)

The owner retained every integer grid step 1–10%, coin TP 2–8%, and selected
exchange/global TP **always enabled**, each 2–12% by one percentage point.
Seven independent BUY depths (30/35/40/45/50/55/60%) give 59,290 factorial
configurations. Eleven approved fractional probes at each depth add 77; the
complete immutable list contains **59,367** unique configurations. The exact
probes and boundary example are recorded in `RESEARCH_INTERVIEW_2026-11-19.md`.
Use the same 109-source v5 selection and dated CCXT rules as the completed
hour-filter run. No profit-based pair exclusions or historical slices are added.

`matrix-plan --output FILE` exclusively creates the accepted
`grid-research-configuration-plan-v2` without launching a worker. Each row has
`grid_depth_pct`; the old v1 4,480 plan remains unchanged. Depth 60 retains the
original canonical ID/ordinal, while other depths add `-d30`…`-d55`. Internal
canonical blocks are 60,30,35,40,45,50,55. At batch size 1,024 there are 58 batches:
57 full batches and a final 999. Five-venue preparation admits only the complete
approved old or new list; diagnostic subsets do not weaken that admission.

The C++ engine prepares the floor multiplier once per configuration. It applies
that multiplier at initial/reseed entry, ordinary executed SELL and checkpoint
restore; there is no new per-price financial calculation. The boundary limits
BUY levels, without discarding positions or acting as a stop loss. Rounded BUY
equal to the floor remains eligible only after a strict market-price crossing.
Aggregate reseeding still starts at each pair's next observed price. Explicit
depth is bound into plan/checkpoint identities and result metadata; omission
retains legacy 60% behavior and output bytes. Old checkpoints cannot be resumed
under a changed plan/build. Binary frames retain depth in their existing exact
extension map, without changing the result codec or rewriting old archives.

Streamlit and the detail worker reconstruct selected rows from the new identity
and validate result depth against it. The main table has a numeric negative BUY
boundary field for sorting/filtering; detail/confirmation pages show it too.
Legacy archives default to −60%. Native table double-click behavior is retained.
The bounded binary median cache limit is 64 MiB (about 30 MiB estimated for the
new matrix); old caches and the active 4,480-result publication remain separate.

Implementation checks: all 13 CTest checks passed in the fresh
`/opt/grid-builds/depth-matrix-test` build. The 78-test Fraction/aggregate/monthly/
verification group passed, including all seven depths, strict boundary equality,
SELL versus aggregate reseed anchors, 1/32-thread equivalence, and comparison
against the frozen calendar build. Financial/monthly output, pair rows and the
bytes/order of each configuration's trades matched for default and explicit60.
Additional matrix/gap/codec tests and 33 viewer plus 12 detail tests passed;
depth-aware detail replay, stop/restore, old archive reading and changed-depth
rejection are covered. Scoped Ruff/format/mypy checks passed. These checks are
correctness evidence, not a load or historical-performance measurement.

Prepared artifacts:
`/opt/grid-runs/depth-matrix-20261122-nc93lrj3/configuration-plan.json` and
`prepare/matrix-study.json`. The plan SHA-256 is
`4be7f40b9da0d98861ef671bb5ffaa8d00edfccbdab4667441f42732756ef5a3`.
Settings retain 32 calculation threads, dynamic scheduling, 1,024 configurations
per batch, 16 MiB shared blocks, 4,096-record source buffers and 16 audit readers.
Source membership remains 109 with 70,628,589 records per configuration. No full
backtest, calibration, endurance or weekly rehearsal is started by plan creation.
The owner's earlier no-repeat-load-test instruction remains in effect.

The subsequent code-bound `validate/receipt.json` is **PASS** for the same
prepared study. It compares 15 diagnostic configurations (including all seven
depths) against Fraction at 1/32 threads, checks exact monthly calendars and
binary roundtrips, and verifies checkpoint continuation. This short synthetic
validation is not a 59,367-configuration historical replay or a load test.
`implementation-checks.json` records the final identity check and local evidence.
The live loopback viewer was restarted once without changing its publication.
Six Chromium checks passed, including the −60% legacy column, single/double
click distinction, native sorting and scrolling, with no page errors. Evidence
is in `browser/browser-receipt.json` under the same new artifact directory.

## Matched global TP pair release

The offline aggregate LIMIT sweep accepts the optional plan flag
`release_closed_pairs_on_global_tp_v1`. At a global TP signal the pairs with open
inventory own their original exit orders until they fill. An empty pair or a pair
that has completed its sale can use the ordinary strategy at its next observed price.
The selected risk policy governs every BUY. A venue restarts its TP cycle after its
last original SELL, and the global cycle restarts after the last original portfolio
SELL. Positions opened in the meantime carry their original costs. At restart, the
baseline includes realized profits and losses after both fees on closed positions.
The new cycle's initial peak is its actual open spent. Lifetime RP and its calendar
attribution continue across these boundaries. The per-scope
`pending_original_positions` field distinguishes the original exit from the total
open inventory and can be checked against the saved per-pair ownership.

The four-base experiment pairs every new result with the archived control for the
same inputs, risk setting and intraminute order. It uses the approved 5,212-source
template and the annual and two-year selection feature files. The output directory
contains the frozen native source and binary, the verified inputs in `study.json`,
compressed exact controls, and separate group progress and receipts. To continue an
interrupted group explicitly, invoke the saved `runner.py run RUN_DIR` with the project
interpreter and project on PYTHONPATH. After all four groups pass, run
`python -m scripts.global_tp_release_report RUN_DIR` for the independently verified
pairwise report. A completed comparison has a `VERIFIED` publication receipt.

## Top size and review frequency

The offline selection feature plan accepts `grid-portfolio-selection-features-v2`
with `bar_minutes` set to 15, 30, 60, 120 or 240. Only consecutive, completed
UTC minutes contribute a bar close. A gap restarts the rolling statistics.
Return volatility and trend use seven days and drawdown uses 30 days. The
producer writes hash-checked time slices of at most 4 GiB. One feature set
serves both execution paths and all configurations with that bar size.
`selection_review_minutes` on the sweep plan controls when the ranking changes.
It must be a multiple of the signal bar. The hourly v1 cache remains readable.

`scripts/run_top_cadence.py` freezes two base configurations, the top 5, 10,
20, 40, 80 and 92, and the fixed and square-root ladder settings. Each setting
is replayed at both price orders over independent 12- and 24-month empty starts.
The two controls with selection disabled are replayed once per path. The
controller's `controls` action reconciles 16 trajectories against their archived
monthly results and trade hashes. Its `run` action reuses verified groups and
resumes interrupted work from a compatible checkpoint.

`python -m scripts.top_cadence_archive RUN_DIR` reconciles earlier comparable
archives. After all 680 trajectories finish, run
`python -m scripts.top_cadence_report RUN_DIR` to verify each native frame and
publish the exact comparison and a readable report. The ranking uses net
realized profit from closed positions divided by months and peak simultaneous
spent on the same path.

The 5,212-pair study builds the wide-universe native source retained with
the experiment. Its `native/` directory is a complete CMake source tree.
`study.json` records the SHA-256 of every build input and of the executable.
`build-provenance.json` links the changed sources to the prior release study.

### First BUY confirmation and the top-10 comparison

The optional integer `first_buy_confirm_reviews` in `portfolio_selection_v1`
accepts 1 (the default) or 2. With 2, an empty position can open its first BUY
after the same exchange and pair appears in two consecutive scheduled reviews.
Leaving the ranking, moving to another venue, or a missing review resets
confirmation. A confirmed pair can start a new cycle after its TP while the
selection persists. Existing positions retain the usual addition and TP rules.
The engine checkpoints the confirmation state with the per-pair allocation.

`scripts/run_top10_refinement.py` freezes the top-10 control and five variants
with one changed setting each. They use the original 30-minute feature files,
hourly reviews, both intraminute orders and the same 12- and 24-month windows.
The `prepare RUN_DIR` action binds the wide build and the published inputs.
`run RUN_DIR` reconciles the control against its four archived paths before
publishing the six-way comparison. After an interruption, rerunning this action
reuses verified groups and restores a compatible checkpoint. The financial
results and per-path hashes are stored in `comparison.bin`.

### P12 protection study (2026-12-29)

`python -m scripts.mr_protection NEW_ROOT GRID_BACKTEST DEFENSE_ROOT STRESS_ROOT`
prepares a separate offline archive. Run its pinned `launch` once. The first
40 trajectories cover ten paired changes to D06, D07 and D08. The changes
are a smaller top, two consecutive hourly selections, or the wick lookback.
The review count gates the initial ladder only. The P12 wallets, B1 calendar,
30-day USDT listing count, 3–4% ladder and local TP equal to the step stay
fixed. Each arm has separate 12- and 24-month starts and both price paths.

The automatic screen requires at least 10% monthly Equity growth on starting
capital and a fill in every observed venue-month on all four paths. Choose a
distinct candidate for each of wick exposure, realized PnL stability and
holding time, in that order. Within each objective minimize the worst rank
across metrics, then the rank sum, then the configuration ID. A lower-wick
BUY also counts as a reversal when Low falls below 97% of Open and Close
returns to at least 97%. This uses the completed candle for attribution only.
Holding durations weight FIFO releases by cost and include the observed
ages of open amounts at the final boundary.

After publication the BUY stress stage limits BUY fills to Open and Close
for D02, D06, D08 and up to three new candidates. Include the archived
D01 and D07 comparisons. Rank eligible pairs by the worst matched decline
in monthly realized PnL, increase in daily Equity drawdown, growth in open
cost over 30 days and gaps in coverage. At most two finalists receive SELL
and combined checks. Existing SELL checks are reused. Each stage leaves
`protection-report.md` and a machine-readable report. Repeating the same
launch reuses verified stages. These checks estimate sensitivity on the
existing archive and cannot establish executable order-book volume.

### Exchange representation in the top ten

The optional `portfolio_selection_v1.one_per_venue: true` first chooses the
highest-ranked eligible listing of each asset, preserving its existing owner
when a position is open. Within the ten places, the first distinct asset for
each represented exchange receives one place. Remaining places follow the
global ranking. Every BUY still requires a current selection and an executable
price. An exchange can have market data without a qualifying listing or trade.

The two-year comparison uses `observed_bars_v1` with nonempty 30-minute bars
and hourly reviews. The optional `release_closed_pairs_on_venue_tp_v1` permits
fresh entries on flat pairs during a venue TP exit. The original positions keep
their pending LIMIT exits. The four combinations share the same 5,212 sources
and run under both intraminute orders. The research directory holds the frozen
source, binary, plans, and reference hashes. From the repository, use
`python -m scripts.run_venue_seats RUN_DIR` for the matched replays and
`python -m scripts.venue_seats_report RUN_DIR` for exact verification and the
per-venue monthly tables. Verified replays can be rechecked without trading
the history again.

### Repricing pending LIMIT exits

The optional `reprice_sell_on_scope_tp_v1` replaces an inherited venue exit
SELL when a global exit begins and a current price is observed. With
`hourly_pending_sell_reprice_v1` an outstanding exit SELL can also be revised
after an hour, at the next observed price. The resting order gets its strict
crossing check first. A replacement rounds up to the exchange price tick and
can fill on a later observation. Its review deadline survives a checkpoint.
The control keeps the original pending limit. Each path counts the initial
global or venue exit signal once in its UTC month. Further repricings belong
to that exit.

`python -m scripts.run_tp_exit_repricing RUN_DIR` compares the six selected
two-year leaders under these three policies and both price orders. The separate
`python -m scripts.tp_exit_reprice_report RUN_DIR` command checks the bound
publication and produces RP relative to peak spent, capital-weighted holding
days and monthly purchases and sales by venue. The diversification denominator
includes only venue-months with source observations in the study period.

The two-year minute experiment uses the common top ten (A) and exchange seats
with re-entry on closed pairs (D). Each has exchange TP 4%, 5% and 6%, coin TP
8%, global TP 2%, grid step 5% and depth 60%. A pending scope exit with
`pending_sell_reprice_minutes_v1=1` checks its resting LIMIT first, then
reviews it at the first observed price at least 60 seconds after the previous
placement or review. An unchanged price and quantity keep the same order.
Reviews cease when the position sells. Signal-only controls retain the latest
scope LIMIT until fulfillment or a new scope signal.

`python -m scripts.run_tp_minute prepare RUN_DIR` binds the inputs and four
archived controls. The `run RUN_DIR` action computes twenty new trajectories.
`python -m scripts.tp_minute_report RUN_DIR` compares the twenty-four paths.
For the new trajectories, `record_tp_sell_wait_v1` measures time from the
first scope exit signal through execution or the end of the study, weighted by
acquisition cost. A global takeover preserves the original signal time.
The data retain the cost still waiting at the end and actual periodic replacements.
The previous controls have no observation of this waiting time.

The follow-up uses the same executable and the same continuous November 2024
through October 2026 window. It compares a 15-minute exit SELL review on the
global top-10 leader with venue TP 6% and the venue-seat leader with venue TP
4%. Two further variants of the latter change one setting each, to venue TP
3% or top-12. Both keep signal-only SELL repricing. The hourly asset ranking
is independent of the SELL review interval.

`python -m scripts.run_tp_leaders run RUN_DIR` runs eight trajectories under
the shared job lock. The frozen study references eight controls by checksum.
`python -m scripts.tp_leaders_report RUN_DIR --publish-gallery` verifies the
binary results, writes the matched comparison and appends the eight new cards
to the results gallery. The comparison gives both execution orders, net closed
RP per month over the two-year peak spent, holding days per invested USDT,
and monthly BUY and SELL fills against observed venue coverage.

The per-observation study compares the common top ten and the venue-seat top
ten and twelve over the same two years. With `reprice_on_each_observation_v1`,
a fresh price first tests the resting scope SELL for a strict crossing. An
unfilled order moves only when the new price changes its admissible LIMIT.
This policy requires scope repricing and is exclusive with a timed review.
For each venue-seat model, one variant uses a 50% grid depth and another applies
`holding_tp_cap_v1={"days":30,"tp_half":8}`. The latter lowers the individual
TP from 8% to 4% on the first observed price after the position reaches 30
days. Additional buys preserve the position age. The new SELL first becomes
eligible on the following observation.

`record_exit_episodes_v1` records the positions held at each venue or global
signal. Its last-fill time follows those positions through a global takeover.
Reopened positions belong to a subsequent exit. The results distinguish
completed exits from positions still held at the end, with their remaining cost.
Elapsed time uses calendar minutes because O/H/L/C sequences model intraminute
ordering.

`python -m scripts.run_tp_fast run RUN_DIR` uses the validated binary and
frozen parent inputs under the shared worker lock. It runs both price orders for
seven variants and three controls. `python -m scripts.tp_fast_report RUN_DIR
--publish-gallery` compares the controls field by field with their original
financial frames and publishes the checked monthly trades, exit statistics and
cards. The study retains the exact source snapshot used to build the executable
under `RUN_DIR/native` and its validation evidence under `RUN_DIR/validation.json`.

For this paired comparison the report also applies the Bayesian bootstrap to
eight consecutive three-month blocks, with four six-month blocks as a sensitivity
check. The random block weights are shared across configurations and price orders.
Each path uses its observed two-year peak spent. The posterior describes
sensitivity to the relative frequency of the observed periods. The report
retains the exact realized RP, trades and coverage alongside the model estimates.

`review_pending_sell_once_after_day_v1` adds one review for each pending
venue or global TP SELL. The first actual quote at or after the 24-hour
deadline tests the resting LIMIT first. If it still rests, the engine checks
the admissible price once. An unchanged price also consumes the review.
A global takeover starts a new deadline. The checkpoint stores the deadline
and the last observed quote time, including across gaps and restarts.

`python -m scripts.run_tp_day_review RUN_DIR` compares this policy with
signal-only sales on the common top ten and the top ten and twelve with venue
seats. Two further signal-only cases change BUY depth from 60% to 50%. The
matched report (`python -m scripts.tp_day_review_report RUN_DIR --publish-gallery`)
checks all six control trajectories against their archived frames. Its share
of capital-time after TP divides the cost-weighted wait for pending and filled
exit orders by total cost-weighted inventory time over the identical window.

## Two-year sequential protected-seat experiment

The adaptive runner uses the verified November 2024 through October 2026 LIMIT
inputs for 5,212 pairs. A grid step of 5%, global TP of 2%, hourly review, fixed
weights, protected ranking and one reserved seat per eligible venue apply
throughout. The four search axes are top size (10, 11, 12), BUY depth (50, 55,
60%), individual TP (6, 7, 8%) and venue TP (3, 4, 5%). The two intraminute
orders have separate continuous positions and share the same observed history.

Run `python -m scripts.run_tp_adaptive STUDY_DIR` using the approved executable
and validation receipt in that directory. A verified round is reusable on an
explicit restart. Six archived configurations establish financial parity.
Sixteen new configurations run in eight batches of two. Each choice and input
digest is frozen before that batch starts. The selector reads only the first
12 months of each preceding batch from checksummed training binaries.

The partially pooled Gaussian process has a shared Matérn-5/2 surface and
order-specific deviations. It estimates calendar uncertainty with common
quarter-block weights. The acquisition selects a pair by expected additional
dominated volume in worst-order RP, holding time and concentration. Feasibility
uses actual venue-month coverage. Candidate feasibility estimates influence
experimentation. A final qualifying configuration must have actual fills in
every covered venue-month in both orders. Degenerate acquisition scores use
a deterministic space-filling choice. [Batch hypervolume improvement](https://arxiv.org/abs/2006.05078)

The optional `record_monthly_holding_v1` observer records exact purchase
principal, the time integral of open purchase cost and ending cost per venue.
Each window includes its opening inventory in the denominator of average
holding. Portfolio concentration is the largest venue share of occupied
capital-time. RP includes all closures after both fees. Its monthly rate is
total RP divided by the number of months and the window's peak simultaneous
spent. A zero denominator has no defined rate.

Four expanding walk-forward fits freeze their predictions and rankings before
scoring the following quarter. The first training choice is also tracked
unchanged for the entire second year. The full-window recommendation selects
one constant configuration. All dates have appeared in prior research.
Eight adjacent quarters give 70 symmetric CSCV splits. The separate DSR
diagnostic uses monthly realized RP, skew, kurtosis and both raw and
correlation-adjusted trial counts. The paired calendar bootstrap also reports
sensitivity to three- and six-month blocks at the observed peak.
[CSCV and PBO](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf) ·
[Deflated Sharpe Ratio](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf)

The study directory holds the frozen protocol, round decisions, verified
engine receipts, the exact binary comparison, per-venue trade report and
gallery receipt. Preserved original fields and trade hashes must match all
twelve historical control trajectories before publishing the comparison.

### Venue and global TP SELL policy study, December 8, 2026

The continuous November 2024–October 2026 experiment uses the 5,212-market
research build. It compares three matched policies on 25 bases under both minute
price orders. At a scope TP, `keep` retains the accepted full-position SELL and
cancels BUY. `signal` prices the SELL at the fresh scope signal. `once60` also
checks the resting order on the first observation at least 60 minutes after the
signal. The old order has execution priority. A global takeover starts a new
deadline. Prices follow venue ticks and new orders require a later strict crossing.

The approved build, parent source hashes, two-file native patch, immutable plans,
Python sources and validation receipts are in
`/opt/grid-runs/tp-sell-policy-24m-20261208-r2/`. The original preflight
diagnostics remain in the sibling directory without the `-r2` suffix. The
wide-universe fixture exercises 257 markets under all three policies. Production
runs replay all 5,212. `progress.json` counts verified trajectories and lists
active groups. Each active group's `runs/<group>/progress.json` reports record
progress. On completion the worker verifies eight archival control paths, writes
`comparison.bin`, `RESULTS.md` and `EXCHANGE_TRADES.md`, then publishes the
verified Streamlit cards. Explicit continuation uses the same frozen
`scripts.run_tp_sell_study` entry point and study directory.

### Two-year grid spacing, BUY age and aggregate TP study

`python -m scripts.run_tp_buy_age run STUDY_DIRECTORY` replays both minute
price orders for the protected top-10 and top-12 controls. The fixed design
compares 4%, 5% and 6% grid spacing, then a 30- or 60-day limit on additions
to an open position. At the limit the study either cancels a resting BUY or
keeps that single order while it remains eligible. The timer starts at the
first fill and resets on full closure. Exits still require a TP and LIMIT fill.
The two TP matrices cross venue thresholds of 2–6% with global thresholds
of 1–6%, in whole percentage points. The original 4% venue and 2% global
setting runs once per control and price order.

The first twelve calendar months determine up to two combined settings per
control. The worker verifies the four original trajectories before continuing.
Each group checkpoints independently. Starting the same frozen command again
reuses verified groups and compatible checkpoints. The final comparison
includes exact closed RP, the simultaneous spent peak, capital-weighted
holding time, quarterly validation and BUY/SELL counts per covered venue-month.
`progress.json` tracks verified trajectories. `RESULTS.md` and
`EXCHANGE_TRADES.md` accompany the checked binary results.

### Two-year follow-up on the two covered leaders

`python -m scripts.run_tp_buy_age run STUDY_DIRECTORY --leaders` uses the
published top-10 control (5% grid, 8% coin TP, 60 days) and the top-12 control
(4% grid, 6% coin TP, 30 days). Both use venue TP 4%, global TP 2%, BUY depth
50% and a reserved selection place for each eligible venue. The same 5,212
markets enter each replay from November 2024 through October 2026 UTC.

The 18 mandatory settings change one parameter per comparison. Age limits
are 14, 21, 30, 45 and 60 days. Each coin TP also varies by one percentage point
in either direction. The optional `max_additions_v1` cap allows two or three
filled additions after the first BUY. It counts fills per open pair and
resets on full sale. The ranking and sizing of the reference ladder are common
to all arms. The existing TP SELL continues working after additions stop.

Only the first 12 months can select one two-factor combination per family.
Both price orders share the training calendar. The final comparison checks
the original four control trajectories, full-window net RP and peak spent,
cost-weighted holding through the end of coverage, and monthly venue BUY/SELL
counts. It reports quarterly walk-forward outcomes, paired block uncertainty
and selection bias across financially distinct archived paths. These are
retrospective observations on an already studied period.

### Hourly rank exit, November 2024–October 2026

The offline experiment combines two published controls, three individual TP
levels after a holding leaves the hourly top, and three treatments of its one
resting BUY. The reduced TP persists through re-entry until the position closes.
The old SELL sees the first actual quote. A replacement can fill on a later
strict crossing only. The next BUY can survive for 60 minutes after displacement
with a valid score, or also after loss of the score in the third treatment.
The deadline, addition-age cutoff, and a scope TP can each cancel it earlier.
The ordinary top, exchange price increments, and LIMIT settlement still apply.

Run `python -m scripts.run_rank_exit run STUDY_DIRECTORY` with the study-bound
engine and its build receipt. An interrupted run can be explicitly restarted
with the same frozen sources. Four original control paths must reproduce their
published financial frames and hashes. The first twelve months order the eight
interactions. All 18 settings run with both price orders. The comparison reports
net closed RP divided by 24 and peak spent, event-weighted holding through the
last day, and monthly trades within observed exchange coverage. The archive,
walk-forward folds, selection diagnostics, and results are bound to a frozen
gallery edition. The study publishes cards only after the independent checks.

### Hourly top size, BUY spacing and depth over two years

`python -m scripts.run_turnover_days run STUDY_DIRECTORY` uses the two published
rank-exit controls on 5,212 markets. Each family tests 10, 11 and 12 places and
4% and 5% BUY spacing. Six initial settings supply the first twelve months to
the paired hierarchical GP. Three further batches complete the registered grid.
The first-year leaders on net realized return and capital-weighted holding are
also tested at 40% and 45% depth. Both intraminute price orders start with empty
positions and continue through October 2026.

The optional `record_trade_days_v1` observer saves a BUY and SELL day mask per
UTC month and venue, including in checkpoints. The common availability calendar
counts raw observations per UTC day and reconciles to each archived venue-month.
A trading day is the union of the two fill masks. A venue contributes to a
window's minimum activity share when it has an observed day in that window.
Monthly coverage, realized RP, peak simultaneous spent and event-based holding
are checked separately. The turnover report also reconciles the closing margin
times monthly turnover to the exact RP rate. The archived studies retain their
original measurement resolution. `RESULTS.md`, `EXCHANGE_TRADES.md` and the
binary comparison are bound to the publication receipt.

`python -m scripts.run_tp_buy_grace run STUDY_DIRECTORY` compares coin TP 5%
and 6% in the two-year top-12 study at 40% grid depth. For each TP, an accepted
additional BUY is either cancelled on eviction from the ranking or retained for
up to one hour on a confirmed rank loss. The verified TP 5% grace control is
linked from the preceding study. Both intraminute orders use the same 5,212
pairs. The first year determines the order of the remaining trials. The report
includes all four settings, their interaction, four walk-forward quarters,
three- and six-month Bayesian block intervals, and archive-wide PBO/DSR.
Holding includes open inventory through the end of October 2026. Venue
activity uses UTC days and months with actual source observations.
The Streamlit route `?comparison=STUDY_DIRECTORY_NAME` opens the comparison
and links each of its eight rows to the corresponding verified result card.

The continuous two-year risk factorial takes all 5,212 admitted markets on seven
venues. Its immutable design crosses 512 grid and entry settings with eight
risk settings. Each trajectory starts empty on 2024-11-01 UTC and ends at the
exclusive boundary 2026-11-01. Native rank reviews use 60 or 120 minutes.
A confirmed displacement gives an accepted addition at most 60 minutes from
departure, including when the next review is later. A missing score cancels
the addition. The dedicated two-hour study is enabled by `rank_review_120m_v1`.

After the local regression suite and archive accounting check,
`python -m scripts.run_risk_factorial --seal DIRECTORY` binds the native build,
patch, evidence and a frozen controller. Run the same module with `DIRECTORY`
from `DIRECTORY/controller-source` to start or continue. The exclusive
research lock and native checkpoint identities apply to both price orders.
`progress.json` lists the two live progress files and calculates a throughput
estimate after four uninterrupted paired packets. A completed wave adds 256
settings and 512 checked cards to the Streamlit gallery.

Each decision uses completed first-year reference paths. Exact monthly RP and
observed-day masks are held in packet binaries. The final comparison includes
the archive-wide PBO/DSR, four advancing quarterly tests and paired three- and
six-month block estimates. Its metric is 100 times net realized closure profit
divided by 24 and by the highest simultaneous spent during both years. Target
eligibility requires the objective in both price orders and fills in every
observed venue-month. Among target hits the first tie-breaker is the exposure
time of invested funds, including open inventory through the window end.

The active selection takes the first two registered waves, with 64 base settings
and eight risk settings per base. All 512 settings run in both price orders.
Seal it with `python -m scripts.run_risk_factorial --seal-selected DIRECTORY`,
then run `--selected DIRECTORY` from `DIRECTORY/selected-512/controller-source`.
Use `RuntimeMaxSec=infinity` and `TimeoutStopSec=infinity` for its service.
The controller reuses verified packets and compatible native checkpoints. It
admits both waves regardless of the estimated duration. The time estimate in
`progress.json` is for display. Publication in `selected-512/` requires all
32 paired packets and the final input audit. The superseded 20-hour policy
and its frozen controller remain under `budget-20h/` for historical reference.

The offline rank-confirmation study uses two fixed 24-month bases. The optional
`rank_exit_v1.trigger` accepts `any_departure`, `confirmed_at_departure` and
`first_confirmed_outside`. A valid score outside the selected top can lower the
individual TP by the configured number of percentage points. In the last mode
a departure on missing features waits for a later valid outside score. Returning
to the top clears that wait. Existing SELL orders see each fresh quote before
any replacement, which requires a later strict crossing. The binary rank event
stream records departure reason, confirmation, replacement limit, takeover and fill.
A checkpoint includes the wait, position identity and committed stream prefix.

`python -m scripts.run_rank_confirm` freezes two exact control references and a
16-configuration first stage. Only its November 2024–October 2025 projection
enters the paired hierarchical GP. Its sealed choice supplies three combinations
per base for the second stage. The report gives both bar orders, principal-weighted
holding, executed trades and SELL days relative to each venue's observed calendar.

The independent-portfolio comparison replays the top-18 and top-16 controls
from that study. Each book keeps its own exchange and global exits. The optional
`position_tp_v1` lowers the individual take-profit by one percentage point
at all times, after a second filled BUY, after fourteen days from the first
fill, or on either or both conditions. A lower target already set on leaving
the ranking still applies. The standing SELL sees the next fresh price before
any replacement. Prices use the market's tick and fills require a subsequent
strict crossing.

Use `python -m scripts.run_portfolio_tp DIRECTORY --seal` with the build and
local validation receipts, then run the same module in the frozen controller
directory with `DIRECTORY --study-sha256 SHA256`. It checks all source and
rule hashes and compares the two ordinary books against their published
monthly finances, fills and trade fingerprints. Only the first twelve months
of the initial wave determine the testing order of the four combined rules.

The two ordinary books also record `record_portfolio_phases_v1`. Their binary
execution frames give the simultaneous cost of open inventory after all
markets have processed one OHLC observation. The final report reconstructs
one top-18 book plus one or two top-16 books. For each ratio it gives the
first global spent peak, net closure RP divided by 24 and that peak, and
overlapping fills at identical market, time, price and side. It checks cost
integrals, monthly peaks, venue fill counts and days against each book before
publishing the comparison. Actual order-book depth is unknown.

### Seven-exchange funding for two independent strategy books

The two-year study under `scripts.run_portfolio_funding` replays each required
book once per price order and checks its monthly ledger and trade fingerprints
against the original publication. The exact portfolio comparison adds costs
at each simultaneous execution and measures both the global maximum and the
sum of the seven exchange maxima. Monthly realized return is net closure RP
divided by 24 and the applicable funding requirement. The trading calendar uses
observed exchange days, including partial months. The elapsed holding period
weights each purchase by its cost and includes inventory still open at the end.

Use `python -m scripts.run_portfolio_funding --prepare ROOT` to reproduce the
capture manifest and input audit. Run the capture from its frozen directory.
Build the optional `grid_joint_peaks` CMake target to obtain `joint-peaks.so`.
`scripts.run_portfolio_funding_study seal ROOT` binds the tested executables,
control tapes, policy roster and coordinator. Launch `run ROOT` from the sealed
coordinator directory. It consumes verified capture packets as they arrive.
The 40 partner variants use the same primary book, five first-entry policies
and two review offsets. A primary fill becomes visible at the next observation.
Only the first twelve months inform the sequence of experiments. Study status
is in `analysis-progress.json`. The final `publication.json` links exact binary
results, the exchange calendar, chronological validation and the independent
source audit. Continuing either coordinator reuses its verified packets.

### Two-year RP and trading-regularity leaders

`python -m scripts.run_cross_leaders prepare ROOT --validation CHECKS.json`
binds the validated coordinator, engine, rule and source evidence. Run
`python -m scripts.run_cross_leaders run ROOT --study-sha256 SHA256` from
`ROOT/controller-source`. Use the same frozen directory and digest to resume a
stopped calculation. Published packets are verified and reused. A service can
run the coordinator independently of the IDE and SSH connection.

The archive stage compares 8,319 two-book portfolios using synchronized fills.
The new stage plans fourteen ten-setting packets in both price orders. After two
packets, `time-forecast.json` records the measured durations and the number of
remaining packets. The twelve-hour estimate controls the size of the queue.
Each started packet runs to completion.

`run-progress.json` identifies the active stage and its engine progress files.
`archive-publication.json` indexes the completed historical comparisons.
The final `publication.json` links the binary results, monthly executions,
selection-bias and walk-forward checks, and `RESULTS.md`. Both leaders require
trading in every observed exchange-month. The practical ranking also requires
holding at most seven days per unit of invested principal and executed sales
on at least 30% of each exchange's observed days in each price order.

### Matched daily stability and execution audit

Use `python -m scripts.stability_archive DIRECTORY` for the retained daily
catalogue and `python -m scripts.run_stability DIRECTORY --binary EXECUTABLE`
for the separate offline experiment. Use a fresh directory for each. To resume
an interrupted experiment add `--resume` with the original inputs and executable.
The parent plans pin all 5,212 market rules and sources. Each 12- and 24-month
window starts empty and is run in OHLC and OLHC order.

The 20 settings cross three single books and two independent portfolios
(B+C, B+2C) with global or venue-reserved rankings and ordinary or delayed
additions. In the delayed arm a filled BUY defers the next addition until a
fresh observation in a later minute. The new order cannot fill on placement.
A sale ends that position and allows a new cycle. Neither arm changes SELL
eligibility. The original arm can fill several successive levels on one quote.
Both arms assume full execution at the limit even for a restored BUY above
the current mark. Minute candles cannot establish fill quantity or priority.

Use `status.json` for progress. `verified/` appears only after checking the
native receipts, control results, transaction costs, trade prices, TP signals,
daily balances and concurrent peaks. `STABILITY.md` and `stability.bin` include
execution checks and exchange activity. The nine daily ranges include
intermediate marks before order acknowledgements. A jump in quote units can
therefore produce a large valuation before an existing LIMIT fills. Drawdown
uses the ordered end of each price phase. Closed RP uses actual simulated
proceeds after both fees. A matching ledger cannot establish token continuity.

`VALIDATION.md` and `validation.bin` compare the worst monthly RP rate across
the four scenarios, coverage, drawdown, balance ranges, holding, sales days and
sensitivity to the best day. The denominator uses the observed portfolio peak.
Activity uses only exchange-months with data. Seven days and 30% are preferences
in this experiment. The overlapping annual window and prior selection of the
books limit the retrospective inference. Suggestions do not launch another run.

Use `--strict-grid` to compare waiting for a rebound with skipping missed
grid levels. Both wait until a later minute after a purchase. A new grid
order must be below the observed price when posted and must cross on a later
observation. Skipping stops at the configured floor. The separate
`--neighbors` experiment holds this skip policy fixed. A varies the number
of ranked assets from 16 to 14 or 18. B and C keep their respective rankings
and allow up to two or three additions after the initial fill, per position.
The two portfolio weights use the same component executions. Each experiment
has its own manifest, controls and 20 settings across four scenarios.

After publication, run `python -m scripts.stability_tp DIRECTORY OUTPUT.bin`
with a separate output path. The compressed MessagePack artifact binds to
the verified receipt. It distinguishes decisions with no inventory, actual
SELL fills, incomplete exits and fully executed exits. The last SELL sets
the completion month. A global takeover can leave an earlier venue exit
partially filled. Each SELL belongs to its actual scope exactly once.
Copies multiply principal, fills and realized profit while sharing the
same decisions. Monthly RP reconciles to the original after-fee totals.
Frequency is descriptive. Execution at a TP can realize losses on remaining
positions after earlier profitable trades helped trigger that TP.

The research-only `--tp-freshness` comparison fixes skip and the original
rankings for all 20 matched settings. Its control requires current quotes
for every open position in the triggering scope. The `stale_zero_tp_v1`
arm gives unquoted inventory zero hypothetical sale proceeds for that
decision only. Both arms retain spent, cost basis, fees and open balances.
At a scope TP the stale arm cancels any working order for an unquoted
position and carries its inventory unreserved until its first fresh price.
Only then can it price a new LIMIT SELL. Its next strict upward crossing
can fill it. The single review is timed from placement. Without another
quote, the exit remains unfinished. No exchange order is sent.

Use `--tp-scopes` to isolate the two quote decisions. Each of four packets
runs eight independent books on the same observations. The two bases B and
C both reserve venue seats. In each pair of books the per-configuration
`tp_freshness_v1` is `fresh`, `venue`, `portfolio`, or `zero`. These mean
zero assumed proceeds for missing quotes in neither scope, in venues only,
in the whole portfolio only, or in both. The same-symbol delayed LIMIT rule
is unchanged. Do not combine the per-book field with the legacy experiment
flag. Each B/C pair produces B+C and B+2C from synchronized balances and
fills, giving 16 settings and 64 trajectories including the components.
Compare a single switch with both values of the other switch. Never count
a second portfolio weight as independent evidence.

The offline `--tp-cycles` study holds the R5 portfolio quote policy fixed.
Four window/order packets each have eight workers and twelve B/C books.
At venue/global TP levels 3/2, 2/2 and 3/3 percent, compare waiting for all
original global SELLs with `global_minimum_restart_v1`. Include B+2C using
the same fills and simultaneous peak. This gives eighteen matched settings
and 72 trajectories. The embedded volume and price decisions are unchanged.

Only at the existing one-hour global SELL review can an order be separated.
The old order sees the fresh price first. The reviewed LIMIT must exceed
the tick-rounded quote specifically due to minimum notional. A delayed quote
starts the hour at first placement. A tick tie, an ordinary pending SELL or
no new quote cannot separate a position. The original position retains its
order, ownership, fees and full balance exposure. Its pair remains blocked
until actual execution. Other eligible pairs may already buy in both arms.
Once every other original global SELL has settled, new TP cycles can start
in the affected scope. Separated balances and their eventual net closure
are excluded from new TP decisions only. No historical prices are changed.

Audit TP completions from the original episodes. A new cycle or the engine's
cycle reset counter cannot establish that a SELL executed. The last actual
fill owns the completion date. Old SELL counts and RP are subsets of global
totals. Check the 3/2 wait arm against R5 portfolio for every price order and
window with the native configuration IDs normalized for trade hashing.

The next offline comparison uses `--tp-additions` with venue and global
TP at 2% and the R6 minimum-notional restart. B is paired with the original
C at 1:1 and 1:2. Compare four B policies: control, young5, day1 and both.
With `young_five_buys_v1` count the first BUY in the five allowed fills
when the position opens strictly before the source's first record plus
30 days. The age at entry applies until the actual SELL. With day1, the
existing addition deadline cancels resting BUYs at entry plus 24 hours,
including during gaps. Do not sell inventory, change minimum lots, or
filter a market in response to either rule.

Each window and price order uses four B books and one C. In the explicit
`shared_joint_right_v1` mode all reducers read the same immutable C marks,
each writing only its own B output. Keep the original disjoint-pair rule
for previous runs. Reconcile the five individual books and eight joint
results per packet. Check the four paths of B, C and B+2C against R6's
venue2-restart controls. Report actual completions separately from signals.

### Matched B ranking widths

The offline `scripts.run_stability --tp-width` study freezes the R7 baseline
and varies only the number of assets admitted to B's ranking. It evaluates
10, 12, 14, 16, 18 and 20 places with a venue reserve. C retains 14 places.
The same seven books produce 19 distinct settings per window and price order.
Each B is measured separately and jointly with one or two copies of C using
the simultaneous spent peak. The shared C book is also measured separately.
The 18-place control and C are directly comparable with R7. The two windows
overlap and portfolio copies share market observations. The GP uses untested
intermediate widths for proposals and excludes duplicate proposals per family.

### Pre-funded orders after the width comparison

The research-only flag `--tp-ladder K` compares B at its original 18 places
and a different observed size K from the width study. Each size runs with
one, two or three resting lower BUY limits. An omitted `resting_grid_buys_v1`
is the exact single-order control. C is unchanged and shared, giving 19
settings over both windows and intraminute orders. Selection does not use
profit concentration. Test the baseline and the alternative K on identical
rules and histories. Windows overlap and all comparisons remain retrospective.

Only previously accepted, distinct prices strictly below their own posting
quotes can fill. An existing lower limit may fill at the same observation as
a nearer limit. New orders must wait until a later minute after a BUY, and
unexecuted orders retain their original timestamps. The aggregate SELL is
updated after each execution. The original seed convention, expiry of
additions, rank permissions, TP ownership and market rules remain in force.
The price jump model assumes complete fills at the posted prices.

For the multi-order arm the phase evidence appends the total resting BUY
principal and number of open grid levels before a grid execution. The Python
audit checks the intervening quotes and derives the reserve from the exact
minimum sizes and rounded distinct prices. The engine also checks the grid
funding including purchase fees. Unfilled orders consume quote_used and
enter the reserve comparison. The primary denominator stays the simultaneous
peak of actual open BUY cost, excluding unfilled orders. Both commissions
are included in realized profit. This is an offline comparison only.

### R10 standalone daily comparison

Run `python -m scripts.stability_leaders OUTPUT --binary ENGINE --observed PROOF`
against the retained spot research archive. OUTPUT is a new sibling of the R2
through R9 studies. PROOF is the verified receipt for the observed 15-minute
feature cache. Use the offline research Python environment with NumPy and
MessagePack. The R10 inputs, feature builder and independent source checks
are retained in `/opt/grid-runs/grid-stability-20261216/features-r10`. Reuse
the complete cache and its original hashes. The observed builder in the
retained study has the wide input bounds required for the 5,212 traded
markets and their topology references. The extra references cannot trade.
Prepare the historical execution explanations once with
`python -m scripts.stability_drivers ROOT/stability-r10 --archive-only --archive ROOT/archive --out ROOT/drivers-r10`
using the same source revision as the final analysis.

The `single_daily_v1` opt-in requires audited phase records and a separate
daily LIMIT book per configuration. It rejects joint books. Preserve the
strict skip rule and funded resting BUY across recovery. An omitted BUY age
on the 15-minute arms means no expiry. S07/S08 use complete intervals and
S09/S10 use closed nonempty intervals. The second member of each pair has
venue seats. All four retain the accepted venue SELL price at global
takeover and have no hourly repricing. The global exit owns subsequent
sales. S14/S15 keep the earlier minimum-notional restart controls.

The runner schedules 12 packets, with up to 32 calculation workers and a
90 GiB shared replay RSS budget. Use the identical command with `--resume`
after interruption. Reuse a completed packet only with matching inputs and
checksums. Keep incompatible attempts separate. The R2 anchor must match
on every day, on all four paths. Only the atomic verified directory holds
the published results. The manifest binds the reports and binary data.
Each analysis file ending in .bin in that directory holds zlib-3 compressed
MessagePack. Engine streams use their existing framed binary format.

Read REPORT.md for the two windows, ARCHIVE.md for historical comparisons,
DRIVERS.md for exits and changes in balances, and MODEL.md for selection
diagnostics. Keep the exact four-case return gate separate from statistical
estimates. The holdout periods overlap the original historical selection.
Trading rules, full execution at crossed limits and price ordering are
research assumptions. No private trading or operational behavior changes.

### After R10 · minute review of outstanding LIMIT exits

For subsequent standalone spot experiments use these four plan fields together.

```json
{
  "reprice_sell_on_scope_tp_v1": true,
  "reprice_sell_on_new_minute_v1": true,
  "release_closed_pairs_on_venue_tp_v1": true,
  "release_closed_pairs_on_global_tp_v1": true
}
```

Omit other repricing schedules. Each new UTC minute with a quote first
tests the resting order. If necessary, replace the remaining scope SELL
at the opening observation, only when its tick-rounded admissible price
changes. A replacement requires a later strict crossing. A missing minute
cannot trigger a sale or a review. The minimum order amount can keep a
LIMIT above the market. Empty and sold pairs may resume BUY subject to
the ranking while unsold inventory remains reserved. Individual TP rules
are unchanged. Keep R10 and earlier historical controls on their recorded
policies. The minute setting can be tested with
`tests/research/test_minute_exit_sell.py`.

### R11 standalone spot series

Use `python -m scripts.stability_minute OUTPUT --binary ENGINE --observed PROOF`
beside the verified R10 directory. The experiment binds the R10 receipt, the
15-minute feature caches, 5,212 source instruments, the minute-review build
and four independent replay scenarios per strategy. Use `--resume` with the
same inputs to reuse finished packets and compatible checkpoints.

M01–M10 release eligible pairs after either aggregate signal. M11–M14
replicate M03–M06 with venue BUY blocked until the venue exit finishes or
a global signal takes ownership. All 14 check the old SELL before changing
its price on a fresh minute. The independent verifier follows each position
from the first signal across takeovers until sale or the observation cutoff.
Report waiting time on sold positions and all positions separately. Count each
BUY or SELL in its observed exchange calendar and each TP by its actual scope.

Use `python -m scripts.publish_stability_gallery OUTPUT --publish` only on
a completed, verified panel. The staged extension verifies daily scopes and
membership before switching the local viewer. Keep old receipts and editions.

### Result cards

Drawdown is the largest decrease of equity from a prior high, divided
by peak simultaneous spent in percentage mode. Holding duration is the
integral of open purchase cost divided by total purchases, including
outstanding lots up to the end of observation. Use each scope's own clock.
The original minute accumulator has an error bound of three seconds on
the weighted duration under the four-phase model. Mark these estimates
with ≈. Leave missing observations and zero purchase denominators empty.

### R12 · New TP cycles while a previous LIMIT is still resting

For the next offline spot comparison, keep the four R11 minute/release
settings above, record TP episodes and waits, and set
`independent_minute_tp_cycles_v1` to true on each strategy. The ten N
strategies match M01–M10. The four controls that stop an entire venue
are excluded. For a verified R11 sibling directory, run
`python -m scripts.stability_independent OUTPUT --binary ENGINE --parent R11_RECEIPT_SHA256`.
Use the SHA-256 of R11's verified/verified.json. Resume only with the same
build and parent using `--resume`. The existing gallery publisher accepts
the verified output.

A signal cancels BUY orders in scope and places one admissible aggregate
LIMIT SELL per affected pair. Fresh minutes check the resting SELL first.
Reprice only if its allowed price changes. No sale on a stale observation,
on equality or by the same point that placed the order. Missing prices,
minimum cost and lack of a strict crossing can all delay a realisation.
A fresh cycle may trade other ranked pairs immediately. The outstanding
pair keeps its BUY block, one sale reservation, original basis and holding
clock until a fill. Its basis remains in the portfolio peak spent calculation.
Only the TP target for the new cycle excludes that previous position and
its subsequent closing result.

Venue-exit positions remain in the current global calculation until sold or
taken over. A takeover retains the original wait clock and credits the
actual fill only to the global exit. A later signal of the same scope
cannot reclaim an earlier pending order. Count signals, exits completed by
actual fills, and positions still waiting separately. A reset is not a fill.
Check statements against the per-pair price path, day balances, TP owner
ledger, and counts by venue and month. These are minute-bar research
assumptions. Order queue, depth, latency and partial fills are unobserved.

#### Independent LIMIT exits and empty TP signals · 2026-12-17

In the updated spot research engine, independent minute cycles use
`tp_freshness_v1=portfolio` even when omitted. The previous independent
studies used fresh quotes throughout. Preserve their inputs, builds and
receipts. The new calculation keeps the full basis and fees but assigns
zero sale proceeds to an unquoted position **only when testing global TP**.
The last mark still applies to Equity. A confirmed global exit can take
over a venue exit. With no fresh quote the pair waits without a working
SELL, retains its inventory and cannot buy. Its first fresh observation
prices the LIMIT. Only a later strict crossing can execute it. Previous
global SELLs never belong to the next cycle. Venue TP still requires fresh
quotes on its own eligible positions.

For LIMIT research an exit requires at least one eligible position. A
profitable individual sale of the last position leaves the current cycle's
RP, peak and BUY grid in place. It does not create an episode, count a
completion or restart the ladder. A later BUY can make that cycle eligible
again. The validation-only configuration flag `empty_reset_control_v1=true`
reproduces the former reset for a paired comparison. It is included in
the configuration identity, checkpoint policy and financial result.

Run `python -m scripts.run_leader_execution OUTPUT --compare-empty` with
the verified R10 templates and `build-five-bingx/grid_backtest` beside
OUTPUT. Run `python -m scripts.leader_execution_audit OUTPUT` after completion.
The five leaders each have two price orders and two separate starts. Each
pair shares a packet, source hashes, ranking, funded resting levels and
global valuation. Both resetting the ladder and restarting the TP baseline
are part of the control. Compare net closed RP divided by 12 or 24 and
the simultaneous portfolio spent peak. Recheck the earlier v2 comparison
with its original `build-five-nonempty/grid_backtest` and original sources.

#### BingX spot LIMIT notional · 2026-12-17

Version 3 reuses the same frozen CCXT catalogue and candles. Rebuild only
the BingX rule rows and bind the complete roster to a new SHA-256. The
[BingX spot symbol reference](https://bingx-api.github.io/docs/#/en-us/spot/market-api.html#Spot%20trading%20symbols)
deprecates `minQty` and `maxQty`. For a tick-aligned LIMIT price, take the
smallest multiple of `stepSize` that meets `minNotional` and any independently
reported unified quantity minimum. The exact principal before fees must
also fit `maxNotional`. The market-order limit has no role here.

Do not remove a symbol from the ranking for an expensive anchor. A seed
can retry at a legal price. Skip only an unplaceable grid level before
reserving quote. Apply the same inclusive bounds to the whole SELL basket.
An oversized SELL gets no reservation or fill. Inventory and spent stay in
the book. After a scope TP, retry on fresh minute reviews and require a
subsequent strict crossing. The simulator keeps one aggregate SELL and
never splits positions, drops cost or fabricates liquidation. These are
research assumptions under a dated rules snapshot, not evidence of the
rules in force on the historical trade dates.

### R13 · Protected fixed-lot leaders

Run `python -m scripts.stability_top_leaders OUTPUT --binary ENGINE --parent R12_RECEIPT_SHA256`
alongside the verified R12 archive, using the same executable. The original
annual leaders share a 5% step, 8% coin TP, 5% venue TP, 2% global TP and
60% floor depth. Cross 20/40 ranked assets, 15/60-minute reviews of 15-minute
bars, complete/observed windows, and optional venue seats. Reuse the four
matched N03–N06 controls. Only 12 new standalone variants require replay.
Keep the strict R12 BUY and independent LIMIT exit policy throughout.

### Current BUY execution · 18 December 2026

The per-pair one-minute BUY throttle has been retired. New plans omit the
setting. The current engine rejects attempts to enable it, including inside
a configuration. Read-only verification retains the original archive hashes
and distinguishes the historical behaviour. Start a fresh study on the new
build and keep checkpoints with their original executable.

For the full LIMIT grid, reserve eligible orders before fills. Multiple
previously posted levels may execute at one strict crossing in the same minute.
An order created during a price observation cannot fill at that observation.
The order price must satisfy the venue tick and notional limits. The change
does not affect the once-per-minute review of pending scope SELL orders.

### Token conversions in new offline LIMIT studies

Use the v2 feature template for the same trading roster, ranking cadence
and observation policy as the replay. Use fresh output directories.

```sh
python -m scripts.token_units FEATURE_TEMPLATE.json NEW_FEATURES
grid_backtest selection-features NEW_FEATURES/plan.json > NEW_FEATURES/receipt.json
python -m scripts.token_units REPLAY_TEMPLATE.json NEW_REPLAY \
  --features NEW_FEATURES/plan.json NEW_FEATURES/receipt.json
grid_backtest research-sweep NEW_REPLAY/plan.json
```

For a replay without ranking, omit the feature steps and `--features`.
Both plans carry the same full-history events for traded sources from
`research/token_units_v1.json`. The calendar records the exchange evidence,
assumed halts and exclusions. A price jump alone cannot trigger a conversion.
The commands preserve existing templates, checkpoints and raw candles.
Rebuild the ranking cache whenever its calendar changes. The engine checks
the input hashes and adjacent raw timestamps before replay.

The 18 December 2026 inventory contains 343 documented transitions, including
the [ICP3S](https://www.gate.com/zh/announcements/article/41035) and
[SUSHI3S](https://www.gate.com/id/announcements/article/32806) consolidations.
Of these, 314 apply to 239 of the 5,212 traded pairs. Only traded sources
contribute events, even when the feature plan includes extra topology inputs.

The [Gate ROUTE swap](https://www.gate.com/announcements/article/39013)
converted 100 old units to 3,333 new units. A replay holding ROUTE across
5 September 2024 06:00 UTC can leave a fractional lot whose allocated cost
requires a recurring decimal. The engine refuses an unrepresentable cost
instead of rounding. The November 2024 and November 2025 fresh starts are
after this boundary.

### Seven-venue delisting study, 18 December 2026

The optional LIMIT input `delistings_v1` binds the mode, the digest of
the canonical calendar and the ordered events to the scientific plan.
`research/delistings_v1.json` is the reviewed offline snapshot. Compile
it with `scripts.delist_calendar.compile_calendar` from the archived
`sources/<venue>/events.json`, evidence snapshots, source inventory and
the 72-strategy input list. Digests apply to the local evidence (which
can be a dated text extract) and the specific raw file for each market.
Recompilation checks the archived evidence and exact roster. Never derive
a trading stop from the last price. Reuse only the matching token-unit
feature caches. Apply listing eligibility before allocating ranking places.

The reference counts are 707 events on 703 archive markets. 583 apply to
579 of the 5,212 research markets. Of these, 536 stops fall inside the
two-year window, 45 announcements precede a later stop and two earlier
stops govern a new listing inside the window. Coverage is incomplete.
In particular 119 older BingX pages could not be retrieved. XT lacks
reliable original announcement times. No matching events were found on
the admitted OKX and XT subsets. All seven venues remain in the study.

* `stop_only` permits regular orders until the official stop.
* `block_all` cancels all resting BUYs and prevents new ones beginning
  with the first full UTC minute following publication.
* `block_entries` applies the same restriction to flat markets and allows
  a held position to continue its existing grid until closure or stop.

An unknown publication provides no advance warning. If the exchange gives
a range for trading cessation, use its beginning. A retracted notice can
end the BUY restriction without a stop by setting both stop and resume to
the withdrawal minute. Use separate confirmed intervals for later notices.
The stop takes precedence over the first quote at that timestamp. It
removes orders without posting any fill or releasing inventory cost.
Old inventory stays frozen across a reused ticker. A flat market can
resume only at a confirmed listing. Historical marks used in the balance
are not liquidation proceeds. The prior TP, fee, quantity and unit-change
rules still govern trading on eligible markets. No production change.

The experiment directory is `/opt/grid-runs/delist-20261218`. Its
`tools/launch` invokes `python -m scripts.run_delist_study` with that
directory and the study's frozen independent packet verifier on
`PYTHONPATH`. The verifier uses the ledger from the token-unit study
with an injectable ledger type for the additional per-fill checks.
The launch requires the archived parent study, inputs, feature files,
calendar evidence, Gate cohort, matching binary and local tools. For
manual recovery after a stopped run, use the same launch script and
directory. Completed packets are checked again and compatible checkpoints
are retained. Never copy a checkpoint between policies or builds.

Read `status.json` for group state and `runs/*/engine/progress.json`
for individual readers. Four sequential groups contain 20, 20, 16 and 16
strategies, each tested in both price orders over 12 and 24 months with
all three modes. Each group publishes a cumulative `comparison.md` and
`comparison.json` only after its independent ledger checks. The verdict
requires lower median remaining cost on stopped markets and no higher
median cost-weighted holding time in each of the four scenarios. A
separate check requires monthly net RP divided by simultaneous peak
spent to reach 10% in all four. Nothing switches the Streamlit publication.

#### Storage for the 864-case delisting run

The offline companion `grid-delist-compact-20261218.service` runs
`python -m scripts.compact_delist watch` separately from the backtest.
It admits only the frozen study and packets present in both independently
checked and published results. Here publication means the local study
report, independent of Streamlit. Incomplete packets and `.attempts` stay
untouched. Check `storage/status.json` and `storage/watch.log` in the study
directory. If the study was stopped, restart the companion after resuming
the study with `bash /opt/grid-runs/delist-20261218/storage/launch`.
A second companion cannot acquire the same storage lock.

Each packet keeps its plans, summary and receipts. Its `packed/` directory
has a manifest and individual Zstandard files for the original MessagePack
series, configurations and any checkpoints. Compression streams all bytes
without re-encoding. The worker verifies decompressed SHA-256 and lengths,
syncs the archive, atomically renames it, then removes only matching raw
copies. A restart with both versions present revalidates them before
pruning duplicates. The original audit implementation bound by the
pre-compression manifest is retained under `storage/original/`.
The storage revision has its own `storage/code.sha256`.

For programmatic replay checks or graph preparation, use
`with scripts.delist_storage.packet_files(folder) as readable:` and
consume the data inside that context. The ledger audit already does this.
The temporary directory is removed on exit. To export a single packet
permanently, use a fresh destination outside the study and datasets.

```sh
/opt/grid-tools/results-viewer/bin/python -m scripts.compact_delist unpack \
  24-olhc-observed-r60-1-block_all /tmp/grid-p10-export
```

Only after the study reports COMPLETE, with the run lock held and all
864 checks, 120 packets and the regenerated comparison reconciled, the
worker rechecks every archive before deleting the two possible checkpoint
files from each archive. The manifest retains their original fingerprints.
Financial files, raw candle sources and existing Streamlit publications
are excluded from checkpoint cleanup. A failed check stops the companion
without stopping the replay.

#### Dated LIMIT rules for the P12 and Q10 pilot

The offline pilot in `/opt/grid-runs/rules-20261218-r4` compares the eight
published P12/Q10 controls with B1 and B2 over the same 5,212 exchange-pairs.
Each 12- or 24-month window starts empty and ends at 2026-11-01 00:00 UTC
(exclusive). Each has independent OHLC and OLHC runs. The fixed top 40,
venue seats, 60-minute reviews, 5% step, 8% position TP, 5% venue TP,
2% global TP and 60%/50% BUY depths are inherited from the matched
`block_entries` packets. Ledger conversion ratios and stops remain separate
from order increments. This is an assumption-based simulation.

* Each venue, pair and denomination starts with the frozen assumptions.
  Only the fields in a dated notice or verified catalogue change. Archive
  observations are rounded up to the next minute, never backfilled. For
  published windows use the end of the window. A quoted previous value
  does not establish a start date. On relisting or conversion, do not carry
  observations from the previous identity or denomination into the new one.
* `research/market_rules_notices_v1.json` contains normalized numerical
  facts and URLs. Their fingerprints bind the extracted facts. Gate archive
  files require both local SHA-256 and matching archive digest. Unknown
  history is explicit in `rule-coverage.json`, including excluded snapshots.
* B1 permits the original assumed minimum until observation. B2 withholds
  BUY eligibility on the old denomination until quantity step, minimum
  quantity and minimum cost have all been observed. Ranking can then admit
  another pair. Outstanding ownership, spent and TP-only exits remain in
  the ledger. B2 uses retrospective knowledge of subsequent conversions.
  It measures sensitivity and cannot be used as a real-time trading signal.
* The v2 sweep binds the entire event list and policy in the plan hash.
  The active terms belong to each strategy. Accepted orders use placement
  terms until an applicable cancellation. The inventory quantum stays
  constant when increments change, with integral strides for new orders.
  A coarser amount step leaves the unoffered quantity free. A new SELL
  uses the largest aligned quantity, subject to all other limits. On fill
  the unsold FIFO tail and its exact basis remain owned and rejoin on
  the next BUY. The rejoined cost basis can put the new SELL below the
  current quote. The first eligible fill is a later price observation
  strictly above the limit, including a later phase of the same minute.
  Voluntary repricing preserves an accepted order when a
  replacement cannot be placed. Explicit venue cancellations still apply.
  Event audit columns 2 and 3
  record the placement quantity step and lot count. Column 10 records the
  placement millisecond (zero-based indexes). A v1 plan cannot use the calendar.
* The Python verifier tests the minimum executable quantity, tick, notional,
  maxima, cancellations and chronology independently before delegating to
  the frozen exact fee, FIFO, balance, holding, TP and delisting checks.
  A packet may be compressed after verification. The full set is required
  for publication and checkpoint cleanup. `comparison.json` retains the
  exact ratios. Monthly RP is 100 × realized net of both fees divided by
  elapsed full months and by the simultaneous peak spent of that replay.

For a new offline reproduction, set ROOT to a **fresh** directory under
`/opt/grid-runs/` starting with `rules-`. Use an already built research
binary from this source. Replay uses the shared research lock and activates
the local gallery after verification. For a retry use only the second
command with the same root and binary. Never compile into an existing run.

```sh
export PYTHONPATH=/opt/grid:/opt/grid/src:/opt/grid-runs/delist-20261218/tools
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
PY=/opt/grid-tools/results-viewer/bin/python
"$PY" -m scripts.market_rules --root "$ROOT"
"$PY" -m scripts.run_market_rules --root "$ROOT" --binary "$BINARY"
```

Read `status.json`, individual `runs/*/engine/progress.json` and
`publication/status.json` separately. A completed computation does not
by itself confirm gallery activation. `report.html` compares both policies
with the same-period controls, including July reservations and selected
daily RP changes. Public evidence is incomplete across all seven venues.

### Fixed opening balances on seven venues (2026-12-19)

The approved independent study uses all 72 single strategies, two fresh UTC
starts (November 2024 and November 2025), both OHLC and OLHC through October
2026 and two funding policies. Each of the 576 evaluated runs starts with
10,000 USDT, zero inventory and no transfers. Neither case carries orders,
profits or positions forward from calibration. The two policies are:

* Equal opening wallets.
* Half divided equally, half in proportion to each venue's maximum funding
  need in the 30 **preceding** UTC days. Use the larger need from the two
  prior candle orders for the same venue and strategy, so both evaluation
  paths have identical funding. Zero demand still receives the base share.
  With no demand anywhere, split equally. Distribute indivisible micro-USDT
  by largest remainder with venue order as the deterministic tie-break.

A calibration wallet has an intentionally non-binding ceiling. Any refusal
invalidates that calibration. Its initial amount minus the lowest observed
free cash (including the BUY fee reserve) measures the maximum need. Only
this difference enters sizing. Each evaluation uses its own cash ledger.
No account can fund another account's orders. Before submitting a full grid,
reserve its principal and 0.20% BUY fees including the seed. When cash is
insufficient, defer new grid admission until a subsequent review, cash
release or applicable term change. Existing BUYs can fill together and
SELL is independent of grid affordability. The refusal counter counts
requests, not fills or unique markets. Existing quote_used reports reserved
principal. The funded result additionally records minimum_free after
reserving remaining BUY fees. Fixed balances are bound to the plan and
checkpoint. The legacy unfunded reporting path remains available.

Use all 5,212 research markets with block_all, verified conversions and
dated B1 changes where available. The old-quantity minimum and other
missing terms use declared snapshot assumptions. In particular, the
2 October–1 November 2024 calibration has no in-window dated snapshot.
The portfolio allocator uses past demand only, but historical terms and
the static universe are not proven point-in-time. Seven true trading
resumptions reset ranking history at the first new observation. A withdrawn
notice does not reset it. Old holdings cannot sell at a recycled ticker's
prices. No automatic credit or migration to a different symbol is assumed
without a tradable, evidenced mapping. The audit records frozen_on_relisting.

For a new empty /opt/grid-runs/venue-funding-* directory, copy the compiled
research executable as features_engine and grid_backtest. Use the same
offline Python environment and frozen verifier path as the B1 pilot above.
Run scripts.venue_funding_inputs as a module with the directory argument
to build the three timestamp-aligned feature sets, then run
scripts.run_venue_funding with that directory. Reinvoke the latter after
an interruption with the same build. Inspect status.json, calibration/,
allocations/, runs/, checks/, results.json, comparison.json and finally
publication/status.json. Admission checks include calendar, source, engine
and financial hashes, no overspending, exact fills, and both funding methods.
The 10% comparison uses RP after both fees / months / 10,000. The older
RP / peak spent measure stays separate. Publication requires a complete
matched study. The final ranking is in-sample on overlapping windows.

### P12 global exit check

The offline validation row flag `global_exit_net_check_v1` adds a condition to
the ordinary global trigger for independent minute LIMIT cycles. With 0.2% on
each side it requires `499 × marked sale proceeds >= 501 × purchase principal`.
Use the new global exit's full principal including costs without a fresh mark.
Only fresh observations of eligible lots add proceeds. Missing quotes and
unsellable remainders contribute zero. A minimum notional may raise an order
price but cannot increase the estimated proceeds. Outstanding global exits
stay separate. Pending venue exits still belong to the global calculation.
Past realized gains cannot subsidize this check.

A failed check leaves the independent venue and individual decisions intact.
Passing the check starts the normal LIMIT exit. Later prices, minimums and
partial availability can change the realized result. The paired study uses
the 24-month B1 P12 control with block_entries and no initial cash cap in
OHLC and OLHC. The historical control and native trading profile are unchanged.

### Reusing the 5,212-pair research inputs

Keep the installed inputs under `/opt/grid-runs/shared-research-inputs` outside
the result cleanup list. `spot-5212-v2` retains the original rule evidence and
`coverage-5212-v1` records the observed venue calendar. `retained-controls-v1`
isolates the 20 controls that were stored in mixed packets. The B1 lot assumptions
belong to the historical experiment. These files do not establish current
exchange rules.

After a study is verified, `scripts.research_replay_inputs.freeze_plans` stores
its packet plans and shared calendars in a fresh file in `replay-plans-v1`.
Keep its SHA-256 receipt and the exact engine binary. To prepare a fresh plan
for the original two-year B1 packet, use an empty destination that does not
exist yet.

```sh
base=/opt/grid-runs/shared-research-inputs/replay-plans-v1
python -m scripts.research_replay_inputs "$base/rules-20261218-r4.bin" \
  d3a3a67b5649da3fc2d27ba519cb1d004a5fe08a6749e315118bddadf2635ac1 \
  24-ohlc-B1 /opt/grid-runs/rules-20261218-r4/grid_backtest /opt/grid-runs/new-p12-replay
```

The command writes a plan with resume disabled. It runs no trades. For a new
single strategy, supply a complete configuration with a new ID via
`--strategy FILE` on an unfunded template. Recompute demand-based allocations
for each new funded strategy using the pre-start calibration period.

Preserve each historical source version. For updated data or rules create a new
verified manifest, calendars and study in separate paths. A modified source at
the original path stops preparation. No refresh downloads data automatically.

Under the exclusive research lock, before any C++ reader starts, retain verified
ranking files by SHA-256 in `ranking-parts-v1`. Use same-filesystem hard links
so each file occupies space once. Linking changes the inode change time.
The funding workflow keys `selection-features-v1` by the producing binary hash
and the full feature plan except its output path. A change to ranking inputs
such as source hashes, cadence or a relevant event calendar triggers a rebuild.
A damaged entry stops preparation. A change confined to strategy or lot settings
can reuse identical rankings and always requires a new simulation.

### Dated asset identity for independent selection

The optional `asset_identity_v1` array binds a venue, ticker, UTC minute and
ownership key. Keep project names and evidence URLs in
`research/asset_identity_v1.json`. The study accepts the first observation
of a traded listing or a verified relisting boundary. Unresolved tickers keep
their original group. Do not infer a project from a price discontinuity.
Apply the key to both sides of topology markets, ranking seats, exclusive
ownership and exposure. The old position stays frozen when its listing stops.
A renamed market can share its ownership lock. Cash, quantities and orders
never move between listings. In particular an old frozen lot can still prevent
a new entry on the reused pair. Peer-book experiments use static asset keys
and reject the dated calendar.

For the P12/Q10 comparison use an empty research directory with the same
release binary at `features_engine` and `grid_backtest`. In the existing
funding research environment with its frozen packet verifier, run

```sh
python -m scripts.asset_identity "$study"
python -m scripts.run_asset_identity "$study" "$funding_parent"
```

The first command prepares one observed-history cache with the dated calendar.
The control reads the unchanged parent cache. Both arms replay the same 5,212
markets on one build with separate starting balances. A change to the registry
requires a new study. Both startup windows use the preceding 30 days for
demand sizing. Check `same_wallets` for any secondary allocation effect.
The comparison file includes exact RP, peak spent, counts of fills and daily
closing occupied capital. Daily closing peaks can miss intraday reservations.
B1 still makes assumptions about unavailable historical rules. The registry
does not certify the identity of every remaining ticker or change live trading.

For the full funded follow-up, use the same local verifier environment as the
parent and an empty sibling directory whose name starts with `venue-funding-`.

```sh
pin=$(python -m scripts.queue_identity_funding "$next" --stage "$parent" "$pilot" "$cleanup_status")
python -u -m scripts.queue_identity_funding "$next" --run "$pin"
```

Run the second command under a local supervisor independent of the IDE.
The queue holds only its own lock while waiting. It requires a verified and
published 576-case parent and waits for the specified cleanup to finish or
report a block. A blocked cleanup leaves less free space. Input validation and
disk checks still apply. Inspect `queue-status.json` and the cleanup status
separately. Keep the same queue digest when resuming.

Both periods recalibrate all 72 strategies on the preceding 30 days in both
price orders. The funded evaluation runs 70 strategies. Four sealed pilot
packets supply the 16 P12/Q10 results after matching the project calendar,
rules, ranking data, build and newly computed allocations. Only the compressed
financial files share storage with the pilot. Any mismatch prevents publication.
`wallet-changes.json` records changes to the 144 demand-based allocations
relative to the ticker study. Equal splits must remain identical. The local
gallery retains both studies with separate record identifiers.

### Full funded replay with latest available quotes (2026-12-20)

The offline `--capped-tp` study sets `tp_freshness_v1=last_known_capped` in
both calibration and evaluation. Venue and global TP use the current mark
or the last observation of the same listing in the same denomination.
This mark may price a LIMIT. Only a subsequent actual price strictly above
the limit can fill it. A halt, conversion or relisting cannot supply a
synthetic fill. Existing exit orders keep their original cycle ownership.

Each threshold excludes positive unrealized proceeds net of both fees
on unofferable amounts, including conversion fractions, the FIFO tail
below an amount step and gains below minimum notional. Losses still count.
This adjustment applies only to the trigger. All balances, inventory cost,
marks, fees and spent retain their ordinary accounting. A scope with no
eligible position cannot generate an exit.

The fixed-budget mode recalibrates and replays all 72 original strategies and
12 single-strategy variants. P12 and Q10 keep pair TP 8% and venue TP 5%.
The global TP control is 2% and additional levels run from 3% to 8% by
one percentage point. Each grouping produces 672 evaluated cases with B1,
both funding policies, both windows and both price paths.

Use the offline environment above, including the frozen packet and ranking
verifiers. Prepare the ticker study inputs as above. In a separate project
study directory stage the same executable as both `grid_backtest` and
`features_engine`, the same two rules calendars and coverage file, and the
verified `registry.json`. Start the ticker command under an independent
supervisor. After its manifest and status exist, stage the second job and
run it under its own supervisor.

```sh
python -u -m scripts.run_venue_funding "$parent" --capped-tp
pin=$(python -m scripts.queue_identity_funding "$next" --stage-full "$parent" "$registry_sha256")
python -u -m scripts.queue_identity_funding "$next" --run "$pin"
```

The queue waits for verification and publication of all 672 ticker cases.
It builds project rankings with the bound identity calendar, recalibrates
the prior months, and compares 168 demand allocations. Equal allocations
must match. This queue uses no pilot results or retirement jobs. Keep the
original study dependencies available through both publications.

### Project replay without balance limits (2026-12-20)

The selected successor of the 672-case ticker study uses `--unlimited`.
Stage it in a fresh directory with the parent's verified ranking binary as
`features_engine`, the observer build as `grid_backtest`, the identity
registry and the same rules files. The queue binds both executable hashes.

```sh
pin=$(python -m scripts.queue_identity_funding "$next" --stage-full "$parent" "$registry_sha256" --unlimited)
python -u -m scripts.queue_identity_funding "$next" --run "$pin"
```

All 84 strategies run from both starts in both price orders, for 336 cases.
There is no opening wallet, allocation or prior-month funding probe.
`measure_venue_funding_v1` records the peak shortfall separately on each
venue, including the full executable grid and pending BUY fees. Net cash flow
already includes the fees on fills. The observer always admits the grid.
Each case reports `required_by_venue` and their sum `required_capital` for
separately funded venues. Daily cash balances use these retrospective amounts.
They are unknown at the start of the simulation. The monthly RP comparison
uses each case's own requirement. The separate RP / peak spent metric keeps
its original denominator. Comparing this study with the ticker study changes
both grouping and funding, so the difference cannot isolate either effect.

New unlimited queues pin `parallel_packets_v1`. The runner combines packets
only when their period, price order, settings and ranking inputs match. The
84-strategy matrix uses 40 source passes instead of 44. The original 1a and
1b packets remain separate because the pinned engine's duplicate check omits
the difference between one-hour and two-hour ranking reviews. Each pass still
validates all 5,212 sources. Older queues retain their original packet layout.
Up to five readers share 32 strategy workers and a 90 GiB admission budget.
When a reader finishes, the next packet that fits can start while up to two
separate processes verify completed ledgers and compress their files.
The runner restores the declared result order before publication. Check
`runs/status.json` for engine completions and `status.json` for audited rows.
Resume only with the pinned build, plans and inputs.

For grids with a positive seed, ranking computes the exact ladder cost
when a score tie needs breaking or the selected market needs sizing. A change
in the dated trading rules invalidates the cached cost. The full-scan test
compares both score types, venue seats, cost ties, a lot-size change and
the emitted trades and series. On a 66,876,333-record Q12 OHLC prefix, strategy
time fell from 43.68 to 8.96 seconds and elapsed time including source checks
from 97.22 to 61.62 seconds. The configuration checkpoint state and the binary
series matched. This timing covers one prefix only.

### Shared spot product exclusions, 2026-12-21

See [the product admission rule](LIVE_CORE.md#shared-spot-product-exclusions-2026-12-21).
New sweeps keep the original source IDs, full data checks and dated calendars.
`source_count` counts audited histories. The summary's `trading_universe_v1`
reports the eligible product count, excluded IDs with reasons and policy SHA-256.
Eligibility still requires timing, listing, history and order checks. Both the
fast and reference ranking paths exclude ineligible instruments before allocation.
An excluded endpoint also removes a topology edge from other assets' scores.

New local sweeps default to `/opt/grid-builds/module1/research-current/grid_backtest`.
This separate offline executable includes the pre-execution Equity peak in LIMIT
drawdown. The previous spot build and its native runtime remain in place.
The historical matrix-detail reader keeps its pinned executable.
Build the ranking cache with the new replay executable. An old cache with
affected inputs is rejected even when the excluded instrument never traded.
Keep old reports and caches bound to their original binaries. A historical
return cannot be corrected by subtracting trades because rankings, funds and
portfolio TP events may all change. A fresh replay is needed for new returns.

The offline roster check covered 40 source plans of the last identity study.
Of 5,212 audited histories, 4,744 passed product screening. The 468 exclusions
were 447 Gate, 17 OKX, two HTX and two BingX. All seven venues retained pairs.
The archived 336 scenarios all contained at least one BUY in an excluded product.
These counts apply to this snapshot only and are not selection constants.

### Portfolio top 100 and three empty starts, 2026-12-21

This study used the then-current offline limit of 100. The paper controller keeps its existing
limit. The last identity study provides 84 starting profiles. After replacing
only the portfolio top size, 69 distinct profiles remain. Keep the review
cadence, bar policy and venue-seat flag in the comparison. The two profiles
that required complete bars had no reserved seats. Every replay starts with
empty positions, uses no wallet cap and measures each venue's funding need.

The full window runs from 2018-01-01 through the minute starting at
2026-12-16 14:44 UTC. The shorter windows begin on 2024-12-01 and 2025-12-01.
Both end at 2026-12-01 00:00 UTC exclusive. Each has OHLC and OLHC runs.
The full-period card covers 108 calendar months including partial December.
The report also gives a separate average over the 107 complete months.
Snapshots are B1 assumptions before dated observations. Coverage of historical
token changes, project identities and delistings outside the original study
window is incomplete. These results are assumption-based research.

Use a fresh output directory with the pinned offline executable named
`grid_backtest`. Run `python -m scripts.run_top100_history OUTPUT` from the
project's results environment. The runner binds the previous study, input
histories and extension receipts. Calendar entries retain their base hashes.
A separate `tail_v1` descriptor binds the extension in both the ranking and
replay. Gaps stay in the data. The engine validates both segments and their
ordering. Ranking files are sparse and released after the corresponding
packets have been checked and compressed. Keep the original sources, study
receipts and engine for reproduction.

Check `status.json` and individual packet progress in `runs/`. A complete
study has 414 distinct results and a separate alias list in `study.json`.
`scripts.top100_gallery.publish` checks the packets and daily cards in a
staging directory. Its default mode leaves the active catalogue unchanged.
The background job selects the new edition only after these checks succeed.

### Funded TP from the previous signal (2026-12-22)

The offline sweep accepts `equity_tp_v1: true` per configuration with
positive fixed venue wallets, both TP levels, independent minute cycles
and `last_known_capped`. Omitting the flag preserves the peak-spent rule.
The new rule applies only to the historical experiment. It does not alter
live execution, the wallet ledger or pair TP.

Each scope starts with its assigned cash. Its signal equity includes cash
reserved for BUYs once, paid fees, all owned inventory at its latest valid
mark and the expected 0.2% SELL fee. The existing cap removes only positive
net gains on unsellable quantities. The trigger is
`current_equity >= reference_equity * (1 + tp_pct / 100)`. Exact integer
comparisons include equality. A signal requires a position eligible for a
new exit. An earlier pending SELL remains owned until its fill and can
affect the next trigger through a change of value or execution price.

Global TP has priority and records the portfolio reference and every
venue's own equity at that instant. A venue TP updates its own reference
only. Later SELL fills never reset references. The next cycle may begin
while existing LIMIT orders await a strict crossing. A signal is neither
an executed sale nor a guarantee of a positive realized result.

Daily TP event frames store `equity_before` and `equity_at_signal` in
USDT. Global events also store `venue_equity_at_signal` in report order.
Each aggregate cycle saves `equity_reference` in the result and checkpoint.
Checkpoints with a different reference policy are rejected.

The first comparison uses P12 and Q10 separately. For each strategy and
period use the same seven wallet amounts across all variants and both
price orders. Split 5,000 USDT equally and allocate another 5,000 by
peak demand over the preceding 30 days, using the higher demand of the
two price orders at each venue. Use the original spent rule for this
calibration. Compare the spent control with equity at the original 2%
global and 5% venue targets and equity at 10% global and 5% venue targets.
All three use the same unleveraged instrument policy, project identities,
B1 terms and delisting calendar. The two independent starts are November 1
of 2024 and 2025. Both windows end just before November 1, 2026 UTC.

### Wider Equity rankings (2026-12-22)

The offline sweep accepts up to 300 distinct ranked assets. At 100 or
more it writes one configuration report at a time, including checkpoint
state. The paper controller retains its separate limit.

Compare P12 and Q10 at 120, 140, 160, 180 and 200 places against their
100-place controls. Change only the number of places. Keep the same
10,000 USDT split between the seven wallets for each profile and window,
the hourly ranking with venue seats, and the 8% pair, 5% venue and 10%
portfolio TP thresholds. An unfunded grid waits for its full reservation.
Track actual purchases, active venue months, holding time and funding
refusals alongside Equity growth and maximum drawdown. Top size limits
new selections. Existing positions may remain outside the ranking.

When queuing a study that shares ranking files, wait for the current
reader to release the research lock before creating or removing hard links.
Changing the link count changes inode ctime. The reader checks ctime at
completion and rejects a changed file even if its contents are identical.
Keep the previous study's feature parts in place through recovery.

### Realized amounts and the 300-variant follow-up

In the current Equity reports, RP (`realized_profit`) sums positive closed
results after both fees. RL (`realized_loss`) sums the magnitudes of
negative closed results. Realized PnL is RP minus RL. Total PnL adds
unrealized PnL and equals the change in Equity for these fixed-wallet
studies. An open loss of 2 following closes of +10 and −4 gives RP 10,
RL 4, realized PnL 6 and total PnL 4.

Keep archived frames, report hashes and index keys unchanged. In earlier
reports and binary balance bars the signed amount was called `rp`. The
gallery index column `rp` is a monthly percentage of peak spent. Pass
only amount records to `scripts.realized_metrics.realized_amounts`.
Signed totals alone leave RP and RL unknown. The additive
`realized_metrics_v1` block on Equity runs reconciles to the existing
closed-profit and loss counters. New summaries name both numerator and
denominator and keep exact ratios until display.

`scripts.equity_variants` varies P12 and Q10 independently over a
portfolio top of 120 through 300 in increments of 20. For grid steps
2%, 3% and 4% use the base TP thresholds, or change just one threshold
to pair 10%, venue 3%, global 5% or global 2%. Replace the ten previously
tested step-4 base configurations through top 200 with step-5 controls
at top 220 through 300. Retain the original wallet amounts per profile
and window. Each setting is scored after all four replays finish.

Rank independently by the minimum monthly growth in Equity, realized
PnL and RP across both orders and both overlapping windows. Each rate
uses the amount over the window divided by calendar months and starting
capital. For settings meeting the 10% Equity target with trades in every
available venue-month, also rank by worst drawdown in USDT, then worst
capital-weighted holding time. These comparisons are in-sample simulations.

### Grid weights and intraminute TP checks (2026-12-23)

The strict single-strategy daily LIMIT replay with `prepost_full_grid_v1`
accepts `portfolio_selection_v1.weight` of `fixed`, `raw` or `sqrt`.
`scripts.equity_variants.grid_weight_variants` copies one fixed control into
three matched configurations. Preserve wallets, ranking, seats, depth, TP
thresholds, trading rules and calendars. The profile's `step_pct` sets the
fixed step only. The adaptive modes retain that field for source comparison.
Their active spacing is the per-cycle `cycle_step_pct` in the selection report.

Over the preceding 30 days, E counts observed venues and P counts observed
venue/pair listings containing the asset. Relative weights are E × P or its
square root truncated to six decimals. Among the ranked assets, let m be
each asset's least expensive complete minimum-lot grid including BUY fees
for integer steps from 1% to 10%. The common multiplier is the largest
ratio of m to weight. At entry choose the smallest step that fits the
asset's weight times this multiplier. The venue must still fund the full
grid. A restart validates resting orders against the step selected at
entry. The fixed control uses the same wallet check.

Both portfolio and venue TP are evaluated after each synchronized price
phase. Signal timestamps encode phase indices 0–3 as offsets of 0–3 seconds
from minute start. Decode them using that run's OHLC or OLHC order.
The offsets are synthetic. In particular all observed highs are aligned
in the H phase. This can trigger an exit even when the close misses the
threshold. The historical bars cannot establish simultaneous executable
bids. The weight comparison keeps this trigger unchanged.

### Automatic local Streamlit publication

The Equity TP and top-100 history runners hand completed studies to
`scripts.auto_publish_gallery` after verification. A separate local cron
job from `deploy/grid-gallery-publish.cron` runs the same module with
`--pending` every two minutes. This covers frozen runner copies and
processes that exit between verification and publication. It needs the
local results environment and a working gallery, with no IDE session.

The scan reads supported studies directly under `/opt/grid-runs`. It
skips active runs, busy publishers and existing publications. Interrupted
attempts resume on the next scan. Failed attempts retry after ten minutes.
Each study keeps its publication state and any error in
`publication/status.json`. Inspect the scheduled job with
`journalctl -t grid-gallery-publish`. To retry a single verified study
immediately, run `python -m scripts.auto_publish_gallery STUDY_DIRECTORY`
in the local results environment. This never invokes the trading simulator.

Equity admission checks both candle orders for both windows against
the individual packets, including the original wallet amounts and
financial totals. The publisher stages and verifies the daily charts
and cards before switching the active catalog. The open results table
checks for a new catalog every 20 seconds. Existing card links stay valid.

The direct MR runner also publishes after the final verified status write.
Repeating the command for a completed study retries the handoff without
starting any engine workers. A separate MR run with the same display title
gets its own suffix and matching identifiers in the daily chart bindings.

For standalone four-window workers, register the study immediately after
creating the immutable plans and manifest. Use a fresh durable directory
for each study. In the existing results environment run
`python -m scripts.mr_experiment "$scratch" "$study" "$shared_calendar"`.
The same command can be called after the ledger checks to publish immediately.
The existing pending job also processes registered experiments every two
minutes. It waits for all four checked ledgers and lossless archives. The
import verifies the input plan, executable, period, order, strategy settings,
trade hash, venue funding and the decoded financial tapes. It saves those
packets under the durable directory before the ordinary gallery admission.
It never executes a binary found by the scan. Unregistered scratch files
and the independent trader prototype are outside the scan.

## P12 listing counts and repeated wick reversals, 2026-12-29

The offline `grid-mr-eqb-v1` study crosses two listing counts with four
treatments on P12-D08-P90-w60-top. Trading remains restricted to eligible
unleveraged USDT spot pairs. The optional `all_quote_listings_v1` policy
also counts participation on either side of other markets. A listing
needs an observation in the previous 30 days. The two graphs use the
same trading and observation stop events where known. The additional
quotes lack a comprehensive historical stop calendar. Their recency
limit still applies. Ranking uses the 90-day Protected window and
hourly portfolio top 220 with venue seats in every arm.

* One observed market gives a 4% step. Two or more give 3%. The local
  TP follows the step assigned at cycle admission. A five-minute rise
  uses the lowest observed price during confirmation. After a complete
  SELL the next anchor is capped by the executed limit.
* For each direction, count returns to or inside the 3% boundary after
  a strict one-minute excursion beyond it. Either direction qualifies
  when at least two returns account for a strict majority of the
  corresponding excursions in the previous 60 days.
* `none` uses the listing rule alone. `rank` halves the score of a
  flagged market once. `widen` assigns a flagged market 4% on the next
  cycle. `both` combines the treatments. Changing the width also changes
  the local target, ladder funding and number of orders. The historical
  effect measures the whole policy.

Build `grid_backtest` and `grid_abn` together. From the repository use
the local results Python environment and a fresh output directory.

```sh
python -B -m scripts.mr_eqb "$new_root" "$build/grid_backtest" \
  /opt/grid-runs/equity-mr-defense-20261229 \
  /opt/grid-runs/shared-research-inputs/mr-eqb-listings-v1
"$new_root/launch"
```

Eight packets use four execution slots each. The two read-only feature
sets are accounted for separately. The runner checks the four USDT
rank controls against the D08 receipts, verifies the fills and daily
financial series and publishes the results. `eqb-report.json` contains
matched differences by start and price order. The annual window overlaps
the continuous two-year window. Wick-related BUYs and positive local
SELLs are exposure diagnostics. The candles do not measure available
liquidity. The Python paper feed and its exposure checks are unchanged.

The 2026-12-29 local run at `/opt/grid-runs/equity-mr-eqb-20261229`
finished and published 32/32 cases. The four D08 controls matched.
Using all quotes instead of USDT with the ranking penalty changed the
minimum of four monthly Equity growth rates from 14.91% to 14.09% and
the worst daily-close drawdown from 2.63% to 4.48%. Keeping USDT and
adding the wider step to the ranking penalty lowered the maximum
share of BUYs on a reversing lower wick from 9.53% to 8.71%, with
worst drawdown 4.03%. All cases covered 79 or 150 available venue
months. Local validation passed 10 CTest checks and 294 research tests.

The subsequent retirement receipt is in
`/opt/grid-runs/retire-pre-cap-20261229-wY92R7Jo/receipt.json`.
It covers the detailed journals of 18 superseded MR studies, interrupted
window and trial data, obsolete ticker controls and the associated old
catalogs. The old summaries, input plans and dependency records remain.
The mixed reentry study was retained intact. The active catalog passed
the checks for 264 cards and 60 daily packs, including the new EQB cases.

## P12 ranked funding and spacing, 2026-12-29

The 2026-12-29 offline study is under
`/opt/grid-runs/equity-mr-rank-20261229`. Its launch snapshot uses
`grid_backtest` SHA-256
`768bac2968dba58f3e63e5ff3491ab943982aafc3fd882c26771929e6ea1dbbf`.
Keep the old binaries with their own checkpoints. The new funded MR
checkpoint includes the current funding order and, for ranked spacing,
the pool size and frozen rank inputs. Resume only with a matching build.

* The per-venue half takes ceil(eligible markets / 2) independently on each
  venue. A project can hold several seats. The portfolio top selects at
  most 220 distinct assets, with one seat where eligible per venue.
  Both use final score descending, reference grid cost ascending, then
  SHA-256 of the full market ID. Every review refreshes the entire priority
  order even when membership is unchanged.
* New flat grids on the same price phase compete in that order after
  fills and releases. Existing reservations stay owned. Each wallet can
  admit only a complete grid plus fees. A refusal lets the next candidate
  try. The first quote after a review reprices a still-unfunded grid
  without raising its anchor. An admitted cycle keeps its step even if
  the rank or listing count changes. Uplifts retain five minutes of
  confirmation and the minimum observed price. Reentry retains the SELL cap.
* For `spacing=ranked`, let P be the count of active USDT markets for the
  asset with observations in the preceding 30 days, r its one-based
  final rank among n selected assets, and C the chosen ceiling.
  The percent step is the nearest whole number to
  `3 + (C - 3) * ((7 - min(P,7))/6 + (r - 1)/max(1,n - 1))/2`.
  Half ties round up. A common 3% ladder resolves cost ties before the
  rank is known. Only the actual grid is funded. With few listings even
  a high-ranked asset can have a wide grid. The local TP also equals that
  step, so changing C tests both entry spacing and the corresponding TP.
* A 60-day upper-only penalty uses the same reversal definition as the
  paired two-direction penalty, halves the score and therefore affects
  both membership and rank. Completed hours only. The new GRIDWINU table
  uses a separate signature. Its 95,066,880 flag bytes differed from the
  corresponding GRIDWIN1 flags in 15,180,323 positions, all subsets.
  Both volatility arrays were byte-identical. High and Low execution
  remain enabled on every arm. No candle observation proves executable
  depth or removes historical B1 assumptions.

The matched controls R01–R04 compare the two selection universes for
7/30 and 90/60 days (volatility/penalty). Three repeat D01, D11 and D08
with revised funding and tie resolution. The eight global-top arms
R05–R12 compare C in {10, 20, 30, 50} with both directions or only upper
reversals. All use independent venue wallets totaling 10,000 USDT.
Run the following from the repository using fresh output directories
and the results Python environment. Reuse the verified upper cache for
identical selection inputs and market rules.

```sh
mkdir "$upper"
python -c 'import json,sys
p=json.load(open(sys.argv[1]))
p["upper_wicks_v1"]=True
json.dump(p,open(sys.argv[2],"x"))' "$usdt/plan.json" "$upper/plan.json"
"$build/grid_abn" "$upper/plan.json" "$upper/windows.bin" 32 --windows > "$upper/receipt.json"
python -B -m scripts.mr_rank "$new_root" "$build/grid_backtest" "$defense" "$upper"
"$new_root/launch"
```

The runner verifies the ledgers, packs completed packets and publishes the
48 cases before producing `rank-report.md` and `rank-report.json`.
Report monthly Equity growth, signed realized PnL and positive realized
profit as percentages of starting capital and daily-close drawdown from
running peak. Use the continuous 24-month observations for chronological
validation. Independent annual starts share calendar data with that period.
The hierarchical and GP contrasts are exploratory. PBO and DSR cover
this study's roster, not the lifetime selection process. The new step and
upper flag are offline only. See `LIVE_CORE.md` for Python eligibility.

Local validation at launch passed all 10 CTest targets. In the MR Python
suite 265 of 271 checks passed in the engine test environment. Six
Streamlit checks required pandas and passed in the results environment,
which also passed the added ranked-view check and the combined 29-test
rank, report and adaptive suite. The synthetic ranked replay checks the
same two funded grids before and after restart, on the direct and cached
paths, with both wick signatures. The full historical series continues
separately under the transient unit `grid-mr-rank-20261229`.

## P12 F01–F24 re-entry correction, 2026-12-30

The owner requested a fresh replay of both BUY-only batches and removal
of the interrupted outputs. Rebuild from the checked plans, input
calendar, features and the approved matrix as described in
`cpp/backtest/README.md`. Do not reuse a prior strategy checkpoint.

In the capped C++ experiment, the final execution of the sellable quantity
now protects the next grid through ranking changes and scope cancellations.
The same rule applies when a sub-lot remains. Its units and basis stay in
the ledger. A confirmed lift replaces the price anchor. A rule change
starts a fresh confirmation interval even when it follows a restart.
Local target percentages and selection policies are unchanged.

Synthetic checks used both OHLC and OLHC for every F profile with a
local SELL outside the selection at minute 119 and readmission at 120.
All 48 cases waited for the lower BUY at minute 122. Restoring at either
side of readmission matched uninterrupted trade, configuration, event and
minute files byte for byte. Separate tests cover later scope cancellations,
initial entries, a change of rules, sub-lots and a second token conversion.
These checks concern the offline simulator. No exchange connections or
live-state changes are needed.

The corrected executable SHA-256 is
`0d24f9d601c68894c6fae493286399cf3ecf21ec871e39c3a3f95e6f55467d4f`.
It passed 17 CTest targets and 566 Python research tests. The original
matrix SHA-256 remains
`ac80d137f8838664947d7ac4df3f7bb692ea17239b1440198d8715e231b52082`.
The two fresh roots are `/opt/grid-runs/equity-mr-buy-only-reentry-20261230-1`
and `/opt/grid-runs/equity-mr-buy-only-reentry-20261230-2`. The transient
unit `grid-p12-buy-only-reentry-20261230` checks the first publication and
handoff before calling the second launcher. Check each root's `status.json`
and `publication/status.json` for completion and gallery visibility.

## F01–F24 open-position lift and SELL ordering, 2026-12-30

The owner approved replacing the re-entry-only run with two fresh batches.
Use `scripts.mr_buy_only --lift-open-grid` after the five positional
arguments. The original matrix stays pinned as `matrix.base.json`. Each
derived ID has the suffix `-lift` and sets `mr_v1.lift_open_grid`.
24 single strategies × 12 and 24 months × OHLC and OLHC give 96 fresh
cases. The end is November 1, 2026 UTC, exclusive. Each venue retains its
own funding, together 10,000 USDT per case.

On a confirmed rise, use the minimum over five minutes. Repost the
unfilled BUY levels on the higher anchor and recompute the minimum
quantity for each new price. Preserve the executed quantities and costs.
Recheck all outstanding levels and the venue's cash including fees.
A working ordinary SELL moves proportionally to the anchor. Successive
lifts use a single original price ratio and round upward on the current
price grid. The new price does not change the portfolio cost basis.
A crossed old SELL takes priority. After a full sale, wait for inventory
before posting another SELL. A partial or scope exit keeps its own rules.

After any new BUY, promote the next resting level first. Start again
with the usual TP on the current basket. If this rounded SELL is at or
below the highest remaining BUY, apply the same local TP to that BUY.
For example, with equal lots at 96 and 123.49, TP 8% gives 118.53.
A remaining BUY at 118.55 sets the revised SELL to 128.04. A further
fill at 118.55 resets the calculation to the new basket TP of 121.70.
Every admitted SELL must be strictly above the resting BUYs. Multiple
previously submitted orders can still execute on the same observation.
A SELL created on that observation cannot use it for a fill.

The simulator models instantaneous replacement. It does not infer
queue position or the exchange response time from a candle. A touch
alone does not fill the SELL. A price must cross it. In live handling
final order reports determine the actual fills. See docs/LIVE_CORE.md.
The saved lift budget records the cost at lift time and the first
remaining level so recovery after a change in lot rules and loss of a
ranking slot can reconstruct the funded tail.

Local release SHA-256
`51292fc36637c0b45aea5df0af9857ad7a34ae3b1ab81b30a31cad6be993b20c`
passed 17 CTest targets and 594 selected Python research tests including
24 focused lift tests. All 24 profiles passed synthetic checks in both
price orders with byte-identical restored output before and after a lift.
The launch check verified 96 unique cases, no resume, both separate
starts, independent venue funding and 32 threads per batch.

The retired run had 32 fully verified cases across six packets. The
compressed summary and receipts are under
`/opt/grid-builds/p12-open-lift-20261230/control/`.
The offline service `grid-p12-open-lift-20261230.service` runs
`/opt/grid-runs/equity-mr-open-lift-20261230-1` then
`/opt/grid-runs/equity-mr-open-lift-20261230-2` after the first
batch's minute, publication and handoff checks. The launch receipt
does not establish completion or publication.

### Reusing CPU capacity during a replay, 2026-12-30

New GRID studies built from this checkout share a 32-slot scheduling
budget. The stability runner starts eligible packets first, then lends
remaining capacity to current packets. Daily lanes release their slots
after their last job. The top-100 history runner releases each allocation
before independent verification. The baseline thread count stays in the
plan. The scheduler passes an increasing count through an anonymous
in-memory descriptor scoped to the child. The C++ owner reads it at block
boundaries. New workers start at the current generation. They cannot repeat
the preceding block. The owner still orders the output, and checkpoint
producers retain the original concurrency bound.

The `replay_workers` fields report the base width, grant and available
strategy workers. Each configuration has one sequential state. A packet
of six configurations can use six simultaneous strategy workers. Input
verification can use a larger grant, and asynchronous minute compression
can grow to eight workers using the same queue budget and Zstd level 22.
The grant is a scheduling limit for strategy work. Additional helper
threads exist, and actual CPU use depends on ready work and I/O.
The original launch and resume snapshots retain their pinned binaries.

The local candidate at
`/opt/grid-builds/p12-open-lift-20261230/perf2/build/grid_backtest`
has SHA-256 `8df0f685c4e8523734f4348f14f3c55627ab448644e51eedf05b699b22e442ea`.
An offline probe with 32 configurations grew from 2 to 8 to 32 workers
in both price orders. The minute, phase and configuration tapes matched
the prior release byte for byte. On 44 blocks of the annual OHLC top
packet (26,629,960 input records), the control had two slots. The second
probe received eight after block four. The third started with eight.

| Wall seconds | Two slots | Handoff | Eight from start |
| --- | ---: | ---: | ---: |
| Strategy, output and checkpoint | 25.42 | 8.63 | 7.93 |
| Of which owner wait for minute compression | 14.59 | 1.36 | 1.51 |
| Engine elapsed including validation | 133.47 | 117.13 | 41.98 |

These probes ran concurrently with other workloads. The output hashes
and checkpoint states matched. The speed ratios apply to that prefix
only. Local checks passed all 17 CTest targets, the 600-test research
suite and overlapping targeted checks. No trading parameters changed.

### Independent GRID runs, 2026-12-30

Each new MR study owns one run directory. Its plans, binary,
source snapshot, balances, fills, checkpoints and reports stay there.
The runner records the source roster fingerprint and the required derived
tables in `input-set.json`. It checks effective paths after choosing
restart plans and before dispatching workers. Every packet must use the
same market roster and write only to its own engine directory.
Market histories come from the read-only `/opt/datasets` archive.
Reusable derived tables live in `/opt/grid-runs/shared-research-inputs`.
All GRID studies share the market event calendars. The read-only store
`/opt/grid-runs/shared-research-inputs/calendars-v1/<sha256>.json` keeps
one file per distinct revision. New studies link to those files for B1,
identity changes, delistings, token conversions and rule notices. A calendar
update creates a new hash. Previously pinned studies keep their original
links. Older readers that require regular files use hard links.
The C++ packet format still embeds the applicable events in its sealed
execution plan. Before dispatch the planner checks B1 events against the
shared file and checks that the event lists agree across packets. The
input manifest records their hashes. Never remove calendar versions as
part of a results cleanup.
Run-local inputs are allowed outside the packet output tree. Paths into
another study, including symlink aliases, fail validation. Input hashes
remain subject to the normal engine checks.

For the 24 P12 configurations the independent input directory is
`/opt/grid-runs/shared-research-inputs/p12-buy-only-v1`. It contains the
eight template plans, matrix, shared calendar link, study descriptor and ledger
checker. The former output path and ancestor hashes in the sealed templates
record provenance. The planner replaces the output path before replay.
Prepare either batch with a fresh destination and the verified executable.

```sh
python -m scripts.mr_buy_only NEW_ROOT GRID_BACKTEST 1 --lift-open-grid
python -m scripts.mr_buy_only OTHER_ROOT GRID_BACKTEST 2 --lift-open-grid
python -m scripts.compact_results_gallery PUBLISHED_ROOT
```

The last command only inventories the publication. It reports the source
digest, daily packs, minute directory including assets and retained roster.
An explicit retirement still requires checking for readers and pending
reports, staging the retained roster with `stage`, validating the switch
with `select_preview` and removing the released links along with the study.
Published graphs use hard links. Removing just one name leaves the data
allocated. Never unlink a shared ranking file during replay. The final
two-batch comparison needs both studies until the report is complete.

The new CLI prepared 16 plans covering 96 cases in RAM with identical
scientific hashes to the running series. An independent preparation also
passed with Python file opens denied for earlier run directories. No trades
were rerun. Inventory of the active catalog returned 312 cases across
11 studies with 68 distinct daily packs before retirement. After the
switch all 48 retained cards and the eight daily packs passed verification.
Both sets of 48 scenarios prepared again with shared calendars in RAM
and preserved the original scientific hashes. Local checks passed 224
targeted tests with the compiled engine, Ruff and mypy on 18 files.
Previously frozen runs retain their own launchers.

### Paired P12 wick-density replay, 2026-12-30

This offline experiment isolates a BUY change at fixed local SELL percentages.
The historical F03 control uses 8%. D03 changes only the local TP to 6%,
equivalent to F14 moved from 7/30 to 90/60. D01 and D02 compare 15% and
20% to F03. D04 and D05 compare those floors to D03. Each packet contains
the same six profiles and per-venue balances totalling 10,000 USDT.
There are four independent starts covering November 2024 or November 2025
through October 2026, each in OHLC and OLHC. All profiles use protected
top 220 with venue seats, USDT listing counts, hourly review, 90-day
volatility and the existing two-direction 60-day rank penalty. The rank
penalty and the new floor are independent signals.

For each market at hour t, count distinct observed minutes in [t−24h,t).
Count a minute once if 10H > 11 max(O,C) or 10L < 9 min(O,C). Use decoded
float32 values promoted to binary64 and reset at the instrument identity
and relisting boundaries. A count of 30 or more activates the configured
floor at the next ladder plan using this review. It also changes the
ladder cost used in ranking ties and funding. It never cancels an existing
ladder simply because the flag changed. While inactive, normal listing
spacing is 3% or 4%. Keep shadow fills, full reservations, the five-minute
confirmed lift and re-entry based on the executed SELL. A different path
of fills can change the cost basis and thus the absolute exit price.
The local target percentage never comes from the density floor.

The GRIDDEN1 table is market-major with a 72-byte header containing the
magic and the hex SHA-256 of newline-terminated source IDs in feature order.
The signed-off receipt pins the time range, thresholds, generator, feature
plan, roster and exact table digest. The table is shared by both starts.
Use scripts.prepare_wick_density for a fresh input set and scripts.mr_density
for the six-profile study. The input is verified before use. Missing,
corrupt, misordered and unused tables fail. Publication requires the
archived F03 trade digest in each scenario. Research only, with no changes
to trading accounts or the live Python owner.

The 2026-12-30 offline launch uses /opt/grid-runs/equity-density-20261230
and the transient unit grid-p12-density-20261230. The 5,212 verified source
files include 4,744 eligible markets. The table flags 7,481 market-hours
before the leverage exclusions and 7,415 afterwards. This counts time
with a signal, independently of whether a grid is selected or trades.
All 17 CTest targets passed. The 122 focused local tests included both
intraminute orders, independent runs versus a shared six-profile packet,
fixed SELL pricing, additions, restarts and malformed input rejection.
With the same 81.60 entry and a 0.01 tick, steps 3%, 4%, 15% and 20% all
produced 86.50 at TP 6% and 88.13 at TP 8%.

### Listing steps, narrow bodies and delisting exits, 30 December 2026

The archived study at `/opt/grid-runs/equity-shadow-20261230` used the
former `--shadows` option in its pinned snapshot. Its four independent
packets cover OHLC and OLHC with fresh 12- and 24-month starts through
31 October 2026 UTC. Each uses the same seven separate venue allocations
totalling 10,000 USDT, protected ranking over 90 days, a 60-day wick
window, global top 220 with venue seats, the five-minute confirmed lift
using the minimum price, the executed SELL re-entry cap and wick fills.

| Local TP 8% | Local TP 6% | Treatment |
| --- | --- | --- |
| S00 | S05 | F03 and D03 with the new delisting exit and existing 4–3% BUY spacing |
| S01 | S06 | One through seven observed USDT listings give BUY steps of 9, 8, 7, 6, 5, 4 and 3 percent |
| S02 | S07 | Seven steps with an additional upper-shadow ranking signal |
| S03 | S08 | Seven steps with either directional signal |
| S04 | S09 | Seven steps with a separate declining-price ranking signal |

The cycle fixes the BUY step at grid planning. The local percentage stays
fixed through changes to the BUY step. A change in filled prices or quantities
can change the cost basis and the absolute SELL price. Compare S01 with S00
and S06 with S05 for the listing effect. Compare each additional treatment
with S01 or S06 in its own period and order.

`scripts.prepare_wick_density --shadows` builds GRIDSHD1 from completed
observations only. At review hour t use [t−60d,t), trimmed for relistings
and identity changes. Require |C−O| ≤ 0.01 O and H > 1.10 max(O,C) for the
upper count or L < 0.90 min(O,C) for the lower count. Five observations
in one direction suffice. Three upper plus two lower do not qualify.
A qualifying flag or the original wick signal halves the protected score
once. The decline arm instead multiplies the existing wick-adjusted score
by (1−DD30) when the last observed 15-minute close is below the first over
the preceding seven days. Require at least two completed, observed intervals.
All three treatments change rank. They impose no ban on resting wick fills.

All 40 cases specify `delisting_exit_v1=true` with `block_all`. This is an
explicit owner amendment to TP-only closure. On the calendar action minute
cancel BUYs and immediately offer all sellable lots using the last observed
mark, rounded up to the venue tick and minimum notional. No profit threshold
or confirmation delay applies. Preserve a pending venue or global exit and
its attribution. Check the resting order before repricing on the next minute.
Only a later strict crossing can fill. A withdrawal restores the ordinary TP.
The stop cancels any unfilled order. Its inventory and cost remain frozen,
including across ticker reuse. Count new calendar fills and after-fee PnL
separately. The earlier block-only runs retain their original semantics.
This is an assumption-based replay and leaves the Python trading owner unchanged.

The new gap tests give the same result for three missing bars and three
unchanged bars at 95. With an announcement at minute 2 the order fills at
95 on the next observed 96 at minute 5, in both OHLC and OLHC. If that
observation is at the stop, it cannot fill. In the actual S00 OHLC minute
tape the Gate DON balance at 06:54 UTC on 6 May 2025 is valued using the
last price from 23:52 the previous day. The full 21.25598 USDT mark is
reserved again by the close of that minute. At 08:00 the unfilled order
is removed and that value becomes free base. Its cost remains occupied.

For a fully verified and packed minute packet under disk pressure,
`scripts.delist_storage.compress_checkpoints` can transfer the two working
copies to checksummed level-22 Zstd entries in the same archive. It checks
the financial payload first, matches each decoded checkpoint to its receipt
and commits the manifest before retiring redundant working copies. The normal
export path recovers all four files. Only the whole-study verification and
publication step retires the checkpoints. The two annual packets in this
study were exported into temporary RAM directories and all four SHA-256
digests per packet matched after compression.

### Current listing inputs and full-order controls, 30 December 2026

The default preparation command is
`python -B -m scripts.mr_density "$new_root" "$build/grid_backtest"`.
The four plans use the same seven venue allocations, independent starts and
calendar as the prior controls. All four verified feature headers contain
7,562 market paths, including 1,599 paths in 25 additional quote currencies.
The trading input has 5,212 USDT sources, of which the unleveraged subset
has 4,744 eligible markets. A path count is distinct from a token count.
Only observations available at the decision enter the 30-day listing count.
The protected score uses 90-day volatility without recurring-shadow signals.
For one through seven or more observed listings the BUY spacing is respectively
9, 8, 7, 6, 5, 4 and 3 percent. Local TP is fixed at 6 or 8 percent. The
existing confirmed lift, executed-SELL re-entry cap and reserved venue seats
remain enabled. The comparison of four step-linked local TP formulas belongs
to a separate experimental build.

The F60 control in equity-depth-full-20261230 retains its original USDT
listing universe and legacy ranking. Its 3 percent BUY spacing and 60 percent
depth are fixed. It cannot measure the effect of adding quote paths.
The separate trader EQB and USDT studies use distinct gallery sources even
when their short configuration identifiers coincide. The legacy experimental
tapes support daily charts. Where an independent minute supplement exists,
only a matching source, period, order and configuration may use it. A complete
minute publication takes precedence. Unrelated daily cards keep their original
resolution. New standard studies use minute balances from the start.

### Listing changes and free balances, 30 December 2026

The owner requested an offline check of minimum entry size, a seven-venue
notice review, position transfer on confirmed renames, and separate visibility
of stopped inventory and transient SELL replacement. This change is for
research and the results viewer. No live accounts or order routing are involved.

The 2024-11-01 to 2026-11-01 UTC review covered 6,314 USDT files and the
existing 707 announcement windows. The shared revision adds 23 XT windows.
None adds a stop in the 5,212 tradable-input roster. Of the additional two
observation markets LIGHT stops within the window and GAME2 afterwards.
Some earlier announcement archives are incomplete. In particular, the
published BingX STG conversion date conflicts with later observed quotes.
Unknown stops are never invented from the absence of candles. The evidence,
timestamps and limitations are in the dated seven-venue notice audit.
Use scripts.review_delistings for independent evidence verification.

scripts.rename_calendar reads immutable shared revisions. The current P12
all-quote preparation in scripts.mr_density selects the verified
mr-eqb-listings-rename-v1 cache and the calendar bound to it. Historical
study recipes retain their original digests. 7,562 listing paths include
1,599 non-USDT paths for observation only. All 5,212 order inputs are USDT,
subject to the unleveraged eligibility policy. The package contains 597
trading restriction windows, 84 observation windows and 16 same-venue
one-to-one rename records. Two older restrictions coincide with a rename.
Those and the other rename restrictions halt the old listing without an
emergency sale. The old symbol's subsequent reuse is distinct from the
new symbol's resumption. True removals retain immediate LIMIT handling.

The engine and separate Python ledger keep cost, quantity, fee basis, holding
start and any pending exit on transfer. A new order uses the target's terms
at its first eligible quote after a confirmed resumption. The old balance
stays locked while the target is unavailable. Ambiguous chains and overlapping
conversions are unsupported. The conservation and recovery tests include an
already occupied same-named asset on another venue. Test candles using the
actual event times and rules yielded 16 halts, 11 transfers and five cases with
no available target. These figures test behavior on deliberately open positions.

The optimized build loaded the complete inputs for a bounded validation of
the two current configurations. It processed 10,355 records at the start
of 24-month OLHC, then checkpointed on request. Four annual and two-year
plan combinations were verified. 121 selected Python and integration tests
passed against the optimized build. The native test suite passed 17 of 17
checks. Previously published financial series retain their original calendars.
Old checkpoints belong to their originating binary.

The conditional minimum-order analysis reconciled the tapes of 192 historical
scenarios, including 6,412,199 first BUYs. Increasing the first order to
110 percent of minimum cost would permit 618 additional strict SELL crossings
among 16,806 tested low-notional holdings. Of these 567 would close fully.
This holds entry history fixed and omits changes to later order placement,
funding and selection. The additional principal is measured from filled first
orders only. The minimum-order rule remains unchanged. Evidence and calculation
scripts are in /opt/grid-runs/GRID-free-balance-audit-20261230. Separate chart
series and the limits of reconstructing older runs are described in BACKTEST_UI.md.

### P12 listing controls · 2026-12-30

The offline queue in `scripts.mr_listing_study` freezes 32 single strategies
and four replays of each. Both price orders start empty on 1 November
2024 or 2025 and stop at 1 November 2026 UTC, exclusive. Each replay
uses the same seven independent venue balances totalling 10,000 USDT,
the current shared calendars, the hourly top 220 with venue seats,
a 60% BUY depth and a fixed local TP of 8%. A different BUY price changes
the cost basis. The local TP percentage stays constant. Five-minute
confirmed lifts, the reentry SELL anchor and full fills on crossings
remain enabled. Shadows appear in diagnostics only.

U counts observed USDT paths and Q counts all eligible EQB paths over
30 days. Only USDT pairs can place orders. On this archive U reaches 7
and Q reaches 500. The hourly GRIDPUS1 file is bound to the source order,
feature plan and calendar by digest. The additional USDT table uses
U_old + Q_current − Q_old after checking that non-USDT inputs are identical.
The calendar revision changed 15,877 of 91,314,240 market-hour counts.
The common eligible sample needs a USDT path and valid protected features.
This removes 87 stale market-hours from one retired symbol. Among 59,149,509
remaining pair-hours, counts agreed for every shared identity.

At each review the engine counts each dated asset once before ranking,
ownership or wallet constraints. For the chosen count P (U or Q), L and G
are the numbers of assets strictly below and above P. For ceiling M the
raw step is M − round-half-up((M − 3)L/(L + G)), or M for an all-way tie.
In ascending order of distinct path counts, use the larger of the raw step
and the preceding step minus the change in P. All ties get one integer step.
Freeze the step when planning the cycle. The checkpoint saves the latest and
frozen basis separately. Counters distinguish hourly membership, successful
planning attempts and funded cycles. A symbol may start several cycles per
review. The three counters have different denominators.

The base score R uses the USDT market's 90-day volatility, 7-day trend
and 30-day drawdown. Each of M = 5, 9, 7 crosses two BUY sources with
R, R√U, RU, R√Q and RQ. C00 fixes BUY at 3% with R. C19 uses the raw
3–9% Q scale and RQ, paired with smoothed C18. Waves have 44, 44 and
40 results. Every wave verifies its ledger, minute balances and asset
tape, publishes to the local gallery, then produces a cumulative report.
The second report fixes the GP predictions for the 7% ceiling before
the third replay. All ten intermediate cases run regardless of that forecast.

The report separates realized PnL including losses, positive realized
profit (RP) and Equity. It uses minute-close drawdowns, time-weighted
inventory concentration, cost-weighted holding and actual venue coverage.
The robustness screen uses the weakest of four scenarios. Quarterly
hierarchical comparisons, 70 blocked PBO splits, DSR sensitivity and
expanding-window checks use the continuous two-year series. Overlapping
annual replays and opposite price paths are correlated. These are
assumption-based historical comparisons. The live owner is unchanged.

Run a new queue from the repository using the results-viewer interpreter.
The destination must be new. Restart an existing queue through its pinned
launcher after resolving the reported interruption.

```bash
python -B -m scripts.mr_listing_study "$QUEUE" "$GRID_BACKTEST"
"$QUEUE/launch"
```

The old selection-features-v1 tables have separate retirement receipts.
The archive command only handles the eight approved cache identities,
stages compression in RAM and compares the full decompressed SHA-256
before releasing the replaced file. From /opt/grid, inspect or restore
them with the following commands. Restore preserves the compressed copies.

```bash
python3 -m scripts.mr_feature_archive status
python3 -m scripts.mr_feature_archive verify
python3 -m scripts.mr_feature_archive restore --cache 22dd4caf
python3 -m scripts.mr_feature_archive restore
```

Launch evidence for the listing queue is in
/opt/grid-runs/equity-listing-20261230. The 2026-12-30 release digest is
0c6410ddf512cc418c07e0a2e550a9cd5ce42c578b25176de7a55e669cbec4e2.
The release passed 10 native and 453 Python and integration checks. Each
first-wave process matched its pinned plan digest and verified all 5,212
input series. Use progress.json and the individual wave status files for
completion and the number of financially verified cases. A publication
receipt and the corresponding analysis/wave-N.md are written after replay.

Twenty-four distinct historical feature files across 28 names were
compressed from 61.58 to 19.04 GiB. Their decoded hashes passed, including a
2,334,312,649-byte test restore in RAM. A full restore needs about 62 GiB
of additional disk space above the 32 GiB reserve.

### P12 V01–V36 · inverse SELL ladder, 2026-12-30

This offline experiment uses the W01 protected rating, all observed EQB
paths for listing counts and USDT trading only. Each of the 36 single
configurations runs both price orders with fresh 12- and 24-month starts.
The 220 slots include 1, 20 or 30 seats per venue where available. Wallets
stay separate. The portfolio starts with 10,000 USDT in total.

With `listing_study_v1.split_v1`, the three BUY schedules are 10–50 by 10,
5–50 by 5 and 3–50 by 1 percentage point. Depth remains 60%. Each schedule
starts at 50% for the least-listed group and uses the smoothed percentile
in units of its own band. Local SELL spacing is 12 minus the smoothed
3–9 listing step, regardless of the BUY schedule. The profile's legacy
8% base field is overridden for this experiment. Both steps freeze on
cycle planning. The five-minute lift, last filled SELL reentry anchor
and full fills on crossings are preserved.

The minimum control sizes each level independently. For av = 0, 0.1 or
0.2 the target quote for BUY level k is the first minimum quote times
(1 + av × BUY percent / 100) to the power k−1. Round up the final
quantity to market rules. No sales are financed by hypothetical BUYs.
After a BUY, reset the first SELL from the new weighted mean, then apply
the frozen SELL percentage to each successive rounded price. The new
allocation sells first. Transfer whole lots or merge the final levels
when needed to meet minima. If the ladder cannot meet exchange limits,
inventory and cost remain visible without fictitious proceeds. An
intermediate sale releases proportional basis, rounded down at 24
decimal places. The last sale receives the remainder. Every sale wakes
waiting markets on that venue. Only the final one releases the BUY grid.
Scope exits and delistings replace the ladder with one backed LIMIT.
These options do not change the live engine.

Use `python -m scripts.mr_listing_study --split NEW_QUEUE GRID_BACKTEST`
and the resulting `NEW_QUEUE/launch`. The queue checks for 58 GiB free
before each new batch, including the 32 GiB reserve. The three waves each
verify 48 replays, their minute streams and market tapes, then publish
to the existing gallery. Each wave's density-report.md contains the
four exact pre-rounding tests of monthly positive realized profit divided
by peak concurrent spent against 10%. Keep signed PnL and Equity separate.

The 30 December release for `/opt/grid-runs/equity-split9-20261230` has
SHA-256 `f2d2dfa49f00c9b5c71bf0bf202194bbb234cdec46df285ac82ef28077a1ada1`.
Its local checks passed all 17 CTest targets and 564 targeted Python tests.
All 36 variants also reached a checkpoint and resumed on a short slice of
the historical 5,212-source plan. The four first-wave processes validated
the same source count. Check the queue and wave status files for actual
completion, since the short checks do not establish any return.

### Absolute listing counts for BUY · 2026-12-31

This offline comparison changes only the BUY spacing of V29. For each
asset, Q is the count of eligible venue/quote/base paths observed over the
preceding 30 days. Orders remain USDT-only. The optional `path_power_v1`
field specifies M (`max_pct`) and a (`exponent`). Compute the integer BUY
percentage as `3 + round_half_up((M-3)/Q^a)`. At Q=1 the step equals M.
For large Q the C++ implementation stops once the exact result rounds
to 3%. The engine binds the step to the cycle and verifies the stored
listing count and step on restart. The independent, inverse 3–9% SELL
schedule still uses the original listing distribution. All ten profiles
use the same top 220, up to 20 reserved seats per venue, minimum lots,
60% depth, and seven separate venue wallets totalling 10,000 USDT.

`scripts.mr_path_design` uses the C/W/V archive for a Matérn Gaussian
process. Seven matched controls and three sequential variance selections
were fixed before replay. The old profiles use approximate step features
in the design only. The replay uses the actual engine. Use
`python -m scripts.mr_listing_study --path NEW_ROOT BINARY` for a fresh
offline plan, with the usual packet verification and gallery handoff.
`scripts.mr_path_validation` checks the signed and positive-close results
against the verified publication, evaluates the two price paths together,
and reports the walk-forward, overfitting and posterior diagnostics.
`scripts.mr_path_exposure` verifies the fills against the original packet
hashes, groups buys by level and attributes sales to entry-step cohorts.
Only infer Q=1 from the largest step where that mapping is unique.

The L01–L10 launch used binary SHA-256
`980537439da654461d13c635621a18819a4f75b34c5d74c74d68ee3b52c4daea`.
All 17 CTest targets and 140 targeted Python tests passed locally, including
rounding, checkpoint recovery, independent SELL, malformed plans, accounting
and gallery checks. The experiment does not alter live trading.

### Relative listing steps in the selected top (T01 and T02)

Run `python -m scripts.mr_listing_study --top NEW_ROOT BINARY` for two
matched offline policies. This wave keeps the L-series data, 90-day
protected score, 220 slots, up to 20 reserved places per venue, independent
SELL schedule (3–9%), minimum orders and separate wallets. Trading is in
USDT. Q counts the asset on either side of all eligible quote paths visible
over the trailing 30 days. It is a listing proxy, not a volume measurement.

Each hourly selection uses a common 3% eligibility and tie-break reference.
Only the deduplicated winners after venue seats and before funding determine
the BUY scale. Reprice each winning ladder before admitting its full cost.

* T01 uses `x = ln(Q / min Q) / ln(max Q / min Q)` within those winners.
* T02 uses `x = below / (below + above)` where the counts are of assets
  with strictly fewer and strictly more paths in the same selection.

The step is `round_half_up(50 - 47 x)` percent. All equal, including a
single winner, means 50%. With Q of 1, 2, 3 and 20, the third asset gets
33% in T01 and 19% in T02. The hourly snapshot supplies new grids and
five-minute confirmed lifts of empty grids. A rank change alone does not
cancel standing orders. Once filled, the grid keeps its step through
position close, including re-anchoring. A failed funding check leaves
the prior ladder in effect.

For profiles using `top_rank_v1`, each BUY audit appends
`[Q, min Q, max Q, below, above]`. Checkpoints preserve the next and
frozen bases separately. The Python audit checks exact integer boundaries
independently of the C++ logarithm. Use `mr_path_exposure` for Q at actual
entry and filled step. The initial funded-cycle histogram counts the
initial placement once and does not recount empty lifts.

The T01/T02 study uses binary SHA-256
`dd510956f0512245c62dc51e0ab6c5fc3fafec1c4e8cd90be378f1cf47e7b5e9`.
All 17 CTest targets and 182 targeted Python tests passed locally.
Tests include a changed top with constant Q, venue reservations, ties,
five-minute lifts, open grids, checkpoint continuation and malformed
evidence. Another 362 regression tests and one extra check distinguishing
entry Q from the frozen step passed. This study changes no live runtime or
exchange settings.

The eight results in `equity-toprank-20261231` were verified and
published. Offline inspection covered 85,920 BUY and 77,506 SELL fills.
The worst monthly positive-close RP / peak spent across the four cases
was 2.62% for T01 and 3.21% for T02. Neither passed the 10% target.
The pre-funding top can include a member with no placeable final ladder.
For example, at two saved reviews on 2026-05-22 and 2026-06-02 UTC,
the half-price BUY for BingX EDOM/USDT rounded below one price tick.
The listing distribution still included the winner. Only 219 grids
qualified at those reviews, before checking venue balances.

### Faster narrowing of BUY within the selected top (T03 through T06)

Run `python -m scripts.mr_listing_study --fast-rank NEW_ROOT BINARY`
for four matched research profiles. T02 is the saved reference. In the
notation above, let `y = 1 - x = above / (above + below)`. T02 uses
`n = 1`. T03 through T06 use `n = 2, 3, 4, 5` respectively. Round
`3 + 47 * y^n` to the nearest whole percent, with halves rounded up.
The engine uses integer arithmetic and the separate Python audit uses
exact fractions. A member tied for the smallest listing count always
gets 50%, including the case where every count is equal. With counts
1, 2, 3 and 20, the third asset gets 19%, 8%, 5%, 4% and 3% in T02–T06.

The only experimental variable is this BUY curve. Each profile keeps the
same independent SELL schedule, zero extra averaging, 60% depth, 90-day
selection, separate wallets and order lifecycle. Compare the same two
price paths and independent 12- and 24-month windows against T02. Use
`scripts.mr_path_exposure` to check actual BUY steps and attribute realized
flows by entry listing count, and `scripts.mr_path_validation` for matched
contrasts. The count distribution of the selected top can differ from the
distribution among actual fills.

The offline run `equity-fastrank-20261231` used binary SHA-256
`2f9f5f42b0c81366ee953e7e4e327f4426ad9eecee866701102fbb37eb33bc35`.
All 16 cases passed the minute, asset and publication checks. A separate
reader verified the steps and accounting for 750,157 BUY and 567,895 SELL
fills across the new cases and checked the four archived T02 scenarios.
Local checks passed for 17 CTest targets, 228 focused Python tests and
393 additional regression tests.

The worst monthly RP / peak spent was 4.72% for T03, 8.79% for T04,
7.11% for T05 and 6.96% for T06. All missed the 10% requirement over
both price orders and both horizons. T04 had 147 active venue-months
out of 150 available in both 24-month paths. The three gaps were on XT.
Compared with T02, T04 increased the worst minute-close drawdown from
8.11% to 13.48%. Its OHLC all-phase peak-to-trough drop of 3,883.69 USDT
includes a temporary mark at the 2024-12-04 10:38 UTC Bitfinex ENA/USDT
high of 885,580. The source price is unconfirmed. No mark or result was
edited. These estimates are conditional on the local replay assumptions.

### T04 control with reviewed price exceptions and four intermediate BUY curves

The owner selected suppression of both marks and executions on reviewed points.
A price exception skips one or more named OHLC observations at the affected
market, with no change to the unit, ticker identity, listing state, cost,
quantity or reservation. For each path the price carries forward from the
last trusted observation. A skipped phase cannot fill an order, produce a
new local mark or refresh its timestamp. Other markets continue to move.
All other phases of the same bar are processed normally. This research
policy leaves ordinary wicks and the existing aggregate TP rules intact.
A price discrepancy alone cannot establish an erroneous exchange trade.

Generate a candidate calendar using
`python -m scripts.price_anomalies PLAN.json NEW_REVIEW_DIR`.
Use the full 24-month plan. The screener verifies the source hashes,
uses unleveraged markets from the trading roster and compares each OHLC
observation with the median of five prior local closes and the median
of the latest strictly prior closes on at least two other venues
for that USDT market. Peer observations must be at most 15 minutes old
and have the same project identity. The two reference levels must be
within a factor of two. Keep only deviations of at least 100x from both
references in the same direction. These are conservative study
assumptions. The detector does not use the next candle or post-event
profitability. Poorly covered markets can still have undetected anomalies.

The first reviewed revision contains 25 points across 17 candles and 14
markets. Its SHA-256 in shared-research-inputs/calendars-v1 is
`656585d74669ca55439362b49d01c90a6d4dbb0aa41b32a53d640ab86ba78f17`.
The companion evidence file in the same store has SHA-256
`902a0435f36eea5bbc91e5b92a3aca197c262281cfbf9bf550c08f186ac98f28`.
Each event binds the file hash, row index, raw bytes, timestamp,
previous close bits, excluded phases and the digest of the supporting
observations. The study checks for collisions with unit, identity, rename
and delisting events. No affected Close supplied the last price for a
15-minute ranking bucket. The check on the next record only protects
against reusing an incompatible cache. If a rejected Close is the final
observation of its bucket, regenerate the ranking inputs before admission.
The calendar is pinned in the plan and input-set receipt. Original
datasets and all earlier study definitions remain unchanged.

Run `python -m scripts.mr_listing_study --floor4 NEW_ROOT BINARY`.
T07 matches T04 with the reviewed calendar. T08 through T11 use that
same calendar. With y defined above, round the following BUY percentages
to the nearest integer, halves up.

| Case | BUY |
| --- | --- |
| T07 | 3 + 47y³ |
| T08 | max(4, 3 + 47y³) |
| T09 | 4 + 46y³ |
| T10 | 4 + 46y⁴ |
| T11 | 4 + 23y³(1 + y) |

Minimum-Q assets including an entirely tied top use 50%. The separate
3–9% SELL, grid depth, top, venue reservations, funding and all other
rules stay unchanged. Analyze the new root alone with
`scripts.mr_path_validation`. Compare T07 against the original T04
separately to isolate the calendar change. The 12-month window overlaps
the 24-month window, and the two price orders are scenarios for the same
market history. Neither constitutes additional independent observations.

Local validation for `equity-floor4-20261231` used binary SHA-256
`99ab22169b986300e7833f5a3779e3cff73b3849374dcd1ba4a12136c81410f3`.
All 20 cases completed and passed publication, market and minute checks.
The review directory is `/opt/grid-runs/grid-path-validation-20261231/t04-floor4`.
The independent ledger check in the adjacent `floor4-checks` directory
reconciled 1,027,183 BUYs and 838,122 SELLs, including the whole-percent
step for each filled BUY. No execution used a rejected phase. The original
T04 and the new T07 matched through the first 48,158 minutes in each
two-year scenario, and through 96,568 minutes in each one-year scenario.
Both matched on every metric of each covered scope before the first
exception. Six T09 entries changed step while a nonzero economic balance
remained on one market. Each followed the sale of all whole units, with
less than one lot and less than 0.001 USDT principal left. This residual
stays in the accounts. The next first-level BUY uses a new grid.

In the two-year OHLC control the 2024-12-04 10:38 UTC maximum Equity
changed from 12,999.35 to 10,342.61 USDT. The all-phase maximum drop
over two years changed from 3,883.69 to 1,423.60 USDT. The minute-close
drawdown remained about 13.45%. All 17 corrections together and any
downstream trading changes contribute to the difference between studies.

T11 had the best minimum monthly positive-closure RP / peak spent
at 9.8022% across the four scenarios. None reached 10% on both
two-year paths. The two-year T11 results were 9.8022% and 9.9704%,
with 147 of 150 venue-months active. Its mean monthly Equity changes
were 1.0413% and 0.9534% of initial capital. These are diagnostic
replays, with no live activation or change to the source data.
Local checks passed for 17 CTest targets, 285 focused Python tests,
607 regression tests, Ruff, mypy and five browser configuration cards.

### T12 · linear order density within the selected top

Run `python -m scripts.mr_listing_study --density4 NEW_ROOT BINARY`.
This separate study adds one configuration. The existing T07 through T11
wave stays frozen. Use `python -m scripts.mr_path_validation --out REVIEW
FLOOR4_ROOT NEW_ROOT` after publication to compare all six configurations.

Count other winners with strictly fewer and strictly more observed EQB
paths after the venue seats are assigned and before funding. Let R be
the first count divided by the sum of both counts. Interpolate the
reciprocal of the BUY step between the same 4% and 50% endpoints as T11.
The step in percent is `1 / (R / 4 + (1 - R) / 50)`. Round once to the
nearest integer, halves up. A fully tied top uses 50%. The simulator
uses integer arithmetic and the replay audit uses exact fractions.
The independent 3–9% SELL, minimum B1 orders, 60% depth, venue funding,
shared calendars and phase exclusions follow the T11 plan.

The T12 evidence directory is
`/opt/grid-runs/grid-path-validation-20261231/t12-density`.
It contains the pre-run GP forecast and checksums, paired verification,
and the analysis of monthly Equity changes. All 24,310 possible count
pairs for a top of up to 220 assets matched the independent formula
and preserved monotonicity. The old SHM lot on KuCoin remains an
assumption in both studies. The overlapping windows and two price
orders share history. They do not provide four independent samples.

The offline `equity-density4-20261231` replay used binary SHA-256
`2072dd4eb27187d323aa94a8baf9f4bd326ef6772eceb79e9d15c08ac078f40a`.
All four cases completed with automatic publication. The final receipt,
minute balances, asset indexes, financial aggregates and 190,216 BUY
and 162,119 SELL fills were checked. The BUY formula was verified for
every execution from the recorded cohort. The independent order-price
check covered 41,024 fast single-entry local SELLs with stable ticks.
The ledger omits the original preselection distribution for SELL, so it
cannot independently establish each historical SELL target.

In OHLC and OLHC respectively, the 12-month monthly RP / peak spent
ratios were 15.7204% and 16.4992%. The 24-month ratios were 7.7834%
and 7.7493%, with monthly Equity changes of 0.7128% and 0.7854% of
starting capital and minute-close drawdowns of 9.85% and 9.33%.
T12 lowered drawdowns in all four comparisons with T11 and missed the
two-year target in both orders. Only steps 4, 5, 6, 7 and 50 reached
BUY execution. Local validation included 17 CTest targets, 288 focused
Python tests, Ruff, mypy and a browser check of the T12 OHLC detail card.
