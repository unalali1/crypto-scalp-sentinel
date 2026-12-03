"""Real PostgreSQL isolation, restart and at-most-once notification regression."""
import os
import copy
import uuid
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import psycopg
from psycopg import sql
from urllib.parse import urlencode
from scalp_sentinel.storage import Cooldowns
from scalp_sentinel.journal import Journal, SCORE_LOW_COHORT
from scalp_sentinel.main import Runner
from scalp_sentinel.forward_report import maintain_reports, read_window, read_score_study
from scalp_sentinel.execution import prepare
from test_standard_forward import settings, signal, snap, NOW
from test_score_filter import force_score


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'),'requires isolated CI PostgreSQL')
class PostgresForward(unittest.TestCase):
    def setUp(self):
        self.admin=psycopg.connect(os.environ['TEST_DATABASE_URL'],autocommit=True)
        self.schema='test_scalp_'+uuid.uuid4().hex
        self.admin.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        self.dsn=os.environ['TEST_DATABASE_URL']+'?'+urlencode({'options':'-csearch_path='+self.schema})
        self.resources=[]

    def tearDown(self):
        for resource in self.resources:
            resource.close()
        self.admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(self.schema)))
        self.admin.close()

    def storage(self):
        c=Cooldowns(self.dsn,False); self.resources.append(c)
        return c

    def test_schema_repeated_restart_claims_outcomes_cooldown_and_lock(self):
        c=self.storage(); j=Journal(c.conn)
        self.assertTrue(j.lock())
        s=signal(); prepare(s,snap()['book'],NOW,settings())
        self.assertTrue(j.claim('primary',s,NOW))
        self.assertTrue(j.pending_delivery())
        with patch('scalp_sentinel.storage.time.time',return_value=NOW/1000):
            c.mark_sent(s.symbol,s.side,s)
        self.assertFalse(j.pending_delivery())
        j.record_standard_scan(NOW,dict(symbols=1,eligible=1,assessed=1,delivered=1,failed=0,decisions=[],reasons={}))
        # Reproduce the production legacy key with an existing outcome. The
        # next connection must migrate it without losing history or claims.
        c.conn.execute('ALTER TABLE scalp_signal_outcomes DROP CONSTRAINT scalp_outcomes_setup_key')
        c.conn.execute('ALTER TABLE scalp_signal_outcomes ADD CONSTRAINT scalp_signal_outcomes_symbol_side_signal_ts_key UNIQUE(symbol,side,signal_ts)')
        c.conn.commit()
        c2=self.storage(); j2=Journal(c2.conn)
        self.assertFalse(j2.lock())
        self.assertFalse(j2.claim('primary',s,NOW))
        self.assertEqual(j2.active('primary')[0]['journal_json']['risk_pct'],.35)
        with patch('scalp_sentinel.storage.time.time',return_value=NOW/1000):
            self.assertFalse(c2.allowed(s.symbol,s.side,90))
        self.assertEqual(read_window(c2.conn,NOW-1,NOW+1)['sent'],1)
        j2.prune(NOW,30)  # real parameterized LIKE and additive schemas
        c.close(); self.resources.remove(c)
        self.assertTrue(j2.lock())

    def test_daily_digest_once_across_restart_and_uncertain_send(self):
        c=self.storage(); j=Journal(c.conn)
        cfg=settings(daily_summary_enabled=True)
        day=1794391200000  # 2026-11-11 18:00 Beijing
        r=SimpleNamespace(journal=j,cfg=cfg,last_report=None,last_prune=None)
        with patch('scalp_sentinel.forward_report.send_telegram',side_effect=RuntimeError('uncertain')) as send:
            maintain_reports(r,day)
            c2=self.storage()
            r2=SimpleNamespace(journal=Journal(c2.conn),cfg=cfg,last_report=None,last_prune=None)
            maintain_reports(r2,day+60000)
            self.assertEqual(send.call_count,1)
        row=c2.conn.execute('SELECT delivery FROM scalp_daily_reports').fetchone()
        self.assertEqual(row[0],'uncertain')
        c2.conn.commit()

    def test_independent_ideas_persist_after_losses_open_peer_and_restart(self):
        cfg=settings(database_url=self.dsn,dry_run=False,telegram_token='test',telegram_chat_id='test',
                     max_open_signals=1,max_signals_per_run=1,standard_exit_shadows=False)
        client=SimpleNamespace(get=lambda *_a,**_kw:snap()['book'])
        r=Runner(cfg,client); self.resources.append(r)
        r.snapshots={'TEST':snap()}
        loss=signal(symbol='OLD'); prepare(loss,snap()['book'],NOW,settings())
        r.storage.mark_sent(loss.symbol,loss.side,loss,sent_at_ms=NOW-600000)
        r.storage.conn.execute("""UPDATE scalp_signal_outcomes SET status='STOPPED',finished_at_ms=%s,
            journal_json=journal_json || '{"net_r_low":-20,"costs_complete":true}'::jsonb
            WHERE symbol='OLD'""",(NOW-1000,))
        r.storage.conn.commit()
        first=signal(); second=signal()
        second.strategy_version='breakout-retest'
        second.setup_id=second.setup_id.replace('ema-pullback','breakout-retest')
        with patch('scalp_sentinel.main.send_telegram') as send:
            with patch('scalp_sentinel.main.time.time',return_value=NOW/1000):
                self.assertEqual(r.deliver([copy.deepcopy(first)],'primary',NOW),1)
            r2=Runner(cfg,client); self.resources.append(r2)
            r2.snapshots={'TEST':snap()}
            with patch('scalp_sentinel.main.time.time',return_value=(NOW+1000)/1000):
                self.assertEqual(r2.deliver([copy.deepcopy(first),second],'primary',NOW+1000),1)
            self.assertEqual(send.call_count,2)
        rows=r2.storage.conn.execute("SELECT journal_json->>'setup_id',status FROM scalp_signal_outcomes WHERE symbol='TEST'").fetchall()
        r2.storage.conn.commit()
        self.assertEqual({row[0] for row in rows},{first.setup_id,second.setup_id})
        self.assertTrue(all(row[1]=='AWAITING_ENTRY' for row in rows))
        self.assertEqual(read_window(r2.storage.conn,NOW-1,NOW+1001)['sent'],2)

    def test_uncertain_primary_delivery_never_retried_after_restart(self):
        cfg=settings(database_url=self.dsn,dry_run=False,telegram_token='test',telegram_chat_id='test',
                     standard_exit_shadows=False)
        class Client:
            def get(self,*args,**kwargs):return snap()['book']
        r=Runner(cfg,Client()); self.resources.append(r)
        r.snapshots={'TEST':snap()}
        with patch('scalp_sentinel.main.time.time',return_value=NOW/1000),patch('scalp_sentinel.main.send_telegram',side_effect=RuntimeError('uncertain')) as send:
            with self.assertRaises(RuntimeError):r.deliver([signal()],'primary',NOW)
            r2=Runner(cfg,Client()); self.resources.append(r2)
            r2.snapshots={'TEST':snap()}
            self.assertEqual(r2.deliver([signal()],'primary',NOW),0)
            self.assertEqual(send.call_count,1)

    def test_low_score_is_silent_durable_and_never_promoted_on_retry(self):
        cfg=settings(database_url=self.dsn,dry_run=False,telegram_token='test',telegram_chat_id='test',
                     standard_min_score=60,standard_exit_shadows=False)
        client=SimpleNamespace(get=lambda *_a,**_kw:snap()['book'])
        r=Runner(cfg,client); self.resources.append(r); r.snapshots={'TEST':snap()}
        with patch('scalp_sentinel.main.time.time',return_value=NOW/1000), \
             patch('scalp_sentinel.main.rank',side_effect=force_score(59.99)), \
             patch('scalp_sentinel.main.send_telegram') as send:
            self.assertEqual(r.deliver([signal()],'primary',NOW),0)
            send.assert_not_called()
        r2=Runner(cfg,client); self.resources.append(r2); r2.snapshots={'TEST':snap()}
        self.assertFalse(r2.journal.pending_delivery())
        self.assertEqual(len(r2.journal.active(SCORE_LOW_COHORT)),1)

        with patch('scalp_sentinel.main.time.time',return_value=NOW/1000), \
             patch('scalp_sentinel.main.rank',side_effect=force_score(60)), \
             patch('scalp_sentinel.main.send_telegram') as send:
            self.assertEqual(r2.deliver([signal()],'primary',NOW),0)
            fresh=signal(symbol='NEW'); r2.snapshots['NEW']=snap()
            self.assertEqual(r2.deliver([fresh],'primary',NOW),1)
            self.assertEqual(send.call_count,1)
        report=read_window(r2.storage.conn,NOW-1,NOW+1)
        self.assertEqual(report['sent'],1)
        self.assertEqual(report['score_comparison']['groups']['below']['signals'],1)
        self.assertEqual(report['score_comparison']['groups']['above']['signals'],1)
        self.assertEqual(report['paired_shadows'],[])
        study=read_score_study(r2.storage.conn,NOW+1)
        self.assertFalse(study['review_ready'])
        # Historical silent experiments are retained after ordinary shadow pruning.
        r2.storage.conn.execute("UPDATE scalp_shadow_outcomes SET status='NO_ENTRY', trade=trade || %s::jsonb WHERE cohort=%s",('{"status":"NO_ENTRY","journal_json":{"costs_complete":true}}',SCORE_LOW_COHORT))
        r2.storage.conn.commit()
        r2.journal.prune(NOW+31*86400000,30)
        count=r2.storage.conn.execute('SELECT count(*) FROM scalp_shadow_outcomes WHERE cohort=%s',(SCORE_LOW_COHORT,)).fetchone()[0]
        r2.storage.conn.commit()
        self.assertEqual(count,1)

    def test_shadow_tracking_rotates_over_page_boundary_and_reuses_history(self):
        import json
        from unittest.mock import Mock
        from test_audit_p0_tracker import trade,bar
        from scalp_sentinel.tracker import MINUTE
        c=self.storage(); j=Journal(c.conn)
        for i in range(201):
            t=trade()
            t["symbol"]="B" if i==200 else "A"
            t["journal_json"]["costs_complete"]=True
            c.conn.execute("""INSERT INTO scalp_shadow_outcomes
                (cohort,setup_id,trade,status,sent_at_ms)
                VALUES ('fixture',%s,%s::jsonb,'OPEN',0)""",(f"{i:03}",json.dumps(t)))
        c.conn.commit()
        client=Mock()
        client.get.return_value=[bar(1,100,100.2,99.9,100),bar(2,100,100.2,99.9,100)]
        now=3*MINUTE+2000
        j.track_shadows(client,now,budget_seconds=40)
        self.assertEqual(client.get.call_count,1)
        self.assertEqual(c.conn.execute("SELECT count(*) FROM scalp_shadow_outcomes WHERE tracking_attempt_ms=%s",(now,)).fetchone()[0],200)
        c.conn.commit()
        c2=self.storage(); j2=Journal(c2.conn)
        j2.track_shadows(client,now+1,budget_seconds=40)
        self.assertEqual(client.get.call_count,2)
        self.assertEqual(c2.conn.execute("SELECT tracking_attempt_ms FROM scalp_shadow_outcomes WHERE setup_id='200'").fetchone()[0],now+1)
        c2.conn.commit()

    def test_htf_zone_rearm_persists_across_restart_and_ignores_old_observation(self):
        from scalp_sentinel.confluence import observable_zones
        from scalp_sentinel.forward_report import confluence_diagnostics
        c=self.storage(); j=Journal(c.conn)
        zone=dict(alert_id="TEST:4h:LONG:1",symbol="TEST",timeframe="4h",side="LONG",
                  zone_low=99,zone_high=101,atr=2,indicators=["RSI","MACD"],
                  confirmation_ms=NOW-1000,context_version="closed-pivot-v2")
        z=observable_zones([zone])[0]
        alert=dict(z,price=100,distance=0,distance_pct=0,alert_type="htf-proximity",
                   structural_sources=["4H Fib 0.618"])
        j.observe_price_zones("TEST",[z],100,NOW)
        self.assertTrue(j.claim_price_zone(alert,NOW))
        j.price_zone_delivery(alert,"sent")
        c2=self.storage(); j2=Journal(c2.conn)
        j2.observe_price_zones("TEST",[z],102,NOW+31*60000)
        self.assertFalse(j2.claim_price_zone(dict(alert),NOW+31*60000))
        j2.observe_price_zones("TEST",[z],105,NOW+30*60000) # older sample
        self.assertFalse(j2.claim_price_zone(dict(alert),NOW+32*60000))
        j2.observe_price_zones("TEST",[z],105,NOW+33*60000)
        j2.observe_price_zones("TEST",[z],100,NOW+34*60000)
        second=dict(alert)
        self.assertTrue(j2.claim_price_zone(second,NOW+34*60000))
        j2.price_zone_delivery(second,"sent")
        report=confluence_diagnostics(c2.conn,NOW,NOW+35*60000)
        self.assertEqual(report["cumulative_state"]["rearms"],1)
        self.assertEqual(report["cumulative_state"]["observations"],4)
        self.assertEqual(report["groups"][0]["alerts"],2)
        self.assertEqual(report["groups"][0]["structural_overlap"],2)
        c2.conn.commit()

    def test_experiment_group_atomic_rollback_and_idempotency(self):
        from scalp_sentinel.pro_experiments import vcp_arms,VCP_PREFIX
        from test_pro_experiments import signal as experiment_signal
        c=self.storage(); j=Journal(c.conn)
        arms=vcp_arms(experiment_signal(),NOW,SimpleNamespace(pro_max_cost_r=.25))
        c.conn.execute("ALTER TABLE scalp_shadow_outcomes ADD CONSTRAINT reject_exp CHECK (cohort<>'standard-pro-v2-exp-vcp-market-60')")
        c.conn.commit()
        with self.assertRaises(psycopg.errors.CheckViolation):
            j.record_experiment_arms(arms,NOW,NOW)
        self.assertEqual(c.conn.execute("SELECT count(*) FROM scalp_shadow_outcomes").fetchone()[0],0)
        self.assertEqual(c.conn.execute("SELECT count(*) FROM scalp_opportunity_events").fetchone()[0],0)
        c.conn.execute("ALTER TABLE scalp_shadow_outcomes DROP CONSTRAINT reject_exp")
        c.conn.commit()
        self.assertEqual(j.record_experiment_arms(arms,NOW,NOW),6)
        c2=self.storage(); j2=Journal(c2.conn)
        self.assertEqual(j2.record_experiment_arms(arms,NOW+1000,NOW),0)
        rows=c2.conn.execute("SELECT cohort,trade FROM scalp_shadow_outcomes").fetchall()
        self.assertEqual(len(rows),6)
        self.assertTrue(all(t["sent_at_ms"]==NOW and t["journal_json"]["notification_delivery"]=="silent" for _,t in rows))
        self.assertEqual(c2.conn.execute("SELECT count(*) FROM scalp_opportunity_events").fetchone()[0],6)
        c2.conn.commit()

    def test_cohort_study_reads_outcome_and_ledger_in_read_only_transaction(self):
        from scalp_sentinel.cohort_study import read_study_inputs
        from test_cohort_study import plan, START, HORIZON, VERSIONS
        c=self.storage(); j=Journal(c.conn)
        sig=signal(); prepare(sig,snap()['book'],NOW,settings())
        sig.journal.update(VERSIONS,paired_opportunity_id="paired-fixture")
        self.assertTrue(j.record_pro_idea("A",sig,START,False))
        reader=psycopg.connect(self.dsn)
        try:
            reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            self.assertEqual(reader.execute("SHOW transaction_read_only").fetchone()[0],"on")
            trades,events=read_study_inputs(reader,plan())
            self.assertEqual(len(trades),1)
            self.assertEqual(len(events),1)
            self.assertEqual(trades[0]["journal_json"]["paired_opportunity_id"],"paired-fixture")
            self.assertEqual(events[0]["details"]["paired_opportunity_id"],"paired-fixture")
        finally:
            reader.close()

    def test_opportunity_ledger_preserves_distinct_strategies_and_stages(self):
        c=self.storage(); j=Journal(c.conn)
        a=signal(); b=copy.deepcopy(a)
        b.strategy_version="breakout-retest"
        b.setup_id=a.setup_id+":different"
        for sig in (a,b):
            prepare(sig,snap()['book'],NOW,settings())
            j.opportunity("standard-pro-v2",sig.symbol,NOW,"assessment","eligible",sig,NOW)
            j.opportunity("standard-pro-v2",sig.symbol,NOW,"execution","executable",sig,NOW+1)
        j.opportunity("standard-pro-v2",a.symbol,NOW,"assessment","retry_must_not_overwrite",a,NOW+2)
        j.opportunity("standard-pro-v2","MISSING",NOW,"prefilter","missing_snapshot")
        self.assertTrue(j.record_pro_idea("standard-pro-v2",a,NOW,False,scan_ms=NOW))
        self.assertFalse(j.record_pro_idea("standard-pro-v2",a,NOW,False,scan_ms=NOW))
        records=c.conn.execute("SELECT opportunity_id,stage,reason,side FROM scalp_opportunity_events ORDER BY opportunity_id,stage").fetchall()
        self.assertEqual(len(records),6)
        self.assertEqual(sum(r[1]=="assessment" and r[2]=="eligible" for r in records),2)
        self.assertEqual(sum(r[1]=="recorded" for r in records),1)
        self.assertEqual([r[3] for r in records if r[1]=="prefilter"],[None])
        c.conn.commit()

    def test_pro_claim_outcome_intent_roll_back_together(self):
        c=self.storage(); j=Journal(c.conn)
        s=signal(); prepare(s,snap()['book'],NOW,settings())
        cohort="standard-pro-v2"
        c.conn.execute("ALTER TABLE scalp_shadow_outcomes ADD CONSTRAINT reject_pro_test CHECK (cohort<>'standard-pro-v2')")
        c.conn.commit()
        with self.assertRaises(psycopg.errors.CheckViolation):
            j.record_pro_idea(cohort,s,NOW,notify=True)
        self.assertEqual(c.conn.execute("SELECT count(*) FROM scalp_setup_claims WHERE cohort=%s",(cohort,)).fetchone()[0],0)
        self.assertEqual(c.conn.execute("SELECT count(*) FROM scalp_shadow_outcomes WHERE cohort=%s",(cohort,)).fetchone()[0],0)
        self.assertEqual(c.conn.execute("SELECT count(*) FROM scalp_opportunity_events WHERE cohort=%s",(cohort,)).fetchone()[0],0)
        c.conn.execute("ALTER TABLE scalp_shadow_outcomes DROP CONSTRAINT reject_pro_test")
        c.conn.commit()
        self.assertTrue(j.record_pro_idea(cohort,s,NOW,notify=True))
        c2=self.storage(); j2=Journal(c2.conn)
        self.assertFalse(j2.record_pro_idea(cohort,s,NOW,notify=True))
        self.assertTrue(j2.pro_notification_transition(cohort,s,"attempting",NOW+1000))
        self.assertFalse(j.pro_notification_transition(cohort,s,"attempting",NOW+2000))
        self.assertTrue(j2.pro_notification_transition(cohort,s,"uncertain",NOW+16000))
        self.assertFalse(j.pro_notification_transition(cohort,s,"sent",NOW+17000))
        t=j.active(cohort)[0]
        self.assertEqual(t["journal_json"]["notification_delivery"],"uncertain")
        self.assertNotIn("telegram_ack_ms",t["journal_json"])
        self.assertEqual(t["sent_at_ms"],NOW)

    def test_pro_notification_restart_preserves_paper_and_never_resends(self):
        c=self.storage(); j=Journal(c.conn)
        self.assertTrue(j.lock())
        cohort="standard-pro-v2"
        queued=signal(symbol="QUEUED"); prepare(queued,snap()['book'],NOW,settings())
        attempting=signal(symbol="ATTEMPT"); prepare(attempting,snap()['book'],NOW,settings())
        self.assertTrue(j.record_pro_idea(cohort,queued,NOW,notify=True))
        self.assertTrue(j.record_pro_idea(cohort,attempting,NOW,notify=True))
        self.assertTrue(j.pro_notification_transition(cohort,attempting,"attempting",NOW+1000))
        c.close(); self.resources.remove(c)
        c2=self.storage(); j2=Journal(c2.conn)
        self.assertTrue(j2.lock())
        self.assertEqual(j2.recover_pro_notification_intents(NOW+2000),2)
        self.assertEqual(j2.recover_pro_notification_intents(NOW+3000),0)
        rows={t["symbol"]:t["journal_json"] for t in j2.active(cohort)}
        self.assertEqual(rows["QUEUED"]["notification_delivery"],"failed")
        self.assertEqual(rows["ATTEMPT"]["notification_delivery"],"uncertain")
        self.assertNotIn("telegram_ack_ms",rows["ATTEMPT"])
        self.assertFalse(j2.pro_notification_transition(cohort,attempting,"attempting",NOW+4000))
        self.assertFalse(j2.record_pro_idea(cohort,queued,NOW,notify=True))

    def test_concurrent_pro_recording_and_ack(self):
        from concurrent.futures import ThreadPoolExecutor
        c1=self.storage(); j1=Journal(c1.conn)
        c2=self.storage(); j2=Journal(c2.conn)
        s=signal(); prepare(s,snap()['book'],NOW,settings())
        cohort="standard-pro-v2"
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(j.record_pro_idea,cohort,s,NOW,True) for j in (j1,j2)]
            self.assertEqual(sorted(f.result(timeout=10) for f in futures),[False,True])
        self.assertTrue(j1.pro_notification_transition(cohort,s,"attempting",NOW+1000))
        self.assertTrue(j2.pro_notification_transition(cohort,s,"sent",NOW+3000))
        rows=j1.active(cohort)
        self.assertEqual(len(rows),1)
        p=rows[0]["journal_json"]
        self.assertEqual(p["telegram_ack_ms"],NOW+3000)
        self.assertEqual(p["manual_latency_origin_ms"],NOW+3000)
        self.assertEqual(p["paired_latency_origin_ms"],NOW)
        self.assertEqual(p["notification_delivery"],"sent")

    def test_silent_record_failure_rolls_back_setup_claim(self):
        c=self.storage(); j=Journal(c.conn)
        s=signal(); prepare(s,snap()['book'],NOW,settings())
        c.conn.execute("ALTER TABLE scalp_shadow_outcomes ADD CONSTRAINT reject_silent_test CHECK (cohort<>'standard-score-v1-low')")
        c.conn.commit()
        with self.assertRaises(psycopg.errors.CheckViolation):
            j.record_score_low(s,NOW)
        self.assertFalse(j.pending_delivery())
        c.conn.execute('ALTER TABLE scalp_shadow_outcomes DROP CONSTRAINT reject_silent_test')
        c.conn.commit()
        self.assertTrue(j.record_score_low(s,NOW))
        self.assertFalse(j.record_score_low(s,NOW))

    def test_prune_preserves_uncertain_pro_claims_and_prunes_non_recorded_opportunities(self):
        # F-04: prune() must NEVER delete reserved/queued/attempting/uncertain claims for ANY
        # cohort, must prune old sent/silent/failed/filtered claims, and must prune old
        # non-recorded opportunity events while preserving stage='recorded' rows.
        c = self.storage(); j = Journal(c.conn)
        old_ms = NOW - 40 * 86_400_000
        for delivery in ("reserved", "queued", "attempting", "uncertain", "sent", "silent", "failed", "filtered"):
            c.conn.execute("""INSERT INTO scalp_setup_claims (cohort, setup_id, symbol, claimed_ms, delivery)
                VALUES ('standard-pro-v2', %s, 'BTCUSDT', %s, %s)""",
                (f"setup-{delivery}", old_ms, delivery))
        for stage in ("prefilter", "assessment", "execution", "selection", "recorded"):
            c.conn.execute("""INSERT INTO scalp_opportunity_events
                (cohort, opportunity_id, scan_ms, stage, symbol, side, strategy, observed_ms, reason, details)
                VALUES ('standard-pro-v2', %s, %s, %s, 'BTCUSDT', 'LONG', 'pro-sfp-v2', %s, 'test', '{}'::jsonb)""",
                (f"opp-{stage}", old_ms, stage, old_ms))
        c.conn.commit()
        j.prune(NOW, 30)
        remaining_claims = {
            r[0] for r in c.conn.execute("SELECT delivery FROM scalp_setup_claims").fetchall()
        }
        remaining_stages = {
            r[0] for r in c.conn.execute("SELECT stage FROM scalp_opportunity_events").fetchall()
        }
        c.conn.commit()
        self.assertEqual(remaining_claims, {"reserved", "queued", "attempting", "uncertain"})
        self.assertEqual(remaining_stages, {"recorded"})

    def test_settle_primary_rotates_past_50_permanently_pending_rows(self):
        # F-09: 50 permanently pending rows must not starve row #51 in settle_primary.
        import json
        from unittest.mock import Mock
        c = self.storage(); j = Journal(c.conn)
        for i in range(51):
            sym = "TARGET" if i == 50 else f"STUCK{i:02d}"
            # Row 50 is sub-hour (no missing schedule) and settles; rows 0..49 cross UTC hour
            # boundary with no schedule so they stay permanently pending.
            sent = 60_000 if i == 50 else 0
            finished = 120_000 if i == 50 else 3_660_000
            journal_data = dict(
                cost_model="paper-v2", fee_bps=5, exit_friction_bps=3, tp1_fraction=0.5,
                gross_r_low=-1.0, gross_r_high=-1.0, execution_cost_r=0.1, execution_cost_r_low=0.1,
                net_r_low=-1.1, net_r_high=-1.1, costs_complete=False,
            )
            c.conn.execute("""INSERT INTO scalp_signal_outcomes
                (symbol, side, signal_ts, sent_at_ms, entry_price, stop_price, tp1_price, tp2_price,
                 score, checks_json, rvol, cvd, oi_change_pct, status, filled_at_ms, last_checked_ms,
                 finished_at_ms, strategy_version, journal_json)
                VALUES (%s,'LONG',%s,%s,100,99,101,102,6,'{}'::jsonb,1.5,0,0,'STOPPED',%s,%s,%s,'ema-pullback',%s::jsonb)""",
                (sym, i, sent + i, sent, finished, finished, json.dumps(journal_data)))
        c.conn.commit()
        client = Mock()
        client.get.return_value = []
        # First pass hits rows 0..49 (oldest sent_at_ms), stamps tracking_attempt_ms=now1.
        now1 = 5_000_000
        j.settle_primary(client, now1)
        still_pending = c.conn.execute(
            "SELECT journal_json->>'costs_complete' FROM scalp_signal_outcomes WHERE symbol='TARGET'"
        ).fetchone()[0]
        self.assertEqual(still_pending, "false")
        # Second pass rotates past the 50 stamped rows and settles TARGET!
        j.settle_primary(client, now1 + 60_000)
        settled = c.conn.execute(
            "SELECT journal_json->>'costs_complete' FROM scalp_signal_outcomes WHERE symbol='TARGET'"
        ).fetchone()[0]
        c.conn.commit()
        self.assertEqual(settled, "true")

    def test_track_shadows_small_budget_still_processes_rows(self):
        # F-09: track_shadows with budget_seconds <= 10 must use reserve min(10, budget*0.25).
        import json
        from unittest.mock import Mock
        from test_audit_p0_tracker import trade, bar
        from scalp_sentinel.tracker import MINUTE
        c = self.storage(); j = Journal(c.conn)
        t = trade()
        t["journal_json"]["costs_complete"] = True
        c.conn.execute("""INSERT INTO scalp_shadow_outcomes
            (cohort, setup_id, trade, status, sent_at_ms)
            VALUES ('fixture', 'small-budget', %s::jsonb, 'OPEN', 0)""", (json.dumps(t),))
        c.conn.commit()
        client = Mock()
        client.get.return_value = [bar(1, 100, 100.2, 99.9, 100)]
        j.track_shadows(client, 2 * MINUTE + 2000, budget_seconds=5)
        self.assertEqual(client.get.call_count, 1)
        attempt = c.conn.execute(
            "SELECT tracking_attempt_ms FROM scalp_shadow_outcomes WHERE setup_id='small-budget'"
        ).fetchone()[0]
        c.conn.commit()
        self.assertEqual(attempt, 2 * MINUTE + 2000)

    def test_concurrent_access_share_lock_with_idempotent_zero_ddl_and_verify(self):
        # F-05: Once migrated, init_db, Journal, Cooldowns, and verify_database must execute
        # ZERO ACCESS EXCLUSIVE DDL and complete immediately while a concurrent reader holds
        # ACCESS SHARE locks on every core table and view.
        import time
        from scalp_sentinel.tracker import init_db, run_ddl_with_retry
        from scalp_sentinel.verify import verify_database

        c = self.storage(); Journal(c.conn)
        # Hold an open read transaction (ACCESS SHARE) on all core tables & view.
        holder = psycopg.connect(self.dsn)
        self.resources.append(holder)
        for rel in ("scalp_signal_cooldowns", "scalp_signal_outcomes", "scalp_signal_performance",
                    "scalp_shadow_outcomes", "scalp_price_zone_alerts", "scalp_price_zone_state"):
            holder.execute(f"SELECT 1 FROM {rel} LIMIT 0")
        # Now run init_db, Journal, Cooldowns, and verify_database concurrently!
        started = time.monotonic()
        c2 = self.storage()
        executed = init_db(c2.conn)
        self.assertEqual(executed, 0)
        Journal(c2.conn)
        verify_database(self.dsn)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.5)
        # Verify lock_timeout bounds real conflicting DDL instead of hanging forever.
        with self.assertRaises(psycopg.errors.LockNotAvailable):
            run_ddl_with_retry(
                c2.conn,
                ["ALTER TABLE scalp_signal_outcomes ADD COLUMN IF NOT EXISTS temp_lock_test INTEGER"],
                max_attempts=1,
                lock_timeout_ms=150,
                statement_timeout_ms=1000,
            )
        holder.rollback()

    def test_claim_price_zone_does_not_regress_newer_updated_ms(self):
        # F-16: claim_price_zone upsert guard prevents older updated_ms from overwriting newer state.
        from scalp_sentinel.confluence import observable_zones
        c = self.storage(); j = Journal(c.conn)
        zone = dict(alert_id="TEST:4h:LONG:1", symbol="TEST", timeframe="4h", side="LONG",
                    zone_low=99, zone_high=101, atr=2, indicators=["RSI", "MACD"],
                    confirmation_ms=NOW - 1000, context_version="closed-pivot-v2")
        z = observable_zones([zone])[0]
        j.observe_price_zones("TEST", [z], 100, NOW + 60_000)
        stale_alert = dict(z, price=100, distance=0, distance_pct=0, alert_type="htf-proximity")
        self.assertTrue(j.claim_price_zone(stale_alert, NOW))
        row = c.conn.execute(
            "SELECT armed, updated_ms FROM scalp_price_zone_state WHERE symbol='TEST' AND zone_key=%s",
            (z["zone_id"],),
        ).fetchone()
        c.conn.commit()
        self.assertEqual(row[1], NOW + 60_000)
