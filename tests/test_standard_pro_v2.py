"""Tests for standard-pro-v2: RS/BTC, MTF confluence, funding, cost-BE, stop-cooldown, and MFE/MAE reports."""
import copy
import unittest
from unittest.mock import patch

from scalp_sentinel.binance_client import BinanceClient
from scalp_sentinel.execution import prepare
from scalp_sentinel.forward_report import format_digest, pro_cohort_diagnostics
from scalp_sentinel.journal import Journal, paper_trade
from scalp_sentinel.main import Runner
from scalp_sentinel.notifier import format_pro_signal
from scalp_sentinel.standard_shadow_pro import PRO_COHORT
from scalp_sentinel.standard_shadow_pro_v2 import (
    PRO_V2_COHORT,
    assess_pro_v2,
    htf_confluence_context,
    rank_pro_v2,
    rs_vs_btc_bps,
    session_bucket,
)
from scalp_sentinel.tracker import advance_trade
from test_standard_pro import NOW, _bar, _base_snapshot, _pro_cfg


def _v2_snapshot(side="LONG", setup="sfp"):
    """Build a snapshot compatible with v2's 30-bar lookback and 0.12*ATR sweep depth."""
    snap = _base_snapshot(side, setup=setup)
    sign = 1 if side == "LONG" else -1
    ts5 = [int(r[0]) for r in snap["5m"]]
    if setup == "sfp":
        for idx in range(68, 98):
            snap["5m"][idx] = _bar(ts5[idx], 100.0, 100.35, 99.65, 100.0, v=100.0, buy_vol=50.0)
        if sign == 1:
            snap["5m"][-2] = _bar(ts5[-2], 99.90, 100.00, 99.15, 99.60, v=180.0, buy_vol=65.0)
            snap["5m"][-1] = _bar(ts5[-1], 99.62, 100.12, 99.45, 100.05, v=160.0, buy_vol=115.0)
        else:
            snap["5m"][-2] = _bar(ts5[-2], 100.10, 100.85, 100.00, 100.40, v=180.0, buy_vol=115.0)
            snap["5m"][-1] = _bar(ts5[-1], 100.38, 100.55, 99.88, 99.95, v=160.0, buy_vol=45.0)
        snap["taker"] = [
            {"timestamp": int(r[0]), "buyVol": float(r[9]), "sellVol": float(r[5]) - float(r[9])}
            for r in snap["5m"][-40:]
        ]
    return snap


