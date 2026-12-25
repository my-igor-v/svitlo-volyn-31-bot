import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from unittest.mock import Mock, patch

import requests

import bot


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 25, 10, 20, tzinfo=tz)


DAY = "2026-12-25"
ENV = dict(
    GITHUB_ACTIONS="true", GROUP_5_1_ENABLED="true", LAPKA_API_KEY="mock",
    TELEGRAM_BOT_TOKEN="telegram", TELEGRAM_CHAT_ID_5_1="-100123456",
    VIBER_CHANNEL_TOKEN="first", VIBER_SENDER_ID="one",
    VIBER_CHANNEL_TOKEN_5_1="second", VIBER_SENDER_ID_5_1="two",
    VIBER_TEST_CHANNEL_TOKEN="test", MONITOR_ALERT_BOT_TOKEN="admin",
    MONITOR_ALERT_CHAT_ID="123",
)


class ResilienceTests(unittest.TestCase):
    def cycle(self, group, state, env, bad=None, failure=None, event="emergency"):
        slots = [0] * 48
        if event in ("start", "photo"):
            slots[21] = 1
        if event == "restore":
            slots[20] = 1
        official = {DAY: dict(source="official", slots=slots, updated=DAY + "T10:00:00+02:00")}
        monitor = (official, {DAY: {"status": "verified"}}, 1800 if event == "admin" else 0)
        calls = []
        log = StringIO()

        def save(data, path):
            state.clear()
            state.update(json.loads(json.dumps(data)))

        def request(method, url, **kwargs):
            payload = kwargs.get("data") or kwargs.get("json", {})
            platform = "tg" if "api.telegram.org" in url else "vb"
            if payload.get("chat_id") == "123":
                platform = "admin"
            calls.append((platform, method, payload))
            if platform == bad:
                if isinstance(failure, Exception):
                    raise failure
                if isinstance(failure, int):
                    return Mock(ok=False, status_code=failure)
                return Mock(ok=True, status_code=200, json=lambda: failure)
            return Mock(ok=True, status_code=200, json=lambda: {"ok": True, "status": 0})

        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(sys, "argv", ["bot.py", "--group", group]),
            patch("bot.datetime", Clock),
            patch("bot.get_data", return_value={}),
            patch("bot.validate_lapka_data", return_value=({}, {"hasEmergency": event == "emergency"}, {})),
            patch("official_source.get_official_monitor", return_value=monitor),
            patch("bot.load_state", side_effect=lambda path: json.loads(json.dumps(state))),
            patch("bot.save_state", side_effect=save),
            patch("bot.create_schedule_image", return_value=b"mock"),
            patch("requests.sessions.Session.request", side_effect=request),
            redirect_stdout(log),
        ):
            try:
                bot.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        self.assertNotIn("secret-detail", log.getvalue())
        for platform, method, payload in calls:
            self.assertEqual(method.lower(), "post")
            if platform == "vb":
                self.assertEqual(payload["from"], "one" if group == "3.1" else "two")
                self.assertEqual(payload["type"], "text")
            elif platform == "tg":
                self.assertEqual(payload["chat_id"], bot.CHANNEL if group == "3.1" else -100123456)
        return code, [item[0] for item in calls]

    def check_partial(self, group, bad, env, failure=None, disabled=False):
        good = "vb" if bad == "tg" else "tg"
        state = {}
        for attempt in range(2):
            code, calls = self.cycle(group, state, env, bad, failure)
            self.assertEqual(code, 1)
            self.assertEqual(calls.count(good), 2 if attempt == 0 else 0)
            self.assertEqual(calls.count(bad), 0 if disabled else 2)
            histories = {"tg": state, "vb": state.get("_viber", {})}
            self.assertTrue(histories[good]["_emergency"])
            self.assertIn(DAY, histories[good]["_schedule_publications"])
            self.assertNotIn(DAY, histories[bad])
            self.assertNotIn("_emergency", histories[bad])
        self.assertEqual(self.cycle(group, state, ENV), (0, [bad, bad]))
        self.assertEqual(self.cycle(group, state, ENV), (0, []))

    def test_configuration(self):
        for group, suffix in (("3.1", ""), ("5.1", "_5_1")):
            cases = [
                ("tg", "TELEGRAM_BOT_TOKEN", None),
                ("vb", "VIBER_CHANNEL_TOKEN" + suffix, None),
                ("vb", "VIBER_SENDER_ID" + suffix, "  "),
                ("vb", "VIBER_CHANNEL_TOKEN" + suffix, "test"),
            ]
            if suffix:
                cases.append(("vb", "VIBER_CHANNEL_TOKEN_5_1", "first"))
                for chat in (None, "123", "-100x", str(bot.CHANNEL), "-100" + "1" * 5000):
                    cases.append(("tg", "TELEGRAM_CHAT_ID_5_1", chat))
            for bad, key, value in cases:
                with self.subTest(group=group, key=key, value=str(value)[:15]):
                    env = ENV.copy()
                    if value is None:
                        del env[key]
                    else:
                        env[key] = value
                    self.check_partial(group, bad, env, disabled=True)

    def test_transport_and_api(self):
        for group in bot.SUPPORTED_GROUPS:
            for bad in ("tg", "vb"):
                for failure in (
                    400, 401, 403, 429, 500, requests.Timeout(), requests.ConnectionError(),
                    requests.exceptions.JSONDecodeError("invalid", "", 0),
                    None, [], {}, {"ok": False, "status": 2}, {"ok": 1, "status": False},
                    {"ok": "true", "status": 0.0}, {"ok": [], "status": "0"},
                    AttributeError("secret-detail"),
                ):
                    with self.subTest(group=group, bad=bad, failure=failure):
                        self.check_partial(group, bad, ENV, failure)

    def test_no_images_token(self):
        for group in bot.SUPPORTED_GROUPS:
            state = {}
            self.assertEqual(self.cycle(group, state, ENV, event="photo"), (0, ["tg", "vb"]))
            self.assertIn(DAY, state["_viber"]["_schedule_publications"])
            self.assertEqual(self.cycle(group, state, ENV, event="photo"), (0, []))

    def test_reminders(self):
        for group in bot.SUPPORTED_GROUPS:
            for event, slot, key in (("start", 21, "_reminders"), ("restore", 20, "_restore_reminders")):
                for bad in ("tg", "vb"):
                    with self.subTest(group=group, event=event, bad=bad):
                        slots = [int(i == slot) for i in range(48)]
                        state = {DAY: slots, "_viber": {DAY: slots}}
                        args = (group, state, ENV, bad, KeyError("secret-detail"), event)
                        self.assertEqual(self.cycle(*args), (1, ["tg", "vb"]))
                        self.assertEqual(key in state, bad != "tg")
                        self.assertEqual(key in state["_viber"], bad != "vb")
                        self.assertEqual(self.cycle(*args), (1, [bad]))

    def test_watchdog(self):
        for group in bot.SUPPORTED_GROUPS:
            for failure in (None, {"ok": 1}, RuntimeError("secret-detail")):
                state = {}
                result = self.cycle(group, state, ENV, "admin", failure, "admin")
                self.assertEqual(result, (1, ["admin", "tg", "vb"]))
                self.assertEqual(state["_monitor_watchdog"]["reported_via"], "github")

    def test_group_guard(self):
        code, calls = self.cycle("5.1", {}, dict(ENV, GROUP_5_1_ENABLED="false"))
        self.assertNotEqual(code, 0)
        self.assertEqual(calls, [])

    def test_photo_confirmation(self):
        for result in (None, [], {"ok": 1, "status": False}, {"ok": "true", "status": 0.0}):
            for viber in (True, False):
                with (
                    self.subTest(result=result, viber=viber),
                    patch("bot.create_schedule_image", return_value=b"photo"),
                    patch("bot.requests.put", return_value=Mock(status_code=201)),
                    patch("bot.requests.get", return_value=Mock(status_code=200, content=b"photo")),
                    patch("bot.requests.post", side_effect=[
                        Mock(ok=True, status_code=200, json=lambda: result),
                        Mock(ok=True, status_code=200, json=lambda: {"ok": True, "status": 0}),
                    ]) as post,
                    redirect_stdout(StringIO()),
                ):
                    args = ("message", "mock", "id", [1] * 48)
                    confirmed = (bot.send_viber_photo(*args, "images") if viber
                                 else bot.send_telegram_photo(*args))
                    self.assertIs(confirmed, False)
                    self.assertEqual(post.call_count, 2)
                    self.assertEqual(post.call_args.kwargs["json"]["text"], "message")

    def test_test_destination_guards(self):
        for mode, changes in (
            ("test-reminder", dict(TELEGRAM_TEST_CHAT_ID=str(bot.CHANNEL))),
            ("test-viber-reminder", dict(VIBER_TEST_CHANNEL_TOKEN="first")),
            ("test-viber-reminder", dict(VIBER_TEST_CHANNEL_TOKEN="second")),
            ("test-viber-reminder", dict(VIBER_TEST_SENDER_ID="one")),
            ("test-viber-dual", {}),
        ):
            env = dict(ENV, VIBER_TEST_SENDER_ID="tester")
            env.update(changes)
            with (
                self.subTest(mode=mode, changes=changes),
                patch.dict(os.environ, env, clear=True),
                patch.object(sys, "argv", ["bot.py", "--mode", mode]),
                patch("requests.sessions.Session.request") as request,
                redirect_stdout(StringIO()),
            ):
                with self.assertRaises(SystemExit):
                    bot.main()
                request.assert_not_called()
