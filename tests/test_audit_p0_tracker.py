"""Audit regressions. Synthetic closed candles; no live services."""
import unittest
import json
from scalp_sentinel.performance import settle_funding
from scalp_sentinel.tracker import MINUTE, advance_trade, limit_fillable
from scalp_sentinel.execution import cost_break_even


def trade(side="LONG", status="OPEN"):
    s = 1 if side == "LONG" else -1
    return dict(id=1, symbol="TEST", side=side, strategy_version="pro-sfp-v2",
                sent_at_ms=0, entry_price=100, stop_price=100-s,
                tp1_price=100+s, tp2_price=100+s*1.8, status=status,
                filled_at_ms=0 if status == "OPEN" else None,
                tp1_at_ms=None, tp2_at_ms=None, stop_at_ms=None,
                last_checked_ms=0, finished_at_ms=None,
                journal_json=dict(cost_model="paper-v2", entry_mode="passive_limit",
                                  reference_entry=100, fill_penetration=.01,
                                  tp1_fraction=.6, be_stop_price=100+s*.13,
                                  fee_bps=5, exit_friction_bps=3,
                                  invalidate_target_before_entry=True))


def bar(i, o, h, l, c):
    return [i*MINUTE, str(o), str(h), str(l), str(c)]


class AuditTrackerTests(unittest.TestCase):
    def test_exact_penetration_both_directions(self):
        p = {"fill_penetration": .01}
        self.assertTrue(limit_fillable(99.99, 100.2, 100, False, p))
        self.assertFalse(limit_fillable(100, 100.2, 100, False, p))
        self.assertTrue(limit_fillable(99.8, 100.01, 100, True, p))
        self.assertFalse(limit_fillable(99.8, 100, 100, True, p))

    def test_cost_break_even_rounds_conservatively(self):
        for sign in (1, -1):
            with self.subTest(sign=sign):
                b = cost_break_even(100, sign, 5, 3, "0.01")
                net = lambda price: sign*(price-100) - 100*.0005 - price*.0008
                self.assertGreaterEqual(net(b), -1e-10)
                self.assertLess(net(b-sign*.01), 0)

    def test_tp1_ambiguous_gap_lower_bound(self):
        t = trade()
        bars = [bar(1,100.5,101.2,100.05,101.1),
                bar(2,96,96.2,95.8,96.1)]
        out = advance_trade(t, bars)
        self.assertAlmostEqual(out["journal_json"]["net_r_low"], -1.1292)
        self.assertIsNone(out["tp2_at_ms"])

    def test_partial_paths_survive_restart_and_short_mirror(self):
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side):
                if side == "LONG":
                    first, second = bar(1,100.5,101.2,100.05,101.1), bar(2,96,96.2,95.8,96.1)
                    expected = -1.1292
                else:
                    first, second = bar(1,99.5,99.95,98.8,98.9), bar(2,104,104.2,103.8,103.9)
                    expected = -1.1308
                pending = advance_trade(trade(side), [first])
                self.assertEqual(pending["status"], "TP1_HIT")
                self.assertTrue(pending["journal_json"]["partial_path_pending"])
                self.assertIsNone(pending["finished_at_ms"])
                restored = json.loads(json.dumps(pending))
                out = advance_trade(restored, [second])
                self.assertEqual(out["status"], "TP1_AMBIGUOUS_EXIT")
                self.assertAlmostEqual(out["journal_json"]["net_r_low"], expected)
                self.assertIsNone(out["tp2_at_ms"])
                settle_funding(out, [])
                self.assertAlmostEqual(out["journal_json"]["net_r_low"], expected)

    def test_partial_single_possible_exit_has_equal_bounds(self):
        out = advance_trade(trade(), [bar(1,100.5,101.2,100.05,100.1)])
        self.assertEqual(out["status"], "TP1_THEN_BREAKEVEN")
        p = out["journal_json"]
        self.assertAlmostEqual(p["net_r_low"], p["net_r_high"])
        self.assertIsNone(out["tp2_at_ms"])

    def test_touch_without_penetration_cannot_prevent_target_invalidation(self):
        for side, first, second in (
            ("LONG",bar(1,100.5,101.1,100,100.5),bar(2,100,100.2,99.9,100)),
            ("SHORT",bar(1,99.5,100,98.9,99.5),bar(2,100,100.1,99.8,100)),
        ):
            with self.subTest(side=side):
                out = advance_trade(trade(side,"AWAITING_ENTRY"), [first,second])
                self.assertEqual(out["status"],"INVALIDATED")
                self.assertIsNone(out["filled_at_ms"])

    def test_timeout_open_excludes_later_extrema(self):
        for side in ("LONG","SHORT"):
            with self.subTest(side=side):
                t = trade(side)
                t["journal_json"]["max_hold_ms"] = MINUTE
                s = 1 if side == "LONG" else -1
                out = advance_trade(t,[bar(1,100+s*.1,100+(4 if s==1 else 3),
                                           100-(3 if s==1 else 4),100)])
                self.assertEqual(out["status"],"TIMEOUT")
                self.assertAlmostEqual(out["journal_json"]["mfe_r"],.1)
                self.assertEqual(out["journal_json"]["mae_r"],0)

    def test_legacy_settle_funding_uncertain_minute_bounds(self):
        # Kills M5b: uncertain-minute funding (fill minute, exit minute, TP1 minute,
        # or AMBIGUOUS status) must widen funding_r_low/high conservatively in both signs.
        for rate, exp_lo, exp_hi in (
            ("0.001", 0.0, 0.1),     # positive funding paid by LONG: uncertain => [0, +0.1]
            ("-0.001", -0.1, 0.0),   # negative funding earned by LONG: uncertain => [-0.1, 0]
        ):
            with self.subTest(rate=rate, case="fill_minute"):
                t = trade("LONG", "OPEN")
                t.update(status="STOPPED", filled_at_ms=60_000, finished_at_ms=240_000, stop_at_ms=240_000)
                t["journal_json"].update(gross_r_low=-1.0, gross_r_high=-1.0,
                                         execution_cost_r=0.1, execution_cost_r_low=0.1,
                                         net_r_low=-1.1, net_r_high=-1.1, costs_complete=False)
                settle_funding(t, [{"fundingTime": 60_000, "fundingRate": rate, "markPrice": "100"}])
                p = t["journal_json"]
                self.assertAlmostEqual(p["funding_r_low"], exp_lo)
                self.assertAlmostEqual(p["funding_r_high"], exp_hi)
                self.assertAlmostEqual(p["net_r_low"], -1.1 - exp_hi)
                self.assertAlmostEqual(p["net_r_high"], -1.1 - exp_lo)
                self.assertTrue(p["costs_complete"])

            with self.subTest(rate=rate, case="exit_minute"):
                t = trade("LONG", "OPEN")
                t.update(status="STOPPED", filled_at_ms=60_000, finished_at_ms=240_000, stop_at_ms=240_000)
                t["journal_json"].update(gross_r_low=-1.0, gross_r_high=-1.0,
                                         execution_cost_r=0.1, execution_cost_r_low=0.1,
                                         net_r_low=-1.1, net_r_high=-1.1, costs_complete=False)
                settle_funding(t, [{"fundingTime": 240_000, "fundingRate": rate, "markPrice": "100"}])
                p = t["journal_json"]
                self.assertAlmostEqual(p["funding_r_low"], exp_lo)
                self.assertAlmostEqual(p["funding_r_high"], exp_hi)

            with self.subTest(rate=rate, case="certain_middle_minute"):
                t = trade("LONG", "OPEN")
                t.update(status="STOPPED", filled_at_ms=60_000, finished_at_ms=240_000, stop_at_ms=240_000)
                t["journal_json"].update(gross_r_low=-1.0, gross_r_high=-1.0,
                                         execution_cost_r=0.1, execution_cost_r_low=0.1,
                                         net_r_low=-1.1, net_r_high=-1.1, costs_complete=False)
                settle_funding(t, [{"fundingTime": 120_000, "fundingRate": rate, "markPrice": "100"}])
                p = t["journal_json"]
                exact = float(rate) * 100.0
                self.assertAlmostEqual(p["funding_r_low"], exact)
                self.assertAlmostEqual(p["funding_r_high"], exact)

    def test_legacy_ambiguous_entry_tracks_surviving_path_across_bar2_gap(self):
        # F-02: legacy paper-v2 trade encountering fill + TP1 on Bar 1 must NOT
        # terminate on Bar 1 with a -1R floor; it must track Bar 2 gap accurately.
        for side, b1, b2, expected in (
            ("LONG", bar(1, 100.5, 101.2, 99.9, 100.7), bar(2, 96, 96.2, 95.8, 96.1), -1.1292),
            ("SHORT", bar(1, 99.5, 100.1, 98.8, 99.3), bar(2, 104, 104.2, 103.8, 103.9), -1.1308),
        ):
            with self.subTest(side=side):
                t = trade(side, "AWAITING_ENTRY")
                mid = advance_trade(t, [b1])
                self.assertIn(mid["status"], ("OPEN", "TP1_HIT"))
                self.assertIsNone(mid["finished_at_ms"])
                final = advance_trade(json.loads(json.dumps(mid)), [b2])
                self.assertEqual(final["status"], "AMBIGUOUS_ENTRY")
                self.assertAlmostEqual(final["journal_json"]["net_r_low"], expected)
                self.assertLess(final["journal_json"]["net_r_low"], -1.1)


if __name__ == "__main__":
    unittest.main()
