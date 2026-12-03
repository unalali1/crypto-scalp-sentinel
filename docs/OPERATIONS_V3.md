# Package 7 — Operational safety and acceptance

All services remain paper-only/public read-only. No API credentials, private
endpoints, order routing or automatic promotion. The current production
deployment is not changed by this branch.

## REST budget and deadlines

- Process-local rolling 60-second allowance: default 1,800 weight units;
  reduce to 75% of the exchangeInfo published one-minute limit when lower.
  These are conservative admission estimates, not an assertion of IP-wide
  exclusivity. FundingRate/fundingInfo share a local 400-call rolling
  five-minute cap; statistics have a separate conservative 400-call cap.
- Count requests before sending. Keep recent high server-weight observations;
  ignore bookTicker weight headers as documented by Binance. Honor 418/429
  Retry-After (minimum 60 seconds; missing/invalid 418 header uses one hour).
  Expected rate-limit pressure does not deliberately restart the standard
  worker. A process restart still loses the local rolling state.
- Snapshot collection uses the existing SCAN_BUDGET_SECONDS. Post-collection
  selector REST context has a separate 25-second monotonic admission budget;
  proximity REST context has 15 seconds. These are REST work budgets, not
  whole-cycle hard deadlines: DB operations, transport DNS/connect behavior,
  final quote and Telegram may add time. Stage timings are archived.
- BTC and existing exposures enter the collection queue first. Missing or
  budget-skipped candidates are explicit diagnostics, not successful scans.
- API counters, rolling local weight and recent latency p95 are stored in the
  standard scan metrics. Counters are process-lifetime, not per-scan deltas.

## Tracking

The existing outcome tables receive additive tracking_attempt_ms columns.
Rotation uses least recently attempted first, then open exposure priority
and stable keys. Completed pages are cached within each tracking cycle
(up to 64 exact ranges); missing or invalid pages are not cached. Request
only the needed number of bars. Never cross a missing or malformed minute.
Persist the valid prefix and the earliest missing timestamp, clear the gap
only after progress resumes. A gap does not mean a fabricated trade close.
Price progress persists separately from settlement/markout errors.
The integration fixture exercises 201 rows across a 200-row selection limit.

## Optional depth pilot

Disabled by default, standalone, and not a signal input:
`DEPTH_PILOT_ENABLED=true python -m scalp_sentinel.depth_pilot --symbols BTCUSDT,ETHUSDT --seconds 30`

It accepts at most two symbols and a 60-second sampling window. Uses the
public USD-M endpoint, snapshot bridge U <= lastUpdateId <= u, subsequent
pu == previous u, absolute quantities and zero deletes. Stale, crossed,
oversized or unsequenced books are unavailable. Bounded resync; disconnect
invalidates state. No DB writes or Telegram sends. This is diagnostic only,
not full order-book history or an exact executable latency fill. Live
transport/region access and reconnect behavior need runtime verification.

Official docs: https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/How-to-manage-a-local-order-book-correctly
and https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data

## Risk and OI

Risk diagnostics are isolated by cohort; alternative arms are not aggregated.
Units are fractions of initial paper exposure, not account capital or margin.
Contingent entries appear only in the upper envelope; unresolved path
remainders use bounds. Signed correlation uses aligned closed 5m returns,
and missing evidence is unknown. Bounded input/pair sets disclose truncation.
These are advisory diagnostics only, not a new portfolio gate. Standard
snapshots explicitly label OI as not collected; the legacy/optional OI
statistics path reports source timestamps, availability and validation reason.

## Release gate and rollback

Do not confuse passing unit/integration CI with live acceptance. Before
merging the revision and releasing:
1. Review exact head and full CI including isolated PostgreSQL tests.
2. Resolve remaining P0 acceptance items: prospective path engine activation
   and complete funding schedule evidence, strict selector rollout and
   preserved frozen reference behavior; verify migrations and historical
   reader/rollback compatibility.
3. Validate full configured-universe scan/maintenance timings, API weight,
   missing data, CPU/RAM and DB behavior in an isolated runtime. Live
   sub-minute execution quotes remain a limitation of the proxy experiment.
4. Verify current Railway staged changes, production flags and the previous
   deployable commit. Preserve primary pause, current v2 shadow notification
   routing and silent new arms. No historical production backfill.
5. The release is not blocked by 56 days of forward observations. Statistical
   promotion is separate; freeze a prospective manifest before collecting
   evidence. No strategy efficacy claim based on synthetic CI.
6. After approved technical acceptance, merge/deploy exact reviewed SHA;
   confirm deployment SUCCESS, one worker lock, correct flags, normal scans,
   tracking progress, no duplicate Telegram, and no new DB errors. Roll back
   to the previous successful revision if smoke fails. Additive columns
   remain; do not delete or restore live history without explicit approval.

No production throughput improvement, current live pilot result, resource
saving, or real profitability is asserted by this development-only change.
