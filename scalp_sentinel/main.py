"""Read-only worker: discover every 5m, monitor candidates on closed 1m bars."""
import copy
from contextlib import nullcontext
import json
import logging
import signal as system_signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
from .binance_client import BinanceClient, BinanceError, DataPending, RateLimited
from .config import Config
from .engine import evaluate, prefilter_rejections
from .execution import prepare, final_pro_checks
from .exchange_clock import ExchangeClock
from .pro_experiments import sfp_direction_candidate, sfp_arms, vcp_arms
from .journal import Journal, SCORE_LOW_COHORT
from .notifier import TelegramRejected, format_pro_signal, format_signal, send_telegram
from .research import candidate_v3, correlated, regime, v2_shadow_variants
from .confluence import (detect_confluences, format_confluence_digest,
                         format_confluence_proximity_digest, nearby_confluence_alerts,
                         fresh_context_price, observable_zones, closed_context_rows)
from .price_zones import (detect_price_zones, nearby_zone_alert,
                           format_price_zone_digest, current_price)
from .storage import Cooldowns
from .tracker import track_signals
from .standard import assess as assess_standard
from .standard_quality import enhanced, rank
from .standard_shadow_pro import PRO_COHORT, assess_pro, select_pro_candidates
from .standard_shadow_pro_v2 import PRO_V2_COHORT, assess_pro_v2, rank_pro_v2

log=logging.getLogger('sentinel')


