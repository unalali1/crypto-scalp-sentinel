"""Direct Telegram HTTP classification and runner delivery->uncertain DB transition tests."""
import copy
import unittest
from unittest.mock import Mock, patch
import requests

from scalp_sentinel.journal import Journal
from scalp_sentinel.main import Runner
from scalp_sentinel.notifier import TelegramRejected, send_telegram
from scalp_sentinel.standard_shadow_pro_v2 import PRO_V2_COHORT
from scalp_sentinel.storage import Cooldowns
from test_standard_forward import NOW as FWD_NOW, settings as fwd_settings, signal as fwd_signal, snap as fwd_snap
from test_standard_pro import NOW as PRO_NOW, _pro_cfg
from test_standard_pro_v2 import _v2_snapshot


class SendTelegramTests(unittest.TestCase):
    def _mock_response(self, status_code, payload=None, json_exc=None):
        resp = Mock()
        resp.status_code = status_code
        if json_exc is not None:
            resp.json.side_effect = json_exc
        else:
            resp.json.return_value = payload
        return resp

    def test_http_200_ok_true_succeeds(self):
        resp = self._mock_response(200, {"ok": True, "result": {"message_id": 1}})
        with patch("scalp_sentinel.notifier.requests.post", return_value=resp):
            send_telegram("tok", "chat", "hello")

    def test_http_200_ok_false_is_unknown_delivery(self):
        resp = self._mock_response(200, {"ok": False})
        with patch("scalp_sentinel.notifier.requests.post", return_value=resp):
            with self.assertRaises(RuntimeError) as ctx:
                send_telegram("tok", "chat", "hello")
            self.assertNotIsInstance(ctx.exception, TelegramRejected)

    def test_http_400_401_403_429_ok_false_raise_telegram_rejected(self):
        for code in (400, 401, 403, 429):
            with self.subTest(status=code):
                resp = self._mock_response(code, {"ok": False, "description": "bad"})
                with patch("scalp_sentinel.notifier.requests.post", return_value=resp):
                    with self.assertRaises(TelegramRejected):
                        send_telegram("tok", "chat", "hello")

    def test_http_408_and_500_raise_uncertain_runtime_error_not_rejected(self):
        for code in (408, 500, 502, 503):
            with self.subTest(status=code):
                resp = self._mock_response(code, {"ok": False, "description": "server"})
                with patch("scalp_sentinel.notifier.requests.post", return_value=resp):
                    with self.assertRaises(RuntimeError) as ctx:
                        send_telegram("tok", "chat", "hello")
                    self.assertNotIsInstance(ctx.exception, TelegramRejected)

    def test_malformed_json_non_dict_json_and_timeout_raise_uncertain(self):
        with patch("scalp_sentinel.notifier.requests.post",
                   return_value=self._mock_response(200, json_exc=ValueError("bad json"))):
            with self.assertRaises(RuntimeError) as ctx:
                send_telegram("tok", "chat", "hello")
            self.assertNotIsInstance(ctx.exception, TelegramRejected)

        for payload in (["not", "a", "dict"], "plain", 123, None):
            with self.subTest(payload=payload):
                with patch("scalp_sentinel.notifier.requests.post",
                           return_value=self._mock_response(200, payload)):
                    with self.assertRaises(RuntimeError) as ctx:
                        send_telegram("tok", "chat", "hello")
                    self.assertNotIsInstance(ctx.exception, TelegramRejected)

        with patch("scalp_sentinel.notifier.requests.post",
                   side_effect=requests.Timeout("timed out")):
            with self.assertRaises(RuntimeError) as ctx:
                send_telegram("tok", "chat", "hello")
            self.assertNotIsInstance(ctx.exception, TelegramRejected)


