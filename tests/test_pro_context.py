import copy
import unittest
from dataclasses import replace
from datetime import datetime, timezone

from scalp_sentinel.pro_context import validate_context, reference_levels, closed_history, DURATIONS
from scalp_sentinel.standard_shadow_pro_v2 import assess_pro_v2
from test_standard_pro import _pro_cfg

DAY=86400000
MONDAY=int(datetime(2026,11,30,tzinfo=timezone.utc).timestamp()*1000)
NOW=MONDAY+2*DAY+600000


def rows(duration,n,asof=NOW):
    end=asof//duration*duration
    return [[t,"100","102","98","100","10",t+duration-1,"1000"]
            for t in range(end-n*duration,end,duration)]


def fixture(asof=NOW):
    snap={tf:rows(d,100,asof) for tf,d in DURATIONS.items()}
    snap["asof_ms"]=asof
    return snap


def premium(asof=NOW):
    return dict(funding_rate=.0001,premium_bps=.2,
                premium_observed_ms=asof,next_funding_time_ms=asof+3600000)


class StrictContextTests(unittest.TestCase):
    def test_complete_context_and_utc_references(self):
        snap=fixture()
        reasons,ctx=validate_context("ETHUSDT",snap,copy.deepcopy(snap),premium(),[])
        self.assertEqual(reasons,[])
        self.assertEqual(ctx["vwap"],100)
        self.assertEqual(ctx["levels"],dict(PDL=98,PDH=102,Monday_LOW=98,Monday_HIGH=102))
        self.assertEqual(ctx["selector_context_version"],"pro-context-v1")

    def test_missing_context_not_neutral(self):
        snap=fixture()
        del snap["4h"]
        reasons,_=validate_context("ETHUSDT",snap,None,None,None)
        self.assertIn("pro2_missing_or_stale_4h",reasons)
        self.assertIn("pro2_missing_or_stale_btc",reasons)
        self.assertIn("pro2_missing_or_stale_funding",reasons)
        self.assertIn("pro2_missing_mtf_evaluation",reasons)
        cfg=replace(_pro_cfg(),pro_strict_context_enabled=True)
        signals,reasons=assess_pro_v2("ETHUSDT",snap,"0.01",None,cfg)
        self.assertEqual(signals,[])
        self.assertIn("pro2_missing_or_stale_funding",reasons)

    def test_monday_not_previous_week_or_unfinished_day(self):
        monday=MONDAY+600000
        levels=reference_levels(fixture(monday),monday)
        self.assertEqual(set(levels),{"PDL","PDH"})
        wednesday=fixture()
        wednesday["1d"]=[r for r in wednesday["1d"] if r[0]!=MONDAY]
        wednesday["1h"]=[r for r in wednesday["1h"] if r[0]!=MONDAY+3600000]
        self.assertNotIn("Monday_LOW",reference_levels(wednesday,NOW))
        reasons,_=validate_context("BTCUSDT",wednesday,None,premium(),[])
        self.assertIn("pro2_missing_completed_monday",reasons)

    def test_stale_btc_and_unclosed_htf_rejected(self):
        snap=fixture()
        btc=fixture(NOW-300000)
        snap["4h"][-1][6]+=14400000
        reasons,_=validate_context("ETHUSDT",snap,btc,premium(),[])
        self.assertIn("pro2_missing_or_stale_btc",reasons)
        self.assertIn("pro2_missing_or_stale_4h",reasons)

    def test_funding_source_time_uses_decision_not_candle_cutoff(self):
        snap=fixture()
        p=premium(NOW+16000)
        reasons,_=validate_context("BTCUSDT",snap,None,p,[],NOW+16000)
        self.assertEqual(reasons,[])
        reasons,_=validate_context("BTCUSDT",snap,None,p,[],NOW)
        self.assertIn("pro2_missing_or_stale_funding",reasons)


if __name__=="__main__":
    unittest.main()
