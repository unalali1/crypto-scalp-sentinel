"""Record and resolve hypothetical signals using post-notification 1m futures candles.

A fill is only presumed when a later complete 1m candle trades through the
referenced entry. Intrabar ordering ambiguity is recorded, never called a win.
No orders or private exchange endpoints are used.
"""
import json
import logging
import time
from math import isfinite
from decimal import Decimal

log = logging.getLogger("sentinel.tracker")
MINUTE = 60_000
ENTRY_WINDOW_MS = 60 * MINUTE
MAX_HOLD_MS = 24 * 60 * MINUTE
ACTIVE = ("AWAITING_ENTRY", "OPEN", "TP1_HIT")

DDL = """CREATE TABLE IF NOT EXISTS scalp_signal_outcomes (
    id BIGSERIAL PRIMARY KEY,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    signal_ts BIGINT NOT NULL,
    sent_at_ms BIGINT NOT NULL,
    entry_price DOUBLE PRECISION NOT NULL,
    stop_price DOUBLE PRECISION NOT NULL,
    tp1_price DOUBLE PRECISION NOT NULL,
    tp2_price DOUBLE PRECISION NOT NULL,
    score INTEGER NOT NULL,
    checks_json JSONB NOT NULL,
    rvol DOUBLE PRECISION NOT NULL,
    cvd DOUBLE PRECISION NOT NULL,
    oi_change_pct DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL DEFAULT 'AWAITING_ENTRY',
    filled_at_ms BIGINT,
    tp1_at_ms BIGINT,
    tp2_at_ms BIGINT,
    stop_at_ms BIGINT,
    last_checked_ms BIGINT NOT NULL,
    finished_at_ms BIGINT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    strategy_version TEXT NOT NULL DEFAULT 'v1',
    journal_json JSONB NOT NULL DEFAULT '{}',
    CONSTRAINT scalp_outcomes_setup_key UNIQUE(symbol, side, signal_ts, strategy_version)
)"""


def table_exists(conn, table):
    return conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table,),
    ).fetchone() is not None


def column_exists(conn, table, column):
    return conn.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s AND column_name = %s",
        (table, column),
    ).fetchone() is not None


def constraint_exists(conn, table, constraint):
    return conn.execute(
        "SELECT 1 FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid "
        "JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = current_schema() AND t.relname = %s AND c.conname = %s",
        (table, constraint),
    ).fetchone() is not None


def index_exists(conn, table, index):
    return conn.execute(
        "SELECT 1 FROM pg_indexes "
        "WHERE schemaname = current_schema() AND tablename = %s AND indexname = %s",
        (table, index),
    ).fetchone() is not None


def view_ready(conn, view, required_columns=()):
    row = conn.execute(
        "SELECT 1 FROM pg_views WHERE schemaname = current_schema() AND viewname = %s",
        (view,),
    ).fetchone()
    if row is None:
        return False
    if not required_columns:
        return True
    cols = {
        r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s",
            (view,),
        ).fetchall()
    }
    return set(required_columns).issubset(cols)


def run_ddl_with_retry(conn, statements, max_attempts=3, lock_timeout_ms=3000, statement_timeout_ms=15000):
    """Execute additive DDL in a lock-bounded transaction with LockNotAvailable retries."""
    if not statements:
        conn.commit()
        return 0
    import random
    try:
        from psycopg.errors import LockNotAvailable
    except ImportError:
        LockNotAvailable = ()
    conn.commit()
    for attempt in range(1, max_attempts + 1):
        try:
            conn.execute(f"SET LOCAL lock_timeout = '{int(lock_timeout_ms)}ms'")
            conn.execute(f"SET LOCAL statement_timeout = '{int(statement_timeout_ms)}ms'")
            for stmt in statements:
                conn.execute(stmt)
            conn.commit()
            return len(statements)
        except LockNotAvailable:
            conn.rollback()
            if attempt >= max_attempts:
                raise
            time.sleep(random.uniform(0.5, 1.5))
        except Exception:
            conn.rollback()
            raise


PERF_VIEW_COLUMNS = (
    "id", "symbol", "side", "signal_ts", "sent_at_ms", "score",
    "entry_price", "stop_price", "tp1_price", "tp2_price",
    "status", "filled_at_ms", "tp1_at_ms", "tp2_at_ms", "stop_at_ms",
    "tp1_success", "tp2_success", "finished_at_ms", "updated_at", "strategy_version",
)


