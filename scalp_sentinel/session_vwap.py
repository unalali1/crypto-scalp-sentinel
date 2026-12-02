"""UTC-session VWAP from disjoint, fully closed exchange bars.

Kept separate from frozen v1/v2 selector helpers until selector versioning
and cohort comparison are wired. Dispersion is between bar VWAPs, not
tick-level variance.
"""
from decimal import Decimal
from math import sqrt

DAY_MS=86400000


def utc_session_vwap(snapshot, asof_ms):
    start=asof_ms//DAY_MS*DAY_MS
    available={}
    for tf,duration in (("5m",300000),("15m",900000),("1h",3600000)):
        for row in snapshot.get(tf) or []:
            if len(row)<8:
                continue
            opened=int(row[0])
            closed=int(row[6])+1
            if opened<start or closed>asof_ms or closed-opened!=duration:
                continue
            base=Decimal(str(row[5]))
            quote=Decimal(str(row[7]))
            if not base.is_finite() or not quote.is_finite() or base<0 or quote<0 or (base==0 and quote!=0):
                raise ValueError("invalid session volume")
            key=(opened,closed)
            value=(base,quote)
            if key in available and available[key]!=value:
                raise ValueError("conflicting duplicate bar")
            available[key]=value
    # Prefer broad fully closed intervals, then fill uncovered edges
    # with finer bars. A session with a hole is explicitly incomplete.
    selected=[]
    for (opened,closed),(base,quote) in sorted(available.items(),key=lambda x:(-(x[0][1]-x[0][0]),x[0][0])):
        if not any(opened<b and closed>a for a,b,_,_ in selected):
            selected.append((opened,closed,base,quote))
    selected.sort()
    base=sum((x[2] for x in selected),Decimal(0))
    quote=sum((x[3] for x in selected),Decimal(0))
    cursor=start
    complete=True
    for opened,closed,_,_ in selected:
        complete=complete and opened==cursor
        cursor=closed
    complete=complete and cursor==asof_ms//300000*300000
    if base<=0:
        return None,0.0,False
    vwap=quote/base
    variance=sum((b*(q/b-vwap)**2 for _,_,b,q in selected if b>0),Decimal(0))/base
    return float(vwap),sqrt(float(variance)),complete
