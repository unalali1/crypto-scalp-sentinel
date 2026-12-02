"""Paper risk diagnostics, no capital, leverage or real position assumptions."""
from collections import defaultdict, Counter
from math import isfinite
from .tracker import ACTIVE
from .research import correlation


def aligned_returns(snapshot,asof_ms):
    rows=(snapshot or {}).get("5m",[])[-61:]
    try:
        if len(rows)<31 or int(rows[-1][0])!=asof_ms//300000*300000-300000:
            return {}
        stamps=[int(r[0]) for r in rows]
        prices=[float(r[4]) for r in rows]
        if (any(b-a!=300000 for a,b in zip(stamps,stamps[1:]))
                or any(int(r[6])+1!=t+300000 for r,t in zip(rows,stamps))
                or not all(isfinite(p) and p>0 for p in prices)):
            return {}
        return {t:b/a-1 for t,a,b in zip(stamps[1:],prices,prices[1:])}
    except (TypeError,ValueError,IndexError,OverflowError):
        return {}


def exposure(t):
    p=t.get("journal_json") or {}
    fraction=p.get("tp1_fraction",.5)
    if t["status"]=="AWAITING_ENTRY":
        return 0.0,1.0 # contingent only
    paths=p.get("execution_paths")
    if paths:
        values=[1.0 if x["phase"]=="OPEN" else 1-fraction if x["phase"]=="TP1_HIT" else 0.0 for x in paths]
        contingent=max(values+[1.0] if any(x["phase"]=="AWAITING_ENTRY" for x in paths) else values)
        return min(values),contingent
    if t["status"]=="TP1_HIT":
        return (0.0 if p.get("partial_path_pending") else 1-fraction),1-fraction
    if t["status"]=="OPEN":
        return 1.0,1.0
    return 0.0,0.0


def risk_report(cohorts,snapshots,asof_ms,threshold=.75):
    """Report each arm separately; never sum alternative experiment arms."""
    series={s:aligned_returns(snap,asof_ms) for s,snap in snapshots.items()}
    result={}
    for cohort,trades in sorted(cohorts.items()):
        active=[t for t in trades if t["status"] in ACTIVE]
        rows=[]
        for t in active:
            low,high=exposure(t)
            p=t.get("journal_json") or {}
            rows.append(dict(symbol=t["symbol"],side=t["side"],status=t["status"],
                exposure_low=low,exposure_upper_including_pending=high,
                tracking_lag_ms=max(0,asof_ms-t.get("last_checked_ms",t.get("sent_at_ms",asof_ms))),
                has_data_gap=p.get("tracking_gap_ms") is not None))
        # Pair each distinct symbol/side combination once, cap output.
        pairs=[]
        unique=list({(r["symbol"],r["side"]):r for r in rows}.values())
        pair_input=unique[:100]
        for i,x in enumerate(pair_input):
            for y in pair_input[i+1:]:
                if x["symbol"]==y["symbol"]:
                    corr=1.0
                else:
                    corr=correlation(series.get(x["symbol"],{}),series.get(y["symbol"],{}))
                signed=None if corr is None else corr*(1 if x["side"]==y["side"] else -1)
                pairs.append(dict(a=x["symbol"],b=y["symbol"],signed_corr=signed,
                                  risk_flag="unknown" if signed is None else "high" if signed>=threshold else "not_high"))
        result[cohort]=dict(active=len(rows),statuses=dict(Counter(r["status"] for r in rows)),
            gross_unit_exposure_low=sum(r["exposure_low"] for r in rows),
            gross_unit_exposure_upper=sum(r["exposure_upper_including_pending"] for r in rows),
            long_unit_upper=sum(r["exposure_upper_including_pending"] for r in rows if r["side"]=="LONG"),
            short_unit_upper=sum(r["exposure_upper_including_pending"] for r in rows if r["side"]=="SHORT"),
            max_tracking_lag_ms=max((r["tracking_lag_ms"] for r in rows),default=0),
            gap_count=sum(r["has_data_gap"] for r in rows),
            correlation_pair_scope="unique_symbol_side",correlation_input_truncated=len(unique)>len(pair_input),
            correlation_pairs=pairs,unknown_pairs=sum(p["risk_flag"]=="unknown" for p in pairs),
            high_pairs=sum(p["risk_flag"]=="high" for p in pairs),positions=rows)
    return dict(asof_ms=asof_ms,cohorts=result,
        note="Independent paper arms, unit fractions of initial exposure, not account risk or notional. Pending entries included only in upper envelope.")
