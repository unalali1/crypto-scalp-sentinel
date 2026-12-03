"""Finite-state OHLC envelope for new passive paper execution policies.

An OHLC bar constrains extrema and close, not the order of level visits.
Explore the finite graph of relevant price landmarks, allowing repeated
visits. Equal states are deduplicated; completed paths survive restarts.
This is a price-path model, not an assertion of exchange queue fills.
"""
from collections import deque
from dataclasses import dataclass, asdict, replace
from decimal import Decimal
from math import isfinite

VERSION = "paper-path-v3"
MINUTE = 60000
HOUR_MS = 3_600_000
ACTIVE_PHASES = ("AWAITING_ENTRY", "OPEN", "TP1_HIT")


@dataclass(frozen=True)
class Path:
    phase: str = "AWAITING_ENTRY"
    filled: int | None = None
    tp1: int | None = None
    exit_time: int | None = None
    exit_price: float | None = None
    mfe: float = 0.0
    mae: float = 0.0
    mfe_upper: float | None = None
    mae_upper: float | None = None


def _excursion(p, x, entry):
    if p.phase not in ("OPEN", "TP1_HIT"):
        return p
    return replace(p, mfe=max(p.mfe,x-entry), mae=max(p.mae,entry-x),
                   mfe_upper=max(p.mfe if p.mfe_upper is None else p.mfe_upper,x-entry),
                   mae_upper=max(p.mae if p.mae_upper is None else p.mae_upper,entry-x))


def _event(p, x, ts, entry, stop, tp1, tp2, be, penetrate, sign,
           deadline, hold, invalidate, opening=False, observed=False):
    """x and all levels are direction-normalized; exits store actual prices."""
    if p.phase not in ACTIVE_PHASES:
        return p
    if p.phase == "AWAITING_ENTRY":
        if ts+MINUTE > deadline:
            return replace(p, phase="NO_ENTRY", exit_time=ts)
        if invalidate and x >= tp1:
            return replace(p, phase="INVALIDATED", exit_time=ts)
        if x > penetrate:
            return p
        p = replace(p, phase="OPEN", filled=ts)
    p = _excursion(p,x,entry)
    if opening and ts >= p.filled+hold:
        return replace(p, phase="TP1_TIMEOUT" if p.tp1 is not None else "TIMEOUT",
                       exit_time=ts, exit_price=sign*x)
    if p.phase == "OPEN":
        if x <= stop:
            return replace(p, phase="STOPPED", exit_time=ts,
                           exit_price=sign*(x if opening or observed else stop))
        if x >= tp1:
            p = replace(p, phase="TP1_HIT", tp1=ts)
    if p.phase == "TP1_HIT":
        if x >= tp2:
            return replace(p, phase="TP2_HIT", exit_time=ts, exit_price=sign*tp2)
        if x <= be:
            return replace(p, phase="TP1_THEN_STOP" if be==stop else "TP1_THEN_BREAKEVEN",
                           exit_time=ts,exit_price=sign*(x if opening or observed else be))
    return p


def _bar_paths(p, candle, trade, policy):
    ts = int(candle[0])
    o,h,l,c = map(float,candle[1:5])
    if not all(isfinite(x) and x>0 for x in (o,h,l,c)) or not l<=min(o,c)<=max(o,c)<=h:
        raise ValueError("invalid 1m OHLC")
    if p.phase not in ACTIVE_PHASES:
        return {p}
    sign = -1 if trade["side"] == "SHORT" else 1
    entry,stop,tp1,tp2 = (sign*trade[k] for k in ("entry_price","stop_price","tp1_price","tp2_price"))
    be = sign*policy.get("be_stop_price",trade["entry_price"])
    penetrate = float(Decimal(str(entry))-Decimal(str(policy.get("fill_penetration",0))))
    deadline = min(trade["sent_at_ms"]+policy.get("entry_window_ms",3600000),
                   policy.get("expires_at_ms",trade["sent_at_ms"]+policy.get("entry_window_ms",3600000)))
    hold = policy.get("max_hold_ms",86400000)
    if p.phase == "AWAITING_ENTRY" and ts < trade["sent_at_ms"]+policy.get("fill_delay_ms",0):
        return {replace(p,phase="NO_ENTRY",exit_time=ts) if ts+MINUTE>deadline else p}
    o,c = sign*o,sign*c
    lo,hi = sorted((sign*l,sign*h))
    levels = sorted({lo,hi,o,c,*(x for x in (entry,stop,tp1,tp2,be,penetrate) if lo<=x<=hi)})
    def event(path,x,opening=False):
        return _event(path,x,ts,entry,stop,tp1,tp2,be,penetrate,sign,deadline,hold,
                      policy.get("invalidate_target_before_entry",False),opening)
    start=levels.index(o)
    first=event(p,o,True)
    if first.phase not in ACTIVE_PHASES:
        return {first}
    initial=(start,o==lo,o==hi,first)
    seen={initial}
    todo=deque([initial])
    results=set()
    while todo:
        i,hit_lo,hit_hi,path=todo.popleft()
        if path.phase not in ACTIVE_PHASES:
            # Remaining OHLC extrema/close can occur after exposure ends.
            results.add(path)
            continue
        if levels[i]==c and hit_lo and hit_hi:
            results.add(path)
        for j in (i-1,i+1):
            if 0<=j<len(levels):
                x=levels[j]
                state=(j,hit_lo or x==lo,hit_hi or x==hi,event(path,x))
                if state not in seen:
                    seen.add(state)
                    todo.append(state)
    if not results:
        raise ValueError("no feasible OHLC path")
    return results


