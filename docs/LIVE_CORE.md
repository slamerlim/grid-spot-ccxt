# Trading core: Python owner and retained C++ reference

For current C02 trading-engine evidence, see [pinned release and quote admission](#c02-pinned-release-and-quote-admission--2026-12-30).
For the fill and account checks, see [fill finality and account verification](#c02-fill-finality-and-account-verification--2026-12-30).
For the monitor and paced dispatch checks, see [steady dispatch and backup recovery](#c02-steady-dispatch-and-backup-recovery--2026-12-30).
For the earlier settlement fault drills, see [quote settlement and venue recovery](#c02-quote-settlement-and-venue-recovery--2026-12-30).
For the wide catalogue and paired-venue startup checks, see [C02 catalogue scale and boot isolation](#c02-catalogue-scale-and-boot-isolation--2026-12-30).
For P12 offline admission, see [delivery latency and private REST safeguards](#2026-12-29--p12-admission-delivery-latency-and-private-rest-safeguards).
Private account binding and order authorization remain disabled.
For the supervised boot path, see [automatic paper resumption after reboot](#automatic-paper-resumption-after-reboot--2026-12-30).
For the latest recovery checks, see [persistent workspace ownership](#persistent-workspace-ownership--2026-12-30).
For paired private transport recovery, see [cold CCXT account reattachment](#cold-ccxt-account-reattachment--2026-12-30).
For the latest startup control checks, see [emergency withdrawal during reboot recovery](#emergency-withdrawal-during-reboot-recovery--2026-12-30).
For the latest private recovery checks, see [reboot handoff after a private-stream gap](#reboot-handoff-after-a-private-stream-gap--2026-12-30).
For the latest public-stream and ranking checks, see [history scheduling, book recovery and ranking cost](#history-scheduling-book-recovery-and-ranking-cost--2026-12-30).
For the exact service command, account ownership and backup I/O, see [shared boot ownership and priority during backup copying](#shared-boot-ownership-and-priority-during-backup-copying--2026-12-30).
For the latest runtime and recovery checks, see [periodic backups during trading and fee isolation](#periodic-backups-during-trading-and-fee-isolation--2026-12-30).
For the startup transport handoff and market scope, see [paired account handoff before reboot recovery](#paired-account-handoff-before-reboot-recovery--2026-12-30).
For in-process roster changes and public quote scheduling, see [private roster expansion and public quotes during account reads](#private-roster-expansion-and-public-quotes-during-account-reads--2026-12-30).

## Python owner amendment — 2026-12-22

The owner requested: "implement the live trading strategy in Python, and make it
use the configuration and risk management settings of c++". This supersedes the
earlier shared-C++ execution requirement. Imported specifications remain verbatim;
the dated C++ sections below describe the retained implementation and its evidence.
`src/grid/live/` now implements strategy, financial accounting, portfolio control
and raw-binary persistence in Python, with no C++ library required at runtime.
`gridctl native` and the older Python/SQLite paths remain available unchanged for
their original contracts; their state files are not automatically migrated.

The selected P12 receipt remains `research/live_profile_p12.json`. The Python
loader accepts the same admitted configuration/plan fields and rejects unknown
settings instead of ignoring their risk meaning. It implements minimum-lot full
grids, the configured step/depth and pair TP, protected/sigma ranking, fixed top-K,
venue seats, review cadence and independent venue/global TP cycles. The scope
threshold uses the configured percentage of that scope's peak acquisition
principal, as in the selected research contract; it is not a new percentage of
the account's initial funding. An omitted/null scope target disables that scope.
Research-only options outside this admitted family are explicit refusals.

Runtime risk settings retain their explicit names: `venues[].allocated_usdt`,
`max_quote_per_symbol`, `max_markets`, `max_active_allocations`,
`max_pending_commands`, `max_spread`, `book_age_ms`, `rules_age_ms`,
`max_replacements`, and the fee rate/increment/settlement bounds. Each venue keeps
its own cash; no pooled funding or automatic transfers exist. The research study's
10,000 USDT budget is never inferred as a live allocation. The example has zero
allocated funds on all seven venues. The inherited bounded record/order capacities
remain implementation limits, not evidence that arbitrary traffic is sustainable.

`Fraction` and integer rounding preserve exact financial values, including the
C++ planner's explicit 96-digit compatibility operation where applicable. Public
CCXT parsing, product exclusions, bounded collection and the explicit synthetic
sender are reused through the same owner-call contract. No new venue parser,
private client construction or authenticated sender was introduced. A Python
worker serializes admitted commands and raw-binary writes; cancellation cannot
discard an admitted transaction or release its queue slot early. Shutdown callers
join the same retained close task.

Python uses the existing explicit tagged binary journal/backup format. The port
retains framed transaction checks, file/directory fsync, ownership locks, exact
fill identities and receipt-bound backup verification. Its disposable lookup
indexes add position-bound checksums; online corruption cannot quietly change
a known fill into a missing key. Indexes rebuild from the authoritative journal.
Backups are independently verified before success. A restart always holds dispatch
for reconciliation. A matching binary codec is not permission to activate another
implementation's state: configuration and Python implementation hashes must match.
Retain the old state and use a fresh directory for this increment; do not remove
hash checks to force a migration. Whole-journal rollback without an independent
anchor and hardware power-loss behavior are not certified by local tests.

The two deliberate compatibility limits are explicit:

- C++ observed-bar statistics use long-double intermediate arithmetic; Python
  uses binary64 for dimensionless statistics only. Exact financial values match,
  but extremely close ranking scores can differ. Do not claim bit-identical
  ranking for every possible history.
- Python requires complete fresh owned-position marks for global as well as
  venue TP. The retained native coordinator can test a global lower-bound value
  with missing marks. Python keeps that situation unknown. Supplied contradictory
  trade side/type is also rejected before posting, even if identity and quantity
  otherwise match. These stricter live checks do not change TP percentages.

The Python core also accepts bounded raw-binary event replay through its actual
owner; this is an execution/recovery replay, not a replacement historical-fill
model. C++ research remains a separate model checked by direct conformance tests.
Matching configuration files alone is not claimed as proof of behavioral parity.

```bash
uv run --locked gridctl live --state /absolute/new-paper-state \
  --config research/python_paper.example.json status
uv run --locked gridctl live --state /absolute/new-paper-state \
  --config research/python_paper.example.json backup /absolute/new-backup
uv run --locked gridctl live --state /absolute/new-paper-state \
  --config research/python_paper.example.json verify-backup /absolute/new-backup
```

`replay EVENTS.bin` requires a fresh state directory and a bounded array encoded
by `grid.live.store.encode`. `import-history` retains full source hash/identity and
record validation before admitting observations. `collect` is the same bounded
public-only operation and is not a standing authorization to repeat completed
public runs. These commands do not arm trading. Only explicit invented-account
evidence can clear the recovery hold in this increment. Credentials, real/sandbox
orders, observed acceptance and deployment remain separately gated.

### Venue recovery and WebSocket market data — 2026-12-23

**Only invented accounts can trade in this build.** Python build
`c21a1c343099302ffce3a44de5a90a36f00da8ba127f8c1f8983b635563a35aa`
used fresh state and CCXT 4.5.91. The prior launch check below describes
the earlier build. All validation here used offline fixtures with network
sockets denied. No keys, exchange or sandbox requests, live activation or
deployment were involved. Preserve older journals with their matching code.

#### Execution and account evidence

- SDK preflight runs per venue. A refused cancellation retains its order
  and reservation. Independently proven cancellations proceed. A placement
  preflight failure stops new exposure. The sole writer records admitted
  attempts before dispatch. A transport error never proves cancellation.
- During account reads the supervisor checks binary controls at 10 ms
  intervals when the event loop is available. A confirmed stop can revoke
  placement authority during a read or pending resume. It cannot discard
  an in-flight attempt or make incomplete account evidence usable.
- The finite paper account reads balances each time and retains validated
  pages across bounded recovery slices. It rechecks previously read rows,
  invalidates progress on financial changes, and releases a venue snapshot
  only after coverage is complete. Restart reconstructs the independent
  venue state and reads it exhaustively. Page progress is in memory.
- `grid.exchange.spot.CCXTSpotTransport` calls the pinned SDK's spot LIMIT,
  cancel, order, balance and history methods. It checks the actual request
  against independently intercepted terms. Mock replies enter at the SDK
  request boundary and pass through SDK error handling and response parsing.
  The private session factory always refuses. The financial gateway still
  accepts only invented accounts. No CLI option or configuration supplies
  a private session. Signing, authenticated routing and account discovery
  remain untested and unavailable.
- `HistoryRead.advance` limits work per call, derives continuation from
  returned pages, checks identities and requires an empty end page. Known
  terminal IDs missing from closed history require direct lookup. Time
  pagination checks the overlapping anchor on full Bitfinex history pages.
  Unsupported or ambiguous boundaries stop the read. Synthetic coverage
  cannot establish an exchange's retention, snapshot consistency, open-order
  limits, or discovery of unknown submissions.
- The writer checks scoped order and trade IDs, terms, cumulative quantity,
  remainder, cost, average, actual fees by currency, locks and balances.
  Optional SDK metadata can change without posting the fill twice. A
  conflicting singular fee, order fee or cumulative total causes a hold.
  Original paper account facts and canonical receipts use raw binary files.

#### Public data path

`gridctl live ... supervise --public-stream` uses a separate credential-free
CCXT Pro client for each supplied spot catalogue. The default paper loop
still uses binary fixtures. The public client receives only public market
identifiers and spot metadata. It watches books and completed hourly candles,
coalesces updates, checks source age and sequence evidence when supplied,
and repairs gaps with bounded snapshots and contiguous pages. Stale or
missing evidence blocks exposure. A stream failure while running pauses
the supervisor and requires reconciliation and confirmed resume. Quotes
cannot substitute for missing venue price-protection references or rules.

The Python `collect` command uses the same WebSocket-first book and candle
path after its bounded public HTTP instrument catalogue discovery. Each
requested history page covers up to 100 closed hours. Longer warmup uses
verified local history and the supervisor's backfill. The standalone native
collector keeps its existing behavior.

Public REST uses direct HTTPS for the allowlisted BingX and KuCoin origins
`open-api.bingx.com` and `api.kucoin.com`. Other origins use the local proxy
inventory in `/root/cn_proxy_new` plus any `--public-proxy http://host:port` additions.
Use a regular file accessible only to its owner, one proxy URL per line.
SOCKS5 authentication stays in the connector. CLI additions must have no
credentials. The public client rejects exchange keys. Private I/O rejects
proxy settings and remains disabled for exchange access.

Each public HTTP attempt uses a fresh session and checks closure of both the
session and connector. A missing or invalid pool stops proxy-first REST. Only a proxy
connection failure before a venue response can trigger a single direct retry
within the request budget. There is no direct retry on redirects, refusals,
rate limits, TLS errors, response body failures or in the single-attempt
observed-hour journal. This also covers public HTTP needed to bootstrap a
WebSocket. The stream waits up to 50 ms for a watch before considering
recovery. Proxy and direct attempts have separate 2 s and 1 s limits.
SDK pacing, queue time and HTTP completion can extend delivery latency.
No data collection authorization is implied.

#### Local evidence

The two top-200 runs used 201 invented markets, the separate
`research/paper_profile_top200.json` test profile, and 1,000,000 invented
USDT per venue. The selected research receipt still specifies top 40.
The runs used 20 units/s per venue, two units per account/history read,
one per order and up to 300 commands per wave. These are fixture limits.

| Offline exercise | Observed result |
| --- | --- |
| One deliberately refused cancellation | 125 of 126 were canceled including all 108 on the six healthy venues. The last order remained owned until the refusal cleared. Separate 18-digit, 19-digit and alphanumeric ID trials canceled all 126. |
| Emergency during exhaustive recovery | 29 symbols latched in 414 ms during an 8.976 s read. 50 symbols latched in 374 ms. The first 101 reads took 10.195 s and left all 900 withdrawals ineligible. The next 51 took 5.244 s and made all 900 eligible. Latch timing includes the writer commit and excludes exchange cancellation. |
| Pagination | All seven paper SDK fixtures generated two distinct requests for 101 closed orders and two for 101 trades. A separate OKX raw-response test paged 101 trades through the actual SDK, checked the final empty page, and rejected repetition. Exact canceled-order lookup and missing time anchors were exercised separately. |
| Continuous WebSocket fixtures | 3,600 BUYs opened in 46.305 s after resume with 11 price changes. All 201 symbols supplied hourly data. One malformed book produced one proxy timeout and one direct recovery. All subscriptions closed. |
| Paced binary feed, outage and cancel races | 3,600 BUYs opened in 39.016 s after resume. The first 200 fills produced 200 aggregate SELLs. While HTX was disconnected, six venues posted 171 additional fills. Reconnection recovered the remaining 29. Seven partial fills during cancellation left 407 executions, 3,400 working orders and 200 aggregate SELLs after replacement. |

A fresh interpreter reopened 3,400 working orders and 407 fills, then
applied 3,030 additional partial executions. Conflicting fee evidence
held OKX while the other six accounts reconciled. The corrected snapshot
recovered without resuming. Another process opened a restored copy with
3,437 fills, matching balances, reservations, inventory, costs, realized
P&L, cycle state and working order count. The extended restore matched
30,860,753 bytes. All 44 published backup receipts verified independently
and their journals matched the corresponding source prefixes. This
exercises clean restarts and restores. It does not establish power-loss
durability or prove recovery from an unobserved exchange-side rollback.

Local checks passed with zero skips across 825 Python live tests, 277
exchange and boundary tests and two native lifecycle/catalogue tests.
Ruff, formatting and strict mypy passed on 69 files. Scripts, binary
evidence, source snapshot and reports are in
`/opt/grid-runs/recovery-feed-200-20261223-jkQwbLzj/run2/` and the
test logs are in the adjacent `suite2/` directory.

Keep live activation disabled. Proving real account identity, history
coverage, unknown-order resolution, rules, fee settlement, reference
prices, rate limits and WS continuity requires separate venue evidence.
The observed 48-hour soak, first-venue approval and deployment are open.
The local working tree contains untracked runtime and test files. A
reproducible release still needs to include them.

### Launch check after fair dispatch — 2026-12-23

**Keep the supervised engine in paper mode. No venue is ready for a funded
trial.** This investigation used the unchanged Python build
`26fa6d78035d7000941203ef353b5ac1f279ee95082f7c2eb9f9777a90aedd4e`
and CCXT 4.5.91. No credentials, exchange requests, sandbox or real orders,
deployment or live activation were involved. The gateway only accepts
invented accounts. The SDK requests stop before signing. Actual account
discovery, a continuous verified market feed and an authenticated sender
still require implementation. Adding credentials alone cannot enable them.

#### Reproduced launch blockers

| Offline drill | Observed behavior |
| --- | --- |
| One unsupported order ID in a seven-venue emergency batch | All 126 orders initially reconciled. An 18-digit control ID allowed all 126 cancellations. In separate trials a single 19-digit ID or an alphanumeric ID on the OKX fixture caused SDK preflight to reject the whole batch. All 126 orders remained open, including 108 on the six other venues. These are injected IDs, with no claim about actual venue formats. |
| Full recovery after disconnect with one filled BUY and one working SELL per symbol | At 20 units/s and weight two, 29 symbols required 88 reads and recovered in 8.901 s. With 50 symbols, two 15-second attempts stopped at 148 and 150 reads. No cancellation qualified out of 900 queued. An accelerated diagnostic completed all 151 reads and restored eligibility for 900. Both unchanged checks before disconnection used one read. |
| Emergency packet during those full reads | The packet arrived just after the first balance read. Both supervisor steps returned without consuming it. The immediately following poll latched the halt after 9.037 s and 15.328 s respectively, including control commit time. Placement was already suspended. This drill measured cancellation eligibility only. |
| Two pages of order and trade history on each of seven SDK fixtures | Each local mock returned 101 closed orders and 101 fills on one symbol. The two closed-order request frames were identical on every venue. Trade requests repeated on six venues. Only the Bitfinex end time moved forward by one millisecond. The mock sliced its own arrays. No request used a previous page to establish continuation. The OKX, HTX and XT closed-order fixtures also requested filled orders specifically. Canceled-order coverage needs separate proof. |
| Contradictory or differently shaped fill evidence | The pinned OKX parser's invented order and trade posted once. Adding only an `info` field on replay caused a hold with inventory preserved. A singular `fee` alone caused a hold. A conflicting `fee` alongside `fees`, a contradictory trade client ID or inconsistent order cost and average left the engine running. The independent trade amount, cost and balances in those cases were consistent. An incorrect execution cost and tied timestamps stopped posting. |

The recovery tests used the top-200 paper configuration on one invented
venue with accelerated setup. Each symbol had nonempty open, closed and
trade streams. The earlier withdrawal drill below started with a valid
cursor. Its successful 900 cancellations do not establish recovery after a
gap. The 15-second deadline and rate settings are local test values.

#### Regression evidence and next work

The seven-venue paced rerun selected 200 of 201 invented markets, opened
3,600 BUYs in 39.219 s from resume and finished with 407 executions and
200 aggregate SELLs after the outage and cancellation races. The first
300 orders split 42 or 43 per venue. The restored journal matched all
24,902,926 backed-up bytes. All 30 shutdown backups verified and matched
their source journal prefixes. The 789 live, 277 boundary and exchange,
and one native lifecycle tests passed with no skips. Ruff, formatting and
strict mypy passed. These results cover the working tree. The live package,
its tests and the example profiles were untracked at review time.

1. Prove that every admitted external ID supports lookup and cancellation.
   Isolate preflight failures so unaffected withdrawals can proceed with
   current ownership proof. Keep uncertain orders reserved.
2. Give emergency controls a path through long account reads. Make full
   recovery advance across bounded reads with explicit coverage and no
   placement authority from partial state. Exercise pagination, canceled
   orders, late fills and repeated or missing pages with offline responses.
3. Validate conflicting identifiers, costs and fees. Compare canonical
   execution facts across reads and retain original raw-binary evidence.
   Repeat the failure drills above before pursuing a first account trial.
4. Complete the guarded transport and market data path. Establish a
   reproducible release from the reviewed files. With separate authorization,
   verify one account's rules, fees, order identity, limits, reconciliation
   and recovery. Complete the observed 48-hour I8 soak and restore drill.
   I9 still requires explicit first-venue and allocation approval.

The run scripts, binary request frames and journals, reports, XML and
verification results are in
`/opt/grid-runs/launch-check-20261223-YJL4CXBi/`. The socket guard blocked
an import-time local capability check in the account probe. All probes
used local data. The application code and configuration were unchanged.

### Fair dispatch and incremental account checks — 2026-12-23

**Supervised paper mode only.** Build
`26fa6d78035d7000941203ef353b5ac1f279ee95082f7c2eb9f9777a90aedd4e`
uses fresh state directories with the existing raw-binary journal and backup
format. Preserve previous directories with their matching builds. No credentials,
exchange traffic, sandbox orders or deployment were involved.

The owner rotates through venue queues, prioritizing cancellations, then SELLs,
then BUYs. Each venue has a weighted pacing lock and a limit based on the
lifetime of the account and market evidence. Waiting for either a venue slot or
its request budget leaves global transport slots available. A wave still has
one durable attempt and a reconciliation barrier. Separate status counters
show queued placements, attempted commands and confirmed open orders.
`working_orders` continues to include local nonterminal orders.

During a wave the supervisor checks binary input while pacing and checks again
before placing. A stop takes precedence over data in the same packet. A new
market packet defers uninvoked placements, drains admitted calls and applies
the update outside the venue locks. The next send needs a fresh eligibility
check. All-book packets use parallel venue budgets and bounded owner writes.
Outstanding CCXT book or catalogue work blocks new placements while withdrawals
can proceed. A slow in-flight read or call can still delay the next wave.

Each complete invented venue tracks changes since its last accepted read.
Routine reads supply fresh balances, changed orders and new executions. The
writer checks the previous revision, exact posted quantities, identity, fees,
locks and chronology. Missing, rewritten or incomplete evidence, unknown replies,
reconnects and restarts require exhaustive recovery for the affected account.
A successfully inspected cancellation can still be pending. Its order remains
under observation until finality, and no replacement can overlap it. Cursors
are disposable and global placement authority remains suspended during an outage.
The mock still scans its local image for changed history and computes locks.
Only this finite source can prove that a stream is empty without a request.

#### Paced validation

The top-200 paper variant selected 200 of 201 invented markets. Each of the
seven accounts had one million invented USDT, 20 request units/s, weight two
for account pages and history, and weight one for orders and books. The
15-second read timeout, 30-second account age and 60-second book age were
unchanged. The producer refreshed all 201 books through binary packets about
every ten seconds with sequence backpressure.

| Offline observation | Result |
| --- | --- |
| Opening dispatch | The first 300 placements split 42 or 43 per venue. All 200 full grids reached the accounts in 39.596 s from resume, or 45.871 s including setup. All 3,600 BUYs were open. |
| Market input | Seven refresh packets arrived during the run. The oldest book observed at a wave or step sample was 16.647 s. A separate spread change after the first OKX BUY blocked all 17 further placements on the stale quote. |
| Outage and recovery | All 200 first BUY fills produced individual aggregate SELLs. HTX disconnected for the second BUY fills. Six available venues posted 171, placements stopped and the other 29 posted on full HTX recovery. Resuming required confirmation. |
| Cancellation races | All 200 original SELLs were canceled. Seven received a 0.25 fill during cancellation. With 407 total executions, 193 symbols held 2 units and seven held 1.75. Each had one open aggregate SELL. |
| Emergency withdrawal | After accelerated setup of 50 OKX symbols, 20 units/s applied to all subsequent reads and sends. All 900 cancels settled in 51.713 s. Zero orders remained working. Unchanged checks before and after withdrawal each used one balance request. |
| Verification | The paced backup restored and matched the original 24,940,037-byte journal prefix. The 900-order shutdown backup also verified byte for byte. |

A separate accelerated test with 4,346 synthetic markets selected 200 and
restored with the same financial outcome digest as the earlier settlement
run. The median of seven unchanged account checks was 98.994 ms, versus
328.990 ms in the prior run. This comparison includes host variation.
The rate-limited measurements above use elapsed wall time.

The fault drill completed 23 seven-venue rounds with 161 lost replies,
161 cancellation races, 23 outages, 23 verified restores and restarts, and
23 rejected corrupt copies. An early run exposed a repeated lookup for a
lost reply while cancellation was pending. The owner now retains validated
venue progress separately from cancellation finality. The original drill
passed unchanged. Contradictory remaining quantities of zero and 999 on an
unfilled one-unit order both stopped placements, as did a truncated delta
or a changed committed fee. A malformed submission reply raises uncertainty
and only independent account evidence can settle it.

The final local suites passed 789 live, 277 exchange and boundary, and one
native lifecycle test with zero skips. Ruff checks, formatting and strict
mypy passed. Focused regression coverage is in
`tests/live/test_paced_dispatch.py`. Scripts, reports, raw-binary state and
validation logs are under
`/opt/grid-runs/dispatch-200-20261223-hoNBAZR8/{verified,pass3}/`.
The socket guard blocked an import-time local IPv6 capability check in
the pressure and account probes. The paced and accelerated runs used the
same implementation digest as the final source tree.

These rates are example budgets. The mocks supply complete account images
and dated quotes. Actual venue limits, response latency, product rules,
private pagination and authenticated order handling still need validation.
The largest full recovery remains bounded by page and timeout limits and
will hold if coverage cannot be proved. The observed 48-hour soak and
separate live authorization remain open.

### Earlier launch readiness audit before fair dispatch — 2026-12-23

**Keep real trading disabled on all seven venues.** This review used build
`ef06fa0edb0ada9dfab32a35da2a1a9c0f62c7f225c2a1ba110b9ef1c3381615`.
The three attempts to select live mode, enable the live flag or do both were
refused. The supervised gateway requires an explicit `PaperAccount`. The pinned
CCXT 4.5.91 clients build and check requests up to interception before signing.
The supervisor consumes supplied market packets and independent synthetic
accounts. Adding credentials alone cannot create a live connection.

#### Results at the example request budget

The fast measurements below use 100,000 mock units/s per venue. This audit
used the example's 20 units/s and weight two for each account page. These
are local settings. Actual venue limits and response times are unknown.

| Offline check | Observed outcome |
| --- | --- |
| Initial BUY placement with one dated book per market | Of 201 invented markets, 200 were selected and 3,600 BUYs reserved. Only 832 reached the mock venues before the 60-second books expired and dispatch paused. |
| Distribution of placements | The first 300 went to BingX. The final totals were 522 on BingX and 310 on Bitfinex. The other five received none. There were 46 fully submitted grids and four orders on a 47th grid. All 2,768 unsent orders stayed queued. |
| Updated quote during a paced OKX grid | A valid binary packet widened the spread from 0.01% to 10% after the first BUY. All 17 remaining BUYs used the old quote before the packet was consumed. Supplying the wide quote before planning yielded zero placements. |
| Complete snapshots from the seven 200-market venue images | At 27–29 symbols per venue, the reads took 8.4–9.4 seconds per venue in parallel, before financial processing. |
| Growth in closed order history | With 29 active and 21 historical-only OKX symbols, 151 page calls were required. The 15-second read timed out. A diagnostic 22-second limit completed the same input in 15.37 seconds. |
| Emergency halt after account timeout | A separate 50-symbol OKX grid was loaded with accelerated pacing. Restricting reads to 20 units/s caused a timeout at 150 of 151 calls. The halt latched and queued 900 cancels. None qualified for dispatch without fresh ownership evidence. |

The opening run used the top-200 paper variant, one million invented USDT
per venue, a monotonic clock and no quote refresh. It ended at 72.34 seconds
including setup. The monitor's `working_orders` counted all 3,600 locally
nonterminal orders, including the queue. Only the venue image established
the 832 external mock orders. The separate quote test published a fresh
packet through `input.bin`. Urgent polling processes stop controls during
placement but leaves a normal market packet for a later poll.

The account reader currently requests balances and at least three streams
per symbol ever traded. Even empty streams cost a request. At the tested
weight and rate, 150 intervals already consume the entire 15-second timeout.
Closed symbols accumulate even with a constant active portfolio. Extending
the deadline alone would consume more of the 30-second account proof lifetime.

#### Reconciliation and market evidence

The engine stayed armed in paper mode when an open, unfilled one-unit BUY
reported `remaining` of zero or 999. The unified reader parses the field,
but the reconciliation plan computes the outstanding quantity from amount
and filled without checking a supplied remainder. The two probes repeated
with a fresh mock revision and preserved venue image. Changing order size,
removing an attempted order, tying fill timestamps, supplying an unsupported
fee token, dropping earlier fills, adding unexplained assets or changing a
committed fee all stopped placements. A missing client ID worked with an
existing exact exchange binding.

The previously recorded catalogue passed all 4,371 journal frame checks.
It contained 4,346 market observations, 4,312 after exclusions and zero
verified products. No symbols were selected. This describes historical
evidence only. The current supervisor has no continuous authenticated feed
or verified production product and account configuration.

#### Work before a first venue trial

1. Give changed market data and account events priority over queued BUYs.
   Recheck the latest applicable quote before sending. Schedule ready orders
   fairly across independent venue budgets, preserve full-grid funding, and
   expose queued, attempted and confirmed open counts separately.
2. Bound routine account reads using verified durable fill history, incremental
   pages and targeted order lookups. Require complete recovery after gaps.
   Preserve the fresh ownership requirement for cancellations. Prove withdrawal
   still progresses with growing closed history, throttling and outages.
3. Reject contradictory remaining quantities and exercise missing or incomplete
   evidence, late fills and cancel finality against the same account contract.
   Repeat the 200-market run with continuing market updates at realistic pacing.
4. Under separate authorization, validate one venue's actual spot account,
   product rules, client IDs, precision, fees, event ordering, rate limits,
   private pagination and recovery. The authenticated CCXT reader and guarded
   order transport still require implementation and validation. Complete the
   observed 48-hour I8 soak and restore drill. I9 requires explicit approval
   of one venue and its allocation before any real order.

The local rerun passed 775 Python live, 277 boundary and exchange, and one
native lifecycle test with zero skips. Ruff, formatting and strict mypy passed.
The scenarios above are additional diagnostic experiments. All 27 shutdown
backups verified and matched the original journal prefix byte for byte.
The socket guard blocked a local IPv6 capability check at urllib3 import.
No public or private exchange requests, credentials, sandbox orders, real
orders or deployment were involved. Code and runtime defaults are unchanged.
Reports, diagnostic scripts and binary evidence are under
`/opt/grid-runs/readiness-200-20261223-5bRBuR8R/`.

### Full-account reconciliation and settlement at 200 markets — 2026-12-23

**Offline paper only.** The supervised Python build
`ef06fa0edb0ada9dfab32a35da2a1a9c0f62c7f225c2a1ba110b9ef1c3381615`
uses version 3 allocation records inside the existing framed raw-binary journal.
Keep prior state with the matching prior build and start this version in a fresh
directory. The implementation hash check remains mandatory. The unsupervised
writer still emits version 2. No existing state or C++ profile was migrated.

Each complete venue snapshot passes ownership, order terms, locks, trade
chronology, settlement and balance checks independently. The owner hashes each
snapshot directly from its bytes during decoding. The paper SDK installs market
metadata for a roster together and still builds and checks every request. The
writer avoids constructing reports for unchanged zero-fill orders. Unspent BUY
reserves with the same denominator add as integers before the exact quantum check.

During the recovery hold, the sole writer can commit up to 256 preflighted
financial reports in one frame. New trades, final reports, cash, changed
allocations and command changes commit together. Each grouped fill runs through
the financial reducer once. A refusal poisons the owner until reopen. Earlier
complete groups remain durable. Isolated single fills retain the original
individual fill and report commits. The account proof and dispatch checks stay
separate. Unknown attempts and pending cancellations continue to block replacement.
The 16 MiB frame limit still applies. An oversized group fails closed.

In version 3 a null order, binding or fill row references the same position
in the preceding committed allocation. Replay refuses missing predecessors.
The disposable raw-binary index binds a canonical SHA-256 trade digest to its
scoped key, frame position, sequence and index slot. A fresh per-open keyed
checksum detects stale slots. The index is populated after journal sync and
rebuilt from verified frames on reopen. Repeated trades must match the full
receipt, including fees. The journal and lock guards still run. A known fill
can be checked without decoding every other order in the original transaction.

Two paired runs swapped CPU sets 0–7 and 8–15 against the frozen `7959534f`
build below. Each used 4,346 synthetic markets, seven separately funded venues,
one million invented USDT and 100,000 mock request units/s per venue. The
top-200 paper variant opened 3,600 BUYs. After the two fill waves there were
4,000 historical orders including 3,400 working orders, 400 trades and 200
active aggregate SELLs. Times are means of the two runs. Each run took seven
complete sync samples and 30 samples per tick workload. The timings include
local SDK interception with network sockets blocked.

| Work | Previous | Current |
| --- | ---: | ---: |
| Full account sync with 400 posted trades, median | 829.4 ms | 333.5 ms |
| Tick with 200 positions, median / p95 | 62.6 / 79.0 ms | 57.6 / 62.5 ms |
| 200 fills through 200 aggregate SELLs | 2.999 s | 1.421 s |
| 200 further fills through confirmed cancel and replacement | 5.684 s | 2.213 s |
| First wave journal growth / process fsync calls | 22.23 MB / 419 | 3.28 MB / 20 |
| Replacement wave journal growth / process fsync calls | 35.37 MB / 624 | 5.24 MB / 26 |

A separate instrumented pair isolated the writer's financial reductions and
durable commits after account preflight. Processing 200 fills took 762.2 ms
before and 154.8 ms after, with 400 journal syncs reduced to one. Processing
the next 200 fills and 200 terminal cancellations took 1,299.5 ms before and
350.2 ms after, with 600 syncs reduced to two. These component timings exclude
account reads, the subsequent account proof and dispatch. Device wait varies.

Independent journal traversal matched all 4,000 orders by binding and every
trade byte against the separate venue image in each paired run. All venue cash,
inventory, reserved funds and 4,346 allocation states matched across builds
after removing run-specific cycle and account IDs. A deterministic comparison
of 40,000 reservation and quantum calculations matched 13,899 values and
26,101 refusals. Local checks passed 775 Python live tests including C++
conformance, 277 exchange and boundary tests and one native lifecycle test,
with zero skips. Ruff, formatting and strict mypy passed.

An abrupt process exit after sync interrupted indexing at receipt 100 of 200
partial SELLs. Reopen and three repeat syncs proved exactly 600 unique trades
in three groups, with 1.75 units remaining on each selected market and no sends.
A separate exit before local posting recovered one partial SELL across three
outages. Emergency withdrawal canceled 2,907 orders while HTX was disconnected
and 493 after it returned. The 101-second seven-asset fault loop completed
54 restarts, 810 fills, 378 lost replies, 378 cancellation races, 54 verified
restores and 54 rejected corrupt copies. Backup receipts and source journal
prefixes matched for both optimized runs, the instrumented run and both exit
drills. Scripts, reports and binary evidence are under
`/opt/grid-runs/settlement-200-20261223-bbDniwus/final/`.
Exchange latency, private account evidence, observed soak and live activation
remain unverified.

### Supervised top-200 paper validation — 2026-12-23

**Keep private transport and real trading disabled.** The Python owner now
passes the five local regressions from the launch review below. The scale
profile in `research/paper_profile_top200.json` changes only the configuration
ID and `top_k` relative to the saved P12 strategy and plan. It has no research
result UID. The original P12 receipt and the zero-funded default stay intact.
For this scale test, point a separate paper configuration's `profile_path` at
that file. Use new state and workspace directories. Implementation hash
`7959534f5ad18edfc1d201bd3db43e3b55712e90b8bfde66bab40cf8dd1563ec`
is part of the binary restart binding. Preserve older builds with their state.

#### Rechecked failures

- All owned inventory needs current executable depth within the exit floor,
  current rules and a sellable quantity before admitting another BUY. The
  owner repeats the check at attempt and dispatch. A stale or shallow AAA
  book allowed zero BBB BUYs. A fresh deep book allowed all 18.
- The placement queue polls urgent binary controls while waiting for rate
  budget. With 126 planned BUYs on mock OKX at 20 units/s, the halt after
  the first placement latched in 7 ms. Only that order reached the venue.
  Its cancellation and reconciliation completed in 811 ms. In-flight calls
  retain ownership. Only a proven uninvoked command can be deferred.
- Missing HTX proof blocked new exposure. OKX still posted its fill and
  canceled its 17 remaining BUYs on emergency halt. Cancellation during a
  hold requires current independent ownership evidence on that venue.
- A review waits up to the lesser of 60 seconds and the book lifetime for
  the selected symbols' closes. A one-second delay retained all 18 orders.
  A late close after expiry triggers another review.
- A selected, flat grid can reserve again following confirmed withdrawal.
  The cancel-BUYs and resume drill returned from zero to 18 working BUYs.
  Unknown attempts, inventory and unresolved cancels retain their ownership.

#### Feed, matching and account boundary

The supervised input packet accepts a `ccxt` event with `venue`, optional
complete `catalogue`, and `books` and `ohlcv` maps keyed by unified symbol.
See `unified()` in `tests/live/test_readiness.py` for all seven examples.
Provide a fresh catalogue on startup. Continue publishing dated updates and
refreshes via the binary packet protocol below. The mock holds the latest
queued book per symbol. Monitor `pending_market_requests` and feed errors.
Each step polls venues concurrently with shared weighted venue pacing and
bounded turns. History is paged in groups of 100 from up to 8,000 supplied
rows per symbol. In-progress bars need a new observation after close.
The supervisor never refreshes timestamps from the wall clock. Books have
exact ordered bids and asks and a source timestamp in milliseconds. Up to
64 books share one durable input record. Replay applies them without
rewriting every resting order for every quote.

Rules cover tick and decimal precision, Bitfinex significant prices with
an eight-place cap, side-specific HTX size limits and API permission, price
and cost bounds, and Gate, HTX and XT price protection. A protected book
needs a separate `reference` with the correct `kind`, `price` and `timestamp`.
XT needs compatible filter origins and explicit mock protection evidence.
`rule_evidence` entries are keyed by raw ID and bound to venue, symbol,
raw ID, catalogue time and `invented=true`. Unsupported offsets, missing
minima, weaker evidence and unknown constraints cannot authorize orders.
The saved 4,371-frame archive still yielded zero verified products and
zero selections. It cannot certify a current catalogue.

Each timestamp supplies finite liquidity. Price then activation time and
venue order ID determine priority. Resting orders fill at their limit.
Marketable LIMITs consume displayed prices. Fills use distinct simulated
milliseconds per symbol. The simulation supports delayed activation and
cancellation, with cancellation winning an exact tie. The optional
`simulation` fields are `placement_delay_ms`, `cancel_delay_ms` and the
explicit synthetic `assumed_ask_size` for bid-only fixtures. Use two-sided
books for observed depth. Working book remnants and timers survive in the
separate binary venue image. The model assumes displayed liquidity is
available and does not estimate exchange queue position or slippage.

The guarded adapter exercises pinned CCXT 4.5.91 spot request builders for
books, hourly candles, balance, open and closed orders, personal trades,
single-order inspection, LIMIT placement and cancellation. Tests check
routes, symbol and order identities, precision and exact LIMIT terms. The
request interception precedes signing. Lower signing and transport methods
refuse calls. Only the finite mock supplies unified replies and exhaustive
history. A real authenticated session, private pagination, fee schedules,
venue-specific account modes and event-gap recovery remain unverified.
Additional invented venue IDs use the generic mock without SDK certification.

#### Runtime measurements and recovery

Two paired runs exchanged CPU sets 0–7 and 8–15 on a shared server.
Each used 4,346 invented markets, seven separately funded accounts, one
million invented USDT per venue and 100,000 mock request units/s per venue.
An earlier drill with a frozen test clock ran beyond the 30-second
proof lifetime and correctly stopped. The paired runs advance the clock
monotonically and retain the original freshness limits. The comparison build
`e45c66c816eb603c8826f58ce835a7935e3d4183add56c11936f979f85fd1eba`
already included the safety and feed changes. Times below average the two
measurements for each build. Tick medians and p95 use 30 samples per run.
These are end-to-end local measurements with no exchange latency.

| Work at 200 selected markets | Before | Current |
| --- | ---: | ---: |
| First review and 3,600 BUYs with reconciliation | 12.900 s | 5.458 s |
| Unfilled grid tick, median / p95 | 62.0 / 74.2 ms | 60.1 / 75.8 ms |
| 200 automatic fills and 200 aggregate SELLs | 4.212 s | 3.124 s |
| Tick with 200 positions, median / p95 | 80.0 / 89.0 ms | 70.6 / 82.8 ms |
| 200 further fills and 200 confirmed SELL replacements | 6.808 s | 5.930 s |

The unfilled-grid tail rose slightly. No sub-millisecond or exchange latency
claim is warranted. The owner still verifies full financial evidence.
Supervised attempts can group up to 1,024 commands when configured request
budgets allow, with a 256-command floor on the batch **cap**. Actual send
concurrency remains bounded at 256 overall and 64 per venue. The example
20-unit budget and 30-second account proof give a cap of 300 for unit-weight
orders. The scale benchmark used four complete account synchronizations
to open the grids, down from 15. An isolated 4,096-command experiment
saturated the owner's queue. That setting was discarded. Send checks now
coalesce behind one pending owner check. The owner indexes pending commands,
shares a mark proof within one exclusive call, and decrements available
funds as it builds each private candidate grid. No cross-venue cash is shared.

A 152.9-second fault loop used the top-200 profile with seven active assets
per round. Across 36 rounds and 1,152 steps it exercised 4,788 placements,
4,788 cancellations, 540 fills, 252 lost replies, 252 cancellation races,
36 outages and recoveries, 36 verified byte-matching restores and 36 refused
corrupted copies. Restore bytes were compared to the source prefix at the
receipt length. The source appends its backup audit entry after copying.

A separate process-exit drill restored a verified top-200 backup with
3,400 open orders after both BUY fill waves. A child disconnected HTX,
recorded a partial OKX SELL in the independent venue image and exited with
code 81 before financial posting. The replacement owner posted that fill
once and retained the correct quantities through three more outages.
Emergency withdrawal canceled 2,907 reachable orders, then the remaining
493 on HTX after reconnection. It placed zero orders and finished halted
with a verified 196,051,008-byte backup. See `crash200/report.json`.

Local checks passed 765 live tests, 277 boundary and exchange tests, and the
retained native execution test with zero skips. This includes offline C++
ranking comparisons at 200 with venue seats enabled and disabled. Ruff,
formatting and strict mypy passed on 61 files. The CLI shutdown and restart
drill stayed paused and reconciled. A separate pass verified 14 backup
receipts and compared their complete journals byte for byte against the
corresponding source prefixes. Evidence and scripts are under
`/opt/grid-runs/supervision-20261223-eHvExO1l/` in `pass2`, `final`, `faults`,
`base-0-7-short`, `base-8-15`, `new-8-15-short` and `new-0-7`.
No public or private exchange access, credential discovery, sandbox orders,
deployment or activation was performed. The observed 48-hour I8 soak and
separately approved I9 first-venue trial remain open.

### Launch readiness recheck — 2026-12-22

**Keep all seven venues in paper mode.** Adding API keys would leave both
engineering and acceptance work outstanding. The checks below used the
unchanged supervised build `8a601cadbd230e6b5674071c8152340a2ecccfe6d8b0e0577c6d45dfd98133b4`
and P12. This review changed no runtime code. The additional drills exposed
gaps outside the original passing suite. They supersede any inference of
operational readiness from those results.

#### Reproduced before account access

| Priority | Offline observation | Required check before a canary |
| --- | --- | --- |
| P0 | On mock OKX, AAA held one unit. A 61-second-old book exceeded the 60-second limit. The owner reported unavailable valuation and still placed all 18 BUYs for BBB. Fresh depth of only 0.01 unit reproduced the same outcome. A fresh, deep control also placed 18. | Gate new BUYs on complete current portfolio valuation at admission and at the send slot. Preserve risk-reducing actions. See PRD acceptance item 9. |
| P0 | With one mock OKX venue and seven grids, a confirmed halt was published after the first placement. At the example budget of 20 units/s, all 126 BUYs reached the mock before the next control poll. The halt latched after 6.875 s. All orders were canceled and reconciled after 13.868 s. | Service urgent controls during throttled batches. Revoke unsent placements and retain ownership of every invocation. Test with the normal venue budget. |
| P0 | Disconnecting mock HTX blocked posting a confirmed mock OKX fill. A subsequent emergency halt queued cancellations but left 17 BUYs open on reachable OKX. Reconnecting HTX allowed the fill to post and all 35 resting BUYs to cancel. | Keep new exposure blocked on incomplete evidence. Prove independent reconciliation and cancellation of identified orders on reachable venues during an outage. |
| P1 | An hourly close arriving one second after review caused all 18 BUYs to be withdrawn. At the following review the market was selected again with zero orders and no alert. The on-time control retained 18. An explicit cancel-BUYs then resume also left the empty market selected with zero orders. | Distinguish pending history from deselection. After final reconciliation, ensure a flat selected market can reserve a new complete grid or reports why it must wait. |

The supervisor reads controls between steps. The halt drill used its actual
binary input, poll and step methods back to back, without an added polling
sleep. It measured local scheduling with invented accounts and no network
latency. Account snapshots currently succeed or fail as a group in
`OfflineBatchGateway._synchronize`. The review records the epoch before
selection and the order planner checks `sweep_full_grid_placed` before
building another grid. The observed failures are recorded for regression
work and remain open.

#### Evidence still needed

The pinned CCXT 4.5.91 placement builder uses synthetic precision and
intercepts the request before signing. The supervised gateway admits only
`PaperAccount`. A unified book move alone does not simulate fills. Moving
the ask to 80.01 left five BUYs priced above it with zero trades until an
execution would be supplied. The order tests establish behavior for
injected executions. They cannot establish real fills, slippage or fees.
An in-memory live configuration was refused. No credential discovery,
exchange calls, real or sandbox orders, or service activation took place.

The archived catalogue replay verified 4,371 frames and loaded 4,346 market
observations. After exclusions 4,312 remained, 813 had usable mapped rules
in that archive, all on KuCoin, and none had verified product status.
No symbol was selected. These counts describe the saved sample only.
The public collector is separate from the continuous supervisor. Before
the first venue trial, connect and verify current market evidence, account
reads, order and trade history, submission, cancel finality, authenticated
events and gap recovery. Confirm the venue-specific limits, fees and
funding. Complete the observed 48-hour I8 soak, including restart, outage,
drift and restore checks. I9 requires separate approval for one venue and
an explicit allocation.

The rerun passed 742 live, 277 exchange and boundary, and one retained native
test with zero skips. Ruff, formatting and strict mypy passed on 58 files.
Ten shutdown backups passed receipt verification and matched the source
journal prefixes. The independent scenarios are diagnostic reproductions,
separate from the 1,020 passing tests. Local reports, scripts, journals and
checksums are under `/opt/grid-runs/readiness-recheck-20261222-dkiy1USX/`.
See `probes/results.json`, `urgent/report.json`, `breakdown.json`,
`archive/report.json` and `verified.json`.

### Supervised paper trading and recovery — 2026-12-22

**Real trading remains disabled.** The offline P0 and P1 work uses one Python
financial owner and the selected C++ P12 configuration
`a9ec5f1be419a1daa8d8828edcba6255`. The supervised implementation digest is
`8a601cadbd230e6b5674071c8152340a2ecccfe6d8b0e0577c6d45dfd98133b4`.
It binds the Python strategy, execution, storage, supervisor, paper accounts,
reconciliation, CCXT builder guards, unified private readers and market bridge.
Earlier dated results below describe earlier builds. No credentials, private
account access, public requests, signing, sandbox orders, exchange orders,
installation or deployment were used for this work.

#### Run the supervised owner

Use a fresh state directory and a private, single-writer workspace. Keep the
workspace paired with its original state. The example allocates zero to each
venue. For a funded drill use a separate config with invented accounts and
explicit invented allocations. Preserve the P12 profile path. All example
request weights, rates, fees, timeouts and price bounds are mock policy choices.
The legacy finite paper gateway remains available with its original configuration.

```bash
.venv/bin/gridctl live --state /absolute/new-state \
  --config research/python_supervised.example.json supervise \
  --workspace /absolute/new-workspace --interval-ms 1000 --cycles 3
```

Omit `--cycles` to keep polling. The supervisor starts paused and reads only
local invented facts. Its `monitor.bin` contains a new session ID on every
start, acknowledged input sequence, heartbeat time, disk space, per-venue
request counters, verified backup location and timestamp, alerts, owner totals,
outstanding commands and selected, retired, held or funded allocations. A
stopped or stale heartbeat requires investigation. The full market roster
remains available through owner status. An external monitor must separately
check for a missing heartbeat. No notification service is installed.

Use `grid.live.store.read_snapshot(workspace, "monitor.bin")` and
`grid.live.store.publish(workspace, "input.bin", packet)` with an absolute
`Path`. A single local producer supplies the monitor's `session`, the next
`sequence` starting at 1, an optional list of `events` and an optional
`control`. Wait for `input_sequence` in the monitor before replacing that
packet. Old session inputs and previously consumed packets are ignored.
A gap stops processing. Publish complete files atomically. Keep the binary
codec's 16 MiB record limit per packet, account image or journal frame.
The workspace is trusted local test input. Never put secrets in it.

- `catalogue` supplies one complete mock load-markets response with `venue`,
  `observed_ms`, `complete=True`, `precision_mode`, unified `markets` and
  explicitly invented `verified_spot_ids`. Filtering requires active unleveraged
  spot USDT products and representable constraints. Missing product evidence,
  compound rules or unsupported precision keep a symbol out of selection.
  Changes during exposure retire that market and withdraw working orders,
  preserving inventory. Direct `market` events support normalized test fixtures.
- `history` accepts `local` verified raw-file jobs in the existing
  `import-history-batch` format, followed by `pages` of mocked unified OHLCV.
  Local jobs run in groups of at most 64 with bounded spawned readers. Pages
  have `market`, `observed_ms` and at most 1,000 `rows` each. Venues can
  advance concurrently. Supply pages for every eligible market. The harness
  performs no network backfill. A supervised review requires a close at the
  configured review frame and the C++ profile's feature flags. Missing history
  waits. Send subsequent `ohlcv` pages and `book` events with exact string
  `bid`, `ask`, descending `bids` price/size pairs, `market` and `observed_ms`.
  The supervisor never refreshes an old source timestamp on its own.
- `match` takes `venue`, internal `client_id` and `execution` containing an
  advancing `timestamp` in milliseconds and optional exact string `amount`,
  `price` and `fee_cost`. The mock venue owns its own orders, executions and
  balances. `disconnect`, `reconnect`, `throttle` with `retry_after_ms` and
  `cancel_final` support drills. Tests also inject fills during placement or
  cancellation, delayed cancellation and lost replies directly on the mock.
- Controls take `action`, `actor`, `reason` and explicit `confirmed=True`.
  `pause_buys` suspends new BUYs. `cancel_buys` also withdraws pending BUYs.
  `pause` blocks new placements while reconciliation and eligible cancels
  continue. `retire` takes a `market`. `emergency_halt` blocks placements and
  withdraws known working BUYs and SELLs. It never market-sells inventory.
  `resume` requires fresh complete account proof and resolved cancellations.
  `backup` requests another verified copy. `shutdown`, SIGINT and SIGTERM
  drain admitted work, pause, back up and close. Pausing or shutting down
  leaves resting orders owned. For a withdrawal drill use emergency halt,
  inspect cancellations and reconcile before shutdown.

#### Execution and safety checks

The owner reserves all eligible BUY levels plus fees independently per venue.
A required out-of-band level blocks the grid. Market price limits survive the
unified mapper, cost cache key, sizing and dispatch checks. The owner checks
the monotonic elapsed time at admission and again after waiting for a send slot.
A stalled tick cannot renew an old book. Venue budgets share weighted pacing
across market, history, book, account, placement and cancellation operations.
A cooldown delays queued work on that venue. The example uses 20 units/s per
venue with double weight on history and account reads. These values have no
authority over an actual exchange.

For the seven named mock venues, the pinned CCXT 4.5.91 LIMIT builder runs on
a disposable client. Its request is intercepted before signing and transport.
The code compares exact fields, price, size and client identity before committing
a batch of attempts. The mock checks Gate's `t-` prefix and uses a local decimal
text conversion for BingX. Original SDK audit controls and negative findings
remain intact. Additional invented venue IDs use the generic unified mock.
Cancellation and private replies are simulated. No live endpoint semantics,
account mode, filters, credentials or exchange ID round trips are certified.

One writer records attempts before transport. A timed-out invocation stays
owned. A fresh independent account snapshot must establish its outcome.
If the gateway proves it never invoked a waiting command, it durably records
that fact, preserves reservations and pauses. Absence from history cannot
provide this proof. On a lost first reply with one send slot, only one BUY
reached the mock. The other 17 remained reserved and queued. An explicit
resume after reconciliation completed the grid without repeating that BUY.

Account reads page balances, open orders, closed orders and trades at a stable
mock revision. Check free, frozen and total funds, exact scoped IDs, immutable
terms, fee settlements and cumulative quantities against independent evidence.
Distinct advancing execution timestamps establish order per market. Duplicate
or tied new executions, identity changes, drift, unsupported fees and missing
coverage block placements. A confirmed late fill counts even while a cancel
remains unresolved. Only final cancellation and its fills permit a replacement.
One aggregate TP SELL covers sellable confirmed inventory. Per-venue BASE or
QUOTE fee policies override the common paper fee rules. An actual excess is
posted and held for investigation.

Portfolio TP uses executable bid depth and cost of fees. Insufficient depth,
dust, stale evidence and missing valuation block unsafe exits. The marginal
executable price determines the exit LIMIT. A latched price floor, deadline
and replacement count constrain the exit, including a venue-to-global takeover.
The example permits 2% deviation and 120 seconds. At expiry the running owner
withdraws remaining orders and reports a hold with residual inventory visible.

#### Recovery drill

1. Stop the writer. Preserve the original journal, independent `venue.bin`,
   input, monitor, failed jobs and partial files. Resolve the incident using
   the matching configuration and implementation. Never remove a lock or
   discard an order because a response was lost.
2. Verify the selected backup and restore into a new exclusive state directory.
   The restore command verifies both the source and the copied chain and
   receipt. It cannot activate an account.

```bash
.venv/bin/gridctl live --state /absolute/stopped-state \
  --config research/python_supervised.example.json verify-backup /absolute/backup
.venv/bin/gridctl live --state /absolute/fresh-copy \
  --config research/python_supervised.example.json restore /absolute/backup
```

3. Inspect the restored status. Start the supervisor with the same workspace
   and current independent mock truth. The financial backup cannot substitute
   for that truth. A missing, stale or contradictory venue image blocks
   recovery. Compare all balances, orders, trades, reservations, inventory
   and cycle state. Refresh market evidence. Resume only after explicit review.
4. Before changing software, preserve the matching sources, dependencies,
   config and verified backup. Rehearse restore under the originating build.
   A different implementation digest cannot reopen the old journal. Retain
   the prior build for recovery. Start a new isolated invented run for the
   changed build. Cross-version migration of funded orders remains unapproved.

#### Local verification

On the bound working tree, 742 Python live tests, 277 exchange and boundary
tests and one retained native execution test passed with no skips. This
includes 29 supervision cases, the retained C++ conformance checks and the
original guarded CCXT audit with its expected negative fixtures. Ruff,
formatting and strict mypy passed for 58 files. Fault tests cover a crash
after a durable fill, a send slot revoked by stale data, a lost acknowledgement
with waiting siblings, open cancellation followed by a late partial fill,
frozen balance drift, missing trades, fee excess, price bounds, stale pages,
mixed verified files and backfill, disconnect and restart. A seven-venue
fixture exercised 126 BUYs, seven initial SELLs, further partial fills,
seven cancellations with late fills and seven replacement SELLs.

| Offline workload | Observed result |
| --- | --- |
| Seven synthetic venue catalogues, 4,346 distinct markets with invented rules, three hourly bars and book depth each | All scanned, top 40 selected, 720 BUYs posted, 40 aggregate SELLs after 40 confirmed first fills |
| Initial synthetic inputs and first review | 12.27 s input preparation and admission, 2.32 s first review plus placements |
| 30 unchanged supervised steps | 30.14 ms median and 37.38 ms p95 including monitoring |
| One supervised step for 40 BUY fills and 40 SELLs | 606.34 ms including account reconciliation and durable state |
| Restored wide backup | 13,173 records, 54,862,986 bytes, identical cash, cycles, inventory and working-order count, paused and reconciled |
| CLI subprocess | SIGTERM exited 0, verified 23-record copy, restored in a new directory, ignored old session input, stayed paused |
| Archived market observations from the verified 4,371-frame native backup | 4,346 inputs, 34 excluded, 4,312 retained, zero verified products, zero selected |

The wide fixture assigned 250,000 invented USDT to each venue and raised
each mock budget to 100,000 units/s. The loop used a fixed event clock and
ran alongside regression tests. These are local elapsed measurements from
one run. Real exchange throughput and queue latency remain unknown. The
archived catalogue was a separate zero-funded, market-only replay. It supplied
no new product evidence. Neither workload establishes seven-venue acceptance.

The local evidence root is
`/opt/grid-runs/paper-integration-20261222-xRCoYdSP/final/`.
`test-*.xml`, `test-static.log`, `wide/report.json`, `cli-drill/report.json`,
`catalogue/report.json`, `sources.tar.gz` and `verified.json` retain the
checks, selected source snapshot, receipts and hashes. The wide and CLI
workspaces contain the raw binary journals and independent venue images.
All ten published drill backups passed another chain and receipt check and
matched an exact prefix of the originating or restored journal. Flipping
one byte in a separate disposable copy made restore refuse it with a journal
checksum mismatch before creating the destination.

The existing account capability checks, observed 48-hour soak, I8/I9 review,
explicit funding authorization and deployment approval remain open.

### Earlier readiness audit before supervision — 2026-12-22

**Hold real trading on all seven venues.** The Python owner can run finite paper
scenarios. Adding credentials would still leave three independent blocks.
`grid.live.config.validate_configuration` requires disabled paper mode,
`OfflineBatchGateway` requires an exact `SyntheticAccount` per venue, and
`Runtime._reconcile` requires complete synthetic evidence. The public CCXT
client permits public GETs only. The CLI opens an owner for a single operation
and closes it. The existing SQLite supervisor does not run this binary owner.
This audit changed no trading code, configuration, permissions or account state.

#### What ran offline

The implementation digest was
`3672db7c4720ad48d2bfafaeef0d526f4982fe2bd585639abb8555d07e45aea7`.
The retained C++ source, instrument policy, token calendar and build receipts
matched the working files and binaries used for conformance. With that reference
enabled, 713 live tests, 277 exchange and boundary tests and one retained native
execution test passed with no skips. The P12 receipt and source hashes were
checked. Tests cover isolated venue funding, all-or-wait BUY grids, fills,
aggregate SELL replacement, TP cycles, crash recovery and verified backups.
The new audit rechecked the 309-record backup containing 256 unknown outcomes
against the source journal prefix. Ruff, formatting and strict mypy passed.
These results describe the local working tree, which differs from Git HEAD.

**Two reproducible blockers in the paper integration** need regression tests
and fixes before any live sender is connected.

1. In an invented active DEMO/USDT market, the unified mapper retained a
   95–110 price band. `grid.native.connection.market_observation` dropped it,
   returned `ready` with `product_verified=False`, and `grid.live.config.Rules`
   had no price bounds. P12 queued 16 of 18 BUYs below 95. The owner allowed
   a send check at 41.81. Reject the complete grid when required constraints
   cannot be represented or any required level is invalid.
2. With a 25 ms book age limit, an in-range BUY at 100 still passed after
   100 ms elapsed with no tick. Advancing the event clock made it fail.
   Replay deliberately follows event time. A continuous trading driver needs
   a fresh send-time clock and a stalled-feed check after any queue wait.

**CCXT 4.5.91** ran without signing or network access. The fixed 91-case
request audit exited 1 as expected, with 83 intercepted POSTs, two intercepted
account-discovery GETs and six builder refusals. Negative findings are part
of the regression suite. The separate BingX text diagnostic passed all 12
candidate cases alongside 12 controls. It remains isolated from execution.

A further socket-disabled diagnostic passed the Python owner's actual 27-character
client IDs, amounts and prices from seven invented P12 grids into the SDK builders.
Each venue supplied 18 BUYs and one aggregate SELL after an invented confirmed
fill. All 133 requests stopped before signing. Gate prepended `t-` to all
19 IDs. The owner's first binding requires literal identity. BingX emitted
16 of 19 prices as floats. A separate large fractional fixture changed
`123456789.12345677` to `123456789.12345678`. Other venues preserved the
tested price, amount and ID fields in this sample. No result certifies an
account mode, a venue ID round trip, settlement, cancellation or rate limits.

#### Recorded catalogue replay

The original December 19 backup was copied and verified against its recorded
4,371-frame receipt. Only market, bar, book and rank inputs were replayed
into a fresh zero-funded Python owner at the original event time. Direct
input of the native bar record failed the exact integer check. The offline
adapter converted 720 nonnegative signed integer tags to ordinary Python
integers without changing their values. The original journal was preserved.
This was a replay of previously mapped observations, with no fresh CCXT
catalogue fetch or migration of native financial state.

| Outcome under current Python P12 filters | Count |
| --- | ---: |
| Recorded candidate markets | 4,346 |
| Excluded as leveraged funds | 34 |
| Retained with insufficient recorded market rules | 3,499 |
| Rules available, awaiting ranking history | 812 |
| Selected in the paused preview | 1 |

The saved collection sampled one eligible history and book. The selected
KuCoin 0G/USDT bid and ask of 0.0700 and 0.0731 implied a 4.43% spread,
above the example's 2% BUY cap. No command was created. The new binary
backup verified, and reopening reproduced the paused state under recovery
hold. This sample measures gaps in recorded inputs, not current listings.

#### Shortest path to a controlled first venue

1. Preserve complete executable rules and product evidence. Enforce freshness
   at dispatch, verify full-grid funding against account-specific fees, and
   test exact venue ID and numeric round trips with intercepted responses.
2. Connect one continuous Python paper owner to a programmable mock behind
   the CCXT boundary. Feed every eligible market's history independently of
   the sample collector. Exercise realistic balances, private events, fills
   on initial acknowledgement, ambiguous time ordering, late fills during
   cancellation, rate limiting, outage recovery and bounded REST catch-up.
   The current batch gateway handles only zero-fill acknowledgements. The
   owner requires distinct advancing trade timestamps per market and explicit
   fees. Unresolved orders must remain owned without a blind retry.
3. Implement the account adapter, feed supervision, endpoint budgets and
   operator controls for the binary owner. Pause currently blocks every
   dispatch including cancellation. Test independent buy suspension, supervised
   cancellation and restart arming. Require executable depth for liquidation
   estimates, explicit exit time and price bounds, dust handling, rule-change
   retirement, alerting and recovery across software upgrades. Synthetic
   concurrency limits cannot serve as venue budgets.
4. Under separate authorization, validate one actual account and its venue
   capabilities. Complete the [I8 and I9 gates](ITERATIONS_AND_ACCEPTANCE_FINAL.md)
   including an observed 48-hour soak, disconnect and restart drills, restore
   and zero unexplained drift. The [earlier OKX hour](I8-PAPER-EVIDENCE.md)
   ran the previous stack with zero orders and fills. Any small first-venue
   canary requires explicit approval for the account and allocation.

Local evidence is in `/opt/grid-runs/readiness-20261222-5JyYvWKx/`.
`verified.json` lists the checks and artifact hashes. `owner-builders.bin`
preserves the 133 captured requests. `probe-results.json`,
`clock-control-results.json` and `replay-report.json` record the focused probes.
The source backup, fresh replay, typed-input refusal and test journals remain
separate. No credentials, external requests, sandbox orders, real orders,
deployment or live activation were involved.

### Wider offline batches and parallel valuation — 2026-12-22

The Python implementation measured in this earlier section was
`3672db7c4720ad48d2bfafaeef0d526f4982fe2bd585639abb8555d07e45aea7`.
Keep older paper directories paired with their original implementation hashes.
Use a fresh directory for the new owner. C++ research and the P12 settings are
unchanged. All workloads below use invented accounts and local binary journals.

#### Order latency

`OfflineBatchGateway` now defaults to 256 asynchronous sends in total, at most
64 per venue, and at most 256 commands per batch. These are the tested upper
bounds. Callers can lower each limit independently. Dispatch starts with the
supplied IDs and never waits to fill a batch. Larger lists must be split by the
caller, preserving order. These limits apply only to synthetic accounts. They
provide no evidence of real venue permissions, rate limits or network latency.

| Seven invented venues, complete dispatch | Previous 8 / 2 / 64 | Current 256 / 64 / 256 | Journal syncs |
| --- | ---: | ---: | ---: |
| 126 BUYs, immediate replies | 49.89 ms | 37.56 ms | 4 → 2 |
| 126 BUYs, 10 ms per reply | 235.89 ms | 48.63 ms | 4 → 2 |
| 720 BUYs, 10 ms per reply | 3,589.99 ms | 314.52 ms | 24 → 6 |

The table gives medians of alternating comparisons of the original and final
defaults. The delayed 126-order trial was extended from three to nine pairs
after two slow baseline observations (411 and 1,191 ms). All samples remain.
The other rows have three pairs each. Timings include owner checks, durable
attempts, concurrent synthetic replies and durable OPEN acknowledgements.
Receipts and normalized financial snapshots matched across all 30 runs.
Normalization covers run, account, implementation and binding identities and
the expected sequence-count difference. Each journal verified. For 126 orders
the journal grew by 326,455 bytes versus 362,538 previously. For 720 orders
it grew by 1,923,453 bytes versus 2,215,596. The delayed runs reached 126
and 192 concurrent sends respectively with the original command ordering.

Batch size affects first-send latency. In the delayed 126-order comparison,
the first send moved from 7.00 to 11.77 ms. For 720 orders it moved from
7.35 to 23.44 ms. A separate three-repeat screen at 256 global and 64 venue
slots compared batch sizes 256, 512 and 768. First-send medians were 22.9,
43.4 and 106.5 ms and completion medians were 309.6, 298.9 and 318.5 ms.
The 256 cap limits first-send delay and the number of attempts requiring
reconciliation after interruption. Shorter batches remain useful for urgent
work. More slots cannot overlap the remaining serial checks and binary encoding.
An instrumented immediate 126-order run made three owner requests, two durable
appends, 252 dispatch checks and 252 reducer calls. The second dispatch check
protects against changes while a command waits for a slot.

One writer still commits all attempts before any send, rechecks each available
slot group and posts only eligible zero-fill OPEN reports together. Fills,
cancellations and unknown submissions retain their individual handling.
The ordinary owner queue limit stays at 64. Up to 256 additional outcomes can
queue so one failing wave can record uncertainty even with ordinary work queued.
An unknown receipt skips constructing the full status list after commit.
An owner failure still stops waiting sends and leaves durable attempts held
for reconciliation. The 16 MiB record limit and history limits are unchanged.
Close the gateway before its owner. Wider batches can leave more unresolved
attempts after a crash, including commands that never reached transport.

#### Runtime arithmetic and worker measurements

The intermediate implementation
`8dd1909b9edc9459a30d891c8ef7ea05ac15563187de080ee9b983e02bf81ea7`
isolated financial processing changes with the earlier gateway limits.
One working-order scan serves reconciliation and funding in owner evaluation.
Exact rational rounding uses integer quotient and remainder. Base and quote
fees skip division by one. The committed snapshot copy handles plain wire
containers directly and falls back to standard deep copying for other types.
In an exclusive zero-fill OPEN group, the owner skips repeated portfolio
valuation only once no exit needs work and increased certainty cannot trigger
a TP. A pending threshold is rechecked as acknowledgements clear uncertainty.
The proof expires at group end. In a separate 126-order run with seven owned
positions, portfolio scans fell from 126 to two and marks from 882 to 14.
All 126 funding checks remained.

Up to eight spawned read-only workers, bounded by CPU affinity, now handle
large independent grid costs and warm portfolio valuation. Workers round each
position's fees before returning venue cash, principal, gross value and fees.
The owner retains funding decisions, book freshness, certainty, cycle baselines
and all writes. Small valuations stay inline. The warm path requires at least
256 fresh marks, or 40 for a positive base fee.

| Offline component or flow | Previous | Intermediate |
| --- | ---: | ---: |
| 119 BUYs and seven aggregate SELLs, immediate replies | 98.08 ms | 56.63 ms |
| Warm scheduled review of 4,346 distinct markets, top 40 | 397.47 ms | 293.16 ms |
| Warm valuation of 1,000 positions on seven venues | 14.86 ms | 10.18 ms |
| Warm valuation of 512 positions on 64 venues | 9.12 ms | 6.49 ms |
| Unchanged tick in a 4,346-market flow, per tick over 20 | 16.64 ms | 14.58 ms |
| Full 4,346-market mixed flow | 1.785 s | 1.497 s |

The two scheduled-review pairs matched selection, terms, venue funds and
durability. Total parent and worker CPU over four reviews including pool
creation rose from 7.07 to 9.73 seconds. The isolated valuation pairs used
seeded positions. A short 40-position base-fee trial slowed from 1.77 to
2.44 ms. Four longer pairs with 250 samples per member measured 1.79 to
1.57 ms. The mixed flow included fills, aggregate SELL changes, uncertainty,
reconciliation and TP completion. Stage snapshots, history, journal sizes
and sync counts matched in two wide and three 40-market pairs. Shared-device
variation was substantial. The wide cancellation stage rose from 249 to
300 ms while its sync time rose from about 5 to 82 ms. These finite samples
do not establish sustained tail latency or live acceptance.

The local evidence directory is
`/opt/grid-runs/runtime-hotpath-20261222-vJopNfO3/`. It includes frozen
sources, binary states, profiles, the 54,000-case arithmetic comparison,
`sweep.json`, `ceiling.json`, `latency.json`, `defaults-extended.json`,
`review-report.json`, `valuation-report.json` and `normal-report.json`.
`completion.json` records source and reference hashes and local validation.
The independent suites ran with `xargs -P4`. All 713 Python live tests, 277
boundary tests and one retained native execution test passed with zero skips.
Ruff, formatting and strict mypy passed on 53 files after a formatting rerun.
The four wide-batch tests also passed separately. They cover a full queue of
64 ordinary calls plus 256 unknown outcomes, sync-before-send and restart
ownership. A separate 256-command failure test verified the backup receipt,
the exact source journal prefix and the subsequent backup audit record, then
reopened the backup with funds and uncertainty intact under recovery hold.

### Adjacent OPEN reservation and shared valuation totals — 2026-12-22

The preceding Python implementation is
`d053bd4ed26ab00f3e4aab7e91e94bc785121f8fb34261edb094e4b99878bb0f`.
Within an exclusive complete zero-fill OPEN group, the next report for the same
allocation can reuse the exact reserve from the immediately preceding evaluation.
The first report computes the reserve. Allocation or state changes, local
cancellation, portfolio exit work and the end of the group discard the proof.
The checked evaluation still validates current funds and fee currencies. Its
uncertainty scan now passes working order references to the funding calculation.
The public reducer and standalone reservation calls retain their normal validation.

Portfolio valuation accumulates common values once per venue and folds venue
totals into the global scope. Venue and global realized-PnL baselines stay separate,
and positions already in a venue exit still contribute only to global valuation.
The existing four spawned workers handle larger batches of fresh marks and return
exact subtotals. Small valuations remain inline. A separate prototype sharing fee
objects gave smaller mixed incremental gains and was excluded.

The binary encoder calls its existing bounded text cache directly for dictionary
keys and known plain string values. A differential screen matches bytes, refusal
behavior and cache observations across 57,368 cases. Reusing already-encoded bytes
to detach ledger snapshots was more than twice as slow as copying and was excluded.

| Offline workload | Median elapsed before | Median elapsed after |
| --- | ---: | ---: |
| 126 orders with immediate synthetic replies | 62.15 ms | 54.90 ms |
| 126 orders with 10 ms synthetic replies | 258.85 ms | 242.97 ms |
| Inline valuation, 40 positions with quote fees | 1.117 ms | 1.004 ms |
| Warm valuation, 40 positions with base fees | 2.059 ms | 2.080 ms |
| Warm valuation, 512 positions across 64 venues | 12.471 ms | 11.392 ms |
| Warm valuation, 1,000 positions across seven venues | 17.241 ms | 15.812 ms |

The five alternating pairs per delay match complete normalized financial state,
four records and fsyncs, and 362,538 journal bytes. Separate profiles show full
reservation scans falling from 126 to 8, with 126 funding checks and 252 transitions
in both. Terminal checks fall from 8,192 to 3,800. Instrumented and uninstrumented
measurements are kept separately. Encoding and snapshot copying still limit the
complete batch latency.

The valuation comparisons use two alternating pairs per workload and compare
exact cash, value, fees, principal, completeness and certainty by scope. They use
seeded synthetic lots, different realized-PnL baselines and a warm pool for
eligible workloads. The 40-position base-fee case is effectively flat.

In the mixed flow, the 4,346-market median elapsed total falls from 2.791 to 2.467
seconds over two pairs. Total CPU falls from 1.953 to 1.812 seconds. Actual fsync
waits range from 64 to 1,635 ms across the four members. The wide seed BUY-fill
stage rises from 284 to 859 ms while its fsync wait rises from 13 to 600 ms and
CPU falls from 273 to 260 ms. The 40-market total over three pairs falls from
0.860 to 0.829 seconds. Two individual partial-fill stages there take roughly
8% longer. Stage snapshots, history, journal size and fsync counts match for
all ten members. Source snapshots, profiles, exact scope totals and all samples
are under `/opt/grid-runs/runtime-cohorts-20261222-sexjn0oc/`.
The final suite passes 957 tests plus the retained native execution contract,
with zero skips. Independent groups ran with `xargs -P4`. Ruff, formatting and
strict mypy pass 50 files. New coverage includes proof invalidation, malformed
non-quote reserves, fresh funding and settlement after changes, exact worker
scope totals with different baselines, and binary text cache equivalence.

### Open-batch reservation and parallel valuation subtotals — 2026-12-22

The preceding Python implementation is
`94161f690f74d41ca272af5cf58603ff5585e0a54893eb1ea1681aad1ef39b88`.
An atomic zero-fill OPEN report passes its exact current quote reservation to the
immediately following evaluation. The writer still checks available cash and other
currencies. Canceling an unsent SELL invalidates the carried reservation, and the
planner recalculates it if orders are added. The proof is local to this report and
evaluation. The tick loop now stamps each allocation's clock when collecting the
working roster. The binary encoder checks dictionary keys in a direct ordered loop.

For large warm valuation batches, workers sum the already rounded exact marks and
fees by venue. The writer merges their subtotals and applies its existing freshness,
certainty and exit decisions. Positions in a venue exit contribute only to the
global subtotal. The larger path requires at least 256 marks and enough marks
relative to venue count for subtotal aggregation to reduce IPC. Small batches keep
the existing per-position path. In two alternating screens, eight workers give no
material gain over four at 512 or 1,000 positions, so the pool stays at four.

| Offline workload | Median elapsed before | Median elapsed after |
| --- | ---: | ---: |
| 126-order batch, immediate synthetic replies | 65.86 ms | 58.21 ms |
| 126-order batch, 10 ms synthetic replies | 257.44 ms | 250.54 ms |
| Warm valuation, 40 positions with base fees | 1.630 ms | 1.610 ms |
| Inline valuation, 40 positions with quote fees | 1.107 ms | 1.088 ms |
| Warm valuation, 512 positions with quote fees | 9.671 ms | 8.732 ms |
| Warm valuation, 1,000 positions with quote fees | 20.776 ms | 14.932 ms |

The 20 order samples match complete normalized financial state and retain four
records, four fsyncs and 362,538 journal bytes per batch. A separately instrumented
immediate-reply run reduces reservation calculations from 252 to 126 and terminal
checks from 10,460 to 8,192. The valuation component compares complete exact scope
totals, including positions marked global-only, between the frozen variants.
A real spawned-worker test compares subtotals against the inline path with stale
marks and both types of exit. The binary writer retains the storage format and
compares exact bytes and refusal behavior. A quantum arithmetic shortcut was
rejected because its isolated gain saved less than 1% in complete reserve and fill
processing. Complete order batches still take about 58 ms with immediate replies.

Two alternating pairs of the normal flow across 4,346 markets reduce median elapsed
time from 1.596 to 1.489 seconds. Three pairs across 40 active markets measure
0.771 to 0.761 seconds. Wide unchanged ticks improve 3.5%, while the 40-market tick
median is essentially flat at 130.46 to 131.60 ms across 20 ticks. The flows include
36 confirmed fills, aggregate SELL replacement, an unknown cancellation and seven
TP completions. All stage financial bytes, history, journal growth and fsync counts
match. Source snapshots and every sample are under
`/opt/grid-runs/runtime-parallel-reduction-20261222-lk28ysr8/`.
Local validation passes 939 tests and the retained native execution contract with
zero skips. Independent groups ran with `xargs -P4`. Ruff, formatting and strict
mypy pass 48 files. Coverage includes quote proof invalidation on cancellation,
BASE and fee-token funding, spawned subtotals with stale marks, and binary key
refusal and iterator cleanup.

### Reservation reuse and parallel portfolio valuation — 2026-12-22

The preceding Python implementation is
`fa98f50f21307faa1f61f640ba0299be608547b35f1fbf078f5c6ed70c04b03e`.
The writer now uses a checked QUOTE reservation for cash release when planning
keeps the same order list and adds no order. A newly placed SELL or replacement
grid requires a fresh calculation. This result is scoped to one transition.
The exclusive zero-fill OPEN group runs its first portfolio valuation in full.
Once a pass establishes there are no positions or active exits, later reports in
that group cannot cause a portfolio effect. Reports still validate and order
ownership and reservations stay with the writer. The shortcut resets after the group.

The owner uses the existing warm spawned pool, with up to four processes, for
independent marked values and fee estimates. A batch needs 256 fresh marks for
quote or token fees, or 40 for a positive base fee. Smaller batches and a cold pool
use inline calculations. Workers receive the exact quantity, lot increment, fee
rule and bid. The owner reads and validates the timestamp, uncertainty, cost and
baseline facts, applies results in market order, then handles peaks and exits.
If deferred inputs raise a validation error, an inline read-only pass recovers
the first refusal in market order before the owner enters its failure path.

| Offline workload | Median elapsed before | Median elapsed after |
| --- | ---: | ---: |
| 126-order batch, immediate synthetic replies | 86.43 ms | 65.31 ms |
| 126-order batch, 10 ms synthetic replies | 278.37 ms | 256.61 ms |
| 40 owned positions, quote-fee valuation, inline | 1.146 ms | 1.148 ms |
| 40 owned positions, base-fee valuation, warm pool | 2.164 ms | 1.582 ms |
| 512 owned positions, quote-fee valuation, warm pool | 14.889 ms | 10.860 ms |
| 1,000 owned positions, quote-fee valuation, warm pool | 39.914 ms | 19.224 ms |

Five alternating batch pairs per delay match normalized financial state, four
records and fsyncs, and 362,538 added bytes. The immediate-reply profile reduces
full portfolio scans from 126 to 2, reservation calls from 378 to 252 and terminal
checks from 24,369 to 10,460. The separate valuation component uses synthetic owned
positions and a warm pool. Two alternating pairs per workload preserve exact cycle
and venue outcomes. Serialized order bookkeeping and journal encoding still account
for part of the remaining batch latency. No few-millisecond cycle is established.

Two alternating 4,346-market pairs and three 40-market pairs exercise ordinary
ticks, 36 confirmed fills, SELL replacement, uncertainty and seven TP completions.
All stage snapshots, raw history, journal sizes and fsync counts match. For the
wide roster, elapsed time for 20 unchanged ticks falls from 312.59 to 263.99 ms
and the measured normal flow falls from 1.412 to 1.356 seconds. The 40-market flow
falls from 0.820 to 0.769 seconds. Wide aggregate SELL acknowledgements alone rise
from 96.20 to 103.38 ms. The terminal integer shortcut considered for this pass was
rejected after slower mixed-order results. Exact latency samples, matching proof
and frozen source are under `/opt/grid-runs/runtime-valuation-20261222-ii1hfy9q/`.
The final local suite passes 930 tests with zero skips, plus one retained native
execution contract. Independent groups ran under `xargs -P4`. Ruff, formatting
and strict mypy pass 47 files. The new tests cover dormant balances, unknowns,
active exits, failed atomic groups, recovery, fresh-mark scope decisions through
spawned workers and refusal order with invalid inputs.

### Parallel ranking and grouped dispatch checks — 2026-12-22

The preceding Python implementation is
`93827e48a23b318ef253b86d9d0d746ff3f9030764dccbc304d29dfa4da53c50`.
Scheduled selection reviews reuse an exact grid cost when candidates have the same
rounded anchor, effective minimum-lot rules and strategy parameters. The reuse is
local to the review. With at least 256 distinct costs and more than one available
CPU, up to four spawned processes calculate costs in chunks. The financial owner
handles feature admission, deterministic ranking, venue allocation, reservations
and journal writes. Small reviews run inline. The pool starts on demand, is reused
for later reviews, and closes with the owner. A worker error or 30-second result
wait timeout stops the current review through the owner's failure and reconciliation
path. Pool creation and cleanup are outside that wait. The owner waits for all costs
before publishing the review result.

The offline batch gateway groups send checks for orders that hold both transport
slots. Each order passes the same current risk, identity and terms checks. The
owner verifies journal and account ownership around each grouped read. A later
slot gets a new decision. A completed read admits that bounded group of slot
holders. An uncertain side effect remains durable before releasing its slots.
Attempt and acknowledgement commits retain their order, contents and fsync boundaries.

Five alternating pairs of 126-order batches give these medians on invented accounts.

| Reply delay | CPU before → after | Elapsed before → after |
| --- | ---: | ---: |
| Immediate | 111.87 → 85.77 ms | 109.72 → 86.52 ms |
| 10 ms per order | 124.25 → 97.76 ms | 302.74 → 279.24 ms |

The immediate-reply profile reduces writer calls from 130 to 22 and ownership
guard calls from 260 to 44. Both profiles perform 252 per-order dispatch checks,
378 reservation calculations and 126 portfolio evaluations. All sampled batches
retain identical normalized financial state, 362,538 journal bytes and four fsyncs.
Serial reservation, valuation and commit work still limits batch latency.
A literal-zero engine shortcut and a portfolio exit-list shortcut were rejected
after differential and timing checks.

Three alternating 4,346-market pairs with distinct anchors use the same six logical
CPUs on the shared host. Median scheduled review time after the first review is
895.72 → 356.53 ms. The first review, which includes pool creation and initial grid
admission, is 1,445.25 → 1,489.15 ms. Total parent and child CPU across four reviews
rises from 4.13 to 6.61 seconds including worker startup. The parallel path improves
warm review latency by using more CPU. Selection, BUY terms, isolated venue cash,
journal size and the single fsync per review match across the frozen variants.
Across the nine warm samples per variant, elapsed times span 874.3–912.9 ms before
and 339.6–373.5 ms after. Across the five immediate batch samples per variant, the
span is 108.9–109.8 ms before and 85.5–87.0 ms after. These ranges describe finite
offline samples. The few-millisecond order cycle target remains open.

Parallel `xargs` smoke tests match every normalized financial stage, raw history,
journal byte count and fsync count for the 40- and 4,346-market rosters. Each owner
processes 36 confirmed fills, aggregate SELL replacement, an unknown cancellation
and seven TP completions. The wide mixed-flow smoke was interrupted during NVMe
population, then finished on tmpfs for functional comparison. The supplementary
wide shared-cost timing control reached its setup timeout and has no paired result.
The setup failures and completed reports are retained under
`/opt/grid-runs/runtime-parallel-20261222-h25ufq8c/`.

The full local suite passes 920 tests with zero skips on NVMe, plus one retained
native compatibility contract. Ruff, formatting and strict mypy pass 46 files.
New checks verify grouped revocation and journal ownership, compare serial and
spawned ranking with tick and significant precision, and inject a result timeout
to verify worker reaping and recovery at the last committed review. A concurrent
tmpfs suite failed only the three hardlink probes that link `/tmp` to the test
directory. The same-device rerun and full NVMe suite pass those probes.

### Normal-runtime fill application and codec — 2026-12-22

The preceding Python implementation is
`4aa172e6211dd73e295a18b62e72daea6c876c70f512d2ca7fefb8b6a3d786d6`.
Three small changes follow the frozen `bd2377f7` baseline:

- Actual fresh-fill application and its final report use the existing owned
  reducer. Complete detached preflight, each fill's inner rollback copy, cash
  releases, individual commits and interruption poisoning remain unchanged.
- Binary encoding writes exact builtin dictionary-string values through the
  existing string codec directly. Depth/size bounds, subtype fallback, wire
  format and buffer lifetime remain unchanged; no new cache is added.
- The single-order offline gateway requests the existing compact observation
  receipt instead of constructing and discarding a full Python status. It still
  awaits durable processing and returns the same account row. Native compatibility
  is tested; native continues returning its original status.

The representative partial-SELL profile reduces outer deepcopy roots 9→7 and
recursive copies 10,054→7,375. Encoder visits fall 2,081→1,222. Five reservation
calculations, 1,630 terminal checks, five owned reductions, one portfolio evaluation
and three commits remain. Independent encoder components improve median CPU 8.3%
with 55,576 exact wire/refusal/subtype/bound cases and ten lifetime probes.

Repeated actual-owner results are **mixed**, not an overall speedup claim. Normal
flows use seven invented venues, 40 funded grids, 36 fills, partial BUY/SELLs,
aggregate replacement, unknown cancellation and TP completion. Setup and the
separately profiled fill are excluded. Three alternating pairs per normal roster
and serial dispatch, and five pairs per batch delay, give these medians:

| Workload | CPU before → after | Elapsed before → after |
| --- | ---: | ---: |
| 4,346-market normal flow | 1.599 → 1.684 s | 1.651 → 1.763 s |
| 40-market fully active flow | 0.958 → 0.917 s | 1.015 → 1.000 s |
| 126-order batch, zero reply delay | 113.42 → 114.38 ms | 114.82 → 118.82 ms |
| 126-order batch, 10 ms synthetic reply delay | 124.08 → 121.36 ms | 309.39 → 308.15 ms |
| 126 serial dispatches, zero reply delay | 695.52 → 662.35 ms | 762.20 → 754.42 ms |

The wide normal CPU median regresses 5.3%; its paired changes are +8.8%, −4.5%
and +13.2%. GC is not an explanation: no generation-2 collection occurs inside
those timed stages, and measured other GC pauses are small. Fsync outliers affect
elapsed time but do not establish the cause of CPU changes. Shared-host load and
unchanged-tick variation are observations, not proof that a regression is noise.
The all-active control uses 4.3% less CPU, and serial dispatch uses 4.8% less CPU.
No complete-cycle few-ms target or uniform wide-universe improvement is established.

The unresolved timing variation justified three additional wide-roster pairs with
both variants pinned to CPU 0, selected before those runs. This changes only child
process affinity; no host setting, GC policy, financial event or durability step
changes. Median normal CPU is 1.632→1.507 s (−7.6%), elapsed 1.695→1.534 s (−9.5%).
All three paired CPU totals improve. The core remains shared, and even the largely
unchanged tick path varies; this does not isolate every saved millisecond or erase
the unrestricted regression. Unknown-cancel reconciliation still regresses 1.9%
CPU/3.5% elapsed in this controlled sample. The complete fixed-CPU evidence and
exact stage/durability comparisons are retained under the same root's `fixed-cpu/`.

Every normal stage matches its complete normalized financial snapshot, history,
journal growth and fsync count. Batch results retain four records/fsyncs and
362,538 bytes. Serial dispatch retains 378 records/fsyncs; its new receipt request
is retained in binary audit, adding exactly 24 bytes per report (3,024 bytes total).
Its financial state remains identical. No disk sync, ownership, fee or risk check
was removed. A proposed numeric-equality cache was rejected: exceeding its capacity
doubled component CPU despite small warm gains.

Final local validation passes **916 combined tests, zero skips**, plus one retained
native execution/backup contract. Ruff, formatting and nonincremental strict mypy
pass 45 files. New failure probes cover before/after fill durability, report
interruption, fee holds, old-snapshot isolation, exact reopen prefixes and verified
backups. Initial test collection/fixture and old native-library refusals are
retained; corrected invocations pass without weakening policy or recovery checks.
The C++ conformance binary remains the independently hashed retained reference;
Python and C++ do not share a live implementation. Source snapshots, all samples,
profiles, verification receipts and initial failures are under
`/opt/grid-runs/runtime-calls-20261222-0y9hfdzo/`.
Component proofs are under `/opt/grid-runs/owned-fill-application-vm6fl9o4/` and
`/opt/grid-runs/normal-codec-string-byvv8d2k/`. This pass does not optimize startup
or history, access exchanges, or establish live acceptance.

### Normal-runtime ownership and cancellation — 2026-12-22

The preceding implementation is
`bd2377f783a953c011efbc7b5ccb13dadf8a0975df9c7e76abb4b4652e1ee5cf`.
Only `live/runtime.py` and `live/store.py` change from the frozen `d296a761`
baseline. Normal allocation evaluation and rejection of never-attempted BUYs now
use the existing owned reducer on the single worker's exclusively held state.
This removes redundant outer state copies. Public strategy reduction remains
pure; fill preflight, attempted cancellations, financial checks and every durable
boundary remain. No financial/status cache or startup optimization was added.

The outer owner call now poisons the owner on any escaping `BaseException`;
ordinary exceptions retain their existing refusal audit. Interrupted mutation
cannot be reused before reopen/reconciliation. The store's unchanged-file predicate
uses six direct ordered comparisons instead of generator/getattr dispatch. Every
stat field, error/truth order, ownership check, encoding and fsync remains.

Three alternating pairs per roster exercise 20 ordinary ticks, 40 full grids,
720 initial BUY intents, 36 confirmed fills, aggregate SELL replacement, an unknown
cancellation and seven TP completions with re-entry/scope-exit handling. Setup
and a separately instrumented fill are excluded from reported normal totals.
Full normalized financial snapshots are compared after every timed stage, outside
the timing interval. These are finite seven-venue synthetic workloads:

| Median measurement | Before | After |
| --- | ---: | ---: |
| 4,346-market normal-stage CPU total | 2.487 s | 1.878 s |
| 4,346-market normal-stage elapsed total | 2.587 s | 2.277 s |
| 4,346-market unchanged tick, elapsed / 20 | 33.42 ms | 22.01 ms |
| Seven TP completions/re-entry, 4,346-market elapsed | 685.39 ms | 361.38 ms |
| 40-market fully active control, normal CPU total | 1.441 s | 0.878 s |
| 40-market control, normal elapsed total | 1.535 s | 0.928 s |
| 40-market control unchanged tick, elapsed / 20 | 20.94 ms | 8.92 ms |

Overall CPU decreases 24.5%/39.1% for the wide/control rosters. Individual wide
stages do not improve uniformly: additional BUY-fill CPU increases 190.00→218.03 ms,
replacement partial-SELL CPU 145.33→181.10 ms, and their elapsed times increase
195.52→232.03 ms and 148.86→184.66 ms. All stage samples, GC observations and fsync
times remain in the evidence; no cause or uniform latency improvement is assumed.

Five alternating acknowledgement pairs retain four records/fsyncs and 362,538
journal bytes. Median 126-order elapsed time changes 113.93→111.89 ms without
reply delay and 302.01→299.67 ms with 10 ms synthetic reply delays. These small
differences do not demonstrate a major acknowledgement speedup or a few-ms cycle.

Independent profiles reduce outer deepcopy calls 1,287→406 (recursive calls
1,365,918→413,512). The same profiled flow still performs exactly 1,009 owned
reductions, 163,106 terminal checks, 1,863 reservation calculations, 63 portfolio
evaluations, 66 status constructions, 177 commits and 2,541 stat comparisons.
The remaining cost includes current reservation/portfolio/status processing,
serialization and the copies still needed for isolated validation and committed
snapshots. The optimization does not establish that every bottleneck is removed.

Every normal member matches normalized financial bytes at each stage, history
bytes, journal growth, fsync counts and final verified sequence/size. Every roster
retains 194 stage fsyncs, including the separately instrumented fill; each TP
completion stage retains 21 fsyncs and 1,283,280 bytes. The full suite passes
**901 tests, zero skips**, in 108.38 seconds, including the immutable C++ reference,
binary recovery and backup checks. Ruff, formatting and isolated nonincremental
strict mypy pass all 43 live/test files. Six added cases cover response/snapshot
isolation, owned evaluation and unsent cancellation, late ordinary/interruption
failures, durable reopen and independently verified backup. Existing instrumentation
assertions distinguish owned evaluation/cancellation from detached fill preflight.

The grid-budget prototype remains rejected and outside production. Its original
component gains did not preserve subtype/refusal semantics; the revised eligibility
guard grew into recursive traversal with a shared-DAG workload defect. Revised
performance was not measured. No financial shortcuts from that prototype were kept.

Final sources, production diff, complete samples, per-stage binary snapshots,
profiles and validation receipts are in
`/opt/grid-runs/normal-runtime-20261222-554hulbi/`. Component/isolation evidence is
in `/opt/grid-runs/owned-evaluation-uqsusz_w/`,
`/opt/grid-runs/owned-unsent-cancel-pa2o16xi/` and
`/opt/grid-runs/normal-store-stat-s5h4nqfv/`; rejected evidence is in
`/opt/grid-runs/grid-reentry-budget-wr2l9int/`. Warm-cache shared-host measurements
do not certify sustained latency or live venue acceptance. No exchange access,
credentials, real/sandbox orders, deployment, native backend or host/GC tuning was
used. Python remains the financial owner with separate venue funds.

### Normal-runtime fill validation — 2026-12-22

The preceding implementation is
`d296a7616a2f9c64adeda5db783fbef7c33452cfdfcd5f854ce5fc4047947620`.
Following the owner's normal-runtime priority, only `live/runtime.py` changes
from the frozen `60f0cb39` baseline. Startup/history algorithms and the Python
financial-owner architecture are unchanged.

An observation containing N new fills previously copied its allocation before
every preflight reduction and again before validating the final report. The
private preflight chain now starts with one detached copy and uses the existing
owned reducer. Each fill retains its internal rollback copy. This removes N
redundant copies without changing fill validation, durable application, binding,
cash release, commits, portfolio evaluation or SELL rules. Actual financial
application continues through the public pure reducer.

Three alternating pairs measure seven ordinary fill observations across seven
venues, excluding setup and retaining aggregate SELL creation and durable writes:

| Workload | Before CPU | After CPU | Before elapsed | After elapsed |
| --- | ---: | ---: | ---: | ---: |
| One fill per observation | 53.27 ms | 52.01 ms | 55.83 ms | 59.46 ms |
| Eight fills per observation | 216.70 ms | 199.74 ms | 222.74 ms | 207.94 ms |

These are medians, not per-order latencies. The eight-fill workload improves CPU
7.8% and elapsed time 6.6%. The one-fill workload reduces CPU 2.4% but elapsed
time worsens 6.5%, with median measured fsync time increasing 4.11→6.38 ms. All
samples remain recorded; no uniform latency improvement is claimed. Each member
retains exact normalized financial bytes and verified backup. One-fill members
write 21 records/fsyncs and 395,441 bytes; eight-fill members write 70 records/
fsyncs and 1,433,317 bytes. Isolated preflight CPU improves 31.7%/41.6%; those
component gains are not whole-runtime gains. No startup/recovery timings were
used as optimization targets in this pass.

The combined suite passes **895 tests, zero skips**, in 106.60 seconds. Ruff,
formatting and isolated nonincremental strict mypy pass all 41 live/test files.
Four new cases cover multiple fills, an accepted fee-overrun hold, a late invalid
fill and a contradictory final report, with nested alias isolation, the original
prevalidation pool transfer, poisoned-owner behavior, durable reopen and verified
backup. The zero-fill owned-reducer test retains its assertions with a more precise
name. The immutable C++ reference is unchanged. Evidence is retained in
`/opt/grid-runs/steady-runtime-20261222-03au7p2b/` and its `fill-preflight/` child.

An optional portfolio-loop capture-list shortcut remains outside production.
Its single wide-roster pair is potentially confounded by validation overlap;
the 40-market all-active control uses 8.7% more normal-stage CPU and 4.3% more
tick CPU. The inconsistent results do not justify another branch/list path.
The initial fixture's future-book refusal is retained; only the fixture changed.
Evidence is in `/opt/grid-runs/normal-portfolio-scan-lWB2Xmf9/`.

These finite local synthetic results do not establish sustained production
latency, a few-ms complete cycle or authenticated venue acceptance. No exchange
access, credentials, real/sandbox orders, deployment or native backend was added.

### Numeric dispatch, binary codec and history expiry — 2026-12-22

The preceding implementation is
`60f0cb397c748d8f03733c5d3db6fe11aba71ac6518a4566463b10086970c68b`.
This pass changes only `live/config.py`, `live/history.py`, `live/selection.py`
and `live/store.py` from the frozen `936e10be` baseline. Financial reducers,
portfolio decisions, transport bounds, ownership checks and durable boundaries
are unchanged. The remaining order profile is dominated by reservation/terminal
checks, valuation and serialization; this is an incremental improvement, not a
few-ms complete-cycle result.

Numeric parsing and the binary codec now execute several hot bounds checks
directly, removing one-use Python helper calls while preserving their position,
errors and bounds. The codec also writes object keys without an extra closure.
The numeric length bound still runs before cache hashing on every call. No cache
capacity, financial precision, wire encoding or failure/recovery rule changes.

During bulk history expiry, only the next retained timestamp is needed. Two
derived flags defer decoding suffix aggregate values until a feature query;
the existing eager-update mode retains full reads after frequent queries. Empty
stacks reset the flags before transfer/refill. Original buffers, epochs, weekly/
monthly boundaries and floating arithmetic order remain unchanged. Separately,
raw history preparation calculates the requested source-timestamp interval once
and avoids hourly rounding outside it. Every original source row is still decoded,
ordered, validated and included in the full-file identity/hash checks.

Final matched measurements on the shared host are:

| Workload / elapsed time | Before | After |
| --- | ---: | ---: |
| Seven-market 126-order cycle, median of five alternating pairs | 121.9 ms | 116.1 ms |
| Same cycle with 10 ms mock reply delays, median of five pairs | 305.3 ms | 301.2 ms |
| 126-order cycle with 4,346 known markets, one pair | 151.2 ms | 136.0 ms |
| Unchanged tick with 4,346 markets / 40 grids, mean of three | 44.5 ms | 33.8 ms |
| Verified backup of the full workload | 5.048 s | 4.935 s |
| Fresh one-owner recovery | 17.156 s | 16.804 s |

Every timed order member retains exact normalized financial state, four records,
four actual fsyncs and 362,538 journal bytes. The wide case still has seven funded
grids and 4,339 history-waiting markets. Its setup wall time increases 4.919→5.188 s,
while setup CPU decreases 4.262→4.124 s; both remain in the report.

The full 768-hour workload retains 3,306,516 closes, 40 grids, 720 initial BUYs and
29 fills. Financial results, raw history and fresh feature bytes match; backups
verify and recovered owners remain held for reconciliation. Total stage CPU falls
59.039→57.634 s (2.4%). History population CPU falls 33.373→32.423 s, but its wall
time increases 36.765→38.409 s. Several financial stages are slower in this single
pair: additional BUY fills 149→199 ms, cancellation confirmations 109→199 ms and
replacement SELL partials 148→244 ms. Their recorded GC times do not explain these
differences; they are retained rather than silently attributed to host noise.
Unknown-cancel reconciliation/replacement also increases 118→162 ms.

Three subsequent alternating pairs repeat the financial sequence with 4,346
markets but only three hours of history. Median financial-pipeline CPU decreases
781.5→724.6 ms (7.3%); every member retains exact financial/history bytes, 150
fsyncs and 2,861,090 journal bytes. One pair is slower, and a baseline fsync outlier
inflates the wall-time improvement. These shorter-history results do not erase
the full-workload regressions. Inline recovery reconciliation also worsens
395→614 ms CPU alongside median generation-2 pauses of 275→466 ms; that harness
retains the prior owner and is distinct from fresh one-owner recovery. All samples
are retained in `/opt/grid-runs/financial-repeat-936e-60f0-t_va4qlz/`.

Fresh recovery peak memory is effectively unchanged at 278.6 MiB. Its one observed
generation-2 collection measures 63.4→60.6 ms, reclaiming zero objects. GC remains
enabled at `(2000, 10, 10)`. The inline replay retains the earlier owner through
instrumentation; fresh replay is the one-owner memory comparison. Grouped AMD user-mode
counters show cycles −2.9%, instructions −3.1%, selected L2 data misses +3.7% and
demand DRAM/IO fills +7.2%, with every event running for its full enabled interval.
Cache behavior is therefore mixed; these are not L1/L3 rates, bandwidth or measured
stall time, and no host/cache/GC tuning was performed.

Component measurements remain separate from whole-owner timings. Five alternating
numeric pairs reduce warm string parsing CPU 21.2%; cold and Fraction-input results
are approximately neutral. Three codec pairs reduce financial encode CPU 12.4%,
history encode 8.8% and history decode 3.7%. Three rolling-history pairs reduce bulk/
daily-query CPU 3.6%/4.0%; the 1.1% every-bar difference is treated as neutral.
Three raw-source pairs reduce CPU 15.6% when selecting the latest 31 days from
400,000 minute rows; a wholly included 40,000-row source is unchanged. That source
scan is distinct from journal recovery of already imported bars.

An earlier numeric prototype moved the length bound into cache misses. It was
rejected because it hashed oversized strings before refusing them, and slowed
Fraction inputs. A singleton-reservation prototype matched 8,274 cases but gained
only 1.75% in its best component and slowed multi-currency partials 0.73%; the
additional branches were rejected. Neither prototype is in the current source.

The final suite passed **891 tests, zero skips**, in 100.99 seconds: 614 live,
16 native connection, 257 exchange and four boundary cases. Ruff, formatting and
isolated nonincremental strict mypy pass all 40 live/test files. Fifteen added
regressions cover exact suffix features, expiry/refill/query cadence, inclusive
history windows and corruption/hash changes outside the selected window. The
immutable C++ reference and implementation digest remain unchanged across checks.
Independent proofs additionally cover 24,050 numeric outcomes, 55,061 codec cases
and seven lifetime checks, 75,019 feature queries, 300,076 retained-buffer checks,
500,000 timestamp boundary outcomes and 14 actual-source cases.

The frozen implementation, production diff, raw journals, profiles, full/fresh
recovery, verified backups and validation receipts are in
`/opt/grid-runs/dispatch-hotpath-final-20261222-suj7r2h5/`. Component and rejected
candidate evidence is in `/opt/grid-runs/numeric-hotpath-d0ayfenb/`,
`/opt/grid-runs/codec-call-cost-8juxpgpr/`,
`/opt/grid-runs/history-window-gate-7qtn8fhy/`,
`/opt/grid-runs/suffix-history-TsWqi4Wq/` and
`/opt/grid-runs/engine-single-reserve-pnyp3mg5/`. These are finite synthetic runs
with warm filesystem caches and concurrent research. Sustained latency, a few-ms
complete cycle, authenticated execution and live venue acceptance remain unproven.
No exchange requests, credentials, real/sandbox orders or deployment were used.

The remaining live-order cost is repeated bookkeeping, not complex strategy
mathematics. The profiled 126-order cycle performs 24,369 terminal checks, 378
reservation calculations and 83,322 numeric-parser calls. A native backend was
discussed but neither selected nor implemented. The owner clarified that the
current optimization target is normal runtime: ticks, acknowledgements, fills
and TP replacement. Startup/import/recovery acceleration is not the target of
the next pass. Preserve the Python financial owner and prefer reducing repeated
work over adding another execution architecture.

### Wide-universe order and recovery optimization — 2026-12-22

The preceding implementation is
`936e10be83d82e3a6d2273324f0ea0d389ef3a671f540cb9f4a6a6babeeb38bd`.
Only `live/engine.py`, `live/runtime.py`, `live/selection.py` and `live/store.py`
changed from the frozen `31e87fc9` baseline. Python remains the financial owner;
the existing C++ build remains the independent configuration/behavior reference.

The main order bottleneck was repeated traversal of the complete market roster
after every acknowledgement. Within the existing exclusive zero-fill OPEN group,
the first normal portfolio traversal now retains references to allocations that
contribute financial facts, uncertainty, baselines or exit handling. Later reports
recompute every included financial value and decision against current state.
Never-funded zero allocations cannot gain exposure during this group. The subset
is discarded on success or failure, and ordinary calls still use the full roster.
The first traversal preserves validation/error ordering; exit members are retained
before completion can clear their flags. Observation commits also compare only
the reported allocation and actual exit participants, instead of serializing
unrelated working allocations. Globals and command changes still commit normally.
This relies on exclusive OPEN-only batching and retained order history: future
fill batching, cross-allocation admission or interleaving must revisit that proof.

Three smaller changes remove measured work. Unfilled BUY reservations use an exact
integer cross-product proof before reusing the unchanged reserve; other cases
retain the original rational calculation and validation. Binary encoding/decoding
handles an exact built-in pair of unsigned integers in one struct operation while
preserving its original bytes, tags, bounds and fallback behavior. Bulk rolling
history defers unused prefix aggregates until a query; the first close after a
query updates the heads directly to reduce steady-update overhead. Observed
binary64 arithmetic order and window boundaries remain unchanged. Financial
answers and ownership authority are not cached; file format, fsync boundaries and
backup checks are unchanged.

Final measurements compare frozen sources on the same shared EPYC/Python 3.13.18
host, with warm filesystem caches and concurrent research:

| Workload / elapsed time | Before | After |
| --- | ---: | ---: |
| 126-order cycle, 4,346 known markets, one pair | 720.8 ms | 142.9 ms |
| 126-order cycle, seven markets, median of five alternating pairs | 130.8 ms | 119.9 ms |
| Seven-market cycle with each mock reply delayed 10 ms, median of five pairs | 322.0 ms | 316.2 ms |
| Full history population, including corpus preparation | 47.502 s | 35.563 s |
| Unchanged tick, mean of three with 4,346 markets / 40 grids | 47.5 ms | 32.1 ms |
| Verified backup of the full workload | 6.721 s | 4.947 s |
| Fresh one-owner recovery | 20.795 s | 17.399 s |

The wide order case has 4,339 history-waiting markets and seven funded grids,
owning 126 BUYs. Its 80.2% elapsed reduction measures removal of empty-roster work;
it is not a 4,346-funded-grid result. Every order member retains identical complete
normalized financial state, four durable records, four actual fsyncs and 362,538
added journal bytes. Candidate fsync time in the wide pair was 2.8 ms. Setup is
separate and its CPU rose 4.13→4.30 seconds. Earlier 126-order timings above and
below use the smaller seven-market roster unless explicitly labeled otherwise.

The independent full workload uses 4,346 markets, seven invented venues, 768 hours,
3,306,516 closes, 40 grids, 720 initial BUYs and 29 fills, including partial SELLs,
unknown cancellation and replacement. Total measured stage CPU falls
74.574→58.875 seconds. Complete financial results, raw history and fresh review
features match exactly; both backups verify and recovered owners remain held for
reconciliation. Fresh peak memory is essentially unchanged, 278.2→278.6 MiB.
Its observed generation-2 pause is 142.5→66.2 ms, with one collection in each run
and zero reclaimed objects. GC stays enabled at `(2000, 10, 10)`; these finite
measurements do not establish a new pause bound. The inline full replay retains
an earlier owner through instrumentation; use the separate fresh process for
one-owner memory and GC measurements.

Grouped AMD user-mode counters show 21.6% fewer cycles, 20.8% fewer instructions,
18.5% fewer selected L2 data misses and 36.6% fewer demand DRAM/IO fills. All events
ran for their complete enabled intervals without scaling. These are selected
request counts, not L1/L3 miss rates, bandwidth or measured memory-stall time;
raw counts and conservative phase coverage remain in `full-perf/comparison.md`.

Tradeoffs remain visible. Three alternating history component pairs reduce bulk
CPU 14.2%, but daily queries add 1.2% and queries after every bar add 6.8%
(about 0.52 microseconds per close). Codec history encode/decode improve 49.2%/
35.1%; the financial-encoding component adds 1.7%, about 0.2 ms per four records.
The full empty-owner opening adds 3.7 ms CPU. The final narrow profile still shows
reservation/terminal checks, portfolio valuation and binary serialization as
substantial costs. Work scales with relevant allocations and retained financial
history; a few-ms complete order cycle and sustained tail latency remain unproven.

Independent differential proofs cover 25,716 reservation outcomes, 55,061 codec
cases plus seven lifetime checks, 75,019 exact feature queries and 300,076 retained
history checks. Portfolio proofs compare complete state and durable payloads after
740 owner calls across 26 scenarios, including dormant PnL/baselines, malformed
state, refusal order, failed groups, reopen and intermediate venue-to-global exits.

The final combined suite passed **876 tests, zero skips**, in 103.75 seconds:
599 live, 16 native connection, 257 exchange and four boundary tests. It includes
direct C++ conformance, binary corruption/refusal cases, process-exit recovery and
verified backup checks. The immutable reference executable/library hashes remain
`1273029ff5b4e423832ad92f66d54030934b66951a19e758f571aea778ed9aeb` and
`b13da64213ae2fd482bae89576e963e33fb2f4ac58724e74d30b5d3d50164acb`.
Ruff, formatting and isolated nonincremental strict mypy pass all 39 live/test
files. The implementation digest is unchanged across the full run.

Frozen source, production diff, order profiles, raw binary evidence, full/fresh
recovery and validation receipts are retained in
`/opt/grid-runs/hotpath-final-20261222-u9nkwjwb/`. Component evidence remains under
`/opt/grid-runs/unfilled-reserve-jnp_xzwz/`,
`/opt/grid-runs/codec-uintpair-dma_ddsb/`,
`/opt/grid-runs/adaptive-history-heads-uf_ehtdt/` and
`/opt/grid-runs/portfolio-write-set-gt8qjl2o/`. All timings are finite local tests;
no exchange requests, credentials, authenticated sending or deployment occurred.
Existing live-acceptance and recovery/migration gates remain open.

### Financial processing and large-history GC — 2026-12-22

The preceding implementation is
`31e87fc94e17b01e3dadfeda9c8618357b957f5dd4afa65b6cd947bc23c10e0f`.
Only `live/engine.py` and `live/selection.py` changed from the preceding `803ab980`
snapshot. Exact accounting, separate venue funding, per-report decisions, unknown
ownership, cancellation finality and every durable boundary remain in place.

Principal-currency reservation calculation now uses the exact identity
`max(principal, reserve - settled_fees) - spent_principal`. It avoids redundant
rational operations, including multiplication/subtraction of already parsed zero
fills. All reserve currencies and fee records still receive the same validation;
rebate handling and currency-quantum checks are unchanged. Terminal-order equality
compares normalized integer fields directly for two built-in Fractions and retains
normal equality dispatch for subclasses. Both operands are still parsed in the
original order, with the same terminal-proof short circuit. Neither change caches
balances, terminal status or financial authority.

The history investigation found expensive traversal of the retained object graph,
rather than a growing collection of unreachable history: the measured generation-2
collections reclaimed zero objects. Rolling history now uses four contiguous binary
buffers. Append stacks retain only original observations, expiry stacks retain
suffix aggregates, and four current aggregate heads replace redundant per-row
prefixes. Stack transfer reads the source buffer backwards and clears it once.
Binary64 values and arithmetic order remain unchanged; relative offsets with
Python-integer epochs preserve arbitrarily large admitted timestamps. Expiry and
refill still use the original weekly/monthly boundaries. GC remains enabled with
the observed `(2000, 10, 10)` thresholds; no collection tuning or host cache changes
were made. Financial order/fill histories are not pruned by this change.

Final measurements use frozen source trees and the actual Python owner:

| Workload / measurement | Before | After |
| --- | ---: | ---: |
| Complete 126-order cycle, immediate mock replies, median of five alternating pairs | 174.0 ms | 141.1 ms |
| Same cycle, each mock reply delayed 10 ms | 362.9 ms | 334.8 ms |
| Fresh one-owner recovery, elapsed time | 20.700 s | 20.410 s |
| Fresh recovery process peak RSS, including verification | 873.2 MiB | 278.3 MiB |
| Fresh recovery generation-2 GC, total time | 2.550 s | 0.061 s |
| Fresh recovery generation-2 GC, longest observed pause | 359.9 ms | 60.9 ms |

The immediate cycle improves 18.9% in wall time and 19.1% in CPU time. Every
timed order member and the separate profile preserve the exact normalized financial
state, four durable records, four actual fsyncs and 362,538 journal bytes. These are
complete synthetic cycles, not queue-submission or exchange-network timings; the
few-ms complete-cycle target remains unmet.

The full comparison covers seven invented venues, 4,346 markets, 3,306,516 closes
over 768 hours, 40 admitted grids, 720 initial BUYs and 29 confirmed fills, including
partial aggregate SELLs and unknown cancellation recovery. Raw history, complete
financial results and fresh review-feature bytes match exactly. Both backups verify,
and recovered owners remain held for reconciliation. Full stage CPU is
82.793→74.919 seconds; history population CPU is 48.949→43.903 seconds. Pre-backup
RSS falls 932,244→324,300 KiB. Full generation-2 GC time falls 9.170→1.232 seconds,
but that harness retains its earlier closed owner during inline replay through a
profiling callback. Its peak RSS and GC maximum are not one-owner deployment
measurements; the separate fresh-process figures above are the relevant comparison.
The recovery-reconciliation stage regressed from 138.7 to 174.1 ms. Grouped AMD
counters show 8.5% more instructions, 9.4% fewer cycles, 37.4% fewer selected L2
data misses and 71.4% fewer demand DRAM/IO fills. Every event ran for its complete
enabled interval without scaling. These selected requests are not isolated L1/L3
hit rates, memory bandwidth or measured stall time.

Throughput gains are less consistent than the memory/GC gains. An earlier
selection-only full trial used 3.8% more total CPU and 9.8% more inline-replay CPU.
Three small 128-stream pairs showed 27.4% higher initial and 15.7% higher steady
history CPU, where no generation-2 collection occurred. Packing/unpacking has a
cost, while the large graph becomes substantially cheaper to retain and collect.
Keep these regressions visible. The final full/fresh results are single sequential
pairs on a shared host with concurrent research, warm filesystem caches and
instrumentation; neither finite maximum establishes production tail latency.

Differential checks cover 25,716 reservation outcomes, 10,086 terminal outcomes
including parse order and subclass dispatch, 75,019 exact history-feature queries
and 300,076 retained-window checks. Committed tests add fee/rebate/quantum cases,
terminal-proof cases, exact binary64 fixtures, huge timestamp transfers and
destructive-expiry refill. The final combined suite passed **838 tests without
skips** in 99.83 seconds: 561 live, 16 native connection, 257 exchange and four
boundary tests, including C++ conformance and crash/backup recovery. Ruff and
formatting passed for 37 files. The initial shared-cache mypy invocation reported
an existing test's `grid.live.__main__` import as unresolved; an isolated
nonincremental strict run passed all 37 files without source changes. Both results
remain in the evidence. The implementation digest is unchanged across validation.

Evidence, frozen source, paired order results, binary GC/performance records and
verified recovery artifacts are in
`/opt/grid-runs/financial-gc-final-20261222-oy0_it5z/`. Component proofs are retained
under `/opt/grid-runs/reservation-math-q9p9ck_j/`,
`/opt/grid-runs/terminal-equality-20261222-fn3w473u/` and
`/opt/grid-runs/minimal-packed-history-2jkuaagm/`. The smaller Python-list history
prototype was rejected because its full-scale GC pauses worsened despite lower
memory; its evidence remains in `/opt/grid-runs/minimal-history-wh0v0cee/`.
Codec-dispatch and custom-copy prototypes also remain external: their limited
pipeline benefit did not justify the regression or added complexity. No exchange
access, authenticated sender, live activation, deployment or acceptance gate changed.

### CPU cache and order-cycle audit — 2026-12-22

The preceding implementation snapshot is
`803ab9800d3cfc68852c05ca1334a2fd4d92ac5eab5629772bd42f7bb9c9a811`.
Only `live/engine.py` and `live/runtime.py` differ from the preceding `51e96ac`
snapshot. Python remains the financial owner; C++ remains a separate reference.
The binary format, full-grid funding, separate venue cash, order ownership,
cancel finality, per-report portfolio decisions and fsync boundaries are unchanged.

The 126-order figure measures the complete local synthetic dispatch and
acknowledgement cycle, including durable attempts and final observations. It is
not the time to enqueue a batch or a measurement of actual exchange transport.
The staged baseline measured about 1.1 ms for pure acknowledgement validation,
69.6 ms of reducer copying and 175.6 ms for the two owner acknowledgement calls.
These are nested measurements, not additive portions of the cycle. Disk syncs
accounted for only a few milliseconds in the retained uninstrumented trials.

The public reducer still makes a fully detached candidate. Its unchanged body
now also accepts exclusively owned state inside the existing atomic zero-fill
OPEN acknowledgement transaction. That transaction already stops the owner on
any failure and requires reopening; no intermediate financial state is published.
It therefore does not need another full state copy before each report and its
following evaluation. Every validation, reducer, reservation and portfolio step
still runs in the original order. Ordinary observations and fills retain their
copy boundaries, including the fill application's rollback copy. Committed
comparison snapshots and caller responses remain detached.

Three alternating pairs used the same seven invented venues, 126 BUYs,
64-command bound, eight transport slots and two slots per venue:

| Complete 126-order cycle, median wall time | Previous | Current |
| --- | ---: | ---: |
| Immediate mock acknowledgements | 222.9 ms | 153.7 ms |
| Each mock response delayed 10 ms | 406.7 ms | 343.4 ms |

The reductions are 31.1% and 15.6%. All normalized financial snapshots match,
and every member retains four durable records, four actual fsyncs and 362,538
added journal bytes. Current immediate samples span 147.9–155.8 ms; these finite
warm-cache measurements do not establish production tail latency. The few-ms
complete-cycle target is not achieved. Evidence, source snapshots and the separate
profile are in `/opt/grid-runs/cpu-order-final-20261222-0otditgl/`.

A separate full-cycle experiment moved only independent acknowledgement
validation into explicit, already-warm spawned pools. All owner decisions,
current send checks, immediate uncertainty handling and commit order remained
unchanged. Three instrumented baseline trials measured 232.5 ms; two/four
workers measured 277.9/273.9 ms, 19.5%/17.8% slower. Startup and shutdown are
excluded from those cycle figures and recorded separately. All 12 experiment
members have identical normalized financial bytes and verified journals. The
processes were closed and reaped. This rejects that particular process-pool
change, not multiprocessing for substantial independent workloads; existing
bounded binary-history workers remain available. See
`/opt/grid-runs/ack-spawn-profile-20261222-64zdbjj8/`.

Two smaller changes reduce repeated work without caching financial answers.
Ordered iteration retains Allocation references and reads their current state;
roster growth rebuilds the order, and replay invalidates same-size replacements.
The 4,346-market component's working scan improved 2.330→1.574 seconds over
1,500 iterations, while 200 status constructions improved 0.603→0.548 seconds.
History price admission checks the positive finite binary32 bit interval after
the same integer validation, avoiding a redundant float conversion. Its 104,115
edge/random cases match the original results and error messages; seven paired
200,000-input trials improved median CPU 92.5→62.0 ms. These are component
measurements, not whole-system speedups. Evidence is in
`/opt/grid-runs/cpu-cache-runtime-4nognp1h/` and
`/opt/grid-runs/price-bits-proof-88didggr/`.

Process-scoped AMD hardware counters confirmed expensive history-object GC
walks: a conservative subset of long generation-2 collections had IPC 0.294 and
13.8 selected L2 data misses per 1,000 instructions, compared with whole-process
IPC 2.267 and 1.3 misses. The measured L2 request subset is not an L1/L3 hit rate
or a cache-stall percentage. No CPU affinity, global GC settings or host cache
settings were changed. Raw counters and attribution bounds are retained in
`/opt/grid-runs/cpu-cache-profile-20261222-57jfspud/`.

A contiguous history-buffer prototype reduced retained memory by 57.5% and
worst observed GC pause from 623 to 274 ms, but increased full-workload CPU 4.9%,
replay CPU 14.3% and steady history component CPU 42.8%. Hardware counters showed
fewer L2 misses but 21.7% more retired instructions. It was rejected; the original
rolling representation and exact arithmetic order remain in production sources.
Its exact-feature proof, successful binary backup/replay checks and all regressions
are preserved in `/opt/grid-runs/contiguous-history-nyawgcq2/`. Large history GC
pauses remain an explicit limitation, not an eliminated bottleneck.

The final actual-owner workload used the same 4,346 markets, 3,306,516 hourly
closes, 40 funded grids and 29 confirmed fills. It retained exact financial
SHA-256 `46b9e34fb95676e52bc080f6c58412aad18c19b32b0c62300858f1845e6635a9`,
the original raw-history bytes, 713 ending working orders, a verified backup
and matching replay. In this single shared-host pair, history population measured
46.796→44.178 seconds, rank/admit 1.602→1.558 seconds and inline replay
21.539→19.640 seconds. Three unchanged ticks averaged 40 ms in both versions.
Worst observed generation-2 GC was 623→430 ms; this does not establish a tail
latency improvement. Whole-process CPU cycles fell 6.6%, while selected L2 data
misses increased 20.4%. The result is not evidence that every cache metric improved.
No final per-GC counter interval survived the conservative clock-alignment bound.

A separate fresh process restored the verified backup in 19.738 seconds, with
872.5 MiB peak RSS, the recovery hold intact and every financial state, fund,
cycle and command matching. Its exact feature bytes also match the earlier
snapshot (SHA-256
`5c7ce4238c19947d7728acc89544d6c629cd1f3f6a5a0cc3b73b01b529d80472`).
The larger inline replay footprint retains the old owner through profiling
callbacks; it is not a one-owner memory estimate. Final hardware, GC, full replay
and fresh restore evidence is under `cpu-order-final-20261222-0otditgl/` above.

The final combined suite passed **786 tests, zero skips**, in 98.19 seconds:
509 Python live tests, 16 native-connection tests, 257 exchange fixtures and four
boundary checks. It used the same immutable C++ reference documented below and
includes exact financial conformance, public reducer alias isolation, committed
snapshot isolation, post-mutation Exception/BaseException refusal, batch crash
recovery and verified backup restore. Ruff and formatting passed; strict mypy
passed all 36 selected files with `MYPYPATH=/opt/grid/src:/opt/grid` and
`--explicit-package-bases`. The initial type-check invocation omitted that source
root, resolved `grid` as an untyped installed package and failed; its output and
original receipt are retained alongside `validation/final-receipt.json`. No source
or type-checking rule was weakened to pass. All 109 application Python files still
match the frozen package. No exchange requests, credentials, real/sandbox orders
or deployment were used; these checks do not establish actual-account or
seven-venue acceptance.

### Cache usage and retained-history profile — 2026-12-22

The retained change removes redundant exact-number dispatch and a confirmed
temporary-buffer retention defect in the binary codec. The implementation is
`51e96acaaa5500db788974d364989d5ad4e2eecd6e4d6d8ba489d6901b9fb6bb`.
Only `config.py`, `engine.py` and `store.py` differ from the frozen `8638eff1`
baseline. Cache capacities, rolling-history representation, financial rules,
wire format, ownership checks and fsync requirements are unchanged.

The cache audit measured callers and retained objects before changing capacities.
In a finite 126-order workload the exact-number LRU had 82,589 hits and 43 misses
(99.95%). Its 2,048-entry bound already covers this workload. Repeated `Fraction`
type checks before the string-cache lookup were redundant: `number()` now takes
the frequent persisted-string path first, and the execution reducer uses that
same function directly. Exact parsing, ASCII/size bounds, Fraction subtype
identity and rejection of floating financial inputs remain unchanged. No balance,
reservation, risk result or order status is memoized.

A separate ranking probe varied prices, minimum costs and tick/significant-digit
rules across 4,346 markets. Three actual `_select(False)` passes took
0.956/0.968/0.930 seconds; the last changed 256 prices/minimum costs. Two anchors
correctly rounded to zero. The geometric-factor cache recorded 13,031 hits and
one miss, using one of its 32 entries. Its capacity is unchanged, and no grid-cost
cache was added. The exploratory numeric-only order trials and focused C++
conformance evidence are in `/opt/grid-runs/numeric-grid-cache-q6kul7l8/`.

The binary-store cache also remains unchanged. Its 128-market diagnostic measured
98.2% hits overall and 99.4% for object keys, with 28,335 retained encoded bytes.
The existing 1,024-entry/128-character bounds cap encoded payload at 529,408 bytes
plus Python key/object overhead. Five alternating component rounds over 551 actual
journal records found a split key/value encoding cache only 1.5% faster, while a
256-entry decoded-key cache was 4.6% slower despite a 99.5% hit rate. Both candidates
were rejected. Full frame/index/ownership checks still run, and the authoritative
journal still requires synchronization before success. Evidence, wire-equivalence
comparisons and small-workload verified backup/replay results are retained in
`/opt/grid-runs/store-cache-profile-20261222-mtdgd570/`.

The subsequent lifetime probe found that both recursive codec visitors captured
their own function binding. This reference cycle retained the encoder's output
buffer or the decoder's input buffer after return. A 1 MiB probe demonstrated
retention on success and failure without changing GC settings. Both traversals
now clear that binding in `finally`, after recursion unwinds. Releasing the call
and its exception no longer leaves a visitor/buffer cycle waiting for cyclic GC.
The two cleanup blocks preserve the existing traversal, exception translation and
all wire bounds. Nine focused lifetime cases cover success, unsupported values,
depth, trailing/incomplete data and invalid Unicode; 99 storage tests passed.
Another 50,000 seeded codec comparisons matched exact bytes or rejection reasons
(14,483 accepted and 35,517 refused). Evidence is in
`/opt/grid-runs/codec-lifetime-20261222-590k1_9g/`. No GC threshold, global collection
policy, financial authority or file verification was relaxed.

Initial rolling-cache layout experiments exposed substantial tradeoffs. Packing
both the monthly drawdown and weekly return stacks reduced the object graph but
increased small-workload CPU substantially. Flat scalar tuples looked more
promising in
small repeated trials: steady updates were 12.7% faster and retained graph size
8.1% smaller. However, the paired full-owner GC run reversed the latency result:
the maximum observed generation-2 pause increased from 648 to 1,281 milliseconds,
recovery reconciliation from 0.904 to 1.567 seconds, and total measured CPU by
3.6%. Initial history population used 6.6% more CPU. Financial state and source
history remained exact, but this was insufficient to justify the performance
regressions. No rolling-layout or global GC-setting change was installed.
`/opt/grid-runs/rolling-cache-layout-20261222-dy6j6_nv/` retains the source variants,
72,180 exact feature comparisons, both full runs and the rejection. The inline
reopen harness retains the old closed owner, so its memory and worst pauses are
not a one-owner deployment bound or a fixed-rate latency percentile.

A further full-owner trial of immutable packed rows reduced pre-backup RSS by
39.8%, but increased total CPU by 5.5% and worst GC pause from 648 to 686 ms. Its
steady rolling-update component used 26.9% more CPU. It was also rejected; its
proofs and complete results remain in
`/opt/grid-runs/packed-both-owner-20261222-_u4ts1rr/`. This variant introduced a
signed-64-bit close timestamp limit (above the existing runtime ceiling), but
that restriction was never installed.

The final actual-owner order comparison uses three alternating pairs
on seven separately funded invented venues, 126 BUYs and the existing concurrency
limits. Every complete normalized financial snapshot and journal verification
passed. Median results were:

| Order workload | Before | Final |
| --- | ---: | ---: |
| Immediate mock acknowledgements | 258.1 ms | 224.4 ms |
| 10 ms simulated acknowledgement delay | 446.4 ms | 415.2 ms |
| Journal fsync calls per batch | 4 | 4 |
| Journal bytes per batch | 362,538 | 362,538 |

These are 13.1% and 7.0% reductions in this bounded order workload. They do not
establish an improvement for every workload. The one-per-source full-history
comparison retained 4,346 markets, 3,306,516 hourly closes, 40 full grids and 29
confirmed fills. Its complete normalized financial result is identical
(`46b9e34fb95676e52bc080f6c58412aad18c19b32b0c62300858f1845e6635a9`).
Measured regressions remain visible:

| Full-owner operation | Before | Final |
| --- | ---: | ---: |
| History population and journal writes | 45.169 s | 48.608 s |
| History population CPU | 41.942 s | 45.661 s |
| Ranking and grid admission | 1.621 s | 2.254 s |
| Mean unchanged tick, three samples | 54.0 ms | 51.2 ms |
| Seven BUYs, two partial fills each | 0.577 s | 0.394 s |
| Seven aggregate SELL acknowledgements | 0.144 s | 0.186 s |
| Seven additional BUY fill pipelines | 0.163 s | 0.224 s |
| Seven SELL cancellation confirmations | 0.152 s | 0.250 s |
| Unknown-cancel reconciliation/replacement | 0.113 s | 0.204 s |
| Seven replacement SELL partial-fill pipelines | 0.183 s | 0.288 s |
| Verified backup | 6.253 s | 6.534 s |
| Inline full journal replay | 21.067 s | 21.867 s |
| Recovery reconciliation | 0.904 s | 0.945 s |
| Worst observed generation-2 GC pause | 648 ms | 806 ms |
| Fresh-process reconstruction | 21.527 s | 19.991 s |
| Fresh-process peak RSS | 903,376 KiB | 893,352 KiB |

Summed measured stage CPU increased from 73.331 to 78.905 seconds (7.6%) in these
full runs. Both used the same GC callbacks on the shared research host with warm
filesystem caches. The results support the repeated order-batch improvement,
not a general throughput or memory claim. Clearing codec cycles removes retained
buffers, but the collector still scans the large retained history graph: total
generation-2 time increased from 6.189 to 8.378 seconds in this pair, despite
collecting zero objects in the final run's generation-2 passes. Large-heap GC and
linear portfolio/status scans remain performance limits. Unchanged
ticks still wrote 5,757 bytes in total. Financial-stage byte counts match; the
backup event size differs only with its destination-path length.

Separate fresh-process restores compare all allocation states, funds, cycles
and commands, not just status totals. Both retain recovery hold and all 4,346
cached review features match byte-for-byte (feature SHA-256
`5c7ce4238c19947d7728acc89544d6c629cd1f3f6a5a0cc3b73b01b529d80472`).
Frozen final source, paired order results, full-run regressions and fresh restore
evidence are in `/opt/grid-runs/cache-audit-final-20261222-a/`. The matched full GC
baseline is `baseline-full4346-gc/` within the rolling-layout evidence directory.
The earlier numeric-only comparison and original one-owner restore are retained
in `/opt/grid-runs/cache-audit-20261222-a/`; its full baseline is
`/opt/grid-runs/cache-owner-baseline-20261222-a/`. Existing states remain bound to
their original implementation hashes. These tests do not authorize migration or
live activation, certify hardware power loss, or turn same-device backups into
protection against device failure.

The final combined local run passed **771 tests, zero skips**: 494 Python-live,
16 retained connection, 257 exchange and four boundary tests. It used the same
immutable C++ reference identified below and included conformance, process-crash,
ownership, backup/restore, malformed-codec and new lifetime/input-admission cases.
Ruff, formatting (35 files) and strict mypy (35 files) passed. The implementation
hash matched before and after validation; commands, reference hashes and JUnit
results are in `cache-audit-final-20261222-a/validation/receipt.json` under the
external evidence root. No network access or live activation was performed.

### Ownership and current-reference recheck — 2026-12-22

The next audit preserves the distinction between tested Python/C++ behavior and
actual trading readiness. The Python owner still has no authenticated CCXT
sender or actual-account recovery integration. Its available senders accept
explicit invented accounts. Local conformance, persistence and performance
results cannot certify real execution on the seven venues.

The selected P12 receipt still resolves to its original result UID, exact
configuration row and saved strategy-plan options; its source plan and result
index hashes match the retained artifacts. The current C++ research branch has
extended top-K to 300 and added equity reporting. Python explicitly refuses
top-K above 200 and unsupported research controls. Reporting metadata is not
treated as financial policy. Exact financial comparisons also need identical
fee settlement assumptions: research's single fee settlement and live's bounded
reserve for multiple settlements can intentionally differ at the cash boundary.
Extra cash allocated to another venue must never cover that difference.

The new immutable current-C++ reference is
`/opt/grid-runs/python-current-cohesion-povvksum/build/`. Its executable SHA-256 is
`1273029ff5b4e423832ad92f66d54030934b66951a19e758f571aea778ed9aeb`;
`libgrid_research.a` is
`b13da64213ae2fd482bae89576e963e33fb2f4ac58724e74d30b5d3d50164acb`.
The copied source and checkout matched through its isolated Release build.
The focused current-reference suite passed 149 tests with no skips, including
direct research, reducer and actual Simulator comparisons. Both CTest targets
passed. Build/source receipts, test output and selected-profile evidence are
retained alongside the build.

The fee-boundary fixture requires 2,085.99366 USDT for P12's 18 BUYs under the
research convention of one 0.2% fee settlement. Both C++ and equivalently
configured Python admit that exact grid. Python's default 64-settlement forecast
requires another 0.00001134 USDT of rounding reserve; at the original budget it
waits for the whole grid while a separately funded venue continues independently.

A new numeric-admission regression exposed Python accepting Unicode digits
that the C++ rational parser rejects. Exact numeric strings now require ASCII;
Unicode market/account identity text remains supported. The correction changes
neither P12 numeric values nor the binary wire format.

The ownership audit reproduced unsafe success cases missed by the earlier tests:

- After a committed attempt, replacing or truncating the journal did not prevent
  the read-only `send_check` from returning permission.
- Replacing `owner.lock` or the configured directory during journal fsync could
  leave a durable append returning success through the old descriptors.
- Replacing/unlinking an account lock could leave the first owner using an old
  inode while a second owner acquired the replacement.
- A forked child could append through inherited writer descriptors.

`Store.guard()` now checks the creator process and current store ownership.
Append and checkpoint publication recheck the configured path and lock identity
after synchronization. Runtime calls check store and every allocated account
lock before processing and before returning their result; account locks must be
the same single-linked regular files as the held descriptors. History admission
checks the same ownership boundary. An inherited writer or changed ownership
fails closed. These checks retain complete committed frames: a refused response
after fsync does not mean the attempt failed, and reopen must reconcile it without
blind resend. File metadata guards do not replace full byte verification or solve
whole-journal rollback without an independent anchor.

The original defects and corrected outcomes are retained in
`/opt/grid-runs/storage-audit-current-20261222-me1bi8hq/`. The targeted combined
storage/dispatch/process-recovery/ownership run passed 110 tests. Actual fork
tests prove the inherited writer cannot append, query, checkpoint or back up,
and that closing its descriptors does not release the parent's lock. Injected
fsync replacements retain the complete attempted record through reopen, verified
backup and restore. These tests do not certify hardware power-loss behavior.

Profiling also found each acknowledgement scanning every market and repeatedly
constructing account keys to detect duplicate external order IDs. The owner now
uses an exact venue/account/external-ID index rebuilt from durable immutable
bindings. Terminal bindings remain reserved; the same external ID on a different
venue remains independent. It contains no cached balances or order status.
An immutable sorted roster avoids repeated sorting while the retained roster
grows. Financial validation and current portfolio calculations remain in place.

The rolling-history audit found repeated immutable drawdown aggregates occupying
much of retained memory. `_join` now reuses an input aggregate only when its exact
maximum, minimum and drawdown ratio are unchanged. All chronological observations
and float operations are retained. A larger flattening experiment was rejected
because it slowed processing. The retained small change matched 72,180 feature
queries across gaps, random paths, monotonic paths and extreme prices exactly.
For 4,346 retained streams/3,306,516 bars, feature bytes stayed identical while
the isolated component's CPU fell from 13.215 to 10.852 seconds and resident
memory from 961,248 to 769,824 KiB. Those are component measurements; full-owner
timings and memory are reported separately below.

The clean order comparison uses three alternating pairs against the prior
`143a67cb` implementation, with 126 BUYs on seven separately funded invented
venues and unchanged concurrency limits. The added ownership checks have a
measured cost:

| Order batch | Prior optimized owner | Current owner |
| --- | ---: | ---: |
| No simulated acknowledgement delay | 0.2316 s | 0.2527 s |
| 10 ms simulated delay per acknowledgement | 0.4210 s | 0.4378 s |
| Fsynced journal records | 4 | 4 |
| Journal growth | 362,538 bytes | 362,538 bytes |

These are regressions of 9.1% and 4.0% respectively, or 21.2/16.8 milliseconds
per complete 126-order batch. The ownership checks remain enabled. Exact full
financial comparisons and every journal verification passed. The final report
is `/opt/grid-runs/python-order-owner-guards-repeat-exxrr00a/report.json`.
An earlier series overlapping root static checks and an initial partial-package
import refusal remain preserved; neither is substituted for this complete repeat.

The full owner workload keeps the prior 4,346 markets, 3,306,516 closed hourly
observations, 40 complete grids and 29 fill scenarios. Final financial state
matches exactly, including venue funds, lots, fills, order ownership, scope cycles
and commands (semantic SHA-256
`46b9e34fb95676e52bc080f6c58412aad18c19b32b0c62300858f1845e6635a9`).
The following table retains the regressions as well as improvements:

| Full-owner operation | Prior optimized owner | Current owner |
| --- | ---: | ---: |
| History population and journal writes | 49.325 s | 47.621 s |
| Ranking and grid admission | 1.745 s | 1.907 s |
| Mean unchanged tick, three samples | 60.5 ms | 81.7 ms |
| Seven BUYs, two partial fills each | 0.489 s | 1.005 s |
| Seven aggregate SELL acknowledgements | 0.278 s | 0.211 s |
| Seven additional BUY fill pipelines | 0.279 s | 0.267 s |
| Seven SELL cancellation confirmations | 0.290 s | 0.262 s |
| Unknown-cancel reconciliation/replacement | 0.203 s | 0.204 s |
| Seven replacement SELL partial-fill pipelines | 0.336 s | 0.269 s |
| Verified backup | 8.053 s | 6.517 s |
| Inline full journal replay | 24.465 s | 24.960 s |
| Recovery reconciliation | 0.232 s | 1.239 s |
| Fresh-process reconstruction | 23.208 s | 20.771 s |
| Fresh-process peak RSS | 1,082,264 KiB | 892,500 KiB |

Fresh recovery retains exact financial state and mandatory recovery hold; its
memory is 17.5% lower. The unchanged ticks still write 5,757 bytes in total.
Full-history population CPU is essentially unchanged (44.676 versus 44.900
seconds), despite the faster isolated rolling component, because complete owner
admission includes the new checks and other work. The inline harness holds an
old owner while opening another; its memory is not the one-owner startup figure.
The final SELL-fill profile reduces account-key construction from 8,698 calls to
6, confirming removal of the external-binding universe scan. Portfolio and full
status assembly still scan the roster. These finite, warm-cache shared-host
samples do not establish sustained or worst-case latency.

A separate 4,346-market fixture with only three hours of history preserves the
same fill pipeline and exact final financial result. Its population slows from
9.373 to 11.371 seconds with the new ownership checks; mean ticks improve from
58.2 to 53.9 ms, while seed pipelines take 0.345/0.369 seconds and recovery
reconciliation 0.202/0.248 seconds. It cannot replace the full-history result or
explain the larger pauses by itself. Reports are retained at
`/opt/grid-runs/python-owner-audit-before-20261222-a/` and
`/opt/grid-runs/python-owner-audit-after-20261222-a/`.

A separate instrumented full-history run attributes pauses to garbage collection
without changing its settings. The seed pipeline's 0.667 seconds of CPU included
0.278 seconds of generation-2 collection. Recovery reconciliation's 0.808 seconds
included 0.548 seconds of generation-2 and 0.072 seconds of generation-1 collection;
excluding measured collection, that phase used about 0.188 seconds of CPU.
History population included 15 generation-2 collections totaling 2.706 CPU seconds.
The diagnostic retained the exact financial result and corpus. It demonstrates
this mechanism without retrospectively attributing every earlier pause. The
original slower measurements remain in the table. No global GC setting was
disabled or tuned to manufacture a passing latency result.

One external packed-span prototype was evaluated against this measured pause
mechanism and rejected. Fixed binary rows reduced single-owner history RSS by
about 27%, but whole measured owner CPU rose from 76.497 to 79.708 seconds.
Total generation-2 collection time decreased, yet its worst pause worsened from
0.651 to 0.756 seconds and the recovery-reconciliation pause from 0.548 to 0.684
seconds. The initial seed pause moved into the tick phase rather than disappearing.
Exact financial/corpus comparisons and backup verification passed; those facts
do not make the latency tradeoff acceptable. No prototype code was installed.
Its frozen source, bounds, all samples and diagnostic outputs remain under
`/opt/grid-runs/packed-span-feasibility-20261222-6mhu2bp3/`. The retained
implementation still has measurable long-lived-heap GC pauses and linear
portfolio/status work; this audit does not claim every bottleneck is eliminated.

Implementation digest for this recheck:
`8638eff1fdd437ae8ac9a6562becc27ec96d35a59a493380ec4247e560a4c83b`.
The combined suite passed **749 tests with no skips** in 102.01 seconds against
the new immutable current-C++ reference. Ruff and formatting passed; strict mypy
passed 36 source/test files. The implementation digest was unchanged throughout
the combined run. Commands, raw output, JUnit counts and source/reference receipt
are in `/opt/grid-runs/python-owner-reaudit-final-20261222/`. The complete runtime
comparison, sparse comparison, GC diagnostics and bound artifact manifest are in
`/opt/grid-runs/rolling-memory-20261222-a/`. Source history and old state directories
remain intact; the new code does not bypass implementation-hash checks to open
an older owner. No exchange, credential, real/sandbox order or deployment
operation was performed.

### Profile-guided CPU and journal optimization — 2026-12-22

The next profiling pass measured the existing batched implementation before
changing it. Its zero-fill acknowledgements repeated reducer work and serialized
two transactions per report. Full binary verification spent most CPU time in
small decoder slices and nested integer readers; raw reads and hashing were a
small fraction. History scanning repeated float32 conversion for every minute,
while rolling features repeatedly allocated aggregate objects. More workers
alone would retain those costs.

The financial owner now accepts 1–64 complete, zero-fill OPEN acknowledgements
in one transaction. It runs the same identity, order-term, reducer, evaluation
and portfolio steps in declared order, then serializes their final state and
the ordered reports once. Attempts remain durable before transport. A group
cannot contain fills, terminal reports or duplicate owned orders. A failure
in report processing makes the owner unusable until reopen; no intermediate
acknowledgement is durable, and the original attempts retain their reservations
and unknown-outcome ownership. No intermediate commands escape the group.
A crash around the final append is resolved by journal recovery: after successful
fsync the entire group can already be durable even if no response returned.
An absent response must never trigger blind resending.
Cancellation reports and confirmed fills retain their existing durable paths.
The gateway groups consecutive eligible reports and flushes before other reports;
transport limits, prompt unknown outcomes and no-retry behavior remain intact.

For observations without fresh fills, the owner reuses the already validated
reducer result. With fresh fills it still applies the report to the actual
post-fill state, because cash release between fills matters. The redundant
pre-validation deep copy is removed; the reducer continues to copy its input.
Status avoids zero-inventory arithmetic and repeated counting passes. Neither
balances nor risk decisions are cached.

Binary decoding now uses checked offsets and scalar unpacking directly. Complete
reads and incremental checksums avoid duplicate byte copies. A bounded cache
stores encoded immutable short text only: at most 1,024 entries, 128 characters
per input and 529,408 encoded payload bytes in total, plus bounded Python object
overhead.
The wire format, exact number encoding, frame validation, full backup verification,
ownership locks and file/directory fsync requirements are unchanged. A 50,000-case
differential run matched the retained decoder's output or exact rejection text
for valid, truncated, mutated and random inputs, and matched encoder bytes.

The minute scanner preserves full-file validation and hashing, including records
outside the requested window. It converts only the final close of each hour;
equivalent scalar OHLC checks avoid per-row helper/generator allocations. Rolling
feature aggregates use immutable numeric tuples and preserve the previous order
of every floating-point operation. Boundary/gap fixtures compare exact float
representations; the full 3,306,516-bar feature output is byte-identical to the
previous Python implementation. No NumPy dependency or global GC change is used.

The order comparison uses the same seven separately funded invented venues,
126 BUY LIMITs, concurrency 8 and per-venue concurrency 2. Each row is the median
of three alternating before/after pairs; the profiled run is separate.

| Existing batch workload | Before | Optimized |
| --- | ---: | ---: |
| No simulated acknowledgement delay | 0.869 s | 0.234 s |
| 10 ms simulated delay per acknowledgement | 1.054 s | 0.432 s |
| Fsynced journal records for either workload | 254 | 4 |
| Journal growth for either workload | 4,763,900 bytes | 362,538 bytes |

The observed speedups are 3.71× and 2.44×. All pairs have identical financial
state after normalizing implementation/account/run identities and journal
sequence, and every journal passed full verification. The four records are two
attempt groups and two acknowledgement groups; fsync is not disabled. Evidence,
frozen sources and scripts are in
`/opt/grid-runs/python-order-optimization-final-utf4g7d1/`.

The large owner workload retains the same 4,346 markets, 3,306,516 hourly closes,
40 full grids, 29 fills and aggregate SELL cancellation/replacement scenarios.
All final financial values, lots, orders, reservations, selection and commands
match the previous source exactly, with semantic SHA-256
`46b9e34fb95676e52bc080f6c58412aad18c19b32b0c62300858f1845e6635a9`.

| Full owner operation | Before | Optimized |
| --- | ---: | ---: |
| Initial history population and journal writes | 88.726 s | 49.325 s |
| Ranking and full-grid admission | 2.080 s | 1.745 s |
| Mean unchanged tick, three samples | 84.5 ms | 60.5 ms |
| Seven BUYs, two partial fills each | 1.133 s | 0.489 s |
| Seven aggregate SELL acknowledgements | 0.974 s | 0.278 s |
| Seven additional BUY fill pipelines | 0.748 s | 0.279 s |
| Seven SELL cancellation confirmations | 0.700 s | 0.290 s |
| Unknown-cancel reconciliation and replacement | 0.331 s | 0.203 s |
| Seven replacement SELL partial-fill pipelines | 0.678 s | 0.336 s |
| Independently verified backup | 14.265 s | 8.053 s |
| Full inline journal replay | 51.947 s | 24.465 s |
| Fresh-process owner reconstruction | 44.980 s | 23.208 s |

The unchanged ticks still write 5,757 bytes in total. The source corpus is the
same 39,712,976 raw bytes, SHA-256
`97a95d00bb7682233d54e87eab9a8339e5e9523c65a5f74fe5d587ccda306181`.
The full comparison and separate component profiles are under
`/opt/grid-runs/history-cpu-20261222-a/`. Pure rolling-feature construction for
the same 4,346 streams improved from 40.702 to 12.764 seconds; this excludes
financial-owner admission and persistence, so it is not the full startup time.
Fresh recovery retained all 4,346 market rows, 40 selected allocations, 713 working
orders, exact venue funds and the mandatory recovery hold. Its observed peak RSS
was 1,082,264 KiB, versus 1,088,552 KiB before. The inline harness retains old
objects while reopening and therefore cannot establish one-owner memory use;
the fresh-process measurements above are separate.

The 64-file import comparison reuses the previous immutable 68,567,040-byte
minute corpus and exact request identities. It includes worker startup, full
source checks, binary IPC and reaping; owner imports also include journal writes.

| History operation | Workers | Before | Optimized |
| --- | ---: | ---: | ---: |
| Preparation | 1 | 3.774 s | 1.363 s |
| Preparation | 2 | 2.130 s | 0.890 s |
| Preparation | 4 | 1.144 s | 0.554 s |
| Actual owner import | 1 | 4.320 s | 1.814 s |
| Actual owner import | 2 | 2.717 s | 1.278 s |
| Actual owner import | 4 | 1.738 s | 0.929 s |

Prepared bytes and final owner state match both the previous implementation and
each worker count. Each variant writes 1,239,680 journal bytes and selects 40
markets with zero working orders and recovery hold retained. Total owner-import
CPU improves at every matched worker count, but increases from 1.787 to 2.054 to
2.197 seconds as the optimized worker count rises. These are single warm samples;
worker memory counters are cumulative process peaks, not simultaneous totals.
Final evidence: `history-cpu-20261222-a/final-history-workers/` under the same
external runs directory. The earlier worker report remains the retained baseline.

An isolated storage comparison fully verified the same retained 126 MB backup
in 17.993 seconds before and 6.219 seconds after the decoder change, with the
same receipt. This is verification, not financial-state reconstruction. Warm
encoding of 90 representative payloads improved from 97.64 to 70.99 ms with
identical bytes. Its decoder measurement preceded the encoder-only cache change;
the complete final-source backup/replay measurements appear above. Reports,
profiles, the 50,000-case comparison and frozen sources are in
`/opt/grid-runs/store-codec-optimization-20261222-e6h23b5v/`.

These are finite synthetic measurements with warm filesystem caches on a shared
host, not exchange throughput or fixed-rate latency guarantees. The large
baseline overlapped development diagnostics and had higher host contention;
history CPU also fell from 80.631 to 44.676 seconds, and inline replay CPU from
51.905 to 24.448 seconds. Remaining costs include linear portfolio/roster scans,
exact financial validation, history reconstruction and roughly gigabyte-scale
rolling state. Most lower BUYs in the large workload were unattempted. The order
benchmark covers zero-fill invented acknowledgements only. Private CCXT sending,
actual account recovery, observed acceptance and deployment remain unavailable.

Final implementation digest:
`143a67cb1f15a387600a0f05ad0b58ec8588e5eb1e9aebbc43c686e396a972e9`.
The combined local regression passed **703 tests with no skips** in 96.76 seconds,
including C++ conformance, financial/recovery, storage, history-worker and CCXT
boundary tests. New acknowledgement cases compare sequential/grouped financial
state with owned inventory, uncertainty and pauses; malformed later reports admit
none of the group. Actual child-process exit after final fsync and cancellation
during final commit recover the entire durable group without resend authority.
History edge cases retain complete validation outside the requested window and
exact features across gaps and review boundaries. Ruff and formatting checks
passed; strict mypy passed 32 source/test files. The implementation digest was
unchanged before and after the combined run, and the C++ reference remains the
immutable snapshot documented below. Command, raw output, JUnit results and
source/reference receipt are in `/opt/grid-runs/python-cpu-final-20261222/`.
No exchange requests, credentials, real/sandbox orders, deployment or paid GitHub
features were used for this optimization and validation.

### Bounded batches and multiprocessing — 2026-12-22

The owner requested optimized multiprocessing batches and smoke tests. Financial
state still has exactly one Python owner and binary writer. Multiprocessing is
used for independent, read-only history preparation; order transport uses bounded
async I/O. No CCXT instance, financial state, journal descriptor or account lock
is passed into a child, and no native/legacy runtime was changed for this work.

The original `Runtime` accepted `attempt_batch` with 1–64 distinct command IDs.
The [current offline limits](#wider-offline-batches-and-parallel-valuation--2026-12-22)
supersede the original counts below. Every command
passes the existing ownership, reservation, selection, generation, spread and
freshness checks before any attempt is marked. All attempts are then committed
in one fsynced binary record before any transport call. A failure during that
commit returns no send authority. After a crash, every complete committed attempt
remains attempted and unavailable for automatic resend, even if transport had
not started. This is grouped durability, not an atomic exchange transaction.

`grid.live.execution.OfflineBatchGateway` accepts one distinct explicit
`SyntheticAccount` per configured venue. It originally had one active batch, at most 64
commands, default global concurrency 8 and per-venue concurrency 2, with a
15-second timeout per transport operation. Counts are configurable within the
tested bounds. BUY dispatch has no dependency on the first BUY filling. Queued
members recheck the owner's current risk after acquiring a transport slot; a
pause, revoked selection or uncertain order cannot authorize an old queued send.
An individual transport failure/timeout is marked unknown before its slot is
released. Successful zero-fill responses are posted through the sole writer in
input order. If the owner becomes unavailable, waiting sends stop and all tasks
are joined. Successful peers retain their attempted ownership for recovery;
nothing is blindly retried. Caller cancellation retains the admitted task.
Close the gateway before closing its owner.

This gateway admits only exact zero-fill synthetic acknowledgements. It refuses
orders with previously committed fills during batch preflight and rejects
nonzero returned fills without posting them. Real fill chronology, private CCXT
batch capabilities, rate-limit evidence and authenticated sending remain outside
this synthetic sender. Existing fill handling, cancellation finality and aggregate
SELL replacement continue through the original owner/reducer. Compact observation
receipts avoid assembling a full universe status after every acknowledgement;
financial validation and durable posting are unchanged.

`Owner.import_histories(jobs, workers=2, timeout=120)` accepts at most 64 distinct
markets and 20 million raw minute records in total. Each file is fully checked,
including records outside the requested window, against its supplied SHA-256,
source identity, layout and OHLC constraints. Each requested window spans at
most 31 days. Workers use explicit `spawn`, at most four processes and one
outstanding job per process; inputs and replies use bounded raw-binary messages.
One-file/one-worker requests use a serial reader outside the financial writer.
The batch deadline is at most 120 seconds. Failures, partial IPC replies, worker
death, deadline expiry and cancellation require worker cleanup before return.
The worker IPC and cleanup use a dedicated bounded thread pool, so blocked
responses cannot occupy the reaper's slot or freeze the event loop. Logical
deadlines assume responsive local storage; kernel-uninterruptible I/O is outside
the tested cleanup guarantee.

The owner captures market history positions before preparation and checks all
positions, source identities and prepared bars again before admission. A changed
position or invalid source admits none of the batch and keeps the owner usable.
Sources are then committed in declared order through normal binary bar records.
A storage failure can leave a durable prefix; reopen replays exactly that prefix.
Recovery reads committed bars and never reruns multiprocessing jobs. The owner
remains available during CPU scanning; final bounded admission is serialized.
Canceling an importer cannot abandon its admitted task, and owner shutdown joins it.

The CLI accepts a raw-binary encoded list of the same `import_history` requests:

```bash
uv run --locked gridctl live --state /absolute/paper-state \
  --config research/python_paper.example.json \
  import-history-batch /absolute/history-jobs.bin --workers 2 --timeout-seconds 120
```

Each job contains `market`, absolute `path`, `sha256`, `begin_ms`, `end_ms` and
`observed_ms`; encode the list with `grid.live.store.encode`. Markets must already
be registered in this owner. Repeat bounded batches for larger universes; venue
containers have no seven-venue limit. Configuration and reports remain readable;
runtime history, attempts, observations and recovery data remain raw binary. The existing
single-source CLI uses the same scanner. `history.py` and `execution.py` join the
implementation digest, so old states still require their original code; this is
not an automatic state migration or permission to weaken source checks.

The final order smoke workload uses seven independently funded invented venues,
126 full-grid BUY LIMITs and a fixed 10 ms synthetic acknowledgement delay. The
existing serial `OfflineGateway` and the new gateway use the same Python owner,
financial inputs, market rules and fee settings:

| Order workload | Serial | Batches |
| --- | ---: | ---: |
| Wall time | 2.426 s | 1.056 s |
| Journal fsyncs/records | 378 | 254 |
| Journal growth | 6,893,594 bytes | 4,763,900 bytes |

The observed speedup was 2.30×. Full normalized financial state, order ownership
and reservations matched exactly, and both journals verified independently.
Report and reproduction script:
`/opt/grid-runs/python-order-batch-final-si18hb0c/`. This is one warm run per
variant on a shared host (load 18.2–18.8), with possible overlap from the CPU
history benchmark. It is not exchange throughput or rate-limit acceptance.
The timeout applies to each transport operation, not the entire batch.

The history workload uses 64 synthetic 31-day raw minute files: 2,856,960 records,
68,567,040 input bytes, and 47,616 resulting hourly observations. Timings include
worker startup, full validation/hashing, binary IPC and worker reaping. Actual
owner-import timings additionally include admission and all binary journal writes;
owner setup and later ranking/recovery are outside that timed operation.

| History operation | One worker | Two workers | Four workers |
| --- | ---: | ---: | ---: |
| Preparation wall time | 3.774 s | 2.130 s | 1.144 s |
| Actual owner import wall time | 4.320 s | 2.717 s | 1.738 s |
| Preparation total CPU | 3.772 s | 4.198 s | 4.304 s |
| Owner import total CPU | 4.309 s | 4.767 s | 4.907 s |

Four workers gave 3.30× preparation and 2.49× import speedups in this workload,
while increasing total CPU use. Prepared binary bytes matched exactly, as did
owner funds, market rows, features and ranking. Every variant wrote 1,239,680
journal bytes, selected 40 markets, retained recovery hold and had no working
orders. Raw files, prepared binary replies, journals, source manifests, reproduction
script and report are in `/opt/grid-runs/history-multiprocessing-20261222-b/`.
It was one warm run per worker count on the same shared EPYC 7313/Python 3.13.18
host, load approximately 18–22. Memory observations are cumulative process peaks,
not simultaneous total memory. This validates full-file history preparation;
it does not measure or accelerate the previous 4,346-market journal recovery
workload. Preliminary measurements before lifecycle fixes remain preserved as
superseded evidence.

Final implementation digest:
`ebc03156cd23ec9cfca213a389719cf1067095b5359294076bbccf3f0cfbf365`.
The final combined local run passed **623 tests with no skips** in 107.14 seconds,
including **61 new batch/worker smoke and failure tests**. The new cases cover
atomic attempts before transport, real process exit after batch fsync, verified
backup restoration, per-venue limits, cancellation, pause/failure revocation,
failed owner posting, confirmed SELL cancellation/replacement, partial IPC replies,
worker termination, default-thread-pool starvation, shutdown, corrupt full sources,
stale completion, prefix recovery and binary CLI import. Existing C++ conformance,
financial, storage and CCXT boundary regressions also passed.

Ruff and formatting checks passed; strict mypy passed 31 source/test files.
The implementation digest was unchanged before and after the combined run.
Command, raw test output, JUnit results and source/reference receipt are retained
in `/opt/grid-runs/python-batching-final-20261222/`. No exchange requests,
credentials, real/sandbox orders, deployment or paid GitHub features were used.

### Python re-audit — 2026-12-22

The second Python audit found defects that the initial green suite did not cover.
Queued BUYs now recheck the current spread immediately before an attempt is
recorded, retaining their reservations on refusal. The admitted top-K range is
1–200; hourly history accepts 60/120/240-minute reviews and rejects 15/30-minute
reviews, matching the tested research contract. Ranking uses the completed review
epoch, not wall-clock milliseconds: a delayed tick cannot expire a return that
C++ still includes. A single immutable feature frame per market preserves the
120/240-minute boundary before later hourly closes enter the rolling stream.
It is derived from binary history on recovery; it is never financial authority.

Direct tests compare the Python reducer with the actual C++ library after every
event: partial fills, late cancellation fills, unknown orders, duplicate/conflicting
trades, BASE/QUOTE/TOKEN fees and rebates, proportional cost, full-grid reentry,
scope exits and fee-overrun posting. Actual `Simulator` runs cover legacy and live
precision, no creation-bar fill, 18 BUY fills, confirmed SELL replacement and a
second round. That comparison exposed two simulator valuation helpers narrowing
wide currency units to int64. Both now take `const Units&`; no execution convention
was changed to make the comparison pass. Existing direct research-sweep tests
cover ranking, full-grid admission, scarce separate-venue funds and scope cycles.

The immutable C++ reference is
`/opt/grid-runs/python-simulator-current-wjouokqo/build/`, with its source manifest
and `build-receipt.json` alongside it. `grid_backtest` SHA-256 is
`61d281d338a57bd94fe98fbba762b7b8601f7ffbb7800336a49cd239b26ec6b0`;
`libgrid_research.a` is
`ee55bc87c2a3f5f5c00690b58bcd90db170ab0aff66cb8b31f8a14eaa555d9fc`.
Its source manifest remained unchanged through the build. Concurrent research
edits raised its development top-K cap to 300 and changed equity reporting and
checkpoint validation; those later edits are recorded in the receipt and are
not silently included in this comparison. Python continues to reject top-K above
200 and research-only controls outside the admitted family. This is evidence for
P12 and the tested admitted policies, not every evolving research configuration.

The current-source numerical fixture checked 3,001 feature queries and 6,240 BUY
levels across 280 configurations. All BUY levels, costs and TP prices matched
exactly. Sampled top-40 membership matched; binary64/long-double differences and
arbitrary near ties remain as described above. Inputs and results are retained in
`/opt/grid-runs/python-cohesion-current-znarxgx8/numeric-feature-reference/`.

Persistence testing reproduced a valid old bucket head hiding a committed fill.
Replay/append now maintain bounded expected bucket heads and reject stale index
entries even when their stored checksum is valid. Journal size/identity, owner
lock identity and no-symlink directory checks detect tested replacement, rotation
and truncation cases. Full referenced-frame checks remain. The tests also reproduce
same-size corruption with identical filesystem timestamps: metadata alone is
explicitly insufficient to establish unchanged bytes.

A backup copies and synchronizes the journal, durably publishes its expected
sequence/chain/length receipt, then performs one full verification of the final
published bytes before reporting success. The owner no longer repeats that same
full verification. Receipt presence alone is neither proof of completed verification
nor activation authority. Failed/incomplete candidates remain inspectable and must
pass full verification/replay before use. Actual child-process exits cover the
journal-fsync-before-ack boundary for attempts and fills, and backup publication
boundaries. Restores retain unknown attempts, exact fill identity and recovery hold.

Storage faults, tests and limits are recorded in
`/opt/grid-runs/python-storage-reaudit-20261222.md`. Unrelated same-size corruption
need not be discovered by a missing-key lookup; complete replay/verification and
referenced-frame reads check payload bytes. A valid whole-frame rollback before
startup needs an independent anchor to be detectable. These local tests do not
certify hardware power-loss behavior.

Profiling removed redundant copies of already-detached status/command responses
and skipped portfolio arithmetic only for provably empty, zero-contribution
allocations. Returned mutable containers are isolated; reducer/committed-state
copies, current financial validation, uncertainty checks and fsync remain. A new
test confirms an unknown zero-inventory BUY still blocks global TP. The matched
workload includes 4,346 synthetic markets on seven independently funded venues,
3,306,516 closed hourly observations over 32 days, 40 full grids/720 BUY intents,
29 fills, aggregate SELL replacement, unknown cancellation and recovery. This is
substantially more representative than the earlier three-close fixture, while
remaining a finite synthetic workload with most lower BUYs unattempted.

The final combined suite passed **562 tests** with no skips in 86.39 seconds,
including actual C++ comparisons. Ruff and formatting checks passed; strict mypy
passed for 25 source/test files. Four modified long-review snapshot/reopen cases
also passed separately after their test-only extension. The frozen C++ executables
passed **4,861 sweep checks** and **63 engine checks**. Commands, test output and
JUnit results are in `/opt/grid-runs/python-reaudit-final-20261222/`.
The Python implementation digest was unchanged before and after the combined run:
`39d74b9be4a55ad77e26c708a7dca6d3f7db336a971f485aee62c42c16c2897b`.

The matched final-source measurements are retained in
`/opt/grid-runs/python-live-profile-20261222-c/`, using `before-source/` and
`final-after-source/`. Financial values, lots, fills, order states, scope cycles,
selection and commands matched exactly after normalizing only invented account
and run identities. Both results have SHA-256
`46b9e34fb95676e52bc080f6c58412aad18c19b32b0c62300858f1845e6635a9`.
Both consume the same 39,712,976-byte raw history corpus, SHA-256
`97a95d00bb7682233d54e87eab9a8339e5e9523c65a5f74fe5d587ccda306181`.

| Rolling-history operation | Before | Final source |
| --- | ---: | ---: |
| Initial history population | 60.463 s | 70.357 s |
| Ranking and full-grid admission | 1.829 s | 1.972 s |
| Mean unchanged tick, three samples | 107.3 ms | 61.9 ms |
| Seven BUYs, two partial fills each | 1.009 s | 0.602 s |
| Seven aggregate SELL acknowledgements | 0.529 s | 0.301 s |
| Seven additional BUY fill pipelines | 0.520 s | 0.327 s |
| Seven SELL cancellation confirmations | 0.568 s | 0.318 s |
| Unknown-cancel reconciliation and replacement | 0.215 s | 0.203 s |
| Seven replacement SELL partial-fill pipelines | 0.558 s | 0.324 s |
| Independently verified backup | 26.972 s | 14.294 s |
| Full inline journal replay | 44.584 s | 50.575 s |
| Fresh-process recovery | 41.405 s | 45.380 s |
| Recovery reconciliation | 0.512 s | 0.301 s |

Each unchanged tick appends **1,919 bytes**, with fsync retained. Batch timings
include attempts and observations, and sometimes command lookup; they are not
individual-fill latency claims. Backup/replay use approximately 126 MB of journal.
History population and ranking/admission are separate operations. Slower final
population, ranking and replay results are retained, not omitted. The final run
overlapped the local regression suite and other research processes; host load
rose from 0.79 to 17.09. CPU timings are retained separately. This shared-host
experiment cannot isolate the cause of every timing difference.

The inline replay harness retains its old closed owner through a profiling
method, inflating its peak memory. Separate fresh-process recovery took 45.380 s
with observed VmHWM of 1,087,640 KiB (about 1.037 GiB), compared with 41.405 s
and 1,084,428 KiB before. Exact recovered financial values and recovery hold
matched, with 4,346 markets and 713 working orders. See `final-results.md`,
`final-rolling-comparison.json` and `final-after-fresh-replay/report.json` in the
profile directory. The final source retains the completed-review
correction; the earlier `after-source/` snapshot and its faster measurements are
preserved separately and are not substituted for these final results.

Measurements use Python 3.13.18 on an EPYC 7313, warm filesystem caches, bounded
CPU/address space, and no network. There is no fixed-rate arrival or tail-latency
claim. Linear roster status scans, history construction, full replay and long-run
retention remain costs; this is not evidence that every bottleneck is eliminated.
Authenticated sending, actual account reconciliation, continuous supervision and
observed live acceptance remain unfinished. Earlier snapshots and failed fault
experiments remain available; no earlier evidence was overwritten.

### Initial Python conformance, recovery and performance evidence — 2026-12-22

The initial combined local run passed **496 tests** in 95.28 seconds, including
219 Python-owner tests, 16 shared CCXT-boundary tests, 257 existing exchange
tests and four CLI/boundary tests. Ruff passed and mypy reported no issues in
18 source/test files. The complete command and output are retained in
`/opt/grid-runs/sdk-audit-exception-jz2sq5ji/README.md` and `pytest-output.txt`.
That broad run used the additional actual reference executable at
`/opt/grid-builds/native-runtime/grid_backtest`, SHA-256
`e9accdc5d9269dbb368d7a4d75eb9f7c5a95521946ab19b1b69bea92189c547c`.

Two earlier combined runs failed only the legacy SDK report diagnostics:
the machine's pre-existing `/tmp/.git` made pytest's default output directories
violate the existing requirement that research outputs stay outside Git. The
captured exception was `research outputs must be outside Git`, before either
SDK experiment began. An exclusive `--basetemp` under `/opt/grid-runs` resolved
the failures. No output-policy, SDK, source-integrity or socket check was weakened;
the preliminary source-change hypothesis was not the established cause.

Direct comparisons with the actual C++ research executable cover complete BUY
grids and first aggregate SELLs under both precision modes, observed-history
ranking and venue seats, scarce-cash admission order, waiting-grid release,
venue/global TP, retained exit membership, global takeover and fresh reseeding
after recovery. All 15 cases passed with
`GRID_SWEEP_TEST_BINARY=/opt/grid-runs/equity-tp-top200-20261222/grid_backtest`.
That executable's SHA-256 is
`07c874c545bd7c3fc8a72c9058aefe567dfed98e3fe34bd6dec31135a659a87c`.
The tests are in `tests/live/test_cpp_conformance.py`; without an explicit
reference executable they skip, rather than claim a comparison.

A separate compiled-policy fixture checked 280 spacing/depth/precision cases:
all 6,240 BUY levels, ranking costs and TP prices matched exactly. Across 3,001
observed-feature queries, flags, anchors and DD30 matched exactly; the largest
absolute sigma7/T7/protected-score differences were respectively
`3.33e-16`, `4.56e-15` and `3.16e-16`. Both sampled top-40 rankings matched.
Final-source inputs, outputs, reference code and hashes are retained in
`/opt/grid-runs/python-live-parity-20261222/profile-fixture-optimized/`.
These finite checks do not erase the near-tie limitation above.

Binary tests cover interrupted and short writes, failed sync/publication,
complete unacknowledged commits, process exit after journal sync, corrupt or
truncated journals/indexes/receipts, ownership locks, restored unknown attempts
and independently verified backups. A separate native-code probe checked 19
codec vectors and bidirectional backup verification, including restoration of a
native-format fixture by Python. Its evidence is retained under
`/opt/grid-runs/python-store-native-compat-ilf9y6fi/`. The financial owner tests
also retain full-grid funding, cancellation finality, fee-overrun holds, exact
fill identities, atomic invalid-batch refusal, separate venue cash, bounded
queues and cancellation-safe shutdown. A two-position test explicitly blocks
global TP when an owned position lacks a fresh mark, even when an incomplete
valuation would appear profitable.

Profiling found repeated exact-string parsing and duplicate venue/global
portfolio arithmetic. A bounded 2,048-entry cache now stores only validated,
immutable numeric values; balances and decisions are always recomputed from
current state. Each allocation's contribution is calculated once, retaining
separate scope baselines. File sync, receipt verification and state isolation
were preserved.

The matched before/after Python workload used 4,346 synthetic markets across
seven venues, three observed closes per market, top 40 and 720 working BUYs:

| Operation | Before | After |
| --- | ---: | ---: |
| Initial ranking and admission | 2.247 s | 1.841 s |
| Mean unchanged tick, three samples | 269.4 ms | 107.5 ms |
| One OPEN observation | 207.2 ms | 91.7 ms |
| Full journal replay | 8.258 s | 6.626 s |
| Independently verified backup | 8.802 s | 8.848 s |

Each unchanged tick appended 1,919 bytes in both runs. Normalized funds, all
market rows and queued commands matched exactly before/after and against the
retained C++ fixture. The reports and CPU profiles are in
`/opt/grid-runs/python-live-parity-20261222/`, with the comparison in
`optimization-comparison.json`. That implementation digest is
`9b5bef38869c11e34afe396d648f99c8a56ef249d93570d2fe6d74ef82f88df4`.
Measurements used Python 3.13.18 on an EPYC 7313 host with fsync enabled, no
network or fills and no fixed-rate arrivals. They are neither a contemporary
Python-versus-C++ benchmark nor seven-venue acceptance. The optimized process
reported `/proc` VmHWM of 268,836 KiB and `ru_maxrss` of 349,872 KiB; retain both
observations rather than treating the smaller value as an absolute memory bound.

The CLI runs finite local operations. Authenticated sending, actual account
reconciliation, continuous trading supervision, long-running journal retention
and observed operational acceptance remain unfinished. A configuration flag
cannot enable these missing paths.

## Retained C++ implementation and evidence — 2026-12-19

Owner decisions recorded on 2026-12-19. These amend the imported PRD, ADR-0001,
master prompt and acceptance plan for the new runtime; those documents remain
verbatim. Existing research runs, Python engines and SQLite ledgers retain their
original contracts.

## Architecture and scope

C++20 owns strategy and configuration interpretation, exact financial state,
reservations, order lifecycle, recovery and binary persistence. Live and replay
must call the same C++ strategy functions. Python hosts the official pinned CCXT
asynchronous adapter and passes commands/observations without calculating grid
levels, ranking, position cost or take-profit. One process and one financial
owner suffice; no exchange services or second strategy implementation.

The source is the current `research-sweep` LIMIT engine, including its configured
ranking, grid depth and pair/venue/global TP with independent exit cycles. Its
assumed full fills are simulation behavior, not real execution evidence. Current
research source includes pre-existing working-tree changes, which must be
preserved during extraction. A price-only simulator cannot itself submit or
reconcile real orders.

Use one selected configuration across enabled exchanges. Scan/rank all eligible
active unleveraged spot USDT pairs, then trade the C++ configuration's selection.
Never interpret “all active symbols” as permission to fund every symbol.
Acceptance covers OKX, HTX, Gate, XT, BingX, KuCoin and Bitfinex with their full
dated eligible rosters; neither archived roster counts nor SDK capability flags
prove that coverage. Runtime venue containers must also work beyond seven venues.

Verified local binary history plus bounded CCXT backfill supplies ranking history.
Each symbol waits for the chosen configuration's actual history requirements.
Capital, account identities and the selected saved research configuration are
explicit inputs, not guessed production defaults.

The owner subsequently selected result UID `a9ec5f1be419a1daa8d8828edcba6255`.
It resolves through `/opt/grid-runs/rules-20261218-r4/qa.json` to `full-P12` in
`runs/24-ohlc-B1/plan.json`. The exact row and strategy plan options are saved in
[`research/live_profile_p12.json`](../research/live_profile_p12.json), with source
SHA-256 identities. Its settings are 5% spacing, 60% depth, 8% pair TP, 5% venue
TP and 2% global TP; protected/fixed ranking selects up to 40 with venue seats,
reviewed every 60 minutes over observed-bar features. Full grid posting,
independent minute TP cycles, portfolio freshness semantics, pair release and
minute/scope SELL repricing are retained in the receipt. The B1 historical rules
assumption and OHLC execution scenario are provenance, not live evidence.

## Approved order sequence

1. Reserve enough funds for the complete BUY grid and fees.
2. Submit all eligible BUY LIMIT orders.
3. Once confirmed fills produce a sellable quantity, place the single aggregate
   take-profit SELL.
4. As additional BUYs fill, update that SELL through confirmed cancellation and
   replacement.

The first BUY is an ordinary member of the funded grid. Its acknowledgement or
fill does not gate submission of lower BUYs. Insufficient funds leave the symbol
waiting for its complete grid; no budget-driven truncation or lot enlargement.
Configured eligibility rules can still exclude invalid or already-crossed levels.
All eligible intents and their reservations commit before dispatch. Individual
requests may finish in any order; “submit all” is not an atomic exchange batch.

A SELL uses only confirmed, fee-adjusted, allocated base inventory. Pending BUYs
are not inventory. A partial BUY below SELL minima remains tracked until enough
confirmed inventory exists. The aggregate SELL slot remains occupied through
submission uncertainty, partial fills, cancellation and reconciliation. A cancel
request, timeout, or order-not-found exception is not terminal evidence. A final
terminal report must agree with identified committed fills before the slot and
remaining reservation can be released. A replacement is calculated from the
inventory remaining after those fills, including buys arriving during cancel.

## Storage and recovery

All new runtime records are raw binary: financial transactions, orders, fills,
audit, market/history observations and recovery state. Readable configuration
and reports are permitted. SQLite, JSONL and MessagePack financial journals do
not satisfy this new contract. Original files and archived formats are retained.

Use a single append-only transaction journal with explicit versioned encoding,
bounded lengths, sequence numbers and checksums; do not serialize native C++
struct memory. Fsync each committed transition before exposing commands. Persist
each submission attempt before calling transport. Reopening does not resend
attempted orders. Reconciliation must prove their outcomes first. Process locking,
exact duplicate detection, corruption/torn-write refusal and disk-failure behavior
are part of the financial contract, not optional optimizations.

## Validation and activation

Offline implementation is authorized. Tests must cover full-grid funding,
out-of-order BUY acknowledgements/fills, SELL minima, fill-during-cancel,
duplicate/reordered observations, unknown sends, exact fees, crashes and restart.
Extraction must preserve current research results under its declared fill model.
Shared arithmetic alone does not establish shared ranking/portfolio lifecycle or
complete live/backtest parity; report each integration boundary explicitly.

No exchange requests, account access, real/sandbox orders or deployment are
authorized by this amendment. The old completed public hour is not reusable.
The observed soak, account/venue evidence and explicitly approved live canary
remain required. GitHub Free only; local checks are the current validation path.

## Implemented order-lifecycle increment

`cpp/backtest/sweep_order_policy.hpp` now holds the research sweep's exact market
rules, pair-parameter parser, geometric factors and basket TP pricing. The sweep
calls these functions directly. `EngineContext::sweep_orders` connects that order
policy to the existing C++ fill/cancel reducer and simulator, preserving the
original funded/legacy modes when the optional context is absent.

Initial admission builds the complete eligible grid on a private state copy.
Only a fully funded, capacity-valid transition exposes its BUY commands. Every
minimum lot reserves principal plus its explicit fee forecast; token fees require
allocated token funds. A SELL slot is retained even before inventory exists.
The planned research anchor remains fixed if a lower BUY fills first. Actual
fills maintain gross principal separately from fee-inclusive cost, so research
percentage TP is not replaced with the older funded engine's absolute net target.
Partial fills can accumulate until a valid SELL is possible, without increasing
the individual BUY lot. That inventory can remain unsellable if no more fills
arrive. Partial/late SELL fills reduce owned inventory and basis before replacement.

This is a pure, in-memory execution transition. It neither commits a journal nor
sends an order. Atomic transition construction is **not** a crash-durability claim.
The first production writer must commit the entire transition and the subsequent
send attempt before transport. The full research-plan importer, ranking and
venue/global controller are not yet connected to this fill-aware execution path.
The selected profile receipt deliberately cannot enable live trading.

Useful repository components retained for the next integration are the exact
C++ numeric/history and feature readers, the sweep's selection/independent-TP
controller, the C++ reducer and delayed simulator, Python unified CCXT readers
and numeric fixtures, immutable client-ID/recovery tests, and local operator
controls. The old SQLite writer is a behavioral reference, not the new storage
implementation. This repository inventory is not a line-by-line security audit.

### Local validation, 2026-12-19

Work is uncommitted on `i8/public-paper-hour`, based on `c8a5cd5` plus the existing
dirty research tree. No PR or push was made. The pre-existing research changes
remain present. Generated builds and test data are outside Git; no historical
archive or previous published result was changed. Exchange methods probed: none.

| Check | Observed result |
| --- | --- |
| Pre-extraction Debug build and CTest | 14/14 passed |
| Final Debug build, warnings as errors, CTest | 15/15 passed, 43.02 seconds |
| New native sequence test | 4,861 assertions passed, including simulator integration |
| ASan/UBSan native lifecycle and existing engine tests | 2/2 passed, 2.63 seconds |
| Existing prepost, nonempty TP, market-rule, token-unit, independent-cycle and I0-boundary pytest cases | 94 passed initially; the remaining case passed on rerun |
| Frozen-build P12 comparison | 4/4 passed, 14.32 seconds; exact financial rows, trade traces and binary series/configuration bytes matched |
| Ruff and mypy for the new comparison test | Passed; mypy uses `MYPYPATH=/opt/grid/src` |
| `git diff --check` | Passed |

The one initial regression failure was the runner correctly detecting that its
executable changed while a separate build relinked it. Rebuilding stopped and
that exact case passed with an unchanged executable. The first new comparison
fixture also failed admission because observed-bar metadata used the older cache
schema; the fixture was corrected to the existing v2 contract, with no relaxed
engine checks. A first mypy invocation lacked the source search path; the explicit
source path resolved it. These initial results are not reported as clean passes.

The comparison uses 70 invented markets on seven venues, both OHLC conventions,
and both fixed-tick and significant-digit rules with the selected P12 settings.
Native execution also tests 40 synthetic venue names. These are bounded regression
fixtures, **not** the required all-active-symbol acceptance or live venue evidence.

Executable SHA-256 identities:

- Pre-extraction: `a80a8570cf81572254011c334d86f93ca375a369548c93070733adea0d004016`.
- Final candidate: `05d356a3fca51da5e225298a18cd98d267e6122995e30197c4f82b60686b0bb8`.

Reproduce from `/opt/grid` using existing local tools:

```sh
/opt/grid-tools/module1/bin/cmake -S cpp/backtest -B /opt/grid-builds/live-sequence -DCMAKE_BUILD_TYPE=Debug -DGRID_PYTHON=/opt/grid/.venv/bin/python
/opt/grid-tools/module1/bin/cmake --build /opt/grid-builds/live-sequence -j 8
/opt/grid-tools/module1/bin/ctest --test-dir /opt/grid-builds/live-sequence --output-on-failure -j 4
GRID_SWEEP_BASELINE_BINARY=/opt/grid-builds/live-sequence-baseline/grid_backtest GRID_SWEEP_TEST_BINARY=/opt/grid-builds/live-sequence/grid_backtest .venv/bin/python -m pytest -q -p no:cacheprovider tests/research/test_shared_sweep_execution.py
```

Do not rebuild an executable while a check is using it. The frozen baseline build
is local evidence; rebuilding it from the modified tree would invalidate that
comparison. Sanitizer reproduction uses a separate Debug build with
`-DGRID_SANITIZE=ON`, targets `grid_sweep_execution_tests grid_engine_tests`, then
CTest restricted to `^(grid_sweep_execution|grid_backtest_engine)$`.

Rollback must remove only this increment's changes, including its optional context,
shared-policy extraction, tests and documentation. Do not reset the whole dirty
`sweep.cpp` or CMake files: they also contain the owner's earlier research work.
There is no installed runtime, live state migration or service to roll back.

## Binary owner, portfolio and CCXT integration

The subsequent owner instruction was “Please implement the plan”, followed by
“every venue will be funded separately”. The linked
[funding discussion](codex://threads/01a1eefb-340a-7123-8583-428213508c54)
specifies isolated venue wallets and no transfers. The research implementation
now lives in `sweep_venue_funding.inc`; both paths use `venue_funding.hpp` for
cash admission. Research compares equal shares against an allocation based on
the preceding 30 days. Neither that allocation procedure nor the study's
10,000 USDT total is an implicit runtime setting. Runtime configuration explicitly
names one allocated account and USDT balance per venue. Released cash and SELL
proceeds return to that same venue. Insufficient cash leaves the entire grid waiting.

`native_runtime.cpp` connects the selected P12 family to the existing C++ reducer.
The observed-bar accumulator, protected score, exact fixed-weight ranking cost,
tie breaking, top-K venue seats, grid economics and net TP predicate are shared
with research. The runtime uses dynamic venue maps, persistent allocation ownership,
confirmed fills and independent venue/global exit episodes. Global takeover keeps
the original exit time. An episode completes after its final allocation settles,
not once per constituent SELL. Uncertain order/accounting state prevents a new
scope TP decision. Physical execution still differs from historical full-fill
assumptions: confirmations, partial fills, cancellation finality and fee settlement
are required. The whole coordinator is not a drop-in replacement for the existing
research sweep, and frozen research comparisons alone do not establish live parity.

Financial coefficients use the existing bounded wide integer implementation,
with exact currency quanta. Legacy int64 callers use checked narrowing. Only
dimensionless ranking statistics use floating arithmetic. Runtime feature queries
are journaled so restart reproduces accumulator trimming across idle periods.

### Files and recovery

One C++ owner holds the journal lock and an account lock across state directories.
Python uses one bounded worker to call it through a small C ABI. JSON is an
in-memory ABI representation; runtime persistence uses the explicit binary codec.
Decimal coefficients, lengths, sequence numbers and frame versions have defined
representations. No new SQLite database, JSON-lines journal or Python strategy exists.

| File | Purpose |
| --- | --- |
| `transactions.bin` | Authoritative append-only journal, sequence and SHA-256 chain, fsync before commands escape |
| `lookup.bin`, `lookup_heads.bin` | Rebuilt binary hash buckets for durable fill identity lookup; full keys are compared |
| `checkpoint.bin` | Atomic checksummed state snapshot; currently diagnostic, not a restart shortcut |
| `backup.bin` | Receipt for an independently verified exclusive backup |
| `owner.lock` | Single-owner process lock |

Restart validates and replays the entire journal. The journal is retained; this
increment does not prune segments or trust a checkpoint in place of replay.
Torn frames, checksum/sequence failures and partial checkpoint files stop the
affected operation and remain on disk. A rejected runtime call poisons the owner
until reopen and records a refusal without saving tentative financial effects.
An I/O failure cannot release a send command. An attempt committed before a crash
is never automatically resubmitted. Exact client/exchange identities, complete
cumulative fills, actual fees and strictly ordered new trade timestamps are checked
before financial posting. A fee overrun that the allocated venue can cover is
posted and retains its accounting hold. Unpostable observations remain refusal
evidence; operators must resolve them, not discard the hold.

Running intent and explicit pause persist. Every reopen starts under recovery.
Only the finite synthetic account path can currently prove current owned orders,
allocated quote and base balances, and an exact open-client roster. Public data
cannot clear this hold. Unknown outcomes retain reservations. The fake gateway
records an attempt before dispatch; only a confirmed canceled order with final
fills allows its aggregate SELL replacement. An unsent intent can be revoked
locally because the durable attempt proves that it never escaped.

### CCXT and local commands

`src/grid/native` is the Python I/O bridge. It uses pinned official asynchronous
CCXT, one persistent client per venue, documented string numeric mode and the
existing exact-book correction. The old public adapter shares these numeric
helpers. CCXT remains responsible for exchange parsing. The new public factory
has no credential arguments; private methods stop before signing. All HTTP passes
through the existing bounded transport. HTTP refusals, byte limits and deadlines
halt a client; no automatic request retry is added.

`collect` reads complete spot catalogues and records every admitted active USDT
candidate, including waits for unavailable market rules. Naming filters reject
known leveraged-token patterns; absence of a suffix does not verify the product.
`product_verified` remains explicit. Unknown minima, side-specific constraints and
unsupported precision cannot silently become executable rules. Public observations
and configured paper fees are not account acceptance. Bounded OHLCV warmup uses
only closed bars. Markets without enough actual history remain waiting. Binary
history import uses the existing immutable 24-byte OHLC reader, verifies the full
file's hash and rejects invalid records before admitting any observations.

```sh
gridctl native --library /opt/grid-builds/module1/spot-current/libgrid_native_runtime.so \
  --state /opt/grid-runs/MY-NATIVE-STATE --config /opt/grid/research/native_paper.example.json status
gridctl native --library /opt/grid-builds/module1/spot-current/libgrid_native_runtime.so \
  --state /opt/grid-runs/MY-NATIVE-STATE --config /opt/grid/research/native_paper.example.json \
  import-history --market okx:BTC/USDT --source /ABSOLUTE/SOURCE.bin \
  --sha256 VERIFIED_SHA256 --begin-ms BEGIN --end-ms END
```

The example has zero allocated cash on every venue. Use explicit invented balances
for offline order tests. `status`, `pause`, `checkpoint`, `backup`, `verify-backup`
and `import-history` are local operations. `collect` makes public requests and is
bounded by the approved 256 attempts/128 MiB per venue and 15-minute overall limit.
Its `--history-pages-per-venue` bounds warmup, not catalogue discovery. The command
prints a readable report; underlying observations/audit stay binary. Keep the
exact configuration and native library identity with a backup. Configurations
and library identities cannot be silently changed when reopening an existing journal.

### Current limits

Actual exchange account transport and order submission remain unavailable. The
only order sender is the explicitly typed synthetic account. Venue-specific client
ID acceptance, private history pagination/settlement evidence, authenticated
balances, hot market-rule retirement, long-running resource/soak acceptance and
live activation remain open. Current in-memory order/fill retention is bounded;
reaching those limits stops admission, rather than dropping ownership records.
The binary lookup does not yet authorize pruning those records. The native owner
uses an explicit event clock; an eventual authenticated driver must advance it
and prove current observations before sends. No services were installed, account
funds moved or exchange orders placed.

### Integration validation, 2026-12-19

Local Debug CTest passed 16/16 in 48.40 seconds. The broader Python run passed
328 tests in 193.29 seconds: native integration, existing exchange parsers and
intercepted SDK builders, boundary checks, frozen P12 comparison, selection and
the new research venue-funding tests. After the final account-identity validation
and catalogue-row fix, the targeted run passed 32/32 in 10.53 seconds and the
three affected native CTest targets passed in 1.29 seconds. The final allocation-wide
fill-ordering guard passed 33/33 targeted tests in 10.89 seconds. Ruff, strict mypy for
the bridge/shared transport/tests, and `git diff --check` passed. ASan/UBSan passed
both native targets in 4.36 seconds (including leak detection) and all 13 Python
runtime integration cases in 15.35 seconds. The Python sanitizer invocation
preloads both libasan and libstdc++, with leak detection disabled only for that
interpreter process. Preloading libasan alone initially failed its C++ exception
interceptor check; no application memory defect was reported by the corrected run.
Concurrent Debug/sanitizer runs also exposed identical test account names across
different output roots; the account lock correctly refused the second owner.
Fixtures now derive distinct account names from their full temporary paths.

Tests cover the complete pre-funded BUY grid, verified partial/duplicate fills,
confirmed cancel/replacement, global episode completion, local fee-overrun holds,
immutable config identity, duplicate account owners, canceled Python callers and
queue limits, corrupt/torn binary storage, collision-chain lookup, refusal to
truncate hard-linked inputs, exclusive verified backup and abrupt process exit.
Forty synthetic venues exercise dynamic containers and cash isolation. The P12
frozen comparisons still match both OHLC conventions and both precision modes.
They do not certify physical fills or production throughput.

An early SDK regression invocation could not publish its report because this
host has an unrelated `/tmp/.git`. Running the same checks with a new output
directory under `/opt/grid-runs/` passed; the protected-output check was not
weakened and the unrelated Git directory was left intact. Initial compile/test
failures found and corrected the native test name, SDK request signature,
Bitfinex precision/numeric sort, a shadowed index variable, and a history fixture
with an invalid zero timestamp. These earlier runs are not counted as passes.

The bounded public validation retained both attempts:

- `/opt/grid-runs/native-public-20261219-01`: 9 GETs, 6,439,146 response bytes.
  An unsupported row stopped processing of the remaining HTX/Gate rows.
- `/opt/grid-runs/native-public-20261219-02`: 9 GETs, 6,439,097 response bytes.
  All seven catalogues were processed after the row-level refusal fix. Six HTX
  and six Gate rows were recorded as malformed; no validity was invented.

Both attempts together used at most six HTTP calls on any venue, 18 in total,
with 12,878,243 response bytes. Filesystem observations span 02:02:16–02:03:46
Asia/Tokyo on December 19; the per-run monotonic deadline was 15 minutes. This is
a short connection/roster check, not sustained feed or soak evidence.

| Venue | Recorded spot-USDT candidates | Public rule outcome |
| --- | ---: | --- |
| OKX | 499 | Required minimum/rule evidence unavailable |
| HTX | 611 | Required rule evidence unavailable |
| Gate | 1,527 | Required rule evidence unavailable |
| XT | 292 | Required rule evidence unavailable |
| BingX | 537 | Required rule evidence unavailable |
| KuCoin | 813 | Paper rule mapping available; one history page and book checked |
| Bitfinex | 67 | Precision/rule mapping not admitted |

Total: 4,346 candidates. One KuCoin symbol was history-ready and selected in the
paused ranking preview; 812 other KuCoin candidates still needed history, and
3,533 candidates lacked admitted rules. The chosen public source supplied fewer
symbols than archived research rosters; counts are dated observations, not fixed
configuration limits. Running remained false, recovery remained held and all
allocated balances were zero. This does not complete all-symbol trading acceptance.

The second run's 20,971,238-byte journal was reopened and backed up independently:
sequence 4,371, chain
`6a2f487e44826253a203ad57a36159ff3e5fdb5687c13028e809103f4e4a7f6b`.
The backup remains inactive. Its exact library and configuration are retained
beside the report; the public-run library hash is
`1c5e89683c52caef62073f3909d088aec0b01b6ad03688d22a86d0b0b3d58f9e`.
The final account-identity and allocation-wide fill-ordering guards produced native library
`adde564afa60b65f3fb0ba1f042b2056d58e68718ad05d30c005c845c86aceb3`.
The candidate research executable hash is
`c6651a677941c907bd0e4ae644825db47ac3c9fc630f469d6f585fd067aec96e`.
No additional exchange request is needed to reopen the preserved public evidence.

Reproduce the broad local suite using a fresh absolute temporary output directory
outside Git, the current Debug library via `GRID_NATIVE_LIBRARY`, and the frozen
and candidate executable paths via `GRID_SWEEP_BASELINE_BINARY` and
`GRID_SWEEP_TEST_BINARY`. Run `tests/native`, `tests/exchange`,
`tests/test_i0_boundaries.py`, `tests/research/test_shared_sweep_execution.py`,
`tests/research/test_sweep_venue_funding.py` and
`tests/research/test_sweep_portfolio_selection.py`. Never rebuild an executable
while these checks are using it. All work remains local and uncommitted alongside
the owner's pre-existing research changes; no hosted CI or paid GitHub feature
was used.

### Verification and profiling follow-up, 2026-12-19

The follow-up audit found defects that the earlier green suites did not cover.
Those earlier passes are not evidence that the defects were absent:

- A future-dated book in the current minute could contribute to portfolio TP.
  Valuation now requires a book at or before the event clock and inside both the
  configured freshness window and the current minute.
- A queued placement could escape after its market rules expired. Dispatch now
  checks original rule observation freshness as well as current book evidence.
- Replaying an old terminal SELL after a new round began could revoke the new
  round's unattempted BUYs. Revocation now applies only to the SELL's first
  terminal transition. Exact duplicate fills remain idempotent.
- Backup verification previously checked the journal but ignored its published
  receipt. Complete-frame truncation could therefore pass. Verification now
  requires the exact published byte length, sequence and chain; missing, malformed,
  mismatched or unfinished publication receipts cannot pass `verify-backup`.

Restore replay validates a retained backup's anchored prefix before returning an
owner; subsequent committed records may extend that prefix. A missing journal
alongside runtime artifacts refuses startup instead of creating an empty financial
history. New state and backup directories fsync their parent entries. Backup
destination creation is exclusive; pinned directory descriptors, no-symlink opens
and refusal of parent traversal keep subsequent file operations on that directory.
The 60-check native storage/runtime run passed under strace. Assertions over the
trace confirmed parent fsync after all eight new directories, directory fsync
after four atomic publications, and success of all 56 fsync calls. Evidence is in
`/opt/grid-runs/native-storage-fsync-ib_yivl3/verification.json`.

These checks do not establish hardware power-loss behavior or arbitrary rollback
protection. A hash chain alone cannot detect removal of complete trailing frames
from an ordinary journal without an independent retained anchor. The diagnostic
checkpoint is still not a recovery shortcut. Restore still requires the original
configuration and native library identity and starts under reconciliation hold;
there is no automatic binary-upgrade migration.

Configuration admission now calls shared research helpers for aggregate pair
half-point percentages, venue/global TP ranges and allowed review intervals.
Unsupported nested selection fields and eligible markets without rules fail at
intake. Null scope TP retains the research meaning of disabled. The research-only
`record_portfolio_phases_v1` boolean is retained as provenance; the native owner
does not produce the research CSV phase report. This is a supported profile subset,
not an assertion that every research experiment is a runnable native configuration.

The genuinely shared policy covers market rounding/minimum lots, geometric
factors, pair TP, ranking cost/features/score/order/venue seats, the net TP predicate
and venue admission. Research and native execution still have different fill
adapters and portfolio coordinators. Isolated venue cash is enforced in the native
owner; reuse of `venue_funding.hpp` does not mean that the entire new research
wallet controller is shared. No Python strategy duplicate was introduced.

Profiling used frozen before/after shared libraries and the same seven synthetic
venues, 4,346 eligible markets, 40 selected allocations and 720 working BUYs.
Three unchanged ticks, an attempted order, an OPEN report, backup and full replay
were measured. The retained script and measurements are under
`/opt/grid-runs/native-profile-20261219-a/`. The baseline is a Debug build;
same-build comparisons must not be represented as Release or hardware acceptance.
Perf showed native big-number work and redundant serialization/scans, rather than
Python strategy work or fsync latency. The 40-market syscall sample spent about
4.3 ms across 138 fsync calls for the complete workload.

The runtime now prepares ranking factors once, tracks active allocation capacity,
evaluates working allocations between ranking reviews, omits byte-identical saved
allocation snapshots, and journals command changes rather than the whole outbox.
The existing state serializer is used directly instead of computing and parsing
the full observation report, which redundantly included working orders. Python
serializes each queued request once. Financial validation and fsync remain in the
path; snapshot caches advance only after successful durable append. Journal record
version 2 carries command deltas; the reader retains version 1 snapshot support.

The matched 4,346-market measurements are:

| Operation | Frozen Debug baseline | Optimized Debug | Final Release |
| --- | ---: | ---: | ---: |
| Initial selection | 52.886 s | 4.755 s | 1.057 s |
| Unchanged tick, mean of three | 14.014 s | 0.581 s | 0.138 s |
| One attempted order | 101.3 ms | 6.9 ms | 1.7 ms |
| One confirmed OPEN report | 3.371 s | 0.569 s | 0.138 s |
| Verified backup | 14.575 s | 7.491 s | 1.250 s |
| Full journal replay | 16.164 s | 8.120 s | 1.158 s |

Three unchanged ticks append 5,757 binary bytes, down from 23,405,565 bytes.
Whole-workload journal size fell from about 87.23 MB to 47.68 MB. The optimized
Debug cache raised maximum sampled process RSS from 281,676 to 315,944 KiB
(about 33.5 MiB more); final Release VmHWM was 309,284 KiB. Measurements include
the Python bridge. Debug population was roughly unchanged at 16.6 versus 16.9
seconds. The 40-market Release sample averaged 47.7 ms per tick. These finite
warm-cache samples ran on an AMD EPYC 7313 host shared with other research jobs;
they are not latency percentiles, quotas, sustained traffic or soak acceptance.
The profile script, raw state, semantic comparisons and exact frozen library
identities are retained in `native-profile-20261219-a/results_summary.md` and
`manifest.json` under `/opt/grid-runs/`. Final Release library SHA-256 is
`1d77f74b4597f6c29f014891a10cd53fff1cce574bfe67df33cd0b6637627eae`.
Final Debug library SHA-256 is
`ad5574c7b98b7baadc6c17c3860fe5c4fb9ead1450050837386f1982cb24e89c`;
its research executable is
`7abd82f0e7dcae948194deb21a521c82107f6f47e23f5f49b71795de77a6ddd6`.
Release uses `-O3 -DNDEBUG` without fast-math, LTO or sanitizers. It is built
locally at `/opt/grid-builds/native-runtime-release-audit`; it is not deployed.

Financial, selection and command comparisons matched the frozen baseline in
both workloads and both optimized build types. Only random identities,
diagnostic waiting text and absent versus zero cycle-baseline entries are
normalized. The performance workload has no fills. Separate differential tests
compare exact filled-cycle funds, commands and scope decisions across native
versions, including partial BUYs, SELL replacement and independent venue funding.
Direct native/research conformance compares all 18 initial BUY prices/quantities
and the first aggregate TP SELL under matched P12 rules and 0.2% fees, for both
fixed ticks and significant-digit precision. It controls eligibility to one asset;
it does not prove whole-universe ranking or complete coordinator equivalence.

The broad optimization regression run passed 340 Python tests in 193.40 seconds.
The final admission-only alignment preserves research top-K 1..92 and optional
venue-seat semantics, independently of how many venues/symbols may be scanned.
After those guards, 25 focused cohesion/conformance tests passed in 9.91 seconds.
The final native/CCXT, frozen research, venue-funding and portfolio-selection
regression run passed 94 tests in 134.49 seconds. These suites overlap; their
counts must not be added as distinct tests.
Mixed version-1/version-2 format recovery is exercised through a controlled C ABI
fixture while normal `Owner` binary upgrades remain rejected. Final ASan/UBSan
native targets passed 2/2 in 3.47 seconds with leak detection; the Python runtime
and cohesion cases passed 34/34 in 17.81 seconds with the previously documented
dual preload and interpreter leak detection disabled. Ruff, formatting, strict
mypy with explicit package bases, and whitespace checks passed. The first mypy
invocation without explicit package bases rejected duplicate module names; it was
a test-discovery invocation error, not a passing check.

Remaining CPU sampling still attributes substantial time to state serialization
and parsing (overlapping inclusive samples: allocation serialization about 49%,
JSON parsing 24%, state rendering 16%). Removing that boundary would require a
deliberate shared snapshot-interface change. These improvements do not claim that
every possible bottleneck is eliminated. Full research/native portfolio parity,
private CCXT sending/reconciliation, real venue acceptance, long-running retention
and hardware failure behavior remain open. No new exchange requests were made.

The corrected final verifier also reread the retained
`/opt/grid-runs/native-public-20261219-02/backup`: `backup_verified=true`,
20,971,238 bytes, sequence 4,371 and the original chain recorded above. Before/
after SHA-256 checks confirmed that both source files were unchanged. The receipt
remains inactive. This independent read used an isolated temporary owner and is
recorded in
`/opt/grid-runs/native-retained-backup-audit-trklrghg/verification.json`.

### Second audit: complete cycles and structured state

The second pass uses direct native/research comparisons over generated raw binary
price histories and the research engine's actual observed-bar feature generation.
`tests/native/test_portfolio_conformance.py` found and now covers three strategy
differences beyond the first audit's one-position order comparison:

- At a common decision instant, research admits the selected markets in source-ID
  order. Native previously admitted them in rank order, funding a different symbol
  when a venue could afford only one complete grid. Ranking still chooses top-K;
  source-ID order now determines admission among those selected markets.
- Research keeps eligible selection membership while a venue/global exit is
  pending, including at an intervening ranking review. Native discarded it. The
  native exit flags now block BUY admission without erasing ranking membership.
- Completed scope exits use a fresh seed at the next eligible observation, rather
  than ordinary pair reentry below the last SELL or a wait until the next review.
  A durable `sweep_reseed` flag arms only after every owned order and position in
  that allocation is confirmed settled. A later decision still requires fresh
  facts and the full grid budget; successful atomic admission consumes the flag.
  Ordinary pair reentry remains anchored to its last executed SELL. Fill records
  and the historical last SELL price remain intact.

The 11 direct portfolio cases passed on the reseed candidate. They compare
ranking/venue seats, duplicate assets and ties, scarce venue cash, 17 confirmed
BUY cancellations before funding a waiting grid, exact per-venue cash, absent/
venue/global TP, venue-to-global takeover, pending-exit ranking and completed-scope
reentry. Reentry is tested both continuously and after restart/reconciliation,
including exact new-cycle peaks, realized PnL and spendable cash. Evidence is in
`/opt/grid-runs/native-portfolio-conformance-k7atv7o1/reseed-tests/`.
The old-native differential deliberately excludes its erroneous post-scope
selection flag while still comparing all financial values, commands and cycle
decisions through the original liquidation; direct research tests are the oracle
for the corrected membership and subsequent reentry.

The audit also reproduced future-dated market rules creating ranking decisions
and reservations before their observation time. Ranking and admission now require
current rule evidence. UTC inputs require bounded integer timestamps, avoiding
signed arithmetic overflow or truncation of fractional timestamps. Binary float32
price bits require an unsigned integer within 32 bits; negative or oversized
integers can no longer wrap to a plausible price. These are intake refusals before
the invalid observation is committed as usable history. The global scope name
`*` cannot also name an allocated venue.

Portfolio valuation now visits each allocation once and contributes its exact
valuation to global and eligible venue totals. It preserves separate cycle peaks
and realized baselines, includes pending venue exits in global valuation, and
excludes pending global exits from both. Marks and fee estimates are calculated
once per allocation; zero amounts do not perform redundant big-number conversion.
This removes the previous scan of the full roster for every enabled venue.

The shared C++ state schema now builds native structured values directly, removing
the text-render/parse round trip. The same field builders feed a small text writer
for existing simulator traces. Field order, escaping, optional values, exact
decimal strings and signed/unsigned binary tags remain compatible. Thirteen rich
legacy records (34,122 bytes) are compared byte-for-byte; durable tests additionally cover pending reseeds,
insufficient funding and unchanged ordinary pair reentry.

An intermediate structured-tree implementation was rejected: it regressed active
40-market Debug ticks by 29% and legacy text rendering roughly fivefold. It is
retained only as profiling evidence. The accepted implementation avoids the
intermediate ordered tree and escapes data values while directly emitting the
fixed schema's field names. Measurements and frozen before/after libraries are in
`/opt/grid-runs/native-profile-20261219-b/`; these supersede the first audit's
remaining JSON-parser bottleneck, not its historical measurements.

Storage fault injection found a further publication boundary: a failed directory
fsync after `backup.bin` was renamed left a visible receipt that could appear
verified. Explicit backup verification now successfully fsyncs the opened receipt,
journal and destination directory, then rechecks file identities and name bindings
before returning `backup_verified=true`. It establishes durability at verification
time, without claiming that the original failed sync succeeded. Integrity-only
verification always reports `backup_verified=false`; verification does not activate
the backup or change its bytes.

The expanded native suite passed 71 storage/runtime checks. Independent syscall
interposition covers 10 I/O/process boundaries, three constructor interruption
points and two actual Owner/C ABI crashes after durable attempt or outbox-deletion
records. Reopening retains attempted status, does not requeue it, and preserves a
committed command deletion; derived indexes rebuild from the journal. Receipt,
journal and directory fsync failures each refuse verification; clearing the fault
permits a fresh verified result with unchanged file hashes. Evidence, failed
artifacts and syscall traces remain in
`/opt/grid-runs/native-storage-boundaries-6rge_apc/`.

The verified scope remains matched finite observations under the admitted P12
family. Research assumes complete fills and immediate final cancellations; native
execution must retain reservations through partial fills, uncertain submissions
and unconfirmed cancellations. Native also locks an asset while its orders may
still be active, whereas research's selection lock uses actual inventory. These
conservative execution differences are intentional. Unsupported research variants,
actual account fees, private CCXT transport/reconciliation, changed-rule retirement,
sustained operation and seven-venue live acceptance remain open. No exchange
requests, credentials, real/sandbox orders or deployment were used in this audit.

The final matched Release measurements (same workload and compiler settings) are:

| Operation, 4,346 markets / 40 grids | Previous Release | Second-pass Release |
| --- | ---: | ---: |
| Initial selection | 1.134 s | 0.950 s |
| Unchanged tick, mean of three | 120.4 ms | 64.2 ms |
| Confirmed OPEN observation | 103.5 ms | 57.6 ms |
| Verified backup | 1.194 s | 1.077 s |
| Full recovery replay | 1.452 s | 1.123 s |

The 40-market Release tick improved from 40.0 to 32.5 ms. Legacy text rendering
of 65,000 rich records measured 2.97 versus 2.94 seconds, eliminating the rejected
intermediate implementation's regression. Financial/selection/command comparison
passes for both roster sizes and both build types; raw payload sizes remain the
same apart from audit path lengths. Peak Release process memory stayed about
302 MiB. A 40-market attempt latency outlier (16.9 ms wall, 1.0 ms CPU) remains in
the report. No slow sample was dropped or fsync relaxed. These finite warm-cache
samples do not establish sustained traffic, tail latency or deployment capacity.

Final native library identities are Debug
`6f02f15ad43d23dcfd88868e34c36ebe41aff952f5ef01b62b085b27d13b0161`
and Release
`74521b8c0ad7af717e59923596352acc4c3f16ae138d4d86a387566d66a2179b`.
The candidate research executable is
`e9accdc5d9269dbb368d7a4d75eb9f7c5a95521946ab19b1b69bea92189c547c`.
Debug CTest passed all three affected targets in 1.33 seconds. The final
ASan/UBSan build passed those three targets in 4.03 seconds with leak detection,
and 85 Python runtime/cohesion/portfolio/sweep-conformance cases in 61.61 seconds
using the dual preload and interpreter leak policy documented above. This covers
the mixed version-1/version-2 journal fixture using the original frozen native
library, rather than treating two version-2 libraries as a migration test.

The first broad run passed 399 tests and failed four frozen research report
comparisons. The differences were the concurrent research implementation's six
new committed-capital balance statistics, present in eight scopes; all existing
decoded fields and the trade/series bytes were unchanged. The baseline executable
and outputs remain untouched. The compatibility test now permits only those six
named additions at balance scopes and validates them, while requiring exact
equality for every original field and for the trade/series files. Whole
`configurations.bin` byte equality cannot be claimed across that report extension.
The focused follow-up passed 19 tests in 34.32 seconds: all four frozen cases,
eight independent committed-capital cases and seven guards rejecting unrelated
changes or invalid additions. Ruff, formatting and strict mypy passed. Evidence is
`/opt/grid-runs/native-research-report-parity-2s1eyqll/tests/`. Counts from these
overlapping runs are not an aggregate distinct-test count, and the initial broad
run is recorded as failed rather than relabeled green.

Finally, the new synchronization-aware verifier checked the retained public-run
backup again: inactive, 20,971,238 bytes, sequence 4,371 and its original chain.
Before/after SHA-256 checks confirmed unchanged source bytes. The new evidence is
`/opt/grid-runs/native-retained-backup-sync-zaeod_8t/verification.json`.

### Shared spot product exclusions, 2026-12-21

The owner excludes products with embedded leverage in research and trading.
The C++ replay and native owner use the same `grid::instrument_exclusion`
function. CMake embeds [the product registry](../src/grid/instrument_policy.json)
and its SHA-256. Rebuild both targets together after changing that file.
`grid_backtest instrument-policy` prints the digest. The Python owner refuses
a library with missing or different policy identity before opening a journal.

CCXT import and saved market preparation share `grid.instruments`. An explicit
positive product flag, a leveraged product name or HTX ETP evidence overrides
ordinary ticker exceptions. Account margin limits do not classify the product.
The registry covers multiplier and direction suffixes plus exchange-specific
fund wrappers that have no visible multiplier. Review new wrappers and ticker
reuse when refreshing the catalogue. Passing the registry alone cannot prove
an unfamiliar product unleveraged or authorize an order.

Excluded markets cannot rank, reserve a new grid or send a BUY. A new positive
classification on an existing allocation revokes BUY permission, persists across
recovery and preserves owned fills, cancel reconciliation and SELL handling.
These are offline implementation and test changes. The original public-evidence
receipts, account gates and live activation boundary are unchanged.

### 2026-12-28 offline MR experiments

The [funded C++ research sweep](../cpp/backtest/README.md#offline-mr-comparison-2026-12-28)
now supports an optional MR policy. It covers confirmed grid movement and
Equity exits, listing-dependent steps, local TP formulas, ABN scoring and
dynamic venue targets. The Python live owner, order gateway, account state
and activation gates are unchanged. These settings are research-only.

Local validation passed 10 CTest cases and 223 focused Python tests, including
checkpoint recovery, sparse observations, independent wallets and wick
accounting. Four real scoring windows agreed with a separate decimal calculation
within 2.3e-16. Two reset cases withheld scores across asset boundaries.
Two partial replays resumed on the archived roster. The 80-scenario historical
study started separately under `grid-equity-mr-20261228.service`. Its final
financial verification and gallery publication remain subject to completion.

The 2026-12-28 performance continuation runs under
`grid-equity-mr-parallel-20261228.service`. It retains the verified annual Q10
OHLC packet and resumes annual Q10 OLHC on its original build. The four
two-year packets resumed on the optimized build. The original engine rejected
both annual P12 checkpoints during validation. Their original files are
preserved in `optimized/first` and both packets restarted from empty wallets
with the same initial funding on the optimized build. A separate reader
compares their binary journals through the original durable offsets and records
the results in `optimized/prefix_check.json`.

Two bounded P12 replay prefixes matched exactly. The optimized build passed
10 CTest cases and 333 focused Python tests. A further 10 scheduler cases
covered admission, receipt reuse, concurrent audits and failure propagation.
The study uses 32 compute slots with independent packet readers and a single
background auditor. No change was made to the live owner or the operational
trading gates.

During this continuation a separate offline regression reproduced an annual
P12 recovery failure. After a lot-size change an old resting level could be
withdrawn on a ranking change, leaving an unposted intention without funds
reserved. The research source now requires an exact historical price and
cycle budget match before restoring such an intention. Placement still
checks current rules and available funds. A separate local build passed
69 focused cases including identical journals across a restart. The running
comparison retains its pinned binaries.

In a second performance pass, both archived P12 journals matched their
replays through the original checkpoints (1,265,064,161 and 1,316,860,050
records). The preserved copies are losslessly compressed. The study records
both byte counts and hashes in `optimized/diagnostic_storage.json`.
The research engine now reuses the current phase valuation, defers marks on
untouched flat grids until close or a scope reset, and decodes validated candles
without retaining a duplicate record. All original SHA and trading checks apply.
Local release checks passed 10 CTest cases, 278 Python cases and three
additional scheduler cases for 32 slots with zero, one and four completed
packets. The Python owner and live execution gates are unchanged.

Future MR runs verify up to three completed packets concurrently and keep
one writer for compression and study publication. The running study retained
its original code. Separate workers invoked its pinned audit on temporary
copies of completed Q10 packets. The parent rechecked the original financial
hashes before offering the resulting reports and receipts for reuse, without
overwriting existing results. Only the original runner finalizes the study.
All 80 scenarios completed. Every result matched its packet receipt and all
eight archives passed verification. For subsequent MR chart builds the
publisher sizes its worker pool using expanded tape sizes and the 32 GiB
disk reserve. Twelve gallery tests passed, including low-space admission.

### 2026-12-28 — offline MR shadow sensitivity and last marks

The optional C++ research flags `mr_v1.wick_minimum` and `carry_gaps`
are documented in `cpp/backtest/README.md`. They affect only research.
There is no change to the Python trading owner, exchange gateway or live
authorization. A completed candle is used to model fill size on a shadow.
This is a retrospective liquidity assumption. Missing minutes carry marks
and elapsed time without creating trades. An observed failed condition
still resets confirmation. Existing archives retain their original defaults.

The new packet verifier accounts for signed partial closures, retained FIFO
layers, open TP episodes and smaller tails of originally valid orders. After
forward conversion it allocates a divided layer prefix down to 24 decimal
places of USDT, preserving the entire residual cost on the tail. Orders and
fees retain their original precision. Tests cover 1-to-240 and 1-to-958,
strict crossings in both paths, several body levels, venue and global
signals, sparse clocks and byte-identical resumptions.

Local Release build `fa88b523bb25991f6366c05b04f0524f1f05d0f8f9952c2b59cdc13ee24709e5`
passed all 17 CTest cases. The focused Python research run passed 382
cases including the frozen live-sequence baseline comparison. The 26
optional historical profile cases could not run because the 27 November
history build receipt was already absent. The new 20-arm study
`/opt/grid-runs/equity-mr-wicks-20261228` was launched with 80 comparisons.
It uses the December 28 parent features, calendar and wallets. Completion
and publication must be checked from the study receipts.

### 2026-12-28 — adaptive MR research and Python transfer contract

Only the offline C++ sweep and its local research tools implement these
options. The formulas, 20 + 20 + 10 comparisons and study selection criteria
are in `cpp/backtest/README.md` under “Adaptive MR spacing and short-lived
excursions”. The live Python owner remains unchanged. Continue to reject
unsupported `mr_v1` profiles. No account, deployment or exchange work is
included.

For a future Python port, agree on the following observable decisions with
the C++ reference before admitting a profile.

1. Add ordered, final UTC minute OHLC observations per venue, symbol and
   instrument epoch. Hourly closes alone cannot distinguish a return inside
   a minute. Deduplicate by timestamp, stop on conflicting revisions and
   reconcile missing feed ranges before assuming a confirmed gap. A confirmed
   empty minute preserves the last mark and elapsed timer, contributes no
   observation and creates no fill. Store the last processed timestamp and
   rule, unit and identity boundaries in the existing raw binary journal.
2. Maintain the two crossing counts and two return counts per hour. At each
   closed hour decide from the preceding 720 hours, including the oldest
   hour. A reset drops only the previous instrument's observations. Compare
   100 times Low or High and Close to 97 or 103 times Open using exact prices
   on the same input representation. Record the two direction bits and the
   observed listing count P. Keep the protected volatility calculation on
   separate completed 15-minute observations. Apply the selected score
   penalty before ranking and venue seats. A wick alone is never a ban.
3. Persist the selected step, P, signal, rounded levels and reservation
   when admitting a cycle. A new ranking cannot reprice an open position.
   At each level round the venue minimum order up using the current verified
   amount and notional rules. Reserve every level plus fees in that venue's
   own wallet. Never import assumed XT or other B1 minima as live rules.
4. For an empty ladder persist the UTC start, lowest price observed during
   confirmation and the existing order terms. Reset on loss of improvement
   or rule change. After five elapsed minutes propose the lowest confirmed
   anchor only if the rounded first BUY improves and the full replacement
   fits. Keep a filled position, dust, an unresolved cancellation or an
   unknown submission out of that replacement path. Reconcile final fills
   before releasing old reservations. After a SELL the same check applies
   to the next empty ladder. Maintain one owned aggregate SELL and the
   independent 15-minute TP clocks. A historical wick flag cannot assert a
   fill or a cancellation.
5. Replay the same inputs through independent Python decisions and C++
   fixtures. Compare both flags, score order and ties, top membership,
   step, levels, reserved USDT, timer and anchor at each decision. Cover
   touches, the oldest hour, absent candles, identity and unit changes,
   the first cycle after SELL, insufficient funds and restart during a rise.
   Separately test late fills, partial fills, unknown cancellation, and
   crash recovery through the Python owner. No shared library is required.

The Release build passed 17 CTest cases. A focused run passed 91 Python
tests covering MR spacing, uplift, reporting and the existing MR studies.
Two short 24-month packet starts (A and B) exercised validation and
checkpointing. A subsequent full scan and the preparation for A independently
produced wick SHA-256
`31b225ed2f2a129cc530bfa3163ab0156b37e088c3c01f3eafbbddbf29fb0ad4`.
The research queue `/opt/grid-runs/equity-mr-adaptive-20261228` started
under systemd at 14:24 UTC with a 90 GiB memory ceiling. A stage requires
its own handoff receipt for completed verification and publication. These
checks give no evidence of live fillability.

Additional independent read-only checks during the run reproduced 855
hourly flags from the minute files of 106 pairs across all seven venues.
That includes 115 decision times near epoch changes. In the first six
workers to begin replay, the first seven completed UTC days of the repeated
controls matched the original daily packs at all 9,576 inspected values
across available venue scopes and portfolio totals. This is a prefix check.
The full control audit is still required. After isolated gallery verification,
the older result cleanup retained 304 original MR rows. Its inventory and
receipt are in `/opt/grid-runs/keep-mr-20261228-FuIrTsgs`.

### 2026-12-29 — offline P12 observation windows on a listing-based grid

The requested comparison uses listing-based spacing throughout. The 18
combinations of wick history (7/14/30/60/90/180 days) and volatility
(7/30/90 days) use the protected score and a two-sided wick penalty.
At each new grid use max(10, 55 − 5P)% for the ladder, including admission,
equal-score costs, full reservation and order levels. Keep the step during
the cycle. A 3% excursion belongs to the signal definition. The initial
10% field and fixed portfolio weight do not determine the working step.
The simultaneous 30/7 comparison uses this same grid. Archived MR arms
retain their previous conventions. See cpp/backtest/README.md.

The producer scanned 4,647,521,732 raw records from eligible markets.
All 95,066,880 hourly 30-day flags matched the previous cache. A synthetic
expiry test exposed a dependency between sigma90 and the 30-day anchor.
The standalone volatility observation now keeps valid returns even when
that anchor expires. The unchanged original ranking eligibility still
requires a valid anchor and trend. An independent minute-based check of
118 markets on seven venues matched 12,913,920 flags and 11,512 volatility
observations within 6.94e-18, including 80 restored nonzero sigma90 values.
The receipt and reference-check.json are in
`/opt/grid-runs/shared-research-inputs/mr-windows-20261229`.

All 10 CTest targets, 180 focused Python research checks and 54 report
and gallery checks passed locally. A preliminary two-block smoke on nine
variants processed 509,737 records and counted steps from 15% to 50%.
With the corrected cache, the offline unit
`grid-equity-mr-windows-20261229.service` started at 16:58:39 UTC on
December 28 with 32 scheduled worker slots, 90 GiB and no runtime cutoff.
Results belong to `/opt/grid-runs/equity-mr-windows-20261229`. Completion
requires 72 verified paths and handoff.json. No live Python strategy,
account access, exchange activation or performance certification is included.

### 2026-12-29 — offline A/B/C spacing comparison

The owner replaced the 10–50% study with three narrow listing schedules.
The previous service was stopped with nine verified paths from one packet
and six retained checkpoints. Its partial results are outside the new
comparison. No raw candles, market rules or calendars were modified.

With P observed listings, A uses max(3, 5 − P)%, B uses max(3, 6 − P)% and
C uses max(3, 7 − P)%. Cost ranking under score ties, admission, full
reservation, replacement and execution use the same cycle step. The
existing step remains frozen until the cycle ends. The original wick
criterion, 15-minute bars, hourly review, venue seats, top 220, separate
exchange balances and TP settings stay unchanged. See cpp/backtest/README.md.

The Release binary passed all ten CTest targets and 260 focused Python
tests, covering recovery, minimum funding, the new grid schedules, report
matching and gallery labels. A limited run on 2,057,485 archived records
used three volatility windows per schedule at a common 30-day wick window.
All three schedules produced every allowed step and no other step.

The detached unit grid-equity-mr-narrow-20261229.service started at
17:11:28 UTC on December 28, with 90 GiB, 32 scheduled worker slots and
no runtime cutoff. The queue at /opt/grid-runs/equity-mr-narrow-20261229
runs the sibling directories ending in -a, -b and -c sequentially. All
216 paths were checked for matching inputs and unique identities before
the launch. Each study has 18 configurations, both starts and both price
paths. Each requires a verified publication and handoff before the next
one. Economic results remain pending until the runs and comparison finish.
The change is confined to offline research and display. The Python trading
owner was not changed or activated.

### 2026-12-29 — extended P12 listing schedules D–G

The owner requested additional, wider dynamic steps. D, E, F and G
begin at 7%, 8%, 9% and 10% with one observed market. As for A–C, step
falls by one percentage point per additional market to a floor of 3%.
Each profile runs 18 paired wick and volatility histories. D–G add 288
paths across both price orders and both start dates. A–G together have
126 settings and 504 paths. The original A–C snapshots were left intact.

The Release build passed all ten CTest targets and 291 Python research
and gallery tests. An offline smoke processed 2,057,485 records of the
24-month OHLC input. Nine previously tested A–C configuration states
matched their saved checkpoints exactly. One 30/7 sample per new profile
used the expected maximum and no step outside the allowed interval. This
is a prefix check only. Tests also covered gallery labels and rejecting a
mismatched build in the joined report.

The extension at /opt/grid-runs/equity-mr-extended-20261229 started waiting
under grid-equity-mr-extended-20261229.service at 17:24:41 UTC on December
28. It waits on the A–C queue lock, checks publication and handoff receipts,
and uses sequential launches with the same 90 GiB limit, 32 scheduled
slots and no runtime cutoff. A temporary local harness verified lock
waiting, sequential dispatch, the final report call and refusal to run
after an interrupted predecessor. All seven prepared rosters matched in
every parameter except ID and grid spacing. Economic outcomes and the
actual D–G publication are pending. Only offline research and display
changed. No live trading or exchange access was performed.

### 2026-12-29 — offline backtest performance

Sampled the active A reader during input validation and strategy replay
with Linux perf. In a 12-second replay sample, post_grid accounted for
37% of inclusive samples. This includes its child calls. C++ now scales
the lot quantum once, calculates the exact minimum principal once per
candidate and passes the resulting commitment through the level checks.
New grid admission and the immediately following balance event can use
the same checked principal. Full-grid promotions after an audited fill
can use the debited reserve. Fill and restore checks remain independent.

In the annual OLHC long-window comparison, both Release executables ran
the same 150 blocks with three workers and nine configurations. For
91,039,653 records, strategy wall time fell from 37.23 to 27.87 seconds,
worker CPU time from 104.09 to 78.52 seconds and engine invocation time
from 110.08 to 96.53 seconds. All checkpoint fields matched except the
executable and derived payload hashes. The series files matched byte
for byte. The same comparison held under eight-reader contention. Two
additional 2,057,485-record OHLC comparisons matched all nine A–C and
all thirteen A–G sample states and their respective series. These are
prefix checks. They do not establish a speedup over the full history.

The verification pass now decodes the event stream once for both Equity
and wick checks. The separate order verifier caches immutable limits per
market and rule version. The independently pinned ledger remains unchanged.
On 4,751,479 archived executions the combined pass took 49.99 seconds
versus 60.78. A separate comparison of the ledger with its rule checks
took 131.11 versus 145.12 seconds. All ten result rows matched the archive
in both checks. These timings come from separate runs under varying load.

All eight readers started together in a bounded local test. The four
two-year packets had five C++ workers each, the annual packets three each.
All 32 worker slots were observed simultaneously while A continued.
During 20 four-second samples with 32 workers the test group consumed
24.69 CPU equivalents on average. Input reads, synchronization and
serial output still affect utilization. All eight prefixes completed.
The scheduling rules and memory accounting are in cpp/backtest/README.md.
The test harness initially omitted its shared stop callback and was
corrected before the successful run. This did not affect A.

All ten CTest targets and 667 selected Python tests passed. The historical
comparison used the original live-sequence-baseline binary after the
modern D–G executable was found to already contain committed metrics.
26 tests requiring older instrumented profile builds were skipped because
the corresponding historical reference files were unavailable. Ruff,
format and mypy checks passed on the twelve selected Python files.

The existing A reader and its frozen snapshot continued without restart.
The six unstarted snapshots were exchanged after all 432 remaining
scenario settings were checked. B and C stay under the original narrow
service. The waiting extension was replaced by
grid-equity-mr-extended-fast-20261229.service at 17:41:24 UTC on December 28.
It waits for the narrow queue and requires its verified handoffs.
The 90 GiB memory cap, 32 GiB host reserve, unlimited runtime and automatic
publication remain in effect. Original unstarted snapshots, local performance
receipts and logs are under /opt/grid-builds/mr-perf-20261229.
Full B–G timings and economic results are pending. All changes are offline
and leave the Python trading owner and exchange access unchanged.

## 2026-12-29 · MR controls and offline Python decisions

The owner approved the follow-up to the GRID and MR-08 comparison. Research
remains separate from the Python financial owner. No account access, CCXT
traffic, real orders or deployment were used.

### Research

The existing A–G queue keeps the 5-minute minimum-price rise, 15-minute TP
confirmation and listing-based step. The paired follow-up uses P12 30/7 with
two preselected ranges, A (3–4%) and E (3–8%). At each range it checks
ordinary ranking, half score on repeated wick returns, widening only and
both interventions. With the rank penalty held constant it also checks
the four local TP formulas and the venue mean separately. This includes
two repeated controls among 18 configurations. The following ABN comparison
uses the same two ranges, protected, ABN10 and ABN EQB, with and without the
penalty. Four of its 12 configurations are repeats. ABN has its own
90-day measurement and history requirements. Its virtual steps do not
replace the trading steps.

The services grid-equity-mr-paired-20261229 and grid-equity-mr-abn-20261229
use frozen study inputs, wait on the preceding queue lock and verify
handoffs, matched controls, archive hashes and Streamlit publication. Each
variant has a fresh 12-month and 24-month run through 2026-10-31 in each
price order, funded with the same seven independent wallets as its control.
The 32 simulation slots are reused between stages. The services survive
an IDE disconnect but are transient across host reboot. A failed prerequisite
prevents dependent publication. See the respective progress.json under
/opt/grid-runs/equity-mr-{paired,abn}-queue-20261229 and paired-report.md
or abn-report.md under the corresponding study directory after completion.

scripts.mr_exit_review reads verified frames and event tapes, compares the
same inventory at High and Close using the existing whole-position minimum
approximation and reports global and venue remnants separately. A superseded
venue position can also occur in a global exit. Do not sum the two groups.
The supplemental low-priority review queue is under
/opt/grid-runs/equity-mr-audit-20261229. The completed A and B archives
gave 3,215 and 2,932 High-phase confirmations respectively, with no estimated
threshold loss at Close. Orders can still remain unfilled. This check does
not forecast achievable execution or demonstrate causality.

### Explicit Python paper profile

research/mr_paper.example.json is the profile for a fresh, disabled
grid-python-runtime-v1 paper account. The normal profile keeps its existing
admission limits. The new code hash includes mr.py. Do not reuse or rewrite
an old state directory to force compatibility.

For each market the offline caller submits mr_minutes with market, epoch,
observed_ms and rows. Rows contain UTC minute start in milliseconds and
four decimal strings in OHLC order. A one-element row explicitly confirms
an empty minute. Every page contains 1–1000 completed consecutive minutes.
The last identical row may repeat. An epoch reset requires reset=true,
empty unselected ownership, refreshed rules and a new book. The binary
input journal rebuilds the rolling statistics. An unexplained hole cannot
be interpreted as a stable quote. An interruption of the decision feed
past quote freshness clears unconfirmed timers in paper mode.

Closed 15-minute observations feed hourly protected ranking. At least two
returns and a strict majority of crossings on either side of 3% halve
the score. Only ranking evidence uses the historical binary32 convention.
The paper owner counts available eligible paths on the installed spot USDT
roster and fixes the step for a complete grid. Each buy is a minimum lot,
starting one step below the anchor. After five minutes of improved rounded
heads the minimum observed bid becomes the proposed anchor. Replacement
requires preflight funding and final cancellation evidence. A fill during
cancellation keeps the inventory and prevents a second ladder. Completed
local sales supply the next anchor. Exit signals do not realize PnL.
Venue and portfolio equity clocks are separate. A confirmed global exit
has priority. Reservations and old exits remain owned until reconciled.

The tested Python subset uses sigma 7, windows 7/14/30/60/90/180, at most
220 assets, one venue seat where possible and the fixed local TP formula.
It rejects unsupported C++ options including simulated wick fill limits,
last-known historical TP marks, ABN, alternative local formulas and dynamic
venue TP. Python uses fresh observed bids, confirmed fills and conservative
fee rounding. The caller supplies a reviewed roster and epoch changes.
The paper market identity still groups by base ticker and does not import
the historical cross-project identity calendar. Exact order checks cover
specific common scenarios, not seven-venue economic equivalence.

The C++ ABN build passed all 10 CTest targets. Paired controls were checked
on 257 synthetic markets, including grouped and direct selection, serialized
state and venue mean confirmation across restart. Python and C++ produced
matching complete ladders in the entry, early rise, confirmed rise and
post-SELL fixtures. The first BUY was 96, then 99.84 after the confirmed
minimum of 104. After a local sale at 103.68 the next first BUY was 99.53.
The tests used invented accounts and a local reference build.

Final offline validation passed 842 tests across tests/live and the exit
review test with the new ABN C++ reference enabled. Ruff and mypy passed
for the Python owner and its new tests.

### 2026-12-29 — broader P12 dynamic steps in the offline sweep

The follow-up holds the top 220, per-venue wallets, 60% depth, 8% local,
5% venue and 3% global TP and the protected ranking of the matched A control.
Four single-market steps (15%, 20%, 25% and 30%) fall to 3% from the
second market. Four graduated schedules reduce those ceilings by five
percentage points per additional observed market down to 3%. The ninth
schedule uses the original 50% to 10% ladder. Every grid keeps its step
for its cycle. Seven and thirty days of wick history give 18 individual
strategies. Volatility uses seven days. The Python live owner is unchanged.

The frozen plans at /opt/grid-runs/equity-mr-broader-20261229 contain
72 scenarios across both starts and both price orders. The eight plans
match the archived A controls on input IDs, time boundaries, order,
wallets and every strategy setting apart from ID and spacing. The service
grid-equity-mr-broader-20261229 waits for the preceding ABN publication
and report before using the same 32 slots with a 90 GiB memory limit.
Its transient queue survives IDE disconnects and requires recovery after
a host reboot. The worker requests gallery publication, then the paired
report and a separate High versus Close exit review. Historical performance
and publication are pending.

Validation passed 10 CTest targets and 259 offline Python tests covering
the MR studies, sweep and gallery. Fixtures exercised all nine ladders,
fee-inclusive reserves, mixed and individual selection and checkpoint
recovery. A disposable queue fixture checked locking, a successful handoff,
an interrupted prerequisite, invalid report hash and failed exit review.

A separate two-block preflight used the annual OHLC plan with seven days
of wick history. The new binary validated all 5,212 inputs and checkpointed
after 1,196,441 records. Its series SHA-256 matched the checkpoint. All
nine profiles used their respective maximum steps and no unlisted steps.
The full queue has no block cutoff. This prefix is excluded from results.

### 2026-12-29 — P12 re-entry and Python decision checks

The P12 re-entry study omits the 5–50% and 10–50% sweeps. It uses the
existing 3–4%, 3–5% and 3–6% listing grids, crossed with two local targets
and a paired first-anchor switch. A step of s as a fraction gives either
a multiplier of 1 + s (step) or 1 / (1 − s) (recover) on the basket's
principal per unit. The cycle step remains frozen. The fixed tp_pct field
is inactive with either formula. Exchange and portfolio equity targets
remain 5% and 3% with a 15-minute confirmation. Protected ranking retains
220 seats including venue seats, a seven-day volatility window and the
30-day penalty for repeated returns on either side of the candle.

In C++, mr_v1.cap_reentry=true caps the first new grid after the final
venue or global LIMIT execution at the lower of that execution price and
the next eligible quote. A pending order or partial fill cannot arm the
cap. No cap is armed on a residual position. Subsequent lifts require the
existing five-minute hold. The cap survives admission delays and restart.
A split translates the price into new units. A new identity clears it.
The uncapped control and the ordinary local SELL keep their original rules.

The independent Python paper owner admits the two local targets with
these three grids. A filled portfolio_exit order can set the one-use cap
only after clearing the inventory. A market epoch change discards it.
Observed bids during a hold can veto a rise or lower the proposed anchor.
An adverse observation interrupts a pending equity signal. An empty grid
does not pin the asset to a venue. Its active orders still block competing
ownership until final reconciliation. Reselection with lots restores the
eligible deeper levels with their old anchor and step after checking the
whole reservation. A cancellation-time fill prevents duplicate levels.
The command queue prioritizes cancellation and SELL with numeric order.
An overtaken BUY is rejected before admission to dispatch and retains its
reservation pending reconciliation.

New MR baskets carry FIFO principal and fee-inclusive basis per fill.
For five units bought at 96, 92.16, 88.47, 84.93 and 81.53, selling one
at 95.71 with 0.2% fees on each side realized −0.67342 USDT. The remaining
four units had 347.09 spent and 347.78418 cost. Both sweep orders and
the paper owner agreed. Untagged inventory passed directly to the reducer
uses the old proportional rule until flat. Owner journals remain bound to
the implementation digest. Old builds must be preserved for recovery.
There is no automatic journal migration.

The frozen study at /opt/grid-runs/equity-mr-reentry-20261229 runs through
grid-mr-reentry-20261229.service. Its 12 single strategies include two
archived controls, each checked for the two independent starts and two
price orders. Both windows end 31 October 2026 and overlap. The budget
is 10,000 USDT across seven separate wallets per scenario. Historical
market rules use B1 assumptions. All 5,212 source records remain on input.
The frozen runner requests verified gallery publication, a paired report
and checkpoint cleanup. The separate grid-mr-tp-age-20261229.service
waits for the first service to exit and requires its verified handoff.
Subsequent study snapshots run this analysis directly after handoff.
Neither transient service survives a server reboot.

The supplemental tp-age report counts spent from the first collective
signal for each position. It deduplicates a venue-to-global takeover and
releases each partial sale at its recorded time. Each age denominator
excludes entries with insufficient follow-up before the exclusive end.
Sold principal and still-open principal have separate weighted durations.
Both durations and amounts must agree exactly with C++ before reporting.
Two historical packets (18 scenarios) passed this read-only reconciliation.

Local validation used the clean release build at
/opt/grid-builds/mr-reentry-20261229. All 10 CTest targets and 313 Python
research, sweep and gallery checks passed. The Python owner suite passed
856 tests, then all 15 reducer comparisons passed with the C++ reference
library configured. Ten direct MR comparisons included a final SELL at
67 as a cancellation was pending, with a new quote of 80. At 4% spacing
the capped and ordinary first BUYs were 64.32 and 76.80 respectively.
Both complete ladders matched the corresponding sweep executions.
Ruff passed on 21 touched Python files and mypy passed for the Python owner,
MR owner tests and targeted reporting files. These are offline fixtures.
The paper owner still requires fresh quotes, confirmed fills and reviewed
market epochs. It does not infer fills from wicks or import historical
lot assumptions. Deployment, account access and seven-venue live acceptance
remain outside this work. Historical performance is pending verification.

### MR inputs

On 2026-12-29 the Python paper owner gained a supervised path for the
P12 re-entry series. Use a fresh state and workspace. The implementation
digest protects old journals. Preserve the matching build for recovery.
No automatic migration or funding change occurs.

```sh
gridctl live --state /absolute/new-mr-state --config research/python_mr_paper.example.json status
```

The example chooses P12-A-step-cap to demonstrate current decisions. This
is an example, with all seven wallets set to zero and live trading disabled.
The earlier fixed-target example and profiles remain available. The current
study uses the following combinations under `profile.configuration.mr_v1`.

| Key | Choices | Meaning |
|---|---|---|
| spacing | narrow, narrow5, narrow6 | Maximum step of 4%, 5%, 6% for one listing. Each additional listing subtracts one percentage point down to 3%. |
| local_tp | step, recover | Multiply the sellable cost per unit by 1 + step or divide it by 1 − step. The legacy fixed tp_pct field is inactive for both. |
| cap_reentry | true or omit | After a completed scope exit with zero inventory, cap the next anchor at the final fill price or use the ordinary uncapped control. |

The example keeps protected top 220, venue seats, hourly review, seven
days of volatility and 30 days of wick evidence. Each grid starts one step
below the anchor. Its step stays fixed as it follows a five-minute rise or
acquires inventory. A new cycle uses the latest reviewed step. Venue and
global equity triggers require 15 minutes of confirmation.

The offline supervisor consumes the existing bounded binary input packets.
Supply current spot rules and independent account and book evidence as before.
Supply the following observations before the hourly decision.

* `mr_minutes` uses the completed minute format documented above. A recorded
  empty minute advances the observation clock. A gap without evidence does
  not. The MR supervisor rejects hourly substitutes.
* `mr_listings` carries `as_of_ms` at a closed UTC hour and `rows` of
  `[venue, symbol, base_asset_id, quote_asset_id, last_close_ms]`. Use one
  complete snapshot per increasing hour, up to 10,000 distinct spot
  listings from the configured venues. Supply reviewed current identities,
  exclude leveraged products using market metadata and use the end of the
  last observed minute in that identity. The owner also checks the shared
  leveraged-token naming rules. Both sides count in the prior 30 days,
  including the closing hour and excluding the lower boundary. Only a
  registered, eligible USDT pair can trade. Its market.asset matches the
  reviewed base identity. The raw market.base still names the traded currency.
  An existing market cannot silently switch identity.

Without a matching snapshot the supervised MR owner waits for listings.
A short delay at the hour boundary holds new BUYs without immediately
cancelling the existing grid. The independent binary replay accepts both
events. Older unsupervised fixtures with no snapshots retain their local
USDT roster. Once supplied, snapshots are required for each review.
The journal restores the snapshot and rolling observations on restart.

The MR placement path skips individual levels outside venue size limits.
The entire eligible ladder and fees still need funding from that venue.
An ineligible first level prevents a lift. One aggregate local SELL uses
the cost of the offerable FIFO quantity when fees are in quote currency.
Base-denominated sell fees retain their own reservation treatment. Inventory
and spent change only on confirmed fills. In an otherwise executable position,
a sub-lot tail can reduce equity but cannot add unrealizable gains to TP.
Empty grids awaiting cancellation do not own a TP episode. Old exits remain
in equity once and do not establish a new peak for the departing scope.
Multiple book observations of one pair in a packet cannot reuse the first
observation's valuation.

The paper path retains fresh executable quotes, order finality, real fee
units and sufficient depth for supervised exits. An unavailable executable
valuation can hold a trigger. The research model's last-known marks and
wick-limited fills are historical assumptions. The latter requires the
completed candle. The owner waits for execution reports. A reviewed new
market epoch resets rolling history instead of translating old closes into
a new denomination. Authenticated execution and live activation remain outside this validation.

#### Local checks on 2026-12-29

* The Python live suite passed 933 tests with the C++ sweep and reference
  libraries from `/opt/grid-builds/mr-reentry-20261229`. Ruff checks,
  formatting and mypy passed for the owner and MR tests.
* All 12 catalogue rows matched the paper settings after accounting for the
  two explicit execution differences, historical mark freshness and
  wick-limited fills. Direct controlled comparisons covered the complete
  initial ladder, a local sale and the next ladder for each variant. Separate
  fixtures covered venue and global re-entry, a partial lot, maximum order
  limits, cancellation and restart. One additional quote-side listing
  changed the first BUY at 100 from 96 to 97 in both implementations.
* In a seven-account offline test six funded venues confirmed 22 orders each.
  The seventh with one USDT placed none. A CLI status call and a one-cycle
  supervised run with the zero-funded example completed with live disabled.
* The existing C++ study finished 48/48 scenarios and published the gallery.
  The paired and residual-age reports are `reentry-report.md` and `tp-age.md`
  in `/opt/grid-runs/equity-mr-reentry-20261229`. This historical run used the
  pinned research build. It is separate from the Python decision tests.

#### Automatic MR observations in the Python paper supervisor

With explicit public read permission, use a fresh state and workspace.

```sh
gridctl live --state /absolute/new-mr-state --config research/python_mr_paper.example.json supervise --workspace /absolute/new-mr-work --public-stream
```

This path replaces manual market input for the session. It starts paused.
The example allocates zero USDT. The optional `--paper-products FILE`
is a JSON map of invented account reviews such as
`{"gate:COIN/USDT":["COIN_USDT","COIN"]}`. Both raw ID and project identity
must match. A public response alone cannot approve a product, fund a venue
or authorize an order. Existing non-MR profiles retain hourly observations.

* Discover active unleveraged spot USDT markets hourly. Count each observed
  USDT market once for its reviewed project over the preceding 30 days,
  including markets without permission to place a paper order. No additional
  quote currencies are subscribed. An incomplete venue snapshot holds new
  grid decisions. A changed identity cannot feed prices into old orders.
  Temporary loss of rules withdraws BUYs and preserves the outstanding SELL.
* Read local `<venue>_USDT_<base>.bin` files under `/opt/datasets/crypto_1m`
  or `--minute-root` with bounded read-only workers. A recorded source hash
  identifies the input without certifying it. The single writer commits
  completed minutes and hourly listings to the binary journal. Recovery
  starts at the stored cursor. WebSocket updates and bounded CCXT pages
  supply subsequent observations. A missing prefix without confirmed
  coverage can keep a market waiting. A single listing lookup page can
  miss older trading in a sparse market. Such a miss is counted as
  `no_close_observed` and does not establish inactivity.
* The C++ archive and manual reviewed snapshots retain the original
  multi-quote listing convention. At the 2026-10-31 23:00 UTC P12-A-step-cap
  24-month OHLC review, counting only USDT changed listing counts for 15
  of 220 selected assets. The starting step changed for 0, 2 and 4 assets
  at the respective 4%, 5% and 6% ceilings. This is a single review,
  without repricing any fills or estimating a performance change.

The bounded public sample on 2026-12-29 JST received 2,931 active USDT
catalogue rows across Gate, Bitfinex, HTX, OKX and XT. A BTC/USDT sample
returned 14 of 15 requested closed minutes, including two on XT. BingX
returned 403 and KuCoin returned 302. The sample recorded 14 HTTP attempts
and 14 closures, including two direct recoveries after proxy failures.
The 500 routes were enumerated locally. Connectivity of every route and a
complete seven-venue operating session were not verified.

#### Minute backfill, storage and local checks

The automatic route reads `/opt/datasets/crypto_1m` without writing to it.
Every real candle uses its headerless 24-byte little-endian `<qffff` record,
UTC opening milliseconds followed by binary32 OHLC. The Python owner stores
these bytes directly inside a typed minute block (tag 10) in the input
journal. Coverage bounds and source evidence live outside the block. Empty
intervals advance only with evidence and have no manufactured price record.
The journal itself still has headers, checksums and other event types.
Old journal tags are unchanged. Use this Python build for its new records,
which the retained native reader does not support. Order prices, fees and
balances continue to use the exact financial representation.

The bounded queue, overlap resolution and temporary download pages stay in
RAM. No scratch files or persistent duplicate candle cache are required.
The primary journal, account snapshots and verified backups remain durable.
Atomic publication uses adjacent partial files until rename. Backups still
require disk space and are independent of backfill scratch space.

After restart, the committed cursor controls the next requested minute.
The loader reuses verified local spans and combines nearby holes. A page
can include the actual adjacent candles to confirm a sparse interval.
Verified local prices win on overlap. The pinned clients can request up to
300 minutes on OKX and 1,000 on the other six venues. A response can be
shorter. A missing prefix or tail remains pending. Independent lanes and a
bounded number of verification workers let other markets progress.

Offline checks on 2026-12-29 used an in-memory provider and RAM-backed test
output. In a 4,320-minute fixture, 2,005 missing candles required five calls.
The resulting 103,680 bytes matched the original complete series. A separate
restart test found each local block and each recovered candle once in the
primary journal, with no remaining partial files. The same local reader
checked the last up to 43,200 minute slots ending at each file's last candle.
The following calls used recorded data as simulated sparse responses. Missing
slots were left empty. This measures request grouping without predicting live
venue coverage or latency.

| Market | Stored candles | Internal gaps | Simulated calls |
|---|---:|---:|---:|
| Gate BTC/USDT | 43,200 | 0 | 0 |
| Bitfinex BTC/USDT | 42,646 | 496 | 28 |
| XT SHIB/USDT | 39,280 | 2,895 | 40 |
| Bitfinex LTC/USDT | 19,986 | 9,661 | 44 |

All four outputs matched the original candle bytes. A separate in-memory
comparison used 43,200 existing price rows each for Gate BTC, KuCoin ETH and
XT BTC with a shared contiguous time index. Over three repetitions, median
time for the ranking accumulator fell from 0.61–0.79 s with decimal rows to
0.052 s with packed blocks. The flag, rolling counts and final ranking
feature checksums matched. These numbers exclude disk, network and journal
commit time.

The final focused run passed 570 tests across the live owner, history, MR,
storage, public transports, proxy restrictions and boundary checks. Ruff
and mypy passed. An offline wheel build included the reviewed identity
registry. During earlier integration an offline BingX audit failed while
the source tree was changing. Its repeat with unchanged inputs passed along
with both native comparisons against the frozen baseline.

### 2026-12-29 · Launch review and public candle recovery

**Keep execution disabled.** The Python owner accepts only disabled paper
configurations and explicit offline accounts. The private session factory
refuses construction. The runtime requires a complete synthetic recovery
proof. The supervisor cannot acquire a real account, stream its fills,
reconcile it or send an order by adding keys. See
`live/config.py`, `live/execution.py`, `live/runtime.py` and
`exchange/spot.py` under `src/grid`. The private checks used invented
responses with sockets blocked. Only public market data went over the network.

#### Public BTC/USDT checks

CCXT 4.5.91 returned 2,931 active spot USDT observations from five catalogues.
This count precedes individual product and rule approval. The 18-hour window
was 2026-12-28 06:00 through 2026-12-29 00:00 UTC, end exclusive.

| Venue | Catalogue rows | Hourly bars | Priced minutes out of 1,080 | Outcome |
| --- | ---: | ---: | ---: | --- |
| Gate | 1,496 | 18 | 1,080 | All 18 hourly OHLC comparisons matched |
| OKX | 485 | 18 | 1,080 | All 18 matched |
| XT | 290 | 18 | 1,079 initially, 1,080 after repair | All 18 matched after repair |
| Bitfinex | 67 | 18 | 1,070 | 10 gaps retained, 12 complete hours matched |
| HTX | 593 | — | — | Minute recovery returned POLICY_REFUSED. Further reads stopped |
| BingX | — | — | — | Catalogue HTTP 403 |
| KuCoin | — | — | — | Catalogue HTTP 302. Redirect refused |

The hourly P12 replay used the saved top-40 profile with zero funding.
It excluded the unfinished hour, resumed each of four markets after nine
hours, accepted one overlapping hour and recovered the same last close and
ranking features after 18 hours, reopening and restoring the backup.
These checks exercise data handling. They do not establish product
eligibility or seven-venue trading. In particular, the BTC observations
lacked minimum cost on OKX and Bitfinex and minimum amount on XT.
With the seven-venue MR example, missing same-hour listing frames hold
new selections across the portfolio.

**XT correction.** The original `endTime = end - 1` returned 999 rows for
1,000 requested minutes, 80 for 81 and zero for the last one. Changing
only the upper bound to `end` recovered the missing candle. Pages of
1, 3, 1,000 and 80 matched the overlapping history and the last hourly OHLC.
The [XT API](https://doc.xt.com/docs/spot/Market/GetKlineData) documents
the parameters. The observed boundary behavior is covered separately in
`tests/live/test_minute_transport.py`. The failing regression passed after
the XT-only correction in `exchange/market_stream.py`. The local filter
still excludes the right endpoint and any open minute.

For Gate and XT separately, a bounded MR history drill used the real
`MinuteFeed` warm, history and queue paths, one BTC symbol, zero funding,
a fixed UTC cutoff and a paused owner. Each read 38,102 packed minutes
from the untouched local archive and filled 5,098 minutes from the public
API. XT encountered five transient UNAVAILABLE reads across the drill.
After interruption, copies of the committed journals resumed at the first
missing minute, including after 4,000 recovered rows. Both final journals
contained 43,200 consecutive timestamps. The local segments matched the
source bytes. The downloaded segments matched independent repacking. Both
backups restored byte-for-byte with identical rolling ranking inputs.
This was a single-symbol drill, excluding quote, account and order loops.

At the 00:23 UTC rollover, OKX and XT supplied the preceding minute by
WebSocket in 805 and 455 ms after the close respectively. Gate used HTTP
and returned at 2,929 ms. A later read matched all three numerically and
in packed bytes. OKX differed only in trailing decimal zeros. One rollover
does not establish sustained feed latency. Across the public checks there
were 58 proxied and 24 direct fallback HTTP attempts, all 82 closed.
Short current tails tried WebSocket first. Historical gap pages and
catalogues used bounded HTTP. The system does not stream old pages by
WebSocket.

#### Offline verification and remaining blockers

The final build passed 1,008 live tests, 309 exchange and boundary tests,
and two retained native comparisons. The live suite used the C++ research
build `/opt/grid-builds/mr-reentry-20261229`. Ruff and mypy passed on the
86-file focused scope. A wider formatting check flagged pre-existing
line wrapping in `tests/test_i0_boundaries.py`. Its tests passed.

The separate `paper-P12-top200` workload selected 200 of 201 invented
symbols on seven independently funded accounts. At 20 simulated budget
units per second per venue, 3,600 BUYs opened in 39.14 s after preparation.
There were 200 aggregate SELLs. During an HTX outage six venues reconciled
171 additional BUYs and new placements paused. After recovery and explicit
resume, seven partial SELL fills raced cancellation. The run ended with
200 replacement SELLs and 3,400 open orders. The extended replay preserved
3,437 fills and rejected a conflicting fee. Verification compared 44 backup
receipts with source journal prefixes. Separate processes reopened the
restored account without a new placement. Emergency halt latched in
375 ms on a 50-symbol recovery drill, but 900 cancels became eligible only
after a second recovery pass. A latch is not exchange cancellation.

The following independent fault probes reproduced on the final build.

* A mock OKX fill with a contradictory raw `clOrdId` still posted one unit.
  A conflicting unified client ID correctly held the account. Contradictory
  raw order type and execution time also passed when absent or different
  in the unified fields. Require an explicit check of conflicting evidence
  before admitting these replies. Keep CCXT as the parser.
* Passing the full OKX balance envelope directly to reconciliation failed
  on aggregate metadata. The currency-only control passed. One parsed
  Bitfinex open order failed the real pagination policy for lack of a safe
  timestamp. The synthetic cursor succeeded. Build and verify the private
  snapshot adapter, ordering and venue-specific coverage before any send
  path. A timestamp tie still requires proof of settlement order.
* Changing only the [OKX completion field](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks)
  or [Gate window flag](https://www.gate.com/docs/developers/apiv4/en/spot/)
  to unfinished in mocked replies produced identical journal inputs just
  after the local close. The timestamp filter alone cannot prove venue
  finality. Check those flags before committing candles. No unfinished
  price was demonstrated in the public comparison.

Resolve these gaps offline first. Intended-venue and account evidence,
observed minimum 48-hour paper operation and separate activation approval
remain outstanding. Public observations grant no private read or send authority.

Evidence is local under `/opt/grid-runs/live-audit-20261229-K7mSSPeK/`.
See `verified.json`, `verify.py`, `post-suite/`, `post/`, `public/` and
`recheck/`. The implementation digest changed from `3333bdca0f29` to
`d049aaacf39c`. Journal configuration includes that digest. Keep the matching
build for each journal and use fresh state for the new build. The previous
owner sources are preserved in `before/owner.tar`. No existing journal,
dataset or service was upgraded.

### 2026-12-29 · MR listing age, ranking and decision alignment

The separate P12 protection study allows two adjacent hourly reviews for
the funded preposted C++ research grid with protected ranking, venue seats,
narrow spacing, step TP, capped reentry, wick minimum, carried gaps and
5/15-minute confirmations. Checkpoint restoration accounts for the optional
confirmation field before reading the cycle flags. The offline audit checks
the reported count against the plan. All 10 CTest targets and 279 focused
research and gallery tests passed, plus 14 publication hook checks. These
checks cover restart, lost selection, three Open/Close stress modes and the
sequential screen. Python trading profiles and runtime authority are unchanged.
See `docs/RESEARCH_SWEEP.md` for the experiment.

The P12-A-step-cap automatic paper feed and newly prepared C++ reentry
studies use spot USDT observations. The historical multi-quote inputs and
the low-level legacy snapshot reader remain available for comparisons.
An observation-only source contributes evidence for a reviewed asset
identity and never receives trading authority. One completed minute in
(T − 30 days, T] is sufficient for membership in the current identity
epoch. An explicit market stop removes it immediately. A resumed market
needs a close from the new epoch. The last verified minute can support
membership even when too old to authorize a new paper bid.

For reentry, scripts/mr_usdt.py checks the original registry against
the trading subset. A separately bound calendar covers observation-only
sources. The local input check identified 5,963 USDT sources, including
4,744 trade-capable and 641 observation-only after instrument exclusions.
The calendars contain 583 and 82 events respectively before further
eligibility checks. One replacement observation file required comparing
the full 30 days before its permanent stop against the hash-bound backup.
The 43,143 minute records matched byte for byte. Actual SIN and HOUSE
slices lost the KuCoin listing at 2026-08-14 08:00 UTC. The plan digest
is ca3768d11e7a36d6de0aab43849ac6a44111e1976d690c325bbdbdc3f00f0991.
The new cache is separate. Reuse checks bind the source parts, both
calendars and the window input. Historical reports keep their old inputs.

Protected supports sigma_days 7, 30 and 90 with a fixed seven-day trend
and 30-day drawdown. History warmup includes the left reference close.
The example retains sigma_days 7 and wick_days 30. The wick penalty
halves the ranking score once. The narrow ladder uses listing count
independently of the penalty. The existing reentry restriction to the
first three ceilings is unchanged. The five-minute minimum can lift a
flat grid's anchor without changing its spacing. A funded position keeps
its cycle geometry. Venue and portfolio confirmation now preserve a
fresh bid across the minute boundary. Dips and expired evidence still
interrupt confirmation. Gate and OKX candle completion flags are checked.
Keep a matching build for recovery of each existing journal.

A separate empty-portfolio sensitivity calculation at 23:00 UTC on 730
dates held the selected 220 markets per date fixed. A 90-day listing
window would narrow the 4% step to 3% in 271 of 160,600 observations,
31 already penalized for repeated wicks. Correcting only the missing
observation stops reverses 111 narrow choices in the USDT comparison.
These are prospective grid choices. No new spacing heuristic was enabled
and no full replay or rebuilt historical return series was produced.

Local checks used a Release build with LTO off. All 10 CTest targets
and 301 focused research tests passed. An isolated copy passed 1,046
Python owner checks. The same-filesystem account-lock checks passed
separately. Concurrent source changes during a working-tree test were
detected by the journal version guard. The guard is unchanged. Follow-up
copies passed 230 feed, profile and recovery checks and 191 focused MR,
listing, minute, account-lock and C++ decision checks including the
reference reducer. The sets overlap. Checks cover 21 combinations of
step ceiling and depth, sparse history, ranking and quotes arriving
500 ms before the minute. Python requires confirmed orders, rules and
current book evidence. The C++ candle path retains simulated crossing
assumptions. There was no account access, venue order, deployment or
service activation during this work.

### 2026-12-29 · Account recovery, candle verification and runtime latency

The Python owner remains paper-only. This check used CCXT 4.5.91, public
market data and invented accounts. No authenticated endpoint, sandbox
order, real order, installation or activation was used. The matching
C++ comparison build is `/opt/grid-builds/mr-parity-20261229/`. The saved
P12 result still selects 40. The 200-symbol exercises used the separate
`paper-P12-top200` profile. Neither configuration certifies market rules.

#### Account and cancellation changes

* `AccountRead` consumes a fixed spot roster, complete balance envelope,
  open and closed orders, required terminal lookups and executions in
  bounded slices. A changed revision, missing page evidence, contradictory
  amount, unexpected debt or unidentified execution stops the read.
  Bitfinex and BingX active lists use the bounded array from the pinned
  SDK endpoint. They cannot supply a fabricated history cursor. One mock
  200-symbol read installed the roster once for 601 SDK calls. The
  supervisor accepts the resulting fixture only on an explicitly read-only
  invented account. A mock revision cannot prove real account completeness.
* Retained OKX fields can veto the normalized client ID, external binding,
  spot terms or chronology. The owner uses [OKX execution time](https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-transaction-details-last-3-days)
  separately from the SDK pagination timestamp. The control posted one
  unit once. Wrong client IDs, a market order disguised as a LIMIT and
  future execution time each caused a hold with zero newly posted units.
  Equal unsequenced timestamps still block settlement.
* A supervisor halt during exhaustive recovery can withdraw verified
  orders on healthy venues. An interrupted venue must supply a fresh
  matching open-order page tied to its connection generation. A reconnect
  invalidates this evidence. A cancellation reply cannot release funds.
  Full reconciliation still has to prove final quantities and fees before
  replacement. The standalone account reader remains read-only.
* With an account read underway at 20 mock units/s, the first cancellation
  of 522 orders moved from 8.976 s to 355 ms. For 900 orders it moved from
  15.321 s to 199 ms. Halt latched at 58 ms in the latter run. The last
  cancellation took 63.403 s and full settlement 65.313 s. Both ended
  halted with zero working or queued orders and verified backups.

#### Candle evidence and limits

The public checks ran between 00:54 and 01:06 UTC. Fresh tails tried
WebSockets first. Historical pages and fallback used the credential-free
public route. HTTP connection and close counters balanced. A proxy-route
failure could fall back to direct. BingX returned 403 and KuCoin returned
302 on their proxied catalogue attempts. Both stopped there. These readings
establish neither direct availability nor an exchange-wide outage.

| Public catalogue | Eligible USDT markets | Priced BTC minutes of 1,080 | Complete matching hourly OHLC of 18 |
| --- | ---: | ---: | ---: |
| Gate | 1,496 | 1,080 | 18 |
| OKX | 485 | 1,080 | 18 |
| XT | 290 | 1,080 | 18 |
| HTX | 593 | 1,080 | 17 |
| Bitfinex | 67 | 1,070 | 12 |

On HTX at 19:00 UTC on December 28 the first minute had zero trades and
repeated the prior close of 48,432.04. The hourly open was 48,495.51,
the next minute's open. A second read reproduced both exchange values.
All 18 closes matched. Six Bitfinex hours had missing minutes. These gaps
remain explicit. The XT and Gate closing-minute WS observations and OKX
HTTP fallback agreed with the later public rechecks. OKX and Gate
completion markers survive the SDK cache and duplicate REST timestamps
are rejected before SDK clipping.

A sparse page used to stall when the first minute after an anchor and
the requested final minute were both absent. The feed can search up
to 60 minutes back within the same listing epoch. It verifies a shorter
page against the original closed rows once and trims earlier evidence.
Unconfirmed candles, changed replies and absent tails cannot become
confirmed empty minutes. Real Bitfinex data reproduced this case. The
repair retained 13 prices and one gap and stopped before the missing
tail. A separate offline feed replay from the archive retained all 988
new prices byte for byte, ten interior gaps and a pending final minute.

Twelve local processes validated the structure and recorded SHA-256 for
6,447 archives comprising 120,467,340,912 bytes. Hashes are observations
of the local inputs. Of 2,931 eligible catalogue names, 2,930 had matching
archive names and 2,623 had all 180 prices between 07:00 and 10:00 UTC
on December 25. No archive reached the probe time. The latest local
close was December 25 at 11:06 UTC. A separate 30-day Gate and XT replay
used 38,102 local minutes and 5,098 previously downloaded public minutes
per market. The fresh 1,080-minute overlaps matched. Both runs preserved
their cursor, ranking features and journal bytes through restart and
verified restore. This leaves current full-universe history unproven.

#### Measured software latency

The owner stages mutable orders and lots for settlement, reuses immutable
historical fills, combines equal unfilled lock terms and avoids rebuilding
unused reverse maps. Each balance and each active order still requires
current evidence. Snapshot publication hashes the exact encoded venue map
once. For multiple venues with at least 1,024 combined orders and trades,
an already warm spawned pool encodes independent invented-account slices.
The owner assembles them in canonical order and remains the only writer.

The table compares three runs per build over 4,346 invented markets with
200 selected across seven separately funded venues. Each run used eight
workers and a high mock request ceiling to isolate application latency.
Figures are medians across runs. The first two rows use 30 samples per
run and reconciliation uses seven. Host load varied.

| Operation | Before, ms | After, ms |
| --- | ---: | ---: |
| Normal step with posted BUYs | 61.55 | 49.11 |
| Normal step with inventory | 69.13 | 59.23 |
| Incremental account reconciliation | 83.90 | 60.35 |
| First review and 3,600 placements | 4,792.63 | 4,663.78 |
| 200 fills and initial aggregate SELLs | 1,222.81 | 993.32 |
| 200 more fills, cancellations and replacements | 1,633.52 | 1,310.47 |

All six runs matched on funds, inventory, orders, costs, fees and cycle
state. In 24 rotating comparisons of the same 1,300,586-byte snapshot
with 4,000 orders and 400 trades, median publication took 81.92 ms with
the old double encoding, 43.56 ms with one serial encoding and 25.47 ms
with the warm pool. Files matched exactly. Failed publication retained
the last good snapshot and allowed the same revision to retry. Publication
still synchronously waits for a stable account image and durability.
Journal encoding, settlement and full status reporting remain measurable.
The 200-symbol mock timings do not predict private API latency.

At 20 mock budget units/s per venue, continuous refresh and 300-command
waves opened 3,600 BUYs in 39.033 s after preparation. During an HTX
disconnect six venues reconciled 171 further BUY fills and placements
paused. Seven partial SELLs raced cancellation. After reconnect and an
explicit resume, the run held 200 replacement SELLs among 3,400 open
orders. Extended history reached 3,437 fills. A conflicting fee held
the affected account. A separate process reopened the restored state
without a new placement. The verification compared 44 backup receipts
and 177,549,911 bytes against source journal prefixes. A second mock
stream workload made 52,549 WS book observations, exercised malformed
data and fallback, and closed its clients.

#### Verification and remaining gates

The clean source run passed 1,111 live tests including C++ decision checks.
The exchange and boundary suite passed 309 and the retained native smoke
tests passed two. Ruff checks, formatting and mypy passed on 92 files.
An earlier isolated copy omitted the reviewed asset registry and other
research fixtures. Its 13 failures are retained in the test log. All
24 affected checks passed after supplying the fixtures, and the clean
source run had no failures or skips. No live configuration or market
policy was relaxed to make a test pass.

Local evidence is in `/opt/grid-runs/owner-validation-20261229-1UYv9FP3/`.
Use `verified.json`, `verify.py`, `integrated/`, `coverage/`, `public/`,
`source-suite/`, `verified-suite/`, `snapshot-test/` and `result-profile-short/`.
The emergency baseline is under
`/opt/grid-runs/priority-halt-20261229-feqZWcLf/priorrun/`. Preserve matching
sources for older journals. The baseline digest begins `a1b1f1eaf728`
and the verified build begins `fe7d8fa31e95`. Start fresh paper state for
the changed build. No existing journal or dataset was migrated.

Before live use, the remaining work includes permitted access to the two
missing catalogues, complete current history and verified product and
trading rules, evidence for the first real account's balances, order IDs,
pagination, execution ordering and fees, an observed minimum 48-hour
paper run, and separate live approval. Private sessions remain disabled.

### 2026-12-29 · Paired historical listing horizons

The owner approved an isolated offline comparison of a seven-day USDT
listing lifetime with the 30-day P12-A-step-cap control. The automatic
Python paper owner retains 30 days. No account, order or running trading
profile was changed. The C++ replay binds the optional listing_days_v1
field to the prepared data. Only 7 and 30 are admitted, with omission
preserving the 30-day control. Each horizon uses the same verified
delisting and identity data. Neither the seven-day protected volatility
window nor the 30-day wick penalty changes. The gallery identifies the
listing horizon separately from those two settings.

A local read-only check of all four 15-minute source parts compared
380,267,520 feature rows. The non-count fields matched byte for byte.
P differed on 1,849,240 rows before selection and trading. No shorter
horizon produced larger venue or market counts. These counts include
warmup and inactive markets. The controlled, simulated financial outcomes
belong to the age study's own verified reports. Tests covered the exact
expiry boundary, readmission, inconsistent cache rejection, preservation
of 30-day drawdown history, paired inputs and dual mapping reservations.
The C++ build passed 10/10 CTest targets.

### 2026-12-29 · Direct BingX and KuCoin, WebSocket timing and order progress

The owner requested direct public connectivity on these two venues and
investigation of CCXT failures. CCXT 4.5.91 remained pinned. The public
observations below ran from 01:16 to 01:30 UTC during development. The
final build subsequently ran offline. The owner is still Python, with
C++ as an offline behavior and configuration reference. This work did
not change either listing horizon, the saved P12 profile, venue funding,
the full-grid reservation policy or any private execution gate.

#### Public transport findings

Both public catalogues returned 200 directly from this host. The earlier
403 and 302 were specific to the observed proxied requests. Their exact
issuer is unknown. The application now selects direct HTTPS before any
proxy lookup for exactly `open-api.bingx.com` and `api.kucoin.com` after
checking the request allowlist. The other hosts retain proxy-first HTTP
with direct recovery for transport failures. Responses, policy errors,
TLS failures and rate limits never trigger an alternate route. The public
clients carry no account keys or private data. Per-call HTTP connections
close even after a failed read. The public KuCoin session negotiation
stays within the public client.

| BTC/USDT public observation | BingX | KuCoin |
| --- | ---: | ---: |
| Eligible USDT spot symbols | 500 | 817 |
| Direct HTTP attempts, all closed | 52 | 49 |
| Closed one-minute rows | 1,080 | 1,080 |
| Exact hourly OHLC comparisons | 18/18 | 18/18 |
| WS book messages in a ten-second sample | 14 | 79 |
| WS minute messages in that sample | 20 | 3 |
| First book on a cold socket in that sample | 761 ms | 154 ms |
| First closed minute read, previous 500 ms setting | 707 ms | 545 ms |
| First closed minute read, new 50 ms setting | 248 ms | 94 ms |

The hourly comparisons use 07:00 UTC on December 28 through 01:00 UTC
on December 29, exclusive. The two timing samples started about 350 ms
after different minute boundaries. Each agreed with a second HTTP read
about nine seconds later. Each timing reflects one observation.
A separate continuous public trial triggered book recovery in 50–52 ms.
The deadline controls how long the application waits before fallback.
The exchange determines publication frequency and connection latency.
[KuCoin documents its 50-level spot snapshots](https://www.kucoin.com/docs-new/3470070w0)
at 100 ms when the market changes.

* BingX sent valid depth frames. Its SDK handler indexed the missing
  `inverse` property of the preloaded spot market and raised `KeyError`
  inside message handling. A four-second wait reproduced the symptom.
  Explicit spot metadata restored the stream.
* KuCoin could spawn negotiation without an initialized event loop.
  Cancelling a waiting symbol also cancelled the shared bootstrap future.
  The stream now initializes CCXT and retains one shielded public spot
  negotiation. It selects public depth-50 snapshots, avoiding a separate
  full-depth bootstrap. Three successive WebSocket books passed.
* A connected socket and a cached candle do not guarantee a final row.
  The SDK waits for the next update, which may cover only the open bar.
  Offline frame replay also reproduced delayed partial closes and stale
  rows carried across reconnections. BingX and KuCoin minute and hourly
  WS tails lack a reliable completion flag in these handlers. The owner
  tries WS first and requires a bounded, independently closed HTTP row.
  All 2,634 invented minute and hourly observations across both rosters
  exercised these handlers. Changed final prices came from the HTTP
  evidence. The roster-wide test did not download every symbol's history.
* The final continuous reader retains one outstanding book wait per
  symbol across short timeouts. While the prior quote is fresh, an idle
  interval neither re-dates the quote nor floods REST. Actual gaps and
  malformed data trigger recovery. Timing, incomplete rows, missing
  finality, invalid rows, network errors and SDK failures have distinct
  counters. Raw messages and connection strings stay out of the counters.
* Additional socket-denied fixtures reproduced failed numeric operations
  on XT bid indices and Bitfinex signed P0 sizes. Gate deletion deltas
  have zero size. HTX can send integer sizes and unquoted decimal prices.
  Narrow per-instance parser corrections preserve exact numbers, checksum
  handling and strict snapshot validation. Bitfinex still lacks an
  acceptable book timestamp in these SDK paths. Its
  [optional WebSocket timestamp flag](https://docs.bitfinex.com/docs/ws-general)
  requires separate framing and timestamp verification. No local time
  substitutes for an exchange observation.

Combining earlier public catalogues with the two direct observations gave
4,248 venue-symbols, captured at different times. Of these, 4,247 matched
an archive name, 3,769 had all 180 observations on December 25 from
07:00 to 10:00 UTC, and 2,734 also had usable public rules. No product
was verified for live trading. BingX's pinned `parse_market` populates
the unified minimum amount only for non-spot markets. All 500 spot
products therefore wait for verified minimums. Precision alone cannot
supply that amount. The earlier HTX zero-trade opening minute and ten
unpriced Bitfinex minutes remain as observed. The Bitfinex gaps do not
by themselves identify a cause. Current full-history coverage remains open.

#### Paper scheduling, storage and latency

A 201-market stream selected 200 symbols with the separate top-200 paper
profile. The mock published a fresh timestamp every 200 ms and changed
the bid every four seconds. Previously 40 cycles completed only 112 of
3,600 placements in 99.9 seconds. Even an unchanged book blocked the next
placement. On the final build all 3,600 placements completed in 55.799
seconds at the configured mock rate. A deliberate malformed response
also exercised one proxy outage and one direct fallback. The owner still
checks the original quote's age, the current rules and account state.
Changes in depth, quantity or reference, including a change followed by
a reversion, still interrupt the affected placements. The MR feed retains
its separate confirmation and interruption rules.

The stream now sorts validated numeric levels once and avoids a second
conversion of each trusted book. Raw caller inputs still require complete
validation. In six samples per build, parsing and preparing 200 synthetic
books at 100 levels per side fell from 246.21 to 111.82 ms median, with
identical binary event hashes. At 20 levels the figures were 52.31 and
23.76 ms. These measurements exclude network waits, matching and journal
writes. Synchronous matching groups open orders once per venue and batch.
A separate 4,800-batch differential test matched 11,836 trades. The
paper SDK retains only bounded, checked market metadata. Each placement
still validates its own current ID, precision and exact request.

The sole writer now publishes a detached invented-account image after
off-thread preparation, using the existing bounded spawned pool for
large images. It remains available for emergency controls during encoding.
An in-progress writer commit or device sync can still delay a control.
The publication tests cover an injected write failure, nested mutations,
double cancellation, close, and a concurrent halt overtaking resume.
A failed or cancelled preflight authorizes no send. Eighteen verified
peer withdrawals finished before release of a stalled lane in the
single-slot recovery test. Fixture-only account restrictions persist
across a failed first read, restart and backup restore.

#### Final verification

Three local runs per build used 4,346 invented markets, seven independent
accounts, 200 selected symbols and eight spawned workers. The mock request
ceiling was high for this comparison. The figures below are medians across
runs, with 30 observations per steady phase and seven per reconciliation
phase. Other work contended for CPU and the filesystem journal. Small
differences are inconclusive.

| Operation | Previous build, ms | Final build, ms |
| --- | ---: | ---: |
| Steady step with open orders | 54.27 | 46.33 |
| Steady step with inventory | 68.23 | 58.76 |
| Account synchronization | 79.73 | 59.27 |
| Initial review and all 3,600 placements | 4,205.39 | 4,220.99 |
| 200 first fills and aggregate sells | 1,131.16 | 846.12 |
| 200 additional fills, cancellations and replacements | 1,480.86 | 1,177.26 |

Initial placement time was essentially unchanged. All six runs produced
the same financial digest, 400 fills, 200 cancellations and one working
SELL per selected symbol. The canonical binary snapshot and its digest
were checked again after publication. A separate paced run at 20 mock
units per venue per second opened 3,600 orders in 39.335 seconds, isolated
an outage, and completed cancellation and replacement. Across restarts
the extended run retained 3,437 executions, rejected a changed fee and
reopened the verified copy. The 900-order emergency recovery latched in
67 ms and began cancellation in 199 ms. Final settlement took 65.403 s.
The hardware and exchange limits still matter.

Local socket-denied checks passed on build `39fc4a6fa9af` with 1,146
live tests, 323 boundary and exchange tests and two native regressions.
Ruff and mypy passed for 100 files. The live suite retained its offline
C++ comparison tests. Independent verification checked 44 inactive
backup receipts and 178,226,245 bytes against journal prefixes. The
previous build was `fe7d8fa31e95`. Keep its sources with existing
journals. The new digest requires a fresh paper workspace. No prior
journal, historical dataset or research result was changed.

Local evidence is under
`/opt/grid-runs/owner-latency-20261229-ldXZEyzB/`. See `verified.json`,
`direct/`, `coverage/`, `rollover/`, `final-suite/`, `final-integrated/`
and the paired benchmark directories. The failed pre-fix stream exercise
remains in `integrated/ws.log`. No credentials, private requests, sandbox
or exchange orders, hosted CI, deployment or activation were used.
Real account evidence, current full-universe history, verified products
and trading rules, the observed 48-hour soak and explicit live approval
are still outstanding.

The 2026-12-29 historical study in
`/opt/grid-runs/equity-mr-age-20261229` completed and published all eight
verified packets. Both controls used the corrected USDT observation
calendar. The GRIDWIN1 observation payloads matched for all 1,616,136,960
bytes after their distinct binding headers. Both arms traded in 79/79
available venue-months over one year and 150/150 over two years in each
path. Over 24 months, L07 raised monthly Equity growth by 0.03 and
0.22 percentage points versus L30, while the maximum daily-close
drawdown rose by 0.90 and 0.97 percentage points (OHLC and OLHC).
The maximum loss from the December 2 close to December 4, 2025 was
larger under L07 on both two-year paths. The study uses assumed B1 rules
and provides no evidence for changing the existing live owner policy.
Results SHA-256 8eede7fcaf4d1673d189b31094315ca773c83535b6d560f6675f13e5c92b7c93.

### 2026-12-29 · P12-A-step-cap with 90-day listing expiry

The follow-up adds 90 as a third explicit research value of
`listing_days_v1`. Omission and the automatic Python owner still use
30 days. The MR-08 reference uses 90 days for ABN and accumulates listings
from first observation. The GRID comparison varies only the age of the
last completed candle used for observed USDT membership. Protected ranking,
seven-day volatility, 30-day wick and drawdown histories, step-based local
TP, reentry protection and independent venue funding stay fixed.

The extension checks the archived L07 and L30 receipts and compares
each scientific plan after aligning the horizon, feature bindings and
configuration ID. It replays only L90 and binds the previous report
to the new study. Old links and binaries remain separate. The new 90-day
window is checked against both source versions when reconciling a
replacement observation file. For the MTRG source 129,543 records matched.

The four 15-minute feature parts covered 380,267,520 rows including warmup.
Relative to L30, P changed on 2,591,361 rows. E and P never decreased,
all other fields matched, and the 1,616,136,960-byte GRIDWIN1 payload was
identical after the binding header. At the hourly reviews in the two-year
window, 69,259 of 59,150,840 pair observations with ranking features
changed from P=1 to P≥2 (52 pairs including 47 on Gate). These are
potential step changes before ranking, capital checks and cycle locks.
Missing history alone cannot establish illiquidity.

Local validation passed 10 CTest cases and 259 targeted Python tests,
including expiry, reactivation, window isolation, independent funding,
archived controls and publication. The extension in
`/opt/grid-runs/equity-mr-age-90-20261229` verified four packets and
published four cards. All 12 comparison IDs resolved in the active
catalogue. All eight earlier scenario summaries matched the prior report.
In both two-year paths 47 of the 52 affected pairs traded and 42 had
different BUY or SELL counts. With 90 days the monthly Equity gain was
20.50% / 24.16% against 21.00% / 25.31% with 30 days. Daily-close drawdown
changed from 1.95% / 1.25% to 2.17% / 1.05% (OHLC / OLHC). Both L90
starts traded every covered venue-month, 79/79 and 150/150. These are
historical simulations under B1 assumptions only.
Results SHA-256 c0939b4ba934e4ba479945589597b12003a44801a4bc66c5705803a78da944e3.

### 2026-12-29 · P12-A-step-cap with 90-day rankings

The owner subsequently requested the prototype's 90-day window for
ranking. The offline comparison in `/opt/grid-runs/equity-mr-rank90-20261229`
preserved L30 USDT listings, 30-day wick penalties, hourly top 220, venue
seats, separate funding and the 3–4% trading step with local TP equal to
that step. Each candidate differs from the matched L30 control by just
one ranking field. Protected 90 changes the volatility window only.
ABN10 and ABN EQB use daily 90-day measurements, independent of the
execution path. The MR-08 reference also changes the portfolio selection
and listing universe. Those settings were held fixed here.

The C++ policy and offline Python auditor admit the two ABN scores for
the narrow capped reentry profile. The offline fixture checked all four
rankings in a mixed packet, both direct and shared decisions, aggregate
SELL, capped reentry and restart. Local checks passed 10 CTest cases,
400 Python tests, Ruff and mypy using the viewer environment. The live
Python owner, network access and deployment gates remain unchanged.

All 12 new trajectories were verified and published. The four prior
control summaries matched their original report and all 16 IDs resolved
in the active catalogue. Over 24 months, monthly Equity gains on OHLC
and OLHC were 21.00% / 25.31% for Protected 7, 14.62% / 17.08% for
Protected 90, 15.34% / 18.57% for ABN10 and 9.73% / 12.06% for ABN EQB.
ABN10 reduced daily-close drawdown on all four paths. Both ABN methods
traded 140/150 observed venue-months over 24 months and 73/79 over 12.
The first ABN trades in the continuous test occurred on 2025-04-08 on
BingX and 2026-10-12 on XT. Both Protected variants traded every
observed venue-month. This is an offline comparison under B1 assumptions.
Results SHA-256 8eb4820fc823cbda0a836c624fde9c3221688c797d099d42c222ee2fcd7ee0a2.

### 2026-12-29 · Launch audit and public candle replay

**Live remains disabled.** The audited Python implementation digest starts
with `39fc4a6fa9af`. CCXT was pinned at 4.5.91. Configuration rejects live
mode, the private session refuses provisioning and reconciliation still
requires invented account state. No private access, credentials, external
orders, service changes or activation occurred. The date and times below
are UTC. This audit corrected the public route and watch deadline in this
runbook. The runtime remained unchanged.

The socket-denied suite passed 1,146 live-module tests, 323 boundary and
exchange tests and two native regressions. Ruff and mypy passed over 100
files. Reverification of earlier same-build evidence covered 200 selected
symbols, 3,600 BUYs, 200 aggregate SELLs, 3,437 executions and 44 inactive
backup receipts matching 178,226,245 bytes of journal prefixes. These are
mock results. The selected full-P12 profile remains top 40.

From 01:48:44 through 01:53:20, all seven public catalogues succeeded.
All 168 metered HTTP attempts closed, including 10 direct BingX and 11
direct KuCoin attempts. Of 4,248 eligible active spot USDT markets, 2,906
passed the public rule parser. Zero had verified product approval. The
fresh BTC/USDT minute watches all reached the 50 ms cutoff and recovered
over HTTP. The 30-day MR replay combined local binaries and captured public
pages at a fixed December 29 01:00 cutoff. Each of seven paused owners
reopened at its saved cursor. All seven restored journals matched their
backups byte for byte across 7,493,190 bytes and preserved ranking features.
The original journals each appended one verified backup audit event.

| BTC/USDT | Priced minutes of 43,200 | Hourly OHLC matches since December 25 10:00 |
| --- | ---: | --- |
| BingX, Gate, KuCoin, OKX | 43,200 each | 87/87 each |
| HTX | 43,200 | 82/87, all 87 closes matched |
| Bitfinex | 42,595 | 87/87 using priced observations, 45 sparse hours |
| XT | 43,140 | Earlier public rows through 00:00, final hour missing |

HTX lost a response body after HTTP 200. Resuming recovered the remaining
4,220 rows. Five hourly opens matched the second minute after a flat
first minute at the previous close. XT's first historical request and
HTX's separate single-minute check received HTTP 403 before candle parsing.
Offline CCXT request replay verified the paths, units and bounds. The
captured counters cannot identify the refusing hop or its reason. Neither
refusal triggered route switching. Bitfinex had 605 unpriced minutes and
12 close conflicts among 37,563 overlaps. Raw exchange responses for all
12 individual reads matched the fresh bulk data and CCXT output. Two
conflicts fell within repair ranges. The merge keeps local overlaps
without comparing prices. The source of the archive differences remains
open. Preserve the original datasets.

Additional socket-denied probes found launch blockers.

* On two syncs each, four malformed OKX balance envelopes let an invented
  fill post and cleared recovery. Duplicate currency, liability, second
  account and conflicting frozen funds were lost in normalized views.
  Extra acknowledgements and contradictory account or product modes also
  passed the isolated adapter. Validate the retained response before
  posting and keep ambiguous orders under reconciliation.
* P12 accepted a valid hash under another symbol. It published a December
  25 12:00 close despite 54–58 missing minutes on seven BTC archives. All
  six available exchange closes differed. Across the roster, 3,259 matching
  files ended in the first six minutes of that hour. On 80 Gate markets
  with invented approvals, 100 versus 720 hours changed six top-40 seats
  with zero history waits. A later import did not repair the ranking.
  Restart recovered 80 markets and zero subscriptions. Bind sources to
  symbols, prove hour completion and lookback, then restore subscriptions.
* HTX, XT and Bitfinex accepted 12 of 12 unfinished minute or hourly
  fixtures. During a separate book test, a valid retained WebSocket result
  waited behind HTTP and triggered redundant recovery on the next poll.
  In 20 runs per build with an 80 ms frame and 450 ms simulated HTTP
  service time, median delivery was 500.77 ms on the audited build and
  80.42 ms in an isolated trial. Both used the 50 ms deadline. The trial
  allowed a validated frame to win during timeout recovery and required
  separate confirmation for candles without completion flags. It passed
  157 focused tests and all 32 rollover cases. The MR book loop and default
  supervisor idle interval still add independent waits of 250 and 1,000 ms.

Local evidence is in `/opt/grid-runs/launch-audit-20261229-WZO4A6Dx/`.
See `findings.md`, `verified.json`, `trial-verification.json`, `public/`,
`clean/`, `p12-check/`, `balances/`, `ws-rollover/` and `candidate/`.
The related selection tests are in
`/opt/grid-runs/p12-audit-20261229-PpzxAUGg/`. The trial digest
`afd1f5a7c2fb` is separate from the audited runtime. Its patch has no
real-network or full-system validation. Before a canary, resolve account
and history admission, verify intended account and exchange behavior,
complete the observed 48-hour fault soak and obtain explicit approval.

### 2026-12-29 · P12 admission, delivery latency and private REST safeguards

**Execution stays disabled.** The Python implementation is
`c00767a81761787df9923f5de3fcf3656555daad7a8fdf27b7b6bba31d8213aa`.
CCXT is 4.5.91. These checks used stored public captures, synthetic accounts
and intercepted SDK calls. No new exchange requests, credentials, account
access, sandbox orders or deployment occurred. Keep older workspaces and
backups with their matching implementation. Use fresh state for this build.

#### Market delivery and closed candles

* The continuous reader retains a WebSocket wait per symbol. On a quiet
  timeout, a valid frame can win while HTTP recovery is pending. It cancels
  and joins the HTTP task and checks closure. A simultaneous HTTP result,
  a policy refusal, a malformed frame or a sequence gap still receives the
  required checks. A gap needs a new snapshot. Quiet polls never refresh a
  quote's timestamp. The 50 ms wait starts fallback and gives no upper bound
  on delivery time.
* The pinned Gate and OKX parsers retain explicit close flags. Without
  trustworthy finality, the other five venues require a bounded closed
  HTTP candle. A new open bar alone cannot certify an old cached close.
  Of 32 rollover fixtures, all 28 late or stale minute and hourly bars used
  the independent close, and four explicitly final frames avoided HTTP.
* Public catalogues and recovery requests disable aiohttp's automatic GET
  retry. Each physical attempt passes through the route and budget checks.
  BingX and KuCoin use the two allowlisted direct public origins. Other
  public origins can switch from a proxy to direct on a route failure.
  A refusal, a rate limit or a broken response body cannot trigger bypass.
  `public_http_failure` in the supervisor monitor reports only route type,
  stage, bounded cause, status, byte count and elapsed milliseconds.
* The supervised loop wakes on queued market work. Linux directory
  notifications also wake it for binary control publication. The usual
  input reader still checks the file, session and sequence. The configured
  interval remains the idle heartbeat and covers missed notifications.
  Each MR book reader can progress independently after the owner consumes
  its prior event. P12 commits each page before requesting the next one.

In 20 offline runs per build with an 80 ms book and a 450 ms HTTP service,
median delivery fell from 500.766 ms to 80.362 ms. Median recovery start
was 50.169 ms. A separate paused, single-venue P12 replay measured time
from injecting frames to the end of a supervised step including binary I/O.
The heartbeat was 60 seconds. Each workload had 120 measurements.

| Changed books out of 200 | Median | p95 | Maximum |
| --- | ---: | ---: | ---: |
| 1 | 2.85 ms | 5.43 ms | 23.00 ms |
| 200 | 23.26 ms | 30.95 ms | 122.49 ms |

Two generation-2 collections lasting 98.34 and 68.73 ms overlapped the
122.49 and 98.14 ms bursts. The test had no orders. One binary emergency
control took 9.48 ms through a completed step. Exchange timing, sustained
throughput and cancellation latency require separate measurements.

#### History and restart

A supervised full-P12 review needs 720 closed hours for its 30-day window.
The status fields `history_hours`, `history_required` and `history_since_ms`
show coverage and the next missing start. A later source record or the final
minute of the hour proves the hour has passed. A sparse hour can therefore
supply a last observed close. This does not certify every minute as priced.
SHA-256 alone cannot identify a market. Use the archive convention
`venue_USDT_BASE.bin`, or supply `--source-market venue:BASE/USDT` for a
custom filename. Explicit labels cannot rename a different canonical file.
Batches reject aliases to one file. Restart uses committed subscription IDs
only with public streaming enabled. It preserves rule ages and cannot grant
new price evidence or product approval.

At 100 hours all 80 Gate sample markets waited. A 720-hour input restored
the full original top 40 and matched all features from a one-shot import.
A separate test used the same last observed prices and invented routing
and approvals. It recovered all 80 subscriptions twice, stopped the first
pass at 400 hours with 80 blocked requests, and finished 560 pages across
the two passes without skipping the missing prefix. The symbol-swap and
hard-link fixtures failed admission. The seven BTC archives excluded their
partial final hour. Six reached 720 hours with saved exchange tails.
XT remained at 634 hours.

The MR repair path compares overlapping candles, including the anchor just
before a resumed gap. A contradiction records both rows and their source
identity in `mr_history_conflict`. That market cannot buy or automatically
advance through the conflict after restart or restore. Keep the original
data and investigate the source before any remediation.

| BTC/USDT minute replay to 2026-12-29 01:00 UTC | Outcome |
| --- | --- |
| BingX, Gate, HTX, KuCoin, OKX | 43,200 priced minutes each. Five HTX hourly opens still differ. All 87 HTX closes agree. |
| Bitfinex | Quarantined at the repair conflict for December 19 16:04 UTC. 29,040 priced minutes committed before the repair stopped. |
| XT | 43,140 priced minutes. The prior HTTP 403 left the last 60 minutes unavailable. |

The seven restored MR journals matched 7,156,050 backup bytes, with the
same cursors and ranking features. The archive discrepancy and the issuer
of the earlier HTTP 403 remain unresolved. No prices were invented to fill
a gap. The original datasets remain unchanged.

#### Private transport and account scope

The pinned SDK can prepare the intended request for direct private REST.
Both the account binding and the separate order authorization still refuse
by default. The private path checks market, account, method, origin and
request terms, including after throttling, with a bounded response, TLS,
no redirects, no proxies and no automatic replay. The signer and network
were intercepted in all private checks. The order gateway still accepts
invented accounts only.

The raw envelope can veto information that a unified CCXT view drops or
overwrites. All seven venues have intercepted balance and history fixtures.
The OKX duplicate cash, liability, second account, conflicting frozen
balance and foreign holding cases all kept zero new inventory and a recovery
hold on both reads. The control credited exactly one unit across two reads.
All six conflicting placement or cancellation acknowledgements failed.

Only OKX and Gate have passing intercepted placement contracts. HTX drops
the client identity, XT and KuCoin can return only an order ID, Bitfinex
needs a verified numeric client ID mapping and BingX has an unresolved
precision conversion. These five direct placements are refused before
signing. A REST reconnect checks balances before and after pagination
and returns `complete=False`. Private stream continuity, unknown-order
discovery, actual account modes, fees and exchange retention remain
unverified. A venue ACK cannot establish cancellation finality.

#### Repeated offline acceptance workload

The original P12 receipt remains top 40. The separate test profile selected
200 of 201 invented markets on seven independently funded venues. The paced
run allowed 20 request units per second per venue, two per account read
and one per order. It opened 3,600 BUYs in 39.727 seconds from resume.
The first 200 fills produced 200 aggregate SELLs. With HTX unavailable, six
venues reported 171 additional fills. Reconnection and seven late partial
SELL fills left 407 executions and 200 replacement SELLs with 3,400 orders
open. The extended run reached 3,437 fills, isolated a fee contradiction
and reopened a restored copy. All 44 verified, inactive backups matched
177,490,993 bytes of source journal prefixes.

The separate streaming test made 12 price changes and handled one malformed
book and a proxy timeout with one direct recovery. All 201 symbols supplied
hourly data and 143 required independent confirmation. The 29 and 50 symbol
recovery drills latched emergency controls in 124 and 53 ms respectively.
Completion took 37.506 and 65.570 seconds for 522 and 900 cancellations
under the test rate limits. The latch and cancellation times are distinct.

The final local run passed 1,224 live-module tests, 323 boundary and
exchange tests and 14 native tests. Ruff and strict mypy passed on the
107-file scope. The first comparison run rejected historical fixture names
and an incomplete terminal hour. The fixtures now use canonical filenames
and a last-minute record. Both comparison paths read identical input bytes.
An interrupted test process left no completion receipt. A fresh full
live-module pass produced the count above.

#### Timed offline observation

`scripts/soak_supervised.py` uses a separate observer and a socket-blocked
paper worker. The first smoke trial reproduced a P12 quote expiring at a
UTC minute boundary. The driver now records the rollover, refreshes quotes
and requires a new valuation. A persistent hold fails the trial. The
corrected smoke run took 41.505 seconds and verified six backups and three
restores. Smoke mode skips the hour waits and cannot satisfy a timed gate.

The wall-clock trial started at 2026-12-29 02:33:54.906 UTC. At the
owner's request it stopped after 8h 56m 18s. The partial observations
and verified shutdown restore are recorded in `stopped-results.json`.
The exercise uses invented data, a graceful
fresh-process restart and a simulated throttle. The throttle check proves
an initial blocked request and waits separately for the remainder. The
halt withdraws working orders and retains owned inventory. No real account,
public-market soak, production crash or deployment acceptance follows.

The evidence root is `/opt/grid-runs/launch-changes-20261229-blGP09WZ/`.
See `verification.json`, `verify_results.py`, `final-live/`, `final-suite/`,
`p12-audit/`, `real/`, `integrated/`, `final-smoke-verified.json`,
`observed-build/`, `observed.sha256`, `observed/monitor.bin` and
`verify_observation.py`. Read the binary monitor with the frozen module's
`--status` mode. Require `complete` and `observed_48h` plus the verified
receipts before crediting the timed result.

### 2026-12-29 · Bitfinex reconciliation, XT recovery and seven spot adapters

The selected P12 result remains `a9ec5f1be419a1daa8d8828edcba6255`.
The repair and offline validation build is
`871f52fa365a6d7e189474f8989078326e14c0763a3e753f8fb345b4c851821d`.
Only credential-free public data was obtained from exchanges. All order,
balance, fill, restart and emergency tests used invented accounts with
network access denied or transport intercepted. Both private permissions
remain closed.

#### Bitfinex BTC/USDT

The 12 disputed December candles have three agreeing public observations
per minute. The [bulk and individual candles](https://docs.bitfinex.com/reference/rest-public-candles)
and OHLC rebuilt from 994 [public executions](https://docs.bitfinex.com/reference/rest-public-trades)
agree on every corrected price. Each old OHLC matches a strict prefix
of the trades within that minute. The final executions occurred 58.747
to 59.990 seconds into their respective minutes. That supports early
sampling as a cause. It cannot identify which historical process wrote
the older rows. All volumes agree at eight quantity decimals. Two raw
sums differ from candle volume by at most 1e-17. Trade identities and
timestamps were checked without assuming an order within timestamp ties.

Only those 12 original records differ in the derived Bitfinex copy.
The extension adds 5,032 priced minutes. The 30-day window ending
2026-12-29 01:00 UTC contains 42,595 priced minutes and 605 confirmed
unpriced minutes. No artificial candles were added. All 87 overlapping
hourly candles match the aggregate of available minutes.

#### XT BTC/USDT

A direct credential-free request for the same 1,000-minute window
previously refused with HTTP 403 succeeded. Separate reads returned the
missing 60 minutes and the corresponding hourly history. The earlier
refusal occurred before CCXT parsing. Existing evidence cannot identify
the refusing hop. The policy now selects the exact public origin
`sapi.xt.com` directly from the outset alongside the previously checked
BingX and KuCoin hosts. An explicit policy refusal still ends a request.
Private traffic cannot use the public proxy pool.

The normal stream attempted its minute and hourly WebSocket reads first.
Both hit the 50 ms fallback threshold. The historical recovery used
eight direct HTTP requests and closed all eight connections. The probe
allowed 3 seconds for direct HTTP. The normal default remains 1 second.
The eight intervals between recorded results, starting at probe launch,
were 157–271 ms including SDK work and any watch delay. All 5,280
consecutive minutes through 02:00 UTC matched 88 independently fetched
hourly OHLCs. All 62 overlaps with the old archive match byte for byte.
The derived archive adds the remaining 5,218 records. This validates the
fallback and the historical range. It does not establish a successful
XT WebSocket-only backfill.

#### Reusing the verified data

The evidence root is `/opt/grid-runs/seven-repair-20261229-W4YmeAvL/`.
The original files under `/opt/datasets/crypto_1m/` are unchanged.
`settlement.json` lists every corrected close, its evidence and both
original and derived hashes. `settle.py` rechecks the saved public data.
The read-only binary override is `reconciled/minute-sources.bin`, with
SHA-256 `927d2231576f7cdd9b9fca3982de9231feeeef529ad0b874ee85442c16690de4`.
Its two canonical source files and `proof.bin` sit alongside it.

For a fresh MR public-paper history, supply that absolute manifest path
via `--minute-sources` on the supervised public stream. The schema
`grid-minute-sources-v1` maps each explicitly named market to an absolute
path and SHA-256. Unlisted markets retain the normal root. A rejected
pin raises a diagnostic and cannot reselect the original archive.
Bounded CCXT recovery remains available. Gaps still require public
confirmation. A previously quarantined journal stays quarantined.

P12 uses the same paths and hashes through `Owner.import_histories`.
`p12.py` replayed the seven BTC/USDT histories with one halted Python
owner and zero funding. All seven reached 720 hourly closes by 01:00 UTC.
The restored journal matched the backup byte for byte. Separate P12 and
MR replays of both repaired archives matched every saved feature on four
reopens. All 2,880 quarter-hour bars on each market had observations.
The compiled C++ reference agreed on the anchor bits and feature flags.
P12 protected scores differed by at most 1.23e-15 relative. Python
maintains listing topology separately. These checks concern input and
feature parity and do not certify strategy returns or real execution.
The five HTX hourly open discrepancies reported earlier are unchanged.

#### Public rule coverage and execution checks

The saved seven catalogues were replayed through pinned CCXT 4.5.91
with sockets denied. The binary round trip retained every symbol.
Rule readiness counts numeric and structural checks only. No public
row was granted private permission or product approval.

| Venue | Active spot USDT | Rule-ready | Outstanding public evidence |
| --- | ---: | ---: | --- |
| Gate | 1,496 | 1,496 | Current reference where required |
| KuCoin | 817 | 817 | Account and product checks |
| HTX | 593 | 593 | Current reference where required |
| BingX | 500 | 500 | Account and product checks |
| OKX | 485 | 0 | Minimum cost |
| XT | 290 | 0 | 283 minimum amounts, 1 minimum cost, 6 opening restrictions |
| Bitfinex | 67 | 0 | Minimum cost |
| Total | 4,248 | 3,406 | 842 blocked on public rules |

BingX step size, tick, two-sided API status and notional limits are
checked against the research semantics and the unified market. XT
price precision can establish the price tick when PRICE is absent.
It cannot establish the base minimum. All four [XT LIMIT bounds](https://doc.xt.com/docs/spot/Market/GetSymbolInformation)
apply to grids, TP placement and replacement, exits and final dispatch.
Missing or stale price references prevent admission. A pair also needs
independent opening-restriction evidence. The public catalogue alone
does not supply a continuous verified reference. Research-only
assumptions about absent minima cannot authorize placements.

* HTX, KuCoin and XT accept the expected single-order-ID acknowledgement
  only as a key for one independently preflighted, paced detail read.
  Only corroborated ownership, terms and quantities can bind a placement.
  An uncertain result never sends the BUY or SELL again.
* Bitfinex uses the durable creation sequence for the numeric client ID
  of a new supervised order. The full internal identity remains in the
  journal. Cancellation preserves the original binding. A signed request
  must preserve the numeric type and exact body. Only a matching single
  spot LIMIT notification is accepted. Real account onboarding would
  still need to protect the [UTC-day identifier namespace](https://docs.bitfinex.com/reference/rest-auth-submit-order)
  across independent runs and restored older state.
* BingX uses precision-checked decimal text in the official SDK's final
  spot parameters. Preflight checks the exact request and the outbound
  query is checked again. An omitted client ID triggers one bounded
  lookup. Missing or conflicting ownership remains unresolved.
* A new paper gateway resets any previous adapter cursor. This prevents
  an incremental delivery from a prior writer from substituting for the
  required exhaustive first snapshot. The seven-account test reopens
  after 126 BUYs, reconciles partial fills and exercises late cancellation
  fills while maintaining one aggregate SELL per market.

The first boundary run rejected the changed SDK call shape. Its explicit
allowlist now names the same fixed parameter builder used at preflight
and dispatch. The rerun passed. The revised build passed 1,362 live-module
tests, 328 boundary and exchange tests and 14 native checks without skips.
Ruff and strict mypy passed over 110 files. A repeat initially failed to
collect three modules after a research fixture gained new imports. The
repeat used hash-checked NumPy 2.5.5 and PyArrow 26.0.1 in an isolated
test directory. All 1,704 test identities and outcomes matched the
first pass. See `accepted/` and `research-packages.txt`. The running
environment was unchanged.

The separate top-200 stress profile placed 3,600 BUYs in 39.111 seconds
from resume at 20 weighted requests per second per venue, then processed
3,437 fills including extended history. Six healthy venues reconciled
during a fee conflict. All 44 inactive backup receipts matched
176,264,648 bytes of journal prefixes. A separate accelerated fault run
verified six backups and three restores. The selected P12 profile
remains top 40. See `verification.json`, `integrated/`, `suite/`,
`final-smoke-verified.json` and `observed.sha256`.

#### Timed validation of the repaired build

The owner requested an early stop and verification. Both observations
stopped on December 29 at 11:30:13 UTC while waiting for hour 12.
No test workers, coordinators or waiting verification processes remain.
Each worker paused the supervisor and wrote a shutdown backup. The
coordinators record the interrupted phase as failed. Neither run
completed the 48-hour requirement.

| Build | Start UTC | Time to stop request | Financial frames | Longest observer gap |
| --- | --- | ---: | ---: | ---: |
| Original | 02:33:54.906 | 8h 56m 18s | 16,242 | 10.916 s |
| Repaired | 03:04:28.835 | 8h 25m 44s | 15,238 | 11.076 s |

Both runs passed the 1-hour and 6-hour checkpoints. Each reconciled
the six reachable accounts during an HTX outage, seven late fills and a
lost OKX cancellation reply. Each recorded 4,000 placements, 407 fills
and 200 cancellations. Each paused with 3,400 simulated working orders,
including one aggregate SELL on each of 200 symbols. No actual orders
were placed. Stopping did not perform an emergency withdrawal.

The observer and financial journal chains verified for both builds.
The four inactive backups matched 467,924,957 bytes of source journal
prefixes. Only the backup audit record followed each final copy.
Both restored copies reopened halted with reconciliation required.
The supervisor monitor omits one unselected market. Comparing the
full 201-market restores against the last full tick reproduced both
financial digests. The filtered views matched the shutdown monitors.
All seven independent cash, inventory and execution totals reconciled
in each run. The 12-hour fee fault, 24-hour restart, 36-hour throttle
and 48-hour withdrawal remain unobserved at their scheduled times.
The accelerated tests exercised these scenarios separately.

Each evidence root retains `stop-request.bin`, `stopped-results.json`
and `stopped-restore.json`. The repaired build's evidence root also
contains `verify-stopped.py` and `verify-copy.py`. No private access or
live activation follows from this evidence.

#### Empty BUY grid and valuation of other positions, 2026-12-29

The Python owner checks all held positions in `Runtime._can_buy` before
permitting new exposure. A held asset without a usable full-quantity mark,
even on another venue, blocks replacement of an empty BUY grid.
`_trail` drops the candidate minimum (`mr_rise`) while permission is
absent. Submission also checks the portfolio. This protects the whole
portfolio without sharing money between venues.

A local paper diagnostic used two invented accounts, disabled external
sockets and observed cancellation requests only. The empty grid A had
anchor 100, step 4% and first BUY 96. A's bid was 110 from minute 1,
except for 105 at minute 3. B held one unit on the second venue with a
minimum sell value of 85. The following outcomes repeated identically.

| B observation | First 22 cancel requests for A | Replacement anchor |
|---|---:|---:|
| Full bid depth, or price exactly 85 with adequate depth | Minute 6 | 105 |
| Insufficient bid depth or stale quote at minute 5 | Minute 11 | 110 |
| Insufficient depth at minutes 5 and 10 | None through minute 12 | — |
| Fresh price 84 from minute 2 onward | None through minute 12 | — |

Reservations remained intact. No cancels were sent. The diagnostic
measures the start of replacement. A subsequent fill or a failed
preflight can prevent a new grid. The portfolio gate, five-minute
minimum, SELL-based reentry and order finality were left unchanged.
The historical C++ listing comparison does not reproduce live book
availability or estimate the cost of these paper delays.

#### MR grid funding priority, 2026-12-29

The Python paper owner ranks eligible markets by descending final score
(including the configured wick discount), then ascending exact ladder cost,
then ascending SHA-256 of the UTF-8 source ID (`venue:BASE/USDT`). The same
tie-break chooses among markets of one asset and resolves ties in the
portfolio top. A venue seat preserves membership and gives no spending
priority. Each venue still pays for its own complete minimum-lot grids and
fees. If a grid fails its quote, ownership or cash checks, the next eligible
candidate can use the remaining balance. Existing orders keep their reserves.

The hourly review records a one-based `mr_rank` for selected markets in the
binary journal and exposes it in status. Subsequent decision ticks reuse
that order, including after restart and account reconciliation. A fill or
confirmed cancellation may release cash. It cannot reserve a new MR ladder
ahead of another candidate solely because its report arrived first. Admission
waits for the next decision tick. Protective SELLs, cancellations and fill
accounting still run as reports arrive. The five-minute minimum-bid uplift,
SELL-based reentry and independent ownership checks are unchanged. The
legacy non-MR admission convention remains reproducible separately.

A changed implementation digest requires a separate paper directory. Use
the original code and its original journal together for recovery. Never
mix journals or bypass the identity check. Research-only `spacing=ranked`,
`max_step_pct` and `wick_signal=up` are rejected by the Python schema.

Offline verification used `GRID_SWEEP_TEST_BINARY` pointing at
an isolated copy of `/opt/grid-builds/mr-ranked-20261229/grid_backtest`
(SHA-256 `768bac2968dba58f3e63e5ff3491ab943982aafc3fd882c26771929e6ea1dbbf`)
and an isolated Python source snapshot. All 178 tests in
`tests/live/test_mr_*.py`, `test_cpp_conformance.py` and
`test_current_cpp_configuration.py` passed.
The four new C++ comparisons use two invented markets sharing 3,000 USDT.
They check every BUY price and quantity for exact ties, cheaper grids,
the wick penalty and an unaffordable higher-ranked grid. Eight further
funding tests cover restarts, hourly rank changes, SELL reentry competition,
separate wallets and rejection of unsupported research profiles.

An earlier broad `tests/live` run passed 1,429 checks and had four failures.
Three lock tests required a hard link on the same filesystem as `/tmp`.
One restart refused a changed implementation digest during concurrent
source edits. The 13 lock checks and that restart case passed together
on the same filesystem. Two later comparison tests encountered a C++
rebuild mid-run. The isolated copy above removed that race.
Ruff lint and mypy passed on the five Python files touched by this change.
The checks used no exchange access or real accounts. No live activation
was performed.

### Exchange-specific spot LIMIT rules, 2026-12-29

The Python paper owner now checks native spot restrictions alongside the
pinned CCXT 4.5.91 unified market. Public metadata, a product approval,
and a usable order at the current price are separate checks. None grants
private account access. The C++ research profiles, venue wallets and full
P12 grid funding policy are unchanged.

#### Saved catalogue replay

The input consists of seven credential-free December 29 captures. In the
table, a static pass means a paper LIMIT can be sized under the declared
assumptions. For each pass the offline check prepared one BUY and one
SELL using exact synthetic prices and minimum sizes. It compared the
intercepted SDK fields with the requested size, price, side, instrument
and client ID. The sample prices do not establish current liquidity or
a fully funded ladder.

| Venue | Captured | Static passes | SDK requests matched | Remaining restrictions |
| --- | ---: | ---: | ---: | --- |
| BingX | 500 | 491 | 982 | Nine trading windows conflict with active status. A later relisting can supersede an older suspension. |
| Bitfinex | 67 | 0 | 0 | December has pair details only. The exchange membership list is absent. |
| Gate | 1,496 | 1,479 | 2,958 | Sixteen scheduled delistings and a pooled pair were excluded. 1,472 passing rows lack a published maximum base amount. |
| HTX | 593 | 593 | 1,186 | LIMIT orders use the applicable general and side-specific caps. A separate price reference is required. |
| KuCoin | 817 | 817 | 1,634 | Require minimum funds, current spot price limits and depth protection for marketable orders. |
| OKX | 485 | 288 | 576 | Excluded 194 rows on instrument status or category and three on pending rule changes. Paper assumptions apply. |
| XT | 290 | 2 | 4 | 171 rows lack explicit LIMIT and GTC permissions. Of the other 119, 117 lack a base minimum. Only CAW/USDT and ELON/USDT passed. |
| **December total** | **4,248** | **3,670** | **7,340** | **578 held, zero product approvals, zero requests sent to an exchange** |

The [Bitfinex Configs](https://docs.bitfinex.com/reference/rest-public-conf)
reader intersects native pair details with the exchange list before CCXT
maps the IDs. A separate replay used the two same-study November 19
response files, each checked against its original digest. All 66 USDT
pairs passed the static paper checks and all 132 requests matched. No
November membership was applied to December metadata. The combined
public GET was intercepted locally and still needs a fresh venue response.

The [OKX instrument catalogue](https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments)
has a USD LIMIT value cap. This paper model assumes 1 USDT per USD and
keeps a tighter unified ceiling when present. For non-RPI OKX and
[Bitfinex size-based limits](https://support.bitfinex.com/hc/en-us/articles/115003283709-What-is-the-minimum-order-size-on-Bitfinex)
a missing minimum cost can be modeled as zero only in the explicit paper
path. The status and binary market record expose the assumptions. In the
strict path missing minimum-cost evidence remains unresolved. BingX uses
the [published notional and step filters](https://github.com/BingX-API/api-ai-skills/blob/main/skills/spot-market/api-reference.md)
and both API trading flags. XT never fills in blank permissions, takes
decimal precision as a missing minimum, or borrows a research B1 rule.

#### Evidence required at order time

- [Gate's two-minute average](https://www.gate.com/help/trade/trade/17244/about-spot-trading)
  and the [HTX price reference](https://huobiapi.github.io/docs/spot/v1/en/)
  need independently identified, fresh observations. The current public
  book supplies neither. These placements stay blocked without explicit
  evidence. A midpoint or a candle close cannot substitute for either.
- [XT public trade data](https://doc.xt.com/docs/spot/WebSocket%20Public/TradeRecord)
  uses the last validated trade time, with a bounded
  [one-trade fallback](https://doc.xt.com/docs/spot/Market/QueryRecentTransactions).
  Apply both upper and lower bounds on each side. A new book cannot renew
  the trade time.
- [OKX price limits](https://www.okx.com/docs-v5/en/#public-data-websocket-price-limit-channel)
  use the public price-limit channel first and a restricted per-instrument
  GET as fallback. A disabled, ambiguous or stale band grants no new order.
  A delayed GET cannot overwrite newer WebSocket data. Equal timestamps
  with different limits invalidate the band until a later observation.
- KuCoin book data still uses WebSockets first. The
  [public WebSocket ticker](https://www.kucoin.com/docs-new/3470222w0)
  lacks the absolute bounds. One shared
  [v2 public SPOT snapshot](https://www.kucoin.com/docs-new/v2/rest/ua/get-ticker)
  per stream supplies them, fetched at most once per two seconds. Its
  nanosecond timestamp is converted to milliseconds. Separate
  [execution depth protection](https://www.kucoin.com/docs-new/rest/spot-trading/orders/add-order)
  applies to the immediately executable part of a marketable LIMIT.
  A passive bid deep in a ladder does not consume ask depth.

The guarded public HTTP transport uses no account credentials or cookies,
checks exact paths and instruments, disables redirects and closes the
connection after each attempt. The new subscriptions are scoped to
eligible products with explicit approval. HTTP recovery for a missing
absolute bound runs in the background. The book can still be observed
while placement waits. Portfolio liquidation estimates, full-grid
reservation, queued attempts, last send checks and aggregate SELL
replacement all use the applicable restrictions. A blocked replacement
leaves the existing protective SELL in place. Cancellation and recovery
remain available.

The replay denied external sockets and used invented accounts. All
6,358 probes requiring a dynamic reference rejected placement when it
was omitted. No new public exchange queries, private calls, orders,
credentials, service installation or long-running soak were used for
this rule review. Current exchange acceptance and the separate observed
48-hour requirement are still open. The implementation digest changed.
Preserve older binaries and journals with their original owner for
recovery.

#### Local validation

On the final source revision, 1,890 distinct cases passed with zero
skips or failures. These comprised 1,548 live-engine tests, 328 exchange
and network-boundary tests and 14 native comparisons or recovery tests.
Ruff lint, formatting and mypy passed for the checked scope of 119 files.
The seven-account supervised workload selected 200 of 201 invented
markets, placed 3,600 simulated BUYs and, following 200 seed fills, held
one aggregate SELL on each selected market. Its shutdown backup verified.
This workload used synthetic trading terms, separate from the archived
per-market sizing replay.

The first broad run used the older mr-parity binary and failed two
ranking comparisons. Two CLI cases also failed with a generic LiveError
while separate runs overlapped. The final suite used the current
mr-ranked-20261229 C++ build with each test assigned to one group. The
four funding comparisons and both CLI cases passed again in isolation.
Those six rechecks are excluded from the total.

The two earlier timed tests remain stopped. Both passed the one-hour
and six-hour checks. They ran for 8h 56m 18s and 8h 25m 44s before the
stop request. Both restored financial digests were checked again against
the final paused records. Each retained 3,400 simulated working orders
and required reconciliation. These observations predate this change.

The evidence root is
`/opt/grid-runs/venue-rules-20261229-Q1CUW6Rs`. The final source digest is
`b4731a798b634cb9415a0093405548f4454ddfc3bce29dbefec77fb740d2b06a`.
The `final/` directory contains test logs and JUnit results.
`replay/offline-e3rbz13j/` contains the binary records for each venue,
a binary report and its readable copy. All recorded input and output
hashes matched. The source digest was stable through this replay.

### Native market data and LIMIT verification on seven venues, 2026-12-29

All seven public feeds supplied at least two usable book observations
for one selected pair per venue. At each pair's own observation time,
the offline full-P12 reducer reserved a complete grid plus fees and
built 18 BUY LIMITs. All 126 unsigned requests matched the original
symbols, prices and amounts. No private account was accessed, no order
was sent and no product acquired live approval. The previous timed runs
remain stopped. The observed 48-hour requirement is still open.

#### Fresh public catalogues and price evidence

The earlier saved-catalogue study remains historical evidence. This
independent pass used December 29 public responses for all seven venues.
The table counts active USDT candidates after basic filtering. Passing
static checks permits a paper sizing test. Dynamic checks used just the
named samples at separate times, without ranking or portfolio selection.

| Exchange | Candidates | Static pass | Held | Pair tested | Full grid with fees in simulated USDT |
| --- | ---: | ---: | ---: | --- | ---: |
| Gate | 1,497 | 1,478 | 19 | BTC/USDT | 54.44491477 |
| HTX | 593 | 593 | 0 | BTC/USDT | 18.31905111 |
| KuCoin | 817 | 817 | 0 | BTC/USDT | 5.8417235 |
| OKX | 485 | 288 | 197 | BTC/USDT | 5.84364535 |
| XT | 289 | 2 | 287 | ELON/USDT | 90.18007572 |
| BingX | 500 | 491 | 9 | BTC/USDT | 9.36765405 |
| Bitfinex | 67 | 59 | 8 | BTC/USDT | 23.39402598 |
| **Total** | **4,248** | **3,728** | **520** | **7 samples** | **7 independently funded accounts** |

The Python owner retains the pinned CCXT 4.5.91 clients and their market
mapping. Venue-specific readers handle missing source times, permissions,
reference prices and sequence numbers. The public book watch defaults
to 50 ms before fallback handling. This interval is a local wait budget.
It cannot guarantee a 50 ms exchange response. The public transport
restricts HTTP paths and instruments, sends no private data, closes each
HTTP attempt and preserves the existing direct routes for BingX and
KuCoin. An unavailable price reference can stop placement while the book
continues updating. Cancellation and recovery remain available.

- [Bitfinex Configs](https://docs.bitfinex.com/reference/rest-public-conf)
  returned pair details, exchange membership and securities together.
  Eight USDT securities also appeared on the exchange list and were
  excluded. All 196 matching V1 and V2 pairs agreed on size limits.
  [WebSocket flags](https://docs.bitfinex.com/docs/ws-general) request
  exchange time, socket-wide sequence and the
  [book checksum](https://docs.bitfinex.com/docs/ws-websocket-checksum).
  A gap invalidates the socket's books. An untimed REST book cannot
  repair exchange time. A separate six-sample public run observed
  110–118 ms book age with zero HTTP fallbacks.
- [XT depth updates](https://doc.xt.com/docs/spot/WebSocket%20Public/OrderbookManage)
  now use a guarded 500-level snapshot with buffered deltas instead of
  waiting for the SDK's 26-frame bootstrap. The receiver checks the
  update range, exchange timestamp, side ordering and remaining coverage.
  A hole requires another snapshot. The short-depth stream sometimes
  repeats an update ID in its time field. That value cannot prove age.
  [Native symbol lookups](https://doc.xt.com/docs/spot/Market/GetSymbolInformation)
  reproduced the missing fields in bulk, multi-symbol and individual
  requests. Of 289 candidates, 170 lacked explicit permission and 117
  more lacked a minimum base quantity. Precision alone cannot establish
  a minimum lot. CAW/USDT and ELON/USDT passed static checks. CAW had
  stale [trade evidence](https://doc.xt.com/docs/spot/Market/QueryRecentTransactions)
  during its sample and remained on hold. ELON supplied a usable trade.
- [Gate's two-minute price rule](https://www.gate.com/help/trade/trade/17244/about-spot-trading)
  leaves the weighting unspecified. In paper mode the new reader covers
  the rolling interval with two closed one-minute candles and the current
  partial candle. A weighted mean of those trades must lie within their
  extrema. The low times the BUY factor and the high times the SELL
  factor give conservative bounds. They can defer otherwise valid orders.
  The reader uses [WebSocket candles](https://www.gate.com/docs/developers/apiv4/ws/en/)
  and a bounded [three-row snapshot](https://www.gate.com/docs/developers/apiv4/en/spot/)
  with the response's gateway time. Missing or inconsistent history,
  minute rollover and evidence over five seconds old require refresh.
  In a separate seven-book check, the first waited for history and the
  next six passed. Seventeen scheduled delistings and two unsupported
  pairs were held. The base quantity ceiling remained unknown for 1,471
  static candidates. Strict operation still requires verified evidence.
- The [HTX spot API FAQ](https://huobiapi.github.io/docs/spot/v1/cn/)
  identifies the latest execution price for LIMIT protection. The first
  trial using trade times alone produced eight books with no usable
  reference. The exchange-timestamped ticker now requires agreement
  between native lastPrice, close and the unified last price. The
  per-symbol public trade fallback checks the latest match for ambiguous
  prices and stale timestamps. Two ticker observations passed both sides.
- [OKX ordinary spot LIMITs](https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments)
  have a USD value cap. The owner checks actual price times base quantity
  times a fresh [USDT-USD index](https://www.okx.com/docs-v5/en/#public-data-rest-api-get-index-tickers)
  against maxLmtAmt. The shared index was 0.99897 in this sample.
  [SPOT price limits](https://www.okx.com/docs-v5/en/#public-data-websocket-price-limit-channel)
  and the index must both be current. The REST probes for BTC and ETH
  returned MARGIN and were rejected. The SPOT channel worked over port
  443. Status or category withheld 194 pairs and pending rules withheld
  three more. Ordinary paper orders exclude
  [RPI-specific sizing](https://my.okx.com/docs-v5/log_en/#2026-08-18).
  OKX and [Bitfinex](https://support.bitfinex.com/hc/en-us/articles/115003283709-What-is-the-minimum-order-size-on-Bitfinex)
  still assume no additional quote minimum only in the labeled paper
  path. Strict operation requires an explicit minimum.
- [KuCoin's public spot snapshot](https://www.kucoin.com/docs-new/v2/rest/ua/get-ticker)
  supplies the absolute bands missing from the streamed ticker, shared
  across symbols. [BingX](https://github.com/BingX-API/api-ai-skills/blob/main/skills/spot-market/api-reference.md)
  enforces the published step and notional limits. Nine candidates had
  conflicting trading windows.

#### Verification and limits

The offline replay denied external sockets. For each of 3,728 static
candidates it intercepted one minimum-size BUY and one SELL at invented
test prices before signing. All 7,456 payloads matched. All 6,356 checks
requiring dynamic evidence denied placement when that evidence was
removed. Product approvals stayed at zero.

The separate grid test used profile a9ec5f1be419a1daa8d8828edcba6255
from research/python_paper.example.json. It applied the captured books
and public rules to invented, preselected accounts with 10,000 simulated
USDT each and configured paper fees. With 0.00000001 USDT less than the
required reservation, each account withheld all 18 levels. No wallet
borrowed from another. These samples do not establish real balances,
fees, permissions, live fills, exchange reconciliation or a simultaneous
seven-venue trading session. The activation gates remain closed.

After correction of Bitfinex test-client cleanup and an optional-client
type check, 1,960 distinct tests passed with no failures or skips. The
suite covered 1,618 Python live-engine cases, 328 exchange and boundary
cases and 14 selected native checks. Ruff lint, formatting and mypy
passed across the checked 126 files. The test run used the local
mr-ranked-20261229 C++ reference build. No hosted runners were used.

The evidence root is
`/opt/grid-runs/native-rules-20261229-5GXHPRYZ`.
Use `replay/offline-mhcc6yma/` for the final binary reports and
normalized markets. The original catalogue files include observations
from before the last code changes. The final replay reads the native
responses again. The accepted test logs and XML are in `accepted/`.
The binary report matched its readable copy and input, output and
implementation hashes verified. The final owner digest was
`fba3c4f7220fdb05d00e8c1f6e1b48b66e0d2c961e9495c330e18c2522031d5f`.
Preserve prior journals with their matching owner builds.

### Minimum LIMIT sizing across seven venues, 2026-12-29

The owner approved using a published minimum base quantity, a minimum
quote notional, or both. The Python catalogue now admits 3,838 of the
4,248 saved spot USDT candidates for static sizing. XT accounts for
all 110 additions. The previous report overstated the gap on XT.
All 117 pairs flagged for a missing base minimum supplied a quote
minimum. Seven of them still need evidence that opening restrictions
have expired. None of the other 3,728 previously admitted markets
lost eligibility or changed the price or quantity in either static
test order.

| Venue | Candidates | Previously eligible | Now eligible | Remaining holds |
| --- | ---: | ---: | ---: | --- |
| Gate | 1,497 | 1,478 | 1,478 | 17 scheduled delistings and 2 unsupported pairs |
| HTX | 593 | 593 | 593 | None |
| KuCoin | 817 | 817 | 817 | None |
| OKX | 485 | 288 | 288 | 194 status or category exclusions and 3 pending rule changes |
| XT | 289 | 2 | 112 | 170 missing LIMIT permissions and 7 unresolved opening restrictions |
| BingX | 500 | 491 | 491 | 9 conflicting trading windows |
| Bitfinex | 67 | 59 | 59 | 8 securities |
| **Total** | **4,248** | **3,728** | **3,838** | **410** |

#### Sizing and validation

Of the 3,838 admitted markets, 2,890 supplied both minima, 601 supplied
a quote minimum alone and 347 supplied a base minimum alone. The
original observations preserve missing fields. The owner records an
omitted floor in `missing_limits` and uses zero for that term in the
two-field Python and C++ calculation. Zero in the normalized rules is
an internal arithmetic convention. It makes no claim that the exchange
returned zero. A market needs a positive minimum. Precision alone cannot
qualify a market. A malformed filter remains an error.

At each rounded LIMIT price the existing planner takes the largest of
one quantity increment, the base floor and the quote floor divided by
price, then rounds up to a whole quantity increment. The [XT symbol
response](https://doc.xt.com/docs/spot/Market/GetSymbolInformation)
for BTC/USDT supplied a 1 USDT minimum and five quantity decimals. At
90,000 USDT the test order requires 0.00002 BTC. At 25,000 it requires
0.00004 BTC. This applies the approved policy to an absent quantity
filter. Exchange acceptance of these example orders remains untested.

The [OKX](https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments)
and [Bitfinex](https://support.bitfinex.com/hc/en-us/articles/115003283709-What-is-the-minimum-order-size-on-Bitfinex)
base minimum now suffices in both catalogue modes. The separate
paper-only quote assumption previously needed for those venues is
retired for new observations. A stricter observed quote floor still
applies. [BingX](https://github.com/BingX-API/api-ai-skills/blob/main/skills/spot-market/api-reference.md)
uses the notional and quantity increment. Deprecated sizes do not create
another minimum.

Published quantity and value ceilings still apply to each order. An
omitted maximum does not block sizing. HTX distinguishes BUY and SELL
ceilings. OKX still requires a fresh conversion index when it publishes
a USD LIMIT cap. An aggregate take-profit SELL can exceed a ceiling
even when each minimum BUY fits. The new test holds the existing SELL
when its replacement exceeds the cap. Without that cap the replacement
waits for confirmed cancellation. Product approval, dynamic prices,
opening restrictions, separate funding and complete grid reservation
remain independent gates.

#### Offline validation

The final local suite passed 1,973 distinct cases with no skips or
failures, including 1,631 Python live cases, 328 exchange and boundary
cases and 14 selected native cases. Ruff, formatting and mypy passed
for 126 files. Earlier test expectations that required both minima or
a mandatory BingX maximum were updated. The supervisor test now covers
both forms of single minimum and explicitly rejects missing both.

The replay used the seven saved December 29 catalogues with external
sockets disabled. All 7,676 unsigned CCXT LIMIT payloads matched their
terms. All 6,576 probes requiring dynamic references denied placement
without them. The independent C++ comparison used
`cpp/backtest/sweep_order_policy.hpp` and the local mr-ranked-20261229
research build. It matched Python on 11,514 minimum quantities and fit
decisions, 3,838 ranking costs and 69,064 generated grid levels. The
comparison used test prices and the same normalized rules. It checks
calculation parity separately from source interpretation, price
protection, wallet admission and execution.

The separate full-P12 test used profile
`a9ec5f1be419a1daa8d8828edcba6255` and one saved book per venue at
its own observation time. All seven invented wallets funded 18 BUYs
each. Each withheld the full grid at 0.00000001 USDT below its
required reservation. No private access, new public calls, orders,
deployment or live activation occurred. The two prior timed runs
remain stopped. Account evidence and the observed 48-hour gate remain
open. This change leaves the legacy native adapter, C++ research code
and earlier binary evidence intact.

The local evidence root is
`/opt/grid-runs/minimum-rules-20261229-htnvnSdd`. The final tests are
in `accepted/` and the final replay is `replay/offline-4h_lzryl/`.
Binary and readable reports matched. All observed inputs, payload
records, comparison inputs and source hashes verified. The final
owner digest is
`f1fdf460388f2c82c5c0519a28e107d0692c0483f41c5f0cfbb9b4dbd81a0d61`.

### Review of the 410 market restrictions, 2026-12-29

The seven saved public catalogues contained 4,248 spot USDT candidates.
The revised Python rules admit 3,859 for static minimum LIMIT sizing.
Of 191 markets investigated, 21 passed additional checks and 170 XT
markets still lack explicit order permissions. All 219 originally
excluded securities, stock products, ambiguous base identities and
scheduled delistings remain excluded. Six more stock products were
identified within the 170 XT rows. The following table counts each
market once.

| Venue | Candidates | Passed sizing | Held | Reason for the hold |
| --- | ---: | ---: | ---: | --- |
| Gate | 1,497 | 1,478 | 19 | 17 scheduled delistings and 2 ambiguous base assets |
| HTX | 593 | 593 | 0 | |
| KuCoin | 817 | 817 | 0 | |
| OKX | 485 | 293 | 192 | 189 stocks and 3 scheduled delistings |
| XT | 289 | 119 | 170 | Both LIMIT and GTC permissions unspecified |
| BingX | 500 | 500 | 0 | |
| Bitfinex | 67 | 59 | 8 | Securities |
| **Total** | **4,248** | **3,859** | **389** | |

#### What changed

[OKX instruments](https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments)
include a commodity category. Only the matching ordinary spot listings
for [PAXG](https://www.okx.com/help/okx-to-list-paxg-pax-gold-for-spot-trading)
and [XAUT](https://www.okx.com/help/okx-to-list-xaut-tether-gold-for-spot-trading)
were added from that category. Three other pairs retain their current
terms until the earliest applicable announced change.

| Instrument | Change | Effective UTC in the saved response |
| --- | --- | --- |
| RENDER/USDT | Price tick to 0.0001 | 2026-12-31 02:22 |
| RPL/USDT | Base minimum to 1 | 2027-01-04 02:14 |
| CVC/USDT | Base minimum to 100 | 2027-01-04 02:36 |

The automatic minute feed refreshes the catalogue at the deadline,
including during history preparation. The P12 packet path requires a
fresh catalogue from its producer. The owner checks expiry at ranking,
planning, valuation, exit and final dispatch. It retains the earlier
deadline through restart or an omitted announcement. The owner withdraws
old BUYs and preserves uncertain orders and confirmed inventory.
Cancellations remain available. Current terms must confirm the scheduled
values before the owner resumes using the instrument. A fresh book,
price band and any required USD index must cover the new term. A stale
quote is discarded individually, including in mixed batches. The actual
effective dates were still in the future at capture. The transitions
were exercised with simulated clocks.

[XT](https://doc.xt.com/docs/spot/Market/GetSymbolInformation) supplied
explicit LIMIT and GTC permissions and a 300-second opening guard on
CELO, CKB, FLUX, QNT, RAY, RENDER and STX. The new check requires a
positive-volume [closed minute](https://doc.xt.com/docs/spot/Market/GetKlineData)
that began in the current state. The entire guard must have elapsed
after the candle closed. An old state timestamp by itself is
insufficient. Fresh price protection is still required at dispatch.

All 170 remaining XT rows had empty orderTypes and timeInForces.
The [order schema](https://doc.xt.com/docs/spot/Order/SubmitOrder)
requires an order type and time in force. The public symbol documentation
supplies no permission default for blank arrays. The recorded bulk,
multi-symbol and individual lookups did not establish a replacement.
Six rows are stocks and nine others have neither published minimum.
Of the remaining 155, 101 also have an opening filter. The other 54 have
no opening filter. Stock tags and plate 284 are checked independently
if permissions subsequently become explicit.

[BingX status fields](https://github.com/BingX-API/api-ai-skills/blob/main/skills/spot-market/api-reference.md)
reported past stop times on AZUR, BTT, DAO, FOG, MCOIN, RIVER, RVV,
VELO and ZAI. Fresh metadata matched all 2,310 original symbol records
by ID. All nine had active two-sided API permissions and closed minutes
with positive volume after their stops. Future stops, conflicting
listing times, unresolved maintenance and absent activity still block
admission. Historical activity proves neither token identity nor
continuity of holdings. P12 ignores hours starting before the stop.
The minute feed uses a separate history epoch and refuses changed
identities. An independent historical cross-check found 48 DAO hourly
price discrepancies around its old stop. Their cause remains unverified.
No local dataset was altered.

Only applicable windows trigger activity lookups. The feed uses its
guarded public WebSocket path first. Neither venue supplies a reliable
finality flag there, so the restricted public REST reader verifies
volume on one closed page of up to 100 minutes for XT or 1,000 minutes
for BingX. The upper bound for this extra work is four concurrent
symbols, four seconds per symbol and six seconds per venue per refresh.
A timeout leaves the affected rows held. The pinned BingX spot parser
now receives the swap and linear flags on compact subscription rows.
No product ID is approved by a candle, an SDK payload or a public
catalogue. The new checks run only when public streams are enabled.

#### Evidence and limits

The additional bounded public observations comprised 14 XT HTTP
requests and 30 BingX HTTP requests plus three BingX WebSocket probes.
The capture clients were closed. The retrospective replay compared
only candles closed by the applicable catalogue cutoff. Some pages
were captured later. The offline replay disabled external sockets,
forced WebSocket timeouts for the recovery test and intercepted all
7,718 unsigned CCXT order payloads before signing. The 7,676 earlier
price and quantity pairs were unchanged. All 6,600 probes requiring a
dynamic reference refused placement when it was absent.

The C++ research header and Python agreed on 11,577 minimum quantities
and fit decisions, 3,859 ranking costs and 69,442 grid levels under
common normalized rules at test prices. A separate full-P12 replay
used result `a9ec5f1be419a1daa8d8828edcba6255` and seven saved books.
Each invented venue wallet funded all 18 BUYs and withheld the entire
grid at 0.00000001 USDT below the required amount. The BTC/USDT book
on BingX used its earlier matching catalogue. No later data was used
to authorize those 126 simulated orders.

The final local run passed 1,999 distinct tests with no skips, including
1,657 Python live cases, 328 exchange and boundary cases and 14 selected
native cases. Ruff, formatting and mypy passed for 126 files. A repeated
test run initially refused three broken symlinks left by fault injection
in the preceding run. The test now removes its own matching link after
closing the owner. All 13 ownership tests passed twice at the same path.
The production lock checks remain unchanged.

The evidence directory is
`/opt/grid-runs/eligibility-20261229-oG6PPi0y`. The accepted results
are in `accepted/` and `replay/offline-1pizwdp1/`. The file
`catalogue.csv` covers each of the original 410 holds. Binary records,
source hashes, replay results and the independent comparison inputs
verified. The Python implementation digest is
`1399475a8bddf9f50deb2e9fd891e9f2c621c6c8f668283aa1eaea2db1fdb782`.
Preserve old journals with their matching builds. No credentials,
private reads, exchange orders, deployment or activation were used.
The timed runs remain stopped. Account evidence and the observed
48-hour acceptance gate are still outstanding.

### Seven-venue readiness and normal runtime, 2026-12-29

**Live remains disabled.** This review used invented wallets, socket-blocked
CCXT fixtures and saved public data. No credentials, exchange requests, orders
on any exchange, changes to C++ or deployment were used.

#### Market eligibility

Of 4,248 previously captured spot USDT candidates, 3,859 passed static
minimum LIMIT sizing and 389 were held. No hold was attributed to a missing
maximum quantity. A published maximum can still reject a particular BUY or
the single SELL combining several fills. The engine never invents a missing
minimum from a maximum.

| Reason for holding the pair | Count |
| --- | ---: |
| OKX stock products | 189 |
| Bitfinex securities | 8 |
| Scheduled delistings on Gate and OKX | 17 + 3 |
| Ambiguous base asset on Gate, COIN/USDT and PG/USDT | 2 |
| XT returned empty orderTypes and timeInForces | 170 |

XT's blank arrays leave LIMIT and good-til-cancelled permission unresolved.
They do not establish a prohibition. These 170 include six stock products
and nine other listings with neither published minimum in the saved responses.
Each market appears once. The product, delisting and permission checks are
engine admission decisions. No product was approved for an account.

The socket-blocked replay intercepted all 7,718 unsigned SDK payloads.
All 6,600 probes requiring a dynamic reference refused the missing reference.
The actual C++ LIMIT policy agreed on 11,577 sizing and fit checks, 3,859
ranking costs and 69,442 levels under common normalized terms. A separate
full-P12 check of result `a9ec5f1be419a1daa8d8828edcba6255` admitted
18 BUYs per funded sample and zero one quantum below the required wallet.
The 200-symbol performance profile is a separate paper variant of that
top-40 selection.

#### Implementation

- The financial owner rechecks each venue's cash, live price protections,
  capacity and reservation constraints. An underfunded quote-fee grid can
  reuse its immutable levels and a proven minimum cost of a ladder prefix.
  Preparation copies the order list only when appending and keeps old records
  read-only. Partial fee payments apply to the relevant order.
- The owner reuses the sellable quantity and exact weighted bid within one
  valuation. It detaches catalogue display fields and builds current financial
  and time-dependent fields for each response. Successful dispatch can receive
  a short reconciliation receipt. Holds and emergencies retain full status.
  Each synchronization still scans the full roster before reusing the set of
  relevant accounts and allocations within that synchronous operation.
- The paper matcher skips sorting when a whole side cannot cross. The
  exact-number cache holds at most 8,192 strings of up to 128 characters.
  An invalid injected fill after placement leaves the order visible for
  inspection. The gateway verifies each read after its peers finish paging.
- Up to eight spawned workers encode detached history for large multi-venue
  saves. The sole writer atomically publishes the same canonical bytes. Only
  a successful publication allows reuse of unchanged order and trade bytes
  across book updates. Balances, books and metadata are rebuilt.
- The binary account synchronization envelope and `venue.bin` have a
  128 MiB aggregate bound. Individual accounts, journals and ordinary
  records retain 16 MiB bounds. There is no archival rotation in this change.

#### Observed latency

Four paired runs of the frozen original and final builds used 4,346 invented
markets, 200 selected symbols, seven independently funded venues, 3,600
initial BUYs and eight workers per build. The processes exchanged CPU groups
0–7 and 16–23 on alternate runs. Other studies used the host concurrently.
The table uses the median of four run medians for repeated operations and
the median of four durations for single phases. This is a local throughput
test with artificial transport budgets of 100,000 units per second.

| Operation | Before, ms | After, ms | Faster pairs |
| --- | ---: | ---: | ---: |
| Tick with resting BUYs | 110.02 | 103.31 | 3/4 |
| Tick with owned inventory | 98.06 | 96.92 | 3/4 |
| One refreshed book through the supervised step | 149.50 | 113.94 | 4/4 |
| 200 refreshed books through the supervised step | 173.21 | 139.97 | 4/4 |
| Unchanged account synchronization | 91.29 | 91.94 | 3/4 |
| First review and 3,600 placements | 5,963 | 4,892 | 4/4 |
| First 200 fills and aggregate SELLs | 1,583 | 1,535 | 3/4 |
| Further 200 fills, cancellations and replacement SELLs | 1,512 | 1,407 | 4/4 |

Every run ended with 400 fills, 200 confirmed cancellations, 200 active
aggregate SELLs and the same digest of balances, inventory, orders, fills,
fees and cycle statistics. There is no demonstrated improvement in idle
account synchronization. Unpinned development runs also showed timing
regressions under contention. These timings are unsuitable as live deadlines.
On the final profile, evaluating funded positions, status and portfolio
valuation still dominated ticks. Encoding durable changes remained expensive
during mass replacements.

Separately, 80 isolated matching batches with 3,600 distinct resting BUY
prices and all 200 books changing fell from 23.38 to 5.79 ms median.
There were 8,640 matching state comparisons and 3,200 randomized planning
comparisons with the original. For 200 warmed planning calls, a shortfall
at the last BUY fell from 333.14 to 7.35 ms. These isolated timings exclude
exchange waits and durability.

#### Recovery and outstanding launch work

The paced simulation used 20 units per second per venue and 300-command waves.
Opening took 41.01 seconds after the first review began. An HTX disconnect
halted placements. After recovery, seven late fills during cancellation left
one aggregate SELL on each of 200 pairs. Extending the history to 3,437 fills
and injecting a conflicting OKX fee preserved the six healthy proofs.
Corrected evidence allowed reconciliation. A separate process reopened a
verified copy with the same financial digest, paused and without any new
placement. Twelve journal backup receipts and two restored journal prefixes
were verified. The simulated venue image remains separate from a journal
backup. Recovery still requires independent venue evidence.

A 70,000-order mock reproduced both previous aggregate overflows. The final
20,231,060-byte venue image and 18,292,601-byte synchronization request
round-tripped. An exhaustive restart with deliberately unowned histories
held all venues. This tests safe refusal. The 3,437-fill drill above tests
successful recovery. Persisted individual account and journal limits remain
finite.

In a separate market feed test all 201 subscriptions delivered simulated
WebSocket books and 3,600 orders were confirmed. An older check incorrectly
expected at least 199 ordinary HTTP fallbacks. Forcing all symbols to wait
for HTTP timed out. Bitfinex lacks acceptable REST timestamp and sequence
evidence. A corrected fixture verified each symbol, including all 28 Bitfinex
books through WebSockets alone, all other 173 through forced HTTP recovery,
one malformed frame and a proxy failure followed by direct recovery.
Subscriptions and clients closed.

In two single-venue recovery drills with 522 and 900 open orders the halt
latched in 73 and 58 ms. First cancellation calls started in 212 and 199 ms.
The last cancellation calls started at 35.58 and 63.46 seconds under the
invented rate limits. A halt cannot guarantee immediate removal of resting
orders.

The disabled private REST path consumed 614 intercepted calls for 200 pairs
and all seven responses retained `complete=False`. Matching balances cannot
prove continuous execution coverage. Required engineering work includes
a verifiable private event sequence with gap recovery, account-bound
reconciliation and an authorized transport path. Account mode, fees,
permissions, funding, order identities and cancellation finality still need
venue evidence. The prior public runs remain stopped. The observed 48-hour
requirement and separate activation approval remain open.

#### Reference and evidence

The eight parallel minute-study plans shared the paper strategy plan options.
Their 12 distinct research configurations remain refused as supplied,
including study-only venue wallets. In a comparison only, removing research
wallets and wick-minimum assumptions and requiring fresh portfolio marks
matched R01 to the paper MR profile except for its ID. R03 was also accepted
under those changes. R02/R04 use unsupported half-venue selection and
R05–R12 use unsupported ranked spacing. No study settings were silently
mapped to a trading configuration.

Local verification passed 2,017 distinct tests with no skips, including
1,675 Python live, 328 exchange and boundary and 14 selected native tests.
Ruff, formatting and mypy passed for 126 files. The primary C++ executable
was the minute-async build. A further 69 overlapping tests passed against
the parallel study's pinned executable. The direct catalogue replay required
the reviewed identity registry from the workspace after a source-only copy
correctly refused to run without it.

The local evidence root is
`/opt/grid-runs/normal-runtime-20261229-958rnJ1K`. See `verification.json`,
`accepted/`, `alignment/`, `checked-integrated/`, `verified/` and
`replay/offline-toiu7u0h/`. Earlier benchmark states are in a verified
lossless archive. Preserve old journals with their matching builds.
The verified Python implementation digest is
`7b28e5cfbdc24ce7e6c6b06e3aa12ab659a5c69362ea650b2069db3a00c092eb`.

## XT eligibility, C++ research and mock trading readiness · 29 December 2026

**Live trading remains disabled.** The new paper option lets 155 of 170
previously held XT pairs reach grid testing. Of those, 54 passed the
catalogue checks immediately and 101 also needed opening-window evidence.
The drill supplied synthetic activity to those 101. No credentials, account
access, orders on an exchange, deployment or new exchange market requests
were used. The public evidence came from saved raw files. Documentation
and static client code were consulted separately.

### Why XT was held

XT returned empty `orderTypes` and `timeInForces` arrays in the native
response before CCXT normalization. For PEPE, single, multi-symbol and
bulk responses agreed. The December 1 and 29 captures contained 1,072
and 995 rows. In both, every symbol ID through 8583 had explicit permissions
and every ID from 8610 had both arrays empty. No ID fell between those
bounds. Of the current 170 affected USDT pairs, 169 had the same empty
arrays and filters on December 1. ZKAS was absent from that earlier capture.
This pattern suggests a change in how XT populates metadata. The internal
cause is unknown. The engine uses no numeric ID cutoff.

[XT's symbol documentation](https://doc.xt.com/docs/spot/Market/GetSymbolInformation)
leaves the meaning of two empty lists unspecified. The
[order contract](https://doc.xt.com/docs/spot/Order/SubmitOrder) requires
an explicit time in force. [XT's published spot client](https://github.com/XtApis/AItradekit/blob/3fa95e0a52b21fbc4696d564f27061987dfd1e65/mcp/xt_tradekit/xt_spot.py#L126-L140)
builds GTC LIMITs. That supports testing the assumption. Server-side
acceptance for any given account and pair is still unverified.

| Independent condition within the 170 | Pairs | Behavior |
| --- | ---: | --- |
| Stock product | 6 | Exclude AAPLX, COINX, GOOGLX, LMTON, NVDAX and TSLAX |
| No published positive minimum in the captured filters | 9 | Hold BDAG, FUSD, GOHOME, MMPT, MWC, OTM, QRL, USTBL and ZANO |
| Supported sizing and an opening restriction | 101 | Wait for a closed positive-volume minute in the current trading state, followed by the full required delay |
| Supported sizing without the opening restriction | 54 | Continue to product review, price checks, ranking and funding |

All bases in this table are quoted in USDT. The nine missing minimums
describe this capture only. Precision alone cannot establish the exchange's
minimum. Among the 155, 151 supplied a notional minimum alone, three
supplied both and QUBIC supplied only a quantity minimum. The planner
rounds up to the permitted step at each level. Missing maximums caused
zero holds. A published maximum still applies to each BUY and to the one
SELL that combines multiple fills.

### Using the paper option

Set `"paper_assume_limit_gtc": true` on the XT venue object only in a
supervised `grid-python-runtime-v1` paper configuration. The default is off.
The code rejects this option on other venues, on native configurations,
without supervision or with a nonboolean value. Real execution remains
disabled in either setting. Existing configurations and saved studies were
left unchanged.

The supervised P12 catalogue and automatic MR listings use the same
`grid.live.feed` validation. Only a matching pair of literal empty lists
can use the assumption. Identity, normal spot type, stock classifiers,
trading and API flags, current status, precision, offsets, positive
minimum, price protection and opening checks still apply. Missing lists,
one blank list or explicit incompatible permissions keep the pair on hold.
A market row with this assumption carries `paper_order_assumption` equal
to `xt_limit_gtc`. The monitor counts these rows under
`xt_limit_gtc_assumed`. The owner verifies the option, journals the
provenance and restores it. A change to explicit matching permissions
does not force retirement. Loss of usable XT rules blocks new exposure
and withdraws BUYs while retaining the previous terms for outstanding
orders. No automatic product approval is added.

The paper exercise replayed all 289 XT candidates through pinned CCXT
4.5.91 with network sockets blocked. With the option enabled, 166
passed directly and 108 required a minute, including seven with explicit
permissions. Forced WebSocket timeouts and synthetic closed minutes
exercised recovery for all 108. After that simulation 274 passed static
rules. No product approvals were supplied. Actual activity, availability
of current references, history, top-K, seats, independent venue funding,
fees and account rules still determine whether any order is possible.

### What the backtester allowed

Result `a9ec5f1be419a1daa8d8828edcba6255` is full-P12, top 40.
The saved 5,212-source roster contained 17 XT markets. Only MOG, PEPE
and SATS overlapped the 170 holds. The B1 model allowed buys under
assumed numeric rules. Original preparation lacked a unified quantity
minimum for 165 of the others, a cost minimum for QUBIC and a ZKAS row.
Those 167 never reached ranking. All 170 now have local minute files.

| XT pair | P12 simulated BUY / SELL fills | Parallel MR BUY / SELL fills |
| --- | ---: | ---: |
| MOG/USDT | 4 / 4 | 0 / 0 |
| PEPE/USDT | 47 / 40 | 4 / 4 |
| SATS/USDT | 0 / 0 | 41 / 24 |

The original P12 phase tape was retired. The surviving UID-linked
extraction matches the complete aggregate counts of 258,617 BUYs and
127,507 SELLs. The MR columns sum 16 overlapping cases in four completed
packets at 14:15 UTC. The binary phase records, checksums and totals
covered 1,759,448 simulated fills. Zero fills leave selection unknown
because these studies omitted the selection trace.

For a fresh study, `scripts/research_sweep_sources.py prepare --xt-paper-rules-v1`
uses the newest supplied XT snapshot and the paper sizing checks.
The original default normalization remains available. Per-row evidence
records the assumed permissions, absent minima and unverified historical
protections. New studies require new manifests and regenerated dependent
inputs. Both original selection manifests still verified unchanged. A
bounded preparation with one local candle per pair and the original
November 19 schema-2 catalogue admitted three by default and 154 under the
option. That older catalogue lacked ZKAS. No historical study was rerun
or altered.

At the local last close rounded up to each permitted tick, the Python
owner's P12 order economics and the C++ order-policy header agreed on
155 ranking costs and 2,790 BUY levels. In isolated cases with invented
wallets and price references, each full grid was funded including the
configured fee reserve. One quote quantum less withheld the whole grid.
Two synthetic zero-fee fills per case exercised an aggregate SELL,
confirmed cancellation and one replacement. All 3,100 unsigned CCXT
payloads were intercepted. These cases exercise sizing and order sequencing
individually. They do not describe a simultaneous 155-position portfolio.

Across all seven saved catalogues the strict path retained 3,859 of 4,248
candidates including 119 XT pairs after retrospective activity checks.
The 389 holds comprise the 170 above, 189 OKX stock products, eight
Bitfinex securities, 17 Gate and three OKX scheduled delistings and two
ambiguous Gate products. All 7,718 original minimum-size payloads matched.
Python and C++ agreed on 11,577 sizing and fit comparisons, 3,859 ranking
costs and 69,442 levels. A separate saved-book test exercised 18 funded
BUYs and a full underfunding refusal on each venue.

The parallel thread was checked through its shared study files and pinned
executable. All eight plans matched the MR strategy plan options. Its
12 distinct configurations still contain research-only settings such as
venue study wallets. They remain refused as supplied. The live-side
strategy runs in Python and uses C++ as a comparison reference.

### Normal runtime

Incremental reconciliation now checks omitted orders and their locks
during the ownership scan. Identical unfilled BUY terms share arithmetic
within the current account read. Partial fills, unknowns, duplicates,
cancellations, current financial balances and full recovery still require
proof. On a 200-symbol fixture, both implementations agreed on 112 valid
cases and rejected 854 damaged cases. In a 250-pair repeat the median
planning time went from 9.38 to 7.80 ms unchanged and from 10.94 to
9.40 ms with seven partial fills. An earlier smaller sample had a slower
partial-fill p95. The longer repeat measured 19.89 to 14.98 ms for p95.

During normal ticks the owner identifies valuation inputs while it finds
the working markets. It retains dormant PnL, both baselines, uncertain
orders and exits. The unattended loop omits unused presentation fields
for unselected flat markets in its internal response. Every market still
contributes alert inputs. Manual status and ordinary single steps retain
full rows. Tests compared the published monitor and alerts in both paths.
An instrumented run saw median status construction with inventory go
from 25.53 to 16.01 ms. No global garbage-collector settings were changed.

Four paired comparisons used 4,346 invented markets, 200 selected, seven
independent wallets, 3,600 BUYs and eight spawned workers per build. CPU
groups 0–7 and 16–23 alternated. Multiprocessing handles independent
calculations and detached account history. A single financial owner
retains reservations and durable writes. The throughput runs used
100,000 artificial request units per second per venue. The harness used
the same internal status mode as the unattended loop after startup.

| Operation | Before, ms | After, ms | Faster pairs |
| --- | ---: | ---: | ---: |
| Resting BUY tick | 67.06 | 47.56 | 4/4 |
| Owned inventory tick | 83.72 | 61.48 | 4/4 |
| One updated book through the step | 97.65 | 81.18 | 4/4 |
| 200 updated books through the step | 124.48 | 101.30 | 4/4 |
| Full supervisor synchronization with unchanged accounts | 76.76 | 77.28 | 1/4 |
| Initial review and 3,600 placements | 4,158.66 | 4,443.46 | 0/4 |
| First 200 fills and aggregate SELLs | 1,071.02 | 799.85 | 3/4 |
| Next 200 fills, cancellations and replacements | 1,263.21 | 1,196.95 | 3/4 |

Figures are medians of run medians for repeated operations and medians
of durations for whole phases. The same financial digest was required
for all eight runs. The initial review regressed by 6.9% and synchronization
was essentially flat. An instrumented opening pair saw a 235 ms
generation-2 collection on the new build and 287 ms on the old one.
The precise source of the initial regression remains unresolved. An
earlier trial with full status was 14.2% slower for replacements, with
variable storage waits. One final replacement wave alone spent 207 ms
in fsync. Other studies ran on the host. Tail latency and initial
placement remain open performance issues.

### Failure handling and launch decision

With a separate artificial limit of 20 request units per second per
venue and 300-command batches, the first review through all 3,600 BUYs
took 39.96 seconds. Price updates continued during placement. An HTX
outage halted placements. Seven late fills during cancellation left
one aggregate SELL on each of 200 selected markets after recovery.
The extended history reached 3,437 fills. A conflicting OKX fee retained
the six healthy proofs. Corrected evidence permitted reconciliation.
A separate process reopened a verified copy paused with the same
financial digest and zero new placements. Twelve raw-binary journal
backup receipts and two restored byte prefixes verified. The venue
image remains a separate source of evidence. A 70,000-order restart
with unowned history correctly refused all venues.

A separate 201-symbol feed drill covered all simulated WebSocket books,
28 WebSocket-only Bitfinex subscriptions, 173 HTTP fallbacks, one bad
frame and proxy failure followed by direct recovery. With 522 and 900
open orders the emergency latch took 41 and 57 ms and first cancellations
started at 211 and 198 ms. The last calls started at 35.61 and 63.46
seconds under the simulated budgets. A halt cannot remove every resting
order immediately.

The 614 intercepted private REST calls for 200 symbols produced seven
incomplete reconciliation snapshots. The private account and execution
functions in `grid.exchange.spot` still explicitly refuse access.
Before any live activation the system needs a proven private execution
sequence with gap recovery, complete account reconciliation, account-bound
transport and venue evidence for permissions, funding, fees, identities,
partial fills and cancellation finality. The observed 48-hour requirement
and separate authorization remain open. Prior public tests stayed stopped.

### Verification

The local suite passed 2,103 distinct tests without skips, including
1,681 live-side, 328 exchange and boundary, 14 selected native and 80
research-source tests. A further 69 overlapping checks passed against
the parallel study's pinned C++ executable. Ruff, formatting and mypy
passed for the checked files. The first instrumented paired opening
attempt reused an invented account name. The ownership lock refused
one process. Distinct invented names fixed the harness and both profiles
completed. The socket-denied fixture caught urllib3's loopback IPv6
capability check at import. No requests reached an exchange.

Evidence lives in `/opt/grid-runs/xt-resolution-20261229-99laGD63/`.
See `contract/`, `backtest/`, `reconciliation/`, `final/verification.bin`,
`final/xt.bin`, `final/xt-pairs.csv`, `final/integrated/` and `final/accepted/`.
A lossless, byte-compared archive retains the scratch benchmark states.
The verified owner digest is
`d9c42f766e1db17439a0ff70409193b6ff7e57efaa74649fcf19be9c103a786a`.
Preserve previous journals with their matching builds.

## XT private order preparation · 29 December 2026

**Live trading stays disabled.** The previous XT simulation accepted a
paper assumption and verified the SDK request shape. Its 27-character
client IDs exceeded the [XT order limit](https://doc.xt.com/docs/spot/Order/SubmitOrder).
Discard those payload checks as evidence of order acceptance. The sizing
and C++ comparisons remain independently reproducible.

### What a new account can establish

The saved 12:23:33 UTC catalogue covers 289 candidate USDT spot pairs.
[XT describes the two lists](https://doc.xt.com/docs/spot/Market/GetSymbolInformation)
without defining empty lists as permission. BTC/USDT and ETH/USDT explicitly
listed LIMIT and GTC. PEPE/USDT listed neither and published a minimum of
10 PEPE and 5 USDT. Passing a minimum check cannot resolve an order mode.

| Saved XT evidence | Count | Behavior on a fresh account |
| --- | ---: | --- |
| Explicit LIMIT and GTC | 119 | Public order mode known. Seven still need opening-window activity. All need account verification. |
| Both lists empty, other filters usable | 155 | Held without independent evidence. 101 also require opening-window activity. |
| Both lists empty, no positive published minimum | 9 | Held even with simulated order history. |
| Both lists empty, stock or ambiguous product | 6 | Excluded by the spot product policy. |

The [account approval process](https://support.xt.com/hc/en-us/articles/64877916561817-How-to-apply-for-API-trading-and-create-an-API-key)
is separate. Neither a market flag nor a previous fill demonstrates current
account and key permissions. No account was accessed. A new account can
start its eventual validation on pairs with explicit modes. The 155 are
unresolved on that account. Request authoritative clarification from XT
about the blank arrays before enabling those pairs without existing
evidence. No trial order or automatic probe is part of this check.

### Private transport changes

- New XT bindings use a 22-character external ID derived from the same
  104 digest bits in Base32. The full internal identity remains in the
  binary journal. Restart preserves the exact external mapping. Previous
  paper commands must never be resubmitted as private orders.
- The private transport exposes `review_xt_market(symbol)` for use before
  reservation. It accepts only a session-bound product from the separately
  gated account binder. It validates the native product identifiers, status,
  filters, order modes and required activity using the shared rule parser.
  Explicitly incompatible or incomplete permissions cannot be overridden.
- For two empty arrays, the implemented corroboration policy reads at most
  one page of 100 [filled spot orders](https://doc.xt.com/docs/spot/Order/QueryHistoricalOrders).
  It requires distinct, recent LIMIT/GTC BUY and SELL orders for the same
  symbol since the current state began. This is an internal conservative
  policy. Empty, one-sided, stale, ambiguous or missing evidence holds the
  pair. Previous fills alone grant no trading authority.
- A review expires with the catalogue or older supporting observation.
  The private path checks its session tag, account, product fingerprint,
  price and size before building the order and again after throttling.
  BUYs must use the minimum permitted lot. Aggregate SELLs can be larger.
  Failed submissions or confirmations invalidate the review. Restart
  requires a new review. Known orders remain accessible for separately
  authorized cancellation and reconciliation. Paper commands are refused.
- The private SDK must reproduce the expected request, including exact
  signed-body or query bytes. For [client-ID lookup](https://doc.xt.com/docs/spot/Order/QuerySingle),
  CCXT 4.5.91 adds `media=CCXT` to the signing input after encoding the
  GET URL. The pinned adapter supplies this same field before encoding.
  Offline tests captured the discrepancy and checked the corrected input
  with the signing primitive replaced. XT acceptance of that extra GET
  field still needs confirmation. Lookup is an explicit single observation.
  Failure or absence never authorizes retry, adoption or release of funds.
- A [cancellation receipt](https://doc.xt.com/docs/spot/Order/CancelOrder)
  identifies the cancellation. One separate read checks the original
  order, its exact terms and whether cancellation or a complete fill won
  the race. Canceled residuals use original quantity less confirmed fills.
  Replacement still requires final fill reconciliation by the sole writer.
  The adapter cross-checks spot wallets, orders and [executions](https://doc.xt.com/docs/spot/Trade/QueryTrade),
  rejects ambiguous fees, and drops the optional submitting IP.

### Remaining live gates

`_bind_account` and `_authorize_order` in `src/grid/exchange/spot.py`
still raise. There is no activation switch. The financial owner continues
to admit invented accounts only. Production work still includes connecting
the approved account binder and the single writer, verifying fee currencies
and reserves, enforcing current reference bands and full-grid funding at
dispatch, and routing uncertain outcomes through durable recovery. The
first authorized read-only pass needs to reconcile real balances, order
pages, executions, fee deductions, time ordering and pagination. Real
submission, cancellation and replacement require separate authorization.
The observed soak and deployment gates remain open.

### Offline validation

The fixed build passed **2,126 distinct tests** with no skips, including
1,784 live-side tests, 328 exchange and boundary tests and 14 selected
native tests. Ruff, formatting and mypy passed for 132 files. An initial
SDK matrix run failed during concurrent source edits and lint found a
nested condition. The complete rerun on stable sources passed. The
socket blocker caught urllib3 probing local IPv6 support at import.
No exchange calls, credentials, actual signatures or real orders were used.

- Replayed the saved XT market data with invented product access, opening
  activity and account history. With empty history all 170 blank-list
  products stayed blocked. With fabricated matching history 155 passed
  the additional check. The 15 independent exclusions remained in force.
- The 155 private rule sets matched the P12 sizing inputs compared against
  the C++ reference. Intercepted 6,820 private request constructions,
  including 310 history reads across both scenarios, 2,790 BUYs, 310
  aggregate SELLs, 155 cancellations and 3,255 order lookups. The
  3,100 placement frames exactly matched the sizing rehearsal with
  3,100 distinct 22-character client IDs. This exercise used an intercepted
  signer, simulated exchange replies and a test-only authorization stub.
- Separately exercised seven invented venues, 4,346 markets and the
  top-200 P12 stress variant. 3,600 initial BUYs, 400 fills and 200
  cancellations left 200 aggregate SELLs. The economic digest matched
  the existing baseline. Four raw-binary backups verified. One restored
  owner reopened halted with matching funding, cycles, working orders and
  inventory. These runs do not establish real latency or account readiness.

Evidence is under `/opt/grid-runs/xt-private-20261229-0kdcbz1K/`.
The per-pair report is `XT-spot-review-20261229.csv`. See `verification.bin`,
`xt.bin`, `drill.bin`, `accepted/` and `review/xt200/report.json`.
The simulated states and backups are retained in a byte-compared
`simulated-states.tar.zst` archive. Extract that archive in the evidence
directory for a repeat of the state checks in `verify.py`. The owner digest
is `beaea86f0762714d3723a9ee8f5cfbc7747bb7c5ab1ee376e243affcda0ce96a`.
Use matching builds for earlier journals.

## XT readiness and the supervised Python owner · 30 December 2026 JST

**Keep real execution disabled on all seven venues.** The application still
requires `live_enabled=false`. Its batch gateway accepts only the invented
account classes. The private transport rejects account binding and order
authorization independently. No connection to an exchange, credentials,
production signatures, orders or deployment were used for these checks.

### XT account recovery

The original reader sent a continuation for an active order list, risking
a repeat of the same rows. XT, BingX and Bitfinex now use one bounded,
unsliced list per symbol for this operation. The private path retains
the 4 MiB response limit and accepts at most 20,000 orders. It checks
raw and parsed row counts. Trades and closed orders retain their own
bounded pagination, including repeated-page rejection. A successful list
read cannot establish that the venue returned every order.

The test substituted an invented account binder, signer and HTTP responses
below the private transport. It used the stock CCXT 4.5.91 limiter, two
balance reads and three reads per symbol with empty closed and trade pages.
Each row represents a separate XT-only workload. No network delay was added.

| XT symbols | Open orders | Intercepted GETs | Elapsed |
| ---: | ---: | ---: | ---: |
| 29 | 522 | 89 | 8.931 s |
| 200 | 3,600 | 602 | 61.264 s |

Both private results retained `complete=false`. A changed balance failed
on the last GET. A truncated document and conflicting executed quantity
each failed on the second GET. The larger read already exceeds the sample
30-second account freshness window if the proof starts with the first read.
The 29-symbol test does not establish full account coverage. A live adapter
must connect exhaustive recovery to a gap-detecting, current account feed,
reconcile intervening fills and cancellations and prove all balances and
order ownership before resuming. Use incremental updates during steady
operation. Do not extend the clock, omit symbols or infer a terminal order
from an absent row. Separately verify account limits, fees, unknown client
ID recovery, finality, observed soak and live authorization.

The saved 289-pair XT catalogue still has 119 explicit LIMIT/GTC entries,
including seven pending opening evidence. Another 155 needed invented
two-sided order history for this rehearsal. These remain held on an empty
account. Nine lacked a usable positive minimum and six failed product
classification. The private review now rejects repeated client identities
and inconsistent update times. Empty permissions grant no execution access.
The 155 P12 grids matched the C++ sizing comparison. Offline interception
covered 6,820 request constructions including 2,790 BUYs, 310 SELLs and
155 cancellations, with exact agreement on 3,100 distinct 22-character
placement IDs. Additional private checks covered terminal status,
costs, time in force and contradictory order terms on the other venues.

### Runtime measurements

Eight spawned workers can price independent opening ladders and fees in
the existing warm pool starting at 32 eligible jobs. The owner compares
the inputs again, checks current rules, reserves a complete grid per venue
in policy order and writes the journal. A changed input falls back to
local calculation. The fixed-tick arithmetic uses exact integer multiples.
Only bounded immutable ratios and wire literals enter conversion caches.
Eleven warm trials of the final 200-grid pricing function measured 74.88 ms
serial and 52.42 ms with eight workers. At 20 grids the worker path was
slower. Offloading journal encoding also lost time in common batches.

The owner reuses a validated working-order scan within a tick and drops
it on portfolio exits. An immediately following tick can supply the full
status after a successful sync. Holds, emergency actions, deferred control
and standalone reads retain full status. Over five profiled ticks with
inventory, terminal checks fell from 60,000 to 22,000. Both versions did
1,000 funding checks and five commits.

Six runs per build used the P12 top-200 stress variant with seven invented
venues, 4,346 markets, 3,600 BUYs, 400 fills, 200 cancellations and one
aggregate SELL per selected market. All 12 economic digests matched. Four
pairs ran concurrently on rotating CPU sets and two further runs per build
used a common CPU set sequentially. The server also ran other workloads.
These are medians of the run measurements at 100,000 simulated request
units per second per venue. They do not estimate exchange latency.

| Operation | Before | After |
| --- | ---: | ---: |
| Initial review and 3,600 placements | 4,905 ms | 4,121 ms |
| Tick with unfilled BUYs | 54.8 ms | 59.9 ms |
| Tick with inventory | 76.5 ms | 69.1 ms |
| One book and supervised step | 94.7 ms | 88.1 ms |
| 200 books and supervised step | 117.2 ms | 110.3 ms |
| First 200 fills and aggregate SELLs | 932 ms | 748 ms |
| Second fills and cancel/replace | 1,302 ms | 1,345 ms |
| Standalone account synchronization | 91.1 ms | 86.9 ms |

An additional comparison alternated three steps at a time on the same
eight CPUs for 60 samples per phase and build. The median unfilled tick
rose from 74.7 to 78.9 ms. With inventory it fell from 73.9 to 68.4 ms.
Neither unfilled ticks nor full replacement waves demonstrated a latency
gain. The results vary materially with host load. The profiles still show
work in per-order reservation, full-universe monitoring, valuation and
binary encoding. Initial harness trials reused invented account names and
were refused by the ownership lock. One paused mock clock expired against
the monotonic freshness check. The successful trials used distinct
invented accounts and a running clock. No lock or timeout was bypassed.

### Durable recovery and conformance

Version 4 of the supervised allocation journal can omit unchanged market,
book, bindings or state on multi-allocation updates with committed prior
images. Replay requires those images. Optional fields are never inherited.
The sole writer still advances its comparison state after a durable append.
First and second fill waves wrote 35.6% and 35.9% fewer journal bytes with
the same 20 and 26 fsync calls. Mixed V1–V4 records replayed under one
implementation identity. Keep old journals with their matching builds.
Cross-build migration has not been authorized or tested.

- At 20 mock request units per second per venue, a 200-symbol seven-venue
  run posted 3,600 BUYs, handled a venue disconnect and reconciled seven
  late SELL fills. It finished with 407 fills and 200 aggregate SELLs.
  Reconnection required explicit resume. Extending history to 3,437 fills
  exposed a conflicting fee. Six healthy venues still reconciled. A
  corrected replay, repeated synchronization and halted restore matched
  the economic digest without additional orders.
- Separate recovery drills withdrew 522 and 900 mock orders after an
  emergency halt. The first cancellation started after 329 and 197 ms.
  Clearing the account took 37.3 and 65.7 seconds including reconciliation.
  Full withdrawal cannot be assumed instantaneous. The simulated WebSocket
  workload covered 201 markets, including malformed data, proxy failure
  and direct fallback. Sixteen backup receipts across five drills were
  independently reverified. Restored journals were checked against the
  original committed bytes.
- The current P12, top-200 stress variant and MR example passed configuration
  validation. MR profiles can explicitly request `usdt_listings_v1=true`
  with an optional 30-day window. The default remains unchanged. The
  pinned C++ comparison and associated tests passed 187 cases, overlapping
  the full suite. The parallel study's eight plans contain 48 rows for
  12 distinct configurations. None loads unchanged. Research funding,
  stale-mark TP and candle execution assumptions remain excluded. Some
  variants also require same-asset exposure across venues or ranked
  spacing. No research wallet was used for an account. At 15:16 UTC on
  29 December the separate study was running at 40/48 verified rows.
- Local validation passed 2,183 distinct tests with no skips, including
  1,841 live-side, 328 exchange and boundary, and 14 selected native
  tests. Ruff, format and mypy passed for 135 files. Socket interception
  also blocked an import-time local IPv6 capability probe.

Evidence lives in `/opt/grid-runs/runtime-audit-20261229-DOmkSs8x/`.
See `verification.bin`, `verify.py`, `xt/roster/`, `xt/usual/`, `accepted/`,
`timings.csv`, `profile.csv`, `alternating.json` and `alignment/`. The
byte-compared `simulated-states.tar.zst` holds the main simulated state
directories for verification. The separate tick trials are preserved
in `extra-states.tar.zst`. The verified financial owner digest is
`efd8ee13b50e42b0917d100fed2276bb8187cff123cefb53dc9b789857bfaad1`.

## Private WebSocket account reconciliation · 30 December 2026 JST

The guarded adapter now starts CCXT Pro spot order, own-trade and balance
watches on XT, OKX, HTX, Gate, KuCoin, Bitfinex and BingX. The 21 subscription
attempts were intercepted before authentication or network I/O. All seven
invented accounts also ran together under one Python supervisor. An XT gap
held placements while the other six reconciled. No authenticated sessions,
real balances, live or sandbox orders, deployment or soak were involved.

### Read and recovery path

- `grid.exchange.account_sync.AccountSync` wraps a dedicated, already bound
  `CCXTSpotTransport` and a roster of unified symbols and native IDs. Call
  `start()`, then `advance(max_pages)` until a complete slice sequence
  yields an observation. Only the consumer can acknowledge its acceptance.
  The supervisor's `watch_account` takes ownership of invented transports
  only, persists read-only fixture binding and routes settlement through the
  existing single writer. Restart discards all cursors and requires a new
  full read. Private REST observations carry `complete=False` and cannot
  clear financial recovery. Both account binding and sending remain disabled.
- The private SDK session shares the REST rate limiter. Pinned TLS routes
  refuse redirects, proxies, debug output and arbitrary SDK HTTP calls.
  The only direct HTTP operation on this session is guarded token bootstrap
  for XT, KuCoin or BingX. It closes the connection. Public market data
  remains separate. Shutdown owns pending token and socket tasks. A silent
  socket has a 90-second inbound-frame watchdog. BingX ends the generation
  at 30 minutes. XT checks subscription replies and actual pongs, and limits
  token acquisition to one attempt per ten seconds on the same transport.
  See [XT token rules](https://doc.xt.com/docs/spot/WebSocket%20Private/GetWsToken),
  [orders](https://doc.xt.com/docs/spot/WebSocket%20Private/OrderChange),
  [fills](https://doc.xt.com/docs/spot/WebSocket%20Private/OrderFilled)
  and [balances](https://doc.xt.com/docs/spot/WebSocket%20Private/BalanceChange).
- WebSocket messages wake reconciliation and identify affected symbols.
  A local revision detects changes during a read. It cannot prove exchange
  continuity. No quantity, fee, cancellation finality or balance is posted
  from a push. New placements are deferred while private evidence changes.
  Scoped reads recheck the affected symbols' full history, including previously
  posted trades, and validate account-wide balances, ownership and locks.
  Unchanged peers refresh balances only. Neither shortcut extends the last
  full audit. The next full read is due at half the configured age, with
  wall and monotonic deadlines.
- A balance notification, lost baseline, overflow, disconnect or stale
  read requires exhaustive recovery. A gap first causes a hold. Subsequent
  reads can use bounded REST with a visible degraded flag. Calling
  `reconnect()` closes the old subscription, advances the session epoch and
  requires a new full read. The adapter leaves reconnect timing to the
  supervisor or caller. No automatic resume is implied. If notifications
  continuously change during recovery, the account can remain held.
  `monitor.bin` reports per-venue progress and alerts. The binary journal
  records accepted epoch, revision, scope, degradation, observation time
  and snapshot identity. Raw private messages and tokens stay out of it.

### XT measurements and verification

XT permits omitting the symbol on
[open orders](https://doc.xt.com/docs/spot/Order/QueryOpenOrders),
[order history](https://doc.xt.com/docs/spot/Order/QueryHistoricalOrders)
and [trades](https://doc.xt.com/docs/spot/Trade/QueryTrade). The guarded
adapter invokes the corresponding native CCXT methods with SPOT scope,
preserves the native page order and requests canceled orders explicitly.
This avoids the pinned unified closed-order filter for filled orders.
The reader rejects unknown instruments, duplicate or inconsistent rows,
stalled cursors, contradictory page boundaries and oversized responses.
One isolated hint on a fresh multi-symbol XT account uses the same methods
with a symbol filter. Several symbols use a single account-wide pass.

| Offline experiment | Calls | Elapsed |
| --- | ---: | ---: |
| Previous private REST baseline, 200 symbols and 3,600 open orders | 602 | 61.264 s |
| Account-wide private REST, same size and empty history | 5 | 778 ms median |
| Single-symbol private REST, 17 open, one terminal order and one execution | 7 | 606 ms median |
| Invented supervisor full baseline, 3,600 orders | 4 | 969 ms |
| Invented supervisor one fill, previously account-wide | 6 | 926 ms |
| Invented supervisor one fill, scoped | 6 | 37 ms |
| Same hint replayed, no additional settlement | 6 | 33 ms |
| A further 199 fills across the account | 8 | 1,143 ms |
| Full read after explicit reconnect | 8 | 991 ms |

The two new private REST medians use three trials each with the CCXT
4.5.91 limiter, intercepted signer and HTTP, and balance reads at both
ends. The private path retains incomplete status even if balances agree.
The separate supervisor trial uses a fixed clock, a synthetic XT account
with 1,000,000 USDT and the top-200 P12 stress profile, recorded mock
responses and no SDK limiter wait. These measurements exclude network
latency. They cover different work and cannot predict live fill latency.

The first XT message reported 9 units while REST supported only 1. After
replay, the 199 further fills, a disconnect, recovery, backup and restart,
the owner held 200 units across 200 symbols and 3,400 working BUYs.
Five backup receipts matched the source journal prefixes byte for byte.
The original and restored journals contained identical sets of 200 distinct
fill receipts, including the isolated first fill and the batch of 199.
No extra order was submitted after switching to financial observation.

### Remaining acceptance work

A real-money cutover remains blocked. The SDK watchers start asynchronously.
Subscription attempts, socket liveness and the local callback count cannot
establish a lossless account feed. Authenticated acceptance must establish
actual subscription replies, account and product scope, history retention
and cursor behavior, balances, fees, recovery of orders with unknown IDs,
and final fills around cancellation. The other six venues still use
per-symbol recovery reads. Verify they can complete inside the freshness
window at the intended scale. Reconnect and token rotation need supervision
with a tested retry policy. The existing XT LIMIT/GTC and minimum-size
eligibility checks remain in force. No paper exception was promoted.

The first network-boundary test found a new HTTP import and a local SDK
callback named `connect`. The guard now explicitly checks both private
session constructors and the one allowed token POST. The callback has
the SDK's actual operation name. Reusing a temporary test path with old
hard links triggered three account lock refusals. The links were verified
against the respective test accounts, then only the stale test aliases were
removed. Financial lock checks remained unchanged.

### Local evidence

The final build passed 2,282 distinct tests with no skips. They comprise
1,939 live-side cases across all 97 test modules, 329 boundary and exchange
checks and 14 selected native tests. This includes the complete rerun of
the 650-case group after removing the three test aliases. Ruff, formatting
and mypy passed for 145 files. All checks used local resources.

The retained evidence directory is
`/opt/grid-runs/private-stream-20261230-zXuIKTJ8/`. See `limiter.py`,
`xt_scoped_200.py`, `final_owner.log`, `accepted/`, `verify.py` and
`verification.bin`. Original failed check reports remain in
`initial-suite/` and `reused-base/`. The owner implementation digest is
`4fd41cd82e625e21cddadbd2837918c13945a3fcf5b1764b82e71e394c6f646f`.
Keep older journals with their matching build.

## Seven private WebSocket accounts and recovery · 30 December 2026 JST

All seven spot adapters now track order, execution and balance subscriptions,
watch for missed updates and drive bounded account reconciliation. The tests
used invented accounts and intercepted CCXT Pro 4.5.91. No private exchange
was contacted. Account binding and execution remain independently disabled.
The paper supervisor accepts only invented transports. A real SDK observation
still returns `complete=False` and cannot clear the live recovery gate.

### When the engine trusts a read

- Starting a watcher and receiving a heartbeat do not confirm a subscription.
  Each session records all three channels using checked subscription replies
  or supported channel data. Bitfinex uses its authenticated channel and XT
  requires explicit acknowledgements. The monitor retires an unconfirmed
  generation after 15 seconds, checks for 90 seconds of inbound silence and
  rotates BingX after 30 minutes. These are connection health limits. A
  notification wakes the supervisor immediately.
- WebSocket data identifies which symbols need inspection. It cannot post
  quantities, fees, balances or cancellation finality. A fresh acknowledged
  baseline permits one-symbol reads. A balance notification, several
  affected symbols, an uncertain delivery, late subscription confirmation or
  a reconnect requires a new account audit. A read in progress is discarded
  if the revision changes. Scoped checks cannot renew the full audit's age.
- A gap first puts the account on hold. The next supervised reads may use
  degraded REST while the session backs off. Each account has five automatic
  retries with delays of 1, 2, 4, 8 and 16 seconds plus up to 25% jitter,
  subject to token and rate-limit cooldowns. After exhaustion it needs an
  explicit reconnect. A full acknowledged read after 60 seconds of stable
  service resets the retry count. Recovery never resends a financial request.
- Private sessions remain direct-only. Token HTTP calls close their connections
  and reject redirects and proxy routing. The owner records read scope, epoch,
  revision and fees from the reconciled execution evidence in raw binary.
  A local callback revision cannot prove exchange-side completeness.

### Exchange behavior and measured recovery

The pinned SDK's private methods build the requests. Native response checks
run before the SDK can sort or trim account pages. CCXT parses the financial
rows. Tests intercepted signing, HTTP and socket access. Separate processes
replayed each venue with its SDK rate limiter enabled and with balances read
at both ends. Single-symbol reads covered 17 working BUYs and one execution.
Full reads covered the indicated roster after one execution per symbol.

| Venue | Symbols | Single calls | Single ms | Full calls | Full ms |
|---|---:|---:|---:|---:|---:|
| OKX | 29 | 8 | 850 | 12 | 1,041 |
| HTX | 29 | 8 | 386 | 124 | 8,467 |
| Gate | 29 | 8 | 356 | 8 | 410 |
| XT | 29 | 7 | 606 | 7 | 662 |
| BingX | 28 | 6 | 705 | 6 | 752 |
| KuCoin | 28 | 8 | 253 | 12 | 359 |
| Bitfinex | 28 | 7 | 4,056 | 7 | 4,097 |

Each timing is one local observation, excluding network latency and venue
processing. All seven fit the configured 30-second account window in this
trial. The 176 requests for a full refresh show that HTX dominates request
volume. A busy account can change before a full read finishes.

- OKX shares one [SPOT orders subscription](https://www.okx.com/docs-v5/en/#order-book-trading-trade-ws-order-channel)
  across both consumers. History includes canceled orders. The account
  subscription requests event-driven updates.
- HTX maps symbol pushes to wildcard listeners, handles the
  [account object](https://huobiapi.github.io/docs/spot/v1/en/#subscribe-account-change)
  discarded by the pinned balance parser, and checks account identity.
  [Historical orders](https://huobiapi.github.io/docs/spot/v1/en/#search-past-orders)
  and [matches](https://huobiapi.github.io/docs/spot/v1/en/#search-match-results)
  use per-symbol reads. Two initial HTX tests exposed duplicate resolution
  of the same listener in one frame. Suppression now ends at the frame boundary.
- Gate verifies complete [spot channel names](https://www.gate.com/docs/developers/apiv4/ws/en/)
  and checks [open order totals](https://github.com/gateio/gateapi-python/blob/master/docs/SpotApi.md#list_all_open_orders)
  independently per pair across pages.
- XT checks the three private request IDs, preserves native continuation,
  and retains the existing LIMIT/GTC, size and ownership guards.
- BingX checks shared execution and balance acknowledgements and rejects
  derivatives data. The current reader stops at 100 fills in one
  [trade window](https://bingx-api.github.io/docs-v3/#/en/Spot/Trades%20Endpoints/Query%20transaction%20details)
  or 2,000 open orders. Larger histories need verified continuation.
- KuCoin shares the private order topic and keeps the balance subscription
  ID stable. The classic TRADE reader checks page counts and totals. KuCoin
  lists the [orders](https://www.kucoin.com/docs-new/abandoned-endpoints/spot-trading/orders/get-orders-list-old)
  and [fills](https://www.kucoin.com/docs-new/abandoned-endpoints/spot-trading/orders/get-trade-history-old)
  endpoints as old. Current account support or a tested replacement is required.
- Bitfinex handles both [execution and fee updates](https://docs.bitfinex.com/reference/ws-auth-trades).
  It requires exchange wallets and EXCHANGE LIMIT orders. A full page with
  an ambiguous timestamp boundary stops recovery.

### Financial replay and verification

The separate supervisor test used the P12 top-200 stress variant, 200 symbols
**total** and 1,000,000 invented USDT independently allocated to each venue.
The supervisor received synthetic hints and parsed native response fixtures
without SDK rate-limit waits. Native WebSocket callbacks were tested separately,
including a balance change between two intercepted REST pages on each venue.
All seven rejected the stale prefix and restarted the read.

| Supervisor operation | Local ms | Working BUYs | Distinct filled symbols |
|---|---:|---:|---:|
| Baseline | 900 | 3,600 | 0 |
| One fill on each account | 74 | 3,593 | 7 |
| Replay identical hints | 68 | 3,593 | 7 |
| Remaining 193 fills | 1,113 | 3,400 | 200 |
| Hold all seven disconnected accounts | 14 | 3,400 | 200 |
| Reconnect and audit after simulated timer expiry | 964 | 3,400 | 200 |
| Restore and audit | 958 | 3,400 | 200 |

The first seven hints each claimed 999 units. Only one unit per execution
was supported by the independent reads. Both journals contain the same
200 distinct fill receipts. The verifier compared five backup journals
byte for byte with their source prefixes and checked the backup receipts.
All seven accounts restarted with a full read. The restored owner stayed halted.

Local verification passed 2,376 distinct tests with zero skips, comprising
2,033 cases in all 102 live test modules, 329 exchange and boundary cases
and 14 selected native tests. Ruff, formatting and mypy passed for 153 files.
The evidence directory is `/opt/grid-runs/seven-account-20261230-3g9ZRdlG/`.
It contains `smoke.py`, `timed.log`, `owner-asfvff3t/`, `accepted/`,
`verify.py`, `verify.log` and `verification.bin`. The original HTX failures
remain in `first.log`. The owner implementation digest is
`590e9eb6101a6793b50e31bf3c26803751a3456365b783153a92eab7e903a40e`.
Keep older journals paired with their matching builds.

Live acceptance still requires separately authorized authenticated evidence
for each account, including actual permissions, subscription replies, product
scope, missing and late events, fee settlement, history retention, unknown
orders and cancellation races. Test the recovery window under real traffic and
complete the outstanding observed soak before considering activation.

## Private account recovery and timed replay · 30 December 2026 JST

**Decision. Keep real trading disabled on all seven venues.** This follow-up
covers OKX, HTX, Gate, XT, BingX, KuCoin and Bitfinex. All accounts were
invented. CCXT Pro 4.5.91 calls were intercepted before signing and sending.
No exchange connection, credential access, real or sandbox orders, deployment
or observed soak occurred. The results below supersede the earlier page limits
and single-symbol optimization described above.

### Subscription and reconciliation

The private order, execution and wallet channels wake the supervisor. The
financial owner accepts amounts and fees only from reconciled observations.
At the same sequence as the read request, the owner now supplies a detached
mapping of bound exchange order IDs to symbols by venue. The account reader
checks open orders, then historical orders, then looks up any missing bound
IDs individually before accepting executions. An absent order or an order
that is still open on lookup cannot release reserves. An unknown submission
without a bound ID still needs affirmative ownership evidence. Each lookup
uses the same page, clock, revision, account and request guards as the scan.

- An uninterrupted recent baseline permits narrower reads for consecutive
  order and execution hints. KuCoin groups changes affecting a strict subset
  of the roster. HTX groups multiple symbols when three times that count is
  smaller than the roster. Single-symbol updates retain the earlier behavior.
  The other venues use account-wide reads for multiple symbols. All scoped
  reads retain the full wallet and lock checks and the original audit expiry.
  A balance notification, missed callback, expired baseline or reconnect
  requires an exhaustive read. An intervening callback invalidates staged
  pages. Replayed events cannot post the same receipt twice.
- HTX uses [48-hour history](https://huobiapi.github.io/docs/spot/v1/en/#search-historical-orders-within-48-hours)
  with the native next-time cursor. The symbol path retains explicit states.
  [Match results](https://huobiapi.github.io/docs/spot/v1/en/#search-match-results)
  are symbol-scoped. Ambiguous states, conflicting quantity aliases and
  nonadvancing cursors invalidate the read.
- The supervised KuCoin classic TRADE path uses the HF routes for
  [open orders](https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-open-orders-by-page),
  [closed orders](https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-closed-orders)
  and [fills](https://www.kucoin.com/docs-new/api-3470180). The paged active
  route goes through the pinned SDK request hook with its fixed weight.
  Open totals must agree across pages. History uses lastId and an empty probe.
  Creation, lookup and cancellation use the HF selector per request. The
  legacy diagnostic remains separate. The [account type](https://www.kucoin.com/docs-new/rest/account-info/account-funding/get-account-type-spot)
  still needs verification for the intended wallet.
- Bitfinex order history uses creation time from native field 4. A missing
  bound order requires exactly one matching [terminal history row](https://docs.bitfinex.com/reference/rest-auth-orders-history-by-symbol).
  Inspect the native product, flags and signed remainder before the SDK
  discards the sign. Ambiguous full-page timestamp boundaries stop recovery.
- BingX uses bounded dates and splits saturated [execution windows](https://bingx-api.github.io/docs-v3/#/en/Spot/Trades%20Endpoints/Query%20transaction%20details)
  with inclusive overlap and parent-row verification. A saturated single
  timestamp or 2,000 active orders triggers symbol reads. Unresolved
  saturation within one symbol keeps the account on hold.
- Executions are scoped by symbol and ID. Bitfinex keeps global overlap
  anchors. The OKX [bill ID cursor](https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-transaction-details-last-3-months)
  is checked separately. Identical trade IDs on different markets reconciled
  once each. Gate kept per-pair page totals. XT lost a cancellation from
  both lists in a restart drill. An open lookup left all 18 BUYs held.
  A matching terminal lookup left 17 working orders without another placement.

### Bounded offline timing

One intercepted replay used the SDK limiter, direct-only preflight and both
wallet reads on 200 markets total, with 3,400 open orders and 200 executions.
Seven processes ran independently. Times include SDK pacing and parsing.
There was no network or venue processing. Every observation retained
`complete=False`. A narrow check can finish faster but cannot replace a
required full audit.

| Venue | Markets | One symbol, calls / ms | Two symbols, calls / ms | Full audit, calls / ms |
|---|---:|---:|---:|---:|
| OKX | 29 | 8 / 850 | full | 12 / 1,041 |
| HTX | 29 | 8 / 387 | 14 / 751 | 63 / 6,076 |
| Gate | 29 | 8 / 357 | full | 8 / 411 |
| XT | 29 | 7 / 608 | full | 7 / 663 |
| BingX | 28 | 6 / 707 | full | 6 / 753 |
| KuCoin | 28 | 7 / 118 | 12 / 197 | 142 / 2,233 |
| Bitfinex | 28 | 7 / 4,057 | full | 7 / 4,100 |

The HTX full read fell from 124 calls to 63. KuCoin grew from 12 calls on
the obsolete account-wide routes to 142 per-symbol calls. Across all venues
the full audit grew from 176 to 245 calls. Private account scope here was
the 200 traded symbols. A 4,346-market ranking universe does not prove
that account recovery can enumerate 4,346 markets within its deadline.

A separate supervisor replay used synthetic notifications and independent
native response fixtures without SDK delays. It opened 3,600 BUYs. Seven
notifications claimed 999 units each. Only seven one-unit fills settled.
Redelivery left the totals unchanged. The other 193 then settled, a gap
held all seven accounts and a new generation audited them again. The restored
owner remained halted. Two journals agreed on 200 distinct fill receipts.
All five backup receipts verified and the backup journals matched their
source prefixes byte for byte. Separate native callback tests on all seven
invalidated an in-flight REST prefix and restarted at the first page.

### Owner profiling

The gateway now checks the delivery seal on the bytes being detached for
the owner. The writer independently hashes the accepted bytes when decoding.
A corrupt member is omitted and its venue stays held. The seal check and
detachment of a 3,377,362-byte seven-venue snapshot took a median 80.6 ms
versus 155.5 ms in 16 alternating trials with identical output bytes.
The parser reuses a verified SDK market only within a synchronous slice of
at most 64 rows. The reservation check avoids repeated numeric conversions
on other currencies in a complete pass. An OPEN report tests finality once.

Four paired normal-runtime runs alternated CPU sets 0–9 and 16–25.
Each owner used eight spawned calculation workers and one financial writer.
The supervised P12 top-200 variant ranked 4,346 synthetic markets. The
synthetic exchange rate was 100,000 requests/s per venue for these CPU and
storage measurements. The table gives medians of the four run results.
The first pair included a slow new-build run. All samples remain included.

| Operation | Prior ms | Current ms |
|---|---:|---:|
| Steady tick, 3,600 BUYs | 40.30 | 38.89 |
| Steady tick with 200 positions | 50.32 | 48.82 |
| Refresh one book and step | 62.78 | 64.29 |
| Refresh 200 books and step | 88.74 | 89.53 |
| First 200 fills and SELLs | 638.64 | 629.17 |
| Next 200 fills, cancel and replace | 1,128.26 | 1,113.07 |
| Unchanged incremental reconciliation | 61.14 | 61.56 |

The end-to-end measurements show small mixed differences. The initial
1,196 to 910 ms replacement result did not repeat at that magnitude.
All eight runs produced the same economic digest and the same journal
byte counts and fsync counts by phase. Every run restored with 400 fills,
200 cancellations and one aggregate SELL per funded symbol.

### Research compatibility

The shared research checkout and the completed
`equity-mr-rank-20261229-minute` study were read without changing their
plans, sources, product policy or results. Eight checksummed execution
streams contained 34,144,121 simulated fills in 48 overlapping scenarios.
Their per-configuration totals matched the archived results. The P12
comparison uses its UID-linked secondary pair report checked against the
original aggregate BUY and SELL counts. The original P12 fill tape was
unavailable. The 5,212 source IDs matched across studies. All 9,635 rule
events matched on effective terms, including BUY blocks. Provenance hashes
differed on 8,364 events.

Of 4,248 captured markets, 410 were initially flagged and 389 still failed
current admission. Of those 389, 192 occurred in both historical source sets.
P12 bought 34 and the 48-scenario study bought 121. The latter included 97
current OKX stocks, 20 markets with later delisting notices, one Bitfinex
security and three XT pairs. MOG, PEPE and SATS had 210, 613 and 993
simulated BUYs respectively across those scenarios. P12 had 4, 47 and 0.
Current restrictions cannot establish historical product status or prove
that an earlier BUY was invalid. Absence of fills alone cannot distinguish
ranking from funding or eligibility. The study omitted a selection trace.

The Python owner now supports the ranked spacing used in R05–R12 for a
narrow validated paper profile. It compares base-grid costs, applies venue
seats, then freezes the rank, selected count and step before funding the
actual ladder. The existing cycle retains its step through re-ranking.
Eight checks compared ladder terms and cost against the C++ reference.
Step-based local TP remains explicit. A future fixed 8% TP or within-venue
half-selection study must be validated separately.

P12 and the top-200 stress variant passed configuration validation. All 48
saved research scenarios still fail unchanged. A diagnostic comparison
removed research funding and candle-only assumptions and required fresh
marks. Under those changes 40 passed configuration validation, and eight
venue-half cases remained unsupported. No research budget or assumed market
permission entered a trading account.

### Local verification and limits

2,499 distinct tests passed with zero skips. They comprised 2,156 cases
across 108 live test modules, 329 exchange and boundary cases and 14 selected
native tests. Ruff, formatting and mypy passed for 162 files. The first
regression run caught a reservation test wrapper that omitted the new
keyword and a boundary test pinned to the old cancellation signature. The
wrapper forwards the keyword. The boundary now requires exactly two matching
fixed SDK cancellation call sites and the KuCoin-only HF option. Affected
suites passed again. Temporary test workspaces were removed after verification.

Evidence lives in `/opt/grid-runs/owner-mock-review-20261230-jUJ36ZTs/`.
See `accepted/`, `timed-all.log`, `bursts.log`, `snapshot_cost.log`,
`durations.csv`, `symbols/`, `alignment/`, `verify.py` and `verification.bin`.
The owner implementation digest is
`738e287a67af925bc3f8e2b5e9513193df69069d755b7fb9b0733179ed575f7a`.
Retain earlier journals with their matching builds.

A real-money launch still requires evidence for each dedicated account,
a verified live account binding and completeness policy, independent
placement authorization, history and fee coverage across outages, real
rate limits and a completed observed soak. History outside the venue's
retention, unresolved submissions and unavailable product permissions
continue to block placement. The supervisor only admits invented accounts.
No mock observation can enable a real sender.

## Private account updates during recovery · 30 December 2026 JST

**Real trading remains disabled on all seven exchanges.** Local tests covered
OKX, HTX, Gate, XT, BingX, KuCoin and Bitfinex with invented accounts and
intercepted CCXT Pro 4.5.91. The owner only accepts complete invented
observations. The direct private transport still returns `complete=False`.
The private account binder and order authorizer still refuse access. No
credentials, exchange calls, real or sandbox orders, deployment or soak were
used for these checks.

### Keeping recovery current

A private frame can invalidate a read while another venue is still working.
Three changes address that race.

- The writer retains the previously accepted account revision across a
  bounded, unfinished symbol read. An interrupted task cannot claim that
  continuation. Partial pages grant no cancellation or placement authority.
  Restart still requires a full audit.
- In supervised reads, a notification during a fresh scoped read discards all
  pages, including the wallet. The next paced slot rereads the wallet and all
  affected markets since the accepted revision. The full audit keeps its
  original expiry. Two in-read restarts are allowed. Balance or unscoped
  notifications, missing revisions, expired baselines and reconnects require a
  full read. Failed attempts now count toward the displayed request total.
- A third consecutive revision conflict drops the baseline and schedules a
  retry after 25 ms. Continued conflicts increase this to at most 250 ms.
  Gaps take priority and an expired deadline wakes the supervisor promptly.
  Neither debounce nor a page budget can make a stale observation current.
  When an update arrives during the final owner call, only the affected
  venue loses its cancellation proof. New placements remain held globally.

With two updates racing each of seven wallet reads on a 200-symbol roster
with empty histories, calls fell from 151 to 42. KuCoin went from 87 to 6
and HTX from 34 to 6. The other five each took 6. The prior build lost
14 reads and reported zero requests on those attempts. The new build
completed all seven reads without a failed delivery. In a separate
emergency test a late private update left one verified peer and one peer
with independently rechecked open orders able to withdraw 18 orders each.

### Timed account and restart tests

Two supervised runs used 200 funded symbols and 3,600 BUY orders. One run
injected two obsolete wallet replies and two extra order or trade callbacks
per venue while the first fills arrived. Seven fills settled in 93.83 ms in
that run and 69.47 ms without the extra callbacks. Redelivery produced no
new fills. The remaining 193 filled, all seven streams lost coverage, and
each new generation performed a full audit. The halted restored owners
retained 3,400 working orders. The 200 market and trade payloads, including
fees, matched exactly between both runs and both restored copies.
All ten backup receipts verified. Each backup journal matched a source
prefix byte for byte. These supervisor times exclude exchange pacing.

Separate intercepted SDK runs used seven processes via `xargs -P7`, the
stock limiter, 3,400 open orders, 200 closed orders and 200 executions.
The table shows request counts and elapsed time including local parsing.
Network and exchange processing time remain unknown.

| Venue | Symbols | Single symbol, calls / ms | Full audit, calls / ms |
|---|---:|---:|---:|
| OKX | 29 | 8 / 849 | 12 / 1,036 |
| HTX | 29 | 8 / 385 | 63 / 6,064 |
| Gate | 29 | 8 / 356 | 8 / 402 |
| XT | 29 | 7 / 606 | 7 / 655 |
| BingX | 28 | 6 / 705 | 6 / 747 |
| KuCoin | 28 | 7 / 119 | 142 / 2,224 |
| Bitfinex | 28 | 7 / 4,056 | 7 / 4,093 |

Bitfinex recovery now groups missing bound order IDs by market after
exhausting regular history. The local cap is 25 IDs per request.
[Bitfinex order history by symbol](https://docs.bitfinex.com/reference/rest-auth-orders-history-by-symbol)
documents an ID array and a two-week history window. The API's maximum
accepted array length remains unverified. Exact identity, market, status,
cardinality and signed-body checks reject missing, foreign, duplicate or
mutated inputs. A 29-order, two-symbol cancellation fixture took 3 lookup
calls instead of 29. With the other account calls included, the stock
limiter took 4.73 s for 8 requests versus 22.31 s for 34. Both outputs
were byte-identical. This test used a stub signer.

### Performance and scope

The parser now reuses up to 2,048 immutable, validated Decimal conversions
keyed by exact text and sign policy. It still checks every mutable row.
Small binary decimal coefficients decode directly after the existing range
and canonical checks. Fourteen warm CPU measurements per build on a
3,378,184-byte snapshot gave median decoding and seal verification of
157.59 ms versus 175.09 ms and parsing of 3,600 orders in 17.74 ms versus
36.22 ms. Both captures round-tripped exactly, including all 14 seals.
The smaller 126-order parse took 0.57 ms versus 1.22 ms.

The overall runtime comparison was mixed. Four paired P12 top-200 stress
runs per build alternated CPU groups. Each scanned 4,346 synthetic markets
with eight spawned calculation workers and one financial writer. All eight
runs had matching economic digests, phase journal sizes and fsync counts.
They restored 400 fills, 200 cancellations and 200 active aggregate SELLs.
The first two pairs overlapped local tests and later measurements overlapped
other server activity, including C++ research. The full results include
the slower samples. These measurements cannot isolate a cause for the
slower ticks or establish a general speedup.

| Median elapsed ms | Previous | Current |
|---|---:|---:|
| Steady tick, 3,600 BUYs | 37.69 | 44.06 |
| Tick with 200 positions | 47.82 | 55.86 |
| Refresh 200 quotes and step | 86.67 | 97.11 |
| First 200 fills and aggregate SELLs | 620.06 | 659.13 |
| Second 200 fills, cancel and replace | 1,130.48 | 1,052.34 |
| Unchanged account reconciliation | 59.05 | 64.41 |

A separate fixed-clock 200-market probe measured owner-thread CPU for 30
warm ticks per run. The previous medians were 20.54 and 19.73 ms, the new
medians 20.46 and 22.21 ms. Both three-tick profiles evaluated 600 grids
and ran the full funding check 600 times. The main remaining work includes
grid evaluation, exact reservation validation and producing monitoring rows
for the larger universe. No order, balance or authorization proof is cached
across ticks.

### C++ alignment and market eligibility

The parallel study's proposed BUY-only matrix has 24 profiles across four
scenarios. Python accepts fixed aggregate SELL targets for the 16 supported
top-portfolio variants under explicit paper constraints. In 16 compiled
C++ comparisons, both BUY prices and the replacement SELL price and quantity
matched. The replacement waited for confirmed cancellation of the prior SELL.

All 96 unmodified research rows refused direct execution. The diagnostic
checked copies with independent invented funding, fresh portfolio quotes,
30-day USDT listings and no candle-only wick fill assumption. Of those
copies 64 passed. F02, F04, F15, F16 and F21–F24 select half the eligible
pairs per venue. They remain unsupported. Applying global rank or removing
the existing cross-venue ownership check would change exposure. The selected
P12 profile and research artifacts were left unchanged.

The parallel study retired its earlier rank run. This check used the eight
retained binary count extracts for 48 scenarios, the P12 auxiliary pair
report bound to the selected aggregate counts and seven checksummed market
captures. Of 4,248 captured markets, 389 failed current admission. P12 bought
34 of them and the 48-scenario study bought 121. XT MOG, PEPE and SATS
had 4, 47 and 0 P12 BUYs and 210, 613 and 993 study BUYs respectively.
Their current XT LIMIT and GTC fields were blank. Historical executions do
not grant permission to trade them today. No fresh eligibility probe or
new replay of the retired raw streams was performed.

### Evidence and launch decision

2,603 distinct local tests passed with no skips after deduplicating the
focused study suite. This includes 2,245 live tests, 329 exchange and
boundary tests, 14 native tests and 15 additional C++ research comparisons.
Ruff, formatting and mypy passed on 166 files. A gap during a pending slice
initially needed an extra cycle. The regression test now requires reconnect
scheduling in that slice. The first pressure harness lacked a spawn guard.
Only the corrected clean run supplied timings. An initial mypy name collision
was corrected before the final run.

Evidence is in `/opt/grid-runs/private-bursts-20261230-bCbJ9rah/`. See
`crosscheck.log`, `verification.bin`, `timed-all.log`, `overlap.log`,
`terminal-*.log`, `perf/`, `throughput/overall.csv`, `matrix/loader.log`,
`held_markets.csv` and `accepted/`. The owner digest is
`906ba9ce1acce60efccaafe363b2ca2a1b901a04168d437a24792653874221f0`.
Keep existing journals with their matching builds.

A continuously changing, unsequenced account can remain held until a stable
audit succeeds. Recovery beyond venue retention, real account permissions,
fee and execution coverage, real rate limits, independently authorized
order transport and the observed 48-hour soak remain unverified. The
200-symbol private roster does not establish account recovery across the
entire 4,346-market search universe. Keep real trading disabled.

## Private account scheduling and emergency controls · 30 December 2026 JST

**Keep real trading disabled on all seven exchanges.** The tests used invented
accounts, intercepted CCXT Pro responses and local binary journals. No
credentials, exchange calls, real or sandbox orders, deployment or soak were
used. WebSocket updates invalidate account evidence. They cannot post money
or confirm cancellation. The writer still requires independently checked
orders, executions, fees, balances and ownership.

### Changes and verification

The private reader now releases the shared slot between pages and during
venue pacing. A paused owner can commit a healthy peer's changed symbols
while a full audit waits at least 50 ms for another page. It retains the
unfinished cursor and the audit's original expiry. That yield grants no
placement authority. A running owner still requires a complete current
roster. A late change can invalidate an already staged read and force a
hold and full recovery.

32 seven-venue trials compared both builds with one and seven slots, both
paused and running. HTX ran at ten requests per second, OKX reported a
symbol change and five other venues remained quiet. Each cell below is the
median of four runs. The four HTX requests included only one wallet read.

| Slots | First paused result before, ms | After, ms | Full audit after, ms | Running result after, ms |
|---:|---:|---:|---:|---:|
| 1 | 312.24 | 4.87 | 306.46 | 307.18 |
| 7 | 308.03 | 4.94 | 308.56 | 309.19 |

The supervisor checks urgent controls after reconciliation, before resume,
after quiet ticks and after selecting commands. A control invalidates the
earlier selection. A stalled preflight is polled while no lane is committing
attempts or outcomes. A halt during an account commit previously left 18
orders open until the next tick. The new test closed all 18 in that step.
A separate test closed the healthy venue's 18 while its peer was stuck in
preflight and finished with 36 unique cancellations. An in-progress atomic
write still has to finish. Polling every 10 ms during a stalled preflight
does not guarantee a 10 ms halt.

### Seven private streams and recovery

Two 200-symbol runs started with 3,600 BUYs. One injected two obsolete
wallet replies per venue during private notifications. The first seven
fills settled in 83.26 ms normally and 102.29 ms with those races. Duplicate
delivery created no new fills. The other 193 settled, seven gaps held the
owner and automatic reconnects performed fresh audits. Both restored
supervised owners were halted, with 3,400 orders remaining. All 200 fill
payloads, including fees, matched between runs and their restored copies.
Ten backup receipts verified and their journals matched source prefixes
byte for byte. These local supervisor timings exclude exchange pacing.

Separate SDK tests ran seven processes with `xargs -P7` and the stock CCXT
limiter, intercepting signing and HTTP. Full reads totaled 245 requests
across 3,400 open orders, 200 closed orders and 200 executions. Times
include local parsing and exclude real network latency. All 14 intercepted
reads retained `complete=False`.

| Venue | Symbols | One symbol, ms | Full read requests | Full read, ms |
|---|---:|---:|---:|---:|
| OKX | 29 | 851 | 12 | 1,049 |
| HTX | 29 | 395 | 63 | 6,097 |
| Gate | 29 | 358 | 8 | 407 |
| XT | 29 | 609 | 7 | 704 |
| BingX | 28 | 707 | 6 | 753 |
| KuCoin | 28 | 120 | 142 | 2,277 |
| Bitfinex | 28 | 4,059 | 7 | 4,101 |

### Runtime measurements

The writer collects idle market alert fields during its current portfolio
scan and discards them on a new selection. Full operator responses still
read current state. Allocation and context objects use slots. The writer rechecks
reservations and working orders on each decision tick. The same exact funding checks,
journal writes and single financial writer remain in place.

Four paired runs per build alternated CPU groups with other server activity
including C++ research. Each scanned 4,346 synthetic markets, used eight
spawned calculation workers and funded 200 symbols in a P12 test variant.
This leaves the selected research profile unchanged. Each run measured 30
steady ticks and 30 ticks with inventory. All eight restored, with matching
economic digests, journal byte counts and fsync counts for the measured
phases. Every run recorded 400 fills, 200 cancellations and 200 active
aggregate SELLs. The following medians summarize these local runs only.

| Workload, ms | Before | After |
|---|---:|---:|
| Tick with 3,600 BUYs | 62.08 | 51.85 |
| Tick with 200 positions | 72.12 | 65.22 |
| Refresh 200 quotes and step | 113.56 | 107.70 |
| First 200 fills and SELLs | 790.78 | 717.81 |
| Second 200 fills, cancel and replace | 1,134.45 | 1,114.21 |
| Unchanged account reconciliation | 80.45 | 75.46 |

### Reentry after an empty ladder is withdrawn

The parallel C++ study reported early BUYs after a SELL. In the Python
F01 reproduction, after selling at 103.68 and initially quoting 99.53,
rank withdrawal, venue TP and global TP each allowed a new BUY at 115.20
without the five-minute confirmation. All three failed on the prior build.
With capped MR reentry, a fresh ladder after cancellation now uses the
lower of the bid and last executed SELL. A confirmed five-minute rise
still uses its own approved replacement anchor. The tests obtained 99.53
at bid 120 and 86.40 at bid 90, then 115.20 after the confirmed rise and
final cancellation. Ordinary P12 and uncapped controls keep their policies.

A separate restore drill covered the 16 supported F profiles. Each verified
backup restored byte for byte, with exactly one subsequent backup audit
entry in the source at close. All held a tick until invented reconciliation.
Each preserved the first BUY price on rank reentry. The unsupervised
reference owner retains its running intent under a recovery hold. The
supervised owner clears it. Initial drill assertions incorrectly expected
the post-backup receipt in the copy and a cleared unsupervised flag. The
drill also needed the restored clock and the actual grid lengths, which
ranged from 2 to 22. The final drill checked the full audit entry and held
tick explicitly.

The running C++ study and its artifacts were left untouched. The new
withdrawal behavior intentionally differs from that affected build until
the parallel correction and fresh cross-check. Existing two-fill SELL
comparisons against the compiled reference still pass. Eight half-per-venue
variants remain unsupported. Account identity and permissions, real channel
coverage and retention, fee completeness, product rules including XT,
authorized order transport and the observed 48-hour soak remain unverified.
The private binder and execution authorizer remain disabled.

The prior captured eligibility table was recounted locally. P12 bought
34 of 389 currently held markets in those captures. The separate MR
study bought 121. On XT, MOG, PEPE and SATS had blank LIMIT and GTC
fields. All three traded in MR. P12 bought MOG and PEPE. No new exchange
observation was made.

### Local evidence

2,620 distinct tests passed with no skips, comprising 2,262 live tests,
329 exchange and boundary tests, 14 native and 15 C++ study tests. Ruff,
formatting and mypy passed on 168 files. The prior and final builds have
separate evidence. Retain journals with their matching builds.

- Final owner SHA-256 `795adc80f68dae9038de59a9d1a0d0c08e0c309398ce4446884102fde6b4580c`
- Evidence directory `/opt/grid-runs/owner-ticks-20261230-kNgOWqlU/final/`
- See `verification.bin`, `crosscheck.log`, `timed-all.log`, `overlap.log`,
  `before/fair.bin`, `after/fair.bin`, `durations.csv`, `cap-restore.bin`,
  `restore-cap.log` and `accepted/`. The negative controls are in
  `../mr/negative.log`.

## 2026-12-30 · Private account updates during reconciliation

**Live trading remains disabled on all seven venues.** All results below
use invented accounts, captured public metadata or existing research
artifacts. Signing, external sockets, credentials, real and sandbox orders
were excluded. No new public observation or deployment occurred.

### Private WebSocket delivery

In the old code an SDK callback could resolve a private notification
before the asynchronous watch task queued it. A concurrent wallet read
could then pass the final revision check and get acknowledged. The
failure reproduced for all seven venues without a scheduling yield.

The pinned CCXT Pro session now marks orders, executions and balances
as pending synchronously at the native callback. Only the corresponding
watch consumer can finish that delivery. In-flight reads and staged
results check this state before acceptance. A malformed delivery or a
consumer stuck past the 15-second health bound forces recovery. This is
a watchdog limit. Ordinary callbacks do not wait for it. The OKX and
HTX guards also reject frames mixing control messages with account
updates. Private messages still trigger reads. They cannot post a fill
or establish order ownership by themselves.

When a completed wallet or symbol read goes stale while a peer is
paging, the running supervisor can discard it and refresh that venue
inside the current audit. It keeps the original deadline, per-venue
pacing, charged pages, scope since the last accepted baseline and
two-restart limit. Full reads, gaps, missed deadlines, a changed writer
sequence and exhausted budgets retain the recovery paths. An update
during commit still invalidates acknowledgement and revokes authority.
The sole financial writer and durable attempt rules are unchanged.

### 200-symbol account replay

One active replay began with 3,600 mock BUYs. The harness paused HTX
for 150 ms after six venues had returned. Each of those six then changed
before the audit could commit. Both builds saw the same seven executions.
Each received responses appropriate to its actual read scope.

| Result | Before | Current |
|---|---:|---:|
| Venues accepted on first synchronization | 1 | 7 |
| Fills recorded on first synchronization | 1 | 7 |
| Account requests to reconcile all seven | 185 | 98 |
| Elapsed account synchronization, ms | 988.90 | 402.52 |
| Open orders after reconciliation | 3,593 | 3,593 |

The old timing includes both audits and excludes the separate resume.
The current owner stayed running. Redelivery added no fills. Both
restored with the same seven trade payloads and remained halted after
reconciliation. A 14-symbol control used 74 and 70 requests respectively.
These timings include the artificial delay and local processing under
concurrent workloads. They do not measure network latency.

Two additional 200-symbol trials replayed 200 unique fills each,
including retransmission, stream loss, reconnect, binary backup and
restart. One injected 14 stale wallet responses. Both restored with
the same trades and fees and 3,400 working orders. Ten backup receipts
and journal prefixes were verified across the two trials. In the ordinary
trial the seven changed symbols took 87.92 ms, the remaining 193 took
952.59 ms, reconnect took 914.47 ms and restore reconciliation took
895.69 ms. The gap issued zero account requests.

### Remaining latency

The table uses the stock CCXT limiter with intercepted responses and
seven local processes. The call counts include the closing wallet check.
The full roster across all seven accounts contained 200 symbols. Every
direct response retained `complete=False`.

| Venue | One symbol, ms | Full roster, ms | Full requests |
|---|---:|---:|---:|
| BingX | 711 | 761 | 6 |
| Bitfinex | 4,057 | 4,102 | 7 |
| Gate | 358 | 419 | 8 |
| HTX | 388 | 6,103 | 63 |
| KuCoin | 120 | 2,272 | 142 |
| OKX | 854 | 1,049 | 12 |
| XT | 608 | 669 | 7 |

A separate earlier instrumented replay added 50 ms per response. HTX,
KuCoin and Bitfinex took 9.24, 9.39 and 4.44 seconds respectively.
Their unique history requests, end-of-history probes and two wallet
observations remain necessary for the tested coverage. The experiment
did not change production pacing. Added CPU slots alone cannot shorten
the SDK's required time between requests.

### Normal processing and configuration checks

Four pairs alternated CPU groups across builds under other server load.
Each used eight spawned workers for calculations, one financial owner
and a top-200 P12 test variant over 4,346 synthetic markets. The selected
P12 configuration still has 40 seats. These are medians across runs.

| Processing time, ms | Before | Current |
|---|---:|---:|
| Tick with 3,600 BUYs | 60.00 | 59.53 |
| Tick with 200 positions | 75.20 | 69.97 |
| Refresh one quote and step | 90.67 | 83.58 |
| Refresh 200 quotes and step | 110.77 | 114.11 |
| First 200 fills and aggregate SELLs | 808.24 | 834.65 |
| Next 200 fills, cancel and replace | 1,238.23 | 1,212.27 |
| Unchanged account reconciliation | 80.49 | 95.33 |

Each run recorded 400 fills, 200 cancellations and 200 active aggregate
SELLs. All eight had matching economic digests and matching journal byte
and fsync counts for the measured phases. No general tick speedup is
assumed from this reconciliation change.

Unchanged account reconciliation measured slower in the paired runs.
An additional test alternated only the previous and current scheduling
methods on one invented owner with 3,400 working orders, 40 samples per
method in 20 groups ordered old, new, new, old. Median total time was
100.47 and 107.60 ms respectively. Time outside owner calls was 15.03
and 14.99 ms. Owner calls took 85.21 and 90.37 ms. These are separate
medians. The current method took longer overall in 11 of 20 groups.
The run included concurrent disk activity. It reproduced variable
owner time and showed no clear added cost outside the owner. The
unchanged-account slowdown remains unresolved. The test also restored
and matched the expected economic digest. See `scheduler/alternating.bin`.

The parallel C++ reentry update was checked against executable SHA-256
`0d24f9d601c68894c6fae493286399cf3ecf21ec871e39c3a3f95e6f55467d4f`.
Python now retains the confirmed anchor on repeated empty ladder
withdrawals and remembers a SELL outside the ranked set. A BUY clears
the pending cap. Three regressions failed on the old build. For F01
after a 103.68 sale, the first BUY was 99.53, then 86.40 at a bid of
90 and 115.20 after a confirmed rise to 120. The backup drill passed
on all 16 supported F profiles. Eight half-per-venue variants and
token-split settings remain unsupported. These tests cover the specified
decisions in the two implementations.

The offline recount of seven catalogues found 389 held markets among
4,248 entries. Of these, the selected P12 study included 192 source
markets and bought 34. The separate MR study bought 121. XT MOG, PEPE
and SATS traded in MR and the first two traded in P12. The captured XT
fields for LIMIT and GTC were blank. Historical fills cannot establish
current product permissions.

### Validation and remaining gates

2,672 distinct tests passed with no skips. The count comprises 2,289
live, 329 exchange and boundary, 14 native and 40 C++ study tests.
Five duplicate cases from overlapping test selectors were counted once.
Ruff, formatting and mypy passed on 168 files.

An earlier loaded test run refused a placement before its expected
25 ms assertion. The original shard passed unchanged on repeat.
A separate controlled clock allowed placement at 0, 24 and 25 ms and
refused at 26 and 100 ms. A duplicate tick did not renew permission.
The first audit attempt during source edits, intermediate typing and
formatting failures and intermediate benchmarks are excluded from the
final evidence. Each journal must stay with the build that produced it.

The account binder and order authorizer still deny access. Dedicated
account identity and permissions, real private subscriptions, history
coverage, fee settlement, actual order and cancellation behavior, product
permissions and the observed 48-hour soak remain open. Neither public
catalogues nor synthetic reconciliation grant execution authority.

- Python owner SHA-256 `cf5f178bdb9d9362160974a908b09d88c99e9208792130f204cca2a46a4b5e2c`
- Evidence directory `/opt/grid-runs/private-pages-20261230-TwYlvnme/verified/`
- See `active-check.log`, `active-checked.bin`, `verification.bin`,
  `crosscheck.log`, `timed-all.log`, `overlap.log`, `durations.csv`,
  `cap-restore.bin`, `held_markets.csv`, `clock-boundary.bin`, `files.sha256`
  and `accepted/`. Earlier controls are in `../private-review/`,
  `../parity/negative.log` and `../limits/`.

## Private account recovery during resume and verified reconciliation costs, 2026-12-30

### Account synchronization

This offline pass covered OKX, HTX, Gate, XT, BingX, KuCoin and Bitfinex.
WebSocket updates invalidate prior observations. The owner still needs
matching orders, trades, fees and balances before settling a fill. The
private transport and order authorizer remain disabled. Tests used invented
accounts, blocked network access and intercepted SDK responses.

The previous supervisor could return a running status if a private update
arrived after the gateway acknowledged the last reconciliation. The final
dispatch check still blocked placement. The supervisor now checks pending
streams inside the submit task and again after the writer returns. An
update revokes the affected cursor and places the account on durable hold.
Caller cancellation and shutdown wait for the admitted work. If resume has
already committed, the hold is a separate record.

- Across 200 symbols and 3,600 initial BUYs, an update on each venue at
  three points reproduced the stale running status in 21 of 21 controls.
  All 21 revised trials finished paused with six other venues reconciled.
  Each affected venue needed a full read. Recovery left the engine paused
  until explicit resume. Six venues also refreshed while HTX was delayed.
- A spawned process exited after committing resume and before committing
  the hold. The final journal record was resume. The reopened owner had
  no current account check, was paused and rejected explicit resume
  pending reconciliation. A separate test covered cancellation twice
  while shutdown waited for both writes.
- The private decoder rejects conflicting duplicate JSON fields on all
  seven venues and preserves decimal text. HTX and BingX gzip frames
  require a single complete member within 10 MiB of output. Tests used
  a reduced bound for exact-limit, excess, truncation, trailing member
  and CRC cases. Gate rejects mixed acknowledgements with errors.
  Empty Bitfinex order and wallet snapshots trigger fresh account reads.
  No cancellation is inferred from an empty snapshot.
- In the 200-fill replay, 14 deliberately stale wallet responses,
  duplicate delivery, a gap, reconnect and restore preserved exactly
  200 distinct market and trade payloads and 3,400 working orders.
  The clean run and two runs with stale responses each produced five
  independently checked binary backups. All 15 journals matched a
  prefix of their original or restored journal and passed receipt
  verification. Restores had no activation authority.

### Runtime measurements

Four paired trials alternated CPU groups 0–9 and 16–25 using
`xargs -P2`. Each build used eight workers and one financial writer.
The test-only P12 top-200 workload had 4,346 invented markets, 3,600
BUYs, 400 fills, 200 confirmed cancellations and 200 final aggregate
SELLs. The selected research profile remains top 40. Mock exchange
rate ceilings were raised to isolate local runtime costs.

Clean supervised P12 reconciliation now omits serialization and deep
comparison of allocations already journaled with the same observations.
Every reconciliation still checks attempts, coverage, balances and
inventory. Withdrawals, resolutions, MR timing updates and independent
reconciliations retain their change checks. The eight runs agreed on
financial results, journal byte counts and fsync counts. All restored
with matching funds, cycles, working orders and inventory.

| Local elapsed time, ms | Prior | Revised |
| --- | ---: | ---: |
| Reconciliation with full status | 77.38 | 64.54 |
| Reconciliation with compact receipt | 47.81 | 36.95 |
| Full commit preparation excluding append | 9.13 | 0.05 |
| Compact commit preparation excluding append | 9.05 | 0.05 |
| Steady tick | 54.82 | 49.73 |
| First fill and SELL batch | 769.91 | 778.72 |
| Cancellation and replacement batch | 1,089.16 | 1,070.32 |

The table uses medians across four trials per build. Each trial ran 44
alternating full and compact reconciliations in ABBA order. The first
four were excluded from the phase medians, leaving 80 observations per
mode per build. Both modes improved in all four pairs. The full status
itself still took 28.66 ms. The longest observed generation-2 collection
on the revised build was 334.53 ms and the longest reconciliation was
414.18 ms. The batch results do not show a consistent speedup.

Separately, with the SDK limiter enabled, the full account readers used
245 intercepted requests across the seven venues. HTX took 6.09 s for
63 requests, Bitfinex 4.10 s for seven and KuCoin 2.26 s for 142.
These are fixture costs including local pacing. The raw readers correctly
left completeness unproven. Network latency, private rate limits and
real account history completeness remain unmeasured.

### Research alignment and product evidence

The ranked strategy now retains the refused anchor and price ceiling
across restarts. A lower bid alone cannot reopen an unfunded grid during
the same review interval. Released funds are specific to the venue.
On a release, levels already crossed stay excluded even after rebound.
With an initial anchor of 100 and a bid of 90 on release, the first
remaining level was 88.47 after a rebound to 110. The C++ ledger agreed
on all 20 remaining levels. A fully crossed grid waited for review.
The strategy never removes levels to fit the cash balance. Binary
restore checks also passed for the 16 supported F profiles.

A fresh offline count verified seven preserved catalogues, the selected
P12 result `a9ec5f1be419a1daa8d8828edcba6255` and 48 MR cases.
Of 4,248 markets, 389 were held by the captured admission checks.
P12 included 192 of those as sources and bought 34. MR bought 121.
On XT, MR bought MOG, PEPE and SATS against USDT. P12 bought MOG and
PEPE. Captured XT LIMIT and GTC permissions were blank. Historical
trading evidence cannot establish current product permissions.

### Validation boundary

The combined checks passed 2,757 distinct cases with no skips in
the final sets. These comprised 2,341 live-engine tests,
308 exchange tests, 30 native tests, five boundary tests and 73 C++
study tests. Ruff, format checks and mypy passed on 169 files. Nine
initial isolated failures traced to the missing reviewed asset registry.
The affected shards passed unchanged with the verified registry present.
The combined checks included the parallel open-grid lift work. After
another sweep change a new Release build passed 343 cases in 18 modules,
including two additional lift checks. Those cases are counted once.

The timing build predates the concurrent lift extension. The merged build
repeated the 21 races, stale-wallet replay, backup checks and 16 profile
restores. Keep each binary journal with its own implementation digest.

- Timing build `61d67cc195a7311b46e4b9a0480573a53149bca62e6d024fd782ad9956d95a45`
- Merged owner `869692fae4a1c4fd0dc7af9a2e7d5d6b2044a5328a86370fa71f451a58877093`
- Rebuilt grid_backtest `0692fced7bb2ff4604299c0af67825ffd0d25123b8e60c7f085e86a9020d28e5`
- Local evidence under `/opt/grid-runs/account-owner-20261230-w9gxrewD/`
  includes `verified/{verification.bin,owner-results.bin,stages.csv,held_markets.csv,timed-all.log}`
  and `integrated/{check-combined.log,combined.bin,combined/,after/resume-200.bin,overlap.log}`.

Live use still requires separately authorized venue and account evidence
for permissions, private subscriptions, identity, execution history,
settlement, order submission and cancellation finality. The observed
48-hour soak and activation approval remain outstanding. There were
no credentials, private exchange calls, sandbox orders or deployments.

A subsequent parallel change prevents crossing an owned SELL or placing a
new TP against a possibly active BUY. A focused repeat of 332 cases
passed on owner `c4691de42db6bdb33eac391188fe63adcc6627fba92f0a8cf9293ff159d84524`.
These cases are already in the totals above. The full suite and timing
measurements apply to the recorded earlier builds. The repeat is in
`integrated/followup/`.

The parallel thread then revised the crossing policy to adjust the TP
price. A final targeted repeat passed 89 cases covering resume, settlement,
the order engine and seven-venue synchronization on owner
`fba1ecc855bc74bf4c423834e0ab94fa819b86a9b530755c991d3dc7f6ff2000` in
`integrated/last-private/`. These overlap earlier tests. The newer
crossing policy and C++ changes have no full parity claim in this report.

## Confirmed lifts with an open position, 2026-12-30

The owner approved raising a working local SELL along with the unfilled BUY
levels. This is an offline option for supported MR profiles with fixed local
TP, confirmed minimum over five minutes and capped re-entry. Python implements
the policy independently. Venue-half selection remains research-only.

A lift reprices the unfilled BUY levels at the confirmed anchor and recomputes
the minimum quantities and the full funding requirement at this venue.
Already purchased inventory keeps its actual cost. The local SELL moves by
the ratio of anchors. Use its original accepted price before the first lift
so repeated rounding cannot add ticks. A new BUY ends that sequence and
recalculates the ordinary TP on the new average. If the rounded SELL would
equal or undercut a remaining BUY, apply the same TP to the highest such
BUY. This changes only the limit price. A fully sold position has no new
SELL until confirmed inventory is available.

The Python owner retains the previous SELL while reconciling the old BUYs.
An unacknowledged or cancel-pending BUY still counts. A proposed BUY ladder
that needs a higher SELL waits for the replacement, then rechecks funding.
Reconcile any final fills before issuing a replacement for the remaining
sellable quantity. Confirmed partial execution and a pending scope exit
take priority over discretionary lifts. Exchange price, quantity, fee and
notional restrictions still apply.

Local checks in tests/live/test_mr_open_lift.py covered final and partial
fills during cancellation, repeated lifts, a delayed BUY cancellation,
recovered state, changing the active SELL before restoring higher bids,
and rounded TP below, equal to and one tick above a bid. The expanded
offline checks passed 453 distinct cases, including the rank tests run
again with grid_abn present. No exchange orders, accounts or deployment
were used. Asynchronous replacement can lose price priority and its
latency differs from the instantaneous historical model.

## Private WebSocket disconnects and account reconciliation, 2026-12-30

**Keep execution disabled on all seven venues.** OKX, HTX, Gate, XT, BingX,
KuCoin and Bitfinex passed offline checks with invented accounts. The test
harness intercepted private requests and blocked external sockets. No account
was accessed, no credentials were used and no real or sandbox orders were sent.

### Disconnect and financial checks

A closing private socket could leave a staged or previously accepted read
current for one event-loop turn. The transport now invalidates the account
immediately on aiohttp CLOSING or CLOSED. It also handles a direct rejection
of a watched request or the connection by CCXT. The old handler failed all
21 new cases. Each adapter now passes all three, including duplicate disconnect
notification and the hold before recovery. Existing protections still require
a new full baseline after a gap. Private notifications wake the owner and
invalidate stale reads. Only reconciled executions can change inventory.

HTX checks spot order state, native quantities, quote amounts and conflicting
field names on full, scoped and single-order reads. It checks the settlement
of [HTX fee deductions](https://huobiapi.github.io/docs/spot/v1/en/#search-match-results).
KuCoin checks classic HF identity, state, amount and cost against its
[closed order fields](https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-closed-orders).
Gate and BingX also check cumulative quantities and aliases on acknowledgements
and reads. The [Gate spot API](https://www.gate.com/docs/developers/apiv4/en/spot/)
uses fill_price as the old spelling for cumulative quote value. The SDK could
substitute 120 USDT for an actual 100 USDT at a limit of 40 and quantity 3.
The adapter preserves the native total and rejects conflicting aliases.

CCXT 4.5.91 can derive a truncated average from exact cost and quantity. For
100 USDT over three units, multiplying that average by three loses precision.
On these four adapters, when the venue supplied no average, omit only a
non-exact quotient that matches the SDK calculation after validating the
native cumulative fields. A supplied contradictory average still blocks the
read. The financial owner separately verifies executed quantities, prices,
fees and cumulative cost. An acknowledgement cannot post a fill.

### Binary ownership and recovery

Private fixtures now use a temporary MessagePack seal from the pinned local
dependency while other venues finish. Before yielding to the writer, the owner
copies the responses to immutable bytes. A changed delivery is excluded without
discarding healthy peers. The writer checks the seal and applies the original
GRID depth, key, scalar and size checks. Audit digests still cover the canonical
GRID encoding. Paper rows and unsupported temporary representations retain
the original codec. No MessagePack files, new journal format, mutable financial
cache or new writer were introduced. Individual records retain the 16 MiB
limit and the account envelope retains its 128 MiB limit.

In the seven-venue top-200 exercise, 3,600 BUY orders became 3,400 working
orders and 200 unique fills. Duplicate notifications, gaps, reconnect and
restoration preserved every fill. The gap step issued zero account requests.
Another run injected 14 stale wallet responses. The same 200 market and trade
payloads survived both runs. Ten backup receipts verified and each journal
matched its source prefix byte for byte. In 21 additional races across the
seven venues, a private update crossing the resume operation held execution,
retained funding and left the other six account proofs intact.

### Latency and remaining limits

Four paired runs alternated CPU assignments across separate processes with
one writer per invented portfolio. Tests used paper-P12-top200, separate
invented balances and the pinned CCXT parsers with immediate replies. The
selected research P12 remains top 40. Per run, one full fill burst preceded
five repeat full reads and five reads scoped to one symbol per venue. Numbers
are medians of the four run medians in milliseconds. The loop measurement is
the largest interval between 1 ms timer samples within each read.

| Local measurement | Before | After |
| --- | ---: | ---: |
| Full read with 200 new fills | 1,027.95 | 831.34 |
| Repeated full read | 876.24 | 654.27 |
| Copy, seal and decode within a full read | 353.88 | 141.41 |
| Largest event-loop gap during a full read | 105.45 | 23.69 |
| Seven scoped reads together | 71.95 | 62.94 |

Native parsing now yields every eight rows. Full-read loop gaps peaked at
42.52 ms after the change. The longest scoped read in the mixed exercise
increased from 135.75 to 238.03 ms. Its cause was not isolated. A separate
100 scoped reads per build gave medians of 82.00 and 64.36 ms, p95 of
102.57 and 87.82 ms and maxima of 181.34 and 153.39 ms. The original and
revised builds produced matching execution and read histories. In a further
100 instrumented reads on the revised build, median fsync was 0.42 ms.
One flush took 233.95 ms of a 287.81 ms read. The owner still waits for
durability. These measurements cannot establish a worst-case deadline.

With local CCXT rate limiting enabled and no network time, the full readers
issued 245 intercepted requests. Every reader left completeness unproven.

| Venue | Symbols | Requests | Full read, ms |
| --- | ---: | ---: | ---: |
| OKX | 29 | 12 | 1,099 |
| HTX | 29 | 63 | 6,124 |
| Gate | 29 | 8 | 439 |
| XT | 29 | 7 | 677 |
| BingX | 28 | 6 | 804 |
| KuCoin | 28 | 142 | 2,283 |
| Bitfinex | 28 | 7 | 4,112 |

HTX required symbol-specific matches. KuCoin's [classic HF orders and fills](https://raw.githubusercontent.com/Kucoin/kucoin-universal-sdk/main/spec/rest/api/openapi-spot-order.json)
required symbol-specific pages, including continuation checks. Bitfinex spent
most of this time in SDK pacing. Removing final pages or raising rate limits
without evidence would compromise recovery. Authenticated subscription and
reconnect behavior, account history coverage, private limits, order identity,
fee and cancellation finality, the observed 48-hour soak and explicit live
approval remain open. The supervisor admits only invented accounts. The
account-binding and execution gates both refuse real access.

### Research and validation

The saved P12 result a9ec5f1be419a1daa8d8828edcba6255 and 48 MR cases were
rechecked against seven preserved catalogues. Of 4,248 markets, 389 were
held by those captured checks. P12 used 192 as sources and bought 34. MR
bought 121. P12 bought XT MOG and PEPE against USDT. MR also bought SATS.
The XT captures lacked explicit LIMIT and GTC permissions for these three.
Historical fills do not prove current product eligibility.

The Python owner and C++ checkpoints agreed on all 20 remaining BUY prices
and the aggregate SELL in two equivalent states after nine confirmed lifts.
The first remaining BUY and aggregate SELL were 118.49 and 127.97 in one
case and 118.55 and 128.04 in the other. After the next fill the SELL was
121.65 and 121.70 respectively. Both Python journals verified at 1,415
transactions. C++ resumed and uninterrupted trade logs were identical.
These checks cover the tested decisions, with separate implementations
and different execution timing.

The final local set passed 2,884 distinct cases without skips across 117
live modules (2,460 cases), 308 exchange cases, 30 native cases, five
boundary cases and 81 C++ research cases. Ruff, formatting and mypy passed
on the 171-file scope. The first pass exposed a test whose quote could age
out before setup finished. That test now advances a controlled monotonic
clock from 24 to 26 ms against the same 25 ms limit. The import boundary
allows only the SDK Precise arithmetic helper from its module in spot.py.
The initial type annotation error in a mixed-batch test was corrected.
The affected suites passed again.

Local evidence is under /opt/grid-runs/private-runtime-20261230-ZWcGADLB/final/.
See verification.bin, crosscheck.log, matrix/match.bin, after/resume-200.bin,
timings.csv, scope.csv, sync_cost.log, timed-all.log and held_markets.csv.
The tested Python digest was 9ff7fc349a33845965eb0185596b9b59962a00ef77ac67cb4c2e74ca96ab6afb.
The C++ executable digest was 51292fc36637c0b45aea5df0af9857ad7a34ae3b1ab81b30a31cad6be993b20c.

## Private account recovery across history windows, 2026-12-30

**Real trading remains disabled on all seven venues.** This pass used
invented accounts and CCXT 4.5.91. WebSocket and REST fixtures ran locally
with external sockets blocked. The signed-request tests used stub signers.
No account access, keys, deployment or exchange orders were involved.

### What changed

- The [KuCoin HF open-order schema](https://github.com/Kucoin/kucoin-universal-sdk/blob/main/spec/rest/api/openapi-spot-order.json#L3321-L3329)
  caps a page at 50 orders. Our request and mocks used 100. They now use 50
  and verify all page counts, including the 50/51 boundary and a 101-order
  read. Closed orders and fills keep their separate 100-row limits.
- HTX now rejects ambiguous trade IDs, timestamps, quantities, fees and
  incompatible derivative fields. [Symbol match searches](https://huobiapi.github.io/docs/spot/v1/en/#search-match-results)
  have a limited history window. When a known order's confirmed filled
  quantity exceeds what the exhausted symbol search returned, fetch its
  [order-specific matches](https://huobiapi.github.io/docs/spot/v1/en/#get-the-match-result-of-an-order)
  in the next ordinary page slot. Require the whole execution set, an
  unchanged overlap and exact quantity and cost. Preserve the wallet checks,
  revision, timeout and request budget. A missing, partial or contradictory
  response stops the read. Fully covered orders make no extra request. A
  three-day-old fill was recovered once and retained through a verified
  backup and restore.
- [Bitfinex order history](https://docs.bitfinex.com/reference/rest-auth-orders-history)
  accepts multiple IDs across markets. Only after the active and historical
  lists have been exhausted, pack missing IDs from one account into groups
  of at most 25. Keep the symbol-specific route for a single market. Check
  the exact request body, identities, markets, product and final status.
  An exchange acknowledgement of the 25-ID local cap is still unverified.
- [Bitfinex trades](https://docs.bitfinex.com/reference/rest-auth-trades)
  and [symbol trades](https://docs.bitfinex.com/reference/rest-auth-trades-by-symbol)
  allow 10,000 rows. Order history retains 2,500. A full page still needs
  an exact inclusive boundary match. The test altered a fee on the overlap
  and the whole read failed. The transport still caps HTTP response bytes.
  Returned trades now have to agree with the original limit, side, native
  order ID, any supplied client ID and the order's exchange time interval.
  An execution may improve the price. Local clock skew is unverified.

### Bitfinex recovery after two weeks

The history window is measured from order creation. The writer starts its
more conservative clock when a complete terminal report is committed,
persisting final_ms in the existing binary binding. Only after more than
14 days may the reader omit a separate lookup for that binding. The
original client mapping, external ID and fill receipts remain intact.
An open order, pending command, unresolved cancellation, unknown outcome
or binding without a final timestamp cannot take this path.

The reader can route an older execution to the sole writer. It has no
authority to settle that execution. The writer rechecks terminal status,
ownership, chronology, order terms and the canonical binary receipt for
every trade, then proves the full quantity and cost. No new execution can
be posted through this path. Missing fills, altered fees, changed times,
foreign IDs and missing working orders continued to hold recovery. Both
the original journal and its restored copy retained one fill. Legacy
bindings without this additional evidence continue to require an order
response. The deployment gates and implementation-digest checks are unchanged.

### Measured recovery latency

Independent processes ran matching inputs before and after the changes.
The SDK rate limiter was enabled and HTTP was intercepted. Each row is a
single timed replay. Each pair produced byte-identical canonical account
snapshots. The times include local pacing and processing only.

| Bitfinex recovery workload | Requests before | Requests after | Time before | Time after |
| --- | ---: | ---: | ---: | ---: |
| 28 missing terminal IDs across 28 markets | 33 | 7 | 21.636 s | 4.059 s |
| 10,001 executions on one order | 11 | 8 | 7.206 s | 5.193 s |

A separate full read of the 200-symbol fixture took 245 intercepted
requests across seven concurrently paced venue processes. The ordinary
example already fit on short pages and had no missing terminal IDs.
HTX still required 63 requests and KuCoin 142. Their symbol scans and
continuation checks remain necessary for this recovery policy.

| Venue | Symbols | Requests | Local paced full read |
| --- | ---: | ---: | ---: |
| OKX | 29 | 12 | 1.061 s |
| HTX | 29 | 63 | 6.094 s |
| Gate | 29 | 8 | 0.427 s |
| XT | 29 | 7 | 0.664 s |
| BingX | 28 | 6 | 0.760 s |
| KuCoin | 28 | 142 | 2.270 s |
| Bitfinex | 28 | 7 | 4.099 s |

Every intercepted private reader returned complete=false. Account rights,
channel delivery, actual response shapes and history horizons, live limits,
fees, cancellation finality and private execution still need account evidence.
The observed 48-hour soak and activation approval also remain outstanding.

### Integrated verification

The final local set passed 2,963 distinct cases without skips. It included
2,539 live-engine tests across 119 modules, 308 exchange cases, 30 native
cases, five import and execution boundary checks and 81 C++ research cases.
Ruff, format and mypy checks passed on the 173-file scope. The initial
standalone replay imported an older fixture copy that lacked the paper
profile. After separating the reference copy from Python's module path,
the final run used the repository fixtures and the frozen owner below.

The separate paper-P12-top200 workload used independent synthetic funding
on seven venues. It started with 3,600 working BUY orders. After 200 fills
there were 3,400 working orders. A duplicate notification, a stream gap,
automatic reconnect and verified restore preserved the fills. A repeat
with 14 stale-wallet races produced the same market and trade payloads.
Ten backup receipts verified and each journal matched its original prefix.
All 21 races across the operator resume boundary retained the hold. The
private runtime did not send a financial request.

The selected research P12 remains top 40. Seven preserved catalogues
contained 4,248 markets. Of the 389 held by the live checks, P12 included
192 sources and bought 34. The 48 MR cases bought 121. On XT, P12 bought
MOG and PEPE against USDT and MR also bought SATS. Those captures lack
explicit LIMIT and GTC evidence. Historical execution does not grant
current product eligibility. The market-by-market report is unchanged.

Two separate nine-lift comparisons matched the C++ checkpoints on all 20
remaining BUY prices and the aggregate SELL. The first remaining BUY and
SELL were 118.49 and 127.97 in one case, 118.55 and 128.04 in the other.
The next SELL prices were 121.65 and 121.70. Both 1,415-transaction Python
journals verified. The uninterrupted and resumed C++ trade logs matched.
This covers these decisions under equivalent inputs. It does not measure
exchange execution timing or establish parity for every research option.

The local evidence directory is
`/opt/grid-runs/private-recovery-20261230-WI01C1s4/final/`.
See `evidence.bin`, `crosscheck.log`, `verification.log`, `matrix/match.bin`,
`after/resume-200.bin`, `timed-all.log` and `held_markets.csv`.
The timed and tested Python digest was
`4d77ebe22a63aaee4e8a5cf5248fca2dad4ff196d1ec973ef40ee1d4ed0ccd8a`.
The reference C++ executable digest was
`51292fc36637c0b45aea5df0af9857ad7a34ae3b1ab81b30a31cad6be993b20c`.

## Private WebSocket updates during slow account reads, 2026-12-30

All seven spot adapters passed the offline interruption and recovery checks.
Private account binding and execution remain disabled. No exchange connection,
credentials, sandbox orders or real orders were used. The tests replaced the
WebSocket connection, signer and HTTP responses. A notification can invalidate
evidence. Only an independently checked observation can supply account facts.

### Changes in the Python owner and exchange adapters

* A private frame now interrupts an unsigned account read as soon as the
  native handler receives it. This works even if the SDK has yet to deliver
  the update to its watch coroutine. The queued notification and its revision
  stay separate from that early signal.
* AccountSync binds a check to the current task and transport. The reader
  checks the revision and expiry before waiting, again before signing and
  at the existing yield points during long page parses. A push after the
  first order in a 100-row test stopped parsing after eight rows. The entire
  obsolete prefix was discarded. The fresh read started with the wallet.
* The CCXT 4.5.91 limiter still charges canceled queue entries. The transport
  keeps at most one pending account-read charge. A new observation may wait
  on that charge only for the same weight while it is still pending. A
  completed grant is discarded. Different weights require a new charge.
  The transport owns and reaps the limiter task on shutdown. No signed request,
  order instruction or account data is reused.
* A push cannot cancel an already submitted HTTP request. The transport
  rechecks a concurrent rate limit before signing and retains the longer
  Retry-After deadline if another response arrives. Wallet reads, order
  pages and trade pages share this protection. No order retry was added.
* During a supervised full audit, a superseding update discards the prefix
  before another venue slot is reserved. A ready peer can still pause a
  clean audit while trading is halted. A stale delivery waiting for another
  venue or for the writer now counts once toward the existing 25–250 ms
  backoff, starting with the third conflict. A stream gap takes precedence.
  The normal two scoped restarts and original observation limits still apply.

### Interruption and recovery measurements

The first comparison used an injected 200 ms wait. Seven processes ran one
venue each. The measured interval starts at the callback. It ends when the
obsolete read returns or the supervisor reports the hold. It excludes fresh
reconciliation, network response time and order execution.

| Paired case | Count | Previous median | Current median | Current maximum |
| --- | ---: | ---: | ---: | ---: |
| Native callback to obsolete read return | 28 | 201.049 ms | 0.244 ms | 0.358 ms |
| Update to supervised hold with healthy peer | 7 | 195.521 ms | 0.998 ms | 1.413 ms |

The four native cases per venue covered the initial wallet, open orders,
closing wallet and a quiet peer's balance refresh. Stale signing and HTTP
calls fell from 28 to zero. Unnecessary supervised slot reservations fell
from seven to zero. All fresh observation and fund hashes matched. The
first comparison used directory-derived test account IDs. It was repeated
with the same invented IDs in both runs to compare fund hashes exactly.

A separate ten-update Bitfinex stress test exposed a regression in an
intermediate implementation that canceled every limiter wait. Its SDK
queue reached nine entries. The final implementation held the queue at one.
The first fresh wallet read after the burst took 677 ms versus 5.94 s in
that intermediate build. This measurement uses the installed SDK limiter.

The combined test subscribed through each venue's intercepted WebSocket
handlers, read a wallet and injected a native wallet event during the next
rate-limited read. All seven rejected that page before signing and then
completed a new exhaustive observation. The installed SDK limited requests.
The 245 fresh reads below exclude seven discarded initial wallet reads and
any subscription setup. Each observation returned complete=false.

| Venue | Markets | Fresh requests | Interruption | Fresh observation |
| --- | ---: | ---: | ---: | ---: |
| OKX | 29 | 12 | 0.248 ms | 1.321 s |
| HTX | 29 | 63 | 0.280 ms | 6.181 s |
| Gate | 29 | 8 | 0.272 ms | 0.466 s |
| XT | 29 | 7 | 0.360 ms | 0.760 s |
| BingX | 28 | 6 | 0.368 ms | 1.063 s |
| KuCoin | 28 | 142 | 0.342 ms | 2.343 s |
| Bitfinex | 28 | 7 | 0.210 ms | 4.780 s |

### Normal operation and binary recovery

Four paired 200-symbol trials ran the previous and current Python owners
on alternating CPU sets. Each process owned its own invented accounts and
binary writer. Every phase had identical order counts, holdings and request
counts. The medians show little change in normal reconciliation. The main
gain is earlier interruption when an observation becomes unusable.

| Supervised phase | Previous | Current |
| --- | ---: | ---: |
| Initial account audit | 647.81 ms | 657.20 ms |
| Seven fills, one per venue | 86.11 ms | 84.89 ms |
| Duplicate notifications | 65.32 ms | 64.55 ms |
| Remaining 193 fills | 735.79 ms | 732.09 ms |
| Stream gap | 20.91 ms | 24.32 ms |
| Automatic reconnect | 660.03 ms | 662.12 ms |
| Restored owner | 670.21 ms | 689.71 ms |

The independently funded paper top-200 workload started with 3,600 working
BUY orders. Reconnect and verified restore retained 200 distinct fills and
3,400 working orders. A second replay injected 14 stale-wallet races and
produced the same 200 market and trade payloads. Ten backup receipts and
their binary journal prefixes verified. All 21 races across the resume
boundary retained the hold. No journal or backup format changed.

### Research comparison and limits

The selected P12 profile remains top 40. Of 4,248 markets in seven preserved
catalogues, 389 failed current sizing or eligibility checks on those captures.
P12 used 192 of those as sources and bought 34. The 48 MR cases bought 121.
On XT the P12 backtest bought MOG and PEPE against USDT. MR also bought SATS.
Their captured products lack explicit LIMIT and GTC evidence. No eligibility
rule was relaxed.

The parallel C++ worker-pool changes landed during verification. After the
parallel checkout corrected a shadowed lock, the rebuilt Release reference
passed the 70 live comparison cases and 81 research tests. Two nine-lift
runs agreed on the 20 remaining BUYs and the aggregate SELL. The next SELLs
were 121.65 and 121.70. Both 1,415-transaction Python journals verified and
the resumed C++ trade logs matched uninterrupted replay. This comparison
covers the tested decisions under equivalent inputs.

The final set contained 3,014 distinct passing cases without skips across
119 live modules and the selected exchange, native, boundary and research
suites. The 86 research cases include five report checks run with the local
results-viewer environment. Ruff, formatting and mypy passed for 173 files.

Account permissions, real subscription delivery and message shapes,
execution history completeness, fees, cancellation finality, the observed
48-hour soak and explicit activation approval remain open. The supervisor
admits only invented account fixtures. Neither the intercepted REST
observations nor these timings establish live readiness.

Local evidence is under
`/opt/grid-runs/private-pressure-20261230-J3ZjNsHE/`.
See `pressure.bin`, `pressure.log`, `evidence.bin`, `verification.log`,
`crosscheck.log`, `matrix/match.bin`, `after/resume-200.bin` and
`held_markets.csv`. The Python implementation digest is
`616e5f54afc258b708774c06ac8c057d9eea734b80500040eb3885eccbb5ea5c`.
The tested C++ executable digest is
`8df0f685c4e8523734f4348f14f3c55627ab448644e51eedf05b699b22e442ea`.

## Private account inspection on the financial writer, 2026-12-30

The seven private WebSocket readers can now check a fresh account observation
against the Python owner's financial state. Authenticated access and sends
remain disabled. All accounts, messages, executions and wallets in this run
were invented. Test interceptors handled the native subscriptions and SDK
requests locally with external sockets blocked.

### What the inspection proves

`AccountSync.inspect(owner, max_requests=...)` requires an idle, subscribed
reader with no accepted baseline. It takes the known and archived exchange
IDs, registered markets and journal sequence from the sole writer. The
roster must cover every market registered to that account, including idle
markets without orders, inventory or cash. A regression test on each venue
first reproduced a request with an omitted idle market. All seven now refuse
before the first account read. This check cannot discover a market absent
from both the writer and the reader.

The reader reuses bounded pagination and bracketing wallet checks. The
writer rechecks the account locks, clock, sequence, terms, ownership,
cumulative quantities and costs, execution chronology, fee evidence, funds
and frozen balances. The reader checks stream health and revision around
the writer check. Request and freshness limits also apply to interrupted
reads. A new event, stale result or intervening transaction can invalidate
the inspection. The owner queues a detached binary copy of the observation.
There is no change to journal or backup formats.

A successful result identifies the checked sequence and stream revision,
order and fill counts and a digest of new fills in planned posting order.
It retains `complete=False`. Inspection discards its pages, establishes
no baseline, acknowledges no events, posts no money, issues no commands
and cannot clear a recovery hold. Only the separate complete invented
account path can post. The tests compare the owner's clock, funds, orders,
positions, revisions and journal bytes before and after inspection.

### Concurrent 200-symbol run

The paper workload expanded the selected top-40 profile to 200 symbols
for this test only. The seven accounts were funded independently. One
owner started with 3,600 BUYs. After the injected executions, the readers
reported 3,400 open orders and 200 closed orders with 200 executions.
All seven received wallet events over intercepted native WebSockets.
The 245 requests below exclude subscription setup. Times are single-run
wall times with the installed SDK limiter and local responses.

| Venue | Symbols | Account requests | Initial inspection |
| --- | ---: | ---: | ---: |
| OKX | 29 | 12 | 1.162 s |
| HTX | 29 | 63 | 6.208 s |
| Gate | 29 | 8 | 0.540 s |
| XT | 29 | 7 | 0.880 s |
| BingX | 28 | 6 | 1.084 s |
| KuCoin | 28 | 142 | 2.575 s |
| Bitfinex | 28 | 7 | 4.175 s |

All venues finished in 6.209 s. Adding 1 USDT to both XT wallet reads
kept the two replies consistent with each other. The writer still refused
XT, while the other six returned unchanged execution digests. The second
pass took 6.174 s. Only then did the independent invented source post the
fills. All 200 ordered trades matched their keyed binary receipts. An
initial comparison had incorrectly read receipt map order as chronology.
The corrected verifier reads the ordered account reports, consumes each
scoped receipt exactly once and rejects leftovers.

A verified backup restored all 200 receipts. The next inspection took
6.155 s, found zero new fills and returned no send authority. The restored
owner remained on hold with no ready commands. The separate recovery runs
retained identical market and trade payloads through 14 stale-wallet races.
All 21 interrupted resume attempts retained the hold. The seven pressure
tests each exercised four private read interruptions and a supervised
case with no stale follow-up requests. Ten blocked notifications kept
the SDK queue at depth one.

### Where the time went

A separate instrumented run took 6.197 s. HTX spent 6.007 s awaiting
the SDK limiter. Planning and inspection for all seven venues used
191 ms of writer CPU across the two stages, excluding SDK parsing and
event-loop work. These times overlap. The [HTX match-history API](https://huobiapi.github.io/docs/spot/v1/en/#search-match-results)
takes one symbol and supports continuation by ID. Our conservative
reader used 29 populated pages, 29 continuation checks and five other
requests. The continuation checks are our coverage policy. Extra
workers cannot remove this wait within the same request budget.

The separate supervised paper path handled seven new fills in 71.08 ms
and a duplicate notification round in 66.45 ms. It uses scoped reads
after a proven baseline and exhaustive recovery after gaps. Automatic
reconnect took 741.06 ms and restored reconciliation took 755.53 ms with
invented responses. These measurements exclude exchange latency. The
SDK-paced inspection remains a full diagnostic. It cannot authorize
incremental settlement on a real account. Independent checks ran in
parallel processes with one writer per isolated workload.

### Backtester coverage and remaining limits

The saved P12 profile remains top 40. Rechecking seven preserved catalogues
found 389 held markets among 4,248. The P12 study used 192 of them as
sources and bought 34. The 48 MR cases bought 121. P12 bought MOG and
PEPE on XT and MR also bought SATS. Their captures lack explicit LIMIT
and GTC evidence. No live eligibility rule changed. The accompanying
`held_markets.csv` identifies each market, its reason and research use.

Two fresh-quote MR comparisons used a 93 USDT minimum. Both engines
bought one at 96. At anchor 100 the next BUY was two at 92.16 and the
aggregate SELL was three at 100.92. At anchor 102 the replacement BUY
was one at 94 and the SELL was two at 102.60. A five-minute quote gap
can still produce a difference. Python resets confirmation on stale
books while research can retain it across missing candles. The fresh
comparisons do not establish parity for sparse input. Two additional
nine-lift checks matched all 20 remaining BUY prices, the aggregate SELL
and the next SELL against the current C++ reference. Both 1,415-transaction
Python journals verified.

### Verification and open gates

The final inventory contained 3,059 distinct passing cases without skips.
It includes 2,630 live cases across 120 modules, 308 exchange, 30 native,
five boundary and 86 research cases. Of these, 43 exercise the new private
inspection and 70 run the existing C++ comparison group. The 81 C++ research
tests and five local report checks ran earlier in the same verification.
All 89 recorded C++ inputs and three outputs still matched. Ruff, formatting
and mypy passed for 174 files. Fifteen backup receipts and binary journal
prefixes verified across the ordinary, overlapping and private inspection
workloads.

An early parallel CLI failure was reproducible with two owners sharing the
sample account IDs. The original competing process was not identified.
The tests now derive their own invented accounts and passed six concurrent
CLI and replay pairs. A repeat with retained pytest directories exposed
three deliberately damaged hard links. The damage tests now remove their
own aliases and passed twice with the earlier directories retained.
Production account locks are unchanged.

The private account binding and execution gates remain closed. This work
cannot establish real subscription delivery, account mode or permissions,
history completeness, fee behavior, order acceptance or cancellation
finality. It does not simulate every downstream reducer or risk action
from a private read. The observed 48-hour run, exchange evidence and
activation approval remain outstanding. No private credentials were
accessed and no exchange or sandbox orders were sent.

Local evidence is in
`/opt/grid-runs/private-financial-20261230-fAkYvlaK/final/`.
See `inspection.bin`, `profile.bin`, `verification.log`, `crosscheck.log`,
`matrix/match.bin`, `held_markets.csv` and `evidence.bin`.
The Python implementation digest is
`34d4e78928ecc5d0ea52409a60592bb44b5457170093cbe306a33c3251c2abad`.
The C++ executable digest is
`8df0f685c4e8523734f4348f14f3c55627ab448644e51eedf05b699b22e442ea`.

## Private account updates and CPU scaling, 2026-12-30

### Where multiprocessing helps

The Python owner now reuses the spawned market pool for ranking at 200
distinct cost inputs. A cold review still needs 256 inputs to start workers.
A new ranking pool uses the CPUs in process affinity up to 32. This host
reported 32 via both `os.cpu_count()` and affinity. Smaller pools already
started for snapshot encoding are reused without resizing. Batches of at
least 200 independent calculations now divide into more work units. The
200-input case sends 34 chunks of up to six jobs. The owner validates
current opening terms, reserves each full grid in policy order and owns
the journal. Valuation of 200 positions with quote fees stays local.

The final comparison alternated the two implementations of
`MarketCalculations` on the same invented inputs. Both were warmed on
4,248 distinct P12 grid costs. The earlier pool had eight workers and
used its serial path for the smaller ranking call. The new pool had
32 workers. Times include dispatch, transfer and result assembly. They
exclude process creation, feature selection, reservations, disk and
exchange requests. Each output and the ordering of the costs matched a
serial reference. There were 30 samples per smaller case and 12 per
larger case. The host was also running eight C++ research jobs.

| Measured operation | Earlier median | Current median | Earlier p95 | Current p95 |
| --- | ---: | ---: | ---: | ---: |
| 200 distinct ranking costs | 28.45 ms | 9.51 ms | 32.49 ms | 14.38 ms |
| 200 grids with 3,600 BUY levels and fees | 29.10 ms | 26.59 ms | 44.94 ms | 38.36 ms |
| 4,248 distinct ranking costs | 118.65 ms | 92.50 ms | 157.80 ms | 107.27 ms |

In an independent sizing trial, the wider 4,248-cost task took 74.46 ms
on 16 workers and 77.11 ms on 32. With 200 jobs the same trial favored
32 workers. Grid p95 varied between the two smaller controlled experiments.
The 32-worker ceiling is a bounded choice for this workload. It does
not establish an optimum for every host. Serial quote-fee valuation
of 200 positions took about 2.2 ms. Spreading it over 32 workers took
about 4.1 ms including aggregation.

### Why the financial writer stays single

The account experiment submitted seven independent read-only checks to
warmed, spawned workers. Each received just its invented account view,
orders, bindings, funds, observations and relevant receipt digests. No worker
received a running owner, store handle, signing session or permission to
post. The check results were compared exactly with the exclusive writer.
The following medians include fresh projection and receipt lookup within
the dispatch interval. They use 13 paired iterations per cell. Startup and
journal commits are excluded.

| Seven new fills across 200 symbols | Inline | Worker round trip |
| --- | ---: | ---: |
| ProcessPoolExecutor, 7 workers | 9.66 ms | 31.58 ms |
| ProcessPoolExecutor, 32 workers | 9.25 ms | 28.31 ms |
| multiprocessing.Pool, 7 workers | 9.29 ms | 29.88 ms |
| multiprocessing.Pool, 32 workers | 10.52 ms | 32.04 ms |

A separate detached-input run measured 21.71 ms just moving the 1.56 MB
input through a 32-worker executor and returning counts. Seven independent
accounts can keep at most seven workers busy at once. Some exhaustive
checks benefited from parallelism. For example the 32-worker executor
checked the remaining 193 fills in 76.23 ms against 85.02 ms inline.
The first 3,600-order baseline instead took 60.81 ms against 57.61 ms.
The recovery benefit is small relative to private request time and does
not justify transferring every normal account update.

The shared checker now resolves market coverage once per allocation,
reuses identical validated numeric literals and skips empty cost sums.
Changed quantities and different decimal scales still use exact arithmetic.
In alternating checks of the same account rows the sum of per-venue
medians fell from 7.29 to 6.38 ms for seven scoped fills and from 65.63
to 47.19 ms for a full baseline. All 241 accepted differential cases
returned identical output. All 2,104 refusals remained refusals, including
66 with a different first error. In four whole-supervisor pairs seven
paper fills improved from 82.90 to 67.17 ms. Duplicate notifications
varied from 66.04 to 70.91 ms. The measurements include load variation.
These financial benchmarks preceded the market pool adjustment. The
financial checker and private reader files match the final build.

### Private WebSocket and account coverage

A clean inspection can retain a local notification boundary for the same
writer, journal sequence and subscribed stream generation. It stores no
financial data. Only contiguous order or execution hints can narrow the
next read. A scoped check re-reads both wallets, the orders and all trade
rows for the indicated symbols. The owner verifies the requested scope
independently, checks the durable fill prefix and validates all account
balances and locks including omitted orders. Scoped order counts describe
the returned rows. `read_symbols` is null for full inspections.

An unposted fill, pending report, unknown order, unconfirmed terminal
amount or unresolved cancellation prevents reuse. A missed hint, mixed
wallet notification, changed writer sequence, silence or half-age expiry
requires a full read. Reconnection invalidates old cursors. Passing
`full=True` explicitly requests an exhaustive check. Failed or interrupted
reads retain no cursor. The private result stays `complete=False` and
cannot acknowledge settlement, authorize orders, clear a hold or renew
the age of the preceding full observation.

Seven concurrent sessions received intercepted native WebSocket messages.
They used the pinned SDK limiter, local REST replies and separate invented
funds. A round with one new fill per venue checked 126 returned order rows
in 51 requests. Repeating the check before posting forced a full account
read of 3,600 rows in 165 requests. Both reported the same seven fills.
Only the independent invented account posted them. Both the next full
read and a subsequent scoped redelivery found zero new executions.

| Venue | Scoped requests | Full requests | Scoped time | Full time |
| --- | ---: | ---: | ---: | ---: |
| OKX | 8 | 13 | 1,094 ms | 1,361 ms |
| HTX | 8 | 36 | 438 ms | 3,383 ms |
| Gate | 8 | 8 | 434 ms | 538 ms |
| XT | 7 | 7 | 729 ms | 808 ms |
| BingX | 6 | 6 | 936 ms | 1,005 ms |
| KuCoin | 7 | 88 | 187 ms | 1,605 ms |
| Bitfinex | 7 | 7 | 4,759 ms | 4,799 ms |

The whole round took 4.761 s scoped and 4.800 s full. In the instrumented
repeat Bitfinex spent 4.725 s waiting for seven limiter grants. The pinned
SDK weights those calls at 2.7 with a 250 ms interval. The two wallets,
working orders, closed orders and trades plus the two history continuations
account for all seven calls. Bitfinex publishes [endpoint-specific REST
limits](https://docs.bitfinex.com/docs/requirements-and-limitations).
The limiter and continuation checks remain intact. A single slow venue
still sets the completion time when a caller awaits all seven.

The first long fixture used a fixed reader clock. Reproduction showed
the writer refusing an observation at 30,973 ms against its 30,000 ms
limit. The final running-clock fixture advances with monotonic time and
prepares duplicate replies before attaching the separate paper reader,
whose finite queue is consumed during posting. External sockets remained
blocked throughout. Pool import warnings came from urllib3's local IPv6
capability check. No private credentials or exchange requests were used.

### Validation and limits

The selected inventory has 3,088 distinct passes with no skips. It
comprises 2,659 live tests across 120 modules, 308 exchange, 30 native,
five boundary and 86 research tests. The 71 inspection cases cover all
seven readers, missing idle symbols, changed scope, stale and conflicting
evidence, cumulative quantities, cancellations and cursor expiry. The
70 live C++ comparison cases ran on this build. The earlier 81 C++
research cases and five report checks were retained with hashes rechecked
for 89 reference inputs and three outputs. Ruff, formatting and mypy
passed on 174 files. The parallel C++ checkout and its running jobs
were left intact.

On the final build the 200-execution test again isolated a 1 USDT XT
wallet drift and verified the ordered execution digests against durable
receipts. Restoration found zero new fills and retained the hold.
Fifteen backup receipts and matching journal prefixes verified across
inspection, ordinary replay and stale-wallet races. All 21 interrupted
resume attempts retained their holds. The binary format is unchanged.

The preserved catalogue comparison still found 389 held markets among
4,248. P12 bought 34 and the MR cases bought 121. The selected P12
configuration remains top 40. The 200-symbol stress configuration was
an invented workload. Historical fills do not override current product
and trading-rule evidence. The previously observed difference for
confirmation across stale quotes remains.

The private inspection path is read-only. Real and sandbox execution,
private account binding and deployment remain disabled. The tests do
not prove venue permissions, stream reliability, actual fee settlement,
exhaustive exchange retention or final cancellation behavior. The observed
48-hour run and activation review are outstanding.

Local evidence is in
`/opt/grid-runs/private-scoped-20261230-yg3uvYQL/`. The `final/` directory
contains the final code measurements in `applied.bin`, repeated inspection
in `scoped.bin`, the 200-fill check in `inspection.bin` and aggregate
verification in `verification.log`. The worker experiments are in
`pool_results.bin`, `rollup.bin`, `scale.bin` and `scaling/`.
The private-reader build before market scheduling changes was
`c33c1061fb5eb33b6fbd24076b39712152db1166e29ecebd8dd7a9a2b708b478`.
The final Python implementation digest is
`a05a0e658bb9b19343e202cbb02375127bcc2cc243f2ef004210275276c82aeb`.
The C++ reference executable digest is
`8df0f685c4e8523734f4348f14f3c55627ab448644e51eedf05b699b22e442ea`.

## Private account reads during active markets, 2026-12-30

### What changed

Seven mocked accounts share one Python financial writer. A separate,
in-memory sequence now identifies the last journal entry relevant to a
private inspection. A book update or a tick with the same selection epoch
and no changed allocations, commands, feature queries or fill receipts can
advance the journal without invalidating the inspection. A new owner
starts at its own journal head. The reader still checks ownership, clock,
freshness, subscriptions, stream revision, order coverage and exact balances
against current state. It reports the actual journal sequence at validation.
No inspection can post money, grant completeness or clear a hold. The
binary format and the exact sequence checks for controls are unchanged.

The gateway now lends request slots one account page at a time. A venue
waiting out its own rate limit releases the slot for other venues. In a
paused recovery a slow reader can yield before its first page without
consuming hints. The next pass requires full coverage. Running owners
retain the full roster requirement.

A priority input can interrupt a supervisor fixture poll while it waits
for venue capacity. Already admitted reads finish, earlier books are
recorded and unstarted requests stay queued. A committed withdrawal with
queued cancellations takes priority at step entry. In the one-slot
fixture, 18 OKX cancellations progressed while Bitfinex was throttled.
A separate 60-second peer throttle covered catalogue, book and history
waits. Both an entry halt and a BUY withdrawal sent all 18 healthy
cancellations. A 500 ms test account deadline left the owner on hold
until missing evidence could be recovered. Waiting for a post-cancel
account read can still delay completion of the whole step. The priority
change covers queued supervisor fixture polls. Direct feed calls and
already admitted reads retain their existing bounds.

### Parallelism measured on this host

The same inputs ran with 32 CPUs in process affinity and 32 reported
by `os.cpu_count()`. Both pools used spawn. No new worker service was
added. The existing ranking pool respects process affinity up to 32,
reuses smaller warm pools and retains the cold-start threshold of 256.
The measurements below are medians in milliseconds on a shared host.

| Work | Inline | multiprocessing.Pool | ProcessPoolExecutor |
| --- | ---: | ---: | ---: |
| 200 independent ranking costs | 29.46 | 16.65 | 17.89 |
| 4,248 independent ranking costs | 570.92 | 97.12 | 97.46 |
| Seven new fills, scoped account checks | 9.66–9.68 | 33.67 | 28.92 |
| First 3,600-order account checks | 59.37–59.46 | 67.58 | 67.62 |
| Remaining 193 fills, exhaustive checks | 96.69–98.70 | 86.27 | 84.45 |

The ranking trial rotated the method order for 30 small and 12 large
samples and checked exact costs and order. Financial checks used 13
alternating pairs for each pool with fresh detached inputs, transfer
and result collection. The inline ranges show the two paired medians.
The pool trials exclude process startup, journal commits and network
time. Exhaustive recovery sometimes benefited. Normal account changes
were faster inline. A second financial pipeline would add a second
state projection and another place to check for intervening writes.
The existing owner continues to reserve, settle and journal.

### Continuous quote replay

On the earlier build, 5,200 price updates during one full read caused
all seven inspections to fail as obsolete. On the final build, 49 of 49
inspections completed across seven rounds on OKX, HTX, Gate, XT, BingX,
KuCoin and Bitfinex. The synthetic stress setting selected 200 symbols
with 3,600 BUY orders. It leaves the saved P12 top 40 unchanged.

All 881 intervening commits contained only books, 44,050 quotes in total.
A 50-quote owner call including the durable write took 4.72 ms median and
16.23 ms p95. Every before and after journal prefix matched. Ownership,
balances and commands stayed unchanged during inspection. The seven new
executions matched independently posted paper receipts exactly once.
The scoped fill read needed 51 requests for 126 orders. Rechecking the
same unposted fills needed 165 requests for 3,600 orders.

Intercepted requests used the pinned SDK limiter. Six scoped venue
checks finished within 1.10 s. Bitfinex finished in 4.775 s, including
4.725 s waiting for request grants. Wallets, order and trade coverage
and continuation checks remain intact. An initial Bitfinex execution
can precede its fee update, and wallet availability can be absent.
See [Bitfinex trade events](https://docs.bitfinex.com/reference/ws-auth-trades)
and [wallet events](https://docs.bitfinex.com/reference/ws-auth-wallets).
Local callback counts do not prove exchange sequence continuity.

### Validation and limits

The selected inventory contained 3,109 distinct passes with zero skips.
This run executed 3,023 tests including all 2,680 live cases across 122
modules, 308 exchange, 30 native and five boundary cases. It includes 70
live C++ comparison cases. The prior 81 C++ research and five report
results were retained with the hashes of all 89 reference inputs and
three outputs rechecked. Ruff, formatting and mypy passed on 176 files.
An earlier SDK audit refused while source edits were in progress. The
entire 329-case boundary shard passed on the frozen source. A test-only
type narrowing error was corrected and its shard and static checks rerun.

The independent 200-fill replay isolated 1 USDT of wallet drift to XT.
All 200 execution receipts matched after restore with zero fresh fills.
Across three exercises, 15 backup receipts and journal prefixes verified.
All 21 interrupted resumes retained the hold. Fourteen stale wallet races
produced the same market and trade payloads as uninterrupted processing.

The saved catalogue still contains 389 held markets among 4,248. The
historical P12 run bought 34 of them and the MR cases bought 121. These
observations cannot certify current trading rules. The prior difference
in confirmation across stale quotes remains open. No C++ sources,
research configurations or datasets changed in this work.

The checks used invented accounts and intercepted SDK calls with network
sockets blocked. They establish local behavior only. Private permissions,
real account completeness, fee reports, cancellation finality and stream
gap handling still need venue evidence. No credentials were read, no
exchange requests or orders were sent and live execution stays disabled.
The observed 48-hour run and activation review remain open.

Local evidence resides under
`/opt/grid-runs/private-streams-20261230-Rrxo28xJ/final/`.
Key files include `check_traffic.log`, `ranking.bin`, `cpu-executor.log`,
`cpu-mp.log`, `verification.log` and `evidence.bin`. The parent directory
contains the earlier failure reproductions.
The Python implementation digest is
`5eb1e7379a09b3bf9c2e32d2ff7a798ae46691cf6f1a6ba8abe4164710d23980`.
The C++ reference executable digest is
`8df0f685c4e8523734f4348f14f3c55627ab448644e51eedf05b699b22e442ea`.

## Trading engine confirmation speed and catalogue recovery, 2026-12-30

**Readiness remains limited to mock trading.** All seven private account
paths ran with invented accounts and intercepted SDK responses. Real account
binding and order authorization remain disabled. No credentials, external
connections, exchange orders or deployments were used. Private stream
continuity, permissions, actual fees, history completeness and cancellation
finality still require evidence from each intended account. The observed
48-hour run and activation review remain open.

### When a market loses a numeric rule

An incomplete OKX or BingX refresh could retire an active P12 position,
cancel its single protective SELL and still report the retired symbol as
eligible. A late BUY could also trigger a SELL cancellation during the gap.

For an already verified, active product with unchanged identifiers, an
unreadable numeric limit now suspends placements. The owner withdraws BUYs,
retains the confirmed SELL and records late fills. Original rule age and the
latest loss timestamp are separate in the binary journal. Restored evidence
can permit replacement only after the old SELL is confirmed cancelled and
final fills are reconciled. An actual delisting, a newer complete omission or
a confirmed tick change with exposure still retires the market. Retirement
remains visible if the original listing reappears.

An abrupt restart exercise exposed a second failure. An older complete
catalogue could omit the symbol and cancel that SELL after recovery. The
supervisor now serializes refreshes per venue and checks the latest loss
before applying any rows or omissions. After a forced process exit, both
the original journal and a verified backup restored the same SELL and
0.00001 BTC. An overlapping older omission was rejected. A fresh omission
caused one confirmed cancellation. The OKX and BingX fixtures also cover
grids waiting for their first submission and delayed cancellation after a
second fill.

### Normal runtime on seven separately funded accounts

The MR stress fixture posted 4,400 BUYs across 200 markets and confirmed one
BUY per market. It then had 4,200 BUYs and 200 aggregate SELLs working.
All seven venue timers and the global take-profit timer were active.
Each sweep sent 200 changed, timestamped, executable quotes in four ordered
owner calls of 64, 64, 64 and 8. The measurements include the binary writes
and exclude network time, matching and setup. Both versions ran concurrently
on the same shared machine for 12 sweeps each. The p95 is the largest of
these 12 samples.

| Measure | Previous owner | Revised owner |
| --- | ---: | ---: |
| Allocation visits per sweep | 40,000 | 996 |
| Median sweep | 2,272.81 ms | 101.89 ms |
| p95 sweep | 2,521.53 ms | 192.52 ms |

The 22.3× gain came from eliminating repeated work. The first quote in a
batch values all holdings. Until the earliest expiry, later quotes revalue
the changed position and update its venue and global totals with an exact
difference. An incomplete mark or expired input forces full valuation.
Intermediate dips can interrupt confirmation. Nothing is reused across
owner calls. The single financial writer still owns all balances and orders.

Both versions returned identical per-venue funds, cycles, market rows,
working order counts and command queues. The comparison removed the
temporary account path from the keys. An extra sweep checked all eight
scope totals against a full independent recalculation after every quote.
Both raw journals verified. Additional tests cover out-of-order arrival
across symbols, repeated symbols, dips, insufficient bid depth and expiry.

A separate warm-pool trial checked exact ranking costs and ordering with
32 CPUs available. It rotated the three methods over 30 small and 12 large
samples. The table gives medians. The existing spawned pool remains in use
for independent work. A second executor would duplicate it.

| Independent ranking costs | Inline | multiprocessing.Pool | ProcessPoolExecutor |
| --- | ---: | ---: | ---: |
| 200 | 29.00 ms | 8.27 ms | 10.25 ms |
| 4,248 | 571.80 ms | 70.21 ms | 69.04 ms |

The separate 200-symbol P12 stress fixture held 3,600 BUYs. It left the
saved top-40 profile unchanged. All 49 mocked inspections finished during
45,850 quote updates. The 917 durable 50-quote calls took 3.64 ms median
and 13.02 ms p95. Reading seven new executions took 51 requests across
126 orders. The slowest venue was Bitfinex at 4.754 s, including 4.726 s
of SDK pacing. Full coverage of unposted executions took 165 requests for
3,600 orders. These are intercepted request timings. CPU parallelism cannot
remove the exchange request budget.

### What the backtester allowed

The following counts use the same 4,248 saved public market observations,
the exact P12 result `a9ec5f1be419a1daa8d8828edcba6255` and 48 MR cases.
A held market failed the present eligibility checks on that capture.
The historical B1 column counts markets with a source and permitted BUY
terms. The other 197 held markets were absent from that plan. Buy columns
count distinct markets with executions.

| Venue | Captured | Held | B1 allowed | P12 bought | MR bought |
| --- | ---: | ---: | ---: | ---: | ---: |
| OKX | 485 | 192 | 167 | 20 | 100 |
| HTX | 593 | 0 | 0 | 0 | 0 |
| Gate | 1,497 | 19 | 17 | 12 | 17 |
| XT | 289 | 170 | 3 | 2 | 3 |
| BingX | 500 | 0 | 0 | 0 | 0 |
| KuCoin | 817 | 0 | 0 | 0 | 0 |
| Bitfinex | 67 | 8 | 5 | 0 | 1 |
| **Total** | **4,248** | **389** | **192** | **34** | **121** |

All 34 markets bought by P12 are among the 121 bought by MR. Historical
availability cannot certify current instruments. OKX includes stock
categories and scheduled delistings. Gate includes scheduled delistings and
ambiguous pairs. Bitfinex includes securities. On XT the saved responses for
MOG, PEPE and SATS specify a 5 USDT minimum and respective base minimums of
100, 10 and 1,000. Their LIMIT and GTC permissions were blank. Of the 170
held XT records, 155 first failed permission checks, nine lacked both
minimums and six had stock or ambiguous product evidence. Reprocessing
changed 15 explanations and zero numeric rules or eligibility decisions.
The accompanying CSV lists each affected product and its historical counts.

### C++ comparison and quote freshness

A fresh executable trial used 5,000 USDT and a 93 USDT minimum. With
continuous one-minute observations, both engines bought one unit at 96,
one at 94 and sold two at 102.60. Removing minutes 3 through 6 exposed a
policy difference. C++ carried the historical quote and produced the same
trades. Python restarted confirmation at minute 7, retained the lower BUY at
92.16 for two units and sold three at 100.92. Both Python journals verified.
This is a known difference when replaying sparse inputs. The live owner
requires fresh executable evidence. The C++ carry policy, research artifacts
and datasets were unchanged.

A quote also cannot bridge an expired required price reference. Tests at the
last valid millisecond preserve confirmation. One millisecond later they
restart the grid lift, venue and global timers, including at the Gate UTC
minute boundary. The two existing C++ anchor comparisons also matched the
remaining 20 BUY levels and aggregate SELL prices.

### Local checks and evidence

All 3,041 tests rerun on this revision passed. They include 2,698 live
cases across 123 modules, 308 exchange, 30 native and five boundary cases.
The live tests include 70 C++ comparisons. Rechecking all 89 reference
inputs and three outputs retained the prior 81 research and five report
results, giving 3,127 distinct cases with zero skips. Ruff, formatting and
mypy passed on 177 files. The first static run found two typing problems.
Both were corrected before rerunning the suite.

The 200-fill replay recovered the exact ordered receipts with no duplicate
posting. All 15 backup receipts and corresponding journal prefixes verified
across three exercises. Injecting a 1 USDT wallet discrepancy isolated the
refusal to XT. Fourteen races with stale wallet responses preserved the same
trades and all 21 interrupted resumes kept the hold. In a separate full
account profile the first read took 6.20 s, including 6.01 s of HTX pacing.
The sum of measured writer CPU times was 156 ms.

The local evidence directory is
`/opt/grid-runs/confirmation-20261230-gOSgrXvL/verified/`.
It includes `verification.log`, `paired.bin`, `ranking.bin`,
`check_traffic.log`, `scoped.bin`, `held_current.csv` and `held_current.bin`.
The parent directory contains the benchmark inputs, both before and after
journals, and the gap and restart exercises.
The Python implementation digest is
`854edf49575c75d067c4c7d83d77ff00f2f990bf866c5673fc13f1ec56b32504`.
The pinned C++ executable digest is
`8df0f685c4e8523734f4348f14f3c55627ab448644e51eedf05b699b22e442ea`.

## Trading engine private reconciliation during account changes, 2026-12-30

**Mock trading only.** The seven venue adapters used intercepted WebSocket
frames, SDK calls and HTTP responses. Each venue had an independent invented
account. The private inspection cannot settle a fill, release a hold, change
orders or certify that exchange history is complete. Funding, reservation,
live authorizations and the raw binary journal format are unchanged.

### Reconciliation during a fill

In a 200-symbol test with 3,600 BUYs, a second WebSocket notification
arrived while each venue's first wallet response was being read. The prior
version discarded every observation and needed an exhaustive follow-up for
each venue. The private reader now uses the existing bounded restart logic.
It remembers which symbols changed and discards all interrupted wallet,
order and trade rows. It rereads each affected symbol between two fresh
wallet observations. It charges every page attempt, including discarded
pages, to the original request budget. The deadline stays fixed.

Only a prior clean inspection with a contiguous notification history can
use this path. A missing hint, a wallet update or a change affecting the
entire roster requires full coverage. A disconnect, expired evidence,
budget exhaustion or a third interruption stops the attempt. A subsequent
inspection must obtain full evidence. An unposted execution also requires
a full recheck. No order submission or cancellation is retried.

| Seven simultaneous interrupted inspections | Before | After |
| --- | ---: | ---: |
| First attempts refused | 7 | 0 |
| Intercepted requests including recovery | 172 | 58 |
| Returned order rows checked | 3,600 | 126 |
| Newly observed executions | 7 | 7 |
| Slowest completion | 5.49 s | 5.43 s |
| HTX | 3.42 s | 0.44 s |
| KuCoin | 1.59 s | 0.21 s |

This was one paired replay using CCXT's real limiter on a shared host.
The checks left the writer and journal unchanged. All seven execution
digests subsequently matched the independent paper writer's binary fill
receipts. Bitfinex needed eight requests in both runs. Even a short history
page needs continuation evidence. The engine kept both wallet checks,
the continuation requests and venue pacing.

### Stalls and disconnects

The reader checks HTTP status and Retry-After before interrupting an obsolete
account response. It closes and joins the pending body read before releasing
the transport lock. Mutation responses stay on their original path. A
response still waiting for HTTP headers retains its existing timeout.

In 14 trials with an artificial 350 ms body stall, each venue received one
notification before the first byte and another in a separate mid-body test.
Median time from notification to rejecting the stale read fell from
351.97 ms to 0.26 ms. The slowest revised rejection took 0.33 ms or less.
These are local cancellation times. Obtaining fresh evidence still takes
additional requests.

Separately, a private stream loss now wakes paper recovery while it waits
for the first venue slot or a later symbol page. An immediate reconnect
also invalidates any wait from the preceding connection. With a two-second
simulated throttle and a 350 ms gateway timeout, those two stream-loss
cases reached the hold in 1.2 and 1.3 ms, down from 326.8 and 328.1 ms.
A 65-notification burst did not spend a request ahead of Retry-After.

### Runtime and C++ checks

All 49 inspections finished during 49,050 price changes. The 981 durable
50-quote calls took 2.85 ms median and 7.04 ms p95. In the ordinary
seven-fill round, Bitfinex spent 4.725 s of 4.749 s waiting for SDK grants.
The account total includes the slowest venue. Faster ranking cannot shorten
that required wait.

With 32 CPUs in affinity, warm multiprocessing took 4.83 ms median for
200 independent ranking costs and 49.44 ms for 4,248. Inline took
28.31 ms and 563.38 ms. A warm ProcessPoolExecutor took 6.88 ms and
49.84 ms. The trials rotated method order and matched all exact outputs.
The existing bounded pool remains in use alongside one financial owner.

The saved seven-venue catalogue comparison reproduced all 389 held markets
out of 4,248. Historical P12 bought 34 of them and the MR cases bought 121.
The same evidence and CSV hashes were checked again. Historical buys
confer no current trading permission.

A fresh Gate fixture exposed a precision limit in C++ comparisons. With
price tick 0.0001 and a 92.1647 USDT minimum, decimal 100.0051 is stored in
historical float32 candles as 100.005096435546875. The second BUY in C++
was two units at 92.1646. With the exact decimal book Python bought one
unit at 92.1647. Replaying the decoded price in Python matched all three
C++ orders. The exactly representable 100.5 control also matched. The three
Python journals verified. Live calculations retain exact book prices.
The separate sparse-quote policy difference and unsupported half-per-venue
research profiles remain. This work did not change the parallel research
runs, C++ code, configurations, calendar inputs or datasets.

### Configuration and readiness limits

The loader rechecked the 96 proposed BUY-only scenarios and 96 variants
derived with the C++ study's open-grid lift setting. It correctly rejected
all unmodified rows with study funding. For this diagnostic only, copies
used independent invented funding, 30-day USDT listings and fresh portfolio
valuation, with the candle-only minimum wick assumption removed. In each
group 64 of 96 passed the configuration checks. These are loader results.
The remaining 32 cover F02, F04, F15, F16 and F21 through F24. The half per
venue policy can choose the same underlying asset on multiple venues. It
requires different ranking and ownership rules. The loader still rejects
those options explicitly. The original P12 top-40 configuration is unchanged.

There was no private access, credential discovery, exchange order, sandbox
request or deployment. Real streams, account history coverage, actual fees,
order ownership, cancellation finality, permissions and rate limits still
need account-specific validation. Live execution, the observed 48-hour
run and signoff for an initial venue remain separate gates.

### Repeated financial work and recovery

Three paired, separately spawned trials used 200 symbols per build. The
median first set of seven paper fills took 74.38 ms before and 68.18 ms
after. Across 75 subsequent duplicate rounds per build, median time was
65.41 ms before and 58.99 ms after. The respective p95 values were
111.84 and 94.71 ms. These tests ran on a shared host with variable load.
There was no observed median slowdown. All six runs matched the order
counts, owned quantities in the fixture and request counts by phase, and
each restored all 200 identical fill records from its own backup.

An independent full-account check isolated a 1 USDT discrepancy to XT.
All 200 ordered receipts matched the restored state without reposting.
Fifteen verified backup receipts matched the journal prefixes across
three exercises. All 21 interrupted resumes retained their holds. Fourteen
wallet races preserved the same trade payloads.

The first verification pass detected a reporting defect. A gap before the
first page reported the preceding read's request count. The counter now
resets before pacing a new read and preserves the cost of a partial read
or restart. The corrected replay reported zero requests on each venue for
the gap. All selected tests and workload checks ran again after this fix.

### Reproducibility

Local validation ran 3,071 distinct tests with no skips, including all
2,728 live tests across 123 modules, 308 exchange, 30 native and five
boundary tests. The live suite includes 70 compiled C++ comparisons.
Rechecking 89 input hashes and three output hashes retained 86 previous
research and report results, giving 3,157 distinct checks in the combined
inventory. Ruff, formatting and mypy passed on 177 files. Independent
shards ran with `xargs -P6` and the venue replays with `xargs -P7`.

Python 3.13.18, CCXT 4.5.91 and aiohttp 3.14.5 were used locally.
The worktree has uncommitted files. Its Git base is
`c8a5cd5966583772b051167e9b15b4701b2edc60`. The source digest identifies
the tested runtime. No schema migration is required. The archive includes
the changes relative to the preceding working copy and the regression
tests. Revert those changes together with trading disabled and revalidate
account state before any restart.

Local evidence resides under
`/opt/grid-runs/private-continuity-20261230-B5eJZ9ld/verified/`.
See `continuity.bin`, `check_repeats.log`, `check_traffic.log`,
`policies.bin`, `verification.log` and `evidence.bin`.
The Python implementation digest is
`c57f5b4e42020e08a73503312f7dc3c5198c6352457bf26b4ffbe2b514cef120`.
The C++ executable digest is
`8df0f685c4e8523734f4348f14f3c55627ab448644e51eedf05b699b22e442ea`.

## Trading engine command capacity and reconciliation latency, 2026-12-30

**Offline only.** C++ profiles and research runs are deferred. The Python
tests used seven separately funded invented accounts, intercepted CCXT and
native exchange messages, and binary journals. No credentials, exchange
connections, real or sandbox orders, deployments or activation were used.

### Reserving enough command slots

With a 19-command limit and two 18-BUY grids the old owner created 36
commands in memory and failed before committing. Even one 18-BUY grid can
need 19 concurrent cancellations after a partial fill creates inventory.

The owner now checks the entire ladder before committing any BUY. Each
nonterminal BUY keeps one command slot. Each exposed market keeps one
additional slot for its aggregate SELL or its cancellation. Acknowledgement,
an unknown outcome or a pending cancellation retains capacity. An unsent
local withdrawal, a confirmed full fill or a final reconciled cancellation
releases it. An unfunded or capacity-limited grid waits intact. The status
for insufficient slots is `waiting for complete grid command capacity`.

The count is rebuilt from durable orders on reopen. Full fills retire
obsolete pending commands in the same binary commit as the execution.
The final queue bound is checked after an observation can exchange a
placement for a cancellation. The owner still controls all financial
changes. There is no new file format or configuration field. The runtime
digest changes, so existing version-bound journals still require their
matching owner. Preserve that build and its journals for recovery.

### Tight capacity and failure recovery

At 3,799 slots, 199 grids entered and one waited. The waiting market spent
no money. After backup and restore, all 3,582 BUYs remained active. A full
BUY execution freed the last slot. The engine placed its aggregate SELL
and admitted all 18 BUYs for the waiting symbol. After the other 199 fills,
the account set held 3,400 BUYs and 200 SELLs. The halt committed 3,600
cancellations in 214 ms and the mocked withdrawals finished in 1.48 s.
All 200 positions remained recorded. Cancelling orders does not liquidate
inventory.

Independent replay checked every transaction in three journal images.
The continuing branch contained 7,400 distinct commands, each attempted
once. It peaked at 3,600 pending commands. The saved copies matched the
verified backups at sequences 632 and 652. The original branch continued
with a backup entry, a pause and another backup entry after sequence 632.
The recovery branch continued with reconciliation. The check compares the
exact byte prefix covered by each receipt.

The first harness checks assumed the supervisor was still on recovery
hold after synchronizing and that mock call counters survived restart.
The corrected test checks the hold on the raw owner, confirms all seven
venue reconciliations before explicit resume, and counts calls on each
side of the restart against the complete order history.

### Normal runtime measurements

The bounded encoder cache grew from 1,024 to 8,192 entries. Only immutable
wire strings of up to 128 characters qualify. Short strings in ordinary
lists avoid recursive dispatch. All 61 sampled binary records, totaling
19,492,599 bytes, matched the original encoder. Fixed-tick notional and
spread checks now compare exact ratios without constructing temporary
fractions. Both checks matched the old arithmetic on 32,000 generated cases.

| Local median | Earlier build | Revised build |
| --- | ---: | ---: |
| Encode one 3,593-client reconciliation record | 3.44 ms | 0.89 ms |
| 18,000 fixed-tick order checks | 40.93 ms | 23.86 ms |
| 10,800 spread checks | 22.17 ms | 3.67 ms |
| Duplicate update with only the encoder alternated, 60 per side | 51.11 ms | 48.11 ms |
| Whole build, 100 duplicate updates per side | 50.92 ms | 48.83 ms |
| Whole build, 193 additional fills | 707.93 ms | 672.37 ms |

The whole-build comparison ran four concurrent pairs with eight CPUs per
build and swapped CPU assignments. Duplicate p95 increased from 51.70
to 55.72 ms. Initial submission of 3,600 mock BUYs took 2.82 s before
and 2.88 s after. The first seven fills took 56.61 and 56.31 ms. A separate
sequential series on the shared host measured 51.77 and 53.43 ms median
for 75 duplicates per build. The encoder improvement is reproducible.
Whole-system latency varies, and these results do not establish a general
speedup or a tail latency guarantee.

In a longer two-pair check with CPU assignments swapped and time measured
inside GC callbacks and file synchronization calls, 250 duplicates per
build took 51.37 and 48.50 ms median, with p95 of 53.12 and 52.06 ms.
Revised median process CPU was 47.92 ms and median file sync was 0.83 ms.
The largest measured GC pause total in a revised step was 0.58 ms. These
observations do not justify changing garbage collection or durability.

With 32 CPUs available, the existing warm multiprocessing pool computed
200 exact ranking costs in 4.05 ms median and 4,248 in 44.94 ms. The inline
medians were 28.46 and 562.57 ms. A warm ProcessPoolExecutor took 5.95 and
38.95 ms. All outputs matched. Keep one bounded pool for independent work
and a single writer. These timings cover cost calculations only.

### Reconciliation and readiness

All 49 intercepted private inspections completed while the writer accepted
48,200 quote updates. A durable batch of 50 quotes took 2.85 ms median
and 8.49 ms p95. The interrupted seven-venue inspection checked 126 orders
in 58 intercepted requests. Bitfinex took 5.42 s. In the full-account
trial HTX spent 6.01 s of 6.17 s in the SDK limiter. The account checks
isolated a 1 USDT discrepancy to XT. The 14 wallet races preserved all
200 execution records and 21 interrupted resumes stayed halted. Fifteen
backup receipts matched their binary journal prefixes across three
independent exercises, in addition to the two tight-capacity restores.

Private read evidence still cannot certify complete history or authorize
orders. Actual account identities, stream continuity, fees, order and
cancellation behavior, permission and rate-limit evidence, an observed
48-hour run and signoff for an initial venue remain open. A simulated
halt across 3,600 orders does not establish exchange cancellation speed.

The local Python suite passed 2,765 distinct checks without skips across
the selected modules, including 2,452 live, 308 exchange and five boundary
tests. Fourteen modules tied to C++ comparison or research were left out.
Ruff, formatting and mypy passed on 178 files. The test shards ran with
`xargs -P6` and the independent venue replays with `xargs -P7`.
The working tree includes uncommitted changes. The evidence bundle contains
the patch relative to the preceding Python working copy and the tests.

Python implementation digest
`07a212188acdd0ed91925b85b5846ee6c45767d76a2ddbc569a6ca73acb68508`.
Local evidence is under
`/opt/grid-runs/venue-half-20261230-HTvIr202/verified/`.
See `check_capacity.log`, `verification.log`, `exact.log`,
`check_traffic.log`, `../paired/run.log` and `../latency/run.log`.

## Trading engine performance with closed orders, 2026-12-30

**The Python owner is still limited to offline testing.** The seven invented
accounts used separate balances on OKX, HTX, Gate, XT, BingX, KuCoin and
Bitfinex. CCXT requests and native responses were intercepted locally.
No credentials, private access, live or sandbox orders, public probes,
deployment or hosted CI were used. C++ profiles and research runs remain
deferred. This change makes no new claim of backtest parity or eligibility.

### What changed

The owner now tracks the first order that could still change in each
allocation. It advances only after a durable commit and rebuilds the
position after journal replay. A partial, an uncertain order, a pending
cancel or a missing final binding stops advancement. Bitfinex also needs
its final status timestamp after an attempted order. A later order filling
first cannot conceal an earlier one. Dense order IDs use a checked direct
lookup, with a scan for sparse trial grids.

An allocation snapshot can reuse the already committed, final orders and
bindings. The writer compares the remaining orders and bindings, retaining
the original raw binary records and full reconciliation history. No balances,
reserves or prices are cached. No files are pruned or migrated. Restart
still binds the journal to its owner implementation and configuration.
Keep each older owner with its own journal and backups.

The grid previously checked concurrent open capacity separately from
lifetime history. A full ladder could use the last record needed by the
first aggregate SELL. Grid admission now leaves one such record and counts
old BUYs even when a trial replacement omits them. An acknowledged SELL
stays working if a discretionary replacement or portfolio takeover cannot
record a successor. Emergency withdrawals and exit deadlines still apply.
The supervisor reports `order_history_full`. This check reserves one future
SELL. Additional fills can leave inventory beyond an existing SELL at the
limit, and an unsubmitted stale SELL still cannot be sent. Safe history
rollover remains open. The 20,000 order records per allocation and separate
20,000 orders per simulated account remain unchanged.

### Seven-venue measurements

The 200-market owner created 43,200 historical BUY records through 12
rounds of local withdrawal before submission. It then submitted 3,600
working BUYs to mock accounts. One BUY per market filled and 200 aggregate
SELLs opened. After the halt, the verified restart recovered 47,000 terminal
orders, 200 fills, matching balances and no working orders. No historical
withdrawal is counted as an exchange cancellation.

| Operation | Previous owner | Revised owner | Revised with no old orders |
| --- | ---: | ---: | ---: |
| Quiet step | 269.42 ms | 18.88 ms | 18.34 ms |
| One book and step | 191.27 ms | 19.99 ms | 19.01 ms |
| All 200 books and step | 185.39 ms | 31.85 ms | 31.16 ms |
| Step with inventory | 143.80 ms | 27.01 ms | 26.67 ms |
| All books and step with inventory | 154.60 ms | 40.97 ms | 39.77 ms |
| Submit and acknowledge 3,600 BUYs | 5.39 s | 3.01 s | 2.70 s |
| Record 200 fills and place 200 SELLs | 2.33 s | 1.18 s | 0.49 s |
| Commit emergency cancellation requests | 525 ms | 272 ms | 189 ms |
| Finish 3,600 mock cancellations | 5.20 s | 2.10 s | 1.26 s |

Step results are medians of 20 samples after two warmups. The remaining
rows are single events. Both matched trials used CPUs 12–19, fast mock
request limits and a ten-minute periodic backup interval to keep full
copies outside the measured batch. Startup and shutdown backups remained
enabled. An earlier baseline measured 168.14 ms per quiet step and crossed
a periodic backup during cancellation. Timing varies on this shared host.
Full verification and reopen took 6.39 s and 47.32 s on the revised long
history. Startup performance was outside the optimization target.

A separate 14-market run with 630 prior orders each reduced terminal checks
on an unchanged tick from 17,920 to 266. Its median fell from 21.83 ms to
1.96 ms. The existing 32-process pool computed 200 independent ranking
costs in 4.22 ms median and 4,248 in 44.94 ms. Inline times were 28.33 and
564.57 ms. A warm ProcessPoolExecutor took 6.60 and 39.80 ms. Exact results
matched. The single owner retains financial authority and durable writes.

### Verification and remaining gates

Full reconstruction matched all 333 allocation images and the encoded
allocation changes in 177 commits, including versions 3 and 4. Three
separate restart exercises verified 15 backup receipts against journal
prefixes. Two additional capacity restores checked command ownership.
Fourteen wallet races preserved the same 200 trades. All 21 interrupted
resumes stayed halted. The injected XT balance discrepancy was isolated.

During 49 mock account inspections the writer persisted 49,600 book
updates in groups of 50. Median batch time was 2.58 ms and p95 was
6.45 ms. A separate full inspection took 6.16 s, including 6.01 s in
HTX's SDK limiter. The interrupted inspection took 5.42 s on Bitfinex.
Rate limits remain enforced. Real private stream continuity, history
coverage, balances, actual trading permissions, fees, order finality, the
observed 48-hour run and initial venue signoff remain unverified.

Local checks passed for 2,775 distinct tests across 112 Python live modules
and the exchange and boundary suites. These comprise 2,462 live, 308
exchange and five boundary tests. Fourteen C++ comparison or research
modules were deferred. Ruff, formatting and mypy passed on 180 files.
The test shards ran with `xargs -P6` and venue replays with `xargs -P7`.

Python implementation digest
`322fbee3214b1ff726209501bd1322ae6f661eed4458af8ebcd5f709cf96302f`.
Local results are under `/opt/grid-runs/working-orders-20261230-W7vgDEBi/`.
See `probe/revised.log` for the matched columns `stableprior`, `revision`
and `revempty`. The `final` column holds an intermediate build. See
`verified/verification.log`, `verified/compare_wire.log`,
`verified/check_capacity.log` and `verified/check_traffic.log` for checks.
The patch is relative to the preceding uncommitted Python working copy.

## Trading engine venue history and recovery · 2026-12-30

**Keep real trading disabled.** Two failures in the Python paper engine
could interrupt an otherwise valid run. A venue could run out of order
records midway through a grid. A large, valid paper account could exceed
the binary record limit before reaching its order or execution count limit.
Both cases now have offline regression coverage. C++ profiles remain
deferred. No credentials, exchange connections, real or sandbox orders,
deployment or hosted CI were used.

### Grid admission and recovery

Before a grid can start, the owner now checks room for the entire BUY
ladder and one future aggregate SELL within that venue's 20,000 retained
orders. The existing per-allocation limit also applies. A queued order
uses a slot. Withdrawing it before any attempt frees the simulated venue
slot and retains the local record. An attempted, uncertain or canceled
order stays charged. Replay rebuilds the counters from durable bindings.
A completed or externally canceled SELL cannot take a peer's reserved
slot on a late fill. A replacement still needs capacity and confirmed
cancellation. Emergency cancellation remains available.

The tests vary the account bound across 18, 19, 37 and 38 records for
two 18-BUY grids. They check zero, one, one and two whole grids,
respectively, then restore the backup and check the SELLs. A separate
test fills OKX's available grid capacity and confirms XT can still place
and cancel independently. All money and writes remain with one owner.

The binary encoding stayed unchanged. Only structured paper histories
can use up to 64 MiB per account and 256 MiB in aggregate. Ordinary
journal frames, control messages and individual SDK payloads keep the
16 MiB bound. Mixed SDK envelopes keep the 128 MiB total. A rejected
write leaves the previously published account image intact. Retain the
matching owner version and configuration for each older journal.

| Paper account exercise | Previous build | Current build |
| --- | --- | --- |
| 20,000 orders, 60,000 fills | Digest, save and delivery refused | 20,362,674 bytes saved and verified |
| 20,000 orders, 100,000 fills | Same refusals | 30,096,629 bytes saved and verified |
| Interrupted large read | | No delivery after 1,025 mock calls. A fresh process reread the file and completed in two slices and 1,202 calls. |

The large fixture used 200 symbols and three or five partial fills per
order. A separate serialization test copied the larger history to seven
distinct account IDs. The two 210,675,283-byte snapshots matched
byte for byte. Readback matched all rows and the digest. The 206,405,649-byte
account delivery matched all seven hashes. Peak process memory was about
2.68 GiB. These tests exercise storage and account delivery. The financial
journal and backup tests below used separate supervised trading runs.

### Runtime measurements

The owner skips already final orders during fill preflight and reporting,
reuses exact bounded quantity comparisons for final cancellation amounts
and avoids recursive calls for plain text and integer fields during
snapshot copying. No new pool handles account decisions. The existing
32-process pool took 3.71 ms median for 200 independent ranking costs
and 47.42 ms for 4,248. Inline took 28.69 and 567.78 ms, and a warm
ProcessPoolExecutor took 6.06 and 41.29 ms. All results matched exactly.

Each stress run used 200 symbols across seven separately funded mock
accounts, 43,200 locally withdrawn orders, 3,600 working BUYs and one
fill per symbol. Both builds ran together with swapped CPU sets on the
second trial. The table averages the two medians of 20 samples after
two warmups for steps and two single observations for batch events.
The request limits were accelerated for this workload.

| Supervised workload | Previous | Current |
| --- | ---: | ---: |
| Quiet step | 18.85 ms | 19.01 ms |
| Refresh all 200 books and step | 31.88 ms | 31.80 ms |
| Quiet step holding inventory | 26.99 ms | 27.03 ms |
| Refresh all books while holding inventory | 39.96 ms | 40.16 ms |
| Place 3,600 BUYs | 3.04 s | 2.87 s |
| Process 200 fills and place 200 aggregate SELLs | 1.04 s | 0.90 s |
| Commit emergency halt | 240 ms | 233 ms |
| Complete 3,600 mock cancellations | 1.86 s | 1.71 s |

Quiet performance was essentially flat. Batch timings varied across CPU
sets. In the separate full reopen run, the quiet median increased from
18.88 to 20.82 ms and placement took 3.41 s. That run verified the journal
in 5.92 s and reopened halted with the same funds in 44.56 s.

A second workload exercised 28 trading cycles on 14 markets with 7,056
submissions, 6,272 cancellations and 784 fills per run. The first comparison
slowed from 2.20 to 2.36 s per late two-cycle block. With swapped CPU
sets, the mean of the two late medians fell from 2.12 to 2.06 s.
Snapshot copying fell from 209 to 173 ms. Each late block still encoded
64,260 order rows and 7,014 trade rows across ten saves. Repeated full
history serialization remains expensive. These figures are local samples,
with no guaranteed exchange latency.

### Independent checks and remaining gates

* 2,784 distinct tests passed without skips across 113 Python live modules
  (2,471 tests), 308 exchange tests and five boundary tests. Fourteen
  comparison or research modules were deferred. Ruff, formatting and
  mypy passed on 181 files. Test shards used xargs -P6 and venue replays
  used xargs -P7.
* Reconstruction matched 333 allocation images in 177 commits. Three
  recovery exercises verified 15 backup receipts against journal prefixes.
  Two additional capacity restores checked command ownership. Fourteen
  stale wallet races preserved the same 200 fills, 21 interrupted resumes
  stayed halted and an injected balance discrepancy was isolated to XT.
* With intercepted replies and SDK pacing, a full inspection used 245
  requests in 6.15 s, including 6.01 s of HTX limiter waits. During 49
  venue inspections, 1,007 independently verified quote batches persisted
  50,350 updates. Median time per 50 quotes was 2.45 ms and p95 was 4.04 ms.
  The rate limits remain in force.

The history limits are finite. A full venue waits and reports
`order_history_full`. More fills can need additional SELL capacity after
the reserved row has been spent. Safe rollover of order and fill history
remains open. Live permissions, actual account coverage, private stream
continuity, fees, finality, venue signoff and the observed 48-hour run
remain unverified for OKX, HTX, Gate, XT, BingX, KuCoin and Bitfinex.

Python implementation digest
`bf187983dffccefe954e8abd91171b2ec660716166e483dbfc5254f7448be2bd`.
The baseline was the preceding uncommitted Python working copy
`322fbee3214b1ff726209501bd1322ae6f661eed4458af8ebcd5f709cf96302f`.
Evidence is under `/opt/grid-runs/venue-history-20261230-08BE29Uj/`.
See `size/` for account reloads, `cycles/comparison.log`,
`probe/matched.log`, `probe/result.log`, `verified/verification.log` and
`verified/check_traffic.log`. The compact archive contains the relative
patch, test reports, drivers, timing records and checksums. Large mock
journal files remain local.

## Trading engine paper account serialization · 2026-12-30

**Trading stays disabled.** This change speeds up saving independent
paper account histories and fixes two stale cache cases. It leaves the
Python financial owner, order admission, exchange request limits, journal
format and cancellation rules in place. No private credentials, connections
to exchanges, real or sandbox orders, deployment or hosted CI were used.
C++ profile comparisons remain deferred.

### What the owner saves

An order or execution that matches the previous publication can reuse
its canonical GRID bytes. Before yielding, the owner captures each row in
strict MessagePack using the existing dependency. These in-memory packets
let the owner compare the entire record, including nested fee values and
numeric types, and send only unseen rows to the encoder. Large independent
jobs can use the existing bounded process pool. Small changes avoid worker
dispatch. A single writer publishes a complete binary image with sorted
order IDs, execution order and digest. Failed publication leaves the
previous cache active. A changed run or account, a backward financial
revision or an unsupported value takes a fresh path. The cache retains
only the last published generation. It gives no financial authority.

The old cache trusted the financial revision alone. A direct fault injected
into an old fee could be lost on a subsequent book update. A small record
with incomplete fields could also enter the larger snapshot envelope
through cached bytes and fail on reload. Exact row comparison and the same
history shape and count checks now cover these paths. A supervisor save
still requires a revision change. This work checks actual contents on
publication and does not monitor arbitrary writes to idle Python objects.

### Matched local measurements

Both builds ran with the CPU sets swapped in a second paired trial. For
each build the table averages the two trial medians. The 200-symbol
publication test used 3,600 orders and 24 samples per update type.
Each of the four runs wrote 73 snapshots with identical combined SHA-256.
The independent 14-symbol workload ran 28 cycles per trial with 7,056
submissions, 6,272 cancellations and 784 fills. Late timings cover the
last three two-cycle blocks in each trial.

| Work measured | Previous | Current |
| --- | ---: | ---: |
| Publish after fills on seven venues | 32.86 ms | 10.59 ms |
| Publish after one fill | 7.97 ms | 7.42 ms |
| Publish a quote-only account image | 4.12 ms | 6.88 ms |
| Encode history rows per late two-cycle block | 71,274 | 1,064 |
| Save ten snapshots in that block | 552 ms | 248 ms |
| Entire late two-cycle block | 1.99 s | 1.54 s |

The full block improved by 22.6%. Its ten publications still wrote
19,488,756 bytes. Checking exact contents on quote-only publications cost
an additional 2.76 ms. Under the 200-symbol supervised workload the quiet
median was 19.03 ms versus 19.01 ms previously. Refreshing all 200 books
and stepping took 32.17 ms versus 32.12 ms. Those step medians use 20
samples after two warmups. They include 43,200 previous local withdrawals.
Two single observations per build averaged 867 ms to settle 200 fills
and post 200 aggregate SELLs, previously 906 ms. Completing 3,600 mock
cancellations averaged 1.64 s, previously 1.70 s. The request settings
for these trading workloads were accelerated. Small timing changes can
reflect load variation on this shared host.

A separate warm pool of 32 processes computed 200 independent ranking
costs in 4.42 ms and 4,248 in 41.58 ms. Inline times were 28.47 and
560.97 ms. A warm ProcessPoolExecutor took 5.82 and 41.62 ms. Results
were exact in each case. With normal SDK pacing and intercepted replies,
a full account inspection took 6.13 s including 6.01 s of HTX limiter
waits. During seven rounds of seven venue inspections, 50,100 quote
updates committed in batches of 50 at 2.53 ms median and 5.30 ms p95.

### Recovery and verification

* A separate seven-account supervised replay compared all 53 publications
  with complete independent encodings. It included delayed cancellation,
  a partial SELL fill during cancellation, confirmed replacement, restart
  and emergency withdrawal. A randomized run matched 320 more images and
  rejected 20 invalid writes without advancing the cache or replacing
  the last good file.
* A fresh process repeated interrupted recovery of 20,000 orders and
  100,000 executions. The first 1,025 mock calls produced no delivery.
  Recovery finished in two slices and 1,202 calls. Seven copies with
  distinct account IDs produced a 210,675,283-byte image twice with
  identical bytes, restored rows and digest. The 206,405,649-byte
  delivery matched all hashes. Peak process RSS in that serialization
  drill was 3.16 GiB, up from 2.68 GiB in the previous run. The drill
  exercises account serialization separately from financial posting.
* Full reconstruction matched 333 allocation images across 177 commits.
  Three recovery exercises checked 15 backup receipts against journal
  prefixes. Two additional capacity restores preserved command ownership.
  Fourteen stale wallet races preserved all 200 fill payloads, 21
  interrupted resumes stayed halted and an injected XT discrepancy
  remained isolated.
* The first isolated source copy omitted the reviewed asset registry.
  All 33 affected cases passed in the same copy after restoring just that
  file. The working tree passed 2,786 distinct tests with zero skips,
  including 2,473 live tests across 113 modules, 308 exchange tests and
  five boundary tests. Fourteen C++ comparison or research modules were
  deferred. Ruff, formatting and mypy passed for 181 files.

The 20,000-order and 100,000-execution paper limits remain finite.
History rollover, actual account permissions, private stream continuity,
execution coverage, fee and cancellation evidence, venue signoff and the
observed 48-hour run remain open. The seven mock venues were OKX, HTX,
Gate, XT, BingX, KuCoin and Bitfinex. Keep each journal and backup with
its matching implementation and configuration.

Python implementation digest
`76e81f00e25b69d04f75ff1a25360a48b4ad487c47e34fbdedda2bb8383210de`.
The patch is relative to the preceding uncommitted working copy
`bf187983dffccefe954e8abd91171b2ec660716166e483dbfc5254f7448be2bd`.
Local evidence is under `/opt/grid-runs/paper-serialization-20261230-TyO6qyu6/`.
See `check/comparisons.log`, `cycles/comparison.log`, `probe/matched.log`,
`size/seven.log`, `verified/verification.log` and `verified/registry.log`.
The compact archive contains drivers, reports, test records, the patch
and checksums. Large synthetic journals remain local.

## Trading engine paper history rollover · 2026-12-30

**Live execution remains disabled.** This update handles finite history in
the Python supervisor for invented accounts. It makes no change to C++
profiles or live market eligibility. All exchange interactions in these
checks used local fixtures. No credentials, network probes, sandbox or
real orders, deployment or hosted CI were used.

### Operator procedure

If a grid is waiting for order history capacity, reconcile the paper venue
and stop the supervisor. Check available storage first. Each operation
adds a full journal backup, a full pre-change account image and temporarily
a second account image. Use the same build, configuration, state and
workspace as the paper run. Run once for the target venue.

```sh
gridctl live --state "$STATE" --config "$CONFIG" roll-paper-history \
  --workspace "$WORKSPACE" --venue "$VENUE" --actor "$OPERATOR" \
  --reason "Release settled paper history" --confirm
```

The response includes the archive path, verified backup receipt, affected
allocation count and retired venue order and execution counts. Local
withdrawals before submission consume no venue order IDs. Restart the
supervisor and inspect its account reconciliation before a separate
confirmed resume. If the command was interrupted, restart the supervisor
first. Do not manually install a staged file or delete a failed attempt.

The stopped owner uses the existing journal and account locks. It refuses
a private fixture venue, outstanding commands on the target, disconnection,
unresolved order state or disagreement between the journal and the
independent venue image. Full reconciliation proves the locks, balances,
terms, identities, quantities, fees and committed trades. Any new report
requires ordinary reconciliation first.

Only a contiguous prefix of settled rounds can leave the working set.
A flat, unfilled grid may also leave after a proven owner withdrawal.
An external cancellation cannot enable another grid. The current round,
any earlier round still supplying inventory and any pending replacement
stay protected. Within a still active round, earlier rearmed ladders may
therefore continue consuming capacity. The 20,000-order and 100,000-trade
venue limits still apply. If no safe prefix exists, the grid keeps waiting.

### Recovery contract

The owner creates a verified raw binary backup under
`$WORKSPACE/rollovers/<segment>/`, checks the exact prior `venue.bin`
and stages and reads back the replacement. One durable journal receipt
binds the cutoffs, operator, image hashes, backup and new venue generation.
Only then can a rename switch the independent image. Before commit an
orphan stage has no authority. After commit the owner can complete a
pending switch only from the exact predecessor and successor. Both
directories are synced. A stale image or a corrupt archive blocks startup.

The original transactions and trade receipts stay in the append-only
journal. Replay retains external order ownership, the last execution time
and monotonically increasing order and trade IDs. A rolled account must
supply its generation on subsequent full and incremental reads. Ordinary
supervisor backups still cover the journal. **Preserve the matching
independent workspace including the full rollovers tree and its empty
next directories** when moving or restoring state. Restore the journal
into an exclusive new directory. Never run the owner on an archive itself.
No automatic pruning, disk reclamation or migration of older journals is
included. Replaying the journal and verifying each prior archive takes
longer as history grows.

### Local verification

* The actual shared venue ceiling admitted 19,998 orders in eight waves
  of whole grids over 200 symbols. Two slots remained. After the owner
  withdrew those orders, the operation verified a 123,197,956-byte journal
  backup and retired all 19,998. Maintenance took 34.47 seconds including
  opening the stopped owner. A fresh supervisor created 3,600 BUYs,
  recorded 200 fills and posted 200 aggregate SELLs. A verified restore
  retained all 3,600 working orders, the balances and all execution hashes.
* The separate seven-account run retired 7,200 withdrawn orders over
  200 symbols across OKX, HTX, Gate, XT, BingX, KuCoin and Bitfinex.
  The seven offline operations took 109.16 seconds total. The first
  took 8.75 seconds and the seventh took 23.71 seconds as earlier
  backups were verified again. The reopened owner funded 3,600 BUYs.
  The next step with 200 fills and 200 aggregate SELLs took 1.31 seconds
  at accelerated paper request rates. A second restore matched the
  active orders by count, the per-venue balances and the execution hashes.
* A separate traded cycle retired 19 orders and two executions while
  retaining 7.584 USDT realized P&L. A test with another round active
  preserved its inventory, principal reservations, working SELL and
  remaining BUYs. A later fill continued the trade sequence and left one
  aggregate SELL. Two consecutive CLI rollovers preserved the ID offsets.
* Separate worker processes exited abruptly before journal append, after
  append and immediately after rename. Two restarts per case stayed halted
  and preserved the order claims and balances. These tests cover process
  loss. They do not simulate drive failure or power loss.
* Fourteen stale wallet races preserved 200 fills, 21 interrupted resumes
  stayed halted, and a discrepancy on XT remained isolated. Fifteen
  backup receipts matched their journal prefixes across three exercises.
  A full reconstruction matched 333 allocation images across 177 commits.
* The local suite passed 2,807 distinct tests with no skips, including
  2,494 live tests across 114 modules, 308 exchange tests and five boundary
  tests. This includes 21 new rollover cases. Fourteen research or C++
  comparison modules were deferred. Ruff, formatting and mypy passed on
  183 files. Test shards ran with `xargs -P6` and venue replays with
  `xargs -P7`.

### Runtime measurements on the shared host

Two builds alternated on the same CPU set over 100 measured quiet ticks
and 100 ticks refreshing all 200 books per build. All 3,600 orders and
per-venue funds matched. The new medians were 29.95 and 49.53 ms versus
31.66 and 50.50 ms. In separate runs with 43,200 local withdrawals the
new build had slower quiet and full-refresh medians in both pairs. The
direction also changed across the other timing runs. No consistent tick
speedup was established. The profiler identified repeated funding checks,
binary encoding, journal commits and storage sync as material costs.
The financial checks and durable ordering remain in place.

A warm 32-process pool computed 200 independent ranking costs in 13.67 ms
and 4,248 in 113.68 ms, versus 30.39 and 566.75 ms inline. A separate
ProcessPoolExecutor measured 13.63 and 94.25 ms. All results matched.
The one-minute host load average was 47.52 when the comparison started.
These timings cover ranking costs only. The financial writer remains single.

During 49 intercepted inspections, 47,350 quotes committed in 947 batches
of 50 at 3.04 ms median and 8.71 ms p95. A separate full account inspection
took 6.17 seconds, including 6.01 seconds in the HTX SDK limiter. More
workers cannot remove that wait. Private stream continuity, account
permissions, fees, order and cancellation evidence, venue signoff and the
observed 48-hour run remain open.

Python implementation digest
`c3669483387c2da70dc25f7a9575cf10c353088ab45e6f65f74ebffc62173a2c`.
The patch uses the preceding uncommitted Python implementation
`76e81f00e25b69d04f75ff1a25360a48b4ad487c47e34fbdedda2bb8383210de`
as its base. Local evidence is under
`/opt/grid-runs/paper-rollover-20261230-MDlT61fU/`. See
`probe/fulllimit.log`, `probe/fullseven.log`, `probe/alternate.log`,
`probe/matched.log`, `probe/callcost.log`, `verified/crash-*.log`,
`verified/check_traffic.log` and `verified/verification.log`.

## Trading engine reconnects, dispatch and tick latency · 2026-12-30

**Offline assessment.** Keep real execution disabled. All accounts, orders,
fills and exchange replies in this check were invented. No exchange connection,
credential, deployment or C++ profile run was used. The 200-market workload
is a Python stress configuration. It leaves the saved research profiles alone.

### Two dispatch failures reproduced and corrected

The same six checks ran against both frozen builds. Five failed on the
previous build and all six passed on the revised build.

- A disconnect followed by reconnect could let 18 BUYs through using an old
  account check. The failures occurred with a reconnect before dispatch,
  during pacing or during the final placement control. The gateway now
  remembers the connection generation accepted by the financial owner and
  checks it after the last await before calling the transport. All 18 calls
  were deferred and funds remained reserved. After reconciliation and
  confirmed resume the paper account had exactly 18 orders.
- The same check protects ordinary cancellations. A peer completed all 18
  cancellations while the changed account waited. The emergency recovery
  path can use independent current open-order evidence for cancellations.
  If venue acceptance precedes a lost response the attempt remains owned.
  That test ended with 18 distinct placements and no duplicates on both builds.
- A stalled HTX placement check blocked 18 OKX cancellations past a four-second
  test deadline. A ready venue can now cancel as its checks finish, even in
  a mixed batch. During a split batch placements wait for all preflights,
  successful cancellation replies and fresh owner admission. The common
  ready case retains one atomic attempt batch. Tests covered a single shared
  transport slot, reversed request order, an SDK refusal, an emergency halt
  and a lost cancellation reply. None of the three faults admitted a new BUY.

### 200 markets, seven venues and 3,600 working orders

Two isolated supervisors on the same CPU set alternated which build ran
first. Each row gives 100 elapsed samples per build after warmup, in ms.
A refresh includes feeding 200 changed books and running the supervisor
step. Quiet samples run the step alone. Positions have 200 aggregate SELLs
and 3,400 open BUYs. External exchange latency is excluded.

| Account and work | Previous median | Revised median | Previous p95 | Revised p95 |
|---|---:|---:|---:|---:|
| Unfilled, quiet | 28.29 | 24.26 | 31.52 | 28.23 |
| Unfilled, refresh | 42.20 | 38.38 | 48.10 | 45.52 |
| 200 positions, quiet | 35.59 | 32.58 | 39.54 | 35.22 |
| 200 positions, refresh | 49.55 | 45.98 | 52.62 | 48.00 |

The earlier uniform fixture used just three distinct quantities. Varying
prices and lot sizes produced 2,912 distinct quantities and exposed repeated
eviction of exact numeric comparisons. The bounded cache now holds 8,192
pairs of short numeric strings. Misses per warm tick fell from 2,695 before
fills and 2,984 with positions to zero in this workload. The order terminal
test still runs. No balance, order status or fee decision is cached.

The owner combines reservation numerators across exact denominator groups
before reducing the total. It avoids adding a known zero when returning
venue cash and reuses the checked active SELL only within the same unchanged
reconciliation. Fee checks, exact currency quanta, independent cash and
cancellation finality remain in force. A mixed-denominator test includes a
partial fill, a fee and a rebate, and rejects a nonrepresentable total.

Separate financial worker measurements used two pairs per input shape with
CPU sets exchanged, 56 samples per build per phase. With varied terms the
worker CPU medians went from 19.66 to 15.85 ms before fills and from 26.31 to
22.22 ms with holdings. The latter worker p95 increased from 26.82 to 33.18 ms.
Uniform median gains were only 1–2%. Tail improvements are workload dependent.
All eight runs matched order and market digests and seven balances within
each input shape. Each run finished with 400 fills, 200 confirmed
cancellations and 200 working replacement SELLs.

The existing warm 32-process pool computed 200 independent ranking costs
in 4.36 ms median and 4,248 in 42.62 ms. Inline medians were 28.78 and
569.44 ms. A separate 32-worker ProcessPoolExecutor measured 6.08 and
42.52 ms. Results matched exactly. These measurements cover cost calculations
only. Keep asynchronous exchange I/O and a single financial writer. The
shared host one-minute load average was 5.54 at benchmark start.

### Recovery checks and remaining limits

- 2,819 distinct local tests passed with no skips. They comprise 2,506
  live tests across 114 modules, 308 exchange tests and five boundary checks.
  Fourteen research or C++ comparison modules were deferred. Ruff, formatting
  and mypy passed on 183 files. Local test groups used xargs -P6 and
  venue replays used xargs -P7.
- OKX, HTX, Gate, XT, BingX, KuCoin and Bitfinex replayed intercepted
  account data. The verified raw binary journals and restored copies matched
  200 distinct fill receipts. The market and trade payloads also matched
  after 14 stale wallet races. The separate inspection detected deliberately
  injected XT drift and isolated the refusal to XT. All 21 resume races held.
- Three separate processes exited before the rollover commit, after the
  journal write or after venue file replacement. Every case reopened halted
  twice with the expected state. Backup receipts and journal prefixes were
  verified. A separate full-scan comparison matched 333 allocation images
  across 177 commits.
- During 49 intercepted inspections the owner committed 49,450 updates in
  989 batches of 50 at 2.49 ms median and 5.41 ms p95. A separate complete
  inspection took 6.13 seconds including 6.01 seconds of HTX SDK pacing.
  Even a repeated scoped inspection spent about 4.73 seconds in Bitfinex
  pacing. Preserve venue limits. The mock timings exclude real network
  latency and cannot establish exchange acceptance.
- Private stream continuity, actual account permissions, fee and settlement
  behavior, order acceptance and cancellation evidence per venue, and the
  observed 48-hour run remain open. Existing execution and activation gates
  remain closed. Binary state stays bound to its implementation digest.
  Preserve the matching build for existing journals.

Python implementation digest
`ca7023b8d4773acf169663068b8cc031222e18b7f55aace9e440a7acd476e6f8`.
The patch uses the preceding uncommitted Python implementation
`c3669483387c2da70dc25f7a9575cf10c353088ab45e6f65f74ebffc62173a2c`
as its base. Local evidence is under
`/opt/grid-runs/tick-finance-20261230-d2OMJeYp/`. See
`probe/regress-*.log`, `probe/pairs.log`, `probe/alternate.log`,
`probe/held.log`, `verified/ranking.log`, `verified/check_traffic.log`,
`verified/crash-*.log`, `verified/crosscheck.log` and
`verified/verification.log`. The compact bundle includes source changes,
test results, raw measurements and verification scripts. Full temporary
account journals remain in the local evidence directory.

## Trading engine private recovery and execution handoff · 2026-12-30

The seven-venue workload used 200 symbols, 3,600 initial working orders and
invented accounts. Socket-blocked fixtures used the pinned CCXT parsers.
The Python supervisor currently dispatches to paper accounts. The private
REST inspection compares observations with the binary owner and cannot
settle a real account. The scoped CCXT sender exists, but the running
supervisor has no production account-to-sender connection.

### Account recovery and execution evidence

- A private stream change now cancels and joins an obsolete HTTP read
  during connection setup, while waiting for headers or during the body.
  The account lock stays held until the task and HTTP session close.
  Already received rate-limit responses apply the cooldown. A later SDK
  rate-limit error cannot shorten an existing cooldown. Mutation requests
  retain one attempt and await their reply on the regular path.
- HTX recovery checks native match record identities independently of
  unified trade IDs. It detects reuse within a symbol across pages and
  order-specific supplements. Native match IDs can increase or decrease.
  Open orders returned by a descending continuation must be below the
  requested cursor. The first nonempty short page still requires evidence
  of exhaustion. [HTX open orders](https://huobiapi.github.io/docs/spot/v1/en/#get-all-open-orders) ·
  [HTX match results](https://huobiapi.github.io/docs/spot/v1/en/#search-match-results)
- BingX history rejects contradictory spot, order, client and execution
  identities and conflicting numeric aliases. A supplied client ID can
  confirm an existing binding. An explicit native commission debit or
  zero must match the unified fee amount and currency. The SDK takes the
  absolute value of spot commissions, so a positive native value is held
  pending verification of its meaning. Missing fee evidence and an SDK
  currency guess that contradicts a native currency both fail validation.
  [CCXT 4.5.91 BingX parser and spot example](https://github.com/ccxt/ccxt/blob/v4.5.91/python/ccxt/async_support/bingx.py)
- The OKX supervisor test connects its existing paper send methods to
  finite CCXT responses in the test. It checks 21 durable attempts before
  SDK calls, places 18 initial BUYs and settles two fills on the same
  BUY. The first fill admits a one-unit aggregate SELL. An accepted
  cancellation reply leaves the invented venue order open. Only independent
  reconciliation after final cancellation admits the two-unit replacement.
  This validates the test handoff. The seven-venue replay and this
  single-venue mutation test cover different paths.

### Performance and recovery checks

Before and after results use the same seven venue fixtures and a 350 ms
stall on each read, with 21 trials per build and stage. Time starts at
the private notification and ends when the obsolete read returns.

| Stall location | Previous median | Revised median | Revised p95 |
| --- | ---: | ---: | ---: |
| Before HTTP headers | 351.720 ms | 0.299 ms | 0.445 ms |
| During body | 0.289 ms | 0.281 ms | 0.600 ms |

The revised build passed the 36 HTX, BingX and transport regression cases.
The older build failed 34 of the same cases. Four more BingX fee failures
reproduced against the intermediate boundary build. All six fee cases,
including two valid fees, passed on the revised build.

The 63-request HTX verification spent 6.006 s in the pinned SDK limiter.
The initial full seven-venue inspection finished in 6.151 s. It kept the
wallet and history coverage checks. The account replay made 987 durable
batches of 50 changing quotes during 49 inspections. The batch median
was 2.418 ms and p95 was 7.362 ms. The 32-worker existing multiprocessing
pool calculated 4,248 independent ranking costs in 46.04 ms median
versus 576.44 ms inline. Both produced identical exact results. The
financial owner keeps one writer and retains venue-specific order pacing.

The binary journals matched 200 settled fill receipts through backup and
restore. Fourteen inserted stale wallet races produced the same execution
payloads. The injected XT discrepancy stopped its own inspection. All
21 interrupted resume trials held, and three forced process exits during
rollover recovered to a halted state. The earlier uninstrumented 200-book
timings are recorded above. This pass measured private-read invalidation,
account inspections, ranking and binary quote writes.

### Readiness

The current deployment decision remains disabled across all seven venues.
The CLI constructs a paper supervisor, account binding and private mutation
authorization deny access, and real private REST observations are read-only.
The remaining engineering work connects durable attempts to scoped private
sends and independent account evidence to settlement. Authority must be
checked after SDK pacing and immediately before each wire call. XT requires
its real product clearance and monitored order routing. Actual fee schedules,
account permissions, exchange acceptance, cancellation finality and the
observed 48-hour run require separate evidence.

Runtime funding uses an independent venue and account key. This follows the
separate-wallet policy in the linked funding work, including full-grid
reserve admission and return of proceeds to the originating wallet. C++
profile runs were deferred per the owner's instruction.

The final build passed 2,865 distinct selected tests and static checks on
183 files. Fourteen research and C++ comparison modules were deferred.

The Python source digest for this evidence is
`0a6dfb0938e775ef2f3fcd773eb0669772b708ec0201885197f2f726964cde21`.
The patch is relative to the preserved local build
`ca7023b8d4773acf169663068b8cc031222e18b7f55aace9e440a7acd476e6f8`.
Retain the implementation matching a binary journal. Local measurements
and test logs are under `/opt/grid-runs/bingx-fees-20261230-3j8tPxih/`.

## Trading engine CCXT dispatch and cancellation recovery · 2026-12-30

The Python supervisor can route an explicit invented venue through the pinned
CCXT spot mutation parser while keeping independent paper account state.
The attachment requires an idle, finite response transport bound to the same
venue and account. The read-only account fixtures cannot share that binding.
The supervisor owns and closes the attached session.

### Attempt, send and settlement

- The financial owner commits each attempt before dispatch. The CCXT sender
  accepts a final send check after SDK preflight and pacing. A definite
  refusal defers the uninvoked order while retaining its reservation.
  A halt committed while the placement was waiting used to allow one BUY
  through. The current control generation and pending-control state stop
  that race. The same check covers both the ordinary paper and CCXT paths.
- Each invented command has a bounded response packet with at most one
  confirmation. The transport consumes the packet only when the mutation
  is invoked and drops any unused confirmation on failure. HTX, KuCoin and
  XT previously interpreted an interrupted command's lookup as the next
  command's response. The same replay now confirms the next order, leaves
  no orphan replies and preserves a refused command's packet.
- The invented venue can accept an order even when a response is lost or
  malformed. Acknowledgments cannot settle balances, bind new ownership
  through their own assertions, or prove cancellation final. Independent
  paper account reconciliation posts executions and finality. HTX and
  KuCoin cancellation acknowledgments may contain just the relevant order
  ID or no status. Their missing fields remain unknown.
- Seven fixture cases covered 126 initial BUYs and 126 emergency
  cancellations through CCXT, with the account writer checking final state.
  XT's malformed cancellation acknowledgment produced one unknown order
  and did not stall HTX's healthy withdrawal. All 36 cancellations settled
  in that test. The OKX lifecycle held its replacement SELL through a
  delayed final cancellation, then recovered an accepted replacement
  despite a contradictory acknowledgment. All checks used socket-blocked
  fixtures with invented accounts.

### Runtime measurements

The 200-market replay ran all seven accounts concurrently, refreshed
books between BUY steps, dispatched 3,600 BUYs and withdrew all 3,600.
The ordinary and CCXT runs produced the same final order images.
The table gives end-to-end medians for 126-order batches. This includes
durable attempts, SDK work and independent reconciliation.

| Workload | Ordinary paper BUY | CCXT mock BUY | Ordinary paper cancel | CCXT mock cancel |
| --- | ---: | ---: | ---: | ---: |
| Seven markets, six paired workload repetitions | 65.95 ms | 162.68 ms | 63.01 ms | 101.10 ms |
| 200 markets, 28 full batches per direction | 112.58 ms | 218.00 ms | 109.62 ms | 170.54 ms |

The earlier build's ordinary seven-market medians were 75.07 ms for BUY
and 57.34 ms for cancellation. These small shared-host trials did not
show a consistent ordinary-path speedup. The CCXT path incurs the cost
of repeated SDK validation and parsing, order-specific confirmations
where needed, and a fresh writer check at each paced send. Profiling
also shows binary encoding and storage sync. Report these separately
from real network and rate-limit costs. The existing ranking process
pool calculated 4,248 independent exact costs in 61.89 ms median
versus 558.60 ms inline. A single financial owner commits attempts and
fills. The 63-request HTX inspection still spent about 6.01 seconds in
venue pacing. During 49 intercepted account inspections the owner
committed 45,700 book updates in batches of 50, with a 4.49 ms median
and 13.60 ms p95.

### Verification and real-trading gap

The broader raw-binary replay used an independent 200-market account
fixture. It verified 200 unique fill receipts after backup and restore,
retained them through 14 stale wallet races and held all 21 interrupted
resumes. Three separate process exits exercised paper rollover
recovery. The C++ profile runs were deferred. Independent funding,
complete-grid reserve admission and same-venue return of proceeds apply
throughout these tests.

The normal CLI still runs the paper supervisor. Production account
binding and mutation authorization remain disabled. Real observations
remain read-only for the financial writer. A future account adapter
requires authorized identity, independent balances and fees, private
stream continuity, recovery after ambiguous sends, and the documented
venue acceptance and soak evidence. The mocked sender and receipts
provide evidence for the shared dispatch path under those fixtures.

The final build passed 2,888 selected tests and static checks on 183
files. Fourteen C++ comparison and research modules were deferred.
The source snapshot, patch, timing data and checks are included in the
compact evidence archive. Full raw binary journals stay in the local
run directory.

Python implementation digest
`359c90cad9c4b4e8eea53adc93b761f64754b5041e52ad69546a1a4261f0b5ac`.
The patch is relative to the preserved local build
`0a6dfb0938e775ef2f3fcd773eb0669772b708ec0201885197f2f726964cde21`.
Match the binary journal to its implementation. Local evidence is under
`/opt/grid-runs/paper-wire-20261230-gNHx2aNC/`.

## Trading engine send authority and SDK batch cost · 2026-12-30

### Send authority

The dispatcher polls asynchronous controls before asking the writer for
the final send check. The writer returns the expiry of the evidence used
for that command. The expiry uses the same inclusive account, book,
rule, reference, valuation and exit limits as admission, expressed as
an exclusive monotonic deadline. A newer queued financial write revokes
an older placement approval. Cancellation uses its bound external order
ID and its own deadline and retains independent withdrawal across venues.
The gateway still consumes one durable attempt before any mutation.

All six stale-placement cases reproduced on the previous build and
passed on the revised build. They cover retirement, a widened spread,
expiry during polling, expiry after approval, a committed book change
after approval, and a book change queued before delivery of approval.
The emergency-halt, reconnect, and receipt identity tests also passed.

### Runtime cost

The pinned SDK recorder skips recursive research-artifact conversion for
already validated JSON primitives. The original size, numeric and
detachment checks still apply. A matching by-ID query keeps the proven
SDK instrument precision, eliminating the trip back to default precision
and another rebuild on the next placement. Retired and emergency
allocations reuse the writer's terminal scan when all active orders
already have a cancellation request. Fresh requests and unresolved
orders retain their original checks.

Four rotating SDK-only runs used 12 samples per
run after warmup. In the two matched comparisons, median thread CPU for
126 BUYs and 126 cancellations fell from 125.35 to 113.08 ms and from
134.29 to 108.45 ms. Each run used the same captured durable command
terms and produced the same order IDs, client IDs and statuses. The
isolated timing excludes the writer, storage, pacing and network.

The refreshed 200-market wire replay used the pinned SDK on seven mock
venues. Each run admitted and withdrew all 3,600 BUYs, with identical
final order records in both builds. Each median below represents 28
full batches of 126 orders. The second pairing swapped CPU sets.

| Pair | Operation | Previous wall | Revised wall | Previous CPU | Revised CPU |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | BUY | 543.60 ms | 468.85 ms | 249.67 ms | 346.02 ms |
| 1 | Cancel | 259.09 ms | 248.14 ms | 198.68 ms | 225.57 ms |
| 2 | BUY | 246.59 ms | 251.52 ms | 227.45 ms | 192.02 ms |
| 2 | Cancel | 209.84 ms | 186.93 ms | 180.58 ms | 156.50 ms |

Full BUY latency varied with shared-host load. Cancellation wall time
improved in both pairs. The 32-process pool calculated 4,248 independent
ranking costs in 95.12 ms median versus 596.21 ms inline, with identical
results. The one financial writer retains all authority and commits.
The full HTX inspection spent 6.01 s pacing its 63 required requests.
During 49 intercepted inspections the writer persisted 43,150 quote
updates. The 50-quote batches took 6.99 ms median and 16.30 ms p95.

### Verification and activation gap

The final build passed 2,899 selected tests and static checks across
183 files. Fourteen C++ and research modules were deferred. Local test
shards used xargs -P6, with multiprocessing retained for independent
ranking. Backups and restored journals matched 200 unique fill receipts.
The stale wallet races preserved the same executions, all 21 resume
races stayed halted and three forced rollover exits recovered halted.

Four initially concurrent private-account probes held. Replaying the
full and profiled inspections under less contention succeeded. The two
scoped probes reproduced their hold on a second run. Their mock account
clock was held at the start while their inspection clock advanced through
the rate-limited phases. Joining those clocks at attachment made both
scoped probes pass using the original freshness settings. The failed
runs remain in the local evidence.

The normal supervisor still runs paper accounts. Private account
binding, actual order permission, authentic settlement and required
venue acceptance and soak evidence remain outstanding. No credentials
or exchange connections were involved. Funding and released proceeds
retain their per-account venue scope.

Python implementation digest
`3a23a7e6195c3b35c6407b7bb02e947f07acb6ac94fbf1524043de0bfda468bc`.
The patch uses the preserved local build
`359c90cad9c4b4e8eea53adc93b761f64754b5041e52ad69546a1a4261f0b5ac`.
Use the implementation matching each raw binary journal. Local evidence
is under `/opt/grid-runs/sdk-dispatch-20261230-lDpInJw9/`.

## Trading engine fill integrity and writer cost · 2026-12-30

Gate's private trade history can provide fractional milliseconds. The pinned
CCXT parser truncates them. Account reconciliation now verifies Gate's native
trade and order IDs and the native time against CCXT's millisecond before
retaining the fractional position. Equal or partially specified positions in the
same allocation still hold settlement. The writer records the exact position in
the raw fill receipt and allocation watermark and rechecks it after restore.
Legacy Gate receipts without the fraction hold on replay if the same execution
now supplies a different canonical timestamp. [Gate spot API](https://www.gate.com/docs/developers/apiv4/en/spot/)

Gate point, GT token and rebate amounts and separately reported OKX rebates now
stop account settlement when nonzero or malformed. This catches amounts the
pinned parser can omit or merge. On Gate orders the validated ordinary charge
survives SDK-generated zero components. OKX's documented empty rebate on orders
and explicit numeric zero preserve the ordinary fee. Contradictory execution fee
aliases hold the observation. [OKX trade API](https://www.okx.com/docs-v5/en/)

### Normal runtime

The isolated fill path uses the existing detached financial snapshot copy.
The grouped path reuses the proven quote reserve through a status report that
changes no order terms. A cancellation that changes a reservation recomputes it.
All 400 sampled reused reserves matched an independent recomputation. Four waves
over 200 markets preserved the baseline's 800 fills, 600 cancellations, seven
wallets and one aggregate SELL per market.

| Measurement | Before or comparison | Current |
| --- | ---: | ---: |
| Isolated copy of an allocation with 1,008 order records, 84 paired samples | 14.88 ms | 5.21 ms |
| Redundant reserve calculation removed, grouped fills by wave | 26.3 to 27.2 µs median per fill | zero calls |
| Ranking costs for 200 independent inputs | 33.63 ms inline | 20.77 ms, existing process pool |
| Ranking costs for 4,248 independent inputs | 731.43 ms inline | 135.57 ms, existing process pool |

The equal-width spawned executor measured 23.85 ms for 200 costs and
124.18 ms for 4,248. In the concurrent test run the process pool medians for the same
work were 16.73 ms and 120.38 ms. All results matched. The writer
remains single-owner.
During intercepted account reads the writer committed 44,500 market
updates in batches of 50, at 6.00 ms median and 15.51 ms p95.
HTX pacing alone used 6.01 seconds in the full-account mock pass.
These measurements separate local work from venue pacing and observe mocked I/O.

### Recovery verification and activation

2,911 distinct local tests passed across 114 live test
modules plus exchange and boundary checks. Ruff and mypy passed. The 200-market
replay started 3,600 working BUYs, verified 200 unique raw-binary fill receipts
after backup and restore, preserved them through 14 stale wallet races and held
all 21 interrupted resumes. Three process exits exercised rollover recovery.
In the intercepted account inspection the injected XT discrepancy was isolated
to XT. The count excludes the deferred C++ profile checks.

The normal CLI runs the paper supervisor. Private account binding and live
execution gates remain disabled. Authentic account synchronization, settlement
and cancellation finality for the seven dedicated accounts and observed soak are
still open. The checks used invented accounts and intercepted responses.
The venue funding contract remains
independent per wallet and C++ profile work is deferred.

Python implementation digest `60c3b2173e32c2c9f28cb8033cadee8fba63fd9830aeea9aea92cf5b8caa234d`.
Local evidence is under `/opt/grid-runs/fill-proof-20261230-dqvTzrsP/`. Verified evidence digest
`4843fffafd1cf1ad271462fd45e524c936d5d0333cf2beda2b98d157e2ab21ab`.

## Trading engine priority controls and steady ticks · 2026-12-30

Supervisor stops now bind to the journal revision inside the financial writer.
An ordinary tick previously could advance the journal between a stop's cursor read
and its write. The reproduced emergency left 18 working BUYs and poisoned the
writer. The atomic control commits the existing audit shape and delivers the exact
prior sequence to account recovery. An unrelated intervening write still
invalidates a staged read. If the caller disconnects, the committed stop still
reaches the cancellation scheduler and wakes the supervisor. This path covers
pause, pause BUYs, cancel BUYs and emergency halt. Shutdown retains its pause
semantics. Resume, retirement and direct operator calls retain explicit revision
checks. Fifteen focused cases passed.

OKX acknowledgements now verify the native order ID and refuse responses with
an algo ID or an attached exit. The pinned parser could otherwise prefer an algo
ID over the ordinary order ID. The same guard applies to order reads, private
WebSocket order updates and execution evidence. In the mock replay a disclosed
attached take-profit causes recovery hold before any fill is posted. OKX lists
separately pending conditional orders through a distinct API. The pinned unified SDK builder routed two required queries to regular orders
in offline intercepts. The generated native SDK method matched the documented
endpoint. Checking all relevant SPOT conditional types adds six requests to a
complete audit. Continuous proof of that inventory still requires explicit
integration and recovery evidence.
[OKX trade and algo-order documentation](https://www.okx.com/docs-v5/en/#order-book-trading-algo-trading-get-algo-order-list)

### Normal runtime

The steady supervised tick compares unchanged, detached committed order rows
and bindings before considering a full journal image. The checked working set
exists only within that tick. Changed allocations use the complete path.
Reservations, valuation, command checks and the durable tick append still run.
This optimization applies to ordinary non-MR ticks without command changes.

Two 200-market replays used 24 paired warm samples in each phase. Each pair
compared writer-thread CPU with the shortcut disabled and enabled in the same
process. The verified journal frames matched, as did seven wallets, 400 fills,
200 cancellations and 200 replacement SELLs. An earlier fixed-clock profiler
ran through the account freshness limit. The final replays advanced the mock
account clock while retaining the existing freshness checks.

| Phase | Replay A median CPU | Replay B median CPU |
| --- | ---: | ---: |
| Before fills | 25.94 → 19.81 ms | 43.81 → 30.07 ms |
| After first fills | 36.58 → 29.44 ms | 66.54 → 48.90 ms |
| After take-profit replacement | 43.24 → 36.67 ms | 61.86 → 49.98 ms |

The same spawned pool handles detached snapshot encoding and ranking. The old
path could leave the pool permanently sized to the seven snapshot partitions.
With affinity to 16 CPUs the updated path warmed 16 workers off the writer and
kept them for later reviews. In shared-host trials the 4,248-cost review after
snapshot warmup measured 162.21 ms before and
132.21 ms on the verified build. The 200-cost review
measured 20.36 and 15.14 ms respectively.
The first detached encode measured 306.62 and 360.04 ms
including process startup. All cost values and encoded venue rows were
checked for equality. Workers prepare inputs and the sole writer admits
financial results against the appropriate venue wallet.

### Recovery and activation evidence

2,929 distinct local tests passed, covering 114 live
test modules plus exchange and boundary checks. Ruff and mypy passed.
The refreshed mock venue workload admitted 3,600 BUYs over 200 markets.
It restored 200 unique fill receipts and matched raw journal backup prefixes.
Fourteen stale wallet races left the same receipts, 21 interrupted resumes
remained held, and all three rollover crash points recovered halted. The full
inspection isolated the injected discrepancy to XT. Concurrent intercepted
reads coexisted with 43,900 market updates in 50-update batches. Those
batches took 5.98 ms median and 16.09 ms p95.
HTX pacing still accounted for 6.02 s of full-account mock inspection.

Live execution and account binding remain gated. Authentic account
synchronization, fees, cancellation finality and observed soak remain open for
the seven independently funded accounts. This run used invented accounts,
intercepted responses and raw-binary journals. C++ profile work was deferred.

Python implementation digest `fa5608240e7ed2b95366731e302b96293a4a22a5eee92df0c8137c0fd9ed5b84`.
Local evidence is under `/opt/grid-runs/priority-worker-20261230-bGsLcY8d/`. Verified evidence digest
`c08dac2e39d306d0d75f94c070cf64c0fef956a4febeed13b4e54af6b29401ae`.

## OKX conditional inventory and private reconciliation CPU · 2026-12-30

The full OKX account audit verifies a separate inventory of untriggered SPOT
orders. Six account-wide requests cover conditional and OCO together, trigger,
trailing, iceberg, TWAP and smart iceberg. Each is limited to one row. Any row,
malformed envelope or incomplete audit fails the inventory check. The pinned
SDK's generated native method sends the exact route and filters. Every probe
uses the existing request budget, rate limiter and stream revision guard.
[OKX pending algo list](https://www.okx.com/docs-v5/en/#order-book-trading-algo-trading-get-algo-order-list)

An independently guarded OKX business socket now subscribes to both conditional
channels. Readiness requires acknowledgements for both channels and the
ordinary account feed. A valid conditional notification makes the account
dirty and requires a fresh full audit. A malformed or lost peer extinguishes
the current generation. A quiet channel cannot establish an empty inventory.
Scoped and wallet-only reads retain the previous full audit age and cannot issue
a new conditional-inventory proof. OKX documents a conditional trigger failure
that may be absent from the order stream, so periodic REST audits still matter.
[OKX algo orders channel](https://www.okx.com/docs-v5/en/#order-book-trading-algo-trading-ws-algo-orders-channel)
[OKX advanced algo orders channel](https://www.okx.com/docs-v5/en/#order-book-trading-algo-trading-ws-advance-algo-orders-channel)

The gateway tests cover a foreign conditional on an unlisted symbol and a
transport receipt missing its inventory proof. Both scenarios held the affected
account with zero posted fills. Healthy peer evidence remained available. A
fresh empty audit recovered and settled the ordinary fill exactly once.
A full intercepted read still returns incomplete observational evidence.
Only the invented fixture can reach financial settlement.

### Normal reconciliation CPU

Proven BUY locks now sum integer numerators by exact denominator. A bounded
4,096-entry cache retains only immutable price and amount products. The
validated Decimal scalar cache grew from 2,048 to 8,192 entries. Neither cache
contains account balances, active locks, order status or settlement decisions.
Both versions matched complete evidence dictionaries in alternating runs
against 200 synthetic markets across seven venues.

| Workload | Incremental CPU | Scoped CPU | Full inspection CPU |
| --- | ---: | ---: | ---: |
| 3,600 working BUYs | 15.52 → 8.56 ms | 17.44 → 10.63 ms | 61.91 → 45.35 ms |
| 200 fills and active take-profit orders | 18.29 → 11.90 ms | 21.63 → 15.43 ms | 103.39 → 86.86 ms |
| 400 fills and 200 take-profit replacements | 18.94 → 12.82 ms | 24.70 → 18.36 ms | 142.33 → 124.99 ms |

Times are medians of 30 comparisons per variant for incremental and scoped
reads and 12 for full reads, measured on the financial thread. SDK pacing,
transport and writer I/O are outside these CPU figures. The added OKX probes
increase a full audit by six requests. The 200-market exhaustive mock read
spent 1.65 seconds in OKX pacing and 6.01 seconds in HTX pacing.
The scoped seven-venue fill read still used 51 requests. A separate stress
probe with maximum-width accepted literals retained approximately 6.06 MiB of
tracked allocations in the enlarged scalar cache and 2.68 MiB in the product
cache. These are isolated allocation observations.
The existing 16-worker pool was also verified on both 200- and 4,248-market
independent ranking batches, with matching results and all workers collected on
shutdown. Financial ownership stays with the sole writer.

### Recovery and rollout evidence

2,955 distinct local tests passed across 115 live
modules plus exchange and boundary checks. Ruff and mypy passed. The seven-venue
mock workload admitted 3,600 BUYs on 200 markets. It restored 200 unique fill
receipts with matching backup prefixes, held all 21 interrupted resumes and
recovered halted at all three rollover crash points. The 14 stale wallet races
preserved the receipt set. During paced reads the owner committed 47,550
market updates in batches of 50, at 3.56 ms median and
10.61 ms p95.

Authentic account and endpoint behaviour, execution gating, cancellation
finality and the required 48-hour soak remain outstanding across the seven
independently funded venues. All private HTTP and WebSocket checks here used
invented accounts and intercepted responses. The C++ profiles remain deferred.

Python implementation digest `314feb2b249ff08d4bf0849e036f0c5ccdaa18f92dc7be07addfe479abe82f5d`.
Local evidence is under `/opt/grid-runs/okx-conditional-20261230-azWgqyf5/`. Verified evidence digest
`ea5a12c29c78986c876762cb2dd0478e7b9726adbef6920fee5690544fe56737`.

## Emergency dispatch and Gate price-order inventory · 2026-12-30

The owner reserves one admission slot for each supported emergency or pause
action, in addition to the ordinary queue and exchange outcome capacity.
The writer still processes admitted work in order. With 64 ordinary requests
and 256 outcomes waiting, the offline control file committed one emergency
halt and all admitted outcome receipts remained durable.

A committed halt now ends a placement-only SDK preparation wave before the
writer records any attempt for that wave. Previously a blocked HTX formatter
delayed healthy OKX cancellations and a stale placement attempt could invalidate
their evidence. The regression proves that the halt precedes the cancellation
attempt, with no new placement call or released reservation for the stalled
venue. A two-venue mock measured 22.7 and 23.9 ms from publishing the halt to
observing all 18 OKX cancellation calls. These are local dispatch measurements.

Gate full account reads require an empty account-wide normal-spot price-order
inventory before accepting reconciliation. The guarded native SDK request uses
the existing rate limiter, page budget and revision checks. The private
`spot.priceorders` subscription runs on the existing Gate socket. Every valid
notification forces a new full read, and a malformed or misbound event breaks
continuity. Scoped fills cannot renew the account-wide proof. Foreign orders
or a missing proof hold the affected account before posting a fill. A fresh
empty check posts the held fill exactly once.
[Gate price-order inventory](https://www.gate.com/docs/developers/apiv4/en/spot/#query-running-auto-order-list)
[Gate price-order WebSocket](https://www.gate.com/docs/developers/apiv4/ws/en/#priceorders-channel)

Snapshot copying now avoids recursion on unchanged rows. Its CPU cost fell
by 21–26% across three paired 200-market batches and 22–31% in a repeat.
The two encoders produced byte-identical results across all 36 representative
records. Encoder timing varied across runs. A separate active-fill exercise
through 900 fills, 200 active aggregate SELLs and 700 cancellations matched
market digests and balances on all seven venues. The 16-worker process pool
also matched exact serial results for the 200- and 4,248-market calculation
fixtures and reaped all workers on close. Financial ownership stays with one
writer.

2,980 distinct tests passed across 116 live test modules plus exchange and
boundary tests. Ruff and mypy passed. In the seven-venue workload, 3,600 full-grid
BUYs across 200 symbols generated 200 unique durable fill receipts. Backup
verification checked raw journal prefixes, restore reproduced all receipts,
and three process exits recovered halted. All 21 interrupted resumes stayed
held, and 14 overlapping wallet races preserved the fill identities. While
account reads were paced, the owner committed 45,400 quote updates in batches
of 50 at 4.99 ms median and 12.56 ms p95. The scoped seven-venue fill read used
51 requests. HTX pacing accounted for 6.01 seconds of a 6.32-second exhaustive
read across all seven venues.

The account and execution gates are disabled. Private inputs were invented and
intercepted. Authentic account mode, settlement, fee and cancellation evidence
for all seven venues and the observed 48-hour soak remain open. C++ profile
work is deferred.

Python implementation digest `ce78247c591e7b9ce24895f4e80ca02b68cfc2b24f0fdc464aa282fff449ceac`.
Local evidence is under `/opt/grid-runs/gate-priority-20261230-IdQ2Cv8s/final/`.
Verified evidence digest `a21a2ba773a8fdd53a1fb275841de7046fe4040714f841b5421cbc505c28316c`.

## Gate strategy inventory and seven-venue recheck · 2026-12-30

Gate full reconciliation now also requires an empty POV strategy inventory.
The bounded native request covers all spot pairs and consumes one additional
slot under the existing account rate limiter. Both pending-order results must
be current before emitting the binary inventory proof. A malformed, missing
or nonempty result holds the affected venue before financial settlement.
The independent route regression confirms an otherwise valid ordinary audit
cannot conceal an open strategy. The price-order socket remains the documented
notification path for price triggers. POV relies on periodic full audits.
[Gate spot POV orders](https://www.gate.com/docs/developers/apiv4/en/spot/#list-spot-pov-orders)

Gate ordinary LIMIT acknowledgements, cancellation replies and order reads
refuse a nonzero or malformed iceberg size and any populated or malformed
attached exit. The pinned CCXT parser retains those fields in the native row.
Offline tests exercise both the advanced order shapes and plain base-10 zero
iceberg quantities with empty attachments. Authentic classic spot account mode
still requires explicit account verification.
[Gate spot order fields](https://www.gate.com/docs/developers/apiv4/en/spot/#list-orders)
[Gate account mode](https://www.gate.com/docs/developers/apiv4/en/unified/#query-mode-of-the-unified-account)

The frozen integrated suite passed 2,993 distinct tests, Ruff and mypy. The
stronger independently routed Gate regression passed all 27 tests in its
module. Repeated seven-venue drills placed 3,600 invented BUYs across 200
symbols, preserved 200 unique raw-binary fill receipts through backup and
restore, and recovered halted after three process exits. All 21 interrupted
resumes stayed held, 14 wallet races preserved the execution identities and
the injected XT discrepancy remained venue-local. The 16 spawned calculation
workers again matched exact serial results.

The full mock account inspection took 6.31 seconds, including 6.01 seconds
in HTX pacing. The scoped fill inspection used 51 requests. During paced
reads, 44,200 quote updates committed in 50-update batches at 6.24 ms median
and 16.43 ms p95. The paired copy and encoding CPU measurements bind to the
same function bodies in the final snapshot.

A same-account OKX probe paired an invented order sender with a separate
intercepted private WebSocket and REST observer. It exercised a partial BUY,
a delayed cancellation acknowledgement, a late SELL and one replacement
after cancellation finality. The three observed execution digests matched
the three durable paper fill receipts after verified restore. The observer
had read-only authority. One authenticated send-and-reconcile production path
remains to be verified.

A separate snapshot including the parallel Python strategy changes passed
113 focused tests and the seven-venue 200-market replay. It preserved 200
unique fills after restoring raw-binary state with five verified backups.
Private account binding and execution remain disabled. Authentic seven-venue
account identity, fees, settlement, cancellation finality and the observed
48-hour soak remain pending. C++ profiles were deferred.

Frozen implementation digest `2ec00bb887efb2fff706de891dae7f0afbb0566bba50124882eaa87e54d5ee3c`.
Verified evidence digest `1afded1ce8d4c9de522e4c2903f74c353c1f7d0d922ce38595f61c49f539c52e`.
Combined Python snapshot digest `90258f78246cfe7035a63effd114c85fdf0342d4f53ac92771dd09c7be3f354a`.
Local evidence is under `/opt/grid-runs/gate-priority-20261230-IdQ2Cv8s/`.

## Same-account private synchronization and order dispatch · 2026-12-30

The Python supervisor can attach a distinct finite mock mutation transport and
a finite private read transport for the same invented account. The writer
persists fixture provenance and keeps send binding process-local. A reopened
account needs an explicit new attachment and fresh reconciliation before it
can dispatch. Standalone private inspection and the existing read-only
account attachment retain read-only authority.

Dispatch still records each exact attempt before the mock wire can consume a
reply. A gapped or changed private stream and an unrelated local financial
change revoke uninvoked commands. The writer requires fresh private evidence
of the exact working order for cancellation. A degraded REST read may post
a verified late fill during recovery. The account stays held until its private
WebSocket and REST evidence recover. A missing acknowledgement after the
venue receives an order leaves an unknown attempt until the next independent
reconciliation. The tested replacement SELL waits for final cancellation of
the existing SELL and includes its late fills in the replacement quantity.

An OKX partial-fill drill on two funded symbols used six requests when the
buffered trade hint covered the affected symbol. A missing or wrong-symbol
hint required 12 and the full conditional inventory. All three produced the
same raw-binary fill receipt and one aggregate SELL. The post-SELL audit
required 12 more requests in all cases because the test supplied no SELL hint.
The latest writer still runs full audits on an expired baseline or after a gap.

The seven-venue composed replay sent 3,600 BUYs over 200 symbols in 8.25 seconds
and recorded 200 fills and 200 aggregate SELLs in 2.11 seconds. The times
include locally intercepted SDK processing and binary commits under the
synthetic request budget. Verified restore reproduced all 200 fill receipts.
A separate seven-venue outage drill reconciled 216 healthy-venue cancellations
in 187.65 ms while XT made zero cancellation calls. After reconnecting and
reconciling, XT canceled its original 36 in 81.25 ms. Per-venue quote funds
matched exactly and the emergency halt stayed latched. An independent verifier
checked durable attempt identities and the exact restored journal prefixes.

3,001 distinct tests passed across 116 live modules and the exchange and
boundary suites. Ruff and mypy passed. Three selected Python listing
compatibility tests also passed, with the C++ profile cases deferred. A
separate 200-market active profile through 900 fills and 700 cancellations
showed binary encoding as a major financial-thread CPU expense. Codec and
funding experiments did not establish a steady-path gain. A warm 16-worker
pool calculated exact ranking costs in 16.05 ms median for 200 inputs and
107.28 ms for 4,248, compared to serial medians of 31.43 ms and 610.33 ms.
The worker measurements exclude network and financial settlement.

The private account binding and execution gates remain disabled. All the
evidence used intercepted or finite invented responses. Authentic identity,
fees, settlement and cancellation finality for the seven separately funded
accounts and the 48-hour observed soak remain open.

Python implementation digest `d81ce0798e29ca0507cb38be9626cdb7d6f7bb22f669fd120675899ad60e6ee8`.
Verified evidence digest `2bbc49b3cd2b1566df35422788af0d38691832451eb753c9567d4a2d7a3fe05b`.
Local evidence is under `/opt/grid-runs/combined-private-20261230-sI5fsVmL/`,
`/opt/grid-runs/composed-top200-20261230-K5d1jUQZ/` and
`/opt/grid-runs/active-cpu-20261230-196Flslq/`.

### Listing-based ranking, offline checks on 2026-12-30

The new Python profile omits recurring-shadow counters and ranking penalties.
The BUY step depends on the observed listings. The local take-profit setting
is fixed at 6 or 8 percent. Historical profiles keep their explicit semantics.
The current Python minute catalogue covers USDT only. Configuration admission
rejects an all-quote research plan until the other listing paths are available
to this owner. The C++ research dataset can already count those paths.
The 298 offline checks passed. After extending the price comparisons, seven
specific regression tests passed, including four synthetic comparisons with
C++. This only covers matching inputs. The full-order assumption in historical
research never overrides partial-fill processing in the trading owner.
No exchange access, credential use, orders or activation were involved.

## Private recovery after process death and signed request checks · 2026-12-30

A process can die after the invented venue accepts an order but before its
local image is durable. When the independent private read and the recovered
image disagree, the existing financial writer records verified fills and
holds new placements. Only independently reconciled venues retain
cancellation authority. The writer records the disagreement in the binary
account audit. The check reuses the existing venue image and private read.

Twelve forced process deaths exercised that boundary. Six matching cases
resumed explicitly and sent exactly one intended aggregate SELL apiece.
Six cases stayed held. Three of those reconciled one, two and three new fills
respectively from newer private evidence, refused explicit resume and made
zero further order or cancel calls. Nine verified restores reproduced the
exact saved journal prefixes and their unique fill receipts.

HTX exhaustive recovery checks dormant conditional orders through the
dedicated spot account before reading ordinary orders and trades. An empty,
well-formed native response supplies the evidence. A known trigger or
deletion on the existing private WebSocket schedules a new exhaustive read.
The periodic audit also covers pending orders whose creation produces no order
push. Other venues keep their existing independent inventory checks.
[HTX conditional inventory](https://huobiapi.github.io/docs/spot/v1/en/#query-open-conditional-orders-before-triggering)
[HTX order updates](https://huobiapi.github.io/docs/spot/v1/en/#subscribe-order-updates)

The existing direct transport checks the exact signed target, spot scope and
request fields for placements and cancellations on all seven venues before
HTTP. Offline tests used the pinned CCXT 4.5.91 request builders and signing
code with synthetic signing inputs and an intercepted HTTP boundary. Tests
accepted the expected requests and refused modified bodies, paths or queries.

The 200-symbol seven-venue replay committed 3,600 BUY attempts in 6.86 s,
then recorded 200 confirmed fills and 200 aggregate SELL attempts in 1.89 s.
Restore reproduced all 200 unique receipts. During an XT private-stream
gap the other six venues canceled 216 orders in 178 ms. XT canceled its 36
original orders after reconnecting and reconciling. Independent venue
balances matched and the emergency halt stayed latched.

A paired replay measured a 2.7% wall-time improvement for both the BUY wave
and the fill-and-SELL wave after simplifying repeated direct-route checks.
Both versions ran the same validation checks and produced identical
financial evidence. A separate realistically paced transport drill
committed 49,400 quote updates in batches of 50 at 2.99 ms median and
6.26 ms p95. In the fully populated exhaustive-read profile, HTX pacing
accounted for 6.11 s of 6.24 s. These timings cover local intercepted
traffic. Each venue retains its own pacing, and market updates and emergency
controls can progress during account waits.

3,053 distinct tests passed across 117 live modules and the exchange and
boundary suites. Three additional Python listing checks passed. Ruff and
mypy passed.

Private account binding and order execution remain disabled. First use
requires authenticated account identity and spot mode, observed per-venue
fee and settlement behavior, cancellation finality, and the 48-hour
observed soak. This increment used no private credentials or real orders.
C++ profiles were deferred.

Python implementation digest `c632f2b7346e80e97b5808f9de06c5b6dd839b56c3f83b8a3d4f6010de2bb5d3`.
Verified evidence digest `1da6dc4cf28d739dde29c98e9bdb1f7ff047dc9ee470de06c7c60a2e68ca8b5f`.
Local evidence is under `/opt/grid-runs/private-recovery-hardened-20261230-9gjlWQiM/`
and `/opt/grid-runs/composed-final-20261230-2xSzNOnn/`.

## Private REST connections, native account identity and fixed-tick ranking · 2026-12-30

The signed private REST transport opens one bounded HTTPS session per bound
account after validating the route and signed request. It reuses the connection
after a successful response and closes it after an interrupted or failed
attempt. An account close drains the session. TLS verification, direct-only
routing, disabled redirects and retries, and discarded cookies apply to each
request. Token and public fallback calls use separate one-shot connections.
[aiohttp connection pooling](https://docs.aiohttp.org/en/stable/client_advanced.html#persistent-session)

Both OKX private WebSocket sockets and the Bitfinex authenticated stream
now check the expected native user when supplied by the verified binding.
The first response carrying a foreign user invalidates that session and cannot
produce account hints from that response. Cold matching, wrong first user and
subsequent push fixtures ran with zero exchange credentials. Before the patch,
matching and foreign first users both passed the offline admission probes.
[OKX account configuration](https://www.okx.com/docs-v5/en/#trading-account-rest-api-get-account-configuration)
[Bitfinex WebSocket authentication](https://docs.bitfinex.com/reference/ws-auth-account-info)

Fixed-price-tick ranking uses exact integer division for the tick count
before constructing the rounded price. Significant-digit pricing uses its
existing rounding rule. The spawned ranking pool, financial owner and
funding checks use the same interfaces. In the paired warm-pool test with
four scheduled 200-market reviews, median worker round trips fell 15–20%
and aggregate worker CPU fell roughly 28%. Four separate scheduled reviews
matched exact rankings, venue balances, order counts, fill identities and
restored journal prefixes. Separate process runs did not establish an
end-to-end speedup for the trading cycle.

Across paired unpaced loopback trials, the 126 native SDK account requests
took 304 ms before and 79 ms after, with TLS opens falling from 126 to seven.
Parsed balances matched exactly. A lost Gate DELETE response caused one
physical request. An OKX private update during a stalled response body
discarded the read and closed the connection before a fresh request.
The 200-symbol audits ran 254 requests per pass before and after. Across
the initial, drift and post-restore audits, TLS opens fell from 762 to 21.
All 200 execution identities matched. The initial paced audit took
6.51 s before and 6.34 s after. HTX pacing remained the limiting venue.
HTX balance notifications lack a symbol, order ID or trade ID and can
deliver available and total separately. The exhaustive audit still runs
after these notifications. HTX match history requires a symbol.
[HTX account updates](https://huobiapi.github.io/docs/spot/v1/en/#subscribe-account-change)
[HTX match history](https://huobiapi.github.io/docs/spot/v1/en/#search-match-results)

The seven-venue mock replay admitted 3,600 BUYs in 7.45 s and recorded 200
fills and 200 aggregate SELLs in 1.81 s. Verified restore reproduced all
200 fill receipts. During XT's gap, the other six venues confirmed 216
cancellations in 177 ms. XT confirmed its original 36 after reconciliation.
The emergency halt and all venue balances were preserved. Twelve forced
process deaths also passed, including nine verified binary restores. Three
contradictory venue images recorded confirmed fills and made zero further
mutation calls.

While paced account inspections ran, the writer committed 50,300 market
updates in batches of 50 at 2.62 ms median and 5.01 ms p95.
3,065 distinct tests passed across 117 live test modules and the exchange
and boundary suites. Ruff and strict mypy passed on 187 files.

Trading remains paper-only. The production binder and sender are still
disabled. Real readiness needs separately authorized identity and account
mode checks, measured fee and settlement behavior, independently verified
cancel finality, and the observed 48-hour soak. Funded journals remain
build-bound. C++ profiles were deferred.

Python implementation digest `da0439e12ee1999d3025d790d69fb1981c9164211469e918d99f5e375cf1a90d`.
Verified evidence digest `80b8558980dc0d1ad2c780068cec60aa097693bbb128d9c6a8d11ecdced5430d`.
Local checks and binary proof are under `/opt/grid-runs/private-rest-reuse-20261230-ZAw1WxpR/`.

## Server reboot recovery, priority backups and steady valuation · 2026-12-30

A new supervisor takes an exclusive lease on the persistent workspace. The
same owner releases the lease after its admitted work finishes. After a hard
stop between synchronization and rename, a complete pending venue image can
finish publication only if its digest, run, accounts and archive identities
match and its revisions and retained history advance consistently. A torn or
conflicting image stays on disk and the supervisor reports a recovery hold.
An interrupted monitor publication is archived under the new session. The
operator monitor starts from the reloaded owner and the old session's input
cannot authorize a command.

The owner always reopens paused. It reconciles previously working orders and
new fill receipts before allowing explicit resume. A clock behind the durable
journal refuses startup and leaves the trading journal unchanged. With the
approved build and configuration, reopen the same persistent state and
workspace with the host clock synchronized.

```bash
gridctl live --state /absolute/grid/state --config /absolute/grid/config.json \
  supervise --workspace /absolute/grid/work
```

After a reboot, confirm the new session in the binary monitor, reconcile the
working orders, review fee and balance receipts, and use the existing
confirmed resume command. Preserve both paths together. A restored financial
journal still needs the compatible venue workspace or its independently
verified account state. A torn venue image requires inspection before
recovery. The replay test killed real local processes and started fresh
processes. Physical power-loss behavior and automatic service startup still
need validation.

The seven-venue reboot drill interrupted publication after 3,600 BUYs and
200 simulated executions. The fresh process recovered exactly 200 durable
fills and 3,400 working orders, ignored the old resume packet, and sent zero
mutations. An independently verified binary backup and restore reproduced the
original prefix and fill identities. The one-venue regressions exercised a
torn image, a clock rollback, and a fresh confirmed resume that submitted
exactly one aggregate SELL. Twelve additional process-death cases still
produced nine verified restores. In three cases with contradictory venue
evidence, fills could be recorded while further mutations stayed held.

The financial writer captures a durable journal prefix for backup. A separate
thread verifies the copied files against its expected receipt. The writer
rechecks the copied file identities before appending the successful backup
audit. Failure retains the evidence and prevents dispatch. On the 200-market
paired benchmark, emergency control acknowledgement took about
764 ms before and 185 ms after. Cursor calls took 587 ms before and
3.1 ms after. The priority control now commits while verification runs.
Prefix copying remains serialized. The periodic backup step joins
verification before scheduling its next withdrawal wave.

In paired 200-position tests, exact per-allocation valuation arithmetic reused
its last result only when all calculation inputs matched. Each tick still
checked fresh quotes, executable depth, price limits, and order certainty.
Stable-bid supervisor steps improved from 24.51 to 22.16 ms median. With all
200 bids changing per step, median latency was 37.54 ms in both versions.
Venue totals, balances, fill identities, and the independently verified
restored journal matched.
[Valuation evidence](/opt/grid-runs/steady-valuation-20261230-mnm5bknr/PERFORMANCE.md)

A private stream also verifies the REST and WebSocket clients agree on the
native UID when either client supplies one. Split or missing bindings now
fail before token or WebSocket use. This decision was reproduced on mocked
accounts across all seven venues and after reconnect.
[Account identity evidence](/opt/grid-runs/paired-native-identity-20261230-dC4DcUiY/README.md)

Repeated unscoped updates during recovery can supersede an audit. A bounded
quiet interval after repeated conflicts retained the exhaustive proof and
reduced discarded HTX requests from 37 to 21 across four 29-symbol mock
bursts. One workload took 82 ms longer after the change. A stream gap
bypasses the interval. The one-second retry bound limits deferral, while
a full audit still needs enough time to finish against a stable observation.
Healthy peer cancellations completed during the tested HTX backlog.

While paced account inspections ran, the writer committed 49,200 quote
updates in batches of 50 at 2.66 ms median and 8.91 ms p95.
3,084 distinct tests passed across 117 live modules plus exchange and
boundary checks. Ruff and strict mypy passed on 187 source files.

Authenticated account binding and order execution remain disabled. Live
acceptance needs account identity and spot mode, fee and settlement evidence,
cancellation finality, an observed 48-hour soak and separately approved
activation. C++ profile runs were deferred.

Python implementation digest `77fe06ac343f70a56f4c666a2b5000202dda688729dc06e9934aac734ef303e1`.
Verified evidence digest `22fd46951ce5112ccc1fcb410779e2cfa68708fd44b37af4cadbb1da161a36bc`.
Local evidence is under `/opt/grid-runs/backup-priority-20261230-FkDUCR5G/release/`.

## Automatic paper resumption after reboot · 2026-12-30

The systemd paper unit invokes `gridctl live supervise --resume-after-reboot`
with a persistent, matching financial state and venue workspace. The engine
recovers paused and reconciles balances, all working orders, confirmed fills
and any uncertain cancellation or submission. When that proof is complete,
the sole writer can resume an already armed run without a new operator
confirmation. Fresh market rules and book checks still gate each order.
A service shutdown preserves the prior arm. An operator pause, cancellation
control or emergency halt revokes it. Old-session packets are ignored.
An unresolved account leaves the engine held until reconciliation succeeds.
A restored backup copy needs a new operator admission before future automatic
starts can use it.

The review unit is `deploy/grid-paper.service`. Enablement in an isolated
systemd root produced the multi-user boot dependency. The unit requires mounted
state and work paths, an existing approved configuration and synchronized
host time. It orders startup after `time-sync.target` and checks the
synchronization flag before starting Python. The unit retries a failed check
every 15 seconds so delayed synchronization can clear preflight automatically.
It runs as an unprivileged paper service with IP networking
denied. A normal stop lets the main process join its workers and park the
engine before systemd kills any remaining processes.
[systemd boot and mount dependencies](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit)
[systemd time synchronization target](https://www.freedesktop.org/software/systemd/man/255/systemd.special.html#time-sync.target)
[systemd restart delay and failure handling](https://www.freedesktop.org/software/systemd/man/255/systemd.service.html#RestartSec=)
[systemd process shutdown](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html)

The isolated CLI exercise covered an armed start, automatic continuation
after SIGTERM, a previously paused run and an armed torn venue image. The
armed path posted one exact take-profit SELL only after reconciling the fill.
The following start produced no duplicate. The torn image preserved the
prior journal bytes and prevented acceptance. Direct supervisor tests
checked delayed reconciliation of an unavailable account and the restored-copy
admission rule. Unit syntax and enablement were checked with systemd 255.
Host activation and physical-reboot behavior remain unverified.
[Service rehearsal](/opt/grid-runs/paper-boot-service-20261230-cDDSPPNk/README.md)

In the seven-venue hard-stop drill, the original run placed 3,600 BUYs and
filled 200 before its venue snapshot rename was interrupted. After restart
the engine proved all 3,400 remaining BUYs and 200 exact fills, then placed
200 aggregate SELLs automatically. A second restart resumed with zero
duplicate orders. The verified backup restored the exact journal prefix and
stayed paused. The separate composed mock check and 12 additional process
death cases passed, including nine verified restores. During an XT outage,
the other six venues completed 216 cancellations and XT completed its 36
only after reconnection and reconciliation.

A scheduled backup can now service one bounded cancellation wave while its
binary copy is being verified. The verified backup audit waits for the wave's
reconciliation so it cannot invalidate the account snapshot revision.
Verification failure still fences dispatch immediately. In the 126-order
drill, all 108 healthy-venue cancellations reached the invented venues in
about 30 ms while verification remained blocked. XT made zero cancellation
calls. The previous build sent zero while verification was blocked, then
completed the same healthy cancellations on the next step.

With 200 active markets and 3,600 working orders, unchanged account
verification took 5.01 ms before and 4.52 ms after removing repeated scans.
The full mock gateway pass moved from 22.61 to 22.19 ms. Scope, holdings,
working orders and durable fill receipts stayed exact. Venue request pacing
remains the larger end-to-end cost.
[Reconciliation profile](/opt/grid-runs/reconciliation-owner-20261230-WE7N3EyX/PERFORMANCE.md)

The writer committed 49,750 quote updates during paced account inspections.
Batches of 50 took 2.49 ms median and 6.92 ms p95.
3,089 distinct tests passed across 117 live modules plus exchange and
boundary checks. Ruff and strict mypy passed on 187 files.

The unit remains uninstalled. Live execution still requires approved
authenticated account bindings, observed exchange fees and final order
settlement, cancellation evidence and the 48-hour soak. No private
credentials, real exchange calls, deployment or C++ profiles were used.

Python implementation digest `e8eb71994067904d6882bcc18e5de81a65138d1a007ca39fbb0f1966349e7f0f`.
Verified evidence digest `06667c090261c695744aa810332ad1d00c0f7b60fcf7268ed7ed864482894dda`.
Local evidence is under `/opt/grid-runs/automatic-reboot-20261230-oiMjS2X5/verified/`.

## Persistent workspace ownership · 2026-12-30

The paper supervisor holds the same directory open from startup recovery
through shutdown. Recovery and publication of venue snapshots, monitor
state and workspace backups use that directory descriptor. The owner also
checks that its configured path still identifies the held directory before
admitting state changes or dispatching admitted commands. The two local
workspace replacement tests covered both idle time and in-flight snapshot
preparation. Dispatch stopped and the last venue snapshot stayed intact.
The replacement directory received no state.

For a BingX private stream already bound to a verified account, the first
event that supplies a user ID must agree with the bound account. A
conflicting ID invalidates the stream before it can count toward recovery.
Matching and omitted user IDs were tested separately.
[BingX and service checks](/opt/grid-runs/boot-native-review-20261230-nEQEuqXr/README.md)

The seven-venue hard-stop drill again proved 200 exact fills and placed
200 aggregate SELLs after reconciliation. The next automatic restart sent
zero duplicates. A verified restore preserved the journal prefix and
stayed paused. The separate process-death matrix covered 12 cases and
nine verified restores. During the XT outage, healthy venues completed
216 cancellations, and XT completed its 36 after reconnection. A backup
verification stall left room for 108 healthy-venue cancellations in
30.08 ms measured in the paper fixture.

The updated systemd unit passed systemd 255 verification and scratch-root
enablement. The clock check blocked both unsynchronized and unavailable
observations and allowed a synchronized observation. All eight process
recovery tests passed again with this unit. The frozen Python build passed
3,094 distinct tests across 117 live modules plus exchange and boundary
checks. Ruff and strict mypy passed on 187 source files.

During paced mock account reads, 48,400 price updates committed in batches
of 50 at 2.61 ms median and 11.98 ms p95. A separate warm profile of 200
held positions with genuinely advancing timestamps measured a 60.50 ms
median for the feed and supervisor step. Each step appended about 55.5 KB
to the journal and replaced a 1.12 MB mock venue image and a 101 KB monitor
image. A scratch-only quote grouping trial improved its paired full-step
median from 54.72 ms to 53.80 ms. The running implementation retains its
per-venue quote requests.
[Runtime profile](/opt/grid-runs/dirty-quote-200-20261230-Lyvxnezj/STUDY.md)

Host installation and physical reboot testing remain pending. Real
activation requires authorized account access, authentic venue evidence
and the observed 48-hour soak. The checks used invented accounts and
deferred C++ profile runs.

Python implementation digest `398b7d3e1978e61638b86e1bc7ebc2aa3fbb295368b1c3ca58e22ed957ef4a57`.
Verified evidence digest `cd83b59681ae9067071999c4fa836fc90533169d0f7163b9436e07b29e0de272`.
[Release evidence](/opt/grid-runs/workspace-recovery-20261230-3BU6LGXj/release/verify_release.log)

## Cold CCXT account reattachment · 2026-12-30

A caller can stage separate, finite CCXT mock read and order sessions for
each venue before starting the paper supervisor. Startup recovers the
persistent venue image, records fixture provenance, and binds the new
sessions to the same invented account before the first account read.
An already armed supervisor resumes after all required balances, working
orders and fills reconcile. A copied backup retains its independent
admission requirement. The standalone paper service still has no facility
to provision these mock sessions or bind an authentic account.

The 200-symbol composed drill killed the process before the synced venue
image could be renamed. The next process reopened all seven paired
transports during startup. XT's first REST read failed, so only six venues
supplied a recovery proof and the owner stayed held. Once XT reconciled,
the owner verified 200 exact fills and sent 200 aggregate SELLs behind
durable attempts. The next boot sent zero duplicates. A verified backup
reproduced the journal prefix and all 200 receipts. The restored process
reconciled with a fresh set of pairs and remained paused.
[Seven-venue journal verification](/opt/grid-runs/ccxt-cold-boot-20261230-KCMUuBOS/final/verify_cold.log)

Invalid committed venue images now publish a fresh recovery hold with the
refusal reason. This includes a wrong account in an otherwise valid image
and corrupted binary content. A damaged retained archive also starts a
fresh held report and records the refusal in the journal. An absent venue
file fails the service and CLI preflight before a supervisor session starts.
[Process and archive checks](/opt/grid-runs/cold-monitor-20261230-yJ92JKXr/README.md)

The existing binary writer now assembles each canonical snapshot without
the intermediate concatenations of its large values. In 64 alternating
200-position quote refreshes per variant, median assembly took 3.51 ms
before and 3.06 ms after. Median feed plus step was 62.96 and 62.98 ms.
The same 1,117,856 bytes reached the venue file in both cases. Cold and
cached assembly produced byte-identical snapshots, and the benchmark
recovered the exact backup prefix and all 200 fill receipts.
[Paired runtime profile](/opt/grid-runs/ccxt-cold-boot-20261230-KCMUuBOS/final/snapshot_pair.log)

During paced account inspections, 50,350 quote updates committed in batches
of 50 at 2.48 ms median and 5.79 ms p95. The separate twelve-process crash
matrix verified nine restores. The frozen Python build passed 3,097 distinct
tests, and Ruff and strict mypy passed on 187 source files.

The service remains uninstalled. Host reboot validation, authentic account
identity and fee evidence, cancellation finality, and the observed 48-hour
soak remain open. C++ profiles were deferred.

Python implementation digest `b2d70df4ff99c7ce65a27f8daefe00fa7854c06f517f894668c57cbc278cd4d5`.
Verified evidence digest `18266bbf6c1689fb4b698814cc86ec0f3ee8bd5b4fe02ffbc92492adc1b63e52`.
[Release evidence](/opt/grid-runs/ccxt-cold-boot-20261230-KCMUuBOS/final/verify_release.log)

## Emergency withdrawal during reboot recovery · 2026-12-30

The supervisor publishes its new session while startup is held, before the
first account read and first backup. A confirmed emergency halt can use
that session during either operation. The supervisor can withdraw admitted
orders while backup verification runs and reserves the verification audit
until the withdrawal's account read settles. Starting that cancellation
wave consumes its pending interrupt so the subsequent settlement read can
finish. A newer emergency control can interrupt it again.

If an emergency cancellation loses authority before its attempt commits,
the writer leaves previously verified peer proofs intact. A venue with a
current full-account proof can admit its bounded cancellations in one
batch. An interrupted account still needs a separate exact open-order
proof per symbol before withdrawal. A formatter timeout holds that venue's
uninvoked requests. The healthy venue completed its wave before that timeout.

Two 200-symbol seven-venue process-kill drills interrupted the venue image
publication after 200 simulated fills. One delayed the first account read.
The other held the first backup verification. Each accepted the emergency
control from the new boot session, reached all six healthy venues in
about half a second at 120 simulated requests per second per venue, and
waited for XT to reconnect before invoking any XT cancellation. Both
drills eventually confirmed 3,400 exact cancellations, sent zero new
placements, and restored the exact binary journal prefix and 200 fills.
The startup backup drill also verified that 146 XT attempts were recorded
as uninvoked before they were eligible for a fresh attempt.
[Binary recovery and withdrawal verification](/opt/grid-runs/boot-priority-20261230-4CEnoT04/final/verify_priority.log)

In the paired 200-symbol withdrawal benchmark, grouping a venue's proven
requests completed the same 877 cancellations across six healthy venues.
The injected Gate order-format refusal remained outside the attempt batch.
Durable attempt records fell from 54 to 6, reducing journal bytes from
737,638 to 559,264. Median CPU time fell from 265 to 178 ms. Median wall
time during concurrent validation fell from 557 to 225 ms. An independent,
quieter trial measured 217 and 148 ms. All variant replays matched the
order identities and balances and verified their restore prefixes.
[CPU and journal profile](/opt/grid-runs/withdrawal-profile-200-20261230-nxlZWcLd/REVIEW.md)

The frozen build passed 3,100 distinct tests. Ruff and strict mypy passed
on 187 source files. The quieter paced account-read rerun committed 49,150
quote updates in batches of 50 at 2.66 ms median and 6.19 ms p95. The
concurrent validation run measured 5.55 ms median and 35.97 ms p95.

The durable arm permits automatic resumption after reboot once account
proofs are complete. A subsequent private-stream gap still requires a
confirmed resume after automatic reconnect and reconciliation. This was
checked individually on all seven mock streams. Host installation and
physical reboot, authentic account settlement and cancellation evidence,
and the observed 48-hour soak remain open. C++ profiles were deferred.
[Post-boot stream-gap checks](/opt/grid-runs/ccxt-post-boot-gap-20261230-emWrCaFO/README.md)

Python implementation digest `e71c2a602f61db5724368db7301a10f9b55f07c65520d99fd7b15f83332d1916`.
Verified evidence digest `7e1c4ae733605b45bea0bb1f30a0cdc1206c33fddbe225a896b6cb9ae7980cef`.
[Release evidence](/opt/grid-runs/boot-priority-20261230-4CEnoT04/final/verify_release.log)

### P12 listing comparison · offline research only · 2026-12-30

The listing experiment and its matched USDT controls are described in
RESEARCH_SWEEP.md. The C++ study uses synchronized, dated U and Q counts
and freezes an integer BUY step separately from the local 8% TP. The Python
live owner has no new all-quote input, strategy admission or trading
authority. Ten native checks and 32 targeted offline checks passed on
the launch build. The funded fixtures compare optimized and direct
ranking, SELL price against the actual average BUY, and checkpoint
continuation. These checks do not establish parity with a live venue.

## Reboot handoff after a private-stream gap · 2026-12-30

The supervisor retains the existing reboot authorization until its first
healthy ordinary step finishes. A fresh private-stream gap before that
step completes holds dispatch until every account reconciles again.
The first healthy step ends the exception even on a quiet book.
A committed operator stop disarms recovery immediately. After the handoff,
a runtime gap still needs an explicit confirmed resume after reconciliation.

The independent binary verifier checked a cold re-gap on each of the seven
paired CCXT mock venues. Each pass held placement until the full account
proof returned, then generated seven aggregate SELLs under the reboot
authorization. A separate re-gap after the writer approved the first
transport batch left seven durable attempts marked uninvoked. Fresh
account proofs admitted the same seven client IDs for their first sends.
At 200 symbols an immediate XT gap healed before exactly 200 SELLs.
A subsequent gap after a healthy step kept the engine paused. An
independent current-session operator pause during the 200-symbol boot
recovery produced zero SELLs. Both large drills restored their exact
journal prefixes and 200 distinct fills.
[Handoff and backup verification](/opt/grid-runs/boot-handoff-20261230-IYWCXDe6/final/verify_handoff.log)

The paper matcher can skip order grouping for a fresh two-sided quote
only after it establishes that no active limit crosses either side and
that no order needs timer processing. Crossing prices, due or pending
cancels, delayed activation, and sequence-bound executions still take
the ordinary price/time path. The deterministic differential matched
2,592 quote updates, 1,194 cancellations, 1,303 timer advances and
1,840 fills, including the exact book, funds and next-event timestamp.
[Matcher validation and original profile](/opt/grid-runs/resting-quote-pairs-20261230-Vkaz9CJK/REVIEW.md)

In the quieter repeat on the frozen build, 200 refreshed symbols used
5.29 ms median matcher CPU before the change and 4.63 ms after. Median
feed plus step was 63.24 ms and 63.61 ms. Seven-symbol whole steps were
48.51 ms and 51.49 ms in that repeat. The measured gain is in the paper
matcher. A separate paced private-read drill committed 47,900 quote updates
in 50-quote batches at 2.93 ms median and 7.72 ms p95. The frozen build
passed 3,102 tests, and Ruff and strict mypy passed on 187 source files.
[Release performance and verification](/opt/grid-runs/boot-handoff-20261230-IYWCXDe6/final/verify_release.log)

The service remains uninstalled. Host reboot validation, authentic venue
settlement and cancellation evidence, and the observed 48-hour soak
remain open. This work used invented accounts and deferred C++ profiles.

Python implementation digest `3a014ab109a6bc127bc56390f592bfd116a2d2a3cae6e9785893aaff6ebe4a32`.
Verified evidence digest `be774166df793e820e87166c508f7dbb90db7c015dc56055df22b2abbaee0651`.

## History scheduling, book recovery and ranking cost · 2026-12-30

The P12 public supervisor commits ready books from every connected venue
before admitting historical pages. Each venue can deliver up to eight
pages in a pass. The supervisor checks priority controls after each
committed page, and queued pages retain their cursor and wake the next
pass. A current emergency can dispatch its cancellations while background
history waits.

The 200-symbol mock comparison started with 3,600 working BUYs and one
720-hour backlog page per symbol. The elapsed time to commit books on
all seven venues fell from 2,037 to 25 ms. The emergency halt committed
2,325 ms after publication on the previous path and 226 ms on the new
path. The old path admitted 200 history pages before the halt. The new
one admitted one. Both eventually admitted the same 144,000 closed-hour
observations, confirmed all 3,600 cancellations, matched independent
venue balances, and restored their own exact binary journal prefixes.
[History and control benchmark](/opt/grid-runs/public-history-priority-20261230-B5WBLOdP/final/verify_market.log)

Both paper strategies check executable prices and quantities when a
WebSocket or REST book shares the last accepted exchange timestamp.
Equivalent numeric formats and changes to a separate price reference
retain the book's existing age. Changes to executable depth, including a
shorter snapshot with an identical prefix, hold the affected book until a
newer observation. Price-reference permissions still use their own
validation. In the intercepted OKX nonce-gap replay, the prior path
sent 18 mock BUYs against the old quote. The current path sent zero.
[Public transport and MR book verification](/opt/grid-runs/market-gap-equal-clock-20261230-Jpz3LuSI/README.md)

Fixed-tick ranking sums exact integer price and amount ticks before
scaling to the quote currency. The existing fallback still handles
significant-digit precision and custom rule types. In 48 alternating
warm batches on eight spawned workers, ranking 420 eligible markets
across seven venues took 15.47 ms median before and 6.79 ms after.
Summed worker CPU fell from 47.45 to 9.74 ms. Scores, the 200 funded
positions, and all 200 restored fills matched. The 22,200 ordinary,
significant-digit and wide-step arithmetic cases preserved exact scores
and refusal outcomes. A separate actual-source comparison measured
scheduled review ticks at 108 and 96 ms.
[Ranking and binary parity evidence](/opt/grid-runs/integer-rank-pairs-20261230-oVxwtYf1/REVIEW.md)

The frozen build passed 3,107 tests, with Ruff and strict mypy green on
187 source files. The seven-venue startup exercises repeated the
200-fill restore, immediate private re-gap, and no-duplicate SELL
checks. During paced private reads, 46,100 quote updates committed
in batches of 50 at 3.31 ms median and 16.46 ms p95 under concurrent
validation.

The staged systemd unit remains uninstalled. Physical reboot validation,
authenticated venue settlement and cancellation evidence, and the
observed 48-hour soak remain open. All account sessions were invented
and C++ profiles were deferred.

Python implementation digest `6d82637ef6f8f719d2143afa68dfad9c9a2f55b5415a9b9b821ebeac0b50942d`.
Verified evidence digest `c731edf5f40a3546bcede6e23594136981d6961aaf2c174901ec10649118dfc7`.
[Frozen release evidence](/opt/grid-runs/public-history-priority-20261230-B5WBLOdP/final/verify_release.log)

## Shared boot ownership and priority during backup copying · 2026-12-30

The staged paper service uses writable shared `/tmp` for the existing
account locks. Run operations on the same paper account as the service
UID. In the independent process drill, separate private `/tmp` mounts
let two processes using the same UID, venue and invented account resume
separate workspace copies. A shared mount made the second owner refuse
at the account lock with its journal intact. After the first process
exited, the next process obtained the same lock and reconciled before
resuming. [Account lock drill](/opt/grid-runs/paper-shared-account-lock-20261230-d7tCaCPu/README.md)

The exact isolated service command needs the existing supervised
configuration, its referenced profile and source files readable by the
service UID. A relative `profile_path` resolves beside the configuration.
Use the configuration that armed the existing state, with its per-venue
request budgets and `supervision` settings. The ordinary P12 research
example needs those settings before it can drive the supervisor. The
unprivileged rehearsal exercised the initial resume, one aggregate
SELL, SIGTERM park, and a second launch without a duplicate SELL. A
separate halt-before-SIGTERM test came back paused and canceled its old
orders. [Unprivileged command rehearsal](/opt/grid-runs/grid-unit-unprivileged-20261230-k08F5u0H/final-release/README.md)

The financial writer captures only the current sequence, byte count,
source file identity and chain digest. The background backup task
copies this exact prefix and verifies the full copy. The writer rechecks
the source and backup identities before recording success. An interrupted
or failed copy leaves its artifacts, blocks dispatch and cannot produce a
verified receipt. The owner still joins admitted backup work before
closing its state and workspace.

A deliberately stalled periodic copy on the 200-symbol workload used
the same 3,600 working BUYs and a 13.3 MB backup prefix before and
after. While the copy waited 1.8 seconds, the old path confirmed zero
cancellations and held a batch of 50 fresh quotes for 1.84 seconds. The
final build reached 878 healthy-venue cancellation calls within the
stall and committed the quotes in 3.8 ms. The halt reached the writer
in 647 ms during the loaded release drill. Both runs eventually
confirmed all 3,600 cancellations, retained their exact backup prefixes
and ended with identical per-venue funds.

When canceling a working order or preparing a portfolio-exit SELL, the
writer now updates only the allocation it already owns. The standalone
strategy helpers still detach input. Both paths apply the same checks for
ownership, order finality, minimums, reservations and fees.
Two paired 200-market tests shortened the portfolio-exit wave from
2.36 to 2.24 seconds and from 2.70 to 2.06 seconds. Their allocations,
order terms, balances, fees and 400 recovered fills matched. The ordinary
local take-profit replacement used the same CPU time within these samples.
[Portfolio-exit profile](/opt/grid-runs/normal-settlement-20261230-LdTlgo8b/REVIEW.md)

The frozen build passed 3,109 tests across 117 live modules plus the
exchange and boundary suites. Ruff, formatting and strict mypy passed.
The 200-symbol restart drill confirmed 200 fills and 200 aggregate SELLs
with zero duplicates. Twelve separate process-death cases produced nine
verified backup restores and three verified send refusals. The paper
unit passed syntax and enablement in an isolated systemd root. Physical
server reboot, live account reconciliation and the 48-hour soak remain
open. The host service remains uninstalled and C++ profiles were deferred.

Python implementation digest `bc26c03c810133ddb7d49619a5372cf254005c6e747ff009ac189898c63c97f6`.
Verified evidence digest `6550d89fea929e9336daecfe7b688443a3bb778706fbcd295987d5e08e6f656b`.
[Release verification](/opt/grid-runs/backup-copy-priority-20261230-lrFT9Ove/release/logs/verified.log)

## Periodic backups during trading and fee isolation · 2026-12-30

The supervisor starts one periodic backup at a time. Its copy and
verification run while normal market updates, account reconciliation
and dispatch continue. A successful backup audit commits between
supervisor steps, so it cannot change the writer revision of a read
or order batch in progress. A failure still revokes send authority
when discovered. Startup and explicit backup calls wait for their
verification, and shutdown joins admitted work.

In the published-input rehearsal, the supervisor started with 3,600
BUYs on 200 symbols across seven invented venues. A fixed 2.5-second
verification stall delayed all 200 book updates to 3.73 seconds on
the previous build. The final build admitted them in 199 ms and
placed 200 aggregate SELLs after their confirmed fills in 1.14 seconds
from input publication, down from 4.13 seconds. Both runs had the same
order terms, individually funded venue balances, and 200 fills in a
verified exact binary restore.

Account reconciliation rejects a BUY whose aggregate BASE fees consume
its entire fill before applying any settlement for that venue. Gross,
net base, and quote fees must also fit the ledger's configured quanta.
A matching reported account balance cannot substitute for those checks.
The cold-process reproduction previously failed the writer. With the
fix, the other venue completed 18 cancellations while the bad venue
stayed held. Its corrected fee restored exactly 0.998 base from one
fill, allowed 17 withdrawals, and survived a second independent reopen.
[Fault rehearsal](/opt/grid-runs/fee-recovery-isolation-20261230-n40pmS9A/README.md)

The separate ordinary pair TP profile used six waves of 200 canceled
and replaced SELLs. It checked the prior SELL was terminal before
each replacement. All four runs matched financial records and their
respective exact binary backups. A tested price comparison saved about
4 ms of helper CPU per wave, below the measured variation of the
whole step. The candidate stayed outside this release.
[Ordinary TP profile](/opt/grid-runs/ordinary-tp-20261230-g52RXmdg/REVIEW.md)

The exact unprivileged unit command repeated an armed restart with one
aggregate SELL and zero duplicates on the next launch. An emergency
halt persisted through SIGTERM and the next launch confirmed all 18
cancellations. Both restored journal prefixes verified exactly.

The exact staged paper command currently supplies only built-in
invented accounts. An isolated process seeded with seven paired CCXT
mock sessions recovered none through this command because it had
no attached private sessions. It preserved the existing arm, stayed
held, and sent zero orders. The injected seven-pair supervisor tests
exercise a separate attachment path. The CLI still needs an approved
pre-start account transport handoff and real venue evidence before
it can recover authenticated sessions.
[Standalone command rehearsal](/opt/grid-runs/grid-unit-runtime-release-20261230-Ff3tD0KU/README.md)

The frozen build passed 3,111 tests across 117 live modules plus the
exchange and boundary suites. Ruff, formatting and strict mypy passed.
The seven-venue reboot exercises again verified 200 unique fills and
200 first-resume aggregate SELLs without duplicates. Twelve process
deaths produced nine verified restores and three independently checked
send refusals. The host unit is uninstalled. Physical reboot, real
account reconciliation and an observed 48-hour soak remain open.
This validation deferred the C++ profiles.

Python implementation digest `1d7dc285d8f7d5743856f469645955dea83327f1272f0436ec0b900c7c958b8a`.
Verified evidence digest `a09be38c5f7775541956f49ac64eef572c75fbf01b509c70e091833ac8304f49`.
[Frozen release verification](/opt/grid-runs/periodic-backup-runtime-20261230-w7zsxIB5/release/logs/verified.log)

## Paired account handoff before reboot recovery · 2026-12-30

An explicitly supplied in-process paper account provider can attach
independent CCXT reader and sender sessions before the existing live
command starts reconciliation. The hook uses the same parser,
supervisor, binary writer and shutdown path as the standalone command.
It has no command-line or configuration setting. The paper service
still runs with network access denied. The default entry point has no
private account provider.

The writer can automatically resume a fixture-bound run only when
every durable venue has a current sender binding and the account
reconciliation is complete. A missing or read-only pair leaves the
prior arm intact but keeps the run paused. The binary status reports
`missing_fixture_senders`. A private pair whose start is refused
closes and stays fixture-bound. Healthy peers can reconcile and
cancel their own orders. A provider that fails before startup closes
the sessions already attached without changing the venue image or
committing a resume.

The attached reader's roster also limits placements on its paired
venue. Both the standardized symbol and the raw exchange product ID
must match. A market outside that scope can remain visible in the
public catalogue without consuming a ranking slot or BUY reservation.
The writer rechecks the same scope before it records a placement
attempt. Cancels keep the existing order binding and independent
account evidence checks. This covers a reproduced case where a new
public listing could previously reach the mock sender and then fail
all private reconciliation for that venue.

The reader roster is fixed for its session. A market newly seen in the
public feed needs an updated independently supplied roster before that
venue can trade it. Dropping a known active order's market from the
reattachment roster leaves that venue held until its order is proven.

The 200-symbol rehearsal used the actual command parser with a trusted
mock provider and the paper service's absolute paths in isolated
processes. A seed process stopped after 3,600 acknowledged BUYs and 200
independent fills. The next attached process proved all seven accounts,
posted the 200 fills, and then resumed and placed 200 aggregate SELLs.
A second attached process proved all seven accounts and placed zero
orders. The standalone command kept all seven accounts held, and a
deliberately failed provider closed all 14 transports without changing
the journal or venue image. The backup restored an exact 18,968,139-byte
prefix through sequence 675 and remained inactive.
[Exact CLI and binary rehearsal](/opt/grid-runs/grid-cli-attached-seven-20261230-cfhEtpFb/README.md)

Two roster regressions covered an absent symbol and a conflicting
raw exchange ID. Both left the affected market visible with zero BUY
reservations or attempts, while covered orders on OKX and Gate could
be canceled by their exact exchange IDs. Missing, read-only or refused
send authority preserved the existing arm and let a healthy peer
cancel all 18 orders during recovery.
[Account attachment and roster fault checks](/opt/grid-runs/prestart-private-roster-20261230-1s3VxADt/README.md)

The repeated 200-symbol profile on the previous build measured median
reconciliation times of 22.94 ms for seven wallets, 26.39 ms for one
symbol-scoped read and six wallets, and 50.16 ms for seven scoped reads.
A scratch route-lookup change saved about 0.23 ms in the helper and
did not improve the full path. It stays outside this release.
[Incremental private sync profile](/opt/grid-runs/incremental-200-20261230-6sOfrJEb/REVIEW.md)

The host unit remains uninstalled. A production private provider and
send authority still need their own account, venue and settlement
validation. Physical server reboot and the observed 48-hour soak
remain open. This round used mock accounts and deferred C++ profiles.

The frozen release passed 3,117 tests across 117 live modules plus the
exchange and boundary suites. Ruff, formatting and strict mypy passed.
The release verifier independently decoded both CLI restarts, the raw
backup, the 200-symbol periodic backup workload and the process-death
and XT outage drills. Unit syntax and isolated-root enablement passed.

Python implementation digest `9a0d6ad06a1c77cdd04a83d7bf2b857402b11040b799f0f81db6fb2e1521146f`.
Verified evidence digest `fd9cc3fde5a6696703f2df5218c3153a20b2c855c657e778299614a9849b7856`.
[Frozen release verification](/opt/grid-runs/cli-startup-account-handoff-20261230-mrR94M9F/final/logs/verified.log)

## Private roster expansion and public quotes during account reads · 2026-12-30

A caller-supplied paper account provider can enlarge a running paired
roster in place. It must retain every existing symbol and native ID.
The writer records the additions and fences placement until it has a
complete proof from the new private stream epoch. The existing reader
and sender sessions, order bindings and funding remain in place. The
ordinary ranking cadence admits any newly eligible markets. An old
or partial proof cannot clear the fence. A clean update preserves the
existing run authorization. A failed account read or an operator stop
uses the ordinary hold and resume controls.

Both merged seven-venue drills enlarged 140 active markets to 200.
They retained 2,520 working orders, including seven aggregate SELLs,
and seven confirmed fills. The next hourly review added exactly 1,080
BUYs. When XT's widened proof was withheld, all placements held while
the six peers supplied proofs. The run stayed paused after XT recovered
until confirmed resume. Both backups restored exact journal prefixes.
A fresh process supplied the expanded roster, proved all seven venues
before automatic resume, and kept 3,600 working orders with zero sends.
[Roster expansion and reboot drill](/opt/grid-runs/grid-paper-roster-expand-20261230-1avuq0Tb/README.md)

P12 public subscriptions on paired paper venues can publish one bounded
quote batch per private-read poll. Priority controls are polled first.
An account proof can advance over contiguous book-only records. If a
quote changes modeled funds or orders, that venue's in-flight proof is
discarded. The next ordinary step saves the changed venue image before
reconciling it. Other venues retain their independently proven state.

Across three controlled private-read stalls of 250 to 650 ms, all 200
public books committed in 86 to 87 ms on the merged build. The prior
build took 339 to 1,203 ms and committed none before the stalled read
released. Both runs matched all 600 quote payloads, ordered attempts,
seven venue balances and 200 restored fills. A crossing-quote run
withheld the affected stale proof, retained six healthy venue proofs,
and restored exactly 201 fills after the corrected read.
[Public quote timing and fault replay](/opt/grid-runs/public-private-200-20261230-vhRbwoeK/REVIEW.md)

An expanded scope remains a caller-supplied attachment. A fresh process
needs the complete roster again. The standalone paper unit still has no
production provider. Authenticated venue recovery and execution, host
installation, physical reboot and the observed 48-hour soak remain
open. C++ profiles were deferred.

The frozen build passed 3,121 tests across the 117 live modules and
the exchange and boundary suites. Ruff, formatting and strict mypy
passed. The release verifier checked both expansions, the fresh-process
reattachment, both public-quote timing and settlement paths, and the
200-symbol boot, XT outage, periodic backup and process-death drills.
Unit syntax and isolated-root enablement passed.

Python implementation digest `efafbfaa8820f4a2656d425b2b76193326731aac6fc590df983c7ef3c01fe681`.
Verified evidence digest `c95a5a32fa44421a53ccaec6d89c7d193d3429b34a165b0605c00ce6ee9603cd`.
[Frozen release verification](/opt/grid-runs/account-scope-and-book-priority-20261230-T3q0FXcZ/final/logs/verified.log)

## Durable private roster at restart · 2026-12-30

The single Python writer records a paired paper account's initial symbol and
native ID roster before enabling its sender. In-place expansion records only
the new bindings. Replay reconstructs the roster from those binary audit
records. On a cold start, the provider must supply every recorded binding.
A matching roster can reuse the existing receipt. A strict superset receives
a new receipt and goes through the same exhaustive startup reconciliation.

A missing or remapped binding closes that venue's pair and reports it in
`missing_fixture_senders`. The existing restart arm survives and automatic
resume waits. Healthy peers can reconcile and retain their cancellation
authority. The regression uses dormant markets to distinguish a roster check
from the existing checks on working orders and confirmed fills.

Three independent cold processes opened copies of the 200-market workspace
after its 140-to-200 expansion. The full provider reconciled all seven venues
and resumed once. A shortened XT roster and a complete XT roster with one
changed native ID each reconciled six healthy venues and stayed paused. All
three preserved 3,600 working orders, seven fill receipts and the seven venue
balances, with zero sends. All three verified exact binary backup prefixes.

A separate process died by SIGKILL immediately after the seven expansion
records became durable, before any widened proof. Both reopen cases
retained 2,520 working orders and seven fills and verified exact backup
prefixes. The full provider proved seven venues and resumed once. The
stale XT provider proved six venues and stayed paused even though none of
the 60 added markets had traded. Neither case made a new send.
[Seven-venue cold recovery evidence](/opt/grid-runs/grid-paper-roster-durable-20261230-j0XDWGSC/README.md)

A normal-runtime codec profile used 39 recorded journal frames from a
200-market take-profit workload. Serial encoding took 296 ms median wall
time for the corpus, compared with 325 ms for eight warm spawned workers and
346 ms for four. IPC and ordered reassembly outweighed the worker speedup.
Two scalar encoder candidates also produced no meaningful gain. The
comparison matched all 12.26 MB byte for byte, and the runtime retains serial
journal encoding. Independent financial calculations still use the existing
bounded multiprocessing pool.
[Codec profile and binary timing evidence](/opt/grid-runs/codec-normal-20261230-UQJnwR4X/REVIEW.md)

The release passed 3,126 distinct tests across 129 modules. The
Git-dependent ignore check passed in the actual checkout. Strict mypy,
Ruff, formatting and systemd unit syntax passed. The Python implementation
digest is `f65e9076f8c3204466110d1da7ab9b1219d1d5eeaf885aecf67e9f79a4ae6c67`.
[Suite verification](/opt/grid-runs/grid-durable-roster-suite-20261230-tC0uqQR2/logs/verified.log)

The account provider still comes from the embedding caller. The systemd
template has no production provider and remains uninstalled. Authenticated
account recovery, exchange order execution, host reboot and the observed
48-hour soak remain open. This round deferred C++ profiles.

## KuCoin conditional-order inventory · 2026-12-30

KuCoin classic spot has separate untriggered stop and OCO inventories.
The private recovery reader now uses the pinned CCXT GET routes for both
account-wide first pages inside the existing request and revision budgets.
It requires explicit empty items and consistent page metadata before
reading regular orders or fills. Any row or ambiguous envelope withholds
the KuCoin proof. This also applies during symbol-scoped order and trade
reads because those hints cannot rule out a separate conditional order.
The two probes add two requests and ten units of KuCoin rate-limit weight
to these reads.
[KuCoin stop orders](https://www.kucoin.com/en-au/docs-new/rest/spot-trading/orders/get-stop-orders-list) and
[KuCoin OCO orders](https://www.kucoin.com/en-au/docs-new/rest/spot-trading/orders/get-oco-order-list).

The socket-blocked tests exercised the exact signed routes, malformed
pagination, absent proof, a foreign symbol, and a revision change during
inventory. A successful production-shaped observation remains read-only.
The 200-market paired mock found a foreign KuCoin OCO order after
acknowledging 3,600 BUYs. It held placements with six healthy venue proofs
and zero new attempts. After fresh empty inventories it reconciled all
seven accounts. The subsequent fill wave produced 200 unique fills and 200
aggregate SELLs. Independent binary verification matched the restored
15,872,896-byte prefix and all 200 receipts.
[200-market workload](/opt/grid-runs/grid-kucoin-inventory-20261230-L2v8JM2V/logs/top200-oco.log) and
[binary verifier output](/opt/grid-runs/grid-kucoin-inventory-20261230-L2v8JM2V/logs/verified-200-oco.log).

A replay of the earlier paced mock measurements put seven simultaneous
scoped reads at 3.42 seconds, including 3.41 seconds on Bitfinex's five
requests. Repeating warm SDK roster preparation with a scratch shortcut
saved 0.009 ms across seven scoped reads. The shortcut stays outside the
implementation. The runtime retains the wallet bracket and exhaustion
checks that proved the observed financial state.
[Reconciliation pacing and CPU profile](/opt/grid-runs/native-roster-cost-20261230-z0ZozLVW/REVIEW.md)

The release passed 3,136 distinct offline tests across 129 modules, plus
strict mypy, Ruff, formatting and systemd syntax checks. The implementation
digest is `d3f7107679f9fad9c0c42a29313067a047ae301d20c4213308c8a01365112578`.
[Release verification](/opt/grid-runs/grid-kucoin-inventory-20261230-L2v8JM2V/logs/verified.log)

The production account binder and mutation gate remain closed. Authentic
KuCoin account mode, conditional coverage, fee settlement and cancellation
finality still need verified account evidence. This increment used mock
responses and left the systemd unit uninstalled and C++ profiles deferred.

## KuCoin stop-order WebSocket recovery · 2026-12-30

The classic spot session watches stop orders through the pinned CCXT
subscription on its existing private socket. Readiness requires a matching
stop-topic ACK in addition to the ordinary order, execution and balance
subscriptions. A valid stop notification from the bound account, including
one on a symbol outside the strategy roster, invalidates the current proof
and wakes an exhaustive account read. The notification carries no settlement
authority. Both stop and OCO REST inventories remain required. Token
negotiation admits the documented classic spot root and the existing pinned
SDK peer through exact path and host checks.
[KuCoin stop-order WebSocket](https://www.kucoin.com/docs-new/3470139w0) and
[KuCoin classic token API](https://www.kucoin.com/en-au/docs-new/websocket-api/base-info/get-private-token-spot-margin).

Twenty socket-blocked trials interrupted a pending KuCoin rate-limit wait
using a stop notification. The median local callback-to-discard time was
0.078 ms and the observed maximum was 0.108 ms. All twenty discarded the
read before its signer or HTTP request ran. These timings exclude exchange
delivery and the subsequent reconciliation.
[Timing log](/opt/grid-runs/grid-kucoin-stop-native-20261230-fGMVZQDn/logs/preemption-verified.log)

The seven-venue, 200-market read-only mock detected a stop notification
through the documented KuCoin socket and verified both conditional
inventories. Its initial observations matched 200 fills subsequently
posted by the independent paper path. In the drift replay XT alone refused
its contradictory wallet. The exact 14,114,831-byte backup prefix restored
all 200 fill receipts, and the next inspections found no new executions.
[Inspection replay](/opt/grid-runs/grid-kucoin-stop-native-20261230-fGMVZQDn/logs/inspect200.log)

The frozen KuCoin build passed 3,152 distinct tests, strict mypy, Ruff,
formatting and systemd syntax checks. Its implementation digest is
`436288e6e9dce24b334d8555be7233174f120f01a76c213b6e1e2a6f238286d7`.
[Suite verification](/opt/grid-runs/grid-kucoin-stop-native-20261230-fGMVZQDn/logs/verified.log)

## Bitfinex reconciliation after a quiet interval · 2026-12-30

The pinned CCXT limiter retains request debt when its queue stops.
The Bitfinex transport now credits elapsed idle time only after a fully
joined, successful HTTP response that passes the final revision check.
The next queued grant spends the credit, capped at clearing existing debt.
REST and the private SDK session retain the same limiter, request weights
and queue behavior for pending or cancelled grants. Rejected or revoked
responses leave the ordinary pacing in effect.

The five-request mocked audit covered 522 working orders across 29
Bitfinex markets. After a 900 ms quiet interval, median reconciliation
fell from 3,424 ms to 2,705 ms. After a 50 ms interval it fell from
3,425 ms to 3,329 ms. The comparison used two paired samples per arm,
matched request frames and encoded account snapshots byte for byte, and
observed a minimum 674.581 ms between intercepted HTTP dispatches.
[Timing, endpoint references and method](/opt/grid-runs/bitfinex-idle-pacing-20261230-5PDifny8/REVIEW.md)

The seven-venue mock inspection also ran on the merged implementation.
It retained the KuCoin stop callback and both conditional inventory checks.
All 200 fills matched their independent binary receipts. The XT drift was
isolated, and the restore inspection reported zero new executions.
[Merged 200-market inspection](/opt/grid-runs/grid-bitfinex-runtime-20261230-fkAnnZkJ/logs/inspect200.log)

The merged build passed 503 focused transport, stream, reconciliation and
seven-venue tests, plus strict mypy, Ruff, formatting and systemd syntax
checks. Independent binary verification matched the 14,114,829-byte
backup prefix through sequence 642. The implementation digest is
`7e853e2251449517ccd1b7b480b1e422a3a3228933909fcdda954ebf012cccec`.
The production account binder and sender remain disabled, and the host
service remains uninstalled.
[Merged verification](/opt/grid-runs/grid-bitfinex-runtime-20261230-fkAnnZkJ/logs/verified.log)

## HTX cancellation retention and BingX OCO inventory · 2026-12-30

HTX can remove API-canceled spot orders after two hours. The writer now
records the time of a complete cancellation report after the final
quantity is reconciled. Past the documented horizon, exact-ID recovery
skips only those already-final orders. Working orders, unresolved
cancellations and bindings without the durable cutoff evidence still
require current observations. Returned historical HTX matches must match
their exact fill receipts and final terms. A match absent from the rolling
history window leaves the committed quantity, cost and fees intact.
[HTX history contract](https://huobiapi.github.io/docs/spot/v1/en/#search-historical-orders-within-48-hours)

The seven-venue, 200-market restart restored all balances after 3,600
confirmed cancellations. HTX completed 33 mocked requests and skipped
522 expired order IDs, with no new order attempts. The restored journal
matched a 24,017,894-byte verified backup prefix. In a separate paced
200-market mock with a retained HTX partial fill, crossing the cutoff
removed 18 exact lookups. The HTX audit fell from 55 requests and 4.203 s
to 37 requests and 3.431 s, one sample per age. Both reads matched 504
working orders and the same execution digest, with zero new fills. The
fresh audit still uses the documented per-symbol match inventory.
[Restart and exact backup verifier](/opt/grid-runs/grid-htx-bingx-runtime-20261230-n1ZzHB75/logs/verified-aged.log) and
[paced cutoff experiment](/opt/grid-runs/htx-retention-20261230-KQm8Nnx7/REVIEW.md).

BingX full and symbol-scoped reads require an affirmative empty account-wide
OCO first page. The reader uses the native pinned CCXT endpoint within the
existing transport guards and shares the requirement with the financial
writer. Unknown inventory, malformed replies and changed revisions
invalidate the read. Wallet-only updates keep their existing expiration.
The 200-market inspection refused an injected foreign BingX OCO order
after two requests. The other six venues matched their original execution
digests. All 200 confirmed fills matched after binary restore, with zero
new executions.
[BingX OCO contract](https://github.com/BingX-API/api-ai-skills/blob/main/skills/spot-trade/api-reference.md#-get-openapispotv1ocoopenorderlist--query-all-open-oco-orders) and
[merged inspection](/opt/grid-runs/grid-htx-bingx-runtime-20261230-n1ZzHB75/logs/inspect200.log).

The merged build passed 3,167 distinct offline tests across 130 modules.
The corrected BingX request budgets and the boundary test for the
existing local SDK throttler import passed on rerun. Strict mypy, Ruff,
formatting and systemd unit syntax passed. The implementation digest is
`be6a1d77087ad7443c9f7dd42a1cc48f1febc554e16501b4248dd1f41c9860c4`.
The account binder and mutation gate remain disabled and the host unit
remains uninstalled.
[Merged suite and restore verification](/opt/grid-runs/grid-htx-bingx-runtime-20261230-n1ZzHB75/logs/verified.log)

## KuCoin terminal retention and cold recovery · 2026-12-30

KuCoin Classic Spot documents exact-order retention of two days for
cancellations and seven days for fills. The binary owner records the
terminal status and its confirmation time only after a complete report
reconciles final cumulative execution. An order remains in the recovery
lookup plan at the cutoff, and can use its archived binding after it.
Working orders, pending cancellations and older bindings without terminal
evidence still need current observations. A fully posted fill without a
complete terminal order report also stays in recovery until confirmed.
Returned historical matches must agree with the original fill receipts,
including fees. The rolling history can omit already posted matches
without changing balances or posting duplicate fills.
[Exact order](https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-order-by-orderld),
[closed orders](https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-closed-orders), and
[trade history](https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-trade-history)

In a cold-process rehearsal with 200 symbols and seven independently
funded mocked venues, all 504 previously confirmed KuCoin cancellations
remained in the plan at two days. At two days plus one millisecond, the
native-shaped audit took 1.502 seconds for 89 paced requests with zero
exact-ID calls. The two-day plan was counted locally. Composed mock
restart preserved all seven balances and the retained 0.5-unit partial
fill with zero placements or cancellations. A separate process verified
the exact 24,045,669-byte backup and restore prefix through sequence 665.
[Cold-process rehearsal](/opt/grid-runs/kucoin-retention-20261230-oDUkdLD0/REVIEW.md)

In the separate 200-market inspection, all seven initial account proofs
matched 200 durable fills. Injected XT balance drift and foreign BingX
OCO inventory failed closed while the six other venues' proofs held.
The restored inspection posted zero new executions. An independent
verifier matched the 14,116,197-byte backup prefix through sequence 642.
The staged regression run passed 3,171 tests across 131 modules. The
Git ignore check skipped in the staged copy and passed in the checkout.
The first increment's implementation digest is
`3dc810ff4ea59fc750a753a89204ffd769bc1ba9aace56075858d429b8b89673`.
The account binder and mutation gate are disabled. The mock recovery
test leaves trading halted and the systemd unit is uninstalled on this host.
[Paced inspection](/opt/grid-runs/grid-kucoin-retention-20261230-Vol42EEE/logs/inspect200.log) and
[binary verifier](/opt/grid-runs/grid-kucoin-retention-20261230-Vol42EEE/logs/verified-inspection.log)

A follow-up covers an order that partially filled, stayed open, and
became terminal after its earlier execution aged out of KuCoin's
inactive-order match history. When the native terminal response shows
more executed quantity than the returned trades explain, the writer can
include its own receipts for omitted executions strictly older than
seven days. The current order must have the exact existing account,
symbol, client and exchange identity, and provide native cumulative
quantity, cost and fee evidence. Recent missing executions still fail
recovery. The reconciler checks the combined evidence against order
totals, balances and locks. Any newly observed execution needs its own
venue fill record and passes the existing ordering and settlement checks.
In the paired mocked startup, this path reconciled a current cancellation,
released exactly 47.59500063 USDT in reserved principal and fee allowance,
and preserved both committed fills and the original journal prefix. The
native-shaped cases also exercised a fresh execution, a missing recent
execution, a missing cumulative fee, and contradictory cost or fee totals.
[KuCoin regression suite](/opt/grid-runs/grid-kucoin-fill-prefix-20261230-WjjZIfr2/logs/kucoin.log)

The follow-up build's 200-market inspection matched all 200 original
fills and the exact 14,116,199-byte backup prefix through sequence 642.
The cold restart repeated 89 KuCoin mock calls in 1.503 seconds with
zero exact-ID calls. It preserved all seven independent funds and the
one previously committed partial fill, with an independently verified
24,045,693-byte backup and restore prefix through sequence 665.
The implementation digest is
`1f9243879aaaddb10e63e974ddd70762123e8dbbbdaa6eba75d6b13ed43eb0d8`.
[200-market verification](/opt/grid-runs/grid-kucoin-fill-prefix-20261230-WjjZIfr2/logs/verified-inspection.log),
[cold restart](/opt/grid-runs/grid-kucoin-fill-prefix-20261230-WjjZIfr2/logs/cold-restart.log), and
[independent cold replay](/opt/grid-runs/grid-kucoin-fill-prefix-20261230-WjjZIfr2/logs/cold-verify.log)

The follow-up passed 1,082 distinct network-isolated tests across 31
modules, including the checkout's boundary suite. Ruff, formatting,
strict scoped mypy and systemd unit syntax passed. Completed synthetic
test workspaces accounted for 13.15 GiB of reclaimed disk space. The
test reports and standalone recovery journals and backups were retained.
[Test and cleanup verification](/opt/grid-runs/grid-kucoin-fill-prefix-20261230-WjjZIfr2/logs/suite-verified.log)

## Extended private outages and P12 book batching · 2026-12-30

Private WebSocket recovery keeps retrying after the initial backoff grows
to its cap. At the cap it schedules one new subscription after 32 to 40
seconds, subject to longer venue throttle and token cooldowns. Each
subscription uses a new epoch and must pass the existing account proof.
Retries never submit or replay orders. An existing reboot arm can proceed
once the proof returns. A committed operator stop still revokes the arm.

In the 200-symbol, seven-venue hard-stop drill, a fresh process restored
the independent venue image. XT then failed seven subscriptions during
the first boot handoff while the other six account proofs remained valid.
The drill refreshed quotes during the final 38.349-second live timer wait.
After XT recovered, all seven accounts reconciled before the owner placed
exactly 200 aggregate SELLs. There were zero sends while held. A separate
process verified all 200 unique fills and the exact 16,281,246-byte binary
backup and restore prefix. The reconnect-only implementation digest was
`3de71aa5355debd5db972db5f8fe74b453fef5096ad230c40558b028874bf9b3`.
[Cold-start verification](/opt/grid-runs/grid-private-reconnect-20261230-Bw0NllgZ/logs/extended-verify.log)

The P12 supervisor combines ready public books across venues up to the
existing 64-event write limit. A batch checks quote age at submission.
Ready quotes keep priority over queued history, including when a failing
stream requires a placement hold. In the 200-market comparison, each
refresh took four book journal commits instead of seven. Across 32 warm
pairs, the median complete step improved from 53.09 to 51.35 ms for books
with one level per side, and from 128.12 to 125.78 ms for 20-level books.
The first 20-level comparison had higher wall latency under contention
even as process CPU fell. The independent verifier matched the exact
38,344,976-byte restore prefix and all 200 durable fills.
[Paired benchmark and verification](/opt/grid-runs/grid-steady-profile-20261230-pms9SwZ6/REVIEW.md)

The private account read timeout is the larger of the configured proof
age and the ordinary transport timeout, with a 60-second cap. Mutations
use their 15-second default timeout. Half-age
refresh scheduling still starts reads early. Resume and dispatch use the
complete subscribed proof's hard age, with the same race and inventory
checks. The 160-symbol HTX mock completed its initial proof and the next
running audit in 16.709 and 16.698 seconds. All seven balances matched and
no order was sent. The fresh process independently verified the exact
37,735-byte prefix. The scoped network-isolated suite passed 180 tests.
[Paced audit and regression evidence](/opt/grid-runs/htx-gateway-deadline-20261230-CahYW7Fb/REVIEW.md)

## P12-C02-buy5-eqb-base-sell8 paper configuration · 2026-12-30

Use `research/python_mr_p12_c02_eqb.paper.json` with a fresh paper state
and workspace. The normal CLI opened the configuration and completed one
zero-funded supervisor step on seven independent invented accounts.
Set each paper venue allocation independently for funded exercises. A
previously opened workspace keeps the strategy and configuration pinned
to its durable ownership and should reopen with its original profile.
[Configuration binding and CLI result](/opt/grid-runs/grid-paper-c02-20261230-AhuwGcNi/logs/profile-binding.log)

The archived C02 strategy row uses a protected 90-day volatility score
with venue seats and a top 220 selection. At each hourly review the BUY
step is derived from the eligible dated-asset distribution of observed
EQB listing paths over the previous 30 days. Each asset appears once in
the distribution even when several venues carry it. Path-count ties share
one smoothed 3%, 4% or 5% step, which remains fixed for the active cycle.
The grid uses the saved 60% depth and one fixed 8% local take-profit SELL.
The venue and global targets are 5% and 3%. The executable account and
order scope remains spot USDT.

The paper configuration uses current executable portfolio marks. The
archived research row uses `last_known_capped`, separately supplied
historical venue budgets, and a candle execution model. The paper owner
uses the existing quote freshness and fill-confirmation rules. The
configuration records the exact archived study digest and original mark
policy. The public feed counts confirmed closes from eligible non-USDT
spot pairs through its candle reader. Those pairs have no executable
book, order or funding scope. Empty tails that cannot establish the
30-day window leave the affected listing snapshot pending. A verified
positive close is reusable within its 30-day window while its route and
dated asset identities match.
[Pinned C02 research plan](/opt/grid-runs/equity-listing-20261230-w1/runs/24-olhc-listing/plan.json) and
[seven-adapter public boundary tests](/opt/grid-runs/grid-p12-eqb-public-20261230-Xz0CAN3J/verified.log)

The pinned C++ replay and the Python owner matched the smoothed 4% BUY
limits at 96 and 92.16 and the aggregate replacement SELL of two units at
101.61 in the controlled two-fill fixture. The binary owner test kept its
separate one-fill SELL at 103.68 across reopen. A larger funded paper
replay selected 220 of 227 markets across the seven venues and placed
5,014 BUYs. All three configured BUY steps appeared. It recorded 220
fills and one aggregate SELL per position. Independent binary replay
verified 32,120,595 exact backup bytes through sequence 1,759.
[Pinned C++ and Python comparison](/opt/grid-runs/grid-c02-parity-20261230-ZDClQljt/verify-evidence.log) and
[220-market backup verification](/opt/grid-runs/grid-paper-c02-20261230-AhuwGcNi/logs/c02-verified.log)

The open-grid lift check now bypasses the BUY-tail scan when the bid has
returned to or below the existing anchor and no lift is pending. A pending
lift still checks order certainty, fees, quantity and cancellation finality.
The alternating 32-pair benchmark used the same 220 positions, fills and
reservations for both implementations. Median step time fell from 59.59 to
54.03 ms. Feed plus step fell from 82.97 to 77.59 ms. The release digest
was `74a8fb55fa6de4107cd32cb66ecee2a10fa29c664084a2055da5ee5abe4c45a6`.
[Paired C02 profile measurements](/opt/grid-runs/grid-paper-c02-20261230-AhuwGcNi/logs/c02-paired.log)

The same build also passed a paired CCXT fixture across all seven venues.
It confirmed 329 BUYs, then 14 executions and exactly 14 aggregate SELLs
with matching balances. Independent verification checked the exact
1,436,680-byte restore prefix. The integrated regression run passed
3,208 distinct tests across 135 modules with networking blocked. Scoped
Ruff, formatting, strict mypy and systemd unit syntax checks passed.
Completed synthetic test scratch accounted for 2.78 GiB of reclaimed
space while keeping the reports and standalone recovery evidence.
[Seven-venue paired CCXT proof](/opt/grid-runs/grid-paper-c02-20261230-AhuwGcNi/logs/paired-ccxt-verified.log) and
[Integrated test verification](/opt/grid-runs/grid-paper-c02-20261230-AhuwGcNi/logs/suite-verified.log)

## C02 listing, steady journal and emergency recovery · 2026-12-30

The KuCoin C02 listing reader now searches beyond the ordinary 100-minute
tail when that tail cannot supply a valid observed close. A bounded hourly
page locates a candidate within 30 days. A minute page then proves the
exact close time inside the current listing epoch. An empty page or
pre-epoch evidence leaves the frame pending. The spot route permits up
to 1,500 candles per request. The new locator requests at most 720 hours,
and its follow-up checks at most 60 minutes.
[KuCoin spot Kline contract](https://www.kucoin.com/docs-new/api-3470163)

In a pinned CCXT fixture, the old reader made three identical tail
requests and never published a frame for a path with a valid close
11 hours and 36 minutes old. The new reader published on a tail, an
hourly locator and an exact minute request. The path reused that close
on a later frame, held on ambiguous responses, and remained outside
the executable USDT roster. All 168 focused catalogue, minute and
transport tests passed with networking blocked.
[KuCoin reproduction and test evidence](/opt/grid-runs/grid-c02-kucoin-listing-20261230-PuJf4GIO/REVIEW.md)

The checked steady journal path now also applies to ordinary MR ticks.
It skips rebuilding detached order and binding rows only after the
working-order check, with an empty unchanged command queue and the same
review epoch. Changed allocation metadata still takes the full path.
Lifts, reentry and scope exits keep their existing command and journal
checks. A separate reservation partition experiment was rejected after
its paired median step increased from 57.81 to 59.09 ms.
[Reservation experiment](/opt/grid-runs/grid-c02-reservation-20261230-ePquJwar/logs/paired.log)

The integrated 220-market paired replay measured a median step of
55.65 ms before and 50.20 ms after the MR journal optimization. Median
quote feed plus step fell from 78.71 to 73.07 ms. The replay compared
the complete allocation snapshots against the fast path 660 times. A
separate process verified all 220 fills and an exact 32,671,203-byte
restore prefix. The benchmark used network-isolated paper accounts.
[220-market performance](/opt/grid-runs/grid-c02-recovery-review-20261230-7BMdVcTN/logs/paired.log) and
[exact restore verification](/opt/grid-runs/grid-c02-recovery-review-20261230-7BMdVcTN/logs/paired-verify.log)

A persisted emergency halt now resumes verified venue withdrawals even
while a peer is blocked in its account read. The supervisor prioritizes
only venues with queued emergency cancels and a current complete proof.
Each wave independently reconciles again before reporting its results.
A slower healthy venue can qualify on a later pass. An outgoing wave that
cannot advance returns to the ordinary bounded audit. Orders with uncertain
outcomes and orders on the unproven venue retain their existing ownership.

The final network-isolated build tested a process killed with `SIGKILL`
after committing a halt with 126 confirmed orders. On reopen it canceled
90 orders on the first five healthy venues, then 18 more when the staggered
Gate snapshot completed. The next process emitted zero cancels or new
placements. XT retained its 18 held orders throughout. An independent
reader verified 108 distinct cancellation attempts, zero unknown records,
and the exact 846,876- and 857,338-byte restored prefixes. All 101 adjacent
emergency and account tests passed on the final defensive revision
`7bfffb1d98cee0b2f5de2c2f679f1062368fbfe56e0c6ef76d077e07ed8e3395`.
[Independent cold journal audit](/opt/grid-runs/grid-c02-cold-emergency-final-20261230-w2SyC5ic/logs/restore-audit.log) and
[final focused regression](/opt/grid-runs/grid-c02-cold-emergency-final-20261230-w2SyC5ic/logs/final.log)

The network-isolated integration suite recorded 3,214 distinct passes
on build `82c268646cb654f0619a183fe64a21276172c59f4c4dbde4745bc88b8bb58d28`.
The final revision also checked the response shape before admitting an
early durable withdrawal. It passed 143 focused tests, including the
checkout boundary suite. Ruff, formatting, scoped strict mypy and the
staged service syntax passed. The host has no installed paper or live
unit. Private account binding and send authorization remain disabled.
Completed synthetic test files were cleared after verifying the reports
and backup evidence.
[Suite and cleanup verification](/opt/grid-runs/grid-c02-recovery-review-20261230-7BMdVcTN/logs/suite-verified.log) and
[final revision static checks](/opt/grid-runs/grid-c02-cold-emergency-final-20261230-w2SyC5ic/logs/static.log)

## C02 steady processing and book priority · 2026-12-30

The quote- and base-fee forecast now rounds the exact product directly to
whole fee ticks. It adds the existing per-settlement allowance in ticks
before constructing the result. Third-currency conversion still uses the
general exact calculation. In 48 paired samples after the test workers
finished, the 220-position median step fell from 49.26 to 48.32 ms and
feed plus step fell from 72.25 to 71.22 ms. The replay during concurrent
tests also improved the median step, from 53.77 to 53.07 ms, while its
95th-percentile latency increased from 63.72 to 66.39 ms. Both variants
produced identical financial and cycle reports with invented balances and
accelerated mock requests.
[Quiet paired timings](/opt/grid-runs/grid-c02-steady-and-book-priority-20261230-VWjwPo6N/logs/c02-quiet.log) and
[paired timings under test load](/opt/grid-runs/grid-c02-steady-and-book-priority-20261230-VWjwPo6N/logs/c02-220.log)

Fill application reuses the owner's proven terminal order prefix when it
stages a new transaction. Working orders and lot rows still have their own
rollback copies. With 512 settled rows the paired reducer median fell from
118.11 to 55.56 microseconds per fill. At 4,096 rows it fell from 830.66 to
78.88 microseconds. These are reducer timings with equal encoded results.
The integrated fill and restore tests also exercise late fills, injected
failures and exact durable prefixes.
[Retained-order benchmark](/opt/grid-runs/grid-c02-exact-fee-20261230-sqFSTWQW/logs/fill-prefix.log)

C02 retains verified, route-bound listing closes when a peer path leaves the
hourly frame incomplete. Changed identities, expired evidence and missing
paths still require a fresh read. A candle must begin at or after the listing
epoch. Across nine paired mock trials with 200 cross pairs, requests at the
next review fell from 199 to 3, and median time fell from 55.22 to 2.09 ms.
Published counts matched in every trial. The route cache lives in memory,
so a process restart refreshes that evidence.
[Listing rollover comparison](/opt/grid-runs/grid-c02-listing-rollover-20261230-TeD4Lo48/compare.log)

The supervised C02 feed can commit up to 64 fresh books for composed
accounts per turn while an account read is waiting. Catalogue and history
events retain priority over their pending books. In the funded fixture, an
OKX book reached the journal in about 11 ms while Gate's wallet response
was held. The earlier path exceeded the 3-second test deadline. A crossing
book invalidated the in-flight OKX account proof. A new read posted the
one confirmed execution once with zero extra send attempts.
[Proof and exact restore audit](/opt/grid-runs/grid-c02-books-during-proof-20261230-ABtO5gts/verify.log)

On `485e03dc72a7e64019fdfb62c31367e2395afa33356678307b2a63b6599f0bab`,
the large C02 replay admitted 220 of 227 markets with 5,014 BUYs, 220
durable fills and 220 aggregate SELLs. Independent restore verified the
37,466,809-byte prefix through sequence 2,295. On the same build,
the seven-venue mocked CCXT run confirmed 329 BUYs, 14 fills and 14
aggregate SELLs. A separate process verified the exact 1,436,699-byte
restored prefix. The process-kill rehearsal independently checked 108
distinct cancellations while XT was held, with zero repeat sends on the
next restart. The paper CLI also reopened the seven-venue configuration
with zero-funded invented accounts. Authenticated account and order
validation, the observed soak and installed service validation remain open.
[220-market restore](/opt/grid-runs/grid-c02-steady-and-book-priority-20261230-VWjwPo6N/logs/c02-quiet-verify.log) and
[integrated journal audit](/opt/grid-runs/grid-c02-steady-and-book-priority-20261230-VWjwPo6N/logs/restore-audit.log)

The frozen integration run passed 3,488 distinct tests across 147 modules
with networking isolated. The 17 skips required the older C++ library or
research artifacts. An additional deterministic exact-arithmetic comparison
matched all 24,000 fee forecasts to the previous implementation. Scoped
Ruff, strict mypy and systemd template checks passed. This run reclaimed
3.19 GiB of generated test scratch and retained binary restore evidence.
[Suite verification](/opt/grid-runs/grid-c02-steady-and-book-priority-20261230-VWjwPo6N/logs/suite-verified.log),
[fee comparison](/opt/grid-runs/grid-c02-steady-and-book-priority-20261230-VWjwPo6N/logs/fee-exactness.log) and
[cleanup log](/opt/grid-runs/grid-c02-steady-and-book-priority-20261230-VWjwPo6N/logs/cleanup.log)

## C02 reconnect, restore verification and reservation arithmetic · 2026-12-30

The minute feed carries forward each market's latest admitted book time
when it refreshes a venue client. On a process restart the financial
journal supplies that time. Older and equal-time replays cannot renew a
quote. The existing same-stream check still detects conflicting depth at
an equal time. Two pinned CCXT fixtures previously stopped the binary
owner after a valid-age replay. Both now admit the next strictly newer
book. Independent restores verified 8,977 exact bytes and five frames
each, with zero refusal records.
[Pinned SDK reproduction and restore](/opt/grid-runs/grid-c02-quote-floor-20261230-VTlaV1CW/verify.log)

The Gate trade reader checks the native pair, side and unsigned spot
quantity after the unified parser. When present, native executed value
and actual quote must also agree with the exact cost and the market's
quote. A seven-venue mocked recovery posted 12 fills from the other
accounts while Gate's contradictory quote was held. The corrected Gate
response posted its two fills, and confirmed resume admitted exactly 14
aggregate SELLs. Independent restore matched the 1,476,916-byte journal
and verified the order of all 14 fill receipts.
[Gate trade fields](https://www.gate.com/docs/developers/apiv4/en/spot/#trade) and
[seven-venue fault audit](/opt/grid-runs/gate-fill-evidence-20261230-BKMoKObe/verify-fault.log)

Restore binds the source and published copy to their journal and receipt
identities through independent destination verification. It refuses an
intervening file replacement even if the replacement bytes match. Removing
one repeated source scan reduced the median for nine paired restores of the
37,466,809-byte C02 journal from 5.52 to 3.71 seconds. All restored journals
and receipts matched exactly.
[Restore measurements and identity checks](/opt/grid-runs/grid-c02-restore-binding-20261230-qHYABDVi/paired.log)

For unspent BUY orders, reservation checking reuses the exact sum of
matching immutable amount, price and reserve terms. The bounded cache
contains only that arithmetic. Open order certainty, settled fees, current
balances and currency quanta still check on each evaluation. In 48
paired 220-position samples the median step fell from 48.27 to 46.89 ms.
The book feed plus step fell from 70.48 to 69.28 ms. A separate
comparison matched all 3,360 outcomes and refusals through warm reuse,
partial fills, cancellations and changes in currency quanta.
[Reservation timing](/opt/grid-runs/grid-c02-reservation-floor-20261230-tTSzf1Ou/logs/paired.log) and
[exact financial comparison](/opt/grid-runs/grid-c02-reservation-floor-20261230-tTSzf1Ou/logs/exactness.log)

The combined build `dc91571ead7e4e38153be9e0bb742628a01c7fd285a67324c9a3c96505914c68`
resumed an armed C02 process after `SIGKILL` with 220 funded markets and
5,014 confirmed BUY submissions in its journal. After independent
startup reconciliation it posted the next 220 executions. An independent
reader verified all 440 fills and the 26,137,629-byte restored prefix.
It found one automatic resume, 220 confirmations of final cancellation
before replacement SELL attempts, and zero BUY attempts after restart.
The seven-venue Gate fault replay independently matched a separate
1,476,932-byte prefix on the combined build.
[Armed-process restore audit](/opt/grid-runs/grid-c02-reconnect-restore-reserve-20261230-P0k7abjS/logs/c02-boot-audit.log) and
[Gate restore audit](/opt/grid-runs/grid-c02-reconnect-restore-reserve-20261230-P0k7abjS/logs/gate-restore-audit.log)

The network-isolated regression suite passed 3,517 distinct tests across
147 modules, with 17 C++ and research-artifact tests skipped. Ruff, strict
mypy and systemd template validation passed. The run reclaimed 3.20 GiB
of generated test scratch and retained the verified journals. The paper
process recovered with invented accounts. Authenticated reconciliation and order evidence,
installed systemd reboot, and the observed 48-hour soak remain open.
[Combined regression verification](/opt/grid-runs/grid-c02-reconnect-restore-reserve-20261230-P0k7abjS/logs/suite-verified.log) and
[cleanup log](/opt/grid-runs/grid-c02-reconnect-restore-reserve-20261230-P0k7abjS/logs/cleanup.log)

## C02 paced dispatch and account recovery · 2026-12-30

A queued public book now defers a placement for the same symbol before it
consumes the venue's paced request slot. Final authorization still checks
the current book, financial state and account proof immediately before
transport. Automatic minute-feed placement rounds reserve at most 200 ms
of request slots on each venue. Cancellations retain the existing account
proof budget. The gateway journals attempts before transport and records
every proven uninvoked deferral before reusing its command.

During a stalled account read, queued history and listing frames no
longer delay unrelated market books. Pending rule and history-conflict
events still fence the affected market's quotes and placements until
the writer accepts them. In the funded backlog fixtures the fresh OKX
quotes committed in about 11 ms while Gate's wallet response was held.
The previous path timed out at the three-second test deadline. An
independent restore verified both binary prefixes and the preserved order
of market rules, book and execution records.
[Backlog verification](/opt/grid-runs/grid-c02-book-backlog-20261230-cEJl8ICH/REVIEW.md)

Gate's ordinary personal-trades query covers seven days, and an explicit
window filters on order end time. If a bound terminal order has exact
evidence of an older end time and the ordinary scan leaves a fill
shortfall, recovery reads that pair and order through bounded dated pages.
The result must match the terminal amount and cost, preserve overlapping
trades and prove the same pair, order and side. An eight-day mock outage
recovered one execution and preserved it exactly once across restore and
another reconciliation.
[Gate API contract](https://www.gate.com/docs/developers/apiv4/en/spot/#query-personal-trading-records) and
[old-order recovery evidence](/opt/grid-runs/gate-order-end-20261230-rsbSv9tL)

Account preflight now checks cumulative base and quote balances in execution
order before publishing a venue's settlement. The fault fixture supplied a
SELL fee overdraw followed by a BUY that made the ending wallet look valid.
The previous writer failed while posting the early fill. The revised
writer held that venue and posted its healthy peer's fill. Corrected
evidence settled all four executions, and the independent reader verified
the exact 216,474-byte restore.
[Chronological settlement and activation audit](/opt/grid-runs/grid-c02-fill-prefix-20261230-XbihZKUl/REVIEW.md)

The frozen combined release passed 3,540 distinct network-isolated tests
across 148 modules. Seventeen C++ and research-artifact cases were skipped.
Scoped Ruff, strict mypy and systemd template verification passed. Another
process verified the forced restart rehearsal with 108 unique cancellations
and zero repeat sends, and the seven-venue pinned-CCXT smoke with 14 fills
and 14 aggregate SELLs. Cleanup reclaimed 3.79 GiB of generated scratch
and retained the verified binary copies.
Private account authorization, authenticated settlement and order evidence,
the observed 48-hour soak and installed systemd reboot validation remain open.
[Regression tally](/opt/grid-runs/grid-c02-paced-reconciliation-20261230-HQEVnXiz/logs/suite-verified.log),
[independent restore audits](/opt/grid-runs/grid-c02-paced-reconciliation-20261230-HQEVnXiz/logs/restore-audit.log) and
[scratch cleanup](/opt/grid-runs/grid-c02-paced-reconciliation-20261230-HQEVnXiz/logs/cleanup.log)

## C02 proof revisions and binary snapshot reuse · 2026-12-30

Accepted account reconciliation and ordinary ticks can reuse the last
detached order and binding rows when the checked scan proves the rows
unchanged. Queued placements can stay in place while that proof is reused.
The owner still checks every proof's balances and order coverage, compares
current allocation metadata, and writes the reconciliation audit. Changed
commands and withdrawals take the full allocation path. Account audits
still invalidate a concurrent stale inspection.

In 32 alternating pairs with 5,014 queued C02 commands, median account
reconciliation fell from 57.57 to 36.55 ms. Its journal portion fell from
19.65 to 4.59 ms. Median tick time fell from 56.94 to 43.62 ms, while the
tick p95 increased from 213.23 to 275.34 ms under contention. All 227
allocation snapshots and 5,014 command identities matched. A separate
process verified the exact 9,397,099-byte restored prefix and the reopened
allocations, commands and balances.
[Paired reconciliation timing](/opt/grid-runs/grid-c02-proof-commit-20261230-9X9mGhhK/logs/paired.log) and
[reopen verification](/opt/grid-runs/grid-c02-proof-commit-20261230-9X9mGhhK/logs/paired-restore.log)

The paper dispatch fence now starts from each accepted account's connection
and financial revision. An independent fill makes the old portfolio proof
ineligible for new placements, including when the fill lands in a paced
wait. Known mutations in the admitted wave can only advance their own
account revision. A plain financial change requests a fresh account proof.
Cancellations retain their own venue, connection and ownership checks.
[Independent placement proof restore](/opt/grid-runs/grid-c02-placement-proof-20261230-42JOgt7T/verify.log)

OKX spot trade intake now validates an explicitly reported settlement
quote and transaction subtype after unified parsing. It also refuses the
negative trade IDs reserved for liquidation or deleveraging. On the
seven-venue fixture an inconsistent OKX quote held its two executions while
the other six accounts posted 12. Corrected evidence posted the remaining
two and admitted the 14 aggregate SELLs. The previous fixture accepted
both contradictory fills and placed those SELLs before any correction.
[OKX fill contract](https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-transaction-details-last-3-months) and
[wire and restore verification](/opt/grid-runs/grid-okx-native-fill-proof-20261230-2W0w6GFf/REVIEW.md)

The paper venue snapshot now assembles encoded fragments into the final
binary image once. Bounds, exact digest, independent capture checks and
atomic publication still apply. All 216 paired images matched on the
seven-venue fixture with 5,234 orders and 220 executions. Peak assembly
allocation fell from 3.03 to 1.56 MiB. Median capture and fsynced
publication fell from 11.05 to 10.68 ms.
[Snapshot benchmark and recovery check](/opt/grid-runs/grid-c02-venue-copy-20261230-2vz70FxA/REVIEW.md)

An armed 220-market process resumed after
`SIGKILL` and restored 440 fill receipts. The exact 25,938,089-byte backup
proves that all 220 old SELLs were terminal before their replacements were
attempted. The separate seven-venue emergency replay verified 108 unique
cancellations and zero repeat sends.
[Armed process restart](/opt/grid-runs/grid-c02-proof-snapshots-20261230-DfEUR4Rl/logs/c02-boot-audit.log),
[emergency restore](/opt/grid-runs/grid-c02-proof-snapshots-20261230-DfEUR4Rl/logs/restore-audit.log) and
[combined OKX wire fault](/opt/grid-runs/grid-c02-proof-snapshots-20261230-DfEUR4Rl/logs/okx-restore-audit.log)

The combined regression run passed 3,566 distinct network-isolated tests
across 148 modules, with 17 C++ and research-artifact cases skipped.
Ruff, strict mypy, and the staged systemd template checks passed. The
unit paired with `multi-user.target` in an isolated systemd root. The
host paper and live units are absent. Cleanup reclaimed 3.22 GiB of
generated scratch and retained the exact binary proof copies. Authenticated
account and order validation, the 48-hour observed soak and installed
systemd reboot validation remain open.
[Suite tally](/opt/grid-runs/grid-c02-proof-snapshots-20261230-DfEUR4Rl/logs/suite-verified.log),
[isolated unit verification](/opt/grid-runs/grid-c02-proof-commit-20261230-9X9mGhhK/logs/systemd-template.log) and
[cleanup log](/opt/grid-runs/grid-c02-proof-snapshots-20261230-DfEUR4Rl/logs/cleanup.log)

## C02 order-attempt journal and quote admission · 2026-12-30

Order-attempt and proven pre-transport deferral records reuse the last
detached order image. The writer updates only the bindings named by the
command validation and still compares current market, inventory and cycle
metadata on each commit. Single-market attempts use the existing binary
delta format. A missing or misaligned prior binding takes the normal
allocation path. Transport still waits for the durable attempt receipt.

In 24 alternating pairs per batch size, median commit time for a 28-order
attempt fell from 1.50 to 1.28 ms. Its pre-transport deferral fell from
1.21 to 1.12 ms. Single-order attempt frames fell from 4,914 to 3,244
bytes. The 28- and 256-command frame sizes matched the prior build. All
5,014 pending command identities and 227 allocation images matched, and
a fresh process verified the exact 30,937,310-byte restore.
[Paired binding journal](/opt/grid-runs/grid-c02-binding-journal-20261230-p3ZcT7cz/logs/paired.log) and
[independent reopen](/opt/grid-runs/grid-c02-binding-journal-20261230-p3ZcT7cz/logs/paired-restore.log)

The C02 minute supervisor rechecks book age, venue connectivity and
pending same-market dependencies after each durable book batch. In a
69-market fixture the first write outlasted the validity of staged data.
The preceding build admitted all four trailing quotes, including one
that had expired, one waiting on rules and one from a disconnected
venue. The revised build admitted the one still-fresh trailing quote.

If an emergency interrupts exhaustive reconciliation, a bad targeted
open-order page now holds its own market and the lane can check later
markets on that venue. The lane charges each candidate against its
existing budget and shares one monotonic deadline for targeted reads.
A disconnect, connection change or change of evidence source stops
subsequent lookups. Each cancellation still requires its own complete
order proof and independent finality. The C02 fault fixtures kept both
the later same-venue withdrawal and an independent venue's cancellation
working. Full recovery settled the late execution exactly once. Both
independent restores matched all 382,463 bytes through sequence 37.
[Targeted withdrawal restore](/opt/grid-runs/grid-c02-targeted-withdrawal-20261230-5paumMDB/final/backup-verified.log)

KuCoin's native and CCXT recovery reads now refuse orders that declare
hidden or iceberg execution, a nonzero display quantity, or a nonzero
automatic cancellation interval. The documented neutral field values
remain admissible. The prior seven-venue mock accepted contradictory
terminal evidence and placed KuCoin's aggregate SELLs. The revised read
held KuCoin's two fills while the other six venues posted 12. Corrected
evidence posted KuCoin's fills once and produced one aggregate SELL for
each of the 14 positions.
[KuCoin order response](https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-order-by-orderld) and
[seven-venue fault verification](/opt/grid-runs/grid-c02-kucoin-order-policy-20261230-BULiQTf6/REVIEW.md)

The armed 220-market process resumed after `SIGKILL`.
The independent 25,997,951-byte restore verified 440 fills and confirmed
finality on all 220 old SELLs before their replacements. Separate verifies
covered the 108 unique emergency cancellations and the KuCoin fault's
1,481,501-byte restored ledger.
[Armed restart](/opt/grid-runs/grid-c02-journal-withdrawal-20261230-Cdwcg5Ft/logs/c02-boot-audit.log),
[emergency restart](/opt/grid-runs/grid-c02-journal-withdrawal-20261230-Cdwcg5Ft/logs/restore-audit.log) and
[KuCoin binary audit](/opt/grid-runs/grid-c02-journal-withdrawal-20261230-Cdwcg5Ft/logs/kucoin-restore-audit.log)

The frozen combined suite passed 3,586 distinct network-isolated tests
across 148 modules and skipped 17 C++ and research-artifact cases. Scoped
Ruff, formatting, strict mypy and systemd template checks passed. Removing
generated test scratch reclaimed 3.43 GiB after verification. The host units
remain absent.
Authenticated exchange validation, the observed 48-hour soak and installed
systemd reboot validation remain open.
[Combined regression](/opt/grid-runs/grid-c02-journal-withdrawal-20261230-Cdwcg5Ft/logs/suite-verified.log) and
[scratch cleanup](/opt/grid-runs/grid-c02-journal-withdrawal-20261230-Cdwcg5Ft/logs/cleanup.log)

## C02 placement preflight, quote priority and boot recovery · 2026-12-30

The C02 paper configuration and archived equity-listing study remain bound to
their existing hashes. Review and reservation use the same independent venue
funding, price, fee and exposure rules. The runtime changes below were checked
on a frozen Python build with digest
`143dbb5046426b6369698c80e1528e7fb5aa0e509a462d3aaedb1e963a68cc77`.

- A placement-only wave with an already superseded account revision proceeds
  straight to reconciliation. Its commands and reservations stay queued. A
  change during pacing still requires the original attempt and durable
  deferral. In the two-order regression, the already-stale wave skipped both
  SDK preflights and two frames totaling 5,521 bytes. The paced case retained
  both frames. Both restored the same single execution. [Binary audit](/opt/grid-runs/grid-c02-pacing-reboot-20261230-T6OL1fTj/logs/stale-audit.log)
- The flat-grid trailing check stops at the first working BUY that proves the
  proposed head would leave the grid unchanged. Before lifting it still checks
  all eligible orders at exact rounded prices.
- Up to 64 ready quotes can commit ahead of unrelated minute backfill.
  Same-market rules and history fences still apply.
- Bitfinex's native automatic-cancel timestamp is checked across REST
  acknowledgements and recovery, and on private WebSocket order snapshots and
  updates. The pinned-SDK mock held Bitfinex's two fills while six venues
  recorded 12. Corrected evidence settled both and produced one aggregate
  SELL for each of the 14 positions. Restore matched 1,484,529 exact bytes
  across 76 frames. [Native order field](https://docs.bitfinex.com/reference/ws-auth-orders) ·
  [Combined fault audit](/opt/grid-runs/grid-c02-pacing-reboot-20261230-T6OL1fTj/logs/bitfinex-audit.log)
- Startup archives an incomplete regular control/feed packet and refuses an
  alias. An interrupted packet cannot become input for the new session. The
  unit command line resumed seven reconciled mock accounts after `SIGKILL`,
  placed seven aggregate SELLs and accepted fresh controls. `SIGTERM` parked
  an armed owner. The next launch placed no duplicates and accepted an
  emergency halt that stayed in force on the third launch. The verified
  prefix was 984,350 bytes with seven distinct fills.
  [Combined restart drill](/opt/grid-runs/grid-c02-pacing-reboot-20261230-T6OL1fTj/logs/input-boot.log)

The armed `SIGKILL` test verified 440 fills and all 220 old SELL cancellations
before replacement in the exact 25,898,163-byte restore.
[Armed restart and restore](/opt/grid-runs/grid-c02-pacing-reboot-20261230-T6OL1fTj/logs/armed-audit.log)

The network-isolated suite passed 3,460 distinct tests across 146 modules,
with 152 compiled C++ cases and one retained-research-artifact case skipped.
Scoped Ruff, formatting and strict mypy passed. Removing generated scratch
reclaimed 3.55 GiB while preserving the raw verification evidence.
[Regression](/opt/grid-runs/grid-c02-pacing-reboot-20261230-T6OL1fTj/logs/suite-verified.log) ·
[Cleanup](/opt/grid-runs/grid-c02-pacing-reboot-20261230-T6OL1fTj/logs/cleanup.log)

The systemd unit passed syntax verification and isolated enablement. The
host units are absent and the private bind and send gates remain disabled.
Intended-account validation on all seven venues, the observed 48-hour soak
and recovery through an installed service after host reboot remain open.

## C02 quote settlement and venue recovery · 2026-12-30

The automatic paper supervisor admits up to 64 ready quotes after the batch
has joined its transport tasks and recorded any uninvoked outcomes. It then
saves the venue image and starts independent account reconciliation. This lets
a fill triggered by a newly admitted paper quote settle in the first account
read. The freshness, market-rule and history fences still apply. A crossing
fixture verified one fill and an exact 55,188-byte restore. The separate
armed restart verified 440 fills and 220 terminal SELL cancellations before
their replacements across a 25,958,025-byte restore.
[Crossing-quote audit](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/crossing-audit.log) ·
[Armed restart audit](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/armed-audit.log)

On the same build, the service command line recovered seven mock venues after
an interrupted control write. The next process placed no duplicate orders and
accepted an emergency halt. A third process remained halted. Independent
verification matched the 984,371-byte restored prefix with seven distinct fills.
[Service command rehearsal](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/input-boot.log)

HTX recovery validates native order and client IDs before trusting CCXT's
normalized identity. The seven-venue mock held the two questionable HTX
fills while six peers settled 12. Corrected HTX evidence posted both fills
once. The binary restore verified all 14 fills and one aggregate SELL per
position. BingX recovery can prove an older execution omitted by the venue's
bounded history from its exact, already-committed local receipt. The current
bound native order must still prove the cumulative amounts and cost. Both
open-order and terminal-cancel tests reconnected across a gap and restored
two distinct fills. In-window omissions and unposted old executions still
hold the account. The Bitfinex order-expiry fault was also repeated on the same
build. Six peers settled 12 fills before corrected Bitfinex evidence admitted
its two fills. Replay matched the exact 1,484,532-byte restore.
[HTX order fields](https://huobiapi.github.io/docs/spot/v1/en/#get-the-order-detail-of-an-order) ·
[HTX fault audit](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/htx-audit.log) ·
[BingX backup verification](/opt/grid-runs/grid-c02-bingx-fill-horizon-20261230-XeJwyDRx/backup-verified.log) ·
[Bitfinex fault audit](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/bitfinex-audit.log)

The three latest completed paced tests used Python build
`7bfe68cba78db5bdf17f192bbb4b01dbd06aa50aa8c1c2fa55a0d88f8de36634`,
the C02 paper configuration, 227 candidates, 220 selected markets and seven
independently funded invented venues. The tests used 20 mock request slots
per second per venue, staggered quotes and an injected one-second XT throttle.
Each run verified 5,014 BUY LIMITs, 220 executions and one aggregate SELL per
position. Quote age is measured at submission to the writer.

| Run | BUY placement time | Quote age p95 | Maximum quote age | Exact restored bytes |
| --- | ---: | ---: | ---: | ---: |
| 1 | 133.529 s | 226 ms | 614 ms | 61,769,524 |
| 2 | 131.103 s | 209 ms | 1,543 ms | 62,487,406 |
| 3 | 134.775 s | 216 ms | 1,559 ms | 62,693,580 |

An intervening attempt reached the 220-second watchdog with 4,571 BUYs
during a concurrent history verification. Its log remains available as a
separate contention observation. The completed retry is the third row.
[Run 1 and restore](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/paced-audit.log) ·
[Run 2 and restore](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/paced-audit-2.log) ·
[Run 3 and restore](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/paced-audit-3-retry.log) ·
[Watchdog observation](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/full-paced-3.log)

The frozen suite passed 3,479 network-isolated tests. It skipped 153
compiled C++ or retained-research cases. Scoped Ruff, formatting and mypy
passed. Retiring old timing artifacts freed 1.39 GiB. Removing synthetic test
scratch freed a further 3.44 GiB and preserved all three current verified
restores and the fault-drill evidence. The private bind and send gates remain
disabled. Intended-account venue validation, the observed 48-hour soak and
installed systemd reboot validation remain open.
[Regression](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/suite-verified.log) ·
[Retired timing data](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/retired-performance.log) ·
[Test cleanup](/opt/grid-runs/grid-c02-venue-settlement-20261230-6CK5lXXY/logs/test-cleanup.log)

## C02 catalogue scale and boot isolation · 2026-12-30

The hourly listing frame uses the public catalogue's 10,000-row limit for
each configured venue. The journal byte bound, row validation and unique
identity checks apply to the combined frame. The earlier global row limit
refused a seven-venue frame with 17,381 all-quote rows covering 4,346 mock
USDT candidates. With the per-venue limit, build
`89950465c3861c553312c7949ea13d6813b056283d4c3903dc9344135761d765` ranked
4,346 candidates, selected 220 and confirmed 160 initial BUYs across seven
venues while continuing to admit quotes. A separate owner reopened the
71,302,848-byte restore, verified all 160 bound order identities and
withheld dispatch pending account reconciliation. This is a separate functional
scale check alongside the three completed paced runs above.
[Catalogue refusal](/opt/grid-runs/grid-c02-wide-venue-bound-20261230-W6gCpX0c/logs/wide-roster-red.log) ·
[Wide roster and restore](/opt/grid-runs/grid-c02-wide-venue-bound-20261230-W6gCpX0c/logs/wide-reopen.log)

At startup a refused paired account now closes both sessions and stays held
even if session cleanup raises. Other venues can finish independent startup
and reconciliation. Cancellation and financial writer errors still propagate.
The injected cleanup failure held Gate, let OKX reconcile and submitted zero
orders. The paired startup tests passed alongside 130 account and 95 reboot,
emergency and supervision tests. The combined wide-catalogue and account
selection passed 114 focused tests. Each of the seven direct private sessions
still returned `PermissionError` under the default configuration.
[Paired-startup regression](/opt/grid-runs/grid-paired-boot-cleanup-20261230-GpuwHMEY/green-focused.log) ·
[Default transport gate](/opt/grid-runs/grid-paired-boot-cleanup-20261230-GpuwHMEY/private-default.log) ·
[Focused combined tests](/opt/grid-runs/grid-c02-wide-venue-bound-20261230-W6gCpX0c/logs/current-tests.log)

## C02 steady dispatch and backup recovery · 2026-12-30

Unattended status refreshes use the existing compact monitor projection after
dispatch. Across 60 paired samples with 4,346 candidates, 220 selected markets
and 4,814 queued commands, median status CPU time fell from 30.94 ms to
18.13 ms. The published monitor contents matched across both paths. Direct
status requests still expose full market rows. The funding check now sums
exact minimum reserves in one pass for unfilled quote-funded BUY ladders.
The paired 220-market check fell from 4.95 ms to 4.27 ms, with matching
reserves and verdicts in all 660 cases. Under a recovery hold, the dispatcher
skips queued placements while checking cancellation ownership individually.
Across 60 paired checks with 4,336 queued commands, median CPU time fell
from 6.09 ms to 0.41 ms.
[Status profile](/opt/grid-runs/grid-c02-status-audit-20261230-GvktD0I7/status.log) ·
[Funding profile](/opt/grid-runs/grid-c02-active-roster-20261230-jNeF7cMj/logs/funding-pair.log) ·
[Held dispatch profile](/opt/grid-runs/grid-c02-steady-scope-20261230-87xBoR3y/logs/hold-pair.log)

The monitor now reuses each command's canonical bytes after comparing its
current contents with the preceding publication. Changed rows use the same
encoder, and the complete snapshot retains its original size and depth checks
and atomic publication. In 32 alternating waves with 4,056 commands, median
publication CPU time fell from 50.05 ms to 16.05 ms. Median wall time fell
from 53.42 ms to 19.49 ms. All 64 published snapshots matched the canonical
bytes and decoded to the expected current values. The financial journal
still uses the existing write path.
[Paired publication measurement](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/monitor-pair.log)

The following three runs used build
`ee9baf3b25a1a755e316aa7680c2431aeb168d48e83268cb464f2f89c055dd7d` and the
C02 paper configuration with 4,346 candidates, 220 selected markets and seven
independent invented wallets. Each used a 16-second window after warm-up,
continuously refreshed books, one normal monitor publication per step and 20
mock request slots per second per venue. An earlier harness published the
monitor twice per step. The measurements below use the corrected harness.
Quote age ends when the update is submitted to the financial writer.

| Run | Confirmed open BUYs at window end | Quote age p95 | Maximum quote age | Exact restored journal bytes |
| --- | ---: | ---: | ---: | ---: |
| 1 | 895 | 207 ms | 225 ms | 61,897,533 |
| 2 | 856 | 263 ms | 397 ms | 61,824,961 |
| 3 | 915 | 262 ms | 391 ms | 61,951,218 |

After each window, all seven venues posted one distinct fill and opened one
aggregate SELL per position. Independent processes reopened the restored
journals and checked the bytes, fill and order identities, roster and recovery
hold. Dispatch stayed blocked pending fresh reconciliation. The three runs
measure active dispatch windows. Full-grid completion time and exchange
latency were outside these measurements.
[Run 1](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/normal-1.log) ·
[Run 2](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/normal-2.log) ·
[Run 3](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/normal-3.log) ·
[Restore 1](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/normal-audit-1-trades.log) ·
[Restore 2](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/normal-audit-2.log) ·
[Restore 3](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/normal-audit-3.log)

A separate full-grid test reserved and confirmed 4,974 BUY LIMITs on the
same 220 markets. Prices refreshed throughout dispatch and settlement, and
XT's mock rate limiter imposed a one-second throttle. Both builds placed
the same number of BUYs on each of the seven venues. The optimized build
settled 220 injected fills and confirmed exactly one aggregate SELL on each
position. The journal restore contained 108,233,823 exact bytes. These are
single completed workload observations on each build.

| Build | BUY confirmation time after warm-up | Fill to final SELL confirmation | Quote age p95 | Maximum quote age |
| --- | ---: | ---: | ---: | ---: |
| Before monitor reuse | 126.670 s | 15.127 s | 223 ms | 1,026 ms |
| With monitor reuse | 121.927 s | 14.291 s | 220 ms | 771 ms |

The optimized run's median financial writer tick took 38.26 ms and median
account synchronization took 21.06 ms. The timings characterize the local
mock workload.
[Comparison run](/opt/grid-runs/grid-c02-steady-scope-20261230-87xBoR3y/logs/full-roster.log) ·
[Optimized run](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/full-roster.log) ·
[Full-grid restore](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/full-roster-restore.log)

XT spot reconciliation now requires native order creation time and rejects
contradictory chronology. In the reconnect drill, an impossible terminal
reply held all 18 original orders and their reserves. Corrected evidence
settled the original cancellation with zero duplicate submissions.
Shutdown now retains the financial and venue locks until every session close
finishes even if a peer fails. The service command reconciled seven invented
accounts during rapid restarts, produced zero duplicate placements and
preserved an emergency halt. A separate OS write-limit drill interrupted a
restore at 131,072 bytes without a verified receipt. Retrying restored
994,850 exact bytes and recovered all seven distinct fill receipts.
[XT reconciliation](/opt/grid-runs/grid-xt-native-order-clock-20261230-yn3RfeBL/REVIEW.md) ·
[Service command](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/boot-control.log) ·
[Failed restore and retry](/opt/grid-runs/grid-boot-contention-20261230-uS3dQZYm/REVIEW.md)

The frozen trading-engine and exchange suite passed 3,359 tests. Three
hardlink fixtures initially failed because their scratch directory was on a
different filesystem from the account locks. All 802 tests in the affected
group passed on the same filesystem. The repository ignore check passed
separately in the checkout. The optional C++ parity case was skipped. Ruff,
strict mypy and service-template checks passed. Removing disposable test data
freed 5.10 GiB of disk allocation and 2.69 GiB of RAM-disk scratch. The three
current restored journals and fault evidence are retained. Private account
binding and order authorization remain disabled. Intended-account proof on
each venue, the observed 48-hour soak and an installed systemd reboot drill
remain open.
[Regression results](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/suite-verified.log) ·
[Repository ignore check](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/gitignore.log) ·
[Static and service checks](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/final-checks.log) ·
[First cleanup](/opt/grid-runs/grid-c02-steady-scope-20261230-87xBoR3y/logs/test-cleanup.log) ·
[Final cleanup](/opt/grid-runs/grid-c02-monitor-steady-20261230-g7GZlWSY/logs/test-cleanup.log)

## C02 fill finality and account verification · 2026-12-30

A quote-paid SELL now checks settled fees against confirmed accumulated
proceeds. In the seven-venue failure reproduction, a 1.5-unit SELL with a
99.18 LIMIT executed at 100.00 and paid the configured 0.30 USDT fee on
150.00 USDT of proceeds. The previous limit-price bound was 0.29754063 USDT
and latched a fee hold on all seven invented accounts. The corrected reducer
accepts that improved execution and still holds genuine overcharges for
single or partial fills. Previously journaled fee holds require accounting
recovery.

The combined-build recovery drill injected fills on all seven old aggregate
SELLs during cancellation. A process kill before the complete venue image
rename led to fresh reconciliation and one open replacement SELL per venue.
The exact 794,888-byte restore contained 21 fills. With the kill after the
final financial append, all seven replacements filled once at the improved
price. The writer reconciled the remaining 105 old BUY cancellations before
sending 119 independently funded new BUYs. That restore reproduced 1,467,413
bytes and 28 fills. A separate kill with a 19-byte torn venue image held all
seven unresolved cancels, produced zero reissues and preserved the 664,878-byte
authoritative journal. Independent readers checked every replacement against
the old order's finality.
[Initial fee reproduction](/opt/grid-runs/grid-c02-race-cut-20261230-sOSvKHR1/REVIEW.md) ·
[Combined venue-image cut](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/race-venue-complete.log) ·
[Combined financial cut](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/race-financial.log) ·
[Combined torn-image cut](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/race-venue-torn.log)

OKX order recovery now checks native spot order state, cumulative quantity
and any reported trading quote before a unified row can prove a cancellation.
In the mocked reconnect case, CCXT mapped `order_failed` to `canceled` and
the old reader dropped a working order. The corrected reader held all 18
orders and their funds. An explicit native cancellation then reconciled
the original order with zero repeat placements. The independent raw restore
verified 87,532 bytes. Exact terminal-order lookup after a long real outage
remains an intended-account validation item.
[OKX regression and restore](/opt/grid-runs/grid-okx-ordinary-order-20261230-4Ieee5pR/REVIEW.md)

The account writer now builds the confirmed client coverage in the same
scan it uses to record observations. A clean complete scan can reuse that
coverage within the same exclusive operation. Withdrawals and uncertain
orders take the full validation path. Balance, quote reserve, identity and
freshness checks remain mandatory. In 32 alternating pairs on 4,974 working
orders across seven mock venues, incremental synchronization fell from
25.20 ms to 22.85 ms median thread CPU. The responses and journal payloads
matched after removing their advancing sequence fields. Pure lock arithmetic
on 4,754 distinct price and amount pairs fell from 4.83 ms to 1.31 ms median
with 8,192 cached exact pairs and identical per-venue totals. The distinct
terms figure measures the arithmetic step within reconciliation.
[Writer comparison](/opt/grid-runs/grid-c02-owner-profile-20261230-BfS6Hdmg/logs/paired-final.log) ·
[Missing-order and balance faults](/opt/grid-runs/grid-c02-owner-profile-20261230-BfS6Hdmg/logs/paired-faults.log) ·
[Distinct-term reconciliation benchmark](/opt/grid-runs/grid-c02-reconcile-audit-20261230-Al0yUkok/final-ratio-cache.log)

A cross-build restore rehearsal opened a copy of the previous 108,233,823-byte
journal with the new runtime and got a source-identity refusal. The matching
runtime then opened the same copy held for reconciliation. The raw bytes
matched the original digest after both attempts. An in-place build upgrade
requires a separately verified state handoff. A restart on the recorded
build can use ordinary reconciliation.
[Cross-build rehearsal](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/version-reopen.log)

Build `fe3381983d6a1c3938d2c1f6a114baa8667fdb63383203037195b17144666876`
ran the C02 paper profile with 4,346 candidates, 220 selected markets and seven
independently funded mock venues. Each of the three 16-second steady windows
used updated prices and 20 mock request slots per second per venue. Quote
age ends when the observation is submitted to the financial writer.

| Run | Confirmed open BUYs at window end | Quote age p95 | Maximum quote age | Exact restored journal bytes |
| --- | ---: | ---: | ---: | ---: |
| 1 | 870 | 218 ms | 258 ms | 61,843,055 |
| 2 | 912 | 221 ms | 258 ms | 61,919,531 |
| 3 | 935 | 263 ms | 391 ms | 61,941,944 |

Every window was followed by one BUY fill per venue and exactly one aggregate
SELL per position. An independent process verified each
journal, matched fill identities and payloads against the venue image, and
confirmed that the new owner withheld dispatch pending reconciliation.
[Run 1](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/normal-1.log) ·
[Run 2](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/normal-2.log) ·
[Run 3](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/normal-3.log) ·
[Restore 1](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/normal-audit-1.log) ·
[Restore 2](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/normal-audit-2.log) ·
[Restore 3](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/normal-audit-3.log)

The separate complete-grid run confirmed 4,974 BUY LIMITs in 122.211 seconds
after warm-up, with the one-second XT throttle enabled. It then posted 220
BUY fills and confirmed 220 aggregate SELLs in 13.947 seconds. The 107,974,939-byte
restore reopened held and matched the 220 fill payloads and 5,194 bound
order identities. Quote age was 219 ms p95 and 767 ms maximum across
26,343 updates. Account synchronization took 19.69 ms median inside the
writer. This was one full paced mock run on the combined build.
[Complete grid](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/full-roster.log) ·
[Independent full-grid restore](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/full-roster-restore.log) ·
[Retained journal digests](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/verified-restores.sha256)

The frozen trading-engine and exchange suite passed 3,378 tests, with the
repository ignore check passing separately. The optional C++ parity case
was skipped. Ruff, strict mypy and systemd template checks passed. Three
launches of the actual service command reconciled the mock venues and
preserved the emergency halt with zero duplicate placements. Cleanup
reclaimed 0.96 GiB of disk scratch and 1.98 GiB of RAM-disk scratch while
keeping the verified restores. Live account binding and execution remain
disabled. Intended-account validation on all seven venues, the observed
48-hour soak and an installed systemd reboot drill remain open.
[Regression results](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/suite-verified.log) ·
[Repository ignore check](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/gitignore.log) ·
[Service command and restore](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/boot-control.log) ·
[Static and service checks](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/final-checks.log) ·
[Cleanup](/opt/grid-runs/grid-c02-verified-fills-20261230-yEUzB1fR/logs/test-cleanup.log)

## C02 pinned release and quote admission · 2026-12-30

The review systemd unit uses the separately installed environment at
`/opt/grid-paper-release`. Its startup check requires GRID to resolve from
that environment's package directory before the supervisor opens the journal
or venue workspace. Keep the approved configuration, reviewed package,
interpreter, locked dependencies and matching journal together. The installed
environment needs a literal root-owned release path and a regular package
installation. The development virtual environment loads GRID through an
editable link even under `python -I`.

In a network-isolated rehearsal, an independent installation contained the
same package bytes and dependency versions used to seed a seven-venue C02
journal. Editing the isolated checkout changed its source identity. Its
editable launcher failed the unit's release check, and a direct owner open
refused the changed build while preserving all 488,949 journal bytes. The
pinned unit command reconciled all seven venues, placed the seven expected
SELLs on first start and placed zero on the next. The third start preserved
the emergency halt. The release manifest matched after all starts and an
independent restore verified 984,301 journal bytes and seven fill receipts.
[Installed imports](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/release-imports.log) ·
[Restart and restore](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/pinned-boot.log) ·
[Independent backup check](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/independent-backups.log) ·
[Release manifest](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/release.sha256)

The C02 supervisor admits up to four batches of 64 ready quotes before the
post-dispatch account read and checks controls between batches. The 65th-book
regression puts a crossing quote just beyond the first batch. Its fill now
reaches the first independent account read. A separate emergency injection
after the first batch confirmed that the halt reached the writer before the
crossing quote and the first account read. Under the same 4,346-market and
220-selected-market mock workload, median admission time fell from 86.49 ms
to 16.72 ms. The p95 was 260.16 ms before and 266.07 ms after, and the maximum
fell from 1,024.93 ms to 526.23 ms. The measured 12-second windows completed
378 and 431 BUYs after the same warm-up. These are measured local feed-to-writer
observations with weighted venue pacing and an XT throttle.
[Wave baseline](/opt/grid-runs/grid-c02-wave-audit-20261230-zArZ5Hrx/baseline.log) ·
[Wave with bounded admission](/opt/grid-runs/grid-c02-wave-audit-20261230-zArZ5Hrx/candidate.log) ·
[Emergency between batches](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/quote-emergency.log)

Bitfinex order reads and acknowledgements now require native fill-progress
text to agree with the signed remaining and original amounts. A terminal
reply that claimed partial execution while reporting the entire quantity
remaining previously cleared recovery. The corrected mock held 18 orders
and their funds until consistent cancellation evidence reduced the count
to 17. It made zero repeat placement calls, and the 85,259-byte binary
restore verified at sequence 23.
[Bitfinex regression and restore](/opt/grid-runs/grid-bitfinex-partial-status-20261230-rFwZmBva/REVIEW.md)

Build `a0211a7f50b195d3d623307bd5a4a2a0f57584943d5af6a0fa6672dc8c1c896a`
scanned 4,346 candidates and selected 220 markets across seven independently
funded invented accounts. The latest three steady windows used continuously
updated prices and recorded one post-window BUY fill and one aggregate SELL
per venue. The restored journals matched those fill payloads and withheld
dispatch pending fresh reconciliation. Quote age ends at submission to the
financial writer.

| Run | Confirmed open BUYs at window end | Quote age p95 | Maximum quote age | Exact restored journal bytes |
| --- | ---: | ---: | ---: | ---: |
| 1 | 889 | 219 ms | 261 ms | 61,980,053 |
| 2 | 900 | 229 ms | 401 ms | 61,828,365 |
| 3 | 912 | 216 ms | 254 ms | 61,885,999 |

[Run 1](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/normal-1.log) ·
[Run 2](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/normal-2.log) ·
[Run 3](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/normal-3.log) ·
[Restore 1](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/normal-audit-1.log) ·
[Restore 2](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/normal-audit-2.log) ·
[Restore 3](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/normal-audit-3.log)

The installed package also repeated the seven-venue cancel/replace crash
test. It recovered seven unique replacement SELLs in both complete-image
cases. The two exact restores retained 21 and 28 fills. With a torn image,
the engine kept 14 known fills and sent zero replacement orders.
[Complete venue image](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/race-venue-complete.log) ·
[Durable cancellation cut](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/race-financial.log) ·
[Torn snapshot](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/race-venue-torn.log)

The separate full C02 run confirmed 4,974 BUY LIMITs in 128.140 seconds,
compared with 122.211 seconds on the preceding build. Bitfinex completed
last in both individual runs, with individual venues finishing earlier or
later across the two runs. The current run recorded 220 fills and confirmed
220 aggregate SELLs in 14.482 seconds after fill injection. Quote age was
216 ms p95 and 767 ms maximum through 27,609 updates. An independent owner
reopened the exact 109,638,790-byte restore and matched all executions and
bound orders.
[Per-venue timing comparison](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/full-wave-comparison.log) ·
[Full-grid run](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/full-roster.log) ·
[Full-grid restore](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/full-roster-restore.log) ·
[Retained journal digests](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/verified-restores.sha256)

The frozen trading-engine and exchange suite passed 3,391 distinct tests.
The standalone emergency and repository ignore checks passed separately.
The optional C++ parity case was skipped. Ruff, strict mypy and syntax checks
for the unit staged with its installed environment passed. Cleanup released
0.73 GiB of disk scratch and 1.99 GiB of RAM-disk scratch. The matching release
and verified restores are retained. The live gates still require authenticated
validation on all seven intended accounts, an observed 48-hour soak and an
installed systemd reboot drill. A cross-build journal handoff remains a
separate compatibility requirement.
[Regression suite](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/suite-verified.log) ·
[Repository ignore check](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/gitignore.log) ·
[Static checks](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/static-checks.log) ·
[Service checks](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/systemd-template.log) ·
[Cleanup](/opt/grid-runs/grid-c02-pinned-release-20261230-GsE2VcUy/logs/test-cleanup.log)
