# GRID results viewer

The old HTTP backtest interface has been removed. Its replacement is a compact,
Streamlit table for the completed selected configuration sweep. Nginx
is stopped, disabled and masked; Streamlit serves the same path directly on
`127.0.0.1:80`. Public HTTP access is not used.

## Connect

Run on the client computer:

```sh
ssh -p 15407 -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8888:127.0.0.1:80 root@103.1.225.114
```

Keep that terminal open and visit
**http://127.0.0.1:8888/module1/backtesting/**.
The SSH service and its port are unchanged.

## Find a configuration

Use the search box above the filters to enter a full configuration ID or
part of it, such as `F01`. The table updates while you type. The address
`/module1/backtesting/?gallery_search=F01` opens the same search with the
default period. Choose «Все периоды» to include every published period.
If filters hide all matching rows, «Показать все совпадения» clears the
filters and keeps the search text.

## Realized profit and configuration charts

Set `GRID_RESULTS_ACCOUNTING` to the verified accounting publication and pin its
SHA-256 with `GRID_RESULTS_ACCOUNTING_SHA256`. Its manifest binds the shortlist and
history files below. The main table starts with all published configurations from
the matrix and the fixed ten. The selector also opens either group separately.
Percentages are the default. A double-click keeps the selected scope, period and
price order when opening the configuration. The second column shows mean realized
PnL per calendar month, normalized by peak spent in the percentage view.
The default table also shows positive closed profit (RP), signed
realized PnL, the three 30-day RP rates, marked net PnL (change in
equity) and maximum drawdown. Six spot balances show the end of the selected
period. For unreserved coins (`base_cost_free`), the table shows the highest
market value reached over the period, using the recorded hourly highs. A matrix
row has a peak once its detailed replay is available. The shortlist also shows
rank, role and the share of months meeting each profitability target in both
price orders. In the LIMIT model release and re-reservation during SELL
replacement can happen at the same simulated timestamp. The first hour attaining
the maximum identifies the interval; it does not measure time spent unreserved.
The column guide below the table
explains every selectable field, its denominator and any equivalent fields.
Filters and sorting apply to all rows in the selected group before server-side pagination.

`GRID_RESULTS_HOME` and `GRID_RESULTS_HOME_SHA256` pin a verified publication
with one configuration and both price orders. With this configured, the home
page opens that configuration using the same detail charts. The headline realized PnL
divides the annual net closed result by 12 and by the annual peak spent.
Existing links to the published accounting configuration cards remain usable.

RP sums positive results of individual closures after both trading fees,
including positions sold by an exchange or portfolio TP. Realized PnL deducts
the losses on the other closures. The 30-day RP amount uses the actual calendar
duration for the selected scope. The default return columns divide 30-day RP by
peak, minute-close median and minute-close mean spent respectively. The signed
monthly realized PnL rates are selectable separately. Historical reports without a saved split can be supplemented
from verified engine frames with `python -m scripts.results_accounting_profit PUBLICATION`.
When a frame was discarded, `python -m scripts.replay_accounting_profit --help`
lists the options for reproducing the selected scenario and shards from their
pinned plans and executables. Each supplement is bound to its publication,
scenario, trades and financial totals. A missing supplement leaves RP blank.
A zero denominator gives a blank percentage. RP, the marked PnL and monetary
balances can be displayed in USDT or relative to the same period peak. The accounts
use a retrospective per-venue starting balance computed for concurrent next-BUY
reserves. This accounting layer cannot constrain or fund trades in the replay.

Cards open with monthly net PnL as bars around zero. In percentage mode a dashed
line marks +10% of each month's peak spent. Partial months have lighter bars.
The monthly table and charts for equity, closing spent and cumulative Sharpe/Sortino
are grouped below the PnL chart.
The shortlist retains the signed side-by-side summaries and both monthly price
paths. Opening the matrix defaults to its original O→H→L→C path; explicit scenario
links keep their selection. The matrix percentage chart also shows cumulative PnL
relative to the peak spent reached by each month-end. Cards with stored hourly
data open at one-hour resolution. Choose a UTC month, a day within that month,
or the full window for histories of up to twelve months. Daily and monthly
views cover the selected period. The detailed time series show
equity, realized PnL, spent, quote_total, quote_free, quote_used, base_cost_total,
base_cost_free and base_cost_used together as nine individual charts. One read
supplies all nine series plus the net PnL change chart. Selecting a new scope,
price order or card restores the finest available interval. A day selection
reuses the loaded hours. Horizontal orange and violet ticks show the stored interval highs
and lows, including excursions that disappear by the close. The free-coin chart
shows only the maximum for the selected hour, day or month. The base_cost series
show the market value of the coins. The archive does not timestamp the high
or low within an hour. Shortlist
charts are prebuilt. The matrix card offers a confirmed single-configuration replay,
shows its progress, then opens its verified cached series. The original top-ten
and archive readers below continue to support older publications.

The hourly or daily PnL chart uses the change in cumulative Equity since the
preceding close. The reader includes the preceding interval at a window edge
and uses zero only at the original empty start. A missing preceding close leaves
a gap. Each interval high and low uses the same reference as its close.
Percentages use the scope's peak spent over the entire study, as on the Equity
chart. Monthly PnL keeps its own monthly peak spent denominator. Cards with
dated NAV snapshots show changes between consecutive observations on their
original fixed capital base. The original matrix card can use the S08 hourly
supplement only for the same parent publication, scope, order and trade hash.
All these views read the existing immutable series without a new replay or
additional chart files.

