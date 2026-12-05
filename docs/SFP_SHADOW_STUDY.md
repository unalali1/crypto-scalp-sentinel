# SFP paired study v1

`TELEGRAM_MUTED=true` blocks all scanner Telegram transport without disabling
PostgreSQL. Existing strategies still run for comparison. `SFP_RESEARCH_ENABLED=true`
adds six silent arms to each selected SFP-v2 candidate after fresh quote validation.
The three control variants use passive, whole-minute candle fill proxies with 30/60/120s
minimum delays, not exchange queue fills; timing can coincide after rounding.
Room, 15m flow and strict confirmed 1h/complete-day pool filters alter one rule
at a time against the 30s control. Each policy veto is recorded as zero R per
opportunity, not dropped from its denominator. VCP remains separate.
Only the new arms use the corrected research simulation semantics. See
`sfp_paired_7d` structured hourly logs; do not sum overlapping windows.
A week is a quality/data check, not statistical promotion. No order route.
