import unittest
from unittest.mock import patch, Mock
from scalp_sentinel import notifier
from scalp_sentinel.forward_report import sfp_study_summary
from scalp_sentinel.journal import Journal
from scalp_sentinel.sfp_research import make_arms, ARM_NAMES
from scalp_sentinel.standard_shadow_pro_v2 import assess_pro_v2
from scalp_sentinel.tracker import advance_trade
from test_standard_pro import NOW, _pro_cfg
from test_standard_pro_v2 import _v2_snapshot


class ShadowStudy(unittest.TestCase):
    def test_muting_is_transport_level(self):
        with patch.dict("os.environ", {"TELEGRAM_MUTED":"true"}), patch.object(notifier.requests,"post") as post:
            with self.assertRaisesRegex(RuntimeError,"disabled"):
                notifier.send_telegram("synthetic","synthetic","not sent")
            post.assert_not_called()

    def test_fresh_quote_pairs_and_separate_cost_record(self):
        cfg=_pro_cfg()
        snapshot=_v2_snapshot()
        signals,_=assess_pro_v2("ETHUSDT",snapshot,"0.01",_v2_snapshot(setup="vcp"),cfg)
        parent=next(s for s in signals if s.side=="LONG" and s.strategy_version=="pro-sfp-v2")
        with patch("scalp_sentinel.sfp_research._room_r",return_value=1.2):
            arms,reason=make_arms(parent,snapshot,snapshot["book"],NOW,cfg)
        self.assertIsNone(reason)
        self.assertEqual([s.journal["study_arm"] for _,s,_ in arms],list(ARM_NAMES))
        self.assertEqual([s.journal["fill_delay_ms"] for _,s,_ in arms][:3],[30000,60000,120000])
        self.assertFalse(arms[3][2])
        self.assertTrue(arms[0][2])
        self.assertNotIn("research_execution_version",getattr(parent,"journal",{}))
        j=Journal()
        j.add_sfp_research_arms(arms,NOW)
        j.add_sfp_research_arms(arms,NOW)
        self.assertEqual(len(j.memory_trades),6)
        report=sfp_study_summary(j.memory_trades,0,NOW)["arms"]
        self.assertEqual(report["standard-pro-sfp-study-v1-room30"]["veto"],1)
        self.assertEqual(report["standard-pro-sfp-study-v1-room30"]["net_r_low_per_decided_idea"],0)

    def test_research_hold_exits_without_counting_later_candle_extremes(self):
        t=dict(status="OPEN",side="LONG",strategy_version="test",entry_price=100.,
               stop_price=99.,tp1_price=101.,tp2_price=102.,last_checked_ms=0,
               filled_at_ms=0,sent_at_ms=0,journal_json=dict(cost_model="paper-v2",
               research_execution_version="sfp-study-v1",max_hold_ms=60000,fee_bps=0,exit_friction_bps=0))
        r=advance_trade(t,[[60000,100,107,97,104]])
        self.assertEqual(r["status"],"TIMEOUT")
        self.assertIsNone(r["journal_json"].get("mfe_r"))

    def test_unfilled_limit_touch_does_not_survive_target_hit(self):
        t=dict(status="AWAITING_ENTRY",side="LONG",strategy_version="test",entry_price=100.,
               stop_price=99.,tp1_price=101.,tp2_price=102.,last_checked_ms=0,
               filled_at_ms=None,sent_at_ms=0,journal_json=dict(cost_model="paper-v2",
               research_execution_version="sfp-study-v1",fill_penetration=.1,entry_mode="passive_limit",
               invalidate_target_before_entry=True,fee_bps=0,exit_friction_bps=0))
        self.assertEqual(advance_trade(t,[[60000,100.5,101.5,100.,101.]])["status"],"INVALIDATED")
