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

    def test_nested_deadline_never_extends_parent_and_restores_after_failure(self):
        from scalp_sentinel.binance_client import BinanceClient,BinanceError
        import time
        client=BinanceClient("https://unused.invalid")
        past=time.monotonic()-1
        with client.deadline_scope(past):
            with client.deadline_scope(time.monotonic()+100):
                with self.assertRaisesRegex(BinanceError,"scan_deadline"):
                    client.get("/fapi/v1/time")
            self.assertEqual(client._local.deadline,past)
        self.assertEqual(client._local.deadline,float("inf"))

    def test_complete_pages_reused_but_gaps_retried(self):
        from scalp_sentinel.tracker import TrackingHistory
        c=Mock()
        c.get.side_effect=[[],[bar(1,100,100.2,99.9,100)]]
        h=TrackingHistory(c)
        self.assertEqual(h.get("TEST",MINUTE,MINUTE),([],MINUTE))
        self.assertIsNone(h.get("TEST",MINUTE,MINUTE)[1])
        self.assertIsNone(h.get("TEST",MINUTE,MINUTE)[1])
        self.assertEqual(h.hits,1)
        self.assertEqual(c.get.call_count,2)
        self.assertEqual(c.get.call_args.kwargs["limit"],1)

    def test_rate_limit_retains_server_retry_after_and_book_header_ignored(self):
        from scalp_sentinel.binance_client import BinanceClient, RateLimited
        client=BinanceClient("https://unused.invalid")
        reply=Mock(status_code=200,headers={"X-MBX-USED-WEIGHT-1M":"999999"})
        reply.json.return_value={"bidPrice":"100"}
        session=Mock()
        session.get.return_value=reply
        with patch.object(client,"_session",return_value=session):
            client.get("/fapi/v1/ticker/bookTicker",symbol="TEST")
            self.assertIsNone(client.budget.snapshot()["server_header_weight"])
            reply.status_code=418
            reply.headers={"Retry-After":"7200"}
            with self.assertRaises(RateLimited):
                client.get("/fapi/v1/time")
            self.assertGreater(client._blocked_until,0)
            import time
            self.assertGreater(client._blocked_until-time.monotonic(),7199)
            with self.assertRaises(RateLimited):
                client.get("/fapi/v1/time")
            self.assertEqual(session.get.call_count,2)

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

    def test_stale_higher_shared_ip_header_cannot_refund_inflight_reservations(self):
        # F-06: an earlier slow request returning a slightly higher server header
        # must never wipe out concurrently in-flight local reservations.
        clock = [0.0]
        b = RequestBudget(1000, clock=lambda: clock[0])
        b.observe({"X-MBX-USED-WEIGHT-1M": "800"}, 200, 10)
        clock[0] = 1.0
        slow_tok = b.acquire("/fapi/v1/klines", {"limit": 100})  # weight 2
        self.assertIsNotNone(slow_tok)
        clock[0] = 2.0
        # Reserve 150 weight in-flight while slow_tok is still pending.
        inflight_tokens = [b.acquire("/fapi/v1/aggTrades", {}) for _ in range(7)]  # 140 weight
        self.assertTrue(all(tok is not None for tok in inflight_tokens))
        self.assertEqual(b.snapshot()["inflight_weight"], 142)
        clock[0] = 3.0
        # Slow request finishes with slightly higher shared-IP header (850 > 800).
        # Effective must be 850 + 140 = 990, NOT 850 + 0!
        b.observe({"X-MBX-USED-WEIGHT-1M": "850"}, 200, 2000, token=slow_tok)
        b.release(slow_tok)
        self.assertEqual(b.snapshot()["inflight_weight"], 140)
        self.assertFalse(b.admit("/fapi/v1/aggTrades", {}))  # 990 + 20 > 1000 -> rejected!
        # Also verify direct admit() without acquire/release is never refunded by stale higher header.
        b2 = RequestBudget(1000, clock=lambda: clock[0])
        b2.observe({"X-MBX-USED-WEIGHT-1M": "800"}, 200, 10)
        clock[0] = 4.0
        for _ in range(7):
            self.assertTrue(b2.admit("/fapi/v1/aggTrades", {}))  # +140 -> effective 940
        clock[0] = 5.0
        b2.observe({"X-MBX-USED-WEIGHT-1M": "850"}, 200, 10)  # stale higher header
        self.assertFalse(b2.admit("/fapi/v1/aggTrades", {}))  # must stay >= 940; 850+140=990 -> rejected!

    def test_funding_rate_limit_gt_200_uses_75_cap_while_limit_100_uses_400(self):
        # F-07: /fapi/v1/fundingRate limit>200 enforces 75/5min; limit<=200 enforces 400/5min.
        clock = [0.0]
        b = RequestBudget(2000, clock=lambda: clock[0])
        self.assertEqual(sum(b.admit("/fapi/v1/fundingRate", {"limit": 1000}) for _ in range(80)), 75)
        # Small limit<=200 requests still have remaining capacity up to 400 total.
        self.assertEqual(sum(b.admit("/fapi/v1/fundingRate", {"limit": 100}) for _ in range(330)), 325)
        self.assertFalse(b.admit("/fapi/v1/fundingRate", {"limit": 100}))
        clock[0] = 301.0
        self.assertTrue(b.admit("/fapi/v1/fundingRate", {"limit": 1000}))

    def test_parallel_context_prefetch_bounds_cold_latency_and_proximity_sort_prefers_closest_1d(self):
        import time
        from scalp_sentinel.main import Runner
        from scalp_sentinel.journal import Journal
        from test_standard_pro import NOW, _pro_cfg

        # F-08: 20 symbols * 3 timeframes = 60 calls * 0.05s = 3.0s sequential, < 0.8s parallel with 8 workers.
        r = Runner.__new__(Runner)
        syms = [f"SYM{i}USDT" for i in range(20)]
        r.cfg = _pro_cfg(symbols=tuple(syms), scan_workers=8)
        r.exchange = {s: {"filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01"}]} for s in syms}
        r.snapshots = {s: {"5m": [], "15m": []} for s in syms}
        class SlowClient:
            def hourly_candles(self, sym, asof):
                time.sleep(0.03)
                return [[asof - 3600000, "1", "2", "1", "1", "1", asof - 1]]
            def context_candles(self, sym, tf, asof):
                time.sleep(0.03)
                return [[asof - 14400000, "1", "2", "1", "1", "1", asof - 1]]
        r.client = SlowClient()
        started = time.monotonic()
        r._prefetch_pro_context(syms, NOW, need_htf=True, deadline=started + 10)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.2)
        for s in syms:
            self.assertIn("1h", r.snapshots[s])
            self.assertIn("4h", r.snapshots[s])
            self.assertIn("1d", r.snapshots[s])

        # F-16: proximity_context_tick sorts by (distance, 0 if tf == "1d" else 1) before claiming.
        r2 = Runner.__new__(Runner)
        r2.cfg = _pro_cfg(symbols=("BTCUSDT",), dry_run=False, telegram_token="tok", telegram_chat_id="chat")
        r2.journal = Journal()
        r2.exchange = {"BTCUSDT": {"filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.1"}]}}
        r2.snapshots = {"BTCUSDT": {"book": {"bidPrice": "100", "askPrice": "100.1", "time": NOW}}}
        class CtxClient:
            def get(self, path):
                return [{"symbol": "BTCUSDT", "bidPrice": "100", "askPrice": "100.1", "time": NOW}]
            def context_candles(self, sym, tf, asof):
                dur = {"4h": 14400000, "1d": 86400000}[tf]
                end = asof // dur * dur
                return [[t, "100", "101", "99", "100", "10", t + dur - 1] for t in range(end - 60 * dur, end, dur)]
        r2.client = CtxClient()
        # Unsorted alerts: 4h far, 4h tied-close, 1d tied-close -> 1d tied-close must win the 30m claim!
        alerts = [
            {"alert_id": "far4h", "zone_key": "far4h", "symbol": "BTCUSDT", "timeframe": "4h",
             "side": "LONG", "role": "Destek", "low": 98, "high": 99, "distance": 1.0, "atr1h": 1.0,
             "price": 100.05, "distance_pct": 1.0, "indicators": ["RSI", "MACD"]},
            {"alert_id": "tie4h", "zone_key": "tie4h", "symbol": "BTCUSDT", "timeframe": "4h",
             "side": "LONG", "role": "Destek", "low": 99.5, "high": 100, "distance": 0.05, "atr1h": 1.0,
             "price": 100.05, "distance_pct": 0.05, "indicators": ["RSI", "MACD"]},
            {"alert_id": "tie1d", "zone_key": "tie1d", "symbol": "BTCUSDT", "timeframe": "1d",
             "side": "LONG", "role": "Destek", "low": 99.5, "high": 100, "distance": 0.05, "atr1h": 1.0,
             "price": 100.05, "distance_pct": 0.05, "indicators": ["RSI", "MACD"]},
        ]
        captured = []
        with patch("scalp_sentinel.main.detect_confluences", return_value=[]), \
             patch("scalp_sentinel.main.nearby_confluence_alerts", return_value=alerts), \
             patch("scalp_sentinel.main.send_telegram", side_effect=lambda t, c, msg: captured.append(msg)), \
             patch("scalp_sentinel.main.format_confluence_proximity_digest",
                   side_effect=lambda grp, tz: ",".join(a["zone_key"] for a in grp)):
            self.assertEqual(r2.proximity_context_tick(["BTCUSDT"], NOW), 1)
        self.assertEqual(captured, ["tie1d"])

if __name__=="__main__":
    unittest.main()
