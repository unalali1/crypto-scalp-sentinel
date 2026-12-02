import unittest
from unittest.mock import patch, Mock

from scalp_sentinel.exchange_clock import ExchangeClock


class ExchangeClockTests(unittest.TestCase):
    def test_local_clock_ahead_does_not_close_future_candles(self):
        close=900000
        clock=ExchangeClock(close-10000,10,10.2,close+3000)
        self.assertAlmostEqual(clock.offset_ms,-12900,delta=2)
        for timeframe in (300000,900000):
            with self.subTest(timeframe=timeframe):
                opened=close-timeframe
                self.assertFalse(clock.closed(opened+timeframe,monotonic_now=10.2))
                self.assertTrue(clock.closed(opened+timeframe,monotonic_now=20.6))

    def test_quote_age_uses_worst_rtt_bound(self):
        clock=ExchangeClock(100000,10,10.4,113000)
        self.assertTrue(clock.quote_fresh(86000,monotonic_now=10.4))
        self.assertFalse(clock.quote_fresh(85200,monotonic_now=10.4))

    def test_measure_and_monotonic_progress_ignore_wall_jump(self):
        client=Mock()
        client.get.return_value={"serverTime":100000}
        with patch("scalp_sentinel.exchange_clock.time.monotonic",side_effect=[1.0,1.1]), \
             patch("scalp_sentinel.exchange_clock.time.time",return_value=113):
            c=ExchangeClock.measure(client)
        self.assertEqual(c.bounds(2.1),(101000,101100))
        client.get.assert_called_once_with("/fapi/v1/time")


if __name__=="__main__":
    unittest.main()
