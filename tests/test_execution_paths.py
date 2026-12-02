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


if __name__=="__main__":
    unittest.main()
