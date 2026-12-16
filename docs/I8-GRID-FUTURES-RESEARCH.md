# Isolated futures research and public source evidence

The owner's subsequent futures/leverage research request authorizes this separate
offline study and bounded public market-data acquisition. It does not change the
spot production PRD, Python executor, accounting ledger, deployment or account
access boundaries. No credentials or authenticated endpoints are used here.

`scripts/futures_gate_okx.py` imports fixed BTC/ETH spot and linear USDT perpetual
samples from official public sources. C++ owns simulated execution and financial
results. Original datasets and previous run artifacts remain immutable.

## Input contract

`grid-futures-dataset-v1` identifies venue, native symbol, base, settlement,
half-open UTC bounds, source paths/hashes, instrument listing date when observed,
and a dated rules snapshot. Settlement identity is not inferred from a ticker:
Bitfinex derivatives, for example, use USDt0 rather than ordinary spot USDT.

Trade and mark sources use the existing 24-byte little-endian `<qffff>` format:
UTC minute-open milliseconds followed by float32 open/high/low/close. Original
JSON/gzip bytes remain available; normalization records float32 error rather than
claiming tick-exact historical prices. Funding uses `<qq>` timestamp and signed
rate numerator, with an explicit per-file `rate_scale`, a power of ten up to
10^18. This preserves observed OKX rates that exceed twelve decimal places.

Rules preserve decimal strings for price tick, contract lot/minimum, multiplier,
fees and tier parameters. `rules.tier_unit` is `quote` for Gate USDT position-value
caps and `contracts` for OKX native contract counts. Each tier records `cap`,
initial/maintenance rates, maintenance deduction and maximum leverage. Converting
OKX contract caps into quote caps at one arbitrary price would be incorrect.

Current rules are `rule_basis=snapshot`, with their real observation timestamp.
Applying them to earlier bars is explicitly counterfactual. Gate public contract
taker fees were observed; OKX taker fees and both liquidation fee values are
explicit 0.0005 research assumptions. A missing extra minimum notional is recorded
as an assumed zero constraint, not established venue evidence. Gate minimum size
is used as a conservative quantity increment; no unsupported finer step is inferred.

Liquidation execution from sampled marks is an offline model, not a reconstruction
of the venue liquidation engine, ADL, insurance, queue or actual liquidation fills.

## Actual short samples

Authoritative corrected import:
`/opt/grid-runs/futures-public-gate-okx-20261216-sample02/normalized/`.
Each `{gate,okx}-{BTC,ETH}/dataset.json` has 480 complete minute records for each
of trade, mark, spot reference and index reference, covering
**2026-12-15 08:00–16:00 UTC**. No gap interpolation was performed.

| Native contract | Minimum contracts | Base per contract | Price tick | Risk caps |
| --- | ---: | ---: | ---: | --- |
| Gate BTC_USDT | 1 | 0.0001 BTC | 0.1 USDT | USDT position value |
| Gate ETH_USDT | 0.1 | 0.01 ETH | 0.01 USDT | USDT position value |
| OKX BTC-USDT-SWAP | 0.01 | 0.01 BTC | 0.1 USDT | Contracts |
| OKX ETH-USDT-SWAP | 0.01 | 0.1 ETH | 0.01 USDT | Contracts |

