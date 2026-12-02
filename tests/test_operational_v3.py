import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from scalp_sentinel.request_budget import RequestBudget, request_weight
from scalp_sentinel.depth_pilot import DepthState
from scalp_sentinel.portfolio_risk import risk_report, exposure
from scalp_sentinel.tracker import MINUTE, closed_tracking_prefix
from scalp_sentinel.journal import catch_up
from test_audit_p0_tracker import trade,bar


class OperationalV3(unittest.TestCase):
    def test_budget_atomic_concurrent_limit_and_rollover(self):
        clock=[0.]
        b=RequestBudget(20,clock=lambda:clock[0])
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes=list(pool.map(lambda _:b.admit("/fapi/v1/klines",{"limit":1000}),range(20)))
        self.assertEqual(sum(outcomes),4)
        self.assertEqual(b.snapshot()["weight_last_60s"],20)
        clock[0]=60.
        self.assertTrue(b.admit("/fapi/v1/klines",{"limit":1000}))

    def test_header_and_funding_quota_not_refunded(self):
        clock=[0.]
        b=RequestBudget(1000,clock=lambda:clock[0])
        b.observe({"X-MBX-USED-WEIGHT-1M":"999"},200,20)
        b.observe({"X-MBX-USED-WEIGHT-1M":"1"},200,10)
        self.assertFalse(b.admit("/fapi/v1/aggTrades",{}))
        clock[0]=61.
        self.assertEqual(sum(b.admit("/fapi/v1/fundingRate",{}) for _ in range(401)),400)
        self.assertFalse(b.admit("/fapi/v1/fundingInfo",{}))
        self.assertTrue(b.admit("/futures/data/openInterestHist",{}))
        clock[0]=361.
        self.assertTrue(b.admit("/fapi/v1/fundingRate",{}))
        b.set_exchange_limit([dict(rateLimitType="REQUEST_WEIGHT",interval="MINUTE",intervalNum=1,limit=800)])
        self.assertEqual(b.snapshot()["weight_limit"],600)

    def test_gap_does_not_skip_cursor_and_recovers(self):
        t=trade()
        bars=[bar(1,100,100.2,99.9,100),bar(3,100,100.2,99.9,100)]
        self.assertEqual(closed_tracking_prefix(bars,MINUTE,3*MINUTE),(bars[:1],2*MINUTE))
        c=Mock()
        c.get.return_value=bars
        mid=catch_up(t,c,4*MINUTE+2000)
        self.assertEqual(mid["last_checked_ms"],MINUTE)
        self.assertEqual(mid["journal_json"]["tracking_gap_ms"],2*MINUTE)
        c.get.return_value=[bar(2,100,100.2,99.9,100),bars[-1]]
        end=catch_up(mid,c,4*MINUTE+2000)
        self.assertEqual(end["last_checked_ms"],3*MINUTE)
        self.assertNotIn("tracking_gap_ms",end["journal_json"])

    def test_depth_bridge_pu_gap_and_staleness(self):
        d=DepthState("BTCUSDT")
        seed=dict(lastUpdateId=100,bids=[["99","1"],["98","2"]],asks=[["101","1"]])
        self.assertTrue(d.seed(seed))
        self.assertIsNone(d.quote(1000))
        def event(U,u,pu,stamp=1000,**kw):
            return dict(e="depthUpdate",s="BTCUSDT",U=U,u=u,pu=pu,E=stamp,b=kw.get("b",[]),a=kw.get("a",[]))
        self.assertFalse(d.event(event(90,99,89)))
        self.assertTrue(d.event(event(99,101,98,b=[["99","0"]])))
        self.assertEqual(d.quote(1000)["bidPrice"],"98")
        self.assertIsNone(d.quote(3001))
        self.assertTrue(d.event(event(102,103,101,1100)))
        self.assertFalse(d.event(event(104,105,999,1200)))
        self.assertIsNone(d.quote(1200))
        self.assertEqual(d.gaps,1)
        self.assertTrue(d.seed(seed))
        self.assertFalse(d.event(event(101,102,100)))
        self.assertEqual(d.gaps,2)

    def test_risk_separate_cohorts_and_unknown_correlation(self):
        a=trade();a["symbol"]="A";a["last_checked_ms"]=MINUTE
        b=trade(status="AWAITING_ENTRY");b["symbol"]="B"
        c=trade();c["status"]="TP1_HIT";c["journal_json"]["execution_paths"]=[{"phase":"TP1_HIT"},{"phase":"TP1_THEN_BREAKEVEN"}]
        self.assertEqual(exposure(c),(0,.4))
        r=risk_report({"parent":[a,b],"experiment":[c]}, {}, 2*MINUTE)
        p=r["cohorts"]["parent"]
        self.assertEqual(p["gross_unit_exposure_low"],1)
        self.assertEqual(p["gross_unit_exposure_upper"],2)
        self.assertEqual(p["unknown_pairs"],1)
        self.assertAlmostEqual(r["cohorts"]["experiment"]["gross_unit_exposure_upper"],.4)

if __name__=="__main__":
    unittest.main()