The offline calculation is `python -m scripts.run_accounting_study RUN_DIR`
after preparing the pinned binaries in `RUN_DIR/builds` with
`scripts/build_accounting_profiles.py`. Its `progress.json` counts verified
configuration replays across both periods and both price paths. `active.json`
points to the current batch and its native progress file. After an interruption,
the same command with `--resume` verifies previously committed shards and restores
a compatible native checkpoint when present. Published chart and table frames use
MessagePack, zlib and SHA-256. Final activation runs
`python -m scripts.publish_accounting_study RUN_DIR/publication.json --activate`.
It checks the persisted results, waits for the detail worker to become idle and
switches the two local services together. Both services read the optional
`/opt/grid-runs/results-viewer-ssh/accounting.env`. If the new worker or HTTP
health check fails, the launcher restores the previous selection.

For the LIMIT-order replay pass `--limit-orders` to the study runner, including
on resume. Add `--activate-after-audit` to run verification and switch the
viewer and detail worker when the complete study is ready. Each accepted SELL
reserves its remaining quantity. A new BUY can
therefore leave free base until the preceding SELL is cancelled and its
replacement is accepted. Each hourly balance range includes these simulated
order events; the closing balance is the last observation of the interval.
Aggregate exits hold a fixed tick-valid SELL until a later price strictly
crosses it. The manifest identifies the execution model and comparison parent.
The ten retained strategies are ranked again using the new annual results.
The release audit writes `comparison.bin` with PnL, sales and ending inventory
comparisons and a real replacement hour. It also checks the number of rows
and source hashes before enabling the new publication.

## Standalone top-ten viewer

Without an accounting publication the SSH viewer opens ten distinct portfolio results from the matched TP-only studies for
November 2025 through October 2026, starting with empty positions. The shortlist ranks both
intraminute orders together by profitable months, months strictly above 10% of monthly peak
spent, then the smaller net PnL over the year. Repeated trading trajectories appear once.
The leader is green and the control is blue. When they coincide, the green row has a blue role
cell marked “Лидер · Контроль”. A double-click opens the verified monthly results for that
configuration. Filtering the table or selecting an exchange changes the visible metrics while
preserving the original portfolio ranks. The viewer expresses performance only as
percentages or ratios. Period PnL uses that period’s simultaneous peak spent. The shares
of profitable months and months above 10% use the common complete months of the selected
scope in both paths. The monthly median uses only defined returns in complete months.
The main page has two periods. **Ноябрь 2025 — октябрь 2026** defaults to the
original empty-start annual replay. **Вся история** uses the separate full-history
replay of the same ten configurations and both intraminute orders. Each replay
starts with empty positions at its own start. A double-click carries the period
and exchange into the configuration URL. The card shows the period totals and
the available monthly rows and charts. Returning to the main page restores the
selection. Portfolio ranks refer to the original annual comparison in both views.
Each card describes the entry, grid, averaging limits, take-profit and restart
rules of its configuration. Its Equity chart starts at zero and accumulates net
monthly PnL after fees, including changes in the value of open positions. Each
line uses one denominator throughout: that price path's peak simultaneous spent
for the displayed period and scope. The final point matches the summary return.
The two paths represent the two simulated intraminute price orders. For partial
months, the point represents the last available observation.
The service verifies the full-history binary using `GRID_RESULTS_HISTORY_SHA256`
and checks its binding to the ranked publication.

The service loads the compact publication named by `GRID_RESULTS_SHORTLIST` and verifies
`GRID_RESULTS_SHORTLIST_SHA256` before displaying it. Rebuild the offline file with
`python -m scripts.build_results_shortlist REVIEW_DIRECTORY OUTPUT_FILE`.
The historical matrix reader remains available for standalone archive inspection.

## Historical matrix table

- **Результат** selects the whole portfolio or one of five exchanges.
- **Период** selects overall history or one of 53 calendar months. Monthly PnL
  uses that month's peak spent. Monthly Sharpe/Sortino are cumulative from
  history start through that month. Monthly views do not substitute whole-run
  drawdown or holding duration for unavailable monthly measurements.
- **Поля для фильтрации** accepts every available column, including columns
  hidden from the table. Multiple conditions are combined with AND. Numbers
  support exact equality, inequality, inclusive bounds, ranges and missing
  values. Text supports literal case-insensitive contains, equality and missing
  values. A missing exchange/global TP means disabled. Missing risk values
  retain their saved reason in the corresponding status column.
- **Сортировать по** and **По убыванию** apply exact server-side sorting; missing
  values remain last. The main table pages through 100 rows at a time.
- **Столбцы таблицы** selects configuration parameters, return and drawdown
  percentages, and performance ratios, including Sharpe and Sortino. Display numbers are rounded;
  numeric filters and sidebar sorting use exact fractions, never binary floats.
  Dates and date-filter inputs use Europe/Moscow unless an explicit timezone
  is entered. A range includes both endpoints.
- Filters, sort order and visible-column choices are retained when switching
  between totals and months wherever the selected fields remain available.
- **PnL / пик spent, %** is visible by default and uses the selected period's
  net PnL and peak spent. **Макс. просадка / пик spent, %** divides the stored
  lifetime maximum monetary drawdown by lifetime peak spent. This is an
  unfunded research model with no initial-capital NAV denominator. A zero
  denominator gives a missing percentage. Monthly maximum drawdowns were not
  stored, so they are not inferred from monthly endpoints.
- The main table uses the native Streamlit dataframe again: header sorting,
  resizing, scrolling and search remain available. A single click highlights a
  cell; **double-click anywhere in a data row** opens that configuration's
  separate page. It contains portfolio and exchange totals, a full monthly
  table and charts. Charts show Equity, cumulative and monthly PnL in
  percent, and cumulative Sharpe/Sortino. Detailed
  replay also provides monthly drawdown percentages and normalizes its PnL,
  spent and drawdown trajectories by the selected scope's lifetime peak spent.
  The detail scope can be changed independently. Row
  selection uses the underlying configuration ID after filtering/sorting;
  links also open configurations directly using `?config=CONFIG_ID`.
- Whole-history portfolio net PnL divided by portfolio peak spent determines the two best/worst cards at the top,
  independently of the table's filters. Exact comparisons and canonical ordinal
  resolve ties; both cards link to the configuration page.