class StandardProV2Tests(unittest.TestCase):
    def test_sfp_v2_exits_cost_be_and_setup_specific_scoring(self):
        cfg = _pro_cfg(standard_pro_v2_shadow=True)
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side):
                snap = _v2_snapshot(side, setup="sfp")
                btc = _v2_snapshot(side, setup="vcp")
                aligned_zone = [{
                    "side": side, "zone_low": 99.5, "zone_high": 100.5, "atr": 0.8,
                }]
                signals, prefilter = assess_pro_v2(
                    "ETHUSDT", snap, "0.01", btc, cfg,
                    premium_info={"funding_rate": -0.0004 if side == "LONG" else 0.0004, "premium_bps": 0.0},
                    confluence_zones=aligned_zone,
                )
                self.assertEqual(prefilter, [])
                sig = next(s for s in signals if s.side == side and s.strategy_version == "pro-sfp-v2")
                self.assertTrue(sig.eligible, sig.checks)
                self.assertIsNone(prepare(sig, snap["book"], NOW, cfg))
                score = rank_pro_v2(sig, cfg)
                self.assertGreaterEqual(score, 55.0)
                self.assertEqual(sig.journal["tp1_r"], 1.0)
                self.assertEqual(sig.journal["tp2_r"], 1.8)
                self.assertEqual(sig.journal["tp1_fraction"], 0.60)
                self.assertTrue(sig.journal["cost_adjusted_be"])
                if side == "LONG":
                    self.assertGreater(sig.journal["be_stop_price"], sig.entry)
                else:
                    self.assertLess(sig.journal["be_stop_price"], sig.entry)
                msg = format_pro_signal(sig, "Asia/Shanghai")
                self.assertIn("standard-pro-v2", msg)
                self.assertIn("Maliyet-dahil BE", msg)
                self.assertIn("4H/1D Uyumlu", msg)

    def test_vcp_v2_blocks_weak_rs_and_crowded_funding(self):
        cfg = _pro_cfg(standard_pro_v2_shadow=True)
        snap = _v2_snapshot("LONG", setup="vcp")
        btc = _v2_snapshot("LONG", setup="vcp")
        # Baseline vcp-v2 passes when RS is neutral and funding is normal.
        sig = next(s for s in assess_pro_v2("SOLUSDT", snap, "0.01", btc, cfg)[0]
                   if s.side == "LONG" and s.strategy_version == "pro-vcp-v2")
        self.assertTrue(sig.eligible, sig.checks)
        self.assertIsNone(prepare(sig, snap["book"], NOW, cfg))
        self.assertEqual(sig.journal["tp1_r"], 1.2)
        self.assertEqual(sig.journal["tp2_r"], 2.4)
        self.assertEqual(sig.journal["max_hold_ms"], 120 * 60000)

        # Crowded positive funding blocks LONG trend chase.
        crowded = next(s for s in assess_pro_v2(
            "SOLUSDT", snap, "0.01", btc, cfg,
            premium_info={"funding_rate": 0.0005, "premium_bps": 10.0},
        )[0] if s.side == "LONG" and s.strategy_version == "pro-vcp-v2")
        self.assertFalse(crowded.checks["funding not crowded"])
        self.assertFalse(crowded.eligible)

        # BTC outperforming SOL heavily makes RS negative and blocks LONG breakout.
        btc_strong = copy.deepcopy(btc)
        btc_strong["5m"][-1][4] = "103.50"
        self.assertLess(rs_vs_btc_bps(snap, btc_strong), -5.0)
        lagging = next(s for s in assess_pro_v2("SOLUSDT", snap, "0.01", btc_strong, cfg)[0]
                       if s.side == "LONG" and s.strategy_version == "pro-vcp-v2")
        self.assertFalse(lagging.checks["rs vs btc"])
        self.assertFalse(lagging.eligible)

    def test_opposing_htf_confluence_wall_blocks_trade(self):
        status, blocked = htf_confluence_context(
            "LONG", entry=100.0, risk=1.0,
            zones=[{"side": "SHORT", "zone_low": 100.4, "zone_high": 100.9, "atr": 0.8}],
        )
        self.assertEqual(status, "opposing_wall")
        self.assertTrue(blocked)

        status2, blocked2 = htf_confluence_context(
            "LONG", entry=100.0, risk=1.0,
            zones=[{"side": "LONG", "zone_low": 99.6, "zone_high": 100.2, "atr": 0.8}],
        )
        self.assertEqual(status2, "aligned_mtf")
        self.assertFalse(blocked2)

    def test_cost_adjusted_be_executes_at_be_stop_price_in_tracker(self):
        cfg = _pro_cfg(standard_pro_v2_shadow=True)
        snap = _v2_snapshot("LONG", setup="sfp")
        btc = _v2_snapshot("LONG", setup="vcp")
        sig = next(s for s in assess_pro_v2("ETHUSDT", snap, "0.01", btc, cfg)[0]
                   if s.side == "LONG" and s.strategy_version == "pro-sfp-v2")
        self.assertIsNone(prepare(sig, snap["book"], NOW, cfg))
        t = paper_trade(sig, NOW)
        ts = t["last_checked_ms"] + 60000
        be = t["journal_json"]["be_stop_price"]
        # Fill on bar 1, hit TP1 on bar 2, pull back to be_stop_price (above entry) on bar 3.
        b1 = [ts, str(sig.entry + 0.02), str(sig.entry + 0.05), str(sig.entry - 0.05), str(sig.entry + 0.03), "10", ts + 59999]
        b2 = [ts + 60000, str(be + 0.08), str(sig.tp1 + 0.05), str(be + 0.05), str(sig.tp1), "10", ts + 119999]
        b3 = [ts + 120000, str(sig.tp1), str(sig.tp1), str(be - 0.01), str(be), "10", ts + 179999]
        out = advance_trade(t, [b1, b2, b3])
        self.assertEqual(out["status"], "TP1_THEN_BREAKEVEN")
        # Gross return must exceed raw 0.60 * 1.0R because remainder closed above entry at be_stop_price.
        self.assertGreater(out["journal_json"]["gross_r_low"], 0.60)
        self.assertGreater(out["journal_json"]["mfe_r"], 1.0)

    def test_stop_cooldown_blocks_reentry_within_window(self):
        j = Journal()
        j.memory_trades.append({
            "cohort": PRO_V2_COHORT, "symbol": "NEARUSDT", "side": "SHORT",
            "status": "STOPPED", "finished_at_ms": NOW - 30 * 60000,
        })
        self.assertFalse(j.stop_cooldown_ok(PRO_V2_COHORT, "NEARUSDT", "SHORT", 75, NOW))
        self.assertTrue(j.stop_cooldown_ok(PRO_V2_COHORT, "NEARUSDT", "LONG", 75, NOW))
        self.assertTrue(j.stop_cooldown_ok(PRO_V2_COHORT, "NEARUSDT", "SHORT", 75, NOW + 60 * 60000))

    def test_parallel_v1_and_v2_runner_sends_only_v2_telegram_by_default(self):
        eth = _v2_snapshot("LONG", setup="sfp")
        btc = _v2_snapshot("LONG", setup="vcp")

        class Client:
            def symbol_info(self):
                return {
                    sym: {"contractType": "PERPETUAL", "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01"}]}
                    for sym in ("ETHUSDT", "BTCUSDT")
                }

            def scalp_snapshot(self, symbol, asof, deadline=None):
                return copy.deepcopy(btc if symbol == "BTCUSDT" else eth)

            def premium_index_map(self, asof):
                return {"ETHUSDT": {"funding_rate": -0.0001, "premium_bps": -1.0},
                        "BTCUSDT": {"funding_rate": 0.0001, "premium_bps": 0.5}}

            def get(self, path, **kwargs):
                if path.endswith("/time"):
                    return {"serverTime": NOW}
                if path.endswith("/ticker/bookTicker"):
                    return [dict(eth["book"], symbol="ETHUSDT"), dict(btc["book"], symbol="BTCUSDT")]
                return {}

        cfg = _pro_cfg(symbols=("ETHUSDT", "BTCUSDT"), dry_run=False, pro_telegram_enabled=True,
                       standard_pro_v2_shadow=True, pro_telegram_cohort=PRO_V2_COHORT,
                       telegram_token="tok", telegram_chat_id="chat", database_url="")
        with patch("scalp_sentinel.main.Cooldowns") as storage_cls:
            from scalp_sentinel.storage import Cooldowns
            storage_cls.side_effect = lambda *_a: Cooldowns("", True)
            r = Runner(cfg, Client())
        try:
            with patch("scalp_sentinel.main.time.time", return_value=NOW / 1000), \
                 patch("scalp_sentinel.main.send_telegram") as send, \
                 patch("scalp_sentinel.main.track_signals"):
                r.tick(NOW)
            v1_trades = [t for t in r.journal.memory_trades if t.get("cohort") == PRO_COHORT]
            v2_trades = [t for t in r.journal.memory_trades if t.get("cohort") == PRO_V2_COHORT]
            self.assertEqual(len(v1_trades), 2)
            self.assertEqual(len(v2_trades), 2)
            # Only v2 alerts sent to Telegram (not duplicated with v1).
            self.assertEqual(send.call_count, 2)
            self.assertTrue(all("standard-pro-v2" in call.args[2] for call in send.call_args_list))
        finally:
            r.close()

    def test_premium_index_map_session_buckets_and_mfe_mae_digest(self):
        class Client(BinanceClient):
            def __init__(self):
                super().__init__("unused")

            def get(self, path, **kwargs):
                return [
                    {"symbol": "BTCUSDT", "markPrice": "50010", "indexPrice": "50000", "lastFundingRate": "0.0001"},
                    {"symbol": "BAD", "markPrice": "nan", "indexPrice": "10", "lastFundingRate": "0"},
                ]

        pmap = Client().premium_index_map(NOW)
        self.assertIn("BTCUSDT", pmap)
        self.assertAlmostEqual(pmap["BTCUSDT"]["premium_bps"], 2.0)
        self.assertNotIn("BAD", pmap)

        # 02:00 UTC -> asia, 09:00 UTC -> london, 15:00 UTC -> ny, 22:00 UTC -> off_hours
        base_day = 1796083200000  # 2026-12-01 00:00:00 UTC
        self.assertEqual(session_bucket(base_day + 2 * 3600000), "asia")
        self.assertEqual(session_bucket(base_day + 9 * 3600000), "london")
        self.assertEqual(session_bucket(base_day + 15 * 3600000), "ny")
        self.assertEqual(session_bucket(base_day + 22 * 3600000), "off_hours")

        sample_trade = {
            "cohort": PRO_V2_COHORT, "strategy_version": PRO_V2_COHORT, "symbol": "BTCUSDT",
            "side": "LONG", "status": "TP2_HIT", "sent_at_ms": NOW, "filled_at_ms": NOW + 60000,
            "finished_at_ms": NOW + 600000,
            "journal_json": {
                "costs_complete": True, "net_r_low": 1.65, "net_r_high": 1.65,
                "mfe_r": 2.45, "mae_r": 0.25, "pro_setup": "pro-vcp-v2",
                "session": "ny", "liquidity_tier": "trend",
            },
        }
        diag = pro_cohort_diagnostics([sample_trade], PRO_V2_COHORT)
        self.assertEqual(diag["total"]["median_mfe_r"], 2.45)
        self.assertEqual(diag["total"]["median_mae_r"], 0.25)
        self.assertIn("pro-vcp-v2", diag["by_setup"])
        digest = format_digest("2026-12-01", {
            "scans": 288, "symbol_evaluations": 4896, "eligible": 0, "sent": 0, "filled": 0,
            "outcomes": {}, "active": 0, "ambiguous": 0, "blocked": {}, "by_strategy": {},
            "total": {"ALL": {}},
            "paired_shadows": [{
                "version": PRO_V2_COHORT, "signals": 1, "resolved": 1,
                "filled": 1, "mean_net_r_low": 1.65, "profit_factor_low": None,
            }],
            "pro_v2_diagnostics": diag,
        })
        self.assertIn("Shadow (standard-pro-v2)", digest)
        self.assertIn("MFE/MAE 2.450/0.250R", digest)
        self.assertIn("pro-vcp-v2", digest)


if __name__ == "__main__":
    unittest.main()