class RunnerDeliveryTransitionTests(unittest.TestCase):
    def _runner_for_pro_v2(self, eth):
        class Client:
            def symbol_info(self):
                return {"ETHUSDT": {"contractType": "PERPETUAL",
                                    "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01"}]}}
            def scalp_snapshot(self, symbol, asof, deadline=None):
                return copy.deepcopy(eth)
            def premium_index_map(self, asof):
                return {"ETHUSDT": {"funding_rate": -0.0001, "premium_bps": 0.0,
                                    "premium_observed_ms": PRO_NOW,
                                    "next_funding_time_ms": PRO_NOW + 3_600_000,
                                    "funding_interval_hours": 8}}
            def get(self, path, **kwargs):
                if path.endswith("/time"):
                    return {"serverTime": PRO_NOW}
                if path.endswith("bookTicker"):
                    return [dict(eth["book"], symbol="ETHUSDT", time=PRO_NOW)]
                return {}
        from dataclasses import replace
        cfg = replace(_pro_cfg(symbols=("ETHUSDT",), dry_run=False, pro_telegram_enabled=True,
                               standard_pro_v2_shadow=True,
                               pro_telegram_cohort=PRO_V2_COHORT,
                               telegram_token="tok", telegram_chat_id="chat", database_url=""),
                      standard_pro_shadow=False)
        with patch("scalp_sentinel.main.Cooldowns", side_effect=lambda *a: Cooldowns("", True)):
            r = Runner(cfg, Client())
        r.snapshots = {"ETHUSDT": copy.deepcopy(eth), "BTCUSDT": _v2_snapshot("LONG", setup="vcp")}
        r.exchange = Client().symbol_info()
        return r

    def test_finalize_pro_batches_transitions_to_uncertain_on_error_and_failed_on_reject(self):
        # Kills M6a: finalize_pro_batches must transition notification_delivery to
        # 'uncertain' on generic errors and 'failed' on TelegramRejected.
        for exc, expected in (
            (RuntimeError("network drop"), "uncertain"),
            (TelegramRejected("HTTP 400"), "failed"),
            (None, "sent"),
        ):
            with self.subTest(expected=expected):
                eth = _v2_snapshot("LONG", setup="sfp")
                r = self._runner_for_pro_v2(eth)
                try:
                    batch = r.run_pro_v2_shadows(["ETHUSDT"], {}, [], PRO_NOW, collect_only=True)
                    self.assertTrue(batch[1])
                    side_effect = exc if exc is not None else None
                    with patch("scalp_sentinel.main.send_telegram", side_effect=side_effect), \
                         patch("scalp_sentinel.main.time.time", return_value=PRO_NOW / 1000):
                        r.finalize_pro_batches([batch])
                    trades = [t for t in r.journal.memory_trades if t["cohort"] == PRO_V2_COHORT]
                    self.assertEqual(len(trades), 1)
                    self.assertEqual(trades[0]["journal_json"]["notification_delivery"], expected)
                    if expected == "sent":
                        self.assertIn("telegram_ack_ms", trades[0]["journal_json"])
                    else:
                        self.assertNotIn("telegram_ack_ms", trades[0]["journal_json"])
                finally:
                    r.close()

    def test_deliver_transitions_claim_to_uncertain_on_telegram_exception(self):
        # Kills M6c: Runner.deliver must record 'uncertain' delivery state on exception.
        cfg = fwd_settings(database_url="", dry_run=False, telegram_token="tok",
                           telegram_chat_id="chat", standard_exit_shadows=False)
        client = Mock()
        client.get.return_value = fwd_snap()["book"]
        with patch("scalp_sentinel.main.Cooldowns", side_effect=lambda *a: Cooldowns("", True)):
            r = Runner(cfg, client)
        try:
            r.snapshots = {"TEST": fwd_snap()}
            transitions = []
            orig_delivery = r.journal.delivery
            def spy_delivery(cohort, sig, status):
                transitions.append((cohort, sig.setup_id, status))
                return orig_delivery(cohort, sig, status)
            r.journal.delivery = spy_delivery
            with patch("scalp_sentinel.main.time.time", return_value=FWD_NOW / 1000), \
                 patch("scalp_sentinel.main.send_telegram", side_effect=RuntimeError("timeout")):
                with self.assertRaises(RuntimeError):
                    r.deliver([fwd_signal()], "primary", FWD_NOW)
            self.assertEqual(len(transitions), 1)
            self.assertEqual(transitions[0][0], "primary")
            self.assertEqual(transitions[0][2], "uncertain")
        finally:
            r.close()


if __name__ == "__main__":
    unittest.main()