- Separate top cards rank configurations by exact **median monthly PnL %** over
  complete UTC months. Only configurations with a defined result for every
  complete month enter this comparison; the number compared and months used are
  displayed. The whole-history PnL cards remain separate.
- The monthly PnL percentage median uses complete UTC months with positive
  peak spent. Each monthly percentage uses that month's peak spent.
  Partial months remain in financial totals. An even median averages its two
  central exact values. Medians cover the full history of the selected scope.
- The page also identifies the exact published study SHA-256.

The earlier full-matrix publication contains 59,367 configurations, 109 selected
pairs on BingX, Gate, HTX, KuCoin and OKX, and a single captured set of
public CCXT rules applied to each pair's full history. It is an assumption-based
simulation, not certified historical performance. Original seven-venue files
remain preserved separately; the viewer reads one publication at a time and
binds its cache and median derivative to that publication's hashes.

That study applied a **60-consecutive-minute flat OHLC filter**:
an exchange+pair is excluded if 60 successive one-minute records have the same
`O=H=L=C` price, including runs spanning read blocks or ending at EOF. The
complete local audit selected **109 of 881 parent pairs**, **70,628,589 records** and
five exchanges (BingX 15, Gate 5, HTX 11, KuCoin 26, OKX 52). The new matrix
uses the same dated public CCXT rule snapshot with seven BUY depths from 30%
to 60%. The full run and independent audit completed for all 59,367 rows.
Validation and short calibration passed. The owner waived the load test and
weekly rehearsal. [Full-matrix publication](/opt/grid-runs/results-viewer-ssh/depth-matrix-20261122-nc93lrj3/final-publication.json).
The previous 4,480-configuration publication remains available separately.

## Detailed replay

**Рассчитать подробности и графики** opens a confirmation with the fixed
configuration, TP settings, roster and original full horizon. Only **Да** submits
a job. **Нет**, Escape and dismissal do nothing. Before calculation, monthly
drawdown is **Ещё не рассчитано**. No full-matrix run can be started here.

The separate `grid-results-detail-worker` service processes one configuration on
all 109 selected sources. It retains the shared research heavy lock, full SHA
audits, exact arithmetic and trade event order. One calculation thread owns the
configuration; bounded streaming input and parallel source auditing are reused.
Browser/SSH closure does not cancel it. The page's one-second progress fragment
shows audit/replay/verification/publication, records, history time, speed, elapsed
time, replay ETA, memory/disk and the latest checkpoint. Stop requests go to the
owned C++ worker; saving has no fixed 60-second kill deadline. Resume is explicit
and requires compatible code/binary/source identities. Service restart marks
unfinished work interrupted and never automatically resumes it.

Monthly drawdown is the maximum shortfall from the **lifetime** net PnL peak
attained during that month, including the opening shortfall. The historical
peak is carried between months: previous peak 100, monthly path 80→70→90 gives
30 USDT, not 10. The percentage divides by the month's peak spent. A zero
exposure denominator retains money drawdown and an explicit missing-percentage
reason. Complete-month median percentages show included/missing month counts.

The `matrix-detail` worker action is a derivative of a completed publication,
not an exception to strict `_study` admission. It separately binds parent result,
rules/source manifest, original and replay code/binary hashes and risk definition.
All old financial fields, months, trade hashes and canonical pair fingerprint
must match exactly. Monthly maximum drawdowns must reproduce lifetime maximum
drawdown; the sampled chart extrema must agree too. Only a verified receipt
publishes the derivative. Original results/checkpoints are never rewritten.

Financial details, all pair summaries and chart frames use `details.bin`
(positional MessagePack, exact integer ratios, zlib-3, length/SHA frames).
`details.sqlite` is an offset/checksum index only. Its commits follow binary
fsync and record the committed boundary. C++ also writes framed binary pair and
chart scratch, not financial JSON. Small JSON requests/status/receipts remain;
existing checkpoint recovery retains its separate exact format. Publication
failure never makes incomplete frames visible as completed results.

The configuration page adds monthly drawdowns and their median, all six scope
summaries, all pair totals and detailed PnL/spent/current-drawdown trajectories.
Charts retain up to 2,000 bins, with ordered first/last/extreme points. Risk is
computed over all O/H/L/C observations and post-aggregate-exit observations before
chart reduction. No full trade journal is retained. Reopening uses the verified
binary cache; the main table overlays drawdowns only for completed detail jobs.

The derivative root is `/opt/grid-runs/results-viewer-details/`, with a 64 GiB
combined artifact limit, 64 GiB worker RSS ceiling and 32 GiB free RAM/disk floors.
The UI remains limited to 2 GiB. Its only write access is the detail request/cache
directory. The background worker has no exchange transport and writes only its
artifact directory and the existing heavy lock.

## Sharpe and Sortino

The completed engine uses changes in net marked PnL in USDT over complete UTC
calendar months, including open-position valuation and actual simulated fees.
Sharpe divides their mean by their sample standard deviation (N−1). Sortino
divides the same mean by the square root of the sum of squared negative monthly
PnLs divided by N, counting positive and zero months in N. Both multiply by
sqrt(12), with zero risk-free rate and target. These are PnL-based ratios; no
fixed initial balance or varying monthly capital denominator is introduced.

Monthly ratios are cumulative through the row's month. Partial months remain
in financial totals and charts but not risk observations. Fewer than two
complete months, zero variance or no negative observations retain the saved
missing-value reason. Exact monetary moments and squared ratios were already
stored; the completed engine's displayed square roots have 24 decimal places.
The viewer does not recalculate or replace them. Its cumulative PnL uses exact
sums of the stored month changes and is checked against the saved final PnL.

Only a selected detail replay can be started/stopped/resumed. There are no matrix
launch, exchange-access or original financial-result write actions. All 4,480
configurations remain visible without a default profit sort.

