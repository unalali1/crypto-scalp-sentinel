# Package 6 — Closed higher-timeframe context

This revises the existing context notification path, not the paper trade
engine. It preserves 4h/1d Telegram context routing and does not create
orders or additional strategy entry notifications.

## Closed data and identity

- Only contiguous, latest fully closed 4h/daily bars with valid OHLCV and
  exact UTC boundaries enter the revised detector. Existing divergence
  rules require five bars to the right of a pivot and at least two of
  the existing oscillators; RSI is one possible confirmation, not a
  guarantee or a newly mandatory filter.
- A confirmed divergence keeps its symbol/timeframe/side/pivot timestamp
  identity. Its zone width and ATR are calculated at confirmation, rather
  than recalculated as later volatility changes.
- Rolling Fibonacci uses 300 fully closed contiguous 1h/4h bars; SMA200
  requires at least 200 closed bars. Weekly and monthly histories are
  checked against UTC Monday and calendar-month boundaries. Missing
  history does not silently substitute a shorter indicator period.
- Structural zone price buckets use a fixed tick/log lattice, independent
  of the live quote. A materially changed underlying level may acquire a
  different ID; there is no promise that changing clusters are identical.
- The Pro proximity digest retains its existing divergence identity and
  stores overlapping validated structural levels and history availability
  as metadata. It does not emit a second structural trade alert.

## Hysteresis and state

The existing state table is extended additively. Observe *all* currently
valid divergence zones, including distant zones. A claimed alert disarms
the zone; rearm only once distance beyond its edge exceeds the greater of
1.2 confirmation ATR or 0.8% of its midpoint. Near alerts retain the
existing 0.6 ATR / 0.4% approach buffer and 30-minute symbol cooldown.
No rearm from a stale or missing quote; reject older observations.
State and rearm/observation counters survive restart in PostgreSQL.
Old schema columns are not removed. The legacy structural alerts retain
their existing half-ATR rearm rule. The global single-worker lock remains
required; this is not a multi-worker delivery redesign.

## Diagnostics

The existing forward report includes HTF alerts by timeframe/direction,
delivery, zone-inside counts, structural overlap, average distance and
cumulative state observations/rearms. The new read-only
`scalp_sentinel.confluence.context_response` function accepts an exported
alert and complete closed hourly history and measures 1h/4h/24h directional
close change and favorable/adverse excursion in confirmation ATR units,
beginning at the first full UTC hour at/after detection. Missing or immature
horizons are explicitly unavailable. These are price response measures,
not realized trading returns. Automatic collection of future hourly
responses is not enabled; it requires a separately budgeted data job.

Rollback: restore the previous application revision. Additive database
columns may remain; do not drop state or alerts. Fresh quotes and longer
closed history are cached/requested through the existing client; production
rate-limit and full-universe latency acceptance are part of Package 7.
