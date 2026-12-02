# Package 5 — Silent paired experiments

Enable prospectively with PRO_PAIRED_EXPERIMENTS_ENABLED=true after
technical acceptance. Default false. Existing primary pause and Pro
Telegram routing are untouched. Disable the flag to stop registering new
arms; existing paper outcomes remain tracked. No exchange order interface.

## VCP

For each selected pro-vcp-v2 parent, six arms use one common research
decision and one explicit paired opportunity ID:
- passive-30, one-tick penetration (not a queue position or maker fill promise)
- market-30, market-60, market-120: first fully observed minute open at or
  after the requested latency, plus adverse decision-time half spread and
  slippage. These are separate *minute-open proxies*, not timestamped
  executable bid/ask fills. The 30s and 60s arms can coincide depending on
  minute alignment. Actual proxy delay is stored. No historical book
  liquidity at fill is assumed.
- passive-30-2tick: stricter two-tick penetration
- exit-fixed-stop: identical one-tick passive entry, retain original stop
  after TP1 instead of the cost-adjusted break-even stop.

Risk, targets and cost-adjusted BE are recomputed from the market proxy
fill. Drift, stop geometry, risk and cost checks may invalidate a fill.
Market entry friction is embedded once in fill price; doubled-cost stress
also charges the additional entry friction. R uses each arm's own initial
risk; this is not a same-notional portfolio simulation.

## SFP

For candidates satisfying all non-BTC checks, after common execution
gates and cooldown but before portfolio selection, compare direction-on
and direction-off using the same entry and exit assumptions. Direction-on
records an explicit zero-R policy veto for a directional rejection.
Missing BTC data and BTC shock are not relaxed. Tags include local_5m,
15m_pivot, 1h_pivot, PDL/PDH and current completed Monday levels when the
strict context revision is enabled. Multiple pool tags may apply to the
same idea. They are overlapping descriptive subgroups, not independent
trials. Do not mix the legacy and strict selector revisions.

## Markouts and inference

Price-only markouts at 1/5/15 minutes after the fill minute ends are
tracked independently of exit. A unique fill minute is required; incomplete
history stays pending and ambiguous or absent fills are not imputed.
These are closed-candle price observations, not executable liquidation P&L.

Use the V3 cohort study protocol, including every attempted arm and a
manifest frozen before observation. The forward report contains descriptive
arm/pool diagnostics; no automatic promotion. Real book capture at each
requested sub-minute latency and exchange queue modeling remain additional
work. The proxy results must never be presented as exact latency fills.