def verified_aggregate_prices(candle, rows):
    """Accept only a complete, unambiguously ordered public trade minute.

    Kline count and volume must agree with the aggregate raw-ID spans.
    OHLC alone cannot establish completeness. Reject tied timestamps at
    different prices, gaps, non-contiguous raw IDs or truncated responses.
    """
    try:
        if len(candle)<9 or not isinstance(rows,list) or not 0<len(rows)<1000:
            return None
        start=int(candle[0])
        end=start+MINUTE
        volume=Decimal(0)
        count=0
        prices=[]
        previous=None
        for row in rows:
            a,first,last,ts=(int(row[k]) for k in ("a","f","l","T"))
            price=Decimal(str(row["p"]))
            qty=Decimal(str(row["q"]))
            if not (start<=ts<end and first<=last and price.is_finite()
                    and qty.is_finite() and price>0 and qty>0):
                return None
            if previous is not None:
                pa,pl,pt,pp=previous
                if a!=pa+1 or first!=pl+1 or ts<pt or (ts==pt and price!=pp):
                    return None
            previous=(a,last,ts,price)
            prices.append(price)
            count+=last-first+1
            volume+=qty
        o,h,l,c=map(lambda x:Decimal(str(x)),candle[1:5])
        if (count!=int(candle[8]) or volume!=Decimal(str(candle[5]))
                or (prices[0],max(prices),min(prices),prices[-1])!=(o,h,l,c)):
            return None
        return [float(x) for x in prices]
    except (KeyError,TypeError,ValueError,ArithmeticError,OverflowError):
        return None


def _observed_path(path, candle, trade, policy, prices):
    """Replay verified prints; funding times remain conservative minute buckets."""
    ts=int(candle[0])
    sign=-1 if trade["side"]=="SHORT" else 1
    entry,stop,tp1,tp2=(sign*trade[k] for k in
                       ("entry_price","stop_price","tp1_price","tp2_price"))
    be=sign*policy.get("be_stop_price",trade["entry_price"])
    penetrate=float(Decimal(str(entry))-Decimal(str(policy.get("fill_penetration",0))))
    deadline=min(trade["sent_at_ms"]+policy.get("entry_window_ms",3600000),
                 policy.get("expires_at_ms",trade["sent_at_ms"]+policy.get("entry_window_ms",3600000)))
    if path.phase=="AWAITING_ENTRY" and ts<trade["sent_at_ms"]+policy.get("fill_delay_ms",0):
        return replace(path,phase="NO_ENTRY",exit_time=ts) if ts+MINUTE>deadline else path
    for i,price in enumerate(prices):
        path=_event(path,sign*price,ts,entry,stop,tp1,tp2,be,penetrate,sign,
                    deadline,policy.get("max_hold_ms",86400000),
                    policy.get("invalidate_target_before_entry",False),opening=i==0,observed=True)
        if path.phase not in ACTIVE_PHASES:
            break
    return path