USDT amounts come from execution prices times minimum valid pair quantities.
No initial cash constraint is imposed: spent measures open acquisition cost,
not a deposit. One coin bought at 100 and sold at 110 yields 9.58 USDT after
0.20+0.22 fees. Peak spent excludes fees and is not an exact required starting
wallet balance. Reported percentages use the stated spent denominator.

## Data and performance

The source files are `full/results.bin` (2,358,618,279 bytes) and its
14,532,608-byte SQLite index under
`/opt/grid-runs/depth-matrix-20261122-nc93lrj3/`. Opening the archive checks the publication status,
complete index, selected IDs, full file hashes and committed binary boundary.
Every read frame is length/checksum checked. SQLite is opened with `mode=ro`
and `query_only`; the result writer is never instantiated.

One immutable archive description and at most six table views are cached in
memory. A projection skips unselected monthly records inside the MessagePack
reader, retaining exact numbers only for the selected scope/period. It does not
materialize the full monthly matrix in RAM or create a second result database.
Details read just the selected configuration's verified binary frame; up to
eight configurations are cached. No strategy replay is needed for monthly
PnL and risk tables/charts. Additional intramonth drawdowns/trajectories require
the explicitly confirmed detail replay. Missing chart values remain gaps, not zeros.
An independent binary median index covers 356,202 configuration and scope summaries
in 17,291,437 bytes. It includes the exact full-month marked-PnL ratio and is
bound to the current publication hashes. Loading it avoids recomputing monthly
summaries on page visits; a cached table avoids another archive scan.

The completed computation's historical identities remain unchanged. Viewer
installation updates the project's single `uv.lock` for its separate viewer
runtime; it does not rebuild or relabel the completed financial calculation.

## Installation and service

Dependencies use the existing project and lock:

```sh
cd /opt/grid
UV_PROJECT_ENVIRONMENT=/opt/grid-tools/results-viewer /opt/grid-tools/module1/bin/uv sync --locked --no-default-groups --group viewer
```

The installed template is
[`grid-results-viewer.service`](../deploy/grid-results-viewer.service).
It runs as the existing unprivileged `grid-backtest` user, with only the bind
capability needed for port 80, read-only system paths, a 2 GiB service ceiling
and no public listener. The existing managed Python installation is bound read
only into `/opt/grid-tools/backtest-runtime` inside the service namespace.
The service has traverse-only ACL access to the original private result-parent
folders; the original result files and database are not rewritten.
Streamlit watches application sources and reruns open pages when they change.
The source-file stamp also invalidates cached results after a code update.
The detail worker uses the same unprivileged user and managed Python bind, with
its own 64 GiB systemd ceiling, no network address families beyond AF_UNIX and
an unlimited service stop grace period for checkpoint completion. Both service
templates are under `deploy/`; Nginx remains masked.

```sh
systemctl status grid-results-viewer
journalctl -u grid-results-viewer -n 50 --no-pager
systemctl restart grid-results-viewer
systemctl status grid-results-detail-worker
```

To stop the viewer: `systemctl disable --now grid-results-viewer`. Nginx remains
masked. Retired UI files/configurations were preserved in the deployment backup
under `/opt/grid-runs/results-viewer-ssh/`; old run artifacts are untouched.

## Local verification

```sh
GRID_SWEEP_TEST_BINARY=/opt/grid-builds/calendar-fix-test/grid_backtest uv run --locked pytest -q tests/research/test_results_viewer.py tests/research/test_results_viewer_jobs.py tests/research/test_research_sweep_statistics.py
MYPYPATH=src:tests:. uv run --locked mypy --explicit-package-bases src tests scripts/results_viewer.py scripts/results_viewer_data.py scripts/results_viewer_jobs.py
uv run --locked ruff check .
```

The removed HTTP-handler tests were retired with that interface. Pure archive,
financial totals, progress, FX and performance tests remain. New tests cover
exact binary projections, file immutability, publication/hash failures, numeric
precision, all-column filters/sorting, missing values and Streamlit interaction.
Browser verification and deployment receipts are in
`/opt/grid-runs/results-viewer-ssh/`.

The original detailed-replay deployment receipt is
`/opt/grid-runs/results-viewer-ssh/detail-implementation/deployment-receipt.json`.
Its 225 Python regressions, release/sanitizer CTest checks and 107-month browser
checks apply to the preserved seven-venue archive. For the current five-venue
publication, 55 focused viewer/detail/statistics regressions, Ruff and mypy
passed. An actual 4,480-row Streamlit test read the new binary publication and
median derivative; selected pages showed undefined closed PF without NaN and
the exact marked-PnL month ratio. The installed services and unprivileged
service-user reader both validated the 881-source publication, and the loopback
HTTP route returned 200. No detail replay was started during this viewer update.
Neither original nor current results.bin and results.sqlite were rewritten.

The previous 4,480-configuration publication has a separate 1,388,797-byte median index.
Its complete five-batch binary catalog passed an additional read-only SQLite
integrity check and an independent SHA-256 check of all 109 selected files.
The new main and detail pages loaded without exceptions in Streamlit AppTest;
the native table opens details only on a real browser double-click, while the
leader cards use ordinary links. A small event bridge resolves the clicked
visual row from the native grid's accessibility table, including native sorting
and scrolling; it does not replace the dataframe or navigate on single-click.
The configuration column is pinned and retained by the sidebar column selector.
If it is explicitly hidden using the native column toolbar, double-click asks
to restore it rather than choosing a different row. JavaScript tests cover
header/empty-space rejection, changed sort order, scrolling and reordered cells. The main table shows only configuration
parameters and direct profit/loss measures; other fields remain available for
filtering and sorting. All 43 viewer/detail regressions passed with the compiled
offline sweep executable. The detail worker's unprivileged account can read the
new selection's parent manifests and all 109 selected source files.
The loopback health route returns `ok`, and both installed services point to
the new publication. The restored table was also exercised in local headless Chromium: single-click
retains the overview, double-click opens the matching configuration, venue/month
switching and another browser tab remain independent, and browser Back restores
the overview. This does not claim inspection on the user's laptop.

