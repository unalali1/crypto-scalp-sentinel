import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from scalp_sentinel.pro_experiments import vcp_arms,sfp_arms,sfp_direction_candidate,update_markouts,VCP_PREFIX,SFP_PREFIX
from scalp_sentinel.journal import Journal,paper_trade
from scalp_sentinel.tracker import advance_trade
from scalp_sentinel.execution_paths import VERSION,MINUTE
from test_audit_p0_tracker import bar


def signal(side="LONG",strategy="pro-vcp-v2"):
    sign=1 if side=="LONG" else -1
    return SimpleNamespace(symbol="TEST",side=side,strategy_version=strategy,setup_id="fixture",
        entry=100,stop=100-sign,tp1=100+sign,tp2=100+2*sign,atr5=1,
        checks={"btc alignment":True,"liquidity sweep":True},eligible=True,
        research={"btc_direction_reason":"aligned"},
        journal=dict(cost_model="paper-v2",entry_mode="passive_limit",reference_entry=100,
                     tick_size="0.01",fill_penetration=.01,fee_bps=5,spread_bps=2,
                     slippage_bps=2,exit_friction_bps=3,price_min=99.5,price_max=100.5,
                     entry_window_ms=600000,expires_at_ms=601000,max_hold_ms=600000,
                     tp1_r=1.0,tp2_r=2.0,tp1_fraction=.6,cost_adjusted_be=True,
                     be_stop_price=100+sign*.13,invalidate_target_before_entry=True,
                     paired_opportunity_id="pair",decision_policy_version="pro-common-quote-v1"))


class ProExperimentTests(unittest.TestCase):
    def test_six_silent_arms_preserve_parent_and_pair(self):
        s=signal(); before=copy.deepcopy(s.journal)
        arms=vcp_arms(s,1000,SimpleNamespace(pro_max_cost_r=.25))
        self.assertEqual(len(arms),6)
        self.assertEqual(s.journal,before)
        self.assertEqual(len({name for name,_ in arms}),6)
        for name,arm in arms:
            self.assertEqual(arm.journal["paired_opportunity_id"],"pair")
            self.assertEqual(arm.journal["notification_delivery"],"silent")
            self.assertEqual(arm.journal["execution_version"],VERSION)
        j=Journal()
        self.assertEqual(j.record_experiment_arms(arms,1000,0),6)
        self.assertEqual(j.record_experiment_arms(arms,1000,0),0)
        self.assertEqual(len(j.memory_trades),6)
        self.assertEqual(len(j.memory_opportunities),6)

    def test_market_delay_and_restart_both_directions(self):
        for side in ("LONG","SHORT"):
            sign=1 if side=="LONG" else -1
            arms=dict(vcp_arms(signal(side),1000,SimpleNamespace(pro_max_cost_r=.25)))
            bars=[bar(i,100,100.1,99.9,100) for i in range(1,4)]
            for delay,expected in ((30,60000),(60,120000),(120,180000)):
                with self.subTest(side=side,delay=delay):
                    t=paper_trade(arms[VCP_PREFIX+f"market-{delay}"],1000)
                    mid=advance_trade(t,bars[:1])
                    out=advance_trade(json.loads(json.dumps(mid)),bars[1:])
                    self.assertEqual(out,advance_trade(t,bars))
                    self.assertEqual(out["filled_at_ms"],expected)
                    p=out["journal_json"]
                    self.assertEqual(p["realized_proxy_delay_ms"],expected-1000)
                    self.assertFalse(p["quote_at_fill_available"])
                    self.assertAlmostEqual(out["entry_price"],100+sign*.03)
                    self.assertTrue(p["entry_friction_embedded"])
                    self.assertGreater(p["entry_friction_r"],0)
                    self.assertGreater(sign*(out["tp1_price"]-out["entry_price"]),0)

    def test_market_drift_rejection_does_not_create_fill(self):
        arm=dict(vcp_arms(signal(),1000,SimpleNamespace(pro_max_cost_r=.25)))[VCP_PREFIX+"market-30"]
        out=advance_trade(paper_trade(arm,1000),[bar(1,101,101.2,100.9,101)])
        self.assertEqual(out["status"],"NO_ENTRY")
        self.assertIsNone(out["filled_at_ms"])
        self.assertEqual(out["journal_json"]["net_r_low"],0)
        self.assertEqual(out["journal_json"]["market_proxy_rejection"],"entry_drift_or_stop")

    def test_sfp_direction_veto_only_and_missing_btc_not_bypassed(self):
        s=signal(strategy="pro-sfp-v2")
        s.checks["btc alignment"]=False
        s.eligible=False
        s.research["btc_direction_reason"]="btc_15m_opposing"
        self.assertTrue(sfp_direction_candidate(s))
        j=Journal()
        self.assertEqual(j.record_experiment_arms(sfp_arms(s,1000),1000,0),2)
        by={t["cohort"]:t for t in j.memory_trades}
        on=by[SFP_PREFIX+"direction-on"]
        self.assertEqual(on["status"],"INVALIDATED")
        self.assertEqual(on["journal_json"]["net_r_low"],0)
        self.assertEqual(by[SFP_PREFIX+"direction-off"]["status"],"AWAITING_ENTRY")
        s.research["btc_direction_reason"]="missing_btc"
        self.assertEqual(sfp_arms(s,1000),[])
        s.research["btc_direction_reason"]="btc_shock"
        self.assertEqual(sfp_arms(s,1000),[])

    def test_markout_is_independent_of_exit_and_missing_data_not_zero(self):
        t=paper_trade(signal(),1000)
        t.update(status="STOPPED",entry_price=100,filled_at_ms=MINUTE)
        p=t["journal_json"]
        p.update(markout_state="pending",execution_paths=[{"filled":MINUTE}])
        client=Mock()
        client.get.return_value=[]
        update_markouts(t,client,18*MINUTE)
        self.assertEqual(p["markout_state"],"pending")
        self.assertNotIn("markout_r",p)
        client.get.return_value=[bar(i,100,102,99,101) for i in range(2,17)]
        update_markouts(t,client,18*MINUTE)
        self.assertEqual(p["markout_state"],"complete")
        self.assertEqual(p["markout_r"],{"1":1,"5":1,"15":1})

    def test_overlapping_liquidity_pools_are_not_summed_as_independent_ideas(self):
        from scalp_sentinel.forward_report import experiment_diagnostics
        s=signal(strategy="pro-sfp-v2")
        s.journal.update(local_5m_swept=True,swept_pools=["PDL","1h_pivot","PDL"])
        j=Journal()
        j.record_experiment_arms(sfp_arms(s,1000),1000,0)
        rows=experiment_diagnostics(j.memory_trades)
        self.assertEqual(len(rows),8)
        self.assertEqual(sum(r["ideas"] for r in rows if r["pool"]=="ALL"),2)
        self.assertEqual({r["pool"] for r in rows},{"ALL","PDL","1h_pivot","local_5m"})
        self.assertTrue(all(r["complete_case_mean_low_r"] is None for r in rows))

    def test_fixed_stop_exit_is_distinct(self):
        s=dict(vcp_arms(signal(),1000,SimpleNamespace(pro_max_cost_r=.25)))[VCP_PREFIX+"exit-fixed-stop"]
        t=paper_trade(s,1000)
        t.update(status="OPEN",filled_at_ms=MINUTE,last_checked_ms=MINUTE)
        out=advance_trade(t,[bar(2,100.5,101.2,100.2,101.1),bar(3,98,98.5,97.9,98)])
        self.assertEqual(out["status"],"TP1_THEN_STOP")


if __name__=="__main__":
    unittest.main()