def path_economics(trade, path):
    p=trade["journal_json"]
    if path.filled is None:
        return 0.0,0.0,0.0
    entry=trade["entry_price"]
    risk=abs(entry-trade["stop_price"])
    sign=-1 if trade["side"]=="SHORT" else 1
    f=p.get("tp1_fraction",.5) if path.tp1 is not None else 0
    notional=f*trade["tp1_price"]+(1-f)*path.exit_price
    gross=sign*(notional-entry)/risk
    cost=(entry*p["fee_bps"]+notional*(p["fee_bps"]+p["exit_friction_bps"]))/10000/risk
    return gross,cost,gross-cost


def merge_equivalent_paths(paths):
    """Collapse excursion-only differences without losing marginal extrema.

    Execution and funding depend on phase, entry/partial/exit times and
    exit price, not on excursion. Keep the four marginal MFE/MAE bounds.
    Do not merge distinct exposure or cash-flow histories.
    """
    merged={}
    for path in paths:
        key=(path.phase,path.filled,path.tp1,path.exit_time,path.exit_price)
        prev=merged.get(key)
        high_mfe=path.mfe if path.mfe_upper is None else path.mfe_upper
        high_mae=path.mae if path.mae_upper is None else path.mae_upper
        if prev is None:
            merged[key]=replace(path,mfe_upper=high_mfe,mae_upper=high_mae)
        else:
            merged[key]=replace(prev,mfe=min(prev.mfe,path.mfe),mae=min(prev.mae,path.mae),
                                mfe_upper=max(prev.mfe_upper,high_mfe),
                                mae_upper=max(prev.mae_upper,high_mae))
    return set(merged.values())


