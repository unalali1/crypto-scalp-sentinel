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
        finally:
            r.close()


if __name__=="__main__":
    unittest.main()
