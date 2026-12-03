"""Read-only, bounded historical impact comparison.

Requires original entry policy plus complete closed 1m data extending
through the corrected outcome, not merely the legacy terminal candle.
No database updates, network calls or assumed funding coverage.
"""
from collections import Counter
from copy import deepcopy
from math import isfinite

from .execution_paths import VERSION, advance_paths, settle_path_funding
from .tracker import ACTIVE, MINUTE

REPLAY_VERSION="historical-impact-v1"


def compare_trade(original,bars,funding_events=None,agg_loader=None):
    original=deepcopy(original)
    p=original.get("journal_json") or {}
    result=dict(replay_version=REPLAY_VERSION,
        setup_id=p.get("setup_id"),symbol=original.get("symbol"),
        cohort=original.get("cohort",original.get("strategy_version")),
        original_status=original.get("status"),original_net_r_low=p.get("net_r_low"),
        original_net_r_high=p.get("net_r_high"),
        original_costs_complete=p.get("costs_complete") is True,
        corrected_status=None,corrected_net_r_low=None,corrected_net_r_high=None,
        comparable=False,reason=None)
    def unavailable(reason):
        result["reason"]=reason
        return result
    if original.get("status") in ACTIVE:
        return unavailable("original_unresolved")
    if p.get("cost_model")!="paper-v2" or p.get("entry_mode")!="passive_limit":
        return unavailable("unsupported_or_missing_original_policy")
    required=("fee_bps","exit_friction_bps","tp1_fraction","be_stop_price",
              "entry_window_ms","max_hold_ms","fill_penetration","fill_delay_ms",
              "invalidate_target_before_entry","reference_entry")
    if any(k not in p for k in required):
        return unavailable("missing_original_policy_parameters")
    if not bars:
        return unavailable("missing_closed_candles")
    try:
        sent=int(original["sent_at_ms"])
        cursor=(sent+MINUTE-1)//MINUTE*MINUTE-MINUTE
        clean={k:deepcopy(p[k]) for k in required}
        for k in ("expires_at_ms","funding_expected_times","funding_next_time_ms",
                  "funding_interval_hours","funding_schedule_observed_ms","funding_info_observed_ms"):
            if k in p:
                clean[k]=deepcopy(p[k])
        clean.update(execution_version=VERSION,entry_mode="passive_limit",cost_model="paper-v2")
        trade=dict(original,status="AWAITING_ENTRY",filled_at_ms=None,tp1_at_ms=None,
                   tp2_at_ms=None,stop_at_ms=None,finished_at_ms=None,
                   last_checked_ms=cursor,journal_json=clean)
        entry,stop,tp1,tp2=(float(trade[k]) for k in ("entry_price","stop_price","tp1_price","tp2_price"))
        sign=1 if trade["side"]=="LONG" else -1
        if not (all(isfinite(x) and x>0 for x in (entry,stop,tp1,tp2))
                and sign*stop<sign*entry<sign*tp1<sign*tp2):
            return unavailable("invalid_original_price_geometry")
        # No assumption of missing bars, including bars after legacy closure.
        corrected=advance_paths(trade,bars,agg_loader=agg_loader)
    except (ValueError,TypeError,KeyError,IndexError,ArithmeticError,OverflowError):
        return unavailable("invalid_or_noncontiguous_replay_data")
    result["corrected_status"]=corrected["status"]
    if corrected["status"] in ACTIVE:
        return unavailable("corrected_path_still_open_or_history_ends_early")
    cp=corrected["journal_json"]
    if not cp.get("costs_complete"):
        if funding_events is None:
            return unavailable("funding_history_not_supplied")
        try:
            if not isinstance(funding_events,list) or len(funding_events)>=1000:
                return unavailable("funding_history_invalid_or_truncated")
            seen=set()
            for e in funding_events:
                ts=int(e["fundingTime"])
                if ts in seen or not isfinite(float(e["fundingRate"])) or not isfinite(float(e["markPrice"])) or float(e["markPrice"])<=0:
                    return unavailable("invalid_funding_history")
                seen.add(ts)
            settle_path_funding(corrected,funding_events)
        except (ValueError,TypeError,KeyError,ArithmeticError):
            return unavailable("invalid_funding_history")
        if not cp.get("costs_complete"):
            return unavailable("expected_funding_missing")
    result.update(corrected_net_r_low=cp.get("net_r_low"),corrected_net_r_high=cp.get("net_r_high"))
    def lower(status,value,complete):
        if status in ("NO_ENTRY","INVALIDATED"):
            return 0.0
        return float(value) if complete and value is not None and isfinite(float(value)) else None
    old=lower(result["original_status"],result["original_net_r_low"],result["original_costs_complete"])
    new=lower(result["corrected_status"],result["corrected_net_r_low"],cp.get("costs_complete"))
    if old is None or new is None:
        return unavailable("original_or_corrected_economics_incomplete")
    result.update(comparable=True,delta_net_r_low=new-old,original_comparison_r=old,corrected_comparison_r=new)
    return result


def summarize_impact(rows):
    comparable=[r for r in rows if r["comparable"]]
    return dict(replay_version=REPLAY_VERSION,total=len(rows),comparable=len(comparable),
                unreconstructible=len(rows)-len(comparable),
                unreconstructible_reasons=dict(Counter(r["reason"] for r in rows if not r["comparable"])),
                original_total_low_r=sum(r["original_comparison_r"] for r in comparable),
                corrected_total_low_r=sum(r["corrected_comparison_r"] for r in comparable),
                delta_total_low_r=sum(r["delta_net_r_low"] for r in comparable),
                rows=rows)


def compare_export(records):
    """Compare caller-supplied offline evidence, never fetch or change production."""
    if not isinstance(records,list) or len(records)>1000:
        raise ValueError("expected at most 1000 exported records")
    result=[]
    for row in records:
        if not isinstance(row,dict) or not isinstance(row.get("trade"),dict):
            raise ValueError("each record must contain an original trade object")
        bars=row.get("bars")
        if bars is not None and (not isinstance(bars,list) or len(bars)>10080):
            raise ValueError("expected at most seven days of closed minute bars per record")
        # No claim of zero funding without explicitly supplied covered history.
        events=row.get("funding_events") if row.get("funding_history_complete") is True else None
        result.append(compare_trade(row["trade"],bars,events))
    return summarize_impact(result)


def main():
    import argparse
    import json
    from pathlib import Path
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export",help="Local JSON evidence export; read-only")
    args=parser.parse_args()
    path=Path(args.export)
    if path.stat().st_size>100_000_000:
        parser.error("export exceeds 100 MB")
    report=compare_export(json.loads(path.read_text(encoding="utf-8")))
    print(json.dumps(report,ensure_ascii=False,allow_nan=False,indent=2))


if __name__=="__main__":
    main()