def advance_paths(trade,candles,agg_loader=None):
    trade=dict(trade)
    p=trade["journal_json"]=dict(trade.get("journal_json") or {})
    if p.get("execution_version")!=VERSION or p.get("entry_mode") not in ("passive_limit","market_delayed_proxy"):
        raise ValueError("path engine requires versioned execution policy")
    if p.get("execution_paths"):
        paths={Path(**x) for x in p["execution_paths"]}
    elif trade["status"]=="AWAITING_ENTRY":
        paths={Path()}
    elif trade["status"] in ("OPEN","TP1_HIT"):
        risk=abs(trade["entry_price"]-trade["stop_price"])
        paths={Path(trade["status"],trade["filled_at_ms"],trade.get("tp1_at_ms"),
                    mfe=p.get("mfe_r",0)*risk,mae=p.get("mae_r",0)*risk)}
    else:
        return trade
    for bar in candles:
        ts=int(bar[0])
        if ts!=trade["last_checked_ms"]+MINUTE:
            raise ValueError("noncontiguous 1m candles")
        if p.get("entry_mode")=="market_delayed_proxy" and any(x.phase=="AWAITING_ENTRY" for x in paths):
            # One deterministic first eligible future full-minute open.
            # No retrospective claim of a bid/ask or exact second fill.
            if ts<trade["sent_at_ms"]+p["fill_delay_ms"]:
                trade["last_checked_ms"]=ts
                continue
            from .engine import price_round
            from .execution import cost_break_even
            sign=1 if trade["side"]=="LONG" else -1
            opening=float(bar[1])
            if not isfinite(opening) or opening<=0:
                raise ValueError("invalid market proxy open")
            deadline=min(trade["sent_at_ms"]+p["entry_window_ms"],
                         p.get("expires_at_ms",trade["sent_at_ms"]+p["entry_window_ms"]))
            reason=None
            fill=None
            risk=None
            cost=None
            if ts+MINUTE>deadline:
                reason="entry_window_expired"
            elif sign*(opening-trade["stop_price"])<=0:
                reason="entry_drift_or_stop"
            else:
                fill=price_round(opening*(1+sign*(p["spread_bps"]/2+p["slippage_bps"])/10000),
                                 p["tick_size"],up=sign==1)
                risk=sign*(fill-trade["stop_price"])
                cost=(2*p["fee_bps"]+p["exit_friction_bps"])/10000*fill/risk if risk>0 else None
                if not p["price_min"]<=fill<=p["price_max"] or risk<=0:
                    reason="entry_drift_or_stop"
                elif not .55<=risk/p["entry_atr5"]<=2.50 or risk/fill>.015:
                    reason="entry_risk"
                elif cost is None or cost>p["max_entry_cost_r"]:
                    reason="entry_cost"
            if reason:
                paths={replace(x,phase="NO_ENTRY",exit_time=ts) if x.phase=="AWAITING_ENTRY" else x for x in paths}
                p["market_proxy_rejection"]=reason
                trade["last_checked_ms"]=ts
                break
            trade.update(entry_price=fill,
                         tp1_price=price_round(fill+sign*p["tp1_r"]*risk,p["tick_size"],up=sign==1),
                         tp2_price=price_round(fill+sign*p["tp2_r"]*risk,p["tick_size"],up=sign==1))
            p["be_stop_price"]=(cost_break_even(fill,sign,p["fee_bps"],p["exit_friction_bps"],p["tick_size"])
                                if p.get("cost_adjusted_be") else fill)
            p.update(actual_entry_drift_bps=sign*(fill-p["reference_entry"])/p["reference_entry"]*10000,
                     proxy_open_price=opening,proxy_fill_ms=ts,
                     realized_proxy_delay_ms=ts-trade["sent_at_ms"],
                     entry_friction_embedded=True,entry_friction_r=abs(fill-opening)/risk)
            paths={replace(x,phase="OPEN",filled=ts) if x.phase=="AWAITING_ENTRY" else x for x in paths}
        candidates={q for path in paths for q in _bar_paths(path,bar,trade,p)}
        # Spend a public request only when OHLC leaves multiple feasible paths.
        if agg_loader is not None and len(candidates)>1 and any(x.phase in ACTIVE_PHASES for x in paths):
            try:
                prices=verified_aggregate_prices(bar,agg_loader(trade["symbol"],ts))
            except Exception:
                prices=None
            if prices is not None:
                candidates={_observed_path(x,bar,trade,p,prices) for x in paths}
                p["agg_verified_minutes"]=p.get("agg_verified_minutes",0)+1
            else:
                p["agg_unresolved_minutes"]=p.get("agg_unresolved_minutes",0)+1
        paths=merge_equivalent_paths(candidates)
        trade["last_checked_ms"]=ts
        if all(x.phase not in ACTIVE_PHASES for x in paths):
            break
    ordered=sorted(paths,key=lambda x:repr(x))
    p["execution_paths"]=[asdict(x) for x in ordered]
    active={x.phase for x in paths if x.phase in ACTIVE_PHASES}
    phases={x.phase for x in paths}
    filled=[x.filled for x in paths if x.filled is not None]
    tp=[x.tp1 for x in paths if x.tp1 is not None]
    p["fill_certain"]=len(filled)==len(paths)
    trade["filled_at_ms"]=min(filled) if filled else None
    trade["tp1_at_ms"]=min(tp) if len(tp)==len(paths) else None
    risk=abs(trade["entry_price"]-trade["stop_price"])
    exposures=[x for x in paths if x.filled is not None]
    if exposures:
        for name in ("mfe","mae"):
            values=[getattr(x,name)/risk for x in exposures]
            p[name+"_r_low"]=min(values)
            p[name+"_r_high"]=max(
                (getattr(x,name) if getattr(x,name+"_upper") is None
                 else getattr(x,name+"_upper"))/risk for x in exposures)
            p[name+"_r"]=min(values)
    if active:
        trade["status"]=next(x for x in ("OPEN","TP1_HIT","AWAITING_ENTRY") if x in active)
        trade["finished_at_ms"]=None
        p.update(net_r_low=None,net_r_high=None,costs_complete=False)
        return trade
    vals=[path_economics(trade,x) for x in paths]
    nets=[x[2] for x in vals]
    exit_prices={round(x.exit_price,9) for x in paths if x.exit_price is not None}
    multi_price_ambiguous=(len(paths)>1 and (max(nets)-min(nets)>1e-9 or len(exit_prices)>1))
    if len(phases)==1 and not multi_price_ambiguous:
        trade["status"]=next(iter(phases))
    elif not p["fill_certain"]:
        trade["status"]="AMBIGUOUS_ENTRY"
    elif len(tp)==len(paths):
        trade["status"]="TP1_AMBIGUOUS_EXIT"
    else:
        trade["status"]="AMBIGUOUS_EXIT"
    trade["finished_at_ms"]=max(x.exit_time for x in paths if x.exit_time is not None)
    trade["tp2_at_ms"]=min(x.exit_time for x in paths) if trade["status"]=="TP2_HIT" else None
    trade["stop_at_ms"]=(min(x.exit_time for x in paths)
                         if trade["status"] in ("STOPPED","TP1_THEN_BREAKEVEN","TP1_THEN_STOP") else None)
    p.update(gross_r_low=min(x[0] for x in vals),gross_r_high=max(x[0] for x in vals),
             execution_cost_r=min(x[1] for x in vals),execution_cost_r_high=max(x[1] for x in vals),
             net_r_low=min(nets),net_r_high=max(nets),
             costs_complete=not filled)
    return trade