The SSH viewer serves the original annual control at
`/module1/backtesting/s08-t16-e08-g04`. The linked `s08-t16-e08-g04-results`
page compares grid steps 3–5% and coin TP 8–12% in half-point increments.
Each price order uses its own annual net realized profit divided by 12 and
annual peak spent. Both orders must reach 10%. If none qualifies, the same
steps are tested at TP 12.5–15%. The baseline covers 5,212 pairs across seven
venues from November 2025 through October 2026.

`python -m scripts.run_s08_study prepare WORK --after-risk RISK_STUDY`
publishes the archived control and three verified comparisons.
`python -m scripts.run_s08_study run WORK` waits for the bound risk publication
and the shared worker, verifies the single-control hourly replays against both
archived paths, then runs the remaining configurations. A restart of the same
command uses verified batches and compatible checkpoints. The viewer follows
the published card and comparison automatically.

The SSH homepage can open the consolidated catalog through
`GRID_RESULTS_GALLERY=/opt/grid-runs/results-viewer-ssh/catalog/current.json`.
Each row identifies its study, configuration, scenario, period and price order.
A period selects complete UTC runs ending on 31 October 2026. The homepage
defaults to the two years starting on 1 November 2024. The one-year option
starts on 1 November 2025. The unit selector on the homepage and cards supports
percentages (default) and USDT. The second column shows net realized profit
divided by the number of months. In percentage mode it also divides by peak
simultaneous spent and multiplies by 100. Switching units sorts the selected
period by the displayed measure. The `units=usdt` query parameter keeps the
choice in card links. Archived charts use saved financial amounts for USDT.
Click any column header to sort the entire filtered result set. Click it again
to reverse the order. The TP headers use the total signal count over the
period. Missing values sort last in either direction.
Click a row or focus it and press Enter or Space to open its card in a new
tab with the selected units. The original tab keeps its filters, sort order,
page and scroll position. A card can switch price orders when the same study
contains the matching scenario and dates.

The third column shows the lower of the OHLC and OLHC monthly realized PnL values in
the selected units. This is the default descending sort key. Both rows stay
visible. The overview counts matching configurations once across all filtered
pages and shows the best of these lower values. A price-order filter restricts
the rows shown while the comparison still uses both paths. Matching requires
the same run, configuration ID, scenario apart from order, period and known
pair count. Legacy records without pair counts retain their order switch.
The 10% target always uses the unrounded percentage on both paths, even in
USDT mode. The viewer reads verified summary frames once per edition.

The catalog accepts archived results with a recoverable financial time series.
An ID, run receipt or terminal balance alone cannot supply a chart. Charts
retain their original observation dates and denominator. Reported realized PnL uses net
closures and the peak deployed principal where the source supports that ratio.
The gallery preserves existing record URLs and UIDs.

Daily cards show Realised Profit (RP) as a cumulative line and daily bars.
The daily publisher uses each audited SELL in the same pass as the balances.
It deducts both fees and retains positive results before aggregation by UTC day
and venue. For example, net closes of +10 and −4 add 10 to RP and 6 to realized
PnL. The charts share one period peak spent in percentage mode. The publisher
checks profits, signed PnL and SELL counts against the engine for every venue
and the portfolio. The archive supplement in `daily/realised-v1` binds earlier
cards to the same evidence via source and trade hashes. Missing evidence leaves
the daily RP charts unavailable. The binary field `rp` retains its historical
signed meaning. The field `profit_closed` supplies the displayed RP total.
A gallery-only installation routes old configuration links through the gallery
and has no dependency on the historical on-demand worker.

Cards with verified minute data open across the complete observation period.
Each Plotly chart zooms independently. The combined chart defaults to
absolute balances («Абсолютные балансы»). Selecting «Изменение с начала окна»
subtracts each series' first opening value in the selected window from all
its OHLC values. Both views show the actual amount in USDT in the tooltip.
The single «Реализованный PnL» line shows cumulative signed net closures
from the start of the run, including losses. Zoom preserves the accumulated
value. The line uses the shared OHLC controls and TP markers. It follows the
card's USDT or percentage setting with one peak spent for the whole period.
Cards that have only daily observations keep their daily resolution.

The overview uses the published UTC daily OHLC. Selecting up to 120, 45, 14
or 3 days requests hourly, 15-minute, 5-minute or minute buckets respectively.
The reader folds the verified minute records without averaging. It rereads
clipped days at the edges, retains highs and lows, sums fills and positive
closures, and preserves both cumulative RP and realized PnL.
TP counts are grouped by signal start, with exact minute markers. The two
monthly TP summaries also drill down to individual minutes. Event timelines
and monthly spent peak markers retain original timestamps.
For every current GRID study (`grid-equity-mr-v1`), **Рынки** lists every
venue and pair with fills or remaining inventory in the selected scope.
This includes balances transferred to a renamed pair with no new trade.
The initial order follows absolute RP and
stays stable when changing percentage units. Click any cell to switch markets.
With the table focused, use the up and down arrow keys to move between rows.
The figures cover the full UTC period of the card.
The spent column shows outstanding principal at the end. Peak spent is
measured across fills in USDT. Each market can use its own peak or the
selected scope's peak as the denominator. The market chart shows RP, realized
PnL and spent on one axis. The **Общий PnL** column in the table includes open
lots and paid BUY fees. Portfolio and venue Equity remain in **Динамика**.

The price chart shows OHLC candlesticks. Hover over a candle for its UTC
start time and all four prices in USDT. BUY and SELL markers keep their
execution timestamps. The price and financial charts zoom independently.
Zooming to three days or less automatically loads minute data. RP, realized
PnL and spent follow the execution ledger at each of the four price phases,
including minutes without trades. Multiple fills at one timestamp stay in
ledger order.

