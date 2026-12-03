import copy
import unittest
from unittest.mock import patch

from scalp_sentinel.execution import prepare, final_pro_checks
from scalp_sentinel.main import Runner
from scalp_sentinel.standard_shadow_pro import PRO_COHORT
from scalp_sentinel.standard_shadow_pro_v2 import PRO_V2_COHORT, assess_pro_v2
from scalp_sentinel.storage import Cooldowns
from test_standard_pro import NOW, _pro_cfg
from test_standard_pro_v2 import _v2_snapshot


class CommonProQuoteTests(unittest.TestCase):
    def test_final_book_depth_not_initial_book_controls_acceptance(self):
        snap=_v2_snapshot("LONG",setup="vcp")
        btc=copy.deepcopy(snap)
        cfg=_pro_cfg()
        sig=next(s for s in assess_pro_v2("BTCUSDT",snap,"0.01",btc,cfg)[0]
                 if s.side=="LONG" and s.strategy_version=="pro-vcp-v2")
        self.assertTrue(sig.eligible)
        final=copy.deepcopy(snap["book"])
        final["bidQty"]=str(100.64/float(final["bidPrice"]))
        final["askQty"]="1000"
        self.assertIsNone(prepare(sig,final,NOW,cfg))
        self.assertAlmostEqual(sig.journal["top_book_notional_usdt"],100.64)
        self.assertEqual(final_pro_checks(sig,snap,[],cfg),"pro_final_thin_book")

    def test_shared_quote_after_slow_selector_and_before_notifications(self):
        self.shared_quote_fixture(False)

    def test_enabled_experiment_arms_never_add_telegram_notifications(self):
        self.shared_quote_fixture(True)

    def shared_quote_fixture(self, experiments):
        eth=_v2_snapshot("LONG",setup="sfp")
        btc=_v2_snapshot("LONG",setup="vcp")
        current=[NOW]
        quotes=[]
        order=[]
        class Clock:
            offset_ms=0
            def now(self): return current[0]
            def bounds(self): return current[0],current[0]
            def quote_fresh(self,source): return 0<=current[0]-source<=15000
        class Client:
            def symbol_info(self):
                return {s:{"contractType":"PERPETUAL","filters":[
                    {"filterType":"PRICE_FILTER","tickSize":"0.01"}]}
                    for s in ("ETHUSDT","BTCUSDT")}
            def scalp_snapshot(self,symbol,asof,deadline=None):
                return copy.deepcopy(btc if symbol=="BTCUSDT" else eth)
            def premium_index_map(self,asof):
                current[0]+=16000
                order.append("slow_context")
                return {s:{"funding_rate":0.0,"premium_bps":0.0}
                        for s in ("ETHUSDT","BTCUSDT")}
            def get(self,path,**kwargs):
                if path.endswith("bookTicker"):
                    quotes.append(current[0])
                    order.append("book")
                    return [dict(eth["book"],symbol="ETHUSDT",time=current[0]),
                            dict(btc["book"],symbol="BTCUSDT",time=current[0])]
                return {}
        cfg=_pro_cfg(symbols=("ETHUSDT","BTCUSDT"),dry_run=False,pro_telegram_enabled=True,
                     standard_pro_v2_shadow=True,pro_telegram_cohort=PRO_V2_COHORT,
                     telegram_token="tok",telegram_chat_id="chat",database_url="",
                     pro_paired_experiments_enabled=experiments)
        with patch("scalp_sentinel.main.Cooldowns",side_effect=lambda *a:Cooldowns("",True)):
            r=Runner(cfg,Client())
        try:
            def notify(*args):
                order.append("telegram")
                current[0]+=16000
            with patch("scalp_sentinel.main.ExchangeClock.measure",return_value=Clock()), \
                 patch("scalp_sentinel.main.send_telegram",side_effect=notify), \
                 patch("scalp_sentinel.main.track_signals"), \
                 patch.object(r,"standard_maintenance"), \
                 patch.object(r,"proximity_context_tick"):
                r.tick(NOW)
            v1=[t for t in r.journal.memory_trades if t["cohort"]==PRO_COHORT]
            v2=[t for t in r.journal.memory_trades if t["cohort"]==PRO_V2_COHORT]
            self.assertEqual(len(v1),2)
            self.assertEqual(len(v2),2)
            experimental=[t for t in r.journal.memory_trades if "-exp-" in t["cohort"]]
            self.assertEqual(len(experimental),8 if experiments else 0)
            for t in experimental:
                self.assertEqual(t["journal_json"]["notification_delivery"],"silent")
                self.assertEqual(t["sent_at_ms"],NOW+16000)
            self.assertEqual(quotes[-1],NOW+16000)
            self.assertEqual(order[-3:],["book","telegram","telegram"])
            for t in v1+v2:
                p=t["journal_json"]
                self.assertEqual(p["common_decision_ms"],NOW+16000)
                self.assertEqual(p["quote_source_ms"],NOW+16000)
                self.assertEqual(t["sent_at_ms"],NOW+16000)
            # F-01: V1 must NOT receive V2's decision_policy_version overwrite, while V2 does.
            for t in v1:
                self.assertNotIn("decision_policy_version", t["journal_json"])
            for t in v2:
                self.assertEqual(t["journal_json"]["decision_policy_version"], "pro-common-quote-v1")
            self.assertFalse(hasattr(r, "pro_final_zones"))
        finally:
            r.close()

    def test_frozen_v1_invariance_against_thin_book_htf_wall_stop_atr_drift_and_v2_toggle(self):
        # F-01: standard-pro-v1 selection/execution must be 100% invariant to:
        #   - thin final book (< 2500 USDT)
        #   - opposing 4h/1d HTF confluence wall
        #   - stop_atr drift on final book (risk/atr5 outside final_pro_checks 0.55..2.50 but inside cfg)
        #   - toggling standard_pro_v2_shadow on vs off
        def run_case(v2_enabled, final_book_mutator=None, opposing_zones=None,
                     pro_v2_path_engine=False, pro_path_shadow=False, contract_type="PERPETUAL"):
            eth = _v2_snapshot("LONG", setup="sfp")
            btc = _v2_snapshot("LONG", setup="vcp")
            final_eth = copy.deepcopy(eth["book"])
            final_btc = copy.deepcopy(btc["book"])
            if final_book_mutator:
                final_book_mutator(final_eth, final_btc, eth, btc)
            class Client:
                def symbol_info(self):
                    return {
                        "ETHUSDT": {"contractType": contract_type,
                                    "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01"}]},
                        "BTCUSDT": {"contractType": "PERPETUAL",
                                    "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01"}]},
                    }
                def scalp_snapshot(self, symbol, asof, deadline=None):
                    return copy.deepcopy(btc if symbol == "BTCUSDT" else eth)
                def premium_index_map(self, asof):
                    return {s: {"funding_rate": 0.0, "premium_bps": 0.0,
                                "premium_observed_ms": NOW,
                                "next_funding_time_ms": NOW + 3_600_000,
                                "funding_interval_hours": 8}
                            for s in ("ETHUSDT", "BTCUSDT")}
                def get(self, path, **kwargs):
                    if path.endswith("/time"):
                        return {"serverTime": NOW}
                    if path.endswith("bookTicker"):
                        return [dict(final_eth, symbol="ETHUSDT", time=NOW),
                                dict(final_btc, symbol="BTCUSDT", time=NOW)]
                    return {}
            cfg = _pro_cfg(symbols=("ETHUSDT", "BTCUSDT"), dry_run=False,
                           pro_telegram_enabled=False,
                           standard_pro_v2_shadow=v2_enabled,
                           pro_v2_path_engine_enabled=pro_v2_path_engine,
                           pro_path_shadow_enabled=pro_path_shadow,
                           min_stop_atr=0.4, max_stop_atr=3.0,
                           telegram_token="tok", telegram_chat_id="chat", database_url="")
            with patch("scalp_sentinel.main.Cooldowns", side_effect=lambda *a: Cooldowns("", True)):
                r = Runner(cfg, Client())
            try:
                zones_ret = opposing_zones if opposing_zones is not None else []
                with patch("scalp_sentinel.main.time.time", return_value=NOW / 1000), \
                     patch("scalp_sentinel.main.detect_confluences", return_value=zones_ret), \
                     patch("scalp_sentinel.main.send_telegram"), \
                     patch.object(r, "standard_maintenance"), \
                     patch.object(r, "proximity_context_tick"):
                    r.tick(NOW)
                self.assertFalse(hasattr(r, "pro_final_zones"))
                return list(r.journal.memory_trades)
            finally:
                r.close()

        # 1. Baseline toggle: V1 trades are identical whether V2 shadow is on or off.
        base_off = [t for t in run_case(False) if t["cohort"] == PRO_COHORT]
        base_on = [t for t in run_case(True) if t["cohort"] == PRO_COHORT]
        self.assertEqual(len(base_off), 2)
        self.assertEqual(
            [(t["symbol"], t["side"], t["entry_price"], t["stop_price"], t["tp1_price"], t["tp2_price"],
              t["journal_json"]["quality_score"]) for t in base_off],
            [(t["symbol"], t["side"], t["entry_price"], t["stop_price"], t["tp1_price"], t["tp2_price"],
              t["journal_json"]["quality_score"]) for t in base_on],
        )
        # V1 carries observed funding schedule metadata without changing selection.
        for t in base_on:
            self.assertEqual(t["journal_json"]["funding_next_time_ms"], NOW + 3_600_000)
            self.assertEqual(t["journal_json"]["funding_interval_hours"], 8)
            self.assertNotIn("decision_policy_version", t["journal_json"])

        # 2. Thin final book (< 2500 USDT): blocks V2 via pro_final_thin_book, must NOT block V1!
        def thin_book(f_eth, f_btc, _eth, _btc):
            f_eth["bidQty"] = "1"
            f_btc["bidQty"] = "1"
        thin_trades = run_case(True, final_book_mutator=thin_book)
        self.assertEqual(len([t for t in thin_trades if t["cohort"] == PRO_COHORT]), 2)
        self.assertEqual(len([t for t in thin_trades if t["cohort"] == PRO_V2_COHORT]), 0)

        # 3. Opposing 4h/1d HTF wall directly ahead: blocks V2, must NOT leak into V1!
        wall = [{"side": "SHORT", "zone_low": 100.1, "zone_high": 100.8, "atr": 0.8}]
        wall_trades = run_case(True, opposing_zones=wall)
        self.assertEqual(len([t for t in wall_trades if t["cohort"] == PRO_COHORT]), 2)
        self.assertEqual(len([t for t in wall_trades if t["cohort"] == PRO_V2_COHORT]), 0)

        # 4. Stop/ATR drift on final book: V1 allows prepare_standard (min_stop_atr=0.4),
        #    while V2's final_pro_checks enforces strict risk/atr5 >= 0.55.
        def drift_book(f_eth, f_btc, eth, btc):
            # Shift final bid slightly lower (within max_entry_drift_atr=0.30) to shrink risk.
            f_eth["bidPrice"] = str(round(float(f_eth["bidPrice"]) - 0.10, 2))
            f_eth["askPrice"] = str(round(float(f_eth["bidPrice"]) + 0.01, 2))
        drift_off = [t for t in run_case(False, final_book_mutator=drift_book) if t["cohort"] == PRO_COHORT]
        drift_on = [t for t in run_case(True, final_book_mutator=drift_book) if t["cohort"] == PRO_COHORT]
        self.assertEqual(len(drift_off), len(drift_on))
        self.assertEqual(len(drift_on), 2)

        # 5. PRO_V2_PATH_ENGINE_ENABLED activates paper-path-v3 ONLY on V2, never V1.
        pe_trades = run_case(True, pro_v2_path_engine=True)
        for t in pe_trades:
            if t["cohort"] == PRO_V2_COHORT:
                self.assertEqual(t["journal_json"]["execution_version"], "paper-path-v3")
            elif t["cohort"] == PRO_COHORT:
                self.assertNotIn("execution_version", t["journal_json"])

        # 6. PRO_PATH_SHADOW_ENABLED records silent standard-pro-v1-cq-v3 without mutating V1.
        ps_trades = run_case(True, pro_path_shadow=True)
        cq_arms = [t for t in ps_trades if t["cohort"] == "standard-pro-v1-cq-v3"]
        self.assertEqual(len(cq_arms), 2)
        for t in cq_arms:
            self.assertEqual(t["journal_json"]["decision_policy_version"], "pro-common-quote-v1")
            self.assertEqual(t["journal_json"]["notification_delivery"], "silent")
        for t in ps_trades:
            if t["cohort"] == PRO_COHORT:
                self.assertNotIn("decision_policy_version", t["journal_json"])

        # 7. F-15: TRADIFI_PERPETUAL contractType is accepted in standard_tick.
        tradfi_trades = run_case(True, contract_type="TRADIFI_PERPETUAL")
        self.assertIn("ETHUSDT", {t["symbol"] for t in tradfi_trades if t["cohort"] == PRO_COHORT})


if __name__=="__main__":
    unittest.main()