def expected_funding_times(policy, start, end):
    """Derive all expected funding payment timestamps in [start, end].

    Steps forward from funding_next_time_ms by funding_interval_hours until > end,
    and includes any legacy funding_expected_times list. Fails closed when the
    schedule is missing and [start, end] crosses any UTC hour boundary.
    """
    legacy = set()
    for raw in policy.get("funding_expected_times", []):
        ts = int(raw)
        if start <= ts <= end:
            legacy.add(ts)
    next_raw = policy.get("funding_next_time_ms")
    interval_raw = policy.get("funding_interval_hours")
    next_ts = None
    interval_hours = None
    if next_raw is not None and interval_raw is not None:
        try:
            nt = int(next_raw)
            ih = int(interval_raw)
            if nt > 0 and 1 <= ih <= 24:
                next_ts = nt
                interval_hours = ih
        except (TypeError, ValueError, OverflowError):
            next_ts = None
            interval_hours = None
    if next_ts is None or interval_hours is None:
        if start // HOUR_MS < end // HOUR_MS:
            return set(), "missing_funding_schedule"
        return legacy, None
    interval_ms = interval_hours * HOUR_MS
    derived = set(legacy)
    t = next_ts
    if t < start:
        steps = (start - t + interval_ms - 1) // interval_ms
        t += steps * interval_ms
    while t <= end:
        derived.add(t)
        t += interval_ms
    return derived, None


def settle_path_funding(trade, events):
    """Apply each payment only to a path's possible exposed quantity.

    Timestamps in OHLC paths are minute buckets; order within a bucket is
    unknown, so retain a quantity interval. A missing explicitly expected
    payment or missing schedule across a UTC hour boundary remains pending,
    not silently zero.
    """
    p=trade["journal_json"]
    paths=[Path(**x) for x in p["execution_paths"]]
    if any(x.phase in ACTIVE_PHASES for x in paths):
        return
    by_time={}
    for e in events:
        ts=int(e["fundingTime"])
        rate=float(e["fundingRate"])
        mark=float(e["markPrice"])
        if not (isfinite(rate) and isfinite(mark) and mark>0):
            raise ValueError("invalid funding event")
        by_time[ts]=e
    possible=[x for x in paths if x.filled is not None]
    required=set()
    for x in possible:
        exp,err=expected_funding_times(p,x.filled,x.exit_time+MINUTE-1)
        if err:
            p.update(costs_complete=False,funding_pending_reason=err)
            return
        required.update(exp)
    missing=sorted(required-by_time.keys())
    if missing:
        p.update(costs_complete=False,funding_missing_times=missing,
                 funding_pending_reason="expected_payment_not_published")
        return
    p.pop("funding_missing_times",None)
    p.pop("funding_pending_reason",None)
    sign=-1 if trade["side"]=="SHORT" else 1
    risk=abs(trade["entry_price"]-trade["stop_price"])
    f=p.get("tp1_fraction",.5)
    results=[]
    for path in paths:
        gross,cost,net=path_economics(trade,path)
        lo=hi=0.0
        if path.filled is not None:
            for ts,event in sorted(by_time.items()):
                if not path.filled<=ts<path.exit_time+MINUTE:
                    continue
                rate=float(event["fundingRate"])
                mark=float(event["markPrice"])
                value=sign*rate*mark/risk
                if not isfinite(value):
                    raise ValueError("invalid funding event")
                qlo=qhi=1.0
                if path.tp1 is not None:
                    if ts>=path.tp1+MINUTE:
                        qlo=qhi=1-f
                    elif ts>=path.tp1:
                        qlo=1-f
                if ts<path.filled+MINUTE or ts>=path.exit_time:
                    qlo=0.0
                lo+=min(value*qlo,value*qhi)
                hi+=max(value*qlo,value*qhi)
        results.append((net-hi,net-lo,lo,hi))
    p.update(net_r_low=min(x[0] for x in results),
             net_r_high=max(x[1] for x in results),
             funding_r_low=min(x[2] for x in results),
             funding_r_high=max(x[3] for x in results),
             costs_complete=True)