The publisher builds **Рынки** before activating the catalog and installs
it atomically in `results-viewer-ssh/markets/<results SHA-256>/`. It checks
RP, realized and total PnL, spent and both execution counts against each
original result. A failed check leaves the previous catalog active.
The scheduled publisher also checks active studies marked published by
older runners for a missing market index. A retry uses the verified execution
journal and leaves the original simulation intact.

Minute studies reuse the execution index under `minutes/<results SHA-256>/assets`.
For a daily portfolio the index lives under the market directory in `assets/`.
Trades keep their original timestamps and market prices zoom to minutes.
The portfolio retains its recorded resolution. A separate minute supplement
such as F60 supplies portfolio balances only. The original study still supplies
the markets. The viewer only needs read access to published files and candles.

Each daily card starts its charts with Equity and all six spot balances on
one scale. Equity equals quote_total plus base_cost_total at the same instant.
The reader restores the initial balance to relative quote amounts. The chart
restores it once to the recorded change in Equity. Four checkboxes select
the opening value, daily low, daily high and closing value. All four start
enabled and apply to both the overview and each daily financial series.
The simulator already aggregates observations into UTC days. The viewer
unfolds the stored OHLC values directly into one linear trace per metric,
using Scattergl for the seven-series overview and a native Scatter path
for each small panel. The four equally spaced positions show open, high,
low and close in that fixed order, even for an OLHC price simulation.
The archived daily extrema have no recorded time or relative order.
Their positions are schematic and cannot establish a sequence with TP events.
Missing intervals break the line. The shared tooltip identifies the UTC day,
selected field and original value for each visible metric. Click a legend
entry to toggle a metric or double-click the entry to isolate it.
The default is percent of the selected
period's peak spent. The USDT switch changes the scale for the entire card.

The detail and archive charts use Streamlit's Plotly renderer. The wheel and
drag selection zoom in time. Select Pan to move or double-click to reset.
For minute-backed charts, only the data request rounds out to whole minutes.
Plotly updates the existing graph in place and retains the exact visible time
range. A response for a previous range cannot undo a newer zoom.
Numeric Y axes fit the visible traces with a margin, including partially
visible bars and lines crossing the edges of the selected period. Legend
changes update the fit. Hidden metrics and TP overlays do not affect its
height. Venue lanes keep their original positions. A gap in the observations
stays empty. Metric lines use a 0.5 px stroke without smoothing.
The small monthly TP bars in the results table retain their row navigation.

Each numeric chart has an independent Y-axis selector. The default is linear.
Log mode uses a standard logarithmic axis for strictly positive observations.
If any selected series includes zero or a negative value, the chart uses a
symmetric logarithmic axis with a linear region around zero. This choice
preserves losses, zeros, extrema and the original tooltip values. The card
remembers each choice across venue, price order and display unit changes.
Time and the venue labels on activity and signal timelines stay unchanged.

Two separate checkboxes overlay venue and global TP signals on these charts
and the daily realized PnL and RP charts. Click «Биржевой TP» or «Глобальный TP» in a
chart legend to hide or restore that type of line on that chart alone.
The portfolio includes all venues. A venue selection includes only its own
starts and global starts on its UTC calendar.
Each type gets one line per active day at the overview scale. At seven days
or less a Plotly relayout notification switches these lines to the observed
UTC minutes. Coincident starts of the same type share a marker. The separate
timeline retains the venue and price phase for each event. This presentation
rule uses a single set of minute lists per card and leaves mouse gestures
to Plotly. Daily RP and daily counts retain one
value per day regardless of the four balance controls. The separate event
views retain the original exit starts and the table keeps its monthly buckets.

For legacy monthly archives the free base chart uses the highest observed
free value in each UTC month. Archived hourly highs retain peaks between order
acknowledgements.
A month with zero peak spent, zero closing inventory and no fills has zero
free base throughout. Missing observations remain gaps. A final reserve alone
supplies one point on the last month. Sparse series show individual markers over
the original calendar. A singleton also shows its value, units and UTC month in
text. Neither the final free balance nor the maximum free balance determines
the split of marked inventory for other months. Funded cards label their original
initial-equity denominator.

The main page links to the verified cards in both price orders. For
two-year studies the execution filter selects cards with a matching history
of changes in spent. It applies to the entire filtered set before pagination.
The display reads the compact `grid-exact-spent-events-v1` tape for the selected
card, with its original integer scale and exceptions. Each step is the value
after all executions in one simulated price phase. The month and day selectors
only restrict the visible interval. A fills tape cannot supply the marked value
of unsold inventory between trades.

The December 16 archive refresh matched supplementary tapes from the verified
seven-wallet study by configuration, order, trade hash, historical window and
market count. All 29,050 scope-month closing amounts and peaks matched the
original exact values on the 166 cards. The original card and source files
remain separate. Further gallery extensions retain those immutable chart packs.
For engine results with timing fields, the viewer shows the actual minute and
phase of the first monthly peak of spent and the maximum drawdown. The monthly
calendar masks identify the days with BUY and SELL executions. They cannot
give intraday timestamps or the number of trades per day.
TP columns show monthly counts of exit signals. Empty cells indicate missing
signal history. An observed month without signals has a count of zero.
When the complete exit history is available, a separate timeline shows each
signal by venue, UTC minute and simulated O/H/L/C phase in the selected order.
The phase is encoded in the timestamp and does not represent elapsed seconds.
Event counts must match the saved monthly counters for every scope. The UTC day
selector narrows the individual signal timeline and leaves monthly totals intact.

