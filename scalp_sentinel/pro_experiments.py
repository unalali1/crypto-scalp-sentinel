"""Prospective paired paper experiments, no Telegram or order interface."""
from copy import deepcopy
from math import isfinite
from .execution_paths import VERSION, MINUTE, ACTIVE_PHASES

EXPERIMENT_VERSION="pro-paired-v1"
MARKOUT_MINUTES=(1,5,15)
VCP_PREFIX="standard-pro-v2-exp-vcp-"
SFP_PREFIX="standard-pro-v2-exp-sfp-"


def _arm(signal,cohort,now_ms,**changes):
    s=deepcopy(signal)
    p=s.journal
    p.update(execution_version=VERSION,experiment_version=EXPERIMENT_VERSION,
             parent_setup=signal.setup_id,parent_cohort="standard-pro-v2",
             paired_opportunity_id=p.get("paired_opportunity_id",signal.setup_id),
             paired_latency_origin="common_research_decision",
             paired_latency_origin_ms=now_ms,shadow_only=True,
             notification_policy="silent-pro-experiment",
             notification_delivery="silent",paired_comparison=True,
             markout_state="pending",markout_horizons_minutes=list(MARKOUT_MINUTES),
             selector_context_version=p.get("selector_context_version","legacy"))
    p.update(changes)
    return cohort,s


def vcp_arms(signal,now_ms,cfg):
    if signal.strategy_version!="pro-vcp-v2" or signal.journal.get("entry_mode")!="passive_limit":
        return []
    p=signal.journal
    common=dict(experiment_family="vcp-entry",queue_model="penetration_only_no_queue_guarantee",
                entry_atr5=signal.atr5,max_entry_cost_r=cfg.pro_max_cost_r)
    out=[_arm(signal,VCP_PREFIX+"passive-30",now_ms,**common,
              fill_delay_ms=30000)]
    for delay in (30,60,120):
        out.append(_arm(signal,VCP_PREFIX+f"market-{delay}",now_ms,**common,
            entry_mode="market_delayed_proxy",fill_delay_ms=delay*1000,
            requested_delay_ms=delay*1000,
            market_price_model="next_full_minute_open_plus_decision_spread_and_slippage",
            quote_at_fill_available=False))
    out.append(_arm(signal,VCP_PREFIX+"passive-30-2tick",now_ms,**common,
                    fill_delay_ms=30000,fill_penetration=2*float(p["tick_size"])))
    out.append(_arm(signal,VCP_PREFIX+"exit-fixed-stop",now_ms,
                    **dict(common,experiment_family="vcp-exit"),
                    fill_delay_ms=30000,be_stop_price=signal.stop,
                    cost_adjusted_be=False,exit_policy="original_stop_after_tp1"))
    return out


def sfp_direction_candidate(signal):
    if signal.strategy_version!="pro-sfp-v2":
        return False
    reason=getattr(signal,"research",{}).get("btc_direction_reason")
    return (reason in ("aligned","self","btc_15m_opposing","btc_5m_impulse_opposing")
            and all(v for k,v in signal.checks.items() if k!="btc alignment")
            and "btc alignment" in signal.checks)


def sfp_arms(signal,now_ms):
    if not sfp_direction_candidate(signal):
        return []
    p=signal.journal
    common=dict(experiment_family="sfp-direction-veto",
                queue_model="penetration_only_no_queue_guarantee",
                original_btc_alignment=bool(signal.checks["btc alignment"]),
                comparison_scope="before_portfolio_selection_after_execution_gates")
    return [_arm(signal,SFP_PREFIX+"direction-on",now_ms,**common,
                 direction_veto_enabled=True,policy_no_entry=not signal.checks["btc alignment"]),
            _arm(signal,SFP_PREFIX+"direction-off",now_ms,**common,
                 direction_veto_enabled=False,policy_no_entry=False)]


def update_markouts(trade,client,now_ms):
    """Measure price-only markouts at closed minute boundaries, not P&L.

    A unique fill minute is required; ambiguity is disclosed, never averaged.
    Request one contiguous range after the 15-minute horizon matures.
    """
    p=trade.get("journal_json") or {}
    if p.get("markout_state")!="pending":
        return
    paths=p.get("execution_paths") or []
    if not paths:
        if trade["status"] not in ACTIVE_PHASES:
            p.update(markout_state="unavailable",markout_reason="no_path_exposure")
        return
    times={x.get("filled") for x in paths}
    if None in times or len(times)!=1:
        if trade["status"] not in ACTIVE_PHASES:
            p.update(markout_state="unavailable",markout_reason="no_or_ambiguous_fill")
        return
    fill_ms=next(iter(times))
    # Fill time is bucketed; horizons are from the end of that minute.
    last=fill_ms+max(MARKOUT_MINUTES)*MINUTE
    if now_ms<last+MINUTE+2000:
        return
    start=fill_ms+MINUTE
    bars=client.get("/fapi/v1/klines",symbol=trade["symbol"],interval="1m",
                    startTime=start,endTime=last+MINUTE-1,limit=max(MARKOUT_MINUTES))
    if not isinstance(bars,list) or len(bars)!=max(MARKOUT_MINUTES):
        p["markout_reason"]="incomplete_markout_history"
        return
    try:
        if [int(b[0]) for b in bars]!=list(range(start,last+MINUTE,MINUTE)):
            raise ValueError("noncontiguous markout bars")
        closes=[float(b[4]) for b in bars]
        if not all(isfinite(x) and x>0 for x in closes):
            raise ValueError("invalid markout prices")
    except (ValueError,TypeError,IndexError):
        p["markout_reason"]="invalid_markout_history"
        return
    sign=1 if trade["side"]=="LONG" else -1
    entry=trade["entry_price"]
    risk=abs(entry-trade["stop_price"])
    p.update(markout_state="complete",markout_time_basis="fill_minute_end",
             markout_bps={str(n):sign*(closes[n-1]-entry)/entry*10000 for n in MARKOUT_MINUTES},
             markout_r={str(n):sign*(closes[n-1]-entry)/risk for n in MARKOUT_MINUTES})
    p.pop("markout_reason",None)
