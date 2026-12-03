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

    def test_closed_history_rejects_nan_and_corrupted_ohlcv(self):
        # F-12: NaN 4h close or invalid OHLCV must be rejected by closed_history/validate_context.
        for bad_idx, bad_val in ((4, "NaN"), (3, "0"), (3, "-5"), (2, "90"), (5, "-1")):
            with self.subTest(bad_idx=bad_idx, bad_val=bad_val):
                snap = fixture()
                snap["4h"][-1][bad_idx] = bad_val
                self.assertFalse(closed_history(snap["4h"], DURATIONS["4h"], NOW, 60))
                reasons, _ = validate_context("BTCUSDT", snap, None, premium(), [])
                self.assertIn("pro2_missing_or_stale_4h", reasons)

    def test_assess_pro_v2_strict_passing_integration_path(self):
        from test_standard_pro_v2 import _v2_snapshot
        snap = _v2_snapshot("LONG", setup="sfp")
        btc = _v2_snapshot("LONG", setup="vcp")
        # Align snapshot asof_ms to a Wednesday with full closed 5m/15m/1h/4h/1d history and quote volume.
        asof = snap["asof_ms"]
        for tf, dur in DURATIONS.items():
            if tf not in snap:
                snap[tf] = rows(dur, 100, asof)
                btc[tf] = rows(dur, 100, asof)
        # Ensure 5m/15m/1h bars have consistent non-zero quote volume for UTC session VWAP.
        for s in (snap, btc):
            for tf in ("5m", "15m", "1h"):
                for r in s[tf]:
                    if float(r[7]) == 0:
                        r[7] = str(float(r[4]) * float(r[5]))
            # Ensure 1d covers previous day and Monday (use 100 daily bars aligned to asof).
            s["1d"] = rows(DURATIONS["1d"], 100, asof)
        cfg = replace(_pro_cfg(), pro_strict_context_enabled=True)
        signals, reasons = assess_pro_v2("ETHUSDT", snap, "0.01", btc, cfg,
                                         premium_info=premium(asof), confluence_zones=[],
                                         context_decision_ms=asof)
        self.assertEqual(reasons, [])
        self.assertTrue(signals)
        sfp = next(s for s in signals if s.side == "LONG" and s.strategy_version == "pro-sfp-v2")
        self.assertEqual(sfp.research["selector_context_version"], "pro-context-v1")
        self.assertIn("PDL", sfp.research["utc_reference_levels"])


if __name__=="__main__":
    unittest.main()
