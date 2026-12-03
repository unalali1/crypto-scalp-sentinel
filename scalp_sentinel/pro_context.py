"""Versioned selector context. Missing evidence is not a neutral signal."""
from datetime import datetime, timezone
from math import isfinite
from .session_vwap import utc_session_vwap, DAY_MS

VERSION="pro-context-v1"
DURATIONS={"5m":300000,"15m":900000,"1h":3600000,"4h":14400000,"1d":DAY_MS}


def closed_history(rows, duration, asof, minimum):
    if not isinstance(rows,list) or len(rows)<minimum:
        return False
    try:
        opens=[int(r[0]) for r in rows]
        if not (opens[-1]==asof//duration*duration-duration
                and all(b-a==duration for a,b in zip(opens,opens[1:]))
                and all(int(r[6])+1==o+duration and o+duration<=asof
                        and o%duration==0 for o,r in zip(opens,rows))):
            return False
        for r in rows:
            o,h,l,c,v=(float(r[1]),float(r[2]),float(r[3]),float(r[4]),float(r[5]))
            if (not all(isfinite(x) for x in (o,h,l,c,v))
                    or l<=0 or v<0 or not l<=min(o,c)<=max(o,c)<=h):
                return False
        return True
    except (TypeError,ValueError,IndexError,OverflowError):
        return False


def complete_day_range(snapshot, day_start, asof):
    if day_start+DAY_MS>asof:
        return None
    daily=[r for r in snapshot.get("1d",[]) if int(r[0])==day_start]
    if len(daily)==1 and int(daily[0][6])+1==day_start+DAY_MS:
        rows=daily
    else:
        rows=[r for r in snapshot.get("1h",[]) if day_start<=int(r[0])<day_start+DAY_MS]
        if len(rows)!=24 or not closed_history(rows,3600000,day_start+DAY_MS,24):
            return None
    try:
        highs=[float(r[2]) for r in rows]
        lows=[float(r[3]) for r in rows]
        if not all(isfinite(x) and x>0 for x in highs+lows) or any(l>h for l,h in zip(lows,highs)):
            return None
        return min(lows),max(highs)
    except (IndexError,TypeError,ValueError):
        return None


def reference_levels(snapshot, asof):
    day=asof//DAY_MS*DAY_MS
    monday=day-datetime.fromtimestamp(day/1000,tz=timezone.utc).weekday()*DAY_MS
    out={}
    previous=complete_day_range(snapshot,day-DAY_MS,asof)
    if previous is not None:
        out.update(PDL=previous[0],PDH=previous[1])
    current_monday=complete_day_range(snapshot,monday,asof)
    if current_monday is not None:
        out.update(Monday_LOW=current_monday[0],Monday_HIGH=current_monday[1])
    return out


def validate_context(symbol,snapshot,btc,premium,zones,decision_ms=None):
    """Return explicit veto reasons and corrected context, without mutating input."""
    reasons=[]
    try:
        asof=int(snapshot["asof_ms"])
    except (KeyError,TypeError,ValueError):
        return ["pro2_missing_asof"],{}
    context_now=asof if decision_ms is None else decision_ms
    for tf,duration in DURATIONS.items():
        minimum=60 if tf in ("5m","15m","4h","1d") else 30
        if not closed_history(snapshot.get(tf),duration,asof,minimum):
            reasons.append("pro2_missing_or_stale_"+tf)
    if symbol!="BTCUSDT" and (not btc or any(
            not closed_history(btc.get(tf),DURATIONS[tf],asof,60)
            for tf in ("5m","15m"))):
        reasons.append("pro2_missing_or_stale_btc")
    if zones is None:
        reasons.append("pro2_missing_mtf_evaluation")
    try:
        rate=float(premium["funding_rate"])
        basis=float(premium["premium_bps"])
        observed=int(premium["premium_observed_ms"])
        next_time=int(premium["next_funding_time_ms"])
        if not (isfinite(rate) and isfinite(basis) and -2000<=context_now-observed<=300000
                and next_time>context_now):
            raise ValueError("stale premium")
    except (KeyError,TypeError,ValueError,OverflowError):
        reasons.append("pro2_missing_or_stale_funding")
    try:
        vwap,sd,complete=utc_session_vwap(snapshot,asof)
        if not complete or vwap is None:
            reasons.append("pro2_incomplete_utc_vwap")
        levels=reference_levels(snapshot,asof)
        if "PDL" not in levels:
            reasons.append("pro2_missing_previous_day")
        if datetime.fromtimestamp(asof/1000,tz=timezone.utc).weekday()!=0 and "Monday_LOW" not in levels:
            reasons.append("pro2_missing_completed_monday")
    except (ArithmeticError,IndexError,KeyError,TypeError,ValueError):
        reasons.append("pro2_invalid_utc_context")
        vwap,sd,levels=None,0.0,{}
    return reasons,dict(vwap=vwap,vwap_std=sd,levels=levels,
                        selector_context_version=VERSION,context_asof_ms=asof)
