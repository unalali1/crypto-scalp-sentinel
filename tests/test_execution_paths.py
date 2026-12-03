import json
import unittest

from scalp_sentinel.execution_paths import VERSION, verified_aggregate_prices
from scalp_sentinel.tracker import advance_trade, MINUTE
from scalp_sentinel.performance import settle_funding
from test_audit_p0_tracker import trade, bar


def versioned(side="LONG", status="OPEN"):
    t=trade(side,status)
    t["journal_json"]["execution_version"]=VERSION
    return t


class ExecutionPathTests(unittest.TestCase):
    def test_equivalent_paths_merge_preserving_marginal_excursions(self):
        from scalp_sentinel.execution_paths import Path, merge_equivalent_paths
        paths={Path("OPEN",60000,mfe=1.0,mae=.1),
               Path("OPEN",60000,mfe=.5,mae=.4),
               Path("OPEN",120000,mfe=.7,mae=.2)}
        merged=merge_equivalent_paths(paths)
        self.assertEqual(len(merged),2)
        p=next(x for x in merged if x.filled==60000)
        self.assertEqual((p.mfe,p.mfe_upper,p.mae,p.mae_upper),(.5,1.0,.1,.4))

    def test_long_hold_does_not_accumulate_duplicate_execution_states(self):
        import time
        t=versioned()
        t["journal_json"]["max_hold_ms"]=121*MINUTE
        bars=[bar(1,100.5,101.2,100.05,101.1)]
        bars += [bar(i,100.7,100.9,100.4,100.7) for i in range(2,122)]
        started=time.monotonic()
        out=advance_trade(t,bars)
        elapsed=time.monotonic()-started
        self.assertLessEqual(len(out["journal_json"]["execution_paths"]),2)
        self.assertLess(elapsed,3.0)
        print(f"path_load_fixture bars={len(bars)} elapsed_seconds={elapsed:.6f} paths={len(out['journal_json']['execution_paths'])}")

    def test_silent_paired_path_shadow_is_idempotent_and_preserves_parent(self):
        from types import SimpleNamespace
        from scalp_sentinel.journal import Journal
        signal=SimpleNamespace(symbol="TEST",side="LONG",entry=100,stop=99,
                               tp1=101,tp2=101.8,strategy_version="pro-sfp-v2",
                               setup_id="fixture",journal={"entry_mode":"passive_limit"})
        j=Journal()
        self.assertTrue(j.add_path_shadow("standard-pro-v2",signal,60000))
        self.assertFalse(j.add_path_shadow("standard-pro-v2",signal,60000))
        self.assertEqual(len(j.memory_trades),1)
        p=j.memory_trades[0]["journal_json"]
        self.assertEqual(p["execution_version"],VERSION)
        self.assertEqual(p["notification_policy"],"silent-path-v3")
        self.assertNotIn("execution_version",signal.journal)
        self.assertEqual(j.memory_trades[0]["cohort"],"standard-pro-v2-path-v3")

    def test_partial_gap_and_restart_both_directions(self):
        for side,first,second,expected in (
            ("LONG",bar(1,100.5,101.2,100.05,101.1),bar(2,96,96.2,95.8,96.1),-1.1292),
            ("SHORT",bar(1,99.5,99.95,98.8,98.9),bar(2,104,104.2,103.8,103.9),-1.1308),
        ):
            with self.subTest(side=side):
                t=versioned(side)
                mid=advance_trade(t,[first])
                self.assertEqual(mid["status"],"TP1_HIT")
                self.assertIsNone(mid["finished_at_ms"])
                resumed=advance_trade(json.loads(json.dumps(mid)),[second])
                self.assertEqual(resumed,advance_trade(t,[first,second]))
                self.assertAlmostEqual(resumed["journal_json"]["net_r_low"],expected)
                self.assertIsNone(resumed["tp2_at_ms"])

    def test_entry_order_can_invalidate_or_keep_partial_alive(self):
        t=versioned(status="AWAITING_ENTRY")
        mid=advance_trade(t,[bar(1,100.5,101.2,99.9,100.7)])
        paths=mid["journal_json"]["execution_paths"]
        self.assertIn("INVALIDATED",{p["phase"] for p in paths})
        self.assertIn("TP1_HIT",{p["phase"] for p in paths})
        self.assertFalse(mid["journal_json"]["fill_certain"])
        final=advance_trade(mid,[bar(2,96,96.2,95.8,96.1)])
        self.assertEqual(final["status"],"AMBIGUOUS_ENTRY")
        self.assertAlmostEqual(final["journal_json"]["net_r_low"],-1.1292)
        self.assertIsNone(final["tp2_at_ms"])

    def test_stop_target_same_bar_no_impossible_tp2(self):
        t=advance_trade(versioned(),[bar(1,100.5,101.2,98.8,100.8)])
        p=t["journal_json"]
        self.assertEqual(t["status"],"AMBIGUOUS_EXIT")
        self.assertAlmostEqual(p["net_r_low"],-1.1292)
        self.assertAlmostEqual(p["net_r_high"],.5214784)
        self.assertNotIn("TP2_HIT",{x["phase"] for x in p["execution_paths"]})

    def test_verified_aggregates_resolve_order_and_incomplete_keeps_envelope(self):
        minute=bar(1,100.5,101.2,100.05,101.1)+["4",119999,"0",4]
        low_first=[100.5,100.05,101.2,101.1]
        high_first=[100.5,101.2,100.05,101.1]
        def rows(prices):
            return [dict(a=20+i,f=100+i,l=100+i,T=60000+i*100,p=str(x),q="1")
                    for i,x in enumerate(prices)]
        gap=bar(2,96,96.2,95.8,96.1)
        low=advance_trade(versioned(),[minute,gap],agg_loader=lambda sym,ts:rows(low_first))
        self.assertAlmostEqual(low["journal_json"]["net_r_low"],-1.1292)
        self.assertAlmostEqual(low["journal_json"]["net_r_high"],-1.1292)
        high=advance_trade(versioned(),[minute,gap],agg_loader=lambda sym,ts:rows(high_first))
        self.assertEqual(high["status"],"TP1_THEN_BREAKEVEN")
        self.assertAlmostEqual(high["journal_json"]["net_r_low"],high["journal_json"]["net_r_high"])
        self.assertGreater(high["journal_json"]["net_r_low"],0)
        incomplete=advance_trade(versioned(),[minute,gap],agg_loader=lambda sym,ts:rows(low_first)[:-1])
        self.assertAlmostEqual(incomplete["journal_json"]["net_r_low"],-1.1292)
        self.assertGreater(incomplete["journal_json"]["net_r_high"],0)
        self.assertGreater(incomplete["journal_json"]["agg_unresolved_minutes"],0)

    def test_aggregate_validation_rejects_count_volume_ties_and_id_gaps(self):
        minute=bar(1,100,101,100,101)+["2",119999,"0",2]
        original=[dict(a=20,f=100,l=100,T=60000,p="100",q="1"),
                  dict(a=21,f=101,l=101,T=60100,p="101",q="1")]
        self.assertEqual(verified_aggregate_prices(minute,original),[100,101])
        for key,value in (("T",60000),("f",102),("a",22),("q","2"),("p","102")):
            modified=[dict(x) for x in original]
            modified[1][key]=value
            self.assertIsNone(verified_aggregate_prices(minute,modified))
        self.assertIsNone(verified_aggregate_prices(minute,original*500))

    def test_timeout_excursions_singleton(self):
        t=versioned()
        t["journal_json"]["max_hold_ms"]=MINUTE
        out=advance_trade(t,[bar(1,100.1,104,97,100)])
        p=out["journal_json"]
        self.assertAlmostEqual(p["mfe_r_low"],.1)
        self.assertAlmostEqual(p["mfe_r_high"],.1)
        self.assertEqual(p["mae_r_high"],0)
        self.assertAlmostEqual(p["net_r_low"],p["net_r_high"])

    def test_journal_funding_waits_for_published_expected_payment(self):
        from scalp_sentinel.journal import funding
        from unittest.mock import Mock
        t=versioned()
        t["journal_json"]["funding_expected_times"]=[2*MINUTE]
        t=advance_trade(t,[bar(1,100.5,101.2,100.05,101.1),bar(2,96,96.2,95.8,96.1)])
        client=Mock()
        client.get.return_value=[]
        funding(t,client,4*MINUTE)
        self.assertFalse(t["journal_json"]["costs_complete"])
        self.assertEqual(t["journal_json"]["funding_pending_reason"],"expected_payment_not_published")
        client.get.return_value=[dict(fundingTime=2*MINUTE,fundingRate=".001",markPrice="NaN")]
        funding(t,client,4*MINUTE)
        self.assertFalse(t["journal_json"]["costs_complete"])
        client.get.return_value=[dict(fundingTime=2*MINUTE,fundingRate=".001",markPrice="96")]
        funding(t,client,4*MINUTE)
        self.assertTrue(t["journal_json"]["costs_complete"])
        self.assertNotIn("funding_pending_reason",t["journal_json"])

    def test_funding_missing_expected_does_not_settle(self):
        t=versioned()
        t["journal_json"]["funding_expected_times"]=[2*MINUTE]
        t=advance_trade(t,[bar(1,100.5,101.2,100.05,101.1),bar(2,96,96.2,95.8,96.1)])
        before=t["journal_json"]["net_r_low"]
        settle_funding(t,[])
        self.assertFalse(t["journal_json"]["costs_complete"])
        self.assertEqual(t["journal_json"]["funding_missing_times"],[2*MINUTE])
        settle_funding(t,[dict(fundingTime=2*MINUTE,fundingRate=".001",markPrice="96")])
        self.assertTrue(t["journal_json"]["costs_complete"])
        self.assertAlmostEqual(t["journal_json"]["net_r_low"],before-.0384)

    def test_exact_1tick_and_2tick_touch_without_penetration_rejected_in_advance_paths(self):
        # Kills M3a: touching entry or 1 tick short of 2-tick penetration must NOT fill.
        for side in ("LONG", "SHORT"):
            sign = 1 if side == "LONG" else -1
            for ticks in (1, 2):
                with self.subTest(side=side, ticks=ticks):
                    pen = 0.01 * ticks
                    t = versioned(side, "AWAITING_ENTRY")
                    t["journal_json"]["fill_penetration"] = pen
                    # Touch entry and stop 1 tick short of penetration -> must NOT fill.
                    short_of_pen = 100.0 - sign * (pen - 0.01)
                    b_no_fill = (bar(1, 100.5, 100.6, short_of_pen, 100.5) if side == "LONG"
                                 else bar(1, 99.5, short_of_pen, 99.4, 99.5))
                    mid = advance_trade(t, [b_no_fill])
                    self.assertEqual(mid["status"], "AWAITING_ENTRY")
                    self.assertIsNone(mid["filled_at_ms"])
                    # Also verify touch without penetration cannot block TP1 invalidation.
                    b_inv = (bar(1, 100.5, 101.1, short_of_pen, 100.5) if side == "LONG"
                             else bar(1, 99.5, short_of_pen, 98.9, 99.5))
                    inv = advance_trade(t, [b_inv])
                    self.assertEqual(inv["status"], "INVALIDATED")
                    self.assertIsNone(inv["filled_at_ms"])
                    # Exact penetration fills cleanly.
                    exact_pen = 100.0 - sign * pen
                    b_fill = (bar(1, 100.5, 100.6, exact_pen, 100.5) if side == "LONG"
                              else bar(1, 99.5, exact_pen, 99.4, 99.5))
                    filled = advance_trade(t, [b_fill])
                    self.assertEqual(filled["status"], "OPEN")
                    self.assertEqual(filled["filled_at_ms"], MINUTE)

    def test_multi_price_same_phase_sets_ambiguous_exit_status(self):
        # F-11: when all terminal paths share a phase (e.g. TP1_THEN_BREAKEVEN) but
        # exit at distinct prices/net R, status must be TP1_AMBIGUOUS_EXIT (not TP1_THEN_BREAKEVEN)
        # with stop_at_ms=None and tp2_at_ms=None so ambiguous/confirmed_net_wins stay accurate.
        from scalp_sentinel.performance import summarize
        t = versioned("LONG", "OPEN")
        out = advance_trade(t, [bar(1, 100.5, 101.2, 100.05, 101.1), bar(2, 96, 96.2, 95.8, 96.1)])
        phases = {p["phase"] for p in out["journal_json"]["execution_paths"]}
        self.assertEqual(phases, {"TP1_THEN_BREAKEVEN"})
        self.assertEqual(out["status"], "TP1_AMBIGUOUS_EXIT")
        self.assertIsNone(out["stop_at_ms"])
        self.assertIsNone(out["tp2_at_ms"])
        # Even if both paths are positive net R at distinct exit prices (e.g. gap just below BE),
        # status must still be TP1_AMBIGUOUS_EXIT and NOT counted as confirmed_net_wins.
        t2 = versioned("LONG", "OPEN")
        out2 = advance_trade(t2, [bar(1, 100.5, 101.2, 100.05, 101.1), bar(2, 100.05, 100.1, 100.0, 100.05)])
        self.assertEqual(out2["status"], "TP1_AMBIGUOUS_EXIT")
        self.assertIsNone(out2["stop_at_ms"])
        self.assertGreater(out2["journal_json"]["net_r_low"], 0)
        settle_funding(out2, [])
        summary = summarize([out2])[0]
        self.assertEqual(summary["ambiguous"], 1)
        self.assertEqual(summary["confirmed_net_wins"], 0)

    def test_settle_path_funding_rejects_nonpositive_mark_price_directly(self):
        # F-03: settle_path_funding itself must reject markPrice <= 0 or NaN.
        from scalp_sentinel.execution_paths import settle_path_funding
        t = advance_trade(versioned(), [bar(1, 100.5, 101.2, 100.05, 100.1)])
        for bad_mark in ("0", "-100", "nan", "inf"):
            with self.subTest(markPrice=bad_mark):
                with self.assertRaises(ValueError):
                    settle_path_funding(t, [dict(fundingTime=MINUTE, fundingRate="0.001", markPrice=bad_mark)])

    def test_multi_interval_funding_schedule_and_missing_schedule_fail_closed(self):
        # F-03 & F-07: derive ALL payments across multiple intervals (e.g. 1h), fail-closed
        # when schedule is missing across a UTC hour boundary, and query limit=100.
        from scalp_sentinel.journal import funding
        from scalp_sentinel.execution_paths import HOUR_MS
        from unittest.mock import Mock

        # Trade spanning 00:30 to 02:30 UTC (crosses 01:00 and 02:00 UTC on a 1h funding symbol).
        t = versioned("LONG", "OPEN")
        t["sent_at_ms"] = 30 * MINUTE
        t["filled_at_ms"] = 30 * MINUTE
        t["last_checked_ms"] = 30 * MINUTE
        t["journal_json"]["max_hold_ms"] = 180 * MINUTE
        t["journal_json"]["funding_next_time_ms"] = HOUR_MS
        t["journal_json"]["funding_interval_hours"] = 1
        bars = [bar(i, 100.5, 100.6, 100.4, 100.5) for i in range(31, 150)]
        bars.append(bar(150, 100.5, 100.6, 98.9, 99.0))  # stopped at minute 150 (02:30 UTC)
        out = advance_trade(t, bars)
        self.assertEqual(out["status"], "STOPPED")
        client = Mock()
        # Only first payment (01:00) returned -> 02:00 is missing -> must stay incomplete!
        client.get.return_value = [dict(fundingTime=HOUR_MS, fundingRate="0.001", markPrice="100")]
        funding(out, client, 155 * MINUTE)
        self.assertEqual(client.get.call_args.kwargs["limit"], 100)
        self.assertFalse(out["journal_json"]["costs_complete"])
        self.assertEqual(out["journal_json"]["funding_missing_times"], [2 * HOUR_MS])
        # Truncated 100-row response fails closed.
        client.get.return_value = [dict(fundingTime=HOUR_MS + i, fundingRate="0.001", markPrice="100") for i in range(100)]
        funding(out, client, 155 * MINUTE)
        self.assertFalse(out["journal_json"]["costs_complete"])
        self.assertEqual(out["journal_json"]["funding_pending_reason"], "invalid_or_truncated_history")
        # Both payments present -> settles cleanly!
        client.get.return_value = [
            dict(fundingTime=HOUR_MS, fundingRate="0.001", markPrice="100"),
            dict(fundingTime=2 * HOUR_MS, fundingRate="0.001", markPrice="100"),
        ]
        funding(out, client, 155 * MINUTE)
        self.assertTrue(out["journal_json"]["costs_complete"])
        self.assertAlmostEqual(out["journal_json"]["funding_r_low"], 0.2)

        # Missing schedule across UTC hour boundary -> fail-closed without settling as 0.0!
        no_sched = advance_trade(
            {**t, "journal_json": {k: v for k, v in t["journal_json"].items()
                                   if k not in ("funding_next_time_ms", "funding_interval_hours")}},
            bars,
        )
        client2 = Mock()
        funding(no_sched, client2, 155 * MINUTE)
        self.assertFalse(no_sched["journal_json"]["costs_complete"])
        self.assertEqual(no_sched["journal_json"]["funding_pending_reason"], "missing_funding_schedule")
        client2.get.assert_not_called()
        # Also verify direct settle_path_funding fails closed without schedule across hour boundary.
        settle_funding(no_sched, [])
        self.assertFalse(no_sched["journal_json"]["costs_complete"])
        self.assertEqual(no_sched["journal_json"]["funding_pending_reason"], "missing_funding_schedule")

    def test_market_delayed_proxy_rejects_open_at_or_past_stop_before_slippage(self):
        # F-14: opening <= stop (LONG) or opening >= stop (SHORT) must be rejected
        # BEFORE spread/slippage nudges fill back to the favorable side of stop.
        from types import SimpleNamespace
        from scalp_sentinel.pro_experiments import vcp_arms, VCP_PREFIX
        from scalp_sentinel.journal import paper_trade
        from test_pro_experiments import signal as exp_signal
        for side, open_price in (("LONG", 98.99), ("SHORT", 101.01)):
            with self.subTest(side=side):
                s = exp_signal(side)
                s.journal["price_min"] = 95.0
                s.journal["price_max"] = 105.0
                arm = dict(vcp_arms(s, 1000, SimpleNamespace(pro_max_cost_r=0.25)))[VCP_PREFIX + "market-30"]
                out = advance_trade(
                    paper_trade(arm, 1000),
                    [bar(1, open_price, open_price + 0.1, open_price - 0.1, open_price)],
                )
                self.assertEqual(out["status"], "NO_ENTRY")
                self.assertIsNone(out["filled_at_ms"])
                self.assertEqual(out["journal_json"]["market_proxy_rejection"], "entry_drift_or_stop")

    def test_funding_info_map_caches_hourly_defaults_to_8h_and_fails_closed_on_error(self):
        from scalp_sentinel.binance_client import BinanceClient, BinanceError
        from scalp_sentinel.execution_paths import HOUR_MS
        calls = []
        class Client(BinanceClient):
            def __init__(self):
                super().__init__("unused")
            def get(self, path, **params):
                calls.append(path)
                if path.endswith("/fundingInfo"):
                    return [{"symbol": "ALTUSDT", "fundingIntervalHours": 4}]
                if path.endswith("/premiumIndex"):
                    return [
                        {"symbol": "BTCUSDT", "markPrice": "50000", "indexPrice": "50000",
                         "lastFundingRate": "0.0001", "time": HOUR_MS, "nextFundingTime": HOUR_MS + 8 * HOUR_MS},
                        {"symbol": "ALTUSDT", "markPrice": "10", "indexPrice": "10",
                         "lastFundingRate": "0.0002", "time": HOUR_MS, "nextFundingTime": HOUR_MS + 4 * HOUR_MS},
                    ]
                return []
        c = Client()
        pm = c.premium_index_map(HOUR_MS)
        self.assertEqual(pm["BTCUSDT"]["funding_interval_hours"], 8)
        self.assertEqual(pm["BTCUSDT"]["funding_info_observed_ms"], HOUR_MS)
        self.assertEqual(pm["ALTUSDT"]["funding_interval_hours"], 4)
        # Second call in the same hour reuses cached fundingInfo.
        c.premium_index_map(HOUR_MS + 300_000)
        self.assertEqual(calls.count("/fapi/v1/fundingInfo"), 1)
        # Failure on /fundingInfo leaves funding_interval_hours absent (fail-closed downstream).
        class FailInfoClient(Client):
            def get(self, path, **params):
                if path.endswith("/fundingInfo"):
                    raise BinanceError("down")
                return super().get(path, **params)
        pm2 = FailInfoClient().premium_index_map(HOUR_MS)
        self.assertIn("next_funding_time_ms", pm2["BTCUSDT"])
        self.assertNotIn("funding_interval_hours", pm2["BTCUSDT"])


if __name__=="__main__":
    unittest.main()