Acquisition used 68 GETs and 797,078 response bytes across two preserved attempts:
66 GETs for the initial set, then two corrective Gate instrument requests while
reusing all other receipts. Gate's decimal header is material:
`X-Gate-Size-Decimal: 1` returns ETH minimum `"0.1"`; the omitted header returned
integer zero. The first generation is retained as rejected evidence and must not
be used for Gate replay. The importer now rejects nonpositive minima. The
[official Gate futures API](https://www.gate.com/docs/developers/apiv4/en/futures/)
documents this compatibility behavior.

The initial OKX normalization also refused to round funding to 10^-12. An offline
rebuild preserved exact rates at scale 10^16. Each short sample has an actual
settlement at its starting timestamp; a freshly funded strategy need not have a
position then. This sample alone does not demonstrate funding paid during holding.

The importer permits only fixed public GET paths, refuses redirects, ignores
ambient proxies, and has no account/order interface. Bounds are 80 GETs, 4 MiB
per response, 32 MiB downloaded total and a 240-second acquisition deadline.
Responses and SHA-256 receipts are cached immutably; offline rebuilding verifies
their identities. Failed/partial outputs are retained.

```sh
.venv/bin/python -m scripts.futures_gate_okx /opt/grid-runs/NEW-SAMPLE
.venv/bin/python -m scripts.futures_gate_okx /opt/grid-runs/NEW-SAMPLE --offline
```

An offline rebuild writes a separate `normalized-offline` directory. A later
fresh import may use `--reuse-from OLD-SAMPLE`; only missing request identities
are fetched. The header participates in the cache identity.

## Attempted primary year and the retained complete prefix

The declared primary period was **2025-11-01 through 2026-11-01**, requiring
525,600 matching trade/mark minutes. Six HEAD requests first confirmed two
representative monthly archives. November 2025 sizes were 740,110 bytes for
trade candles, 17,571,961 for native mark observations and 502 for actual funding
applications. Full-year compressed size appeared practical; coverage still
required validation. HEAD evidence is preserved in the corrected sample root.

The approved sequential archive importer is bounded to 36 GETs, 320 MiB
compressed, 64 MiB per compressed file, 1 GiB decoded/10 million rows per month,
and 20 minutes overall. It ran with `nice -n 15 ionice -c 3`. Official monthly
archives use the documented `download.gatedata.org/futures_usdt/...` layout;
`funding_applies` contains actual settlement events, while `funding_updates`
contains indicative values and is not substituted. See the
[official archive description](https://www.gate.com/help/annlist/others/21688/Gate.io-Makes-all-Historical-Data-Downloads-Available-Transactions-Depth-Contract-Snapshots-for-Quantitative-Backtesting).

Each mark minute is the first/maximum/minimum/last **native mark-price observation
inside that minute**. Index and last-trade columns are not substituted. Every
minute must contain an observation; there is no previous-minute carry. Duplicate
or reversed observation timestamps are rejected. Trade timestamps and monthly
endpoints are checked independently. Raw gzip checksums and monthly validation
receipts are retained.

The year **did not pass**. After 15 archive downloads totaling 81,568,986 bytes,
the importer stopped at March 2026. The March mark archive has 44,635 of 44,640
minutes. Missing UTC intervals on 2026-03-18 are `[04:12,04:13)`, `[04:18,04:19)`,
and `[04:21,04:24)`. Its longest observation gap is 261.316062 seconds. One
targeted official mark-candle GET covering 04:10–04:25 returned HTTP 400: the
endpoint only admitted the most recent 10,000 points. No replacement prices were
invented, and later months were not downloaded. Evidence:

- `/opt/grid-runs/gate-futures-year-20261216-01/summary.json`
- `/opt/grid-runs/gate-futures-year-20261216-01/march-mark-gap-audit.json`
- `/opt/grid-runs/gate-futures-year-20261216-01/gap-api-check/raw/`

A separate complete **120-day** dataset was published at
`/opt/grid-runs/gate-futures-complete-prefix-20261216-01/dataset.json`, covering
2025-11-01 through 2026-03-01. It contains **172,800** matching minutes and **360**
actual funding events. Its mark bars derive from **4,489,023** observations.
The four monthly validations took 19.22 seconds in the observed run; this is not
a replay throughput or cold-device benchmark. Publication rechecked binary
hashes and exact cross-month timestamps. Its retained provenance explicitly says
the year objective was not met; the rules remain a present-day snapshot scenario.

```sh
nice -n 15 ionice -c 3 .venv/bin/python -m scripts.futures_gate_okx \
  /opt/grid-runs/NEW-YEAR \
  --gate-year-snapshot /path/to/corrected/gate-BTC/dataset.json

.venv/bin/python -m scripts.futures_gate_okx /opt/grid-runs/NEW-PREFIX \
  --gate-validated-prefix /opt/grid-runs/INCOMPLETE-YEAR \
  --gate-year-snapshot /path/to/corrected/gate-BTC/dataset.json
```

No historical tier chronology was established. Even a gap-free candle year
would therefore remain assumption-based rather than certified historical venue
performance. The existing spot archive is not a replacement for futures marks,
contract specifications or funding.

## Other venues and validation

The separate seven-venue public catalogue/probe inventory is retained at
`/opt/grid-runs/futures-public-inventory-20261215T195405Z/inventory.json`.
Its corrected Gate/KuCoin supplement is
`/opt/grid-runs/futures-public-supplement-20261215T195523Z/inventory.json`.
The [consolidated inventory](/opt/grid-runs/futures-seven-venue-coverage-20261215T195704Z/coverage.json)
records 644 asset and venue checks with the original request hashes. It keeps
Bitfinex USDt0 eligibility separate from the ordinary USDT candidates.
Successful catalogue/current-market probes are not historical dataset admission.
OKX also publishes a [historical data catalogue](https://www.okx.com/historical-data)
with candle and funding archives. Its availability does not resolve missing
historical rules or prove complete historical marks.

Local checks for this importer: `ruff check`, `mypy --follow-imports=skip`, and
10 offline tests in `tests/research/test_futures_gate_okx.py`. Tests cover exact
funding precision, incomplete coverage, private-path refusal, tampered receipts,
OHLC layout and float32 error, native mark-field selection, missing mark minutes
and conflicting timestamps. No test accesses exchanges.

## Futures replay

`grid_backtest futures-replay DATASET.json` validates the synchronized minute
streams and runs 128 scenarios. The dimensions are long/short, basic/full,
1x/2x/3x/5x, fixed notional/fixed collateral, OHLC/OLHC and exchange-risk-first
or trade-first ordering at a minute boundary. The two OHLC paths pair the mark
and trade high and low observations. They sample possible orderings and do not
bound every joint intraminute path.

Each run starts with 100 quote units dedicated to one isolated instrument. The
basic profile starts with an anchor limit. The full profile starts one grid
level away and includes the delayed first entry, first-position TP and
late-third-fill rules. TP is a single reduce-only order. The first version
checks exchange maintenance margin and models liquidation without a separate
protective threshold. Exact bankruptcy deficits are reported separately.

Fixed notional applies the 100-quote notional cap and 1x entry admission at
placement and fill. Fixed collateral admits extra minimum-sized levels when
the configured leverage leaves margin available. Settled funding uses its
recorded signed rate with the corresponding minute's opening mark as a price
proxy. Funding within a minute is evaluated at that minute's opening event.

```sh
grid_backtest futures-replay /path/to/dataset.json

.venv/bin/python -m scripts.futures_study --binary /path/to/grid_backtest \
  --output /opt/grid-runs/NEW-FUTURES-STUDY /path/to/first/dataset.json \
  /path/to/second/dataset.json
```

The portfolio study command takes the existing heavy research lock. It saves
checksummed contract results and a CSV across all scenarios. `--resume` checks
the executable, manifests, tapes and result hashes before reusing a verified
contract. An interrupted contract starts from its beginning in a new attempt
directory. The four short Gate/OKX imports produced 512 actual scenario reports
in [the short pilot](/opt/grid-runs/futures-pilot-20261216-kx89q8hb/publication.json).

The complete four-month Gate BTC prefix subsequently produced 128 verified
scenarios on one thread in 101.08 seconds, with 416 simulated entry fills across
the matrix. Peak RSS was 11,008 KiB. There were 360 funding events in the source
and 96 scenarios posted funding with an open position. The maximum actual
position notional was 43.34 USDT. At a 100 USDT budget changing leverage affected
margin use but did not increase notional or change net PnL within each grid
profile in this sample. No modeled liquidations occurred. [Publication](/opt/grid-runs/futures-gate-btc4m-20261216-i5v983t9/publication.json)
and [scenario results](/opt/grid-runs/futures-gate-btc4m-20261216-i5v983t9/comparison.csv).

Seven CTest groups and 40 offline pytest cases passed. The C++ ledger suite
ran 94 checks, including synthetic liquidation, position recovery and exact
same-fill 1x equity parity. The required annual window and historical replay of
the broad seven-venue roster remain incomplete.

## Futures Grid selection and holding study

The standalone `grid_futures_research` target links the futures execution and
data readers, with no spot runtime. It reads the sealed binary tapes once per
batch and evaluates the four execution paths together. Discovery plans vary
integer step, TP, adverse ladder depth, entries per position, and TP age. Time
starts at the first fill. A scheduled TP reduction uses a single reduce-only
limit and requires positive episode PnL after both fees and funding. The reports
record monthly opening and ending NAV, entries, completed cycles, liquidations
and minutes exposed. Closed episode durations and unfinished episode ages are
recorded separately. A replay without a discovery plan still emits the original
report. The short Gate BTC legacy result reproduced byte for byte.

```sh
cmake -S cpp/futures_research -B /tmp/grid-futures-build -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/grid-futures-build
nice -n 19 ionice -c 3 env OPENBLAS_NUM_THREADS=1 /path/to/numpy-python \
  -m scripts.futures_discovery --binary /tmp/grid-futures-build/grid_futures_research \
  --output /opt/grid-runs/NEW-FUTURES-DISCOVERY
```

The runner writes exclusive plans, results and SHA-256 receipts. Each sequential
batch shares the existing buffered binary input and OS page cache. The study
used a low-priority single worker, with the existing inputs on disk. The
calibrations estimated 594 and 612 seconds for 24 settings per study, with a
fourfold slowdown allowance and no execution deadline.
[Storage check](/opt/grid-runs/futures-discovery-cycle-rate-20261216-7V9fglVJ/storage-check/summary.json)
replayed the same policy three times per storage location with matching output
digests. Median elapsed times were 2.470 s from the warm original files and
2.463 s from `/dev/shm`, plus 0.020 s to copy and validate 8.3 MB. These are
warm, end-to-end measurements. The runner uses the original tapes.

The [archived-run audit](/opt/grid-runs/futures-discovery-audit-8_jtcncc/REPORT.md)
covers 640 unique trajectories from five sealed results. Their four execution
paths per setting are dependent scenarios. An equal-window comparison covers
BTC and ETH for eight hours on Gate and OKX, with two entries and two closes
per venue for the basic long control. The only four complete UTC months are
Gate BTC from November 2025 through February 2026. Five other venues have no
replay-ready futures history in the saved runs.

The [first discovery study](/opt/grid-runs/futures-discovery-20261216-TefyHnKs/study/study.json)
evaluated 24 integer policies in each direction across four paths, for 192
four-month trajectories, plus 16 frozen legacy controls. The hierarchical
Gaussian model pools by month, venue and instrument where observations exist.
A Matérn Gaussian process proposes a sequential batch from the November and
December observations using posterior improvement against the measured Pareto
front. Observed objectives are NAV return, fraction of covered time exposed, and
coverage-normalized activity. The first acquisition used ordinary fills. The
owner subsequently chose a completed-cycle criterion for the final ranking.
A [second discovery study](/opt/grid-runs/futures-discovery-cycle-rate-20261216-7V9fglVJ/study/summary.json)
used completed cycles for acquisition. Its 24 settings, legacy controls and
matched venue checks took 147 seconds of replay. The two designs share 21
settings and cover 54 distinct policy/direction combinations. The
[combined ranking](/opt/grid-runs/futures-discovery-cycle-rate-20261216-7V9fglVJ/combined-four-month-ranking.csv)
includes 60 rows after paired sensitivity checks and legacy controls.

The [completed-cycle adjudication](/opt/grid-runs/futures-discovery-20261216-TefyHnKs/strict-monthly-activity/summary.json)
requires at least one closed cycle per venue in every UTC month with complete
covered data. Rank by qualifying venues and venue-months with a close before
holding and monthly NAV return, with liquidations screened out. For a given
contract-month, count the minimum closes and use the highest exposure time and
lowest NAV return across the four modeled paths. On the Gate BTC record, the
only qualifying profile was basic long at 1x, step 6%, depth 20%,
four entries, TP 2%, then 1% after seven days. It had 15 entries, nine closes
(3, 1, 1, 4), 26.31% exposure time, mean monthly NAV return of 0.446%, and
zero modeled liquidations. Mean closed duration was 3.51 days, maximum 14.27
days. Its retrospective matched eight-hour replay recorded two entries and two
closes on each venue, in each path.

The [paired sensitivity checks](/opt/grid-runs/futures-discovery-20261216-TefyHnKs/strict-monthly-activity/ablation-ranking.csv)
replayed the four-month winner with one change at a time. Ageing at day 14 and
constant TP both had zero closes and carried the open episode to the horizon.
The two-entry variant closed four cycles in two months and spent 87% of covered
time in position. These variants were chosen after seeing the four months.

The [volatility measurements](/opt/grid-runs/futures-discovery-20261216-TefyHnKs/strict-monthly-activity/volatility.csv)
use RMS minute log returns scaled to a day. Gate BTC mark volatility ranged
from 2.11% to 3.59% across the four complete months. On the common eight hours,
the short-window daily-scaled estimates were 4.59%/4.61% for BTC and 4.32%/4.34%
for ETH on Gate/OKX. Those short estimates compare a shared window.

Chronological selection used November–December to select the January profile
and November–January to select the February profile, preserving each profile's
warm state. Both selected profiles had zero closes in their next month. Their
lower modeled monthly returns were −0.178% and −2.172%. Each fold represents
a separate warm-state trajectory. PBO and DSR use aligned time periods
with all candidate outcomes recorded on the same execution path.
The implemented diagnostic reserves them until at least 24 aligned full
months. The study has four. A 12-month initial training example followed by
24 months of held-out observations would require 36 months of usable data.
Current contract rules, modeled intraminute fills and incomplete venue
coverage limit these findings to offline research.

The standalone Release build passed strict compiler warnings. The futures
import, legacy replay, discovery engine, model and ranking suites passed all
49 offline tests, including nine new discovery checks. The local test adapter
routes the legacy CLI arguments to the same replay function in the standalone
binary.

## Seven-venue futures panel and continuous walk-forward

The next study starts only after the panel admits one BTC or ETH linear perpetual
per venue over 12 common consecutive UTC months. A 36-month panel takes
precedence and uses 12 months of initial training and 24 held-out months.
The shorter panel uses six plus six. Choose the latest admissible window and
prefer BTC when two admitted contracts span the same window. Monthly marks,
OHLC, actual funding, contract rules and source hashes are checked before model
selection. The source inventory keeps currency, catalogue matches, partial
price observations and full replay eligibility as separate facts.

The panel input has schema `grid-futures-portfolio-panel-v1`, a `datasets` list
of `{path, sha256}` references to independently admitted
`grid-futures-dataset-v1` manifests, and an `fx` reference with the same shape.
The referenced FX JSON uses schema `grid-futures-usdt0-fx-v1`, base `USDt0`,
quote `USDT`, a public HTTPS `source`, and exact-UTC-boundary
`quotes` of `{timestamp_ms, rate}` with positive decimal strings. These quotes
convert Bitfinex collateral without assuming parity. A missing quote prevents
portfolio admission. Each independent venue sleeve has exactly 100 USDT of
initial NAV. Convert beginning and ending sleeve NAV on their respective
boundaries and sum across all seven before taking the return. Idle collateral
remains in that venue's sleeve. The strict Gate archive and its published
controls keep their original admission.

```sh
cmake -S cpp/futures_research -B /tmp/grid-futures-build -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/grid-futures-build
nice -n 19 ionice -c 3 env OPENBLAS_NUM_THREADS=1 /path/to/numpy-python \
  -m scripts.futures_portfolio_study --binary /tmp/grid-futures-build/grid_futures_research \
  --panel /path/to/sealed-seven-venue-panel.json --output /opt/grid-runs/NEW-FUTURES-PANEL
```

The standalone engine accepts optional `stop_additions_age_days`,
`initial_collateral` and a dated `schedule`. At the age boundary it cancels a
pending entry before the next fill check and leaves the existing profitable
reduce-only TP policy in place. A new monthly policy starts once its sleeve
is flat. The pending policy takes effect before a new entry, and a cash
selection waits for the old cycle to close before entering no new positions.
The engine carries fees, funding, NAV, open positions and order identities.
Archived legacy and unscheduled discovery examples reproduced byte for byte.

The initial training matrix includes the four TP schedules with and without
the day-7 additions stop, the two-entry controls and the narrower-step controls.
Up to two batches from the existing hierarchical Matérn model use initial
training only, with 24 candidate policies as the upper limit. The calculation
uses a three-policy calibration and an estimate with a fourfold reserve. It
aims for five hours with a 12-hour planning ceiling and no timer interruption.
After candidates are fixed, the selector ranks static trial prefixes strictly
before each monthly decision. It checks the four coherent execution paths,
screens liquidations, ranks covered venue closing activity before the held
fraction and NAV, and uses cash when training yields no qualified policy.
The out-of-sample engine then applies those dated decisions to a single
forward trajectory per direction and path. Export monthly activity and
closed/open holding statistics by venue. PBO and DSR remain unavailable
until the aligned candidate history satisfies the existing diagnostic screen.

The initial [public coverage check](/opt/grid-runs/futures-seven-panel-20261216-kiDuLJJP/coverage.json)
did not admit 12 common months. Gate ETH had complete December 2025 archives
and reproducible price gaps in June. OKX and KuCoin have public native mark and
actual funding sources. The HTX public historical mark query uses
`/ws_index`; the REST current response does not establish dated mark history.
BingX returned no trade or mark for the first sampled date, Bitfinex still
lacks independently verified USDt0/USDT boundary quotes and a proven
settlement tape, and the checked XT funding pagination ends at February 2026
with only current mark documented. The historical portfolio selection remains
pending until the source gate passes. A [seven-sleeve native synthetic smoke](/opt/grid-runs/futures-seven-panel-20261216-kiDuLJJP/synthetic-native-smoke-v2/summary.json)
checked equal funding and NAV continuity with dated policy changes. The
offline futures suite passed 61 cases and the native discovery subset passed
8 cases under AddressSanitizer and UndefinedBehaviorSanitizer.

The independent [Gate BTC August–September sensitivity](/opt/grid-runs/futures-gate-btc-augsep-5s-20261216-iiktwwAA/summary.json)
validated 87,840 complete price minutes and 183 actual funding settlements in
scheduled slots within five seconds. Maximum observed offset was three
seconds. Both fixed 1x profiles closed once in August and zero times in
September. TP 1% from entry returned 0.0268% per month on average with 1.78%
time in position. TP 2% then 1% from day 7 returned 0.0576% with 5.24% time
in position. All four paths agreed. Neither profile liquidated or held
inventory at the end, and the TP reduction was never reached. This sensitivity
does not contribute months to the strict seven-venue panel.
