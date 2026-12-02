# Frozen promotion protocol v1 — 2026-11-05

Applies separately to scalp V2.1, V3, 15m control, 15m confirmation,
volume, trend and swing
cohorts. Swing candidate shadows are diagnostic observations, not an
independent portfolio or an extra winner. The first eligible version is not
promoted automatically. `scalp_sentinel.promotion.promotion_report` is a
read-only diagnostic implementing the numerical checks below.

Run an observed-outcome audit with
`python -m scalp_sentinel.promotion --start 2026-11-01T00:00:00Z --end 2027-02-01T00:00:00Z`.
It reads existing PostgreSQL outcomes only; the matched null remains unset,
so it cannot declare promotion until an independent null study is supplied.

## Primary outcome and sample

- Unit: every **decided alert** (filled and resolved, NO_ENTRY or INVALIDATED).
  NO_ENTRY/INVALIDATED contribute 0 R. Active, DATA_GAP, ambiguous outcome
  without a conservative bound, and unresolved funding are excluded from the
  return denominator and counted separately. R is initial stop distance, not
  leveraged account return.
- At least 150 decided alerts spanning at least 56 calendar days. At least two
  *predeclared* regimes each have at least 20 decided alerts. A cohort with
  missing regime labels fails this check. Sample count is a gate, not a power
  calculation or a promise of profitability.
- Day-block bootstrap: resample UTC signal days, keeping every symbol and alert
  of a sampled day together. One-sided lower bound must be above 0 for the
  conservative net R per decided alert. Use 5,000 or more seeded draws.
  Resampling days does not capture longer serial dependence; run longer blocks
  and a subsequent untouched period as sensitivity checks.
- Account for all tried cohorts, including unsuccessful ones. Default one-sided
  familywise alpha is 0.05/7 (Bonferroni); adding a cohort increases the
  denominator. An alternative is to freeze one winner and validate in a fresh,
  untouched time window without choosing again from that window.
- Double the execution fee/slippage allowance and require positive mean net R.
  Funding is unchanged in this check and must be complete. Require observed
  DATA_GAP < 2% of terminal alerts, and no incomplete settled outcomes.
- No one symbol or UTC day may contribute >=25% of **positive R contributions**.
  Use the positive sum denominator because a net total near zero makes a
  percentage of total net R unstable; inspect loss concentration separately.
- A separately generated, preregistered matched random-direction **and**
  inverted-direction control is mandatory. The candidate must exceed the
  95th percentile of the matched null *after* applying the same selection,
  execution, fill and funding assumptions. Until both controls are computed
  on a truly untouched period, `null_percentile` remains unset and the gate
  fails. Hundreds of random draws from four events are not hundreds of
  independent trades. Preserve time-of-day, symbol, regime and trade-cluster
  structure when building the null.

## Important separation and exclusions

The scalp reference exit is 50% at 1.5R and 50% at 2.5R with the remaining
stop moving to entry after TP1. Swing uses 1.5R/3R. They need different
null distributions and must never share a pooled win rate. The familiar
zero-gross-R fair random-walk calculation is a useful mathematical sanity
check, not evidence that real fills, capped holding time or market drift have
zero expectancy.

Do not promote a rule chosen to remove the inspected 2025–26 holdout losses.
Historical current-listed universes omit delisted contracts. The official
Binance public archive exposes futures klines by symbol/month, but its exact
historical coverage, listing dates, checksum and funding availability must be
verified before any 2020–24 point-in-time claim. A missing symbol or 1m segment
is not a zero-return trade. Track BTC daily trend veto counts by direction.

## Standard forward cohorts (11 November 2026)

Apply this unchanged protocol separately to EMA pullback and breakout/retest,
including the standard-v2 revision. Do not pool legacy cost assumptions with
paper-v2 or treat paired 30/60-minute and delayed-market comparisons as
independent alerts. Count all additional tested strategy/exit/entry hypotheses
in the familywise denominator; the historical default of seven is not valid
for a claim based on these extra cohorts. No ranking score implies promotion.
The rollout is an operational paper measurement upgrade, not evidence of profit.

## Decision record

Publish the sample window, frozen code commit, attempted-cohort count, every
gate result, null construction/seed, all missing data, year and long/short
tables, and sensitivity to 30/60/120-second manual delay and stricter limit
fills. Paper results remain informational; no exchange orders are authorized
by this protocol.


## V3 prospective mature-idea protocol (Package 4)

The existing v1 protocol and historical reports remain available; do not
retroactively label old samples as a preregistered V3 study.

The new offline/report-only entry point is
`python -m scalp_sentinel.cohort_study study.json`.
For a read-only PostgreSQL snapshot of recorded ideas and their opportunity
ledger, use `python -m scalp_sentinel.cohort_study study.json --database`.
The database mode uses a bounded repeatable-read, read-only transaction.

Before starting a new research window, independently freeze the plan:
study ID, freeze timestamp, future start/end UTC timestamps, common maturity
horizon including funding publication allowance, exact 40-character code
commit, all tested/abandoned hypothesis IDs, arm-specific execution,
selector-context and decision-policy versions, preregistered regimes,
random seed and at least 5,000 draws. Store the manifest in immutable
version-controlled history before observation starts. The CLI validates
manifest structure but cannot prove that the claimed freeze predates the
actual experiment. This document is not a frozen live manifest.

The JSON input contains `plan`, `asof_ms`, and for offline use
`trades` and `opportunity_events`; optionally `controls` keyed by arm.
Database mode reads only the two observation tables; the manifest and
independently generated controls are still provided by the caller.

- Primary metric: lower net R per mature recorded idea, including zero
  for confirmed NO_ENTRY/INVALIDATED. Use identical fixed maturity cutoff
  for every arm. Missing outcomes, expired active trades, unregistered
  versions and incomplete costs are disclosed and veto the primary metric.
  Complete-case mean is a diagnostic only.
- Pair only exact prospectively recorded opportunity identities (symbol,
  direction, setup family and closed trigger), with the same decision stamp
  and regime. Report unmatched and incomplete pairs; do not impute zero for
  missing ideas or treat an unpaired trade as a matched control.
- Require at least 150 mature resolved ideas, 56-day observed span, two
  preregistered regimes with at least 20 each, positive conservative bounds
  under seeded 1/3/7-day calendar-block bootstrap and positive mean under
  doubled execution allowance. Count all attempted hypotheses in alpha.
  Require data gaps below 2%, no incomplete mature records, and positive
  return concentration below 25% by both symbol and UTC day.
- Matched directional controls require a separate independently generated
  replay export with matching study ID, arm, frozen commit, policy versions,
  opportunity identity, time, symbol and regime. For each slot provide both
  LONG and SHORT outcomes under identical frozen assumptions; candidate
  direction must reproduce the observed lower R. Random sign flips apply
  to whole UTC-day blocks; the inverted control reverses each direction.
  Both must pass the numeric criteria. The CLI cannot independently
  authenticate external replay evidence or certify an untouched period.
- A numerical pass is explicitly not promotion authorization. No automatic
  promotion, Telegram routing change, or real order is triggered.

The 56-day statistical evidence requirement is **not a software deployment
gate**. The user authorized release after technical acceptance, with live
forward observation from deployment. No real-money profitability claim or
statistical strategy promotion follows from deployment.