Cards compare both orders above the charts. The links on each card jump to
results, balances, exchange activity, TP signals and strategy rules. Coverage,
holding times and exit delays appear where the study saved them. Hovering
shows the values for that UTC observation. Where provided, ▲ and ▼ in the
tooltip identify highs, lows and local turns. The chart itself keeps the
underlying series and execution markers. Flat runs use their first point
and constant series have no turn flags. A gap breaks a series. Steps
connect stored observations without smoothing, resampling or estimating the
trajectory between them. Zoom retains every observation. Hover values show up to 15 significant
digits. Zoom cannot recover intramonth turns from month-end observations.

`python -m scripts.build_results_gallery prepare STAGING_DIR` reads the
archived publications offline. The `finish` action accepts a verified additional
publication with `--extra PUBLICATION`. It checks each binary frame and index,
then atomically switches the catalog pointer. Identical series share one binary
frame. Opening a card reads its saved frames.

### Verified UTC daily balance supplements

A card uses verified days first. The reader checks each candidate index before
looking up a UID and verifies the matching binary packet before decoding it.
Legacy installations without days can still read saved hours or months.
The offline daily replay observes every source phase and LIMIT order
transition before retaining the opening, high, low and close of each UTC day.
An interval with no changes carries the last balance within the scope's own
calendar. The day identifies the interval of each extreme. The time and order
of the high and low within it are unknown. Daily PnL is the change since the
preceding day-end Equity, with zero cumulative PnL at the original empty start.
Some legacy monthly observers sampled free quote and the BUY reserve
after the next month's first ranking update. Verified days also supply
missing SELL reserves and monthly free-base peaks. Originals stay immutable.

Use the offline scheduler in `scripts/run_daily_balances.py` with frozen monthly
plans and their compatible binaries. It keeps price orders and different
source, trading and risk settings separate, shares the reader across up to 144
configurations, and assigns up to 32 worker slots. The default groups up to
four readers. A multi-packet selection can use six concurrent readers with
fixed CPU shares. The daily scheduler reserves up to 90 GiB of worker RSS in
total, allowing for each packet's mapped feature files. It retains the 32 GiB
available RAM and disk floors and the 250 GiB artifact limit. When a packet
exceeds its RSS reservation, the other readers continue. That packet waits for
a larger reservation and available RAM, then retries from its verified prefix
or starts fresh if it has no checkpoint. Concurrent admission counts the full
quota of every active worker even before it allocates memory. Waiting packets
take turns in arrival order. When all readers are idle the oldest packet whose
working set fits may run alone. A worker that hit the host RAM floor retries
alone to avoid synchronized retries. Failed attempts remain in
`.attempts/`. A packet that exceeds the entire budget is reported separately
and prevents completion. Disk errors and validation failures do not trigger a
memory retry.
Ranked daily LIMIT replays read bounded per-source windows. They retain the
full UTC observation calendar and compute exact prices for open positions,
eligible orders and pending changes. The latest observed mark of an inactive
flat pair is synchronized before ranking changes, scope exits and checkpoints.
Setting `selection_optimizations=false` uses the full chronological walk.
Hourly mode retains its single-configuration requirement. The worker writes
checksummed frames to `series.bin`. Resume requires the same build and plan,
a verified checkpoint and its matching output prefix.

After verifying the original run and replay, run
`python -m scripts.publish_daily_balances PREFLIGHT OUTPUT` with the saved
preflight and native verification receipt. The publisher rechecks each parent
packet's original result hash, calendar, trades and closing balances. It writes
exact MessagePack values in compressed 56-day blocks and a SQLite index into a
separate directory. The reader follows the atomic `daily/current.json` pointer
and checks the original publication, card ID, trade hash, scope, realized PnL and peak
spent. A request in Streamlit can only read prepared data.

For an approved subset with a frozen `run.json` and matching native receipts,
`python -m scripts.publish_daily_selection DIRECTORY MANIFEST_SHA256` follows
the independent calculation, verifies each packet and attaches daily frames.
The final gallery update adds selected supplemental studies and missing
monthly counters in a new edition. A global exit emits one portfolio signal.
Each venue exit emits its own signal. Repricing, SELL fills and cycle resets
emit none. The publisher checks the scope, UTC phase, global cycle count,
and any archived episodes and monthly counters. An older run without a
signal journal cannot establish zero signals.

### Retaining verified studies

`scripts.compact_results_gallery.stage` prepares a new edition in an empty
directory on the same filesystem. The selection lists source documents and
expected row counts. It copies only reachable chart frames, preserves UIDs
and checks the daily packets against the retained trade hashes, exit signals,
calendar, realized PnL and spent. Mixed packets or missing records stop staging.
Publishing further verified studies uses the same append path.