def init_db(conn):
    statements = []
    has_table = table_exists(conn, "scalp_signal_outcomes")
    if not has_table:
        statements.append(DDL)
    if not has_table or not column_exists(conn, "scalp_signal_outcomes", "strategy_version"):
        if has_table:
            statements.append("ALTER TABLE scalp_signal_outcomes ADD COLUMN IF NOT EXISTS strategy_version TEXT NOT NULL DEFAULT 'v1'")
    if not has_table or not column_exists(conn, "scalp_signal_outcomes", "journal_json"):
        if has_table:
            statements.append("ALTER TABLE scalp_signal_outcomes ADD COLUMN IF NOT EXISTS journal_json JSONB NOT NULL DEFAULT '{}'")
    if not column_exists(conn, "scalp_signal_outcomes", "tracking_attempt_ms"):
        statements.append("ALTER TABLE scalp_signal_outcomes ADD COLUMN IF NOT EXISTS tracking_attempt_ms BIGINT NOT NULL DEFAULT 0")
    # Independent standard strategies may recommend the same symbol/side/bar.
    # Install the wider key before removing the old restriction, in one
    # transaction; existing outcomes and their IDs are preserved.
    if has_table and not index_exists(conn, "scalp_signal_outcomes", "scalp_outcomes_setup_key"):
        statements.append("""CREATE UNIQUE INDEX IF NOT EXISTS scalp_outcomes_setup_key
            ON scalp_signal_outcomes(symbol,side,signal_ts,strategy_version)""")
    if has_table and constraint_exists(conn, "scalp_signal_outcomes", "scalp_signal_outcomes_symbol_side_signal_ts_key"):
        statements.append("""ALTER TABLE scalp_signal_outcomes DROP CONSTRAINT IF EXISTS
            scalp_signal_outcomes_symbol_side_signal_ts_key""")
    if not view_ready(conn, "scalp_signal_performance", PERF_VIEW_COLUMNS):
        statements.append("""CREATE OR REPLACE VIEW scalp_signal_performance AS
            SELECT id, symbol, side, signal_ts, sent_at_ms, score,
                   entry_price, stop_price, tp1_price, tp2_price,
                   status, filled_at_ms, tp1_at_ms, tp2_at_ms, stop_at_ms,
                   (tp1_at_ms IS NOT NULL) AS tp1_success,
                   (tp2_at_ms IS NOT NULL) AS tp2_success,
                   finished_at_ms, updated_at, strategy_version
            FROM scalp_signal_outcomes""")
    return run_ddl_with_retry(conn, statements)


