import unittest
from unittest.mock import Mock, patch

import requests

from delivery import DeliveryError, Policy, Result, post


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.state = {}
        self.policy = Policy(self.state, Mock(), lambda: self.now)
        sleeper = patch("delivery.sleep", side_effect=self.advance)
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def advance(self, seconds):
        self.now += seconds

    def run_event(self, send, version=1, **kwargs):
        return self.policy.run(self.state, "start:1", version, send, **kwargs)

    def test_connect_timeout_budget(self):
        with patch("delivery.requests.post", side_effect=requests.ConnectTimeout()) as http:
            for _ in range(3):
                with self.assertRaisesRegex(DeliveryError, "retry exhausted"):
                    self.run_event(lambda: post("tg", "mock"))
            self.assertEqual(http.call_count, 5)
            self.assertEqual(self.sleep.call_count, 2)
            self.assertNotIn("_delivery_pending", self.state)

    def test_rate_limit_and_expiry(self):
        limit = Mock(status_code=429, headers={}, json=lambda: {"parameters": {"retry_after": 4}})
        ok = Mock(status_code=200, json=lambda: {"ok": True})
        with patch("delivery.requests.post", side_effect=[limit, ok, limit]) as http:
            self.run_event(lambda: post("tg", "mock"))
            self.sleep.assert_called_once_with(4)
            with self.assertRaises(DeliveryError):
                self.run_event(lambda: post("tg", "mock"), until=self.now + 2)
            self.assertEqual(http.call_count, 3)
            self.assertEqual(self.state["_delivery_limits"]["telegram"], 1008)

    def test_viber_rate_limit(self):
        limit = Mock(status_code=200, headers={"Retry-After": "25"}, json=lambda: {"status": 12})
        history = self.state.setdefault("_viber", {})
        with patch("delivery.requests.post", return_value=limit) as http:
            for _ in range(2):
                with self.assertRaisesRegex(DeliveryError, "DEFERRED"):
                    self.policy.run(history, "schedule:1", [], lambda: post("vb", "mock"))
            self.assertEqual(http.call_count, 1)
            self.sleep.assert_not_called()
            self.assertEqual(history["_delivery_limits"]["viber"], 1025)

    def test_changed_event_and_pruning(self):
        send = Mock(side_effect=DeliveryError("timeout", Result.UNKNOWN))
        with self.assertRaises(DeliveryError):
            self.run_event(send, until=1500)
        self.assertEqual(self.run_event(lambda: Result.SENT_TEXT, version=2), Result.SENT_TEXT)
        with self.assertRaises(DeliveryError):
            self.run_event(send, until=1500)
        self.advance(500)
        self.policy.prune(self.state)
        self.assertNotIn("_delivery_pending", self.state)

    def test_reminder_and_admin_delays(self):
        for event, delay in (("restore:1", 180), ("start:1", 180), ("admin:monitor", 600)):
            send = Mock(side_effect=[DeliveryError("timeout", Result.UNKNOWN), Result.SENT_TEXT])
            with self.assertRaises(DeliveryError):
                self.policy.run(self.state, event, "v", send)
            self.advance(delay - 1)
            with self.assertRaisesRegex(DeliveryError, "pending"):
                self.policy.run(self.state, event, "v", send)
            self.advance(1)
            self.assertEqual(self.policy.run(self.state, event, "v", send), Result.SENT_TEXT)
            self.assertEqual(send.call_count, 2)

    def test_media_rejection(self):
        for detail, media in (("Bad Request: PHOTO_INVALID_DIMENSIONS", True),
                              ("Bad Request: chat not found", False)):
            response = Mock(status_code=400, json=lambda: {"ok": False, "description": detail})
            with patch("delivery.requests.post", return_value=response), self.assertRaises(DeliveryError) as ctx:
                post("tg", "mock")
            self.assertEqual(ctx.exception.media, media)