The December 19 installation stores independent coverage, original rule sources
and the 20 retained controls from mixed packets in
`/opt/grid-runs/shared-research-inputs`. The coverage includes 79 venue-months
for the year and 150 for the two-year window. A damaged shared edition stops
validation. Only installations without that edition may use legacy coverage.
The interface backup in `/opt/grid-runs/viewer-code-backup-20261219` is separate
from the financial records. Keep the current catalog and daily pointers when
restoring code after retirement. The replacement retirement job waits for
verified publication of all 576 funded results and validates the five studies,
shared replay inputs and controls before removing any reviewed old result.
Its status and receipt are in
`/opt/grid-runs/viewer-retention-20261219/architecture/cleanup-status.json`.
See [reusable research inputs](RESEARCH_SWEEP.md#reusing-the-5212-pair-research-inputs).

### Capital used for average monthly realized PnL and RP

The table, detail cards and price-order comparison divide realized PnL after
both fees by the calendar months in the selected UTC period. The one-year and
two-year windows use 12 and 24 months respectively for the portfolio and for
each venue, including months without trades. The previous 30-day realized PnL fields
remain in historical files for verification only.
The first pair of cards divides this amount by the mean, median and maximum
of spent and of simultaneous spent plus quote_used. The second pair uses the
same denominators and the sum of positive closures after both fees divided
by the same calendar month count. It appears when the archive has verified
`profit_closed` and the period is known. Each percentage includes
its denominator in USDT. Zero capital gives an undefined rate. The additional
monthly peak statistic uses the median of the recorded monthly spent highs,
including the scope's observed partial months.

New balance reports weight each minute close equally, including zero balances,
and record the peak after synchronized price events on both sides of common
exits. For older results the second group uses paired closes for each UTC day,
including days reconstructed from the last recorded hour. This sample can
miss peaks inside a day. Missing daily reserves leave the group blank.
Use only the actual observations of each venue to measure balances. Never add
independent maxima or estimate missing orders.

### Free coin balances and SELL replacement

The individual `base_cost_free` chart keeps its original OHLC line. «Конец»
shows the part held on stopped markets at the last observed price, plus a
separate line for all other free balances. These two values reconcile to the
close in USDT before percentage conversion. The second line can include lot
remainders. It does not establish that every residual is untradeable. A
confirmed transfer removes the old market from the stopped amount.

«Максимум» adds one marker per visible interval for the largest amount of
temporarily free inventory reserved again by a replacement SELL, valued at the
concurrent mark. The marker is an event, independent of the closing balances.
Its amount can differ from the overall high and cannot be added to the close.
A first SELL and an unpaired cancellation do not qualify.

New daily and minute LIMIT runs include `free_balance_v1` in daily frames,
with replacement peaks by UTC minute and signed changes to the stopped
balance. The checkpoint carries pending observations. The viewer indexes
observations by day, reading detail on zoom and for clipped boundary days.
Original minute candles retain their format. Earlier publications can use a
separate checked MessagePack/Zstandard supplement in `free-balances/`, bound
to the publication digest, UID, trade hash and scope. Historical markers only
include verified replacements after an additional BUY. The chart flags missing
or inconsistent detail and keeps the original OHLC values.

On 2026-12-30 local checks covered 2,048 historical scopes across 256 cards.
Chromium verified the B02 daily chart and F60 from two years to all 1,440
minutes of 2025-08-25 UTC. Synthetic tests cover both price orders, exact
resumption, a cancelled SELL at a stop and clipping away the day's largest
replacement. The pre-change UI files and checksums are in
`/opt/grid-runs/viewer-code-backup-20261230-050039Z-BrOmwd`.

### Standalone daily stability studies

The offline runners publish the completed R10–R14 panels, search iterations,
audited five-leader studies and the calendar delisting study to the shared
gallery on this server. The five-leader handoff waits for the independent
audit after `REPLAY_COMPLETE`. Intermediate packets and partial series stay
private. The index page checks the edition every 20 seconds. An open detail
card stays on its original run.

The delisting comparison retains all three policies, both UTC periods and
both price orders. Each row keeps the original configuration ID. Its scenario
identifies the policy, window and order. The daily pack binds the audited
receipt, trade hash, exact balances and TP starts to the row. Reading an
archived packet needs temporary space for one packet per worker. Daily
packs are shared by hard link with the run's publication cache. Staging
does not delete checkpoints or change research inputs.

Check `publication/status.json` in the run directory for `PUBLISHED` and the
edition hash, or `FAILED` and the error. Run
`python -m scripts.auto_publish_gallery STUDY_DIRECTORY` to retry a verified
handoff without a replay. Use
`python -m scripts.publish_stability_gallery STUDY_DIRECTORY` to check staging
without switching editions. The publisher serializes writers, installs
verified packs first and selects the catalog last. Repeating a handoff
checks the same records. A different verified run keeps its own title and
links. For rollback, atomically restore the previous catalog edition in
`catalog/current.json`. The additive daily index can stay in place because
lookups require the source digest, record ID and trade hash.

The R11 venue table uses observed days and months for each venue. BUY and SELL
on the same date count as one active day. The TP wait summary shows both the
cost-weighted wait of completed SELLs and the observed wait including unsold
balances through the end of the window. Minute repricing and allowing new BUYs
on released pairs are independent settings.

### Concurrent viewer startup, 2026-12-21

The viewer service caps numerical library threads so concurrent tabs and
the file watcher have capacity within the original 64-task limit. This does
not change the worker or research thread budget. A transient import failure
during a multi-tab source reload is retried once before drawing the page.

The staging verifier extracts exact comparison fields from verified cards
into the SQLite `comparison_v1` table. The edition manifest covers the
index. Read-only validation checks those fields against the cards. Legacy
editions still work through the original card reader. The active edition
was rebuilt using the existing binary packs and a copy of the index. All
2,220 comparisons, case IDs and chart references matched the prior edition.

### Intraphase Equity drawdown, 2026-12-30

The LIMIT engine and the gallery now include the mark of held inventory
immediately before a fill. A large upward wick can set an Equity peak while
a resting SELL executes at its lower limit. The fall from that mark is a
valuation drawdown. The execution price still determines realized PnL.
The gallery displays the largest chronological shortfall in USDT or divided
by that scope's peak spent. A percentage relative to the preceding Equity
peak and a study of minute closes measure different quantities.

For the eight historical studies, the verified `drawdown.msgpack.zst`
supplement sits beside `catalog/`. Each correction binds the record ID,
publication SHA-256, trade hash and scope. The list, sorting, both price
orders and the detail card read the same corrected value and UTC phase.
Raw reports, chart packs, fills and the catalog index retain their original
bytes. Preserve the supplement with the gallery when moving the archive.

The offline audit in `/opt/grid-runs/GRID-drawdown-audit-20261230/audit.py`
uses daily bounds to identify 6,293 candidate scope-days. It reconstructs
ordered pre-fill and post-fill Equity from original candles, exact lots,
cash and fees. It checks the daily extrema and close, then compares a
forward running peak with a reverse running minimum. The audit matched
all 384 cards. Amounts changed in 201 portfolios and 1,108 of 2,688 venue
results. The compressed supplement SHA-256 is
`cbbd3a37a5304d1ab4abaf4873b45db39b6ccc082b204672da61435cf561f578`.
