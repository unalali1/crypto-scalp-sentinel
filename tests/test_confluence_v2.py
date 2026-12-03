import copy
import unittest
from unittest.mock import patch
from scalp_sentinel.confluence import (
    closed_context_rows, detect_confluences, nearby_confluence_alerts,
    observable_zones, fresh_context_price, _confirmed_pivots, PIVOT_RIGHT,
)
from scalp_sentinel.price_zones import detect_price_zones
from scalp_sentinel.journal import Journal

H=3600000
D=86400000
NOW=400*D


def bars(duration,n,asof=NOW,price=100):
    end=asof//duration*duration
    return [[t,str(price),str(price+2),str(price-2),str(price),"10",
             t+duration-1,"1000"] for t in range(end-n*duration,end,duration)]


class ConfluenceV2(unittest.TestCase):
    def test_confirmed_pivot_requires_right_bars(self):
        values=[10,9,8,7,6,5]+[6,7,8,9,10]
        self.assertNotIn(5,_confirmed_pivots(values[:-1],"low"))
        self.assertIn(5,_confirmed_pivots(values,"low"))
        self.assertEqual(PIVOT_RIGHT,5)

    def test_closed_history_rejects_stale_gap_and_bad_close(self):
        rows=bars(4*H,80)
        pending=bars(4*H,1,NOW+4*H)
        self.assertEqual(closed_context_rows(rows+pending,"4h",NOW),rows)
        self.assertEqual(closed_context_rows(rows[:-1],"4h",NOW),[])
        self.assertEqual(closed_context_rows(rows[:20]+rows[21:],"4h",NOW),[])
        bad=copy.deepcopy(rows); bad[-2][6]+=1
        self.assertEqual(closed_context_rows(bad,"4h",NOW),[])

    def test_confirmed_zone_geometry_not_moving_with_recent_atr(self):
        rows=bars(4*H,80)
        with patch("scalp_sentinel.confluence._series_divergences",return_value=[("LONG",65,["RSI","MACD"],9)]):
            a=detect_confluences("TEST",{"4h":rows},"0.01",asof_ms=NOW,max_age=24,max_distance_atr=None)[0]
            modified=copy.deepcopy(rows)
            for r in modified[71:]:
                r[2]="150"; r[3]="50"
            b=detect_confluences("TEST",{"4h":modified},"0.01",asof_ms=NOW,max_age=24,max_distance_atr=None)[0]
        self.assertEqual(a["alert_id"],b["alert_id"])
        self.assertEqual((a["zone_low"],a["zone_high"],a["atr"]),(b["zone_low"],b["zone_high"],b["atr"]))
        self.assertEqual(a["confirmation_ms"],rows[70][6]+1)

    def test_fresh_quote_not_stale_close_fallback(self):
        s={"book":{"bidPrice":"99","askPrice":"101","time":NOW},"5m":bars(5*60000,10)}
        self.assertEqual(fresh_context_price(s,NOW),100)
        self.assertIsNone(fresh_context_price(s,NOW+15001))
        self.assertIsNone(fresh_context_price({"5m":s["5m"]},NOW))

    def test_fib_and_sma_use_closed_history_and_stable_quote_independent_ids(self):
        snap={"book":{"bidPrice":"99","askPrice":"101"},"1h":bars(H,300),
              "4h":bars(4*H,300),"1d":bars(D,200)}
        a=detect_price_zones("TEST",snap,"0.01",asof_ms=NOW)
        labels={label for z in a for label in z["sources"]}
        self.assertIn("4H Fib 0.618",labels)
        self.assertIn("1H Fib 0.618",labels)
        self.assertIn("D SMA200",labels)
        modified=copy.deepcopy(snap)
        modified["book"]={"bidPrice":"119","askPrice":"121"}
        modified["4h"]+=bars(4*H,1,NOW+4*H,500)
        b=detect_price_zones("TEST",modified,"0.01",asof_ms=NOW)
        self.assertEqual([(z["zone_id"],z["center"],z["sources"]) for z in a],
                         [(z["zone_id"],z["center"],z["sources"]) for z in b])
        modified["4h"]=modified["4h"][2:]
        c=detect_price_zones("TEST",modified,"0.01",asof_ms=NOW)
        self.assertFalse(any("4H Fib" in source for z in c for source in z["sources"]))

    def test_context_response_horizons_closed_missing_and_short_mirror(self):
        from scalp_sentinel.confluence import context_response
        start=NOW+H
        rows=bars(H,24,start+24*H,price=102)
        a={"detected_ms":NOW+1000,"context_details":{"price":100,"atr1h":2,"side":"LONG"}}
        response=context_response(a,rows,start+4*H)
        self.assertEqual(response["start_ms"],start)
        self.assertEqual(response["horizons"]["1"]["directional_close_atr"],1)
        self.assertEqual(response["horizons"]["4"]["favorable_excursion_atr"],2)
        self.assertEqual(response["horizons"]["24"]["status"],"not_mature")
        a["context_details"]["side"]="SHORT"
        short=context_response(a,rows,start+24*H)
        self.assertEqual(short["horizons"]["24"]["directional_close_atr"],-1)
        self.assertEqual(short["horizons"]["24"]["adverse_excursion_atr"],2)
        missing=context_response(a,rows[:1]+rows[2:],start+24*H)
        self.assertEqual(missing["horizons"]["4"]["status"],"missing_or_invalid_history")

    def test_distant_observation_rearms_and_near_quote_does_not(self):
        zone=dict(alert_id="TEST:4h:LONG:1",symbol="TEST",timeframe="4h",side="LONG",
                  zone_low=99,zone_high=101,atr=2,indicators=["RSI","MACD"])
        zones=observable_zones([zone])
        j=Journal()
        def visit(spot,t):
            j.observe_price_zones("TEST",zones,spot,t)
            snap={"5m":bars(300000,6,price=spot+1)}
            found=nearby_confluence_alerts("TEST",snap,"0.01",zones=[zone],price=spot)
            return [z for z in found if j.claim_price_zone(z,t)]
        self.assertEqual(len(visit(100,NOW)),1)
        self.assertEqual(visit(102,NOW+31*60000),[])
        self.assertEqual(visit(100,NOW+32*60000),[])
        self.assertEqual(visit(105,NOW+33*60000),[])
        self.assertEqual(len(visit(100,NOW+34*60000)),1)
        state=j.memory_price_zone_state[("TEST",zone["alert_id"])]
        self.assertEqual(state["rearm_count"],1)

if __name__=="__main__":
    unittest.main()
