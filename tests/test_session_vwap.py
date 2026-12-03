import unittest
from scalp_sentinel.session_vwap import utc_session_vwap, DAY_MS


def bar(start,duration,price,base=2,quote=None):
    return [start,str(price),str(price),str(price),str(price),str(base),
            start+duration-1,str(price*base if quote is None else quote)]


class SessionVWAPTests(unittest.TestCase):
    def test_midnight_and_single_new_day_bar(self):
        day=DAY_MS
        previous=bar(day-900000,900000,100)
        one=bar(day,300000,110)
        two=bar(day+300000,300000,120)
        s={"15m":[previous,bar(day,900000,999)],"5m":[one,two]}
        self.assertEqual(utc_session_vwap(s,day+300000),(110.0,0.0,True))
        self.assertEqual(utc_session_vwap(s,day+600000),(115.0,5.0,True))

    def test_exact_quote_volume_and_no_double_count(self):
        day=DAY_MS
        five=[bar(day+i*300000,300000,100+i,1,100+i) for i in range(4)]
        fifteen=bar(day,900000,999,3,303)
        v,sd,complete=utc_session_vwap({"5m":five,"15m":[fifteen]},day+1200000)
        self.assertEqual(v,101.5)
        self.assertTrue(complete)
        self.assertGreater(sd,0)

    def test_hole_explicitly_incomplete(self):
        v,_,complete=utc_session_vwap({"5m":[bar(DAY_MS+300000,300000,110)]},
                                      DAY_MS+600000)
        self.assertEqual(v,110)
        self.assertFalse(complete)

    def test_rejects_zero_price_bar_with_positive_base_and_zero_quote(self):
        with self.assertRaisesRegex(ValueError,"invalid session volume"):
            utc_session_vwap({"5m":[bar(DAY_MS,300000,110,base=5,quote=0)]},DAY_MS+300000)
        with self.assertRaisesRegex(ValueError,"invalid session volume"):
            utc_session_vwap({"5m":[bar(DAY_MS,300000,110,base=0,quote=500)]},DAY_MS+300000)


if __name__=="__main__":
    unittest.main()
