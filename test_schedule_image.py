import os
import sys
import unittest
from base64 import b64decode
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import BytesIO, StringIO
from unittest.mock import Mock, patch

from PIL import Image

import bot
from delivery_worker import run_platforms
import schedule_image


class ImageTests(unittest.TestCase):
    def test_days_and_timers(self):
        now = datetime(2026, 12, 24, 21, 15, tzinfo=bot.KYIV)
        today = [int(41 <= i < 46) for i in range(48)]
        tomorrow = [int(12 <= i < 17) for i in range(48)]
        clear = [0] * 48
        preview = dict(date="2026-12-25", slots=tomorrow)
        empty = dict(date=preview["date"], slots=clear)
        info, _ = bot.split_schedule_caption(bot.create_message(now.date(), today, None, False, now))
        self.assertEqual(info[0][2], "1 год 45 хв")
        self.assertIsNone(bot.create_dual_schedule_image(clear, [], empty, now=now))
        self.assertEqual(bot.create_dual_schedule_image(today, info, empty, now=now),
                         bot.create_schedule_image(today, info))
        with patch("schedule_image.render_pair", wraps=schedule_image.render_pair) as render:
            bot.create_dual_schedule_image(today, info, preview, now=now)
            rows = render.call_args.args[0]
            self.assertEqual(rows[1][2][0], ("off", "До відключення: ", "8 год 45 хв"))
        self.assertEqual(bot.create_dual_schedule_image(clear, [], preview, now=now),
                         bot.create_schedule_image(tomorrow, rows[1][2]))

    def test_workflow_modes(self):
        env = dict(TELEGRAM_BOT_TOKEN="mock", TELEGRAM_TEST_CHAT_ID="123",
                   VIBER_TEST_CHANNEL_TOKEN="mock-test", VIBER_TEST_SENDER_ID="tester",
                   IMAGES_REPO_TOKEN="mock-images", LAPKA_API_KEY="mock-key")
        env.update(TELEGRAM_ENABLED="false", VIBER_ENABLED="false")
        for group in ("3.1", "5.1"):
            for viber in (False, True):
                for mode in ("today", "tomorrow", "both", "dual", "emergency", "reminder", "restore-reminder"):
                    arg = ("test-viber-" if viber else "test-") + mode
                    with self.subTest(group=group, mode=arg), patch.dict(os.environ, env, clear=True):
                        self.run_mode(group, arg, mode, viber)

    def test_fixed_samples_without_sources(self):
        for group in bot.SUPPORTED_GROUPS:
            for viber in (False, True):
                for mode in ("dual", "reminder", "restore-reminder", "emergency"):
                    arg = ("test-viber-" if viber else "test-") + mode
                    with self.subTest(group=group, mode=arg), patch.dict(os.environ, sample_env(), clear=True):
                        self.run_mode(group, arg, mode, viber, isolated=True)

    def test_test_modes_reject_production_routes(self):
        for mode, override in (("test-reminder", dict(TELEGRAM_TEST_CHAT_ID=str(bot.CHANNEL))),
                               ("test-viber-reminder", dict(VIBER_CHANNEL_TOKEN="mock-test")),
                               ("test-viber-reminder", dict(VIBER_CHANNEL_TOKEN_5_1="mock-test")),
                               ("test-viber-reminder", dict(VIBER_SENDER_ID="tester")),
                               ("test-viber-dual", dict(IMAGES_REPO_TOKEN=""))):
            with (patch.dict(os.environ, {**sample_env(), **override}, clear=True),
                  patch.object(sys, "argv", ["bot.py", "--mode", mode]),
                  patch("requests.sessions.Session.request", side_effect=AssertionError),
                  redirect_stdout(StringIO()), self.assertRaises(SystemExit)):
                bot.main()

    def test_offline_workers(self):
        for active in ("Telegram", "Viber"):
            results = {}
            def handle(name, dispatch):
                results[name] = dispatch(offline_sample, name, active)
            run_platforms(["Telegram", "Viber"], handle)
            self.assertEqual(results[active], "confirmed")
            self.assertEqual(sorted(results.values()), ["confirmed", "offline"])

    def run_mode(self, group, arg, mode, viber, isolated=False):
        def monitor(now, group):
            days = [(now.date() + timedelta(days=i)).isoformat() for i in (0, 1)]
            data = {day: dict(source="official", slots=[0, 1] * 24, updated=now.isoformat()) for day in days}
            return data, {day: {"status": "verified"} for day in days}, 0

        photos = []
        posts = []

        def request(method, url, **kw):
            if method.lower() == "put":
                self.assertTrue(viber and "/contents/test-" in url)
                self.assertNotIn("sha", kw["json"])
                self.assertRegex(url, r"/contents/test-[0-9]{8}-[0-9]{6}-[a-f0-9]{32}[.]jpg$")
                photos.append(b64decode(kw["json"]["content"]))
                return Mock(status_code=201)
            if method.lower() == "get":
                self.assertTrue(viber and "/main/test-" in url)
                return Mock(status_code=200, content=photos[-1])
            self.assertEqual(method.lower(), "post")
            if viber:
                self.assertEqual(kw["json"]["from"], "tester")
                self.assertEqual(kw["headers"]["X-Viber-Auth-Token"], "mock-test")
            else:
                self.assertEqual((kw.get("data") or kw["json"])["chat_id"], "123")
                if "files" in kw:
                    photos.append(kw["files"]["photo"][1])
            posts.append(url)
            return Mock(ok=True, status_code=200, json=lambda: {"status": 0, "ok": True})

        with (
            patch.object(sys, "argv", ["bot.py", "--group", group, "--mode", arg]),
            patch("requests.sessions.Session.request", side_effect=request),
            patch("bot.load_state", return_value={}),
            patch("bot.save_state", side_effect=AssertionError),
            patch("bot.production_destinations", side_effect=AssertionError),
            patch("bot.get_data", return_value={}),
            patch("bot.validate_lapka_data", return_value=({}, {"hasEmergency": False}, {})),
            patch("official_source.get_official_monitor", side_effect=monitor),
            redirect_stdout(StringIO()),
        ):
            if isolated:
                with (patch("bot.load_state", side_effect=AssertionError),
                      patch("bot.get_data", side_effect=AssertionError),
                      patch("official_source.get_official_monitor", side_effect=AssertionError)):
                    bot.main()
            else:
                bot.main()
        self.assertEqual(len(posts), 2 if mode in ("both", "emergency") else 1)
        expected = len(posts) if mode in ("today", "tomorrow", "both", "dual") else 0
        self.assertEqual(len(photos), expected)
        for photo in photos:
            with Image.open(BytesIO(photo)) as image:
                self.assertEqual(image.format, "JPEG" if viber else "PNG")
                height = (875 if viber else 688) if mode == "dual" else (550 if viber else 400)
                self.assertEqual(image.size, (1200, height))


def sample_env():
    return dict(TELEGRAM_BOT_TOKEN="mock", TELEGRAM_TEST_CHAT_ID="123",
                VIBER_TEST_CHANNEL_TOKEN="mock-test", VIBER_TEST_SENDER_ID="tester",
                IMAGES_REPO_TOKEN="mock-images")


def offline_sample(name, active):
    mode = "test-reminder" if name == "Telegram" else "test-viber-reminder"
    with (patch.dict(os.environ, sample_env(), clear=True),
          patch.object(sys, "argv", ["bot.py", "--mode", mode]),
          patch("requests.sessions.Session.request", return_value=Mock(
              status_code=200, json=lambda: {"ok": True, "status": 0})) as request,
          redirect_stdout(StringIO())):
        if name != active:
            request.side_effect = bot.requests.ConnectTimeout()
        try:
            bot.main()
        except bot.DeliveryError:
            if name == active:
                raise
            return "offline"
        request.assert_called_once()
        return "confirmed"
