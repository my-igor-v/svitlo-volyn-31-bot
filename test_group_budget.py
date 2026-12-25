import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

import bot
import delivery
from test_platform_resilience import FakeAdminIO, Clock, DAY, ENV


def snapshot(age):
    fetched = Clock.now(bot.KYIV) - bot.timedelta(seconds=age)
    return json.dumps({"schema_version": 1, "fetched_at": fetched.isoformat(), "data": {}})


class GroupBudgetTests(unittest.TestCase):
    def test_limits(self):
        with patch("bot.monotonic", return_value=110):
            self.assertEqual(bot.delivery_deadline(100, 120), 205)
            self.assertEqual(bot.delivery_deadline(100, 300), 205)
            self.assertEqual(bot.delivery_deadline(100, 75), 160)
            self.assertEqual(bot.delivery_deadline(100, 120, 90), 140)

    def test_snapshot_boundaries(self):
        with (patch("bot.datetime", Clock), patch("bot.Path.read_text") as read,
              patch.dict(os.environ, LAPKA_SNAPSHOT_FILE="mock"),
              patch("bot.fetch_lapka_region") as fetch,
              patch("bot.extract_lapka_queue", return_value={}), redirect_stdout(StringIO())):
            for group in bot.SUPPORTED_GROUPS:
                for age in (0, 240, 299, 300):
                    read.return_value = snapshot(age)
                    self.assertEqual(bot.get_data("mock", group), {})
                for age in (-1, 300.01, 301):
                    read.return_value = snapshot(age)
                    with self.assertRaises(RuntimeError):
                        bot.get_data("mock", group)
                read.return_value = "bad json"
                with self.assertRaises(RuntimeError):
                    bot.get_data("mock", group)
            fetch.assert_not_called()

    def test_expired_snapshot_keeps_official(self):
        def monitor(now, group):
            Clock.offset = 2
            return ({DAY: dict(source="official", slots=[0]*48, updated=now.isoformat())},
                    {DAY: {"status": "verified", "age_seconds": 1}}, 1)

        for age in (299, 301):
            with (
                patch.object(Clock, "offset", 0), patch("bot.datetime", Clock),
                patch.dict(os.environ, dict(ENV, LAPKA_SNAPSHOT_FILE="mock"), clear=True),
                patch.object(sys, "argv", ["bot.py", "--group", "5.1"]),
                patch("bot.Path.read_text", return_value=snapshot(age)),
                patch("bot.fetch_lapka_region") as fetch,
                patch("bot.extract_lapka_queue", return_value={}),
                patch("bot.validate_lapka_data", return_value=({}, {"hasEmergency": True}, {})),
                patch("official_source.get_official_monitor", side_effect=monitor) as check,
                patch("bot.AdminIO", FakeAdminIO),
                patch("bot.load_state", side_effect=lambda path: {}),
                patch("bot.save_state") as save,
                patch("bot.run_platforms", side_effect=lambda names, handle: [
                    handle(name, bot.direct) for name in names]),
                patch("delivery.time", side_effect=lambda: Clock.now(bot.KYIV).timestamp()),
                patch("requests.sessions.Session.request", return_value=Mock(
                    status_code=200, json=lambda: {"ok": True, "status": 0})) as http,
                redirect_stdout(StringIO()),
            ):
                bot.main()
                check.assert_called_once()
                fetch.assert_not_called()
                self.assertEqual(http.call_count, 2)
                state = save.call_args.args[0]
                for history in (state, state["_viber"]):
                    self.assertIn(DAY, history)
                    self.assertNotIn("_emergency", history)

    def test_expiry_before_post(self):
        state = {}
        policy = delivery.Policy(state, Mock(), lambda: 99)
        policy.source_expiry["schedule"] = 100
        with patch("delivery.time", return_value=101), patch("requests.post") as http:
            with self.assertRaisesRegex(delivery.DeliveryError, "DEFERRED"):
                policy.run(state, "schedule:today", [], lambda: delivery.post("tg", "mock"))
            http.assert_not_called()
            self.assertEqual(state, {})
            self.assertEqual(policy.results[delivery.Result.DEFERRED], 1)

    def test_no_retry_past_deadline(self):
        state = {}
        policy = delivery.Policy(state, Mock(), lambda: 100)
        policy.deadline = 101
        send = Mock(side_effect=delivery.DeliveryError("connect", retry=1))
        with patch("delivery.monotonic", return_value=100), patch("delivery.sleep") as sleep:
            with self.assertRaisesRegex(delivery.DeliveryError, "budget"):
                policy.run(state, "emergency", True, send)
            send.assert_called_once()
            sleep.assert_not_called()
