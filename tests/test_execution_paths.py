import json
import unittest

from scalp_sentinel.execution_paths import VERSION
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

    def test_timeout_excursions_singleton(self):
        t=versioned()
        t["journal_json"]["max_hold_ms"]=MINUTE
        out=advance_trade(t,[bar(1,100.1,104,97,100)])
        p=out["journal_json"]
        self.assertAlmostEqual(p["mfe_r_low"],.1)
        self.assertAlmostEqual(p["mfe_r_high"],.1)
        self.assertEqual(p["mae_r_high"],0)
        self.assertAlmostEqual(p["net_r_low"],p["net_r_high"])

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