class Runner:
    def __init__(self,cfg,client=None):
        self.cfg=cfg
        self.client=client or BinanceClient(cfg.base_url)
        # Dry run is strictly read-only, even when DATABASE_URL is present.
        self.storage=Cooldowns('' if cfg.dry_run else cfg.database_url,cfg.dry_run)
        self.journal=Journal(self.storage.conn if self.storage.is_pg else None)
        self.snapshots={}
        self.watch=set()
        self.pending=set()
        self.level_zones={}
        self.last_context_bucket=None
        self.last_long_context_buckets={}
        self.fib_digest_queue={}
        self.last_fib_digest_bucket=int(time.time()*1000)//900000
        self.full_bucket=None
        self.exchange={}
        self.clock_offset=0
        self.exchange_clock=None
        self.last_prune=None
        self.last_report=None

    def close(self):
        self.storage.close()

    def tick(self, now_ms=None):
        cfg=self.cfg
        tick_started=time.monotonic()
        self.journal.alive()  # lost database session also loses the worker lock
        if now_ms is None:
            now_ms=int(time.time()*1000)
        if cfg.primary_strategy=='standard':
            tick_deadline=tick_started+max(cfg.scan_budget_seconds+55,100)
            sent = self.standard_tick(now_ms, tick_deadline=tick_deadline)
            self.standard_maintenance(self.decision_now(), tick_deadline=tick_deadline)
            log.info('standard_cycle_duration_ms=%d',int((time.monotonic()-tick_started)*1000))
            return sent
        full=now_ms//300000 != self.full_bucket
        if full:
            self.exchange=self.client.symbol_info()
            remote=int(self.client.get('/fapi/v1/time')['serverTime'])
            if abs(remote-int(time.time()*1000))>30000:
                raise RuntimeError('exchange_clock_skew')
        symbols=[s for s in cfg.symbols if s in self.exchange]
        if not symbols:
            raise RuntimeError('No supported configured symbols')
        # Context-only price zones never force a 1m signal scan of the full
        # universe. Their 15m pass happens after time-sensitive trade delivery.
        wanted=set(symbols) if full else (self.watch | self.pending) & set(symbols)
        wanted.add('BTCUSDT')
        # Open shadow exposures must have current correlation context too.
        for peer in self.journal.active('v3-shadow')+self.journal.active('primary'):
            wanted.add(peer['symbol'])
        candidates={}
        research_by_symbol={}
        confluence_alerts=[]
        level_alerts=[]
        errors=[]
        pending=[]
        data_pending_counts={}
        gate_pass={}
        gate_fail={}
        prefilter_counts={}
        evaluated_sides=0
        primary_eligible=sent=shadow_count=shadow_15m_count=0
        primary_arrivals=[]
        shadow_15m_base=shadow_15m_confirmed=0
        pending_v3=[]
        btc=None

        def assess_v3(sym,snap,tick,side):
            nonlocal primary_eligible,sent,shadow_count
            if not (cfg.shadow_enabled or cfg.primary_strategy=='v3'):
                return
            if "oi5" not in snap or btc is None:
                if "oi5" not in snap:
                    log.info("shadow_candidate_skipped symbol=%s side=%s dataset=oi5",sym,side)
                else:
                    pending_v3.append((sym,snap,tick,side))
                return
            v3=candidate_v3(sym,side,snap,tick,cfg,btc)
            if v3 is None:
                return
            research_by_symbol[sym].append(v3)
            if v3.eligible:
                if cfg.primary_strategy=='v3':
                    primary_arrivals.append((sym,side,v3.score,v3.rvol,int(time.time()*1000)))
                    primary_eligible+=1
                    sent+=self.deliver([v3],'primary',now_ms)
                elif cfg.shadow_enabled:
                    shadow_count+=self.deliver([v3],'v3-shadow',now_ms)

        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs={pool.submit(self.client.snapshot,s,now_ms):s
                  for s in sorted(wanted,key=lambda s:(s!='BTCUSDT',s)) if s in self.exchange}
            for future in as_completed(jobs):
                sym=jobs[future]
                stage="snapshot"
                try:
                    snap=future.result()
                    completed_ms=int(time.time()*1000)
                    stage="symbol_metadata"
                    tick=next(f['tickSize'] for f in self.exchange[sym]['filters'] if f['filterType']=='PRICE_FILTER')
                    snap['tick_size']=tick
                    self.snapshots[sym]=snap
                    if sym=='BTCUSDT':
                        btc=snap
                    if snap.get("oi5_pending_reason"):
                        data_pending_counts["oi5"]=data_pending_counts.get("oi5",0)+1
                        log.info("shadow_data_pending symbol=%s dataset=oi5 reason=%s",
                                 sym,snap["oi5_pending_reason"])
                    if sym in symbols:
                        stage="signal_evaluation"
                        evaluated=evaluate(sym,snap,tick,cfg)
                        candidates[sym]=evaluated
                        research_by_symbol[sym]=[]
                        if not evaluated:
                            reasons=prefilter_rejections(snap,cfg) or ["candidate_not_returned"]
                            for reason in reasons:
                                prefilter_counts[reason]=prefilter_counts.get(reason,0)+1
                            log.info("candidate_prefilter_blocked symbol=%s reasons=%s",
                                     sym,json.dumps(reasons,separators=(",",":")))
                        for candidate_signal in evaluated:
                            evaluated_sides+=1
                            failed=[name for name,passed in candidate_signal.checks.items() if not passed]
                            for name,passed in candidate_signal.checks.items():
                                target=gate_pass if passed else gate_fail
                                target[name]=target.get(name,0)+1
                            log.info("candidate_diagnosis symbol=%s side=%s score=%d eligible=%s failed_gates=%s",
                                     sym,candidate_signal.side,candidate_signal.score,
                                     candidate_signal.eligible,json.dumps(failed,separators=(",",":")))
                            s=candidate_signal
                            s.strategy_version='v2.1'
                            s.research=regime(snap)
                            s.research.update({k:snap.get(k) for k in ('flow_source','oi_age_ms','oi5_age_ms')})
                            s.research['snapshot_completed_ms']=completed_ms
                            s.research['evaluation_completed_ms']=int(time.time()*1000)
                            if s.eligible:
                                log.info("eligible_latency symbol=%s side=%s candle_age_ms=%d",
                                         sym,s.side,int(time.time()*1000)-(s.snapshot_ts+60000))
                                stage="signal_delivery"
                                if cfg.primary_strategy=='v2.1':
                                    primary_arrivals.append((sym,s.side,s.score,s.rvol,completed_ms))
                                    primary_eligible+=1
                                    sent+=self.deliver([s],'primary',now_ms)
                                if cfg.shadow_enabled and cfg.primary_strategy=='v2.1':
                                    shadow_15m_base+=1
                                    for variant in v2_shadow_variants(s,snap,now_ms):
                                        research_by_symbol[sym].append(variant)
                                        cohort=variant.strategy_version
                                        count=self.deliver([variant],cohort,now_ms)
                                        if cohort=='v2.1-15m-confirm':
                                            shadow_15m_confirmed+=1
                                            shadow_15m_count+=count
                                    if now_ms//60000 % 15==0:
                                        control=copy.deepcopy(s)
                                        control.strategy_version='v2-control-15m'
                                        control.setup_id=f"{s.setup_id}:15m-sample:{now_ms//900000}"
                                        research_by_symbol[sym].append(control)
                                        self.deliver([control],'v2-control-15m',now_ms)
                            stage="signal_delivery"
                            assess_v3(sym,snap,tick,s.side)
                    if sym=='BTCUSDT' and pending_v3:
                        stage="signal_delivery"
                        delayed,pending_v3=pending_v3,[]
                        for pending_sym,pending_snap,pending_tick,pending_side in delayed:
                            assess_v3(pending_sym,pending_snap,pending_tick,pending_side)
                except DataPending as exc:
                    self.snapshots.pop(sym,None)
                    candidates.pop(sym,None)
                    research_by_symbol.pop(sym,None)
                    pending.append(sym)
                    data_pending_counts[exc.dataset]=data_pending_counts.get(exc.dataset,0)+1
                    log.info('data_pending symbol=%s reason=%s',sym,str(exc))
                except Exception as exc:
                    if stage=="signal_delivery":
                        raise
                    self.snapshots.pop(sym,None)
                    candidates.pop(sym,None)
                    research_by_symbol.pop(sym,None)
                    errors.append(sym)
                    detail=str(exc).replace("\\n"," ")[:160]
                    log.warning('snapshot_failed symbol=%s stage=%s kind=%s detail=%s',
                                sym,stage,type(exc).__name__,detail or 'no_detail')
        signal_ms=int((time.monotonic()-tick_started)*1000)
        # Persist arrival order after time-sensitive notification decisions.
        self.journal.record_arrivals(cfg.primary_strategy,now_ms,primary_arrivals)
        if full:
            self.watch={sym for sym,signals in candidates.items()
                        if any(s.checks['15m trend'] and s.checks['5m structure'] for s in signals)}
            self.full_bucket=now_ms//300000
            self.pending=set(pending+errors)
        else:
            self.pending.difference_update(wanted)
            self.pending.update(pending+errors)
            for sym,signals in candidates.items():
                if any(s.checks['15m trend'] and s.checks['5m structure'] for s in signals):
                    self.watch.add(sym)
                else:
                    self.watch.discard(sym)
        if pending_v3:
            log.info("shadow_data_pending dataset=btc_context candidates=%d",len(pending_v3))
        archive_started=time.monotonic()
        for sym,signals in candidates.items():
            snap=self.snapshots[sym]
            self.journal.archive(sym,snap,now_ms,signals+research_by_symbol[sym])
        # Archive BTC even if it is excluded from the user watchlist.
        if btc and 'BTCUSDT' not in candidates:
            self.journal.archive('BTCUSDT',btc,now_ms,[])
        archive_ms=int((time.monotonic()-archive_started)*1000)
        attempted=len(jobs)
        if errors:
            log.warning("scan_degraded failed=%d attempted=%d",len(errors),attempted)
        if attempted and len(errors)>=attempted:
            raise RuntimeError('all_snapshots_failed')
        # Context is sampled once per 15m and never holds up candidate delivery.
        context_bucket=now_ms//900000
        context_due=full and context_bucket!=self.last_context_bucket
        context_started=time.monotonic()
        if context_due:
            self.last_context_bucket=context_bucket
            for sym in candidates:
                snap=self.snapshots[sym]
                tick=snap['tick_size']
                try:
                    confluence_alerts.extend(detect_confluences(sym,snap,tick,asof_ms=now_ms))
                except Exception as exc:
                    log.warning("confluence_eval_failed symbol=%s kind=%s",sym,type(exc).__name__)
                try:
                    zones=detect_price_zones(sym,snap,tick,asof_ms=now_ms)
                    self.level_zones[sym]=zones
                    spot=fresh_context_price(snap,now_ms)
                    if zones and spot is not None:
                        if not self.cfg.dry_run:
                            self.journal.observe_price_zones(sym,zones,spot,now_ms)
                        alert=nearby_zone_alert(sym,snap,zones,tick)
                        if alert:
                            level_alerts.append(alert)
                except Exception as exc:
                    log.warning("price_zone_eval_failed symbol=%s kind=%s",sym,type(exc).__name__)
        context_ms=int((time.monotonic()-context_started)*1000)
        context_delivery_started=time.monotonic()
        confluence_sent=self.deliver_confluences(confluence_alerts,now_ms)
        level_sent=self.deliver_price_zones(level_alerts,now_ms)
        context_delivery_ms=int((time.monotonic()-context_delivery_started)*1000)
        log.info('scan_finished mode=%s full=%s scanned=%d watching=%d eligible=%d delivered=%d confluence=%d level_zones=%d shadow_v3=%d shadow_15m_confirm=%d confirm_candidates=%d/%d failed=%d pending=%d',
                 cfg.primary_strategy,full,len(candidates),len(self.watch),primary_eligible,sent,confluence_sent,level_sent,
                 shadow_count,shadow_15m_count,shadow_15m_confirmed,shadow_15m_base,len(errors),len(pending))
        log.info("scan_duration_ms=%d context_due=%s",
                 int((time.monotonic()-tick_started)*1000),context_due)
        log.info("scan_stages_ms signal=%d archive=%d context=%d context_delivery=%d",
                 signal_ms,archive_ms,context_ms,context_delivery_ms)
        log.info("signal_diagnostics symbols=%d side_evaluations=%d prefilter_rejections=%s gates_passed=%s gates_failed=%s data_pending=%s",
                 len(candidates),evaluated_sides,
                 json.dumps(prefilter_counts,sort_keys=True,separators=(",",":")),
                 json.dumps(gate_pass,sort_keys=True,separators=(",",":")),
                 json.dumps(gate_fail,sort_keys=True,separators=(",",":")),
                 json.dumps(data_pending_counts,sort_keys=True,separators=(",",":")))
        # Outcome catch-up follows time-sensitive notifications, never delays
        # entry preparation. A tracking error fails closed on open exposure.
        if not cfg.dry_run:
            track_signals(cfg.database_url,self.client,now_ms=int(time.time()*1000),initialize=False)
            self.journal.track_shadows(self.client,int(time.time()*1000))
            self.journal.settle_primary(self.client,int(time.time()*1000))
        if self.last_prune!=now_ms//3600000:
            self.journal.prune(now_ms,cfg.archive_days)
            self.last_prune=now_ms//3600000
            if self.journal.conn is not None:
                from .report import read_report
                log.info('performance_report %s',json.dumps(read_report(self.journal.conn),ensure_ascii=False))
        return sent

    def decision_now(self):
        clock=getattr(self,'exchange_clock',None)
        return clock.now() if clock is not None else int(time.time()*1000)

    def prepare_at_exchange_time(self, signal, book, decision_ms, quote_bounds=None):
        if getattr(self,"exchange_clock",None) is not None and book.get("time") is not None:
            try:
                if quote_bounds is None:
                    fresh=self.exchange_clock.quote_fresh(int(book["time"]))
                else:
                    low,high=quote_bounds
                    source=int(book["time"])
                    fresh=low-source>=-2000 and high-source<=15000
            except (TypeError,ValueError,OverflowError):
                return "missing_or_invalid_book"
            if not fresh:
                return "stale_quote"
        return prepare(signal,book,decision_ms,self.cfg)

    def standard_tick(self, now_ms, tick_deadline=None):
        """Bounded collection, global ranking, then a fresh quote before send."""
        started=time.monotonic()
        self.exchange_clock=ExchangeClock.measure(self.client)
        self.clock_offset=self.exchange_clock.offset_ms
        if abs(self.clock_offset)>30000:
            raise RuntimeError('exchange_clock_skew')
        now_ms=self.decision_now()
        bucket=now_ms//300000
        if bucket==self.full_bucket or now_ms%300000>90000:
            self.full_bucket=bucket
            return 0
        pro=enhanced(self.cfg)
        self.exchange=self.client.symbol_info()
        symbols=[s for s in self.cfg.symbols if s in self.exchange
                 and self.exchange[s].get('contractType') in ('PERPETUAL', 'TRADIFI_PERPETUAL')]
        if not symbols:
            raise RuntimeError('no_perpetual_symbols')
        # Never reuse a previous scan's failed/missing correlation context.
        self.snapshots={}
        peers=self.journal.active('primary')+self.journal.active(SCORE_LOW_COHORT)
        pro_peers=self.journal.active(PRO_COHORT) if pro and getattr(self.cfg,'standard_pro_shadow',False) else []
        pro_v2_peers=self.journal.active(PRO_V2_COHORT) if pro and getattr(self.cfg,'standard_pro_v2_shadow',False) else []
        wanted=set(symbols)
        if pro:
            wanted.update(p['symbol'] for p in peers+pro_peers+pro_v2_peers)
            if 'BTCUSDT' in self.exchange:
                wanted.add('BTCUSDT')
        candidates=[]
        assessed=eligible=delivered=0
        failures=[]
        reasons={}
        deadline=started+self.cfg.scan_budget_seconds
        workers=getattr(self.cfg,'scan_workers',8) if pro else 3
        pool=ThreadPoolExecutor(max_workers=workers)
        exposed={p["symbol"] for p in peers+pro_peers+pro_v2_peers}
        ordered=sorted(wanted,key=lambda s:(s!="BTCUSDT",s not in exposed,s))
        jobs={pool.submit(self.client.scalp_snapshot,s,now_ms,deadline):s
              for s in ordered} if pro else {
              pool.submit(self.client.scalp_snapshot,s,now_ms):s for s in symbols}
        try:
            for future in as_completed(jobs, timeout=max(.1,deadline-time.monotonic())):
                sym=jobs[future]
                try:
                    snap=future.result()
                    self.snapshots[sym]=snap
                    if sym not in symbols:
                        continue
                    tick=next(f['tickSize'] for f in self.exchange[sym]['filters']
                              if f['filterType']=='PRICE_FILTER')
                    signals,prefilter=assess_standard(sym,snap,tick,self.cfg)
                    for reason in prefilter:
                        reasons[reason]=reasons.get(reason,0)+1
                    for signal in signals:
                        assessed+=1
                        for name,passed in signal.checks.items():
                            if not passed:
                                reasons[name]=reasons.get(name,0)+1
                        if signal.eligible:
                            eligible+=1
                            signal.research=dict(getattr(signal,'research',{}),
                                snapshot_completed_ms=self.decision_now(),
                                evaluation_completed_ms=self.decision_now())
                            candidates.append(signal)
                except Exception as exc:
                    failures.append(sym)
                    reason='data_pending_'+exc.dataset if isinstance(exc,DataPending) else 'snapshot_or_assessment_error'
                    reasons[reason]=reasons.get(reason,0)+1
                    log.warning('standard_symbol_failed symbol=%s kind=%s detail=%s',sym,type(exc).__name__,str(exc)[:140])
        except FuturesTimeout:
            for future,sym in jobs.items():
                if not future.done():
                    failures.append(sym)
                    future.cancel()
            reasons['scan_deadline']=len(failures)
        finally:
            pool.shutdown(wait=False,cancel_futures=True)
        if not self.snapshots:
            self.journal.record_standard_scan(bucket*300000,dict(symbols=len(symbols),assessed=assessed,
                eligible=eligible,delivered=0,failed=len(failures),reasons=reasons,
                duration_ms=int((time.monotonic()-started)*1000),decisions=[],ranking=[]))
            if getattr(self.client,"_blocked_until",0)>time.monotonic():
                raise RateLimited("exchange_rate_limit_cooldown")
            if hasattr(self.client,"budget") and self.client.budget.snapshot()["weight_last_60s"]>=self.client.budget.limit-40:
                raise RateLimited("local_request_budget")
            raise RuntimeError('all_standard_snapshots_failed')
        # Quote validation/cost scoring is done for the entire collected set.
        # No candidate is sent during asynchronous arrival processing.
        self.standard_decisions=[]
        fresh_books={}
        pro_shadow_enabled=pro and getattr(self.cfg,'standard_pro_shadow',False)
        pro_v2_enabled=pro and getattr(self.cfg,'standard_pro_v2_shadow',False)
        if pro and (candidates or pro_shadow_enabled or pro_v2_enabled):
            try:
                books=self.client.get('/fapi/v1/ticker/bookTicker')
                fresh_books={b['symbol']:b for b in books} if isinstance(books,list) else {}
            except BinanceError:
                log.warning('standard_ranking_quotes_unavailable')
        ready=[]
        for signal in candidates:
            if pro:
                book=fresh_books.get(signal.symbol,{})
                reason=self.prepare_at_exchange_time(signal,book,self.decision_now())
                if not reason:
                    self.snapshots[signal.symbol]['book']=book
                if reason:
                    self.standard_decision(signal,now_ms,reason)
                    continue
                rank(signal,self.snapshots[signal.symbol],self.snapshots,peers,self.cfg)
            ready.append(signal)
        # Collect both selectors before freezing the common executable quote.
        pro_batches=[]
        selector_started=time.monotonic()
        # Separate budget for post-collection context REST work. The original
        # scan budget applies to collection; quote/DB/Telegram remain separate.
        selector_deadline=selector_started+25
        if tick_deadline is not None:
            selector_deadline=min(selector_deadline, tick_deadline)
        scope=getattr(self.client,"deadline_scope",lambda deadline:nullcontext())
        with scope(selector_deadline):
            if pro_shadow_enabled or pro_v2_enabled:
                self._prefetch_pro_context(symbols, now_ms, need_htf=pro_v2_enabled, deadline=selector_deadline)
            premium_map=None
            if (pro_shadow_enabled or pro_v2_enabled) and hasattr(self.client,'premium_index_map'):
                try:
                    premium_map=self.client.premium_index_map(now_ms)
                except Exception:
                    premium_map={}
                    log.warning('pro_premium_index_unavailable')
            if pro_shadow_enabled:
                pro_batches.append(self.run_pro_shadows(symbols,fresh_books,pro_peers,now_ms,collect_only=True,
                                                        premium_map=premium_map))
            if pro_v2_enabled:
                pro_batches.append(self.run_pro_v2_shadows(symbols,fresh_books,pro_v2_peers,now_ms,collect_only=True,
                                                           context_deadline=selector_deadline,
                                                           premium_map=premium_map))
        selector_ms=int((time.monotonic()-selector_started)*1000)
        final_started=time.monotonic()
        if pro_batches:
            self.finalize_pro_batches(pro_batches)
        final_ms=int((time.monotonic()-final_started)*1000)
        delivered=self.deliver(ready,'primary',now_ms)
        self.full_bucket=bucket
        duration=int((time.monotonic()-started)*1000)
        metrics=dict(symbols=len(symbols),assessed=assessed,eligible=eligible,
            delivered=delivered,failed=len(failures),duration_ms=duration,reasons=reasons,
            selector_ms=selector_ms,final_quote_record_notify_ms=final_ms,
            decisions=self.standard_decisions,
            ranking=[dict(symbol=s.symbol,side=s.side,strategy=s.strategy_version,
                          score=getattr(s,'quality_score',s.score),
                          regime=(getattr(s,'journal',{}) or {}).get('regime'))
                     for s in sorted(ready,key=lambda s:-getattr(s,'quality_score',s.score))])
        from .portfolio_risk import risk_report
        try:
            risk_inputs,risk_truncated=self.journal.risk_inputs()
            metrics["paper_portfolio_risk"]=risk_report(
                risk_inputs,self.snapshots,now_ms,getattr(self.cfg,"pro_correlation_threshold",.75))
            metrics["paper_portfolio_risk"]["input_truncated"]=risk_truncated
        except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
            metrics["paper_portfolio_risk"]={"available":False,"reason":type(exc).__name__}
            log.warning("paper_risk_diagnostics_unavailable kind=%s",type(exc).__name__)
        if hasattr(self.client,"budget"):
            metrics["api_budget"]=self.client.budget.snapshot()
        self.journal.record_standard_scan(bucket*300000,metrics)
        log.info('standard_scan_finished symbols=%d assessed=%d eligible=%d delivered=%d failed=%d duration_ms=%d reasons=%s',
                 len(symbols),assessed,eligible,delivered,len(failures),duration,json.dumps(reasons,sort_keys=True))
        if pro:
            context_started=time.monotonic()
            ctx_deadline=context_started+15
            if tick_deadline is not None:
                ctx_deadline=min(ctx_deadline, tick_deadline)
            if ctx_deadline > context_started:
                with scope(ctx_deadline):
                    self.proximity_context_tick(symbols,now_ms)
            log.info("proximity_context_duration_ms=%d",int((time.monotonic()-context_started)*1000))
        else:
            self.long_context_tick(symbols,now_ms)
        return delivered

    def _prefetch_pro_context(self, symbols, now_ms, need_htf=False, deadline=None):
        """Parallelize uncached 1h/4h/1d context fetches under the selector deadline."""
        tasks=[]
        has_1h=hasattr(self.client,'hourly_candles')
        has_htf=need_htf and hasattr(self.client,'context_candles')
        for sym in symbols:
            snap=self.snapshots.get(sym)
            if not snap or sym not in self.exchange:
                continue
            if has_1h and '1h' not in snap:
                tasks.append((sym,'1h'))
            if has_htf:
                for tf in ('4h','1d'):
                    if tf not in snap:
                        tasks.append((sym,tf))
        if not tasks:
            return
        scope=getattr(self.client,"deadline_scope",lambda dl:nullcontext())
        def fetch(sym, tf):
            with scope(deadline):
                if tf=='1h':
                    return self.client.hourly_candles(sym,now_ms)
                return self.client.context_candles(sym,tf,now_ms)
        workers=max(1,getattr(self.cfg,'scan_workers',8))
        pool=ThreadPoolExecutor(max_workers=workers)
        jobs={pool.submit(fetch,sym,tf):(sym,tf) for sym,tf in tasks}
        try:
            timeout=(max(0.1,deadline-time.monotonic()) if deadline is not None else None)
            for future in as_completed(jobs, timeout=timeout):
                sym,tf=jobs[future]
                try:
                    self.snapshots[sym][tf]=future.result()
                except Exception:
                    self.snapshots[sym][tf]=[]
        except FuturesTimeout:
            for future,(sym,tf) in jobs.items():
                if not future.done():
                    future.cancel()
        finally:
            pool.shutdown(wait=False,cancel_futures=True)

    def standard_decision(self, signal, now_ms, reason):
        if hasattr(self,'standard_decisions'):
            self.standard_decisions.append(dict(symbol=signal.symbol,side=signal.side,
                strategy=signal.strategy_version,reason=reason,
                quality_score=getattr(signal,'quality_score',None)))
        self.journal.decision(signal,'primary',now_ms,reason)

    def run_pro_shadows(self, symbols, fresh_books, pro_peers, now_ms, collect_only=False, premium_map=None):
        """Evaluate and paper-record the improved shadow cohort independently of primary delivery."""
        from .standard_shadow_pro_v2 import funding_schedule_metadata
        btc=self.snapshots.get('BTCUSDT')
        if premium_map is None:
            premium_map={}
            if hasattr(self.client,'premium_index_map'):
                try:
                    premium_map=self.client.premium_index_map(now_ms)
                except Exception:
                    log.warning('pro_v1_premium_index_unavailable')
        assessed=eligible=recorded=0
        reasons={}
        ready=[]
        scan_ms=now_ms//300000*300000
        for sym in symbols:
            snap=self.snapshots.get(sym)
            if not snap or sym not in self.exchange:
                self.journal.opportunity(PRO_COHORT,sym,scan_ms,"prefilter","missing_snapshot",
                                         observed_ms=self.decision_now())
                continue
            if '1h' not in snap and hasattr(self.client,'hourly_candles'):
                try:
                    snap['1h']=self.client.hourly_candles(sym,now_ms)
                except Exception:
                    snap['1h']=[]
            tick=next(f['tickSize'] for f in self.exchange[sym]['filters'] if f['filterType']=='PRICE_FILTER')
            try:
                signals,prefilter=assess_pro(sym,snap,tick,btc,self.cfg)
            except Exception as exc:
                reasons['pro_eval_error']=reasons.get('pro_eval_error',0)+1
                self.journal.opportunity(PRO_COHORT,sym,scan_ms,"prefilter","selector_error",
                                         observed_ms=self.decision_now(),details={"error_kind":type(exc).__name__})
                log.warning('pro_shadow_eval_failed symbol=%s kind=%s',sym,type(exc).__name__)
                continue
            if prefilter:
                self.journal.opportunity(PRO_COHORT,sym,scan_ms,"prefilter","selector_prefilter",
                                         observed_ms=self.decision_now(),details={"reasons":list(prefilter)})
            for reason in prefilter:
                reasons[reason]=reasons.get(reason,0)+1
            funding_meta=funding_schedule_metadata(premium_map.get(sym))
            for sig in signals:
                assessed+=1
                if funding_meta:
                    sig.research.update(funding_meta)
                for name,passed in sig.checks.items():
                    if not passed:
                        reasons[name]=reasons.get(name,0)+1
                self.journal.opportunity(PRO_COHORT,sym,scan_ms,"assessment",
                    "eligible" if sig.eligible else "checks_failed",sig,self.decision_now())
                if not sig.eligible:
                    continue
                eligible+=1
                ready.append(sig)
        batch=(PRO_COHORT,ready,pro_peers,reasons,assessed,eligible,scan_ms,None)
        if collect_only:
            return batch
        self.finalize_pro_batches([batch])

    def record_pro_batch(self, batch, fresh_books, decision_ms, quote_bounds):
        from .execution_paths import VERSION as PATH_VERSION
        if len(batch)==8:
            cohort, candidates, peers, reasons, assessed, eligible, scan_ms, zones_by_symbol = batch
        else:
            cohort, candidates, peers, reasons, assessed, eligible, scan_ms = batch
            zones_by_symbol = None
        ready=[]
        recorded=0
        for sig in candidates:
            snap=self.snapshots[sig.symbol]
            book=fresh_books.get(sig.symbol) or (snap.get('book',{}) if cohort==PRO_COHORT else {})
            reason=self.prepare_at_exchange_time(sig,book,decision_ms,quote_bounds)
            if reason:
                reasons[reason]=reasons.get(reason,0)+1
                self.journal.opportunity(cohort,sig.symbol,scan_ms,"execution",reason,sig,decision_ms)
                continue
            if cohort!=PRO_COHORT:
                zones=(zones_by_symbol or {}).get(sig.symbol,[])
                reason=final_pro_checks(sig,snap,zones,self.cfg)
                if reason:
                    reasons[reason]=reasons.get(reason,0)+1
                    self.journal.opportunity(cohort,sig.symbol,scan_ms,"execution",reason,sig,decision_ms)
                    continue
            snap['book']=book
            family={"pro-sfp-reclaim":"SFP","pro-sfp-v2":"SFP",
                    "pro-vcp-trend":"VCP","pro-vcp-v2":"VCP"}.get(sig.strategy_version)
            # Pair like-for-like setups from the same closed trigger and
            # common quote. Unknown strategies retain their own setup ID.
            pair_id=(f"{sig.symbol}:{sig.side}:{family}:{sig.snapshot_ts}"
                     if family else sig.setup_id)
            sig.journal.update(common_decision_ms=decision_ms,
                               paired_opportunity_id=pair_id,
                               quote_source_ms=int(book['time']),
                               quote_age_upper_ms=quote_bounds[1]-int(book['time']))
            if cohort==PRO_COHORT:
                rank(sig,snap,self.snapshots,peers,self.cfg)
            else:
                rank_pro_v2(sig,self.cfg)
            self.journal.opportunity(cohort,sig.symbol,scan_ms,"execution","executable",sig,decision_ms,
                                     {"entry":sig.entry,"stop":sig.stop,"quote_source_ms":int(book['time'])})
            if cohort==PRO_V2_COHORT and getattr(self.cfg,"pro_paired_experiments_enabled",False):
                self.journal.record_experiment_arms(sfp_arms(sig,decision_ms),decision_ms,scan_ms)
            if not getattr(sig,"experiment_only",False):
                ready.append(sig)
        notifications=[]
        for sig,block_reason in select_pro_candidates(ready,peers,self.snapshots,self.cfg.pro_correlation_threshold):
            if block_reason:
                reasons[block_reason]=reasons.get(block_reason,0)+1
                self.journal.opportunity(cohort,sig.symbol,scan_ms,"selection",block_reason,sig,decision_ms)
                continue
            tg_cohort=getattr(self.cfg,'pro_telegram_cohort','standard-pro-v2')
            notify=bool(getattr(self.cfg,'pro_telegram_enabled',False)
                        and tg_cohort in (cohort,'both') and not self.cfg.dry_run)
            sig.journal.update(shadow_only=True,notification_policy='pro-shadow-v1' if cohort==PRO_COHORT else 'pro-shadow-v2')
            exec_ver=(PATH_VERSION if cohort==PRO_V2_COHORT
                      and getattr(self.cfg,'pro_v2_path_engine_enabled',False)
                      and sig.journal.get("entry_mode") in ("passive_limit","market_delayed_proxy")
                      else None)
            if not self.journal.record_pro_idea(cohort,sig,decision_ms,notify=notify,scan_ms=scan_ms,
                                                execution_version=exec_ver):
                reasons['pro_setup_already_used']=reasons.get('pro_setup_already_used',0)+1
                self.journal.opportunity(cohort,sig.symbol,scan_ms,"selection","pro_setup_already_used",sig,decision_ms)
                continue
            if getattr(self.cfg,'pro_path_shadow_enabled',False):
                self.journal.add_path_shadow(cohort,sig,decision_ms)
                if cohort==PRO_COHORT:
                    cq=copy.deepcopy(sig)
                    if final_pro_checks(cq,self.snapshots[sig.symbol],[],self.cfg) is None:
                        cq.journal.update(shadow_only=True,parent_cohort=PRO_COHORT,
                                          parent_setup=sig.setup_id,paired_comparison=True,
                                          notification_policy="silent-pro-v1-cq-v3")
                        self.journal.record_pro_idea("standard-pro-v1-cq-v3",cq,decision_ms,
                                                     notify=False,scan_ms=scan_ms)
            if cohort==PRO_V2_COHORT and getattr(self.cfg,"pro_paired_experiments_enabled",False):
                self.journal.record_experiment_arms(vcp_arms(sig,decision_ms,self.cfg),decision_ms,scan_ms)
            recorded+=1
            if notify:
                notifications.append((cohort,sig))
            log.info('pro_shadow_recorded cohort=%s symbol=%s side=%s setup=%s quality=%.2f cost_r=%.3f regime=%s',
                     cohort,sig.symbol,sig.side,sig.strategy_version,
                     getattr(sig,'quality_score',0.0),sig.journal.get('estimated_cost_r',0.0),
                     sig.journal.get('regime','?'))
        log.info('pro_shadow_scan cohort=%s assessed=%d eligible=%d ready=%d recorded=%d reasons=%s',
                 cohort,assessed,eligible,len(ready),recorded,json.dumps(reasons,sort_keys=True))
        return notifications

    def finalize_pro_batches(self, batches):
        """One exchange-time quote snapshot for both cohorts; Telegram is downstream."""
        if not any(batch[1] for batch in batches):
            return
        try:
            books=self.client.get('/fapi/v1/ticker/bookTicker')
            fresh_books={b['symbol']:b for b in books} if isinstance(books,list) else {}
        except BinanceError:
            fresh_books={}
            log.warning('pro_common_quotes_unavailable')
        clock=getattr(self,'exchange_clock',None)
        decision_ms,upper=clock.bounds() if clock is not None else (self.decision_now(),)*2
        notifications=[]
        for batch in batches:
            notifications.extend(self.record_pro_batch(batch,fresh_books,decision_ms,(decision_ms,upper)))
        for cohort,sig in notifications:
            if not self.journal.pro_notification_transition(cohort,sig,"attempting",self.decision_now()):
                continue
            try:
                send_telegram(self.cfg.telegram_token,self.cfg.telegram_chat_id,
                              format_pro_signal(sig,self.cfg.timezone))
            except Exception as exc:
                status="failed" if isinstance(exc,TelegramRejected) else "uncertain"
                self.journal.pro_notification_transition(cohort,sig,status,self.decision_now())
                log.warning('pro_shadow_telegram_%s cohort=%s symbol=%s kind=%s',status,cohort,sig.symbol,type(exc).__name__)
            else:
                self.journal.pro_notification_transition(cohort,sig,"sent",self.decision_now())

    def run_pro_v2_shadows(self, symbols, fresh_books, pro_v2_peers, now_ms, collect_only=False,
                           context_deadline=None, premium_map=None):
        """Evaluate and paper-record standard-pro-v2 in parallel with v1."""
        btc=self.snapshots.get('BTCUSDT')
        if premium_map is None:
            premium_map={}
            if hasattr(self.client,'premium_index_map'):
                try:
                    premium_map=self.client.premium_index_map(now_ms)
                except Exception:
                    log.warning('pro_v2_premium_index_unavailable')
        assessed=eligible=recorded=0
        reasons={}
        ready=[]
        zones_by_symbol={}
        scan_ms=now_ms//300000*300000
        for sym in symbols:
            if context_deadline is not None and time.monotonic()>=context_deadline:
                reasons["pro2_context_budget"]=reasons.get("pro2_context_budget",0)+1
                self.journal.opportunity(PRO_V2_COHORT,sym,scan_ms,"prefilter","pro2_context_budget",
                                         observed_ms=self.decision_now())
                continue
            snap=self.snapshots.get(sym)
            if not snap or sym not in self.exchange:
                self.journal.opportunity(PRO_V2_COHORT,sym,scan_ms,"prefilter","missing_snapshot",
                                         observed_ms=self.decision_now())
                continue
            if '1h' not in snap and hasattr(self.client,'hourly_candles'):
                try:
                    snap['1h']=self.client.hourly_candles(sym,now_ms)
                except Exception:
                    snap['1h']=[]
            if hasattr(self.client,'context_candles'):
                for tf in ('4h','1d'):
                    if tf not in snap:
                        try:
                            snap[tf]=self.client.context_candles(sym,tf,now_ms)
                        except Exception:
                            snap[tf]=[]
            tick=next(f['tickSize'] for f in self.exchange[sym]['filters'] if f['filterType']=='PRICE_FILTER')
            zones=detect_confluences(sym,snap,tick,timeframes=('4h','1d'),max_age=24,max_distance_atr=None,
                                     asof_ms=snap.get("asof_ms",now_ms))
            zones_by_symbol[sym]=zones
            try:
                signals,prefilter=assess_pro_v2(sym,snap,tick,btc,self.cfg,
                                                premium_info=premium_map.get(sym),
                                                confluence_zones=zones,
                                                context_decision_ms=self.decision_now())
            except Exception as exc:
                reasons['pro2_eval_error']=reasons.get('pro2_eval_error',0)+1
                self.journal.opportunity(PRO_V2_COHORT,sym,scan_ms,"prefilter","selector_error",
                                         observed_ms=self.decision_now(),details={"error_kind":type(exc).__name__})
                log.warning('pro_v2_eval_failed symbol=%s kind=%s',sym,type(exc).__name__)
                continue
            if prefilter:
                self.journal.opportunity(PRO_V2_COHORT,sym,scan_ms,"prefilter","selector_prefilter",
                                         observed_ms=self.decision_now(),details={"reasons":list(prefilter)})
            for reason in prefilter:
                reasons[reason]=reasons.get(reason,0)+1
            for sig in signals:
                assessed+=1
                for name,passed in sig.checks.items():
                    if not passed:
                        reasons[name]=reasons.get(name,0)+1
                self.journal.opportunity(PRO_V2_COHORT,sym,scan_ms,"assessment",
                    "eligible" if sig.eligible else "checks_failed",sig,self.decision_now())
                research_only=(not sig.eligible and getattr(self.cfg,"pro_paired_experiments_enabled",False)
                               and sfp_direction_candidate(sig))
                if not sig.eligible and not research_only:
                    continue
                if research_only:
                    sig.experiment_only=True
                else:
                    eligible+=1
                stop_cd=getattr(self.cfg,'pro_stop_cooldown_minutes',75)
                if not self.journal.stop_cooldown_ok(PRO_V2_COHORT,sym,sig.side,stop_cd,now_ms):
                    reasons['pro2_stop_cooldown']=reasons.get('pro2_stop_cooldown',0)+1
                    self.journal.opportunity(PRO_V2_COHORT,sym,scan_ms,"selection","pro2_stop_cooldown",
                                             sig,self.decision_now())
                    continue
                ready.append(sig)
        batch=(PRO_V2_COHORT,ready,pro_v2_peers,reasons,assessed,eligible,scan_ms,zones_by_symbol)
        if collect_only:
            return batch
        self.finalize_pro_batches([batch])

    def standard_maintenance(self,now_ms,tick_deadline=None):
        if self.cfg.dry_run:
            return
        if tick_deadline is None:
            tick_deadline=time.monotonic()+90.0
        scope=getattr(self.client,"deadline_scope",lambda dl:nullcontext())
        def remaining():
            return max(0.0, tick_deadline - time.monotonic())
        b=min(40.0, remaining())
        if b>=2.0:
            with scope(time.monotonic()+b):
                track_signals(self.cfg.database_url,self.client,now_ms=now_ms,initialize=False,budget_seconds=b)
        b=min(20.0, remaining())
        if b>=2.0:
            with scope(time.monotonic()+b):
                self.journal.settle_primary(self.client,now_ms,budget_seconds=b)
        b=min(30.0, remaining())
        if b>=2.0:
            with scope(time.monotonic()+b):
                self.journal.track_shadows(self.client,now_ms,budget_seconds=b)
        if remaining()>0:
            from .forward_report import maintain_reports
            maintain_reports(self,now_ms)

    def proximity_context_tick(self, symbols, now_ms):
        """Alert in advance when live price approaches a 4h or 1d confluence zone."""
        if not hasattr(self.client, 'context_candles'):
            return 0
        alerts = []
        # Refresh the executable context quote once for all symbols; do not
        # rearm a zone from a stale candle or pre-scan book.
        try:
            books=self.client.get("/fapi/v1/ticker/bookTicker")
            fresh_books={b["symbol"]:b for b in books} if isinstance(books,list) else {}
        except Exception as exc:
            log.warning("htf_proximity_quotes_unavailable kind=%s",type(exc).__name__)
            return 0
        observed= self.decision_now() if getattr(self,"exchange_clock",None) is not None else now_ms
        observed_zones=0
        stale_quotes=0
        missing_history=0
        for sym in symbols:
            snap = self.snapshots.get(sym)
            if not snap or sym not in self.exchange:
                continue
            tick = next(f['tickSize'] for f in self.exchange[sym]['filters'] if f['filterType'] == 'PRICE_FILTER')
            ctx_snap = dict(snap)
            ctx_snap["book"]=fresh_books.get(sym,{})
            spot=fresh_context_price(ctx_snap,observed)
            if spot is None:
                stale_quotes+=1
                continue
            for tf in ('4h', '1d'):
                if tf not in ctx_snap:
                    try:
                        ctx_snap[tf] = self.client.context_candles(sym, tf, now_ms)
                    except Exception:
                        ctx_snap[tf] = []
            for tf in ("4h","1d"):
                valid=closed_context_rows(ctx_snap.get(tf,[]),tf,observed)
                if not valid:
                    missing_history+=1
                ctx_snap[tf]=valid
            zones=detect_confluences(sym,ctx_snap,tick,max_age=24,max_distance_atr=None,asof_ms=observed)
            if zones and "1h" not in ctx_snap and hasattr(self.client,"hourly_candles"):
                try:
                    ctx_snap["1h"]=self.client.hourly_candles(sym,observed)
                except Exception:
                    ctx_snap["1h"]=[]
            if zones:
                levels=detect_price_zones(sym,ctx_snap,tick,asof_ms=observed)
                for zone in zones:
                    # Add existing structural sources as context only; no
                    # extra notifications and no change to the divergence ID.
                    zone["structural_sources"]=sorted({source
                        for level in levels
                        if level["low"]<=zone["zone_high"] and level["high"]>=zone["zone_low"]
                        for source in level["sources"]})
                    zone["structural_history_complete"]=dict(
                        fib_1h=bool(closed_context_rows(ctx_snap.get("1h",[]),"1h",observed,300)),
                        fib_4h=len(ctx_snap["4h"])>=300,
                        sma_200d=len(ctx_snap["1d"])>=200)
            all_zones=observable_zones(zones)
            observed_zones+=len(all_zones)
            # Crucial: observe distant zones as well as near zones.
            if all_zones and not self.cfg.dry_run:
                self.journal.observe_price_zones(sym,all_zones,spot,observed)
            found=nearby_confluence_alerts(sym,ctx_snap,tick,zones=zones,price=spot,asof_ms=observed)
            if found:
                found.sort(key=lambda a: (a["distance"], 0 if a["timeframe"] == "1d" else 1))
                for alert in found:
                    if self.cfg.dry_run:
                        log.info('DRY_RUN proximity_confluence symbol=%s tf=%s role=%s dist=%.6g',
                                 sym, alert['timeframe'], alert['role'], alert['distance'])
                    elif self.journal.claim_price_zone(alert, observed):
                        alerts.append(alert)
        log.info("htf_proximity_observed zones=%d stale_quotes=%d missing_history=%d claimed=%d",
                 observed_zones,stale_quotes,missing_history,len(alerts))
        if not alerts:
            return 0
        sent = 0
        dest = self.cfg.context_chat_id or self.cfg.telegram_chat_id
        for start in range(0, len(alerts), 10):
            group = alerts[start:start + 10]
            try:
                send_telegram(self.cfg.telegram_token, dest,
                              format_confluence_proximity_digest(group, self.cfg.timezone))
                for a in group:
                    self.journal.price_zone_delivery(a, 'sent')
                sent += 1
            except Exception as exc:
                for a in group:
                    self.journal.price_zone_delivery(a, 'uncertain')
                log.warning('proximity_confluence_delivery_failed kind=%s', type(exc).__name__)
        log.info('proximity_confluence_sent items=%d digests=%d', len(alerts), sent)
        return sent

    def long_context_tick(self,symbols,now_ms):
        """Sample 4h/daily context at UTC close +5m, retrying delayed data."""
        for tf,duration in (("4h",14400000),("1d",86400000)):
            bucket=now_ms//duration
            if (not 300000 <= now_ms%duration < 1200000
                    or self.last_long_context_buckets.get(tf)==bucket):
                continue
            alerts=[]
            failed=0
            with ThreadPoolExecutor(max_workers=3) as pool:
                jobs={pool.submit(self.client.context_candles,s,tf,now_ms):s for s in symbols}
                for future in as_completed(jobs):
                    sym=jobs[future]
                    try:
                        rows=future.result()
                        tick=next(f['tickSize'] for f in self.exchange[sym]['filters']
                                  if f['filterType']=='PRICE_FILTER')
                        if not closed_context_rows(rows,tf,now_ms):
                            failed+=1
                            continue
                        alerts.extend(detect_confluences(sym,{tf:rows},tick,timeframes=(tf,),asof_ms=now_ms))
                    except Exception as exc:
                        failed+=1
                        log.warning('confluence_data_failed symbol=%s timeframe=%s reason=%s',
                                    sym,tf,str(exc)[:160])
            sent=self.deliver_confluences(alerts,now_ms)
            if not failed:
                self.last_long_context_buckets[tf]=bucket
            log.info('long_confluence_scan timeframe=%s scanned=%d failed=%d candidates=%d digests=%d retry=%s',
                     tf,len(symbols),failed,len(alerts),sent,bool(failed))

    def deliver_confluences(self,alerts,now_ms):
        """Batch context observations; never create paper trades."""
        sent=0
        claimed=[]
        for alert in alerts:
            if alert.get('timeframe') not in ('4h','1d'):
                log.info('confluence_short_timeframe_suppressed symbol=%s timeframe=%s',
                         alert.get('symbol'),alert.get('timeframe'))
                continue
            if self.cfg.dry_run:
                log.info("DRY_RUN confluence symbol=%s side=%s timeframe=%s indicators=%s zone_id=%s",
                         alert["symbol"],alert["side"],alert["timeframe"],
                         ",".join(alert["indicators"]),alert["alert_id"])
                continue
            if not self.journal.claim_confluence(alert,now_ms):
                continue
            claimed.append(alert)
        for start in range(0,len(claimed),15):
            group=claimed[start:start+15]
            try:
                send_telegram(self.cfg.telegram_token,self.cfg.context_chat_id or self.cfg.telegram_chat_id,
                              format_confluence_digest(group,self.cfg.timezone))
            except Exception as exc:
                for alert in group:
                    self.journal.confluence_delivery(alert,"uncertain")
                log.warning("confluence_delivery_uncertain items=%d kind=%s",
                            len(group),type(exc).__name__)
            else:
                for alert in group:
                    self.journal.confluence_delivery(alert,"sent")
                log.info("confluence_digest_sent items=%d",len(group))
                sent+=1
        return sent

    def deliver_price_zones(self,alerts,now_ms):
        """Throttle strong zone alerts and batch standalone Fib levels every 15 minutes."""
        sent=0
        immediate=sorted((a for a in alerts if a.get("strength")!="digest"),
                         key=lambda a:(-len(a["sources"]),a["distance"]))
        digests=[a for a in alerts if a.get("strength")=="digest"]
        for alert in digests:
            self.fib_digest_queue[alert["alert_id"]]=alert
        claimed=[]
        for alert in immediate:
            if self.journal.recent_price_zone_count(now_ms)>=3:
                log.info("price_zone_rate_limited symbol=%s window=15m cap=3",alert["symbol"])
                continue
            if self.cfg.dry_run:
                log.info("DRY_RUN price_zone symbol=%s center=%s sources=%s zone_id=%s",
                         alert["symbol"],alert["center"],",".join(alert["sources"]),alert["alert_id"])
                continue
            if not self.journal.claim_price_zone(alert,now_ms):
                continue
            claimed.append(alert)
        if claimed:
            try:
                send_telegram(self.cfg.telegram_token,self.cfg.context_chat_id or self.cfg.telegram_chat_id,
                              format_price_zone_digest(claimed,self.cfg.timezone,"Strong zones"))
            except Exception as exc:
                for alert in claimed:
                    self.journal.price_zone_delivery(alert,"uncertain")
                log.warning("price_zone_delivery_uncertain items=%d kind=%s",
                            len(claimed),type(exc).__name__)
            else:
                for alert in claimed:
                    self.journal.price_zone_delivery(alert,"sent")
                log.info("price_zone_digest_sent items=%d",len(claimed))
                sent+=1

        bucket=now_ms//900000
        if bucket>self.last_fib_digest_bucket:
            self.last_fib_digest_bucket=bucket
            queued=list(self.fib_digest_queue.values())
            self.fib_digest_queue.clear()
            eligible=[]
            for alert in queued:
                alert["alert_type"]="digest"
                if self.cfg.dry_run:
                    eligible.append(alert)
                elif self.journal.claim_price_zone(alert,now_ms):
                    eligible.append(alert)
            if eligible:
                if self.cfg.dry_run:
                    log.info("DRY_RUN price_zone_digest zones=%d",len(eligible))
                else:
                    try:
                        send_telegram(self.cfg.telegram_token,self.cfg.context_chat_id or self.cfg.telegram_chat_id,
                                      format_price_zone_digest(eligible,self.cfg.timezone))
                    except Exception as exc:
                        for alert in eligible:
                            self.journal.price_zone_delivery(alert,"uncertain")
                        log.warning("price_zone_digest_delivery_uncertain zones=%d kind=%s",
                                    len(eligible),type(exc).__name__)
                    else:
                        for alert in eligible:
                            self.journal.price_zone_delivery(alert,"sent")
                        log.info("price_zone_digest_sent zones=%d",len(eligible))
                        sent+=1
        return sent

    def deliver(self,signals,cohort,now_ms):
        cfg=self.cfg
        def record_decision(s,stamp,reason):
            if cfg.primary_strategy=='standard' and cohort=='primary':
                self.standard_decision(s,stamp,reason)
            else:
                self.journal.decision(s,cohort,stamp,reason)
        delivery_started_ms=self.decision_now()
        if cohort=='primary' and getattr(cfg,'primary_notifications_paused',False):
            for candidate in signals:
                record_decision(candidate,delivery_started_ms,'primary_paused')
            if signals:
                log.info('primary_notifications_paused skipped=%d',len(signals))
            return 0
        if cohort=='primary' and self.journal.pending_delivery():
            for candidate in signals:
                record_decision(candidate,delivery_started_ms,'delivery_uncertain')
            log.error('delivery_uncertain_primary_paused reconciliation_required=true')
            return 0
        peers=self.journal.active(cohort)
        if enhanced(cfg) and cohort=='primary':
            peers+=self.journal.active(SCORE_LOW_COHORT)
        sent=0
        # Standard signals are independent ideas, not positions in the user's
        # account. Paper outcomes must never throttle subsequent suggestions.
        advisory=cfg.primary_strategy=='standard' and cohort=='primary'
        recent=0 if advisory else self.journal.recent_count(cohort,delivery_started_ms)
        pro=enhanced(cfg) and cohort=='primary'
        for s in sorted(signals,key=lambda s:(-getattr(s,'quality_score',s.score),-s.rvol,s.symbol,s.strategy_version)):
            if not advisory and (sent+recent>=cfg.max_signals_per_run or len(peers)>=cfg.max_open_signals):
                record_decision(s,delivery_started_ms,'exposure_or_rate_limit')
                continue
            if not advisory and any(p['symbol']==s.symbol for p in peers):
                record_decision(s,delivery_started_ms,'symbol_already_active')
                continue
            minutes=(cfg.cooldown_minutes if cfg.primary_strategy=='standard'
                     else max(cfg.cooldown_minutes,240 if s.side=='SHORT' else 180))
            if cohort=='primary' and not advisory:
                if not self.storage.allowed(s.symbol,s.side,minutes):
                    record_decision(s,delivery_started_ms,'cooldown')
                    continue
            elif cohort!='primary' and not self.journal.cooldown(cohort,s,minutes,delivery_started_ms):
                record_decision(s,delivery_started_ms,'cooldown')
                continue
            if s.strategy_version=='v3' and correlated(s,peers,self.snapshots,cfg.correlation_threshold):
                record_decision(s,delivery_started_ms,'correlation')
                continue
            # Fresh quote directly before each delivery; never reuse scan book.
            quote_started=time.monotonic()
            book=self.client.get('/fapi/v1/ticker/bookTicker',symbol=s.symbol)
            quote_fetch_ms=int((time.monotonic()-quote_started)*1000)
            decision=self.decision_now()
            reason=self.prepare_at_exchange_time(s,book,decision)
            log.info("delivery_latency cohort=%s symbol=%s side=%s candle_age_ms=%d result=%s",
                     cohort,s.symbol,s.side,decision-(s.snapshot_ts+getattr(s,'timeframe_ms',60000)),reason or "ready")
            if cohort=='primary':
                research=getattr(s,'research',{}) or {}
                log.info("primary_delivery_phases symbol=%s side=%s result=%s snapshot_age_ms=%s eval_to_delivery_ms=%s quote_fetch_ms=%d quote_age_ms=%s",
                         s.symbol,s.side,reason or 'ready',
                         (research['snapshot_completed_ms']-(s.snapshot_ts+getattr(s,'timeframe_ms',60000))
                          if research.get('snapshot_completed_ms') is not None else None),
                         (decision-research['evaluation_completed_ms']
                          if research.get('evaluation_completed_ms') is not None else None),
                         quote_fetch_ms,decision-int(book['time']) if book.get('time') is not None else None)
            if reason:
                record_decision(s,decision,reason)
                continue
            if pro:
                rank(s,self.snapshots[s.symbol],self.snapshots,peers,cfg)
                log.info('standard_selected symbol=%s strategy=%s quality=%.2f regime=%s net_tp1_rr=%.3f components=%s',
                         s.symbol,s.strategy_version,s.quality_score,s.journal['regime'],s.journal['estimated_net_tp1_rr'],json.dumps(s.journal['quality_components'],sort_keys=True))
            if advisory:
                s.journal.update(advisory_only=True,notification_policy='independent-ideas-v1')
            if pro:
                low=s.quality_score<cfg.standard_min_score
                s.journal.update(notification_policy='technical-score-v1',
                    score_threshold=cfg.standard_min_score,score_group='below' if low else 'above',
                    score_decision_ms=decision)
                if low:
                    recorded=self.journal.record_score_low(s,decision)
                    record_decision(s,decision,'score_below_threshold' if recorded else 'setup_already_used')
                    if recorded:
                        peers.append(dict(symbol=s.symbol,side=s.side,journal_json=s.journal))
                        log.info('standard_score_silent symbol=%s score=%.2f threshold=%.2f',
                                 s.symbol,s.quality_score,cfg.standard_min_score)
                    continue
            if not self.journal.claim(cohort,s,decision):
                record_decision(s,decision,'setup_already_used')
                continue
            paired_stamp=decision
            if cohort=='primary' and not cfg.dry_run:
                try:
                    send_telegram(cfg.telegram_token,cfg.telegram_chat_id,format_signal(s,cfg.timezone))
                    paired_stamp=self.decision_now()
                    self.storage.mark_sent(s.symbol,s.side,signal=s,sent_at_ms=paired_stamp)
                    self.journal.delivery(cohort,s,'sent')
                except Exception:
                    # Telegram cannot guarantee idempotent delivery. An uncertain
                    # attempt is never automatically resent after restart.
                    self.journal.delivery(cohort,s,'uncertain')
                    raise
                log.info('telegram_sent symbol=%s side=%s version=%s',s.symbol,s.side,s.strategy_version)
            else:
                self.journal.add_shadow(cohort,s,decision)
                if cfg.dry_run:
                    log.info('DRY_RUN cohort=%s symbol=%s side=%s',cohort,s.symbol,s.side)
            peers.append(dict(symbol=s.symbol,side=s.side,journal_json=s.journal))
            if pro and cfg.standard_exit_shadows:
                self.journal.add_standard_shadows(s,paired_stamp)
            record_decision(s,decision,'sent' if cohort=='primary' and not cfg.dry_run else 'paper_recorded')
            sent+=1
        return sent