def record_sent(conn, signal, sent_at_ms):
    """Called only after a successful Telegram send, in cooldown transaction."""
    first_full_minute = ((sent_at_ms + MINUTE - 1) // MINUTE) * MINUTE
    conn.execute(
        """INSERT INTO scalp_signal_outcomes
        (symbol, side, signal_ts, sent_at_ms, entry_price, stop_price,
         tp1_price, tp2_price, score, checks_json, rvol, cvd,
         oi_change_pct, last_checked_ms, strategy_version, journal_json)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s::jsonb)
        ON CONFLICT (symbol, side, signal_ts, strategy_version) DO NOTHING""",
        (signal.symbol, signal.side, signal.snapshot_ts, sent_at_ms,
         signal.entry, signal.stop, signal.tp1, signal.tp2, signal.score,
         json.dumps(signal.checks), signal.rvol, signal.cvd3,
         signal.oi_change_pct, first_full_minute - MINUTE,
         getattr(signal, "strategy_version", "v1"),
         json.dumps(getattr(signal, "journal", {}))),
    )


COLUMNS = ("id", "symbol", "side", "sent_at_ms", "entry_price", "stop_price",
           "tp1_price", "tp2_price", "status", "filled_at_ms", "tp1_at_ms",
           "tp2_at_ms", "stop_at_ms", "last_checked_ms", "finished_at_ms",
           "strategy_version", "journal_json")


def touched(low, high, level):
    return low <= level <= high


def limit_fillable(low, high, entry, short, policy):
    """Use one eligibility predicate for both invalidation and simulated fill."""
    penetration = policy.get('fill_penetration', 0)
    if penetration:
        edge = Decimal(str(high if short else low))
        level = Decimal(str(entry))
        step = Decimal(str(penetration))
        return edge >= level + step if short else edge <= level - step
    return touched(low, high, entry) or (
        policy.get('entry_mode') == 'passive_limit' and
        (low > entry if short else high < entry))


def advance_trade(trade, candles, agg_loader=None):
    """Pure, deterministic state transition for ordered, closed 1m candles.

    Returns an updated copy. Candle data is the Binance kline array format.
    The entry candle must not contain any stop/target touch: such a candle
    cannot establish the correct sequence from OHLC data alone.
    """
    from .execution_paths import VERSION, advance_paths
    if (trade.get("journal_json") or {}).get("execution_version") == VERSION:
        return advance_paths(trade, candles, agg_loader=agg_loader)
    trade = dict(trade)
    trade["journal_json"] = dict(trade.get("journal_json") or {})
    policy = trade["journal_json"]
    modern = trade.get("strategy_version", "v1") != "v1"
    entry_window = policy.get("entry_window_ms", ENTRY_WINDOW_MS)
    entry_deadline = min(trade["sent_at_ms"]+entry_window,
                         policy.get("expires_at_ms",trade["sent_at_ms"]+entry_window))
    max_hold = policy.get("max_hold_ms", MAX_HOLD_MS)
    short = trade["side"] == "SHORT"
    entry, stop = trade["entry_price"], trade["stop_price"]
    tp1, tp2 = trade["tp1_price"], trade["tp2_price"]
    expected = trade["last_checked_ms"] + MINUTE
    for idx, candle in enumerate(candles):
        opened = int(candle[0])
        if opened != expected:
            raise ValueError(f"noncontiguous 1m candles, expected {expected}, got {opened}")
        expected += MINUTE
        high, low = float(candle[2]), float(candle[3])
        if not all(isfinite(x) for x in (low,high)) or low > high or low <= 0:
            raise ValueError("invalid 1m candle")
        state = trade["status"]
        if policy.get('cost_model')=='paper-v2':
            opening, closing = float(candle[1]), float(candle[4])
            if not all(isfinite(x) for x in (opening,closing)) or not low<=min(opening,closing)<=max(opening,closing)<=high:
                raise ValueError('invalid 1m OHLC')
            if state=='AWAITING_ENTRY' and opened < trade['sent_at_ms']+policy.get('fill_delay_ms',0):
                trade['last_checked_ms']=opened
                continue
            if state=='AWAITING_ENTRY' and policy.get('entry_mode')=='market_delayed' and opened+MINUTE <= entry_deadline:
                sign=-1 if short else 1
                # A full future minute open is the reproducible latency proxy.
                # Entry spread + slip are embedded here, never debited again.
                from .engine import price_round
                fill=price_round(opening*(1+sign*(policy['spread_bps']/2+policy['slippage_bps'])/10000),
                                 policy['tick_size'],up=sign==1)
                if (sign*(opening-stop)<=0 or not policy['price_min'] <= fill <= policy['price_max']
                        or sign*(fill-stop)<=0 or sign*(tp1-fill)<=0):
                    trade.update(status='NO_ENTRY',finished_at_ms=opened,last_checked_ms=opened)
                    policy.update(net_r_low=None,net_r_high=None,costs_complete=True)
                    break
                policy['actual_entry_drift_bps']=sign*(fill-policy['reference_entry'])/policy['reference_entry']*10000
                policy['entry_friction_embedded']=True
                trade.update(entry_price=fill,filled_at_ms=opened,status='OPEN')
                entry=fill
                state='OPEN'
        limit_reached=limit_fillable(low, high, entry, short, policy)
        if state == "AWAITING_ENTRY":
            if opened >= entry_deadline or (policy.get("cost_model") and opened+MINUTE>entry_deadline):
                trade["status"] = "NO_ENTRY"
                trade["finished_at_ms"] = opened
            elif modern and ((high >= stop if short else low <= stop) or
                             (policy.get("invalidate_target_before_entry", False)
                              and (low <= tp1 if short else high >= tp1))) and not limit_reached:
                trade["status"] = "INVALIDATED"
                trade["finished_at_ms"] = opened
            elif limit_reached:
                # Entry was reached; only subsequent candles can establish a
                # defensible stop or target when the entry is intrabar.
                stop_hit_entry = high >= stop if short else low <= stop
                tp1_hit_entry = low <= tp1 if short else high >= tp1
                if stop_hit_entry or tp1_hit_entry:
                    if (policy.get('cost_model') == 'paper-v2'
                            and policy.get('entry_mode') == 'passive_limit'
                            and tp1_hit_entry and not stop_hit_entry):
                        policy["execution_version"] = VERSION
                        return advance_paths(trade, candles[idx:], agg_loader=agg_loader)
                    trade["status"] = "AMBIGUOUS_ENTRY"
                    trade["finished_at_ms"] = opened
                    if policy.get('cost_model')=='paper-v2':
                        policy['ambiguous_gap_exit']=max(float(candle[1]),stop) if short else min(float(candle[1]),stop)
                else:
                    trade["status"] = "OPEN"
                    trade["filled_at_ms"] = opened
                    if policy.get('cost_model')=='paper-v2':
                        policy['actual_entry_drift_bps']=(entry-policy['reference_entry'])/policy['reference_entry']*10000*(-1 if short else 1)
        elif state in ("OPEN", "TP1_HIT"):
            if opened >= trade["filled_at_ms"] + max_hold:
                trade["status"] = "TP1_TIMEOUT" if state == "TP1_HIT" else "TIMEOUT"
                trade["finished_at_ms"] = opened
            else:
                be_level = policy.get("be_stop_price", entry)
                effective_stop = (be_level if state == "TP1_HIT" and
                                  modern else stop)
                stop_hit = high >= effective_stop if short else low <= effective_stop
                tp1_hit = low <= tp1 if short else high >= tp1
                tp2_hit = low <= tp2 if short else high >= tp2
                if state == "OPEN":
                    opening=float(candle[1])
                    if stop_hit and tp1_hit and policy.get('cost_model')=='paper-v2' and (opening>=stop if short else opening<=stop):
                        trade.update(status='STOPPED',finished_at_ms=opened,stop_at_ms=opened)
                        policy['exit_price']=opening
                    elif stop_hit and tp1_hit:
                        trade["status"] = "AMBIGUOUS_EXIT"
                        trade["finished_at_ms"] = opened
                    elif stop_hit:
                        trade["status"] = "STOPPED"
                        opening=float(candle[1])
                        if policy.get("cost_model") and opening>0:
                            policy["exit_price"] = max(opening,stop) if short else min(opening,stop)
                        trade["stop_at_ms"] = opened
                        trade["finished_at_ms"] = opened
                    elif tp1_hit:
                        trade["tp1_at_ms"] = opened
                        # TP1 activates break-even immediately. OHLC cannot
                        # order TP1 -> entry/BE -> TP2 within this same candle.
                        be_touched = high >= be_level if short else low <= be_level
                        if modern and be_touched and policy.get('cost_model') == 'paper-v2':
                            # TP1 occurred, but the BE touch may have been before
                            # TP1. Persist the feasible completed paths and keep
                            # tracking the surviving remainder, if any.
                            sign = -1 if short else 1
                            exits = []
                            if sign*(opening-tp2) >= 0:
                                trade.update(status='TP2_HIT', tp2_at_ms=opened, finished_at_ms=opened)
                            else:
                                exits.append(dict(price=be_level, time=opened, kind='BE'))
                                if tp2_hit:
                                    exits.append(dict(price=tp2, time=opened, kind='TP2'))
                                policy['partial_exit_paths'] = exits
                                if (not tp2_hit and sign*(opening-tp1) < 0
                                        and sign*(closing-be_level) > 0):
                                    trade['status'] = 'TP1_HIT'
                                    policy['partial_path_pending'] = True
                                else:
                                    trade['status'] = ('TP1_AMBIGUOUS_EXIT' if tp2_hit
                                                       else 'TP1_THEN_BREAKEVEN')
                                    trade['finished_at_ms'] = opened
                                    if not tp2_hit:
                                        trade['stop_at_ms'] = opened
                                        policy['exit_price'] = be_level
                        elif modern and be_touched:
                            trade["status"] = "TP1_AMBIGUOUS_EXIT"
                            trade["finished_at_ms"] = opened
                        elif tp2_hit:
                            trade["tp2_at_ms"] = opened
                            trade["status"] = "TP2_HIT"
                            trade["finished_at_ms"] = opened
                        else:
                            trade["status"] = "TP1_HIT"
                else:
                    opening=float(candle[1])
                    if stop_hit and tp2_hit and policy.get('cost_model')=='paper-v2' and (opening>=effective_stop if short else opening<=effective_stop):
                        trade.update(status='TP1_THEN_BREAKEVEN',finished_at_ms=opened,stop_at_ms=opened)
                        policy['exit_price']=opening
                    elif stop_hit and tp2_hit:
                        trade["status"] = "TP1_AMBIGUOUS_EXIT"
                        trade["finished_at_ms"] = opened
                    elif tp2_hit:
                        trade["tp2_at_ms"] = opened
                        trade["status"] = "TP2_HIT"
                        trade["finished_at_ms"] = opened
                    elif stop_hit:
                        trade["stop_at_ms"] = opened
                        trade["status"] = ("TP1_THEN_BREAKEVEN" if
                                           modern
                                           else "TP1_THEN_STOP")
                        trade["finished_at_ms"] = opened
                        opening=float(candle[1])
                        if policy.get("cost_model") and opening>0:
                            policy["exit_price"] = max(opening,effective_stop) if short else min(opening,effective_stop)
        if policy.get('partial_path_pending') and trade['status'] not in ACTIVE:
            # Merge the surviving path's actual final exit with the closed
            # alternatives saved in earlier bars. Never assume an untouched TP2.
            exits = list(policy['partial_exit_paths'])
            terminal = trade['status']
            if terminal == 'TP2_HIT':
                exits.append(dict(price=tp2,time=opened,kind='TP2'))
            elif terminal == 'TP1_AMBIGUOUS_EXIT':
                exits.extend([dict(price=be_level,time=opened,kind='BE'),
                              dict(price=tp2,time=opened,kind='TP2')])
            elif terminal == 'TP1_TIMEOUT':
                exits.append(dict(price=float(candle[1]),time=opened,kind='TIMEOUT'))
            elif terminal in ('TP1_THEN_BREAKEVEN','TP1_THEN_STOP'):
                exits.append(dict(price=policy.get('exit_price',policy.get('be_stop_price',entry)),
                                  time=opened,kind='BE'))
            else:
                raise ValueError('unexpected partial path terminal state')
            policy['partial_exit_paths'] = list({(x['price'],x['time'],x['kind']):x for x in exits}.values())
            policy['partial_path_pending'] = False
            trade.update(status='TP1_AMBIGUOUS_EXIT',tp2_at_ms=None,stop_at_ms=None)
        trade["last_checked_ms"] = opened
        if trade.get("filled_at_ms") is not None:
            sign = -1 if short else 1
            risk = abs(entry - stop)
            if risk:
                # Scheduled timeout happens at the open, before later extremes.
                excursion_low, excursion_high = low, high
                if "TIMEOUT" in trade["status"] and policy.get("cost_model"):
                    excursion_low = excursion_high = float(candle[1])
                policy["mfe_r"] = max(policy.get("mfe_r", 0), sign * ((excursion_low if short else excursion_high) - entry) / risk)
                policy["mae_r"] = max(policy.get("mae_r", 0), -sign * ((excursion_high if short else excursion_low) - entry) / risk)
        if trade["status"] not in ACTIVE:
            if policy.get("cost_model"):
                from .performance import outcome_bounds
                # A scheduled time exit executes at the first observed open
                # at/after the deadline, not a later close chosen with hindsight.
                close = float(candle[1]) if "TIMEOUT" in trade["status"] else float(candle[4])
                policy.update(outcome_bounds(trade, close))
            break
    return trade


def bounded_agg_loader(client, deadline=None, max_requests=2, reserve_seconds=10.0):
    """Bound costly aggregate requests per tracking cycle; fall back to OHLC."""
    remaining=max_requests
    def load(symbol, ts):
        nonlocal remaining
        if remaining<=0 or (deadline is not None and time.monotonic()+reserve_seconds>=deadline):
            return None
        remaining-=1
        return client.get("/fapi/v1/aggTrades",symbol=symbol,startTime=ts,
                          endTime=ts+MINUTE-1,limit=1000)
    return load


def _persist(conn, trade):
    conn.execute(
        """UPDATE scalp_signal_outcomes SET
        entry_price=%s, status=%s, filled_at_ms=%s, tp1_at_ms=%s, tp2_at_ms=%s,
        stop_at_ms=%s, last_checked_ms=%s, finished_at_ms=%s,
        journal_json=%s::jsonb, updated_at=NOW() WHERE id=%s""",
        (trade["entry_price"], trade["status"], trade["filled_at_ms"], trade["tp1_at_ms"],
         trade["tp2_at_ms"], trade["stop_at_ms"], trade["last_checked_ms"],
         trade["finished_at_ms"], json.dumps(trade.get("journal_json", {})), trade["id"]),
    )
    conn.commit()


class TrackingHistory:
    """Cycle-local cache of complete, immutable closed minute pages.

    Multiple paper arms frequently share symbol and cursor. Do not retain
    gaps or failed requests. Cap entries and use exact range identities.
    """
    def __init__(self,client,max_pages=64):
        self.client=client
        self.max_pages=max_pages
        self.pages={}
        self.hits=0

    def get(self,symbol,start,end):
        key=(symbol,start,end)
        if key in self.pages:
            self.hits+=1
            return self.pages[key],None
        bars=self.client.get("/fapi/v1/klines",symbol=symbol,interval="1m",
                             startTime=start,endTime=end+MINUTE-1,
                             limit=(end-start)//MINUTE+1)
        prefix,gap=closed_tracking_prefix(bars,start,end)
        if gap is None and len(self.pages)<self.max_pages:
            self.pages[key]=prefix
        return prefix,gap


def closed_tracking_prefix(bars,start,end):
    """Advance only contiguous, validated closed minute evidence."""
    cursor=start
    out=[]
    for b in bars:
        try:
            if int(b[0])!=cursor or cursor>end:
                break
            if len(b)>6 and int(b[6])+1!=cursor+MINUTE:
                break
            o,h,l,c=map(float,b[1:5])
            if not all(isfinite(x) and x>0 for x in (o,h,l,c)) or not l<=min(o,c)<=max(o,c)<=h:
                break
        except (ValueError,TypeError,IndexError,OverflowError):
            break
        out.append(b)
        cursor+=MINUTE
    return out, cursor if cursor<=end else None


def track_signals(database_url, client, now_ms=None, initialize=True, budget_seconds=40):
    """Resume every outstanding signal from its saved 1m candle cursor.

    Binance allows up to 1000 candles per request; progress is committed
    after every page, and later cron runs continue any remaining backlog.
    """
    import psycopg
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    last_closed_open = ((now_ms - 2000) // MINUTE - 1) * MINUTE
    with psycopg.connect(database_url, connect_timeout=8) as conn:
        if initialize:
            init_db(conn)
        rows = conn.execute(
            "SELECT " + ",".join(COLUMNS) +
            " FROM scalp_signal_outcomes WHERE status IN (%s,%s,%s)"
            " ORDER BY tracking_attempt_ms ASC, CASE WHEN status='AWAITING_ENTRY' THEN 1 ELSE 0 END, last_checked_ms ASC, id ASC LIMIT 200", ACTIVE,
        ).fetchall()
        resolved = 0
        reserve = min(10.0, max(0.0, budget_seconds * 0.25))
        deadline=time.monotonic()+budget_seconds
        agg_loader=bounded_agg_loader(client,deadline,reserve_seconds=reserve)
        history=TrackingHistory(client)
        for row in rows:
            if time.monotonic()>=deadline:
                break
            trade = dict(zip(COLUMNS, row))
            try:
                conn.execute("UPDATE scalp_signal_outcomes SET tracking_attempt_ms=%s WHERE id=%s",(now_ms,trade["id"]))
                conn.commit()
                for _ in range(2):  # bounded work per signal; next cron resumes
                    if time.monotonic()+reserve>=deadline:
                        break
                    start = trade["last_checked_ms"] + MINUTE
                    if start > last_closed_open or trade["status"] not in ACTIVE:
                        break
                    end = min(last_closed_open, start + 999 * MINUTE)
                    bars,gap=history.get(trade["symbol"],start,end)
                    if bars:
                        trade = advance_trade(trade, bars, agg_loader=agg_loader)
                    p=trade.setdefault("journal_json",{})
                    if gap is not None and trade["status"] in ACTIVE:
                        p.update(tracking_gap_ms=gap,tracking_gap_reason="missing_or_invalid_closed_minute",
                                 tracking_gap_observed_ms=now_ms)
                    else:
                        p.pop("tracking_gap_ms",None)
                        p.pop("tracking_gap_reason",None)
                    _persist(conn, trade)
                    if not bars:
                        break
                    if trade["status"] not in ACTIVE:
                        resolved += 1
                        log.info("outcome id=%s symbol=%s side=%s result=%s tp1=%s tp2=%s",
                                 trade["id"], trade["symbol"], trade["side"],
                                 trade["status"], bool(trade["tp1_at_ms"]),
                                 bool(trade["tp2_at_ms"]))
                        break
                    if len(bars) < 1000:
                        break
            except Exception as exc:
                conn.rollback()
                log.warning("track_failed id=%s symbol=%s kind=%s",
                            trade["id"], trade["symbol"], type(exc).__name__)
        log.info("tracking_finished active_selected=%d resolved=%d history_cache_hits=%d",len(rows),resolved,history.hits)

