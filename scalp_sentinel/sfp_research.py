"""Paired SFP research only. No Telegram or exchange order interface."""
from copy import deepcopy
from datetime import datetime, timezone
from math import isfinite
from .execution import prepare
from .standard_shadow_pro import _room_r

PREFIX = "standard-pro-sfp-study-v1-"
ARM_NAMES = ("control30", "control60", "control120", "room30", "flow30", "pool30")
DAY = 86_400_000
HOUR = 3_600_000
QUARTER = 900_000


def _complete_day(rows, day, interval):
    return {int(r[0]) for r in rows if int(r[0]) // DAY == day} == set(range(day * DAY, (day + 1) * DAY, interval))


def _current_contiguous(rows, interval, now_ms):
    stamps = [int(r[0]) for r in rows]
    return len(stamps) >= 20 and stamps[-1] == now_ms // interval * interval - interval and all(
        right - left == interval for left, right in zip(stamps, stamps[1:]))


def _valid_pool(pools, snapshot, now_ms):
    day = now_ms // DAY
    hourly, fifteen = snapshot.get("1h", []), snapshot.get("15m", [])
    if "1h_pivot" in pools and _current_contiguous(hourly, HOUR, now_ms):
        return True
    # The legacy detector selects its source by history length; verify that
    # exact source, not some other feed that happened to be complete.
    source, interval = (hourly, HOUR) if len(hourly) >= 48 else (fifteen, QUARTER)
    if set(pools) & {"PDH", "PDL"} and _complete_day(source, day - 1, interval):
        return True
    monday = day - datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).weekday()
    return monday < day and bool(set(pools) & {"Monday_HIGH", "Monday_LOW"}) and _complete_day(hourly, monday, HOUR)


def make_arms(parent, snapshot, book, now_ms, cfg):
    """Return (arms, rejection). Every registered opportunity has all arms."""
    if parent.strategy_version != "pro-sfp-v2":
        return [], "not_sfp"
    sig = deepcopy(parent)
    reason = prepare(sig, book, now_ms, cfg)
    if reason:
        return [], reason
    p = sig.journal
    sign = 1 if sig.side == "LONG" else -1
    risk = abs(sig.entry - sig.stop)
    # Unlike the legacy pre-quote 1.15R check, test the path against the
    # refreshed entry and require room to TP2 plus estimated trading cost.
    room = _room_r(sig.side, sig.entry, risk, snapshot)
    room_ok = isfinite(room) and room >= abs(sig.tp2 - sig.entry) / risk + p["estimated_cost_r"]
    # Persist the raw signed flow threshold; lack of a value never passes.
    delta = p.get("taker_delta_3")
    flow_ok = isinstance(delta, (float, int)) and isfinite(delta) and sign * delta >= 0.05
    pool_ok = _valid_pool(p.get("swept_pools", []), snapshot, now_ms)
    rules = (True, True, True, room_ok, flow_ok, pool_ok)
    result = []
    for arm, accepted in zip(ARM_NAMES, rules):
        variant = deepcopy(sig)
        variant.journal.update(paired_opportunity_id=sig.setup_id, study_arm=arm,
                               shadow_only=True, research_execution_version="sfp-study-v1",
                               hypothetical_notification_ms=now_ms,
                               fill_delay_ms=int(arm[-3:] if arm.endswith("120") else arm[-2:]) * 1000,
                               room_to_structure_r_refreshed=round(room, 4),
                               policy_veto=None if accepted else arm)
        result.append((PREFIX + arm, variant, accepted))
    return result, None
