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


if __name__ == "__main__":
    unittest.main()
