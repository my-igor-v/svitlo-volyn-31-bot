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
    offset = 0

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 25, 10, 20, tzinfo=tz) + bot.timedelta(seconds=cls.offset)


DAY = "2026-12-25"
ENV = dict(
    GITHUB_ACTIONS="true", GROUP_5_1_ENABLED="true", LAPKA_API_KEY="mock",
    TELEGRAM_BOT_TOKEN="telegram", TELEGRAM_CHAT_ID_5_1="-100123456",
    VIBER_CHANNEL_TOKEN="first", VIBER_SENDER_ID="one",
    VIBER_CHANNEL_TOKEN_5_1="second", VIBER_SENDER_ID_5_1="two",
    VIBER_TEST_CHANNEL_TOKEN="test", MONITOR_ALERT_BOT_TOKEN="admin",
    MONITOR_ALERT_CHAT_ID="123",
)


class FakeAdminIO:
    def __init__(self, deadline):
        self.deadline = deadline

    def __call__(self, function, *args):
        if function.__name__ == "probe":
            return False
        if "Telegram" in args[0] or "Viber" in args[0]:
            return bot.Result.SENT_TEXT
        return function(*args)

    def close(self):
        pass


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
            if bad == "tg-photo" and url.endswith("/sendPhoto"):
                return Mock(status_code=400, json=lambda: {"ok": False, "description": "invalid photo"})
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
            patch("bot.AdminIO", FakeAdminIO),
            # HTTP mocks are process-local. Real spawn is exercised in test_delivery_worker.
            patch("bot.run_platforms", side_effect=lambda names, handle: [
                handle(name, bot.direct) for name in names]),

            patch("bot.get_data", return_value={}),
            patch("bot.validate_lapka_data", return_value=({}, {"hasEmergency": event == "emergency"}, {})),
            patch("official_source.get_official_monitor", return_value=monitor),
            patch("bot.load_state", side_effect=lambda path: json.loads(json.dumps(
                state if path == bot.group_state_file(group) else getattr(self, "peer", {})))),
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
                self.assertEqual(payload["type"], "picture" if event == "photo" and env.get("IMAGES_REPO_TOKEN") else "text")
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
            blocked = failure in (401, 403, 429) or (bad == "vb" and failure == {"ok": False, "status": 2})
            unknown = failure != 400 and failure != {"ok": False, "status": 2}
            expected = 0 if disabled or (attempt and unknown and failure not in (401, 403)) else 1 if blocked else 2
            self.assertEqual(calls.count(bad), expected)
            histories = {"tg": state, "vb": state.get("_viber", {})}
            self.assertTrue(histories[good]["_emergency"])
            self.assertIn(DAY, histories[good]["_schedule_publications"])
            self.assertNotIn(DAY, histories[bad])
            self.assertNotIn("_emergency", histories[bad])
            self.assertNotIn("_emergency_method", histories[bad])
            self.assertNotIn(DAY, histories[bad].get("_schedule_publications", {}))
        with patch.object(Clock, "offset", 601):
            self.assertEqual(self.cycle(group, state, ENV), (0, [bad, bad]))
        self.assertEqual(self.cycle(group, state, ENV), (0, []))

    def test_platform_switches(self):
        for group in bot.SUPPORTED_GROUPS:
            for key, off, live in (("TELEGRAM_ENABLED", "tg", "vb"), ("VIBER_ENABLED", "vb", "tg")):
                for value, code in ((" False ", 0), ("invalid", 1)):
                    with self.subTest(group=group, key=key, value=value):
                        env = {k: v for k, v in ENV.items() if not k.startswith(key.split("_")[0])}
                        env[key] = value
                        state = {}
                        self.assertEqual(self.cycle(group, state, env), (code, [live, live]))
                        self.assertEqual(self.cycle(group, state, env), (code, []))
                        self.assertNotIn("_emergency", state if off == "tg" else state.get("_viber", {}))
                        self.assertEqual(self.cycle(group, state, ENV), (0, [off, off]))
                        self.assertEqual(self.cycle(group, state, ENV), (0, []))
                        self.assertEqual(self.cycle(group, state, env), (code, []))
                        self.assertEqual(self.cycle(group, state, ENV), (0, []))

                slots = [int(i == 21) for i in range(48)]
                state = {DAY: slots, "_viber": {DAY: slots}}
                self.assertEqual(self.cycle(group, state, dict(ENV, **{key: "false"}), event="start"),
                                 (0, [live]))
                with patch.object(Clock, "offset", 1200):
                    self.assertEqual(self.cycle(group, state, ENV, event="start"), (0, []))

            env = dict(ENV, TELEGRAM_ENABLED="false", VIBER_ENABLED="false")
            state = {"_emergency": False}
            self.assertEqual(self.cycle(group, state, env), (0, []))
            self.assertEqual(state, {"_emergency": False})
            self.assertEqual(self.cycle(group, state, dict(env, VIBER_ENABLED="bad")), (1, []))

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

    def test_delivery_methods(self):
        for group in bot.SUPPORTED_GROUPS:
            state = {}
            self.assertEqual(self.cycle(group, state, ENV), (0, ["tg", "tg", "vb", "vb"]))
            for history in (state, state["_viber"]):
                self.assertEqual(history["_emergency_method"], "SENT_TEXT")
                self.assertEqual(history["_schedule_publications"][DAY]["delivery_method"], "SENT_TEXT")
            self.assertEqual(self.cycle(group, state, ENV), (0, []))
            for event, slot, key in (("start", 21, "_reminders"), ("restore", 20, "_restore_reminders")):
                slots = [int(i == slot) for i in range(48)]
                state = {DAY: slots, "_viber": {DAY: slots}}
                self.assertEqual(self.cycle(group, state, ENV, event=event), (0, ["tg", "vb"]))
                for history in (state, state["_viber"]):
                    self.assertNotIn("_emergency_method", history)
                    self.assertEqual(next(iter(history[key].values()))["delivery_method"], "SENT_TEXT")
                self.assertEqual(self.cycle(group, state, ENV, event=event), (0, []))

    def test_confirmed_media_methods(self):
        for group in bot.SUPPORTED_GROUPS:
            state = {}
            with (patch("bot.requests.put", return_value=Mock(status_code=201)),
                  patch("bot.requests.get", return_value=Mock(status_code=200, content=b"mock"))):
                self.assertEqual(self.cycle(group, state, dict(ENV, IMAGES_REPO_TOKEN="mock"),
                                            bad="tg-photo", event="photo"), (0, ["tg", "tg", "vb"]))
            self.assertEqual(state["_schedule_publications"][DAY]["delivery_method"], "SENT_FALLBACK")
            self.assertEqual(state["_viber"]["_schedule_publications"][DAY]["delivery_method"], "SENT_PHOTO")
            self.assertEqual(self.cycle(group, state, ENV, event="photo"), (0, []))

    def test_no_images_token(self):
        for group in bot.SUPPORTED_GROUPS:
            state = {}
            self.assertEqual(self.cycle(group, state, ENV, event="photo"), (0, ["tg", "vb"]))
            self.assertEqual(state["_schedule_publications"][DAY]["delivery_method"], "SENT_PHOTO")
            self.assertEqual(state["_viber"]["_schedule_publications"][DAY]["delivery_method"], "SENT_FALLBACK")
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
                        self.assertEqual(self.cycle(*args), (1, []))

    def test_watchdog(self):
        for group in bot.SUPPORTED_GROUPS:
            for failure in (None, {"ok": 1}, RuntimeError("secret-detail")):
                state = {}
                result = self.cycle(group, state, ENV, "admin", failure, "admin")
                self.assertEqual(result, (1, ["tg", "vb", "admin"]))
                self.assertEqual(state["_monitor_watchdog"]["reported_via"], "github")

    def test_shared_telegram_cooldown(self):
        for first, second in (("3.1", "5.1"), ("5.1", "3.1")):
            self.peer = {}
            self.cycle(first, self.peer, ENV, "tg", 429)
            state = {}
            self.assertEqual(self.cycle(second, state, ENV), (1, ["vb", "vb"]))
            with patch.object(Clock, "offset", 61):
                self.assertEqual(self.cycle(second, state, ENV), (0, ["tg", "tg"]))

    def test_unknown_windows(self):
        state = {}
        args = ("3.1", state, ENV, "tg", requests.ReadTimeout())
        self.cycle(*args)
        for elapsed, expected in ((299, []), (300, ["tg"]), (599, []), (600, ["tg"]), (1500, [])):
            with patch.object(Clock, "offset", elapsed):
                self.assertEqual(self.cycle(*args), (1, expected))
        self.assertNotIn(DAY, state)
        self.assertNotIn("_emergency", state)
        self.assertTrue(all(entry["attempts"] == 2 for entry in state["_delivery_pending"].values()))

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
                    with self.assertRaisesRegex(bot.DeliveryError, "UNKNOWN"):
                        if viber:
                            bot.send_viber_photo(*args, "images")
                        else:
                            bot.send_telegram_photo(*args)
                    self.assertEqual(post.call_count, 1)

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