def main():
    logging.basicConfig(level=logging.INFO,stream=sys.stdout,format='%(asctime)s %(levelname)s %(message)s')
    cfg=Config.from_env()
    cfg.validate()
    if not cfg.v2_enabled:
        from .legacy_main import main as legacy_main
        legacy_main()
        return
    stop=threading.Event()
    for sig in (system_signal.SIGTERM,system_signal.SIGINT):
        system_signal.signal(sig,lambda *_:stop.set())
    runner=Runner(cfg)
    try:
        if not runner.journal.lock():
            raise RuntimeError('another_worker_holds_lock')
        recovered=runner.journal.recover_pro_notification_intents(int(time.time()*1000))
        if recovered:
            log.warning('pro_notification_intents_recovered count=%d',recovered)
        log.info('worker_started primary=%s shadow=%s continuous=%s symbols=%d',
                 cfg.primary_strategy,cfg.shadow_enabled,cfg.continuous,len(cfg.symbols))
        if cfg.primary_strategy=='standard':
            log.info('standard_score_filter enabled=%s min_score=%.2f silent_cohort=%s',
                     cfg.standard_enhanced,cfg.standard_min_score,SCORE_LOW_COHORT)
            log.info('standard_operating_config advisory_only=true daily_loss_gate=false portfolio_gates=false paper_cooldown=false signal_cap=false enhanced=%s regime_filter=%s primary_paused=%s pro_shadow=%s pro_v2_shadow=%s pro_tg=%s/%s illustrative_risk_pct=%.2f hold_minutes=%d daily_summary=%s report_hour=%d timezone=%s',
                     cfg.standard_enhanced,cfg.regime_filter_mode,cfg.primary_notifications_paused,cfg.standard_pro_shadow,
                     cfg.standard_pro_v2_shadow,cfg.pro_telegram_enabled,cfg.pro_telegram_cohort,
                     cfg.risk_per_trade_pct,cfg.max_hold_minutes,cfg.daily_summary_enabled,cfg.daily_summary_hour,cfg.timezone)
        failures=0
        while not stop.is_set():
            started=time.time()
            try:
                runner.tick()
                failures=0
            except RateLimited as exc:
                # A restart would erase the exchange cooldown and worsen the ban.
                failures=0
                log.warning('tick_deferred_rate_limit reason=%s',str(exc))
                if not cfg.continuous:
                    raise
            except Exception as exc:
                failures+=1
                log.error('tick_failed kind=%s consecutive=%d',type(exc).__name__,failures)
                # Never reconnect in-place: reacquire the advisory lock on restart.
                if not cfg.continuous or failures>=3:
                    raise
            if not cfg.continuous:
                break
            # A small publication allowance after each UTC minute boundary.
            delay=max(.1,(int(started//60)+1)*60+3-time.time())
            stop.wait(delay)
    finally:
        runner.close()


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        log.error('run_failed kind=%s',type(exc).__name__)
        sys.exit(1)
