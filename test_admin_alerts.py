from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta
from io import StringIO
import os
from time import monotonic
import unittest
from unittest.mock import Mock, patch

import admin_alerts as admin
import bot
import history_artifacts
import state_sync
from delivery import DeliveryError, Result
from state_storage import StateError, validate_state
from test_platform_resilience import ENV

PRIVATE = dict(ENV, VIBER_ADMIN_CHANNEL_TOKEN="private", VIBER_ADMIN_SENDER_ID="superadmin")


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, PRIVATE, clear=True))
        self.log = self.enterContext(redirect_stdout(StringIO()))
        self.state = {"_emergency": False, "_viber": {"_emergency": False}}
        self.start = datetime(2026, 12, 25, 12, tzinfo=bot.KYIV)
        self.seconds = 0
        self.io = Mock(deadline=monotonic()+60, return_value=Result.SENT_TEXT)
        self.persist = Mock()
        self.router = self.new_router(self.state)

    def new_router(self, state):
        router = admin.Router(state, self.persist, lambda: self.start.timestamp()+self.seconds,
                              self.io, bot.send_admin)
        self.persist.policy = router.policy
        return router

    def observe(self, tg=None, vb=None, group="3.1", peer=None, cycle=None):
        return admin.observe(self.router, group, peer or {}, {"telegram": tg, "viber": vb},
                             {"telegram": "token", "viber": "second"}, cycle or self.seconds+1)

    def test_disabled_routes_and_probes(self):
        self.observe(tg="network", vb="network")
        self.seconds = 20000
        for name, other in (("telegram", "viber"), ("viber", "telegram")):
            for value in ("false", "invalid"):
                with patch.dict(os.environ, {name.upper() + "_ENABLED": value}):
                    self.router = self.new_router(self.state)
                    self.assertEqual(set(self.router.routes), {other})
                    self.io.reset_mock()
                    self.observe(**{"vb" if name == "telegram" else "tg": "isolated"})
                    self.io.assert_not_called()
                    self.assertTrue(self.router.notify("test", "admin:monitor", 1))
                    self.assertIs(self.io.call_args.args[0],
                                  bot.send_admin if other == "telegram" else admin.send_private_viber)

    def test_private_only(self):
        for token in ("", "first", "second", "test", " test "):
            self.assertNotIn("viber", admin.destinations(dict(PRIVATE, VIBER_ADMIN_CHANNEL_TOKEN=token)))
        self.assertNotIn("viber", admin.destinations(ENV))
        self.assertNotIn("viber", admin.destinations(dict(PRIVATE, VIBER_ADMIN_SENDER_ID="")))
        for address in ("", "-100123", "0", "junk"):
            self.assertNotIn("telegram", admin.destinations(dict(PRIVATE, MONITOR_ALERT_CHAT_ID=address)))
        self.assertEqual(self.router.routes["viber"], ("private", "superadmin"))

    def test_monitor_fallback_and_recovery(self):
        self.io.side_effect = [DeliveryError("401", block="token"), Result.SENT_TEXT, Result.SENT_TEXT]
        self.assertFalse(bot.monitor_watchdog(self.state, self.start, 900, {}, self.persist))
        self.assertEqual(self.state["_monitor_watchdog"]["reported_via"], "viber")
        self.assertEqual(self.io.call_args.args[2:], ("private", "superadmin"))
        self.assertFalse(bot.monitor_watchdog(self.state, self.start+timedelta(minutes=59), 4000, {}, self.persist))
        self.assertEqual(self.io.call_count, 2)
        self.new_router(self.state)
        self.assertFalse(bot.monitor_watchdog(self.state, self.start+timedelta(hours=1), 0, {}, self.persist))
        self.assertIs(self.io.call_args.args[0], admin.send_private_viber)
        self.assertNotIn("_monitor_watchdog", self.state)
        for event in ("admin:monitor", "admin:monitor-recovery"):
            receipt = self.state["_admin_methods"][event]
            self.assertEqual(receipt["delivery_method"], "SENT_TEXT")
            self.assertEqual(receipt["via"], "viber")
        validate_state(self.state)

    def test_lapka_intervals(self):
        for elapsed, calls in ((0, 0), (599, 0), (600, 1), (11399, 1), (11400, 2)):
            bot.lapka_watchdog(self.state, self.start+timedelta(seconds=elapsed), "mock", self.persist)
            self.assertEqual(self.io.call_count, calls)
        bot.lapka_watchdog(self.state, self.start+timedelta(seconds=11401), None, self.persist)
        self.assertEqual(self.io.call_count, 3)
        self.assertIs(self.io.call_args.args[0], bot.send_admin)

    def test_unknown_delayed_fallback(self):
        self.io.side_effect = [DeliveryError("secret-detail", Result.UNKNOWN), Result.SENT_TEXT]
        self.observe(vb="token")
        self.assertNotIn("_admin_methods", self.state)
        self.seconds = 599
        self.observe(vb="token")
        self.assertEqual(self.io.call_count, 1)
        self.assertNotIn("secret-detail", self.log.getvalue())
        validate_state(self.state)
        self.seconds = 600
        self.observe(vb="token")
        self.assertEqual(self.io.call_count, 2)
        self.assertIs(self.io.call_args.args[0], admin.send_private_viber)

    def test_real_delivery_only_for_channel_permissions(self):
        self.observe(tg="target")
        self.seconds = 901
        self.observe()
        self.assertEqual(self.io.call_count, 1)
        self.assertEqual(self.state["_platform_watchdog"]["telegram_channel"]["issue"], "target")
        self.observe(tg="ok")
        self.observe(tg="ok")
        self.assertEqual(self.io.call_count, 2)
        self.assertIn("відновлено", self.io.call_args.args[1])

    def test_no_healthy_probes_and_recovery(self):
        self.observe(tg="ok", vb="ok")
        self.observe()
        self.io.assert_not_called()
        self.observe(tg="network")
        self.seconds = 10
        self.observe(tg="network")
        self.assertEqual(self.io.call_count, 1)
        self.assertIs(self.io.call_args.args[0], admin.send_private_viber)
        self.seconds = 909
        self.observe()
        self.assertEqual(self.io.call_count, 1)
        self.seconds = 910
        self.io.side_effect = [True, Result.SENT_TEXT]
        self.observe()
        self.assertIs(self.io.call_args_list[-2].args[0], admin.probe)
        self.assertIs(self.io.call_args.args[0], admin.send_private_viber)
        self.seconds = 2000
        self.observe()
        self.assertEqual(self.io.call_count, 3)

    def test_dedup_across_groups(self):
        self.observe(tg="network", cycle=55)
        other = {"_emergency": False}
        self.seconds = 2
        self.router = self.new_router(other)
        self.observe(tg="network", group="5.1", peer=self.state, cycle=55)
        self.io.assert_not_called()
        self.seconds = 100
        self.observe(tg="network", group="5.1", peer=self.state, cycle=56)
        self.router = self.new_router(self.state)
        self.seconds = 102
        self.observe(tg="network", peer=other, cycle=56)
        self.assertEqual(self.io.call_count, 1)
        self.seconds = 104
        self.observe(tg="ok", peer=other)
        self.router = self.new_router(other)
        self.seconds = 106
        self.observe(tg="ok", group="5.1", peer=self.state)
        self.assertEqual(self.io.call_count, 2)

    def test_cooldown_and_independent_incidents(self):
        self.observe(tg="config", vb="target")
        self.seconds = 10799
        self.observe(tg="config", vb="target")
        self.assertEqual(self.io.call_count, 2)
        self.seconds = 10800
        self.observe(tg="config", vb="target")
        self.assertEqual(self.io.call_count, 3)
        self.seconds = 21600
        self.observe(tg="config", vb="target")
        self.assertEqual(self.io.call_count, 5)

    def test_rate(self):
        self.observe(vb="rate")
        self.seconds = 200
        self.observe(vb="rate")
        self.io.assert_not_called()
        self.seconds = 900
        self.observe(vb="rate")
        self.io.assert_called_once()

    def test_schema_merge_artifact(self):
        base = deepcopy(self.state)
        self.observe(tg="token", vb="target")
        validate_state(self.state)
        edits = history_artifacts.delta(base, self.state)
        self.assertEqual(history_artifacts.apply_delta(base, edits), self.state)
        remote = deepcopy(base)
        remote["_viber"]["_emergency"] = True
        merged = state_sync.merge_state(base, self.state, remote)
        self.assertEqual(merged["_platform_watchdog"], self.state["_platform_watchdog"])
        self.assertEqual(merged["_admin_methods"], self.state["_admin_methods"])
        self.assertTrue(merged["_viber"]["_emergency"])
        merged["_platform_watchdog"]["telegram"]["failures"] = False
        with self.assertRaises(StateError):
            validate_state(merged)

    def test_exhausted_admin_budget(self):
        io = admin.AdminIO(monotonic()-1)
        with patch("admin_alerts.Worker") as worker, self.assertRaises(DeliveryError):
            io(admin.probe, "telegram", "mock")
        worker.assert_not_called()

    def test_viber_account_blocks_require_public_delivery(self):
        for code in (7, 8, 9, 15, 18):
            with patch("requests.post", return_value=Mock(status_code=200, json=lambda: {"status": code})):
                with self.assertRaises(DeliveryError) as error:
                    admin.post("vb", "mock")
                self.assertEqual(error.exception.block, "target")
        self.observe(vb="target")
        self.seconds = 3600
        self.observe()
        self.io.assert_called_once()
        self.observe(vb="ok")
        self.assertEqual(self.io.call_count, 2)

    def test_no_route_no_recursive_alert(self):
        self.router.routes.clear()
        self.assertTrue(self.observe(tg="token"))
        self.io.assert_not_called()
        self.assertIn("::error::", self.log.getvalue())
        self.assertEqual(self.state["_platform_watchdog"]["telegram"]["via"], "github")

    def test_real_admin_payload_uses_private_token(self):
        with patch("requests.post", return_value=Mock(status_code=200, json=lambda: {"status": 0})) as http:
            self.assertEqual(admin.send_private_viber("message", "private", "superadmin"), Result.SENT_TEXT)
            self.assertEqual(http.call_args.kwargs["headers"]["X-Viber-Auth-Token"], "private")
            self.assertEqual(http.call_args.kwargs["json"]["from"], "superadmin")
            self.assertFalse(http.call_args.kwargs["allow_redirects"])

    def test_probe_strict_confirmation(self):
        with patch("requests.get", return_value=Mock(status_code=200, json=lambda: {"ok": 1})):
            self.assertFalse(admin.probe("telegram", "mock"))
        with patch("requests.post", return_value=Mock(status_code=200, json=lambda: {"status": False})):
            self.assertFalse(admin.probe("viber", "mock"))

    def test_github_diagnostics(self):
        with patch.dict(os.environ, GITHUB_STEP_SUMMARY="mock"), patch("builtins.open", unittest.mock.mock_open()) as out:
            admin.diagnostic("service unavailable", "error")
            self.assertIn("::error::service unavailable", self.log.getvalue())
            out().write.assert_called_once()
