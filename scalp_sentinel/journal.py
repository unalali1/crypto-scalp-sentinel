"""Durable setup deduplication, isolated shadow outcomes and replay archive."""
import gzip
import json
import logging
import time
from copy import deepcopy
from .tracker import ACTIVE, MINUTE, advance_trade, COLUMNS, _persist, bounded_agg_loader, TrackingHistory
from .performance import settle_funding

log=logging.getLogger("sentinel.journal")
SCORE_LOW_COHORT='standard-score-v1-low'


def paper_trade(signal, now_ms):
    return dict(symbol=signal.symbol, side=signal.side, sent_at_ms=now_ms,
        entry_price=signal.entry,stop_price=signal.stop,tp1_price=signal.tp1,tp2_price=signal.tp2,
        status="AWAITING_ENTRY",filled_at_ms=None,tp1_at_ms=None,tp2_at_ms=None,stop_at_ms=None,
        last_checked_ms=((now_ms+MINUTE-1)//MINUTE)*MINUTE-MINUTE,
        finished_at_ms=None,strategy_version=signal.strategy_version,
        journal_json=dict(signal.journal))


def catch_up(trade, client, now_ms, agg_loader=None, deadline=None, history=None, reserve_seconds=10.0):
    history=history if history is not None else TrackingHistory(client)
    last=((now_ms-2000)//MINUTE-1)*MINUTE
    for _ in range(2):
        if deadline is not None and time.monotonic()+reserve_seconds>=deadline:
            break
        start=trade["last_checked_ms"]+MINUTE
        if start>last or trade["status"] not in ACTIVE:
            break
        end=min(last,start+999*MINUTE)
        bars,gap=history.get(trade["symbol"],start,end)
        if bars:
            trade=advance_trade(trade,bars,agg_loader=agg_loader)
        p=trade.setdefault("journal_json",{})
        if gap is not None and trade["status"] in ACTIVE:
            p.update(tracking_gap_ms=gap,tracking_gap_reason="missing_or_invalid_closed_minute",
                     tracking_gap_observed_ms=now_ms)
            break
        p.pop("tracking_gap_ms",None)
        p.pop("tracking_gap_reason",None)
    return trade


def funding(trade, client, now_ms):
    from .execution_paths import expected_funding_times
    p=trade.get("journal_json") or {}
    if trade["status"] in ACTIVE or p.get("costs_complete") or not p.get("cost_model"):
        return
    if p.get("net_r_low") is None:
        p["costs_complete"]=True
        return
    # Wait until the outcome candle has closed before querying funding.
    if now_ms < trade["finished_at_ms"]+MINUTE+5000:
        return
    start=trade.get("filled_at_ms")
    if start is None:
        start=trade["sent_at_ms"]
    end=trade["finished_at_ms"]+MINUTE-1
    expected,schedule_err=expected_funding_times(p,start,end)
    if schedule_err:
        p.update(costs_complete=False,funding_pending_reason=schedule_err)
        return
    events=client.get("/fapi/v1/fundingRate",symbol=trade["symbol"],
        startTime=start,endTime=end,limit=100)
    if not isinstance(events,list) or len(events)>=100:
        p.update(costs_complete=False,funding_pending_reason="invalid_or_truncated_history")
        return
    try:
        by_time={int(e["fundingTime"]):e for e in events}
        if len(by_time)!=len(events) or any(
                not start<=ts<=end or e.get("symbol",trade["symbol"])!=trade["symbol"]
                for ts,e in by_time.items()):
            raise ValueError("invalid funding history")
        from math import isfinite
        if any(not isfinite(float(e["fundingRate"])) or not isfinite(float(e["markPrice"]))
                or float(e["markPrice"])<=0 for e in events):
            raise ValueError("invalid funding value")
    except (KeyError,TypeError,ValueError,OverflowError):
        p.update(costs_complete=False,funding_pending_reason="invalid_funding_history")
        return
    missing=sorted(expected-by_time.keys())
    if missing:
        p.update(costs_complete=False,funding_missing_times=missing,
                 funding_pending_reason="expected_payment_not_published")
        return
    p.pop("funding_pending_reason",None)
    p.pop("funding_missing_times",None)
    settle_funding(trade,events)


class Journal:
    def __init__(self, conn=None):
        self.conn=conn
        self.memory_setups=set()
        self.memory_opportunities={}
        self.memory_trades=[]
        self.memory_confluences=set()
        self.memory_price_zones=set()
        self.memory_price_zone_state={}
        self.memory_price_zone_events=[]
        if conn is not None:
            from .tracker import table_exists, column_exists, index_exists, run_ddl_with_retry
            stmts=[]
            tables=[
                ("scalp_standard_scans", """CREATE TABLE IF NOT EXISTS scalp_standard_scans (
                    observed_ms BIGINT PRIMARY KEY, metrics JSONB NOT NULL)"""),
                ("scalp_daily_reports", """CREATE TABLE IF NOT EXISTS scalp_daily_reports (
                    report_day TEXT PRIMARY KEY, report JSONB NOT NULL,
                    created_ms BIGINT NOT NULL, delivery TEXT NOT NULL DEFAULT 'disabled')"""),
                ("scalp_setup_claims", """CREATE TABLE IF NOT EXISTS scalp_setup_claims (
                    cohort TEXT NOT NULL, setup_id TEXT NOT NULL, symbol TEXT NOT NULL,
                    claimed_ms BIGINT NOT NULL, delivery TEXT NOT NULL DEFAULT 'reserved',
                    PRIMARY KEY(cohort,setup_id))"""),
                ("scalp_shadow_outcomes", """CREATE TABLE IF NOT EXISTS scalp_shadow_outcomes (
                    cohort TEXT NOT NULL, setup_id TEXT NOT NULL, trade JSONB NOT NULL,
                    status TEXT NOT NULL, sent_at_ms BIGINT NOT NULL,
                    PRIMARY KEY(cohort,setup_id))"""),
                ("scalp_replay_frames", """CREATE TABLE IF NOT EXISTS scalp_replay_frames (
                    symbol TEXT NOT NULL, observed_ms BIGINT NOT NULL,
                    payload BYTEA NOT NULL, PRIMARY KEY(symbol,observed_ms))"""),
                ("scalp_assessments", """CREATE TABLE IF NOT EXISTS scalp_assessments (
                    symbol TEXT NOT NULL, observed_ms BIGINT NOT NULL, version TEXT NOT NULL,
                    side TEXT NOT NULL, checks JSONB NOT NULL, eligible BOOLEAN NOT NULL,
                    reason TEXT, PRIMARY KEY(symbol,observed_ms,version,side))"""),
                ("scalp_swing_assessments", """CREATE TABLE IF NOT EXISTS scalp_swing_assessments (
                    symbol TEXT NOT NULL, bar_close_ms BIGINT NOT NULL,
                    side TEXT NOT NULL, evaluated_ms BIGINT NOT NULL,
                    setup_id TEXT NOT NULL, checks JSONB NOT NULL,
                    decision TEXT NOT NULL, details JSONB NOT NULL,
                    PRIMARY KEY(symbol,bar_close_ms,side))"""),
                ("scalp_decisions", """CREATE TABLE IF NOT EXISTS scalp_decisions (
                    symbol TEXT NOT NULL, observed_ms BIGINT NOT NULL, cohort TEXT NOT NULL,
                    side TEXT NOT NULL, reason TEXT NOT NULL,
                    PRIMARY KEY(symbol,observed_ms,cohort,side))"""),
                ("scalp_opportunity_events", """CREATE TABLE IF NOT EXISTS scalp_opportunity_events (
                    cohort TEXT NOT NULL, opportunity_id TEXT NOT NULL,
                    scan_ms BIGINT NOT NULL, stage TEXT NOT NULL,
                    symbol TEXT NOT NULL, side TEXT, strategy TEXT,
                    observed_ms BIGINT NOT NULL, reason TEXT NOT NULL,
                    details JSONB NOT NULL,
                    PRIMARY KEY(cohort,opportunity_id,scan_ms,stage))"""),
                ("scalp_candidate_arrivals", """CREATE TABLE IF NOT EXISTS scalp_candidate_arrivals (
                    cohort TEXT NOT NULL, observed_ms BIGINT NOT NULL,
                    completed_ms BIGINT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
                    score INTEGER NOT NULL, rvol DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY(cohort,observed_ms,symbol,side))"""),
                ("scalp_confluence_alerts", """CREATE TABLE IF NOT EXISTS scalp_confluence_alerts (
                    alert_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL,
                    timeframe TEXT NOT NULL, pivot_ts BIGINT NOT NULL,
                    detected_ms BIGINT NOT NULL, delivery TEXT NOT NULL DEFAULT 'reserved')"""),
                ("scalp_price_zone_alerts", """CREATE TABLE IF NOT EXISTS scalp_price_zone_alerts (
                    alert_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, zone_low DOUBLE PRECISION NOT NULL,
                    zone_high DOUBLE PRECISION NOT NULL, detected_ms BIGINT NOT NULL,
                    delivery TEXT NOT NULL DEFAULT 'reserved')"""),
                ("scalp_price_zone_state", """CREATE TABLE IF NOT EXISTS scalp_price_zone_state (
                    symbol TEXT NOT NULL, zone_key TEXT NOT NULL, zone_low DOUBLE PRECISION NOT NULL,
                    zone_high DOUBLE PRECISION NOT NULL, atr1h DOUBLE PRECISION NOT NULL,
                    armed BOOLEAN NOT NULL DEFAULT TRUE, last_alert_ms BIGINT,
                    updated_ms BIGINT NOT NULL, PRIMARY KEY(symbol,zone_key))"""),
            ]
            existing={name:table_exists(conn,name) for name,_ in tables}
            for name,ddl in tables:
                if not existing[name]:
                    stmts.append(ddl)
            columns=[
                ("scalp_shadow_outcomes","tracking_attempt_ms",
                 "ALTER TABLE scalp_shadow_outcomes ADD COLUMN IF NOT EXISTS tracking_attempt_ms BIGINT NOT NULL DEFAULT 0",False),
                ("scalp_price_zone_alerts","symbol",
                 "ALTER TABLE scalp_price_zone_alerts ADD COLUMN IF NOT EXISTS symbol TEXT",True),
                ("scalp_price_zone_alerts","alert_type",
                 "ALTER TABLE scalp_price_zone_alerts ADD COLUMN IF NOT EXISTS alert_type TEXT NOT NULL DEFAULT 'immediate'",False),
                ("scalp_price_zone_alerts","context_details",
                 "ALTER TABLE scalp_price_zone_alerts ADD COLUMN IF NOT EXISTS context_details JSONB NOT NULL DEFAULT '{}'::jsonb",False),
                ("scalp_price_zone_state","rearm_count",
                 "ALTER TABLE scalp_price_zone_state ADD COLUMN IF NOT EXISTS rearm_count INTEGER NOT NULL DEFAULT 0",False),
                ("scalp_price_zone_state","observation_count",
                 "ALTER TABLE scalp_price_zone_state ADD COLUMN IF NOT EXISTS observation_count BIGINT NOT NULL DEFAULT 0",False),
            ]
            for tbl,col,ddl,in_create in columns:
                if in_create and not existing.get(tbl):
                    continue
                if not existing.get(tbl) or not column_exists(conn,tbl,col):
                    stmts.append(ddl)
            indexes=[
                ("scalp_replay_frames","scalp_replay_time",
                 "CREATE INDEX IF NOT EXISTS scalp_replay_time ON scalp_replay_frames(observed_ms)"),
                ("scalp_signal_outcomes","scalp_outcomes_status",
                 "CREATE INDEX IF NOT EXISTS scalp_outcomes_status ON scalp_signal_outcomes(status)"),
                ("scalp_shadow_outcomes","scalp_shadow_status",
                 "CREATE INDEX IF NOT EXISTS scalp_shadow_status ON scalp_shadow_outcomes(status)"),
                ("scalp_assessments","scalp_assessment_time",
                 "CREATE INDEX IF NOT EXISTS scalp_assessment_time ON scalp_assessments(observed_ms)"),
                ("scalp_decisions","scalp_decision_time",
                 "CREATE INDEX IF NOT EXISTS scalp_decision_time ON scalp_decisions(observed_ms)"),
                ("scalp_opportunity_events","scalp_opportunity_scan",
                 "CREATE INDEX IF NOT EXISTS scalp_opportunity_scan ON scalp_opportunity_events(scan_ms,cohort,stage)"),
                ("scalp_candidate_arrivals","scalp_arrival_time",
                 "CREATE INDEX IF NOT EXISTS scalp_arrival_time ON scalp_candidate_arrivals(observed_ms)"),
                ("scalp_confluence_alerts","scalp_confluence_time",
                 "CREATE INDEX IF NOT EXISTS scalp_confluence_time ON scalp_confluence_alerts(detected_ms)"),
                ("scalp_price_zone_alerts","scalp_price_zone_time",
                 "CREATE INDEX IF NOT EXISTS scalp_price_zone_time ON scalp_price_zone_alerts(detected_ms)"),
                ("scalp_price_zone_alerts","scalp_price_zone_symbol_time",
                 "CREATE INDEX IF NOT EXISTS scalp_price_zone_symbol_time ON scalp_price_zone_alerts(symbol,detected_ms)"),
            ]
            for tbl,idx,ddl in indexes:
                if not index_exists(conn,tbl,idx):
                    if tbl=="scalp_signal_outcomes" and not table_exists(conn,tbl):
                        continue
                    stmts.append(ddl)
            run_ddl_with_retry(conn,stmts)

    def record_arrivals(self,cohort,observed_ms,arrivals):
        if self.conn is None or not arrivals:
            return
        rows=[dict(symbol=sym,side=side,score=score,rvol=rvol,completed_ms=completed)
              for sym,side,score,rvol,completed in arrivals]
        self.conn.execute("""INSERT INTO scalp_candidate_arrivals
            (cohort,observed_ms,completed_ms,symbol,side,score,rvol)
            SELECT %s,%s,r.completed_ms,r.symbol,r.side,r.score,r.rvol
            FROM jsonb_to_recordset(%s::jsonb) AS r(
                symbol TEXT,side TEXT,score INTEGER,rvol DOUBLE PRECISION,completed_ms BIGINT)
            ON CONFLICT DO NOTHING""",(cohort,observed_ms,json.dumps(rows)))
        self.conn.commit()

    def record_standard_scan(self,now_ms,metrics):
        if self.conn is not None:
            self.conn.execute('INSERT INTO scalp_standard_scans VALUES (%s,%s::jsonb) ON CONFLICT DO NOTHING',
                              (now_ms,json.dumps(metrics)))
            self.conn.commit()

    def record_score_low(self,signal,now_ms):
        """Atomically freeze a setup's silent route and persist its paper trade."""
        if self.conn is None:
            if not self.claim('primary',signal,now_ms):
                return False
            self.add_shadow(SCORE_LOW_COHORT,signal,now_ms)
            return True
        try:
            row=self.conn.execute('''INSERT INTO scalp_setup_claims
                (cohort,setup_id,symbol,claimed_ms,delivery) VALUES ('primary',%s,%s,%s,'filtered')
                ON CONFLICT DO NOTHING RETURNING setup_id''',
                (signal.setup_id,signal.symbol,now_ms)).fetchone()
            if row:
                trade=paper_trade(signal,now_ms)
                self.conn.execute('''INSERT INTO scalp_shadow_outcomes
                    (cohort,setup_id,trade,status,sent_at_ms) VALUES (%s,%s,%s::jsonb,%s,%s)''',
                    (SCORE_LOW_COHORT,signal.setup_id,json.dumps(trade),trade['status'],now_ms))
            self.conn.commit()
            return row is not None
        except Exception:
            self.conn.rollback()
            raise

    def add_standard_shadows(self,signal,now_ms):
        for kind in ('hold30','hold60','market-delay'):
            s=deepcopy(signal)
            cohort='standard-'+kind
            s.journal.update(parent_strategy=signal.strategy_version,parent_setup=signal.setup_id,
                             paired_comparison=True)
            if kind=='market-delay':
                s.journal['entry_mode']='market_delayed'
            else:
                s.journal['max_hold_ms']=int(kind[4:])*60000
            self.add_shadow(cohort,s,now_ms)

    def decision(self,signal,cohort,now_ms,reason):
        log.info('signal_decision cohort=%s symbol=%s side=%s reason=%s',cohort,signal.symbol,signal.side,reason)
        if self.conn is not None:
            self.conn.execute("""INSERT INTO scalp_decisions VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT(symbol,observed_ms,cohort,side) DO UPDATE SET reason=excluded.reason""",
                (signal.symbol,now_ms,cohort,signal.side,reason))
            self.conn.commit()

    def claim_confluence(self,alert,now_ms):
        key=alert["alert_id"]
        if self.conn is None:
            if key in self.memory_confluences:
                return False
            self.memory_confluences.add(key)
            return True
        row=self.conn.execute("""INSERT INTO scalp_confluence_alerts
            (alert_id,symbol,side,timeframe,pivot_ts,detected_ms)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING alert_id""",
            (key,alert["symbol"],alert["side"],alert["timeframe"],alert["pivot_ts"],now_ms)).fetchone()
        self.conn.commit()
        return row is not None

    def confluence_delivery(self,alert,status):
        if self.conn is not None:
            self.conn.execute("UPDATE scalp_confluence_alerts SET delivery=%s WHERE alert_id=%s",
                              (status,alert["alert_id"]))
            self.conn.commit()

    def observe_price_zones(self,symbol,zones,price,now_ms):
        for zone in zones:
            key=(symbol,zone["zone_id"])
            state=self.memory_price_zone_state.get(key,{"armed":True,"last_alert_ms":None})
            if now_ms<=state.get("updated_ms",-1):
                continue
            threshold=(max(1.2*zone["atr1h"],.008*(zone["low"]+zone["high"])/2)
                       if zone.get("hysteresis_version")=="htf-v2" else .5*zone["atr1h"])
            if not state["armed"] and max(0.0,zone["low"]-price,price-zone["high"]) > threshold:
                state["armed"]=True
                state["rearm_count"]=state.get("rearm_count",0)+1
            state["observation_count"]=state.get("observation_count",0)+1
            state.update({"low":zone["low"],"high":zone["high"],"atr1h":zone["atr1h"],"updated_ms":now_ms})
            self.memory_price_zone_state[key]=state
        if self.conn is None or not zones:
            return
        # One round trip per symbol instead of an UPSERT and SELECT per zone.
        # A disarmed zone rearms only after price has moved beyond half its
        # current ATR, preserving the previous alert suppression rule.
        rows={z["zone_id"]:{"zone_key":z["zone_id"],"zone_low":z["low"],
              "zone_high":z["high"],"atr1h":z["atr1h"],
              "htf":z.get("hysteresis_version")=="htf-v2"} for z in zones}
        self.conn.execute("""INSERT INTO scalp_price_zone_state
            (symbol,zone_key,zone_low,zone_high,atr1h,updated_ms,observation_count)
            SELECT %s,z.zone_key,z.zone_low,z.zone_high,z.atr1h,%s,1
            FROM jsonb_to_recordset(%s::jsonb) AS z(
                zone_key TEXT,zone_low DOUBLE PRECISION,
                zone_high DOUBLE PRECISION,atr1h DOUBLE PRECISION,htf BOOLEAN)
            WHERE TRUE
            ON CONFLICT(symbol,zone_key) DO UPDATE SET
                zone_low=excluded.zone_low,zone_high=excluded.zone_high,
                atr1h=excluded.atr1h,updated_ms=excluded.updated_ms,
                observation_count=scalp_price_zone_state.observation_count+1,
                rearm_count=scalp_price_zone_state.rearm_count+CASE
                    WHEN NOT scalp_price_zone_state.armed AND
                    GREATEST(0.0,excluded.zone_low-%s,%s-excluded.zone_high)>
                    CASE WHEN EXISTS (SELECT 1 FROM jsonb_to_recordset(%s::jsonb)
                        AS z(zone_key TEXT,htf BOOLEAN) WHERE z.zone_key=excluded.zone_key AND z.htf)
                    THEN GREATEST(1.2*excluded.atr1h,.008*(excluded.zone_low+excluded.zone_high)/2)
                    ELSE .5*excluded.atr1h END THEN 1 ELSE 0 END,
                armed=scalp_price_zone_state.armed OR
                    GREATEST(0.0,excluded.zone_low-%s,%s-excluded.zone_high)>
                    CASE WHEN EXISTS (SELECT 1 FROM jsonb_to_recordset(%s::jsonb)
                        AS z(zone_key TEXT,htf BOOLEAN) WHERE z.zone_key=excluded.zone_key AND z.htf)
                    THEN GREATEST(1.2*excluded.atr1h,.008*(excluded.zone_low+excluded.zone_high)/2)
                    ELSE .5*excluded.atr1h END
                WHERE excluded.updated_ms>scalp_price_zone_state.updated_ms""",
            (symbol,now_ms,json.dumps(list(rows.values())),price,price,json.dumps(list(rows.values())),
             price,price,json.dumps(list(rows.values()))))
        self.conn.commit()

    def claim_price_zone(self,alert,now_ms):
        symbol=alert["symbol"]
        zone_key=alert.get("zone_key",alert.get("zone_id",alert["alert_id"]))
        if self.conn is None:
            recent=[ts for sym,ts,_kind in self.memory_price_zone_events if sym==symbol and now_ms-ts<30*60*1000]
            if recent:
                return False
            state=self.memory_price_zone_state.setdefault((symbol,zone_key),{"armed":True})
            if not state["armed"]:
                return False
            state["armed"]=False
            state["last_alert_ms"]=now_ms
            event_id=f"{symbol}:{zone_key}:{now_ms}"
            alert["event_id"]=event_id
            self.memory_price_zones.add(event_id)
            self.memory_price_zone_events.append((symbol,now_ms,alert.get("alert_type","immediate")))
            return True
        last=self.conn.execute("""SELECT MAX(detected_ms) FROM scalp_price_zone_alerts
            WHERE symbol=%s AND detected_ms>%s""",(symbol,now_ms-30*60*1000)).fetchone()[0]
        if last is not None:
            return False
        state=self.conn.execute("""SELECT armed FROM scalp_price_zone_state
            WHERE symbol=%s AND zone_key=%s""",(symbol,zone_key)).fetchone()
        if state is not None and not state[0]:
            return False
        event_id=f"{symbol}:{zone_key}:{now_ms}"
        alert_type=alert.get("alert_type","immediate")
        details={k:alert[k] for k in ("zone_key","timeframe","side","confirmation_ms",
                    "pivot_ts","context_version","price","distance","distance_pct","atr1h","indicators","role",
                    "structural_sources","structural_history_complete")
                 if k in alert}
        row=self.conn.execute("""INSERT INTO scalp_price_zone_alerts
            (alert_id,symbol,zone_low,zone_high,detected_ms,alert_type,context_details)
            VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING RETURNING alert_id""",
            (event_id,symbol,alert["low"],alert["high"],now_ms,alert_type,json.dumps(details))).fetchone()
        if row is None:
            self.conn.commit()
            return False
        self.conn.execute("""INSERT INTO scalp_price_zone_state
            (symbol,zone_key,zone_low,zone_high,atr1h,armed,last_alert_ms,updated_ms)
            VALUES (%s,%s,%s,%s,%s,FALSE,%s,%s)
            ON CONFLICT(symbol,zone_key) DO UPDATE SET armed=FALSE,
            last_alert_ms=excluded.last_alert_ms,updated_ms=excluded.updated_ms
            WHERE excluded.updated_ms >= scalp_price_zone_state.updated_ms""",
            (symbol,zone_key,alert["low"],alert["high"],alert.get("atr1h",0),now_ms,now_ms))
        alert["event_id"]=event_id
        self.conn.commit()
        return True

    def recent_price_zone_count(self,now_ms):
        cutoff=now_ms-15*60*1000
        if self.conn is None:
            self.memory_price_zone_events=[item for item in self.memory_price_zone_events if item[1]>=cutoff]
            return sum(1 for _,ts,kind in self.memory_price_zone_events if ts>=cutoff and kind=="immediate")
        row=self.conn.execute("""SELECT COUNT(*) FROM scalp_price_zone_alerts
            WHERE detected_ms>=%s AND alert_type='immediate'""",(cutoff,)).fetchone()
        return int(row[0] or 0)

    def price_zone_delivery(self,alert,status):
        if self.conn is not None:
            self.conn.execute("UPDATE scalp_price_zone_alerts SET delivery=%s WHERE alert_id=%s",
                              (status,alert.get("event_id",alert["alert_id"])))
            self.conn.commit()

    def lock(self):
        if self.conn is None:
            return True
        result=self.conn.execute("SELECT pg_try_advisory_lock(739201728)").fetchone()[0]
        self.conn.commit()
        return result

    def alive(self):
        if self.conn is not None:
            self.conn.execute("SELECT 1")
            self.conn.commit()

    def claim(self, cohort, signal, now_ms):
        key=(cohort,signal.setup_id)
        if self.conn is None:
            if key in self.memory_setups:
                return False
            self.memory_setups.add(key)
            return True
        row=self.conn.execute("""INSERT INTO scalp_setup_claims
            (cohort,setup_id,symbol,claimed_ms) VALUES (%s,%s,%s,%s)
            ON CONFLICT DO NOTHING RETURNING setup_id""",
            (cohort,signal.setup_id,signal.symbol,now_ms)).fetchone()
        self.conn.commit()
        return row is not None

    def delivery(self, cohort, signal, status):
        if self.conn is not None:
            self.conn.execute("UPDATE scalp_setup_claims SET delivery=%s WHERE cohort=%s AND setup_id=%s",
                              (status,cohort,signal.setup_id))
            self.conn.commit()

    def pending_delivery(self):
        if self.conn is None:
            return False
        # A committed outcome proves delivery was recorded even if the worker
        # died before updating the claim. Otherwise do not guess or resend.
        self.conn.execute("""UPDATE scalp_setup_claims c SET delivery='sent'
            WHERE cohort='primary' AND delivery IN ('reserved','uncertain')
            AND EXISTS (SELECT 1 FROM scalp_signal_outcomes o
                        WHERE o.journal_json->>'setup_id'=c.setup_id)""")
        found=self.conn.execute("SELECT 1 FROM scalp_setup_claims WHERE cohort='primary' AND delivery IN ('reserved','uncertain') LIMIT 1").fetchone()
        self.conn.commit()
        return found is not None

    def active(self, cohort):
        if self.conn is None:
            return [t for t in self.memory_trades if t.get("cohort")==cohort and t["status"] in ACTIVE]
        if cohort=="primary":
            rows=self.conn.execute("SELECT symbol,side,journal_json,status,last_checked_ms,sent_at_ms FROM scalp_signal_outcomes WHERE status IN (%s,%s,%s)",ACTIVE).fetchall()
            self.conn.commit()
            return [dict(symbol=s,side=d,journal_json=p,status=status,last_checked_ms=cursor,sent_at_ms=stamp)
                    for s,d,p,status,cursor,stamp in rows]
        rows=self.conn.execute("SELECT trade FROM scalp_shadow_outcomes WHERE cohort=%s AND status IN (%s,%s,%s)",(cohort,*ACTIVE)).fetchall()
        self.conn.commit()
        return [r[0] for r in rows]

    def risk_inputs(self,limit=1000):
        """Bounded diagnostic snapshot, including independent experiment arms."""
        from collections import defaultdict
        grouped=defaultdict(list)
        if self.conn is None:
            rows=[(t.get("cohort","primary"),t) for t in self.memory_trades if t["status"] in ACTIVE]
        else:
            primary=self.conn.execute("SELECT symbol,side,journal_json,status,last_checked_ms,sent_at_ms FROM scalp_signal_outcomes WHERE status IN (%s,%s,%s) ORDER BY id LIMIT %s",(*ACTIVE,limit+1)).fetchall()
            rows=[("primary",dict(symbol=s,side=d,journal_json=p,status=status,last_checked_ms=cursor,sent_at_ms=stamp))
                  for s,d,p,status,cursor,stamp in primary]
            rows+=self.conn.execute("""SELECT cohort,trade FROM scalp_shadow_outcomes
                WHERE status IN (%s,%s,%s) ORDER BY cohort,sent_at_ms,setup_id LIMIT %s""",(*ACTIVE,limit+1)).fetchall()
            self.conn.commit()
        truncated=len(rows)>limit
        for cohort,trade in rows[:limit]:
            grouped[cohort].append(trade)
        return grouped,truncated

    def cooldown(self, cohort, signal, minutes, now_ms):
        if self.conn is None:
            times=[t["sent_at_ms"] for t in self.memory_trades if t.get("cohort")==cohort
                   and t["symbol"]==signal.symbol and t["side"]==signal.side]
        else:
            rows=self.conn.execute("""SELECT max(sent_at_ms) FROM scalp_shadow_outcomes
                WHERE cohort=%s AND trade->>'symbol'=%s AND trade->>'side'=%s""",
                (cohort,signal.symbol,signal.side)).fetchone()
            self.conn.commit()
            times=[rows[0]] if rows[0] is not None else []
        return not times or now_ms-max(times)>=minutes*MINUTE

    def stop_cooldown_ok(self, cohort, symbol, side, minutes, now_ms):
        """Block immediate re-entry after a STOPPED outcome on the same symbol and side."""
        if minutes <= 0:
            return True
        cutoff = now_ms - minutes * MINUTE
        if self.conn is None:
            return not any(
                t.get("cohort") == cohort and t["symbol"] == symbol and t["side"] == side
                and t["status"] == "STOPPED" and (t.get("finished_at_ms") or 0) > cutoff
                for t in self.memory_trades
            )
        row = self.conn.execute("""SELECT 1 FROM scalp_shadow_outcomes
            WHERE cohort=%s AND status='STOPPED'
              AND trade->>'symbol'=%s AND trade->>'side'=%s
              AND COALESCE((trade->>'finished_at_ms')::bigint, sent_at_ms) > %s
            LIMIT 1""", (cohort, symbol, side, cutoff)).fetchone()
        self.conn.commit()
        return row is None

    def recent_count(self, cohort, now_ms):
        if self.conn is None:
            return sum(t.get("cohort")==cohort and t["sent_at_ms"]>now_ms-15*MINUTE for t in self.memory_trades)
        if cohort=="primary":
            n=self.conn.execute("SELECT count(*) FROM scalp_signal_outcomes WHERE sent_at_ms>%s",(now_ms-15*MINUTE,)).fetchone()[0]
        else:
            n=self.conn.execute("SELECT count(*) FROM scalp_shadow_outcomes WHERE cohort=%s AND sent_at_ms>%s",(cohort,now_ms-15*MINUTE)).fetchone()[0]
        self.conn.commit()
        return n

    def add_shadow(self, cohort, signal, now_ms):
        t=paper_trade(signal,now_ms)
        t["strategy_version"]=cohort
        t["cohort"]=cohort
        if self.conn is None:
            self.memory_trades.append(t)
            return
        self.conn.execute("""INSERT INTO scalp_shadow_outcomes
            (cohort,setup_id,trade,status,sent_at_ms) VALUES (%s,%s,%s::jsonb,%s,%s)
            ON CONFLICT DO NOTHING""",(cohort,signal.setup_id,json.dumps(t),t["status"],now_ms))
        self.conn.commit()

    def opportunity(self, cohort, symbol, scan_ms, stage, reason, signal=None,
                    observed_ms=None, details=None, commit=True):
        """Append one immutable stage event per setup and scan.

        Symbol-level prefilters have their own identity, never a fabricated
        directional setup. Do not equate rejected or missing data with fills.
        """
        identity=signal.setup_id if signal is not None else "symbol:"+symbol
        side=signal.side if signal is not None else None
        strategy=signal.strategy_version if signal is not None else None
        payload=dict(details or {})
        if signal is not None:
            policy=getattr(signal,"journal",{}) or {}
            payload.update(checks=dict(getattr(signal,"checks",{})),
                           eligible=bool(getattr(signal,"eligible",False)),
                           paired_opportunity_id=policy.get("paired_opportunity_id") or policy.get("parent_setup") or signal.setup_id,
                           execution_version=policy.get("execution_version","legacy"),
                           selector_context_version=policy.get("selector_context_version",getattr(signal,"research",{}).get("selector_context_version","legacy")),
                           decision_policy_version=policy.get("decision_policy_version","legacy"))
        stamp=scan_ms if observed_ms is None else observed_ms
        key=(cohort,identity,scan_ms,stage)
        if self.conn is None:
            self.memory_opportunities.setdefault(key,dict(cohort=cohort,opportunity_id=identity,
                scan_ms=scan_ms,stage=stage,symbol=symbol,side=side,strategy=strategy,
                observed_ms=stamp,reason=reason,details=deepcopy(payload)))
            return
        self.conn.execute("""INSERT INTO scalp_opportunity_events
            (cohort,opportunity_id,scan_ms,stage,symbol,side,strategy,observed_ms,reason,details)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
            (*key,symbol,side,strategy,stamp,reason,json.dumps(payload)))
        if commit:
            self.conn.commit()

    def record_pro_idea(self, cohort, signal, now_ms, notify=False, scan_ms=None, execution_version=None):
        """One transaction for pro claim, paper outcome and notification intent."""
        status="queued" if notify else "silent"
        t=paper_trade(signal,now_ms)
        t.update(cohort=cohort,strategy_version=cohort)
        t["journal_json"].update(notification_delivery=status,
                                 setup_id=signal.setup_id,
                                 research_decision_ms=now_ms,
                                 paired_latency_origin="common_research_decision",
                                 paired_latency_origin_ms=now_ms)
        if execution_version:
            t["journal_json"]["execution_version"]=execution_version
            signal.journal["execution_version"]=execution_version
        key=(cohort,signal.setup_id)
        scan_ms=now_ms//300000*300000 if scan_ms is None else scan_ms
        if self.conn is None:
            if key in self.memory_setups:
                return False
            self.memory_setups.add(key)
            self.memory_trades.append(t)
            self.opportunity(cohort,signal.symbol,scan_ms,"recorded","paper_recorded",
                             signal,now_ms,{"notification_intent":status})
            return True
        try:
            row=self.conn.execute("""INSERT INTO scalp_setup_claims
                (cohort,setup_id,symbol,claimed_ms,delivery)
                VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING RETURNING setup_id""",
                (cohort,signal.setup_id,signal.symbol,now_ms,status)).fetchone()
            if row is not None:
                self.conn.execute("""INSERT INTO scalp_shadow_outcomes
                    (cohort,setup_id,trade,status,sent_at_ms)
                    VALUES (%s,%s,%s::jsonb,%s,%s)""",
                    (cohort,signal.setup_id,json.dumps(t),t["status"],now_ms))
                self.opportunity(cohort,signal.symbol,scan_ms,"recorded","paper_recorded",
                                 signal,now_ms,{"notification_intent":status},commit=False)
            self.conn.commit()
            return row is not None
        except Exception:
            self.conn.rollback()
            raise

    def pro_notification_transition(self, cohort, signal, status, now_ms):
        """Never infer delivery from an existing paper record.

        Only a queued intent can be attempted; an interrupted attempt is
        never automatically retried because Telegram is not idempotent.
        """
        transitions={"attempting":("queued",),
                     "sent":("attempting",),
                     "failed":("attempting",),
                     "uncertain":("attempting",)}
        prior=transitions[status]
        fields={"notification_delivery":status,"notification_updated_ms":now_ms}
        if status=="sent":
            fields.update(telegram_ack_ms=now_ms,
                          manual_latency_origin="telegram_api_ack",
                          manual_latency_origin_ms=now_ms)
        if self.conn is None:
            for t in self.memory_trades:
                p=t.get("journal_json",{})
                if (t.get("cohort")==cohort and p.get("setup_id")==signal.setup_id
                        and p.get("notification_delivery") in prior):
                    p.update(fields)
                    return True
            return False
        try:
            row=self.conn.execute("""UPDATE scalp_setup_claims SET delivery=%s
                WHERE cohort=%s AND setup_id=%s AND delivery=%s RETURNING setup_id""",
                (status,cohort,signal.setup_id,prior[0])).fetchone()
            if row is not None:
                updated=self.conn.execute("""UPDATE scalp_shadow_outcomes
                    SET trade=jsonb_set(trade,'{journal_json}',
                        COALESCE(trade->'journal_json','{}'::jsonb) || %s::jsonb)
                    WHERE cohort=%s AND setup_id=%s RETURNING setup_id""",
                    (json.dumps(fields),cohort,signal.setup_id)).fetchone()
                if updated is None:
                    raise RuntimeError("missing pro paper record")
            self.conn.commit()
            return row is not None
        except Exception:
            self.conn.rollback()
            raise

    def recover_pro_notification_intents(self, now_ms):
        """Call only after obtaining the exclusive worker lock on startup.

        No queued or interrupted notification is resent automatically.
        Preserve the paper outcome and distinguish never attempted from
        a possibly delivered request.
        """
        if self.conn is None:
            return 0
        try:
            rows=self.conn.execute("""UPDATE scalp_setup_claims
                SET delivery=CASE delivery WHEN 'attempting' THEN 'uncertain'
                    ELSE 'failed' END
                WHERE cohort IN ('standard-pro-v1','standard-pro-v2')
                    AND delivery IN ('queued','attempting')
                RETURNING cohort,setup_id,delivery""").fetchall()
            for cohort,setup_id,status in rows:
                fields={"notification_delivery":status,
                        "notification_updated_ms":now_ms,
                        "notification_recovery_reason":(
                            "interrupted_during_attempt" if status=="uncertain"
                            else "interrupted_before_attempt")}
                updated=self.conn.execute("""UPDATE scalp_shadow_outcomes
                    SET trade=jsonb_set(trade,'{journal_json}',
                        COALESCE(trade->'journal_json','{}'::jsonb) || %s::jsonb)
                    WHERE cohort=%s AND setup_id=%s RETURNING setup_id""",
                    (json.dumps(fields),cohort,setup_id)).fetchone()
                if updated is None:
                    raise RuntimeError("missing pro paper record during recovery")
            self.conn.commit()
            return len(rows)
        except Exception:
            self.conn.rollback()
            raise

    def record_experiment_arms(self, arms, now_ms, scan_ms):
        """Atomically register all matched arms or none; never notify."""
        pending=[]
        for cohort,sig in arms:
            t=paper_trade(sig,now_ms)
            t.update(cohort=cohort,strategy_version=cohort)
            if sig.journal.get("policy_no_entry"):
                t.update(status="INVALIDATED",finished_at_ms=now_ms)
                t["journal_json"].update(costs_complete=True,net_r_low=0.0,net_r_high=0.0,
                    execution_cost_r=0.0,markout_state="unavailable",markout_reason="direction_policy_veto",
                    invalidation_reason="direction_policy_veto")
            pending.append((cohort,sig,t))
        if not pending:
            return 0
        keys={(cohort,sig.setup_id) for cohort,sig,_ in pending}
        if len(keys)!=len(pending):
            raise ValueError("duplicate experiment arm identity")
        if self.conn is None:
            existing=len(keys & self.memory_setups)
            if existing==len(keys):
                return 0
            if existing:
                raise RuntimeError("partial experiment arm set already exists")
            count=0
            for cohort,sig,t in pending:
                key=(cohort,sig.setup_id)
                if key in self.memory_setups:
                    continue
                self.memory_setups.add(key)
                self.memory_trades.append(t)
                self.opportunity(cohort,sig.symbol,scan_ms,"recorded","paper_recorded",sig,now_ms,
                                 {"notification_intent":"silent"})
                count+=1
            return count
        count=0
        try:
            for cohort,sig,t in pending:
                row=self.conn.execute("""INSERT INTO scalp_shadow_outcomes
                    (cohort,setup_id,trade,status,sent_at_ms)
                    VALUES (%s,%s,%s::jsonb,%s,%s)
                    ON CONFLICT DO NOTHING RETURNING setup_id""",
                    (cohort,sig.setup_id,json.dumps(t),t["status"],now_ms)).fetchone()
                if row is not None:
                    self.opportunity(cohort,sig.symbol,scan_ms,"recorded","paper_recorded",sig,now_ms,
                                     {"notification_intent":"silent"},commit=False)
                    count+=1
            if count not in (0,len(pending)):
                raise RuntimeError("partial experiment arm set already exists")
            self.conn.commit()
            return count
        except Exception:
            self.conn.rollback()
            raise

    def add_path_shadow(self, parent_cohort, signal, now_ms):
        """Independent silent paired execution arm; no parent claim or budget."""
        from .execution_paths import VERSION
        if signal.journal.get("entry_mode")!="passive_limit":
            return False
        cohort=parent_cohort+"-path-v3"
        paired=deepcopy(signal)
        paired.journal.update(execution_version=VERSION,
                              parent_cohort=parent_cohort,
                              parent_setup=signal.setup_id,
                              experiment_version="paired-path-v3",
                              paired_comparison=True, shadow_only=True,
                              notification_policy="silent-path-v3",
                              paired_latency_origin="common_research_decision",
                              paired_latency_origin_ms=now_ms)
        trade=paper_trade(paired,now_ms)
        trade.update(cohort=cohort,strategy_version=cohort)
        key=(cohort,signal.setup_id)
        scan_ms=now_ms//300000*300000
        if self.conn is None:
            if key in self.memory_setups:
                return False
            self.memory_setups.add(key)
            self.memory_trades.append(trade)
            self.opportunity(cohort,paired.symbol,scan_ms,"recorded","paper_recorded",paired,now_ms,{"notification_intent":"silent"})
            return True
        try:
            row=self.conn.execute("""INSERT INTO scalp_shadow_outcomes
                (cohort,setup_id,trade,status,sent_at_ms)
                VALUES (%s,%s,%s::jsonb,%s,%s)
                ON CONFLICT DO NOTHING RETURNING setup_id""",
                (cohort,signal.setup_id,json.dumps(trade),trade["status"],now_ms)).fetchone()
            if row is not None:
                self.opportunity(cohort,paired.symbol,scan_ms,"recorded","paper_recorded",paired,now_ms,
                                 {"notification_intent":"silent"},commit=False)
            self.conn.commit()
            return row is not None
        except Exception:
            self.conn.rollback()
            raise

    def add_swing_shadow(self, signal, now_ms):
        """Atomically deduplicate and persist a paper swing; never sends alerts."""
        cohort="swing-shadow"
        key=(cohort,signal.setup_id)
        if self.conn is None:
            if key in self.memory_setups:
                return False
            self.memory_setups.add(key)
            trade=paper_trade(signal,now_ms)
            trade.update(cohort=cohort,strategy_version=signal.strategy_version)
            self.memory_trades.append(trade)
            return True
        trade=paper_trade(signal,now_ms)
        trade.update(cohort=cohort,strategy_version=signal.strategy_version)
        row=self.conn.execute("""INSERT INTO scalp_shadow_outcomes
            (cohort,setup_id,trade,status,sent_at_ms) VALUES (%s,%s,%s::jsonb,%s,%s)
            ON CONFLICT DO NOTHING RETURNING setup_id""",
            (cohort,signal.setup_id,json.dumps(trade),trade["status"],now_ms)).fetchone()
        self.conn.commit()
        return row is not None

    def add_swing_counterfactual(self, signal, now_ms, selection_reason):
        """Track an unselected executable setup without consuming swing limits."""
        cohort="swing-candidate-shadow"
        key=(cohort,signal.setup_id)
        trade=paper_trade(signal,now_ms)
        trade.update(cohort=cohort,strategy_version=signal.strategy_version)
        trade["journal_json"]["selection_reason"]=selection_reason
        if self.conn is None:
            if key in self.memory_setups or ("swing-shadow",signal.setup_id) in self.memory_setups:
                return False
            self.memory_setups.add(key)
            self.memory_trades.append(trade)
            return True
        row=self.conn.execute("""INSERT INTO scalp_shadow_outcomes
            (cohort,setup_id,trade,status,sent_at_ms)
            SELECT %s,%s,%s::jsonb,%s,%s
            WHERE NOT EXISTS (SELECT 1 FROM scalp_shadow_outcomes
                              WHERE cohort='swing-shadow' AND setup_id=%s)
            ON CONFLICT DO NOTHING RETURNING setup_id""",
            (cohort,signal.setup_id,json.dumps(trade),trade["status"],now_ms,
             signal.setup_id)).fetchone()
        self.conn.commit()
        return row is not None

    def swing_recent_count(self, now_ms):
        """Rolling 24h paper swing count, across all symbols."""
        cutoff=now_ms-24*3600000
        if self.conn is None:
            return sum(t.get("cohort")=="swing-shadow" and t["sent_at_ms"]>cutoff
                       for t in self.memory_trades)
        count=self.conn.execute("""SELECT count(*) FROM scalp_shadow_outcomes
            WHERE cohort='swing-shadow' AND sent_at_ms>%s""",(cutoff,)).fetchone()[0]
        self.conn.commit()
        return int(count)

    def swing_assessment(self, signal, now_ms, decision):
        if self.conn is None:
            return
        details=dict(entry=signal.entry,stop=signal.stop,tp1=signal.tp1,
                     tp2=signal.tp2,atr4=signal.atr4,rvol4=signal.rvol4,
                     spread_bps=signal.spread_bps,quote_volume=signal.quote_volume)
        self.conn.execute("""INSERT INTO scalp_swing_assessments
            (symbol,bar_close_ms,side,evaluated_ms,setup_id,checks,decision,details)
            VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb)
            ON CONFLICT(symbol,bar_close_ms,side) DO UPDATE SET
                evaluated_ms=excluded.evaluated_ms,checks=excluded.checks,
                decision=excluded.decision,
                details=excluded.details""",
            (signal.symbol,signal.snapshot_ts+4*3600000,signal.side,now_ms,
             signal.setup_id,json.dumps(signal.checks),decision,json.dumps(details)))
        self.conn.commit()

    def archive(self,symbol,snapshot,now_ms,assessments):
        if self.conn is None:
            return
        replay_snapshot={k:v for k,v in snapshot.items() if k not in ("1d","1w","1M")}
        payload=gzip.compress(json.dumps(replay_snapshot,separators=(",",":")).encode(),compresslevel=6)
        self.conn.execute("INSERT INTO scalp_replay_frames VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                          (symbol,now_ms,payload))
        for s in assessments:
            self.conn.execute("""INSERT INTO scalp_assessments
                VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT DO NOTHING""",
                (symbol,now_ms,s.strategy_version,s.side,json.dumps(s.checks),s.eligible,None))
        self.conn.commit()

    def track_shadows(self,client,now_ms,budget_seconds=30):
        if self.conn is None:
            return
        rows=self.conn.execute("""SELECT cohort,setup_id,trade FROM scalp_shadow_outcomes
            WHERE status IN (%s,%s,%s) OR (trade->'journal_json'->>'costs_complete')='false'
            OR (trade->'journal_json'->>'markout_state')='pending'
            ORDER BY tracking_attempt_ms ASC,
                CASE WHEN status IN ('OPEN','TP1_HIT') THEN 0
                     WHEN status='AWAITING_ENTRY' THEN 1 ELSE 2 END,
                sent_at_ms,cohort,setup_id LIMIT 200""",ACTIVE).fetchall()
        self.conn.commit()
        reserve=min(10.0,max(0.0,budget_seconds*0.25))
        deadline=time.monotonic()+budget_seconds
        agg_loader=bounded_agg_loader(client,deadline,reserve_seconds=reserve)
        history=TrackingHistory(client)
        for cohort,setup,t in rows:
            if time.monotonic()+reserve>=deadline:
                break
            try:
                self.conn.execute("UPDATE scalp_shadow_outcomes SET tracking_attempt_ms=%s WHERE cohort=%s AND setup_id=%s",
                                  (now_ms,cohort,setup))
                self.conn.commit()
                t=catch_up(t,client,now_ms,agg_loader=agg_loader,deadline=deadline,history=history,reserve_seconds=reserve)
                # Price progress must survive a funding endpoint failure.
                self.conn.execute("UPDATE scalp_shadow_outcomes SET trade=%s::jsonb,status=%s WHERE cohort=%s AND setup_id=%s",
                                  (json.dumps(t),t["status"],cohort,setup))
                self.conn.commit()
                if time.monotonic()+reserve<deadline:
                    funding(t,client,now_ms)
                if time.monotonic()+reserve<deadline:
                    from .pro_experiments import update_markouts
                    update_markouts(t,client,now_ms)
                self.conn.execute("UPDATE scalp_shadow_outcomes SET trade=%s::jsonb,status=%s WHERE cohort=%s AND setup_id=%s",
                                  (json.dumps(t),t["status"],cohort,setup))
                self.conn.commit()
            except Exception as exc:
                self.conn.rollback()
                log.warning("shadow_track_failed cohort=%s kind=%s",cohort,type(exc).__name__)
        log.info("shadow_tracking_cycle selected=%d history_cache_hits=%d",len(rows),history.hits)

    def settle_primary(self,client,now_ms,budget_seconds=20):
        if self.conn is None:
            return
        rows=self.conn.execute("SELECT "+",".join(COLUMNS)+" FROM scalp_signal_outcomes "
            "WHERE status NOT IN (%s,%s,%s) AND journal_json->>'costs_complete'='false' "
            "ORDER BY tracking_attempt_ms ASC, sent_at_ms ASC LIMIT 50",ACTIVE).fetchall()
        self.conn.commit()
        deadline=time.monotonic()+budget_seconds
        for row in rows:
            if time.monotonic()>=deadline:
                break
            t=dict(zip(COLUMNS,row))
            try:
                self.conn.execute("UPDATE scalp_signal_outcomes SET tracking_attempt_ms=%s WHERE id=%s",
                                  (now_ms,t["id"]))
                self.conn.commit()
                funding(t,client,now_ms)
                _persist(self.conn,t)
            except Exception as exc:
                self.conn.rollback()
                log.warning("funding_pending symbol=%s kind=%s",t["symbol"],type(exc).__name__)

    def prune(self,now_ms,days):
        if self.conn is None:
            return
        cutoff=now_ms-days*86400000
        # Bounded deletions avoid long transactions after downtime.
        for table in ("scalp_replay_frames","scalp_assessments","scalp_decisions","scalp_candidate_arrivals","scalp_standard_scans"):
            self.conn.execute(f"DELETE FROM {table} WHERE ctid IN (SELECT ctid FROM {table} WHERE observed_ms<%s LIMIT 10000)",(cutoff,))
        self.conn.execute("""DELETE FROM scalp_setup_claims WHERE ctid IN (
            SELECT ctid FROM scalp_setup_claims
            WHERE claimed_ms<%s AND delivery IN ('sent','silent','failed','filtered') LIMIT 10000)""",(cutoff,))
        self.conn.execute("""DELETE FROM scalp_opportunity_events WHERE ctid IN (
            SELECT ctid FROM scalp_opportunity_events
            WHERE stage<>'recorded' AND scan_ms<%s LIMIT 10000)""",(cutoff,))
        self.conn.execute("DELETE FROM scalp_confluence_alerts WHERE ctid IN (SELECT ctid FROM scalp_confluence_alerts WHERE detected_ms<%s LIMIT 10000)",(cutoff,))
        self.conn.execute("DELETE FROM scalp_price_zone_alerts WHERE ctid IN (SELECT ctid FROM scalp_price_zone_alerts WHERE detected_ms<%s LIMIT 10000)",(cutoff,))
        # Compact paired exit experiments; primary, score-study and pro-shadow histories stay.
        self.conn.execute("""DELETE FROM scalp_shadow_outcomes WHERE ctid IN (
            SELECT ctid FROM scalp_shadow_outcomes WHERE cohort LIKE 'standard-%%'
            AND cohort<>'standard-score-v1-low'
            AND cohort NOT LIKE 'standard-pro-%%'
            AND sent_at_ms<%s AND status NOT IN (%s,%s,%s)
            AND trade->'journal_json'->>'costs_complete'='true' LIMIT 10000)""",(cutoff,*ACTIVE))
        self.conn.commit()
