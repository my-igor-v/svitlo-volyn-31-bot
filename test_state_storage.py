import json
import os
import shutil
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bot
from state_storage import StateError, read_state, save_checkpoint, validate_state
from test_platform_resilience import FakeAdminIO, Clock, DAY, ENV


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "copy.json"

    def write(self, data):
        self.path.write_text(json.dumps(data), encoding="utf8")

    def test_optional_delivery_method_validation(self):
        record = {"sent_at": DAY+"T09:00:00+02:00", "slots": [0]*48}
        state = {DAY: [0]*48, "_schedule_publications": {DAY: record}, "_viber": {"_emergency": False}}
        validate_state(state)
        for value in ("SENT_PHOTO", "SENT_TEXT", "SENT_FALLBACK"):
            record["delivery_method"] = value
            validate_state(state)
        for value in (False, [], None, "UNKNOWN", "FAILED", "DEFERRED", "SKIPPED"):
            record["delivery_method"] = value
            with self.assertRaises(StateError):
                validate_state(state)
            self.assertEqual(set(validate_state(state, allow_partial=True)), {"Telegram"})
        record["delivery_method"] = "SENT_TEXT"
        state["_viber"]["_emergency_method"] = "SENT_PHOTO"
        self.assertEqual(set(validate_state(state, allow_partial=True)), {"Viber"})
        state["_viber"].pop("_emergency_method")
        state["_reminders"] = {DAY+"T10:30": dict(status="suppressed", at=record["sent_at"],
                                                   delivery_method="SENT_TEXT")}
        with self.assertRaises(StateError):
            validate_state(state)

    def test_real_copies(self):
        for name in ("state.json", "state_5_1.json"):
            with self.subTest(name=name):
                shutil.copyfile(Path(__file__).with_name(name), self.path)
                original = json.loads(self.path.read_bytes())
                saved = read_state(self.path)
                self.assertFalse(saved.blocked)
                self.assertEqual(saved, original)
                saved["extra"] = {"nested": [1, "future"]}
                saved["_viber"]["extra"] = True
                save_checkpoint(saved, self.path)
                save_checkpoint(saved, self.path)
                self.assertEqual(read_state(self.path), saved)

    def test_legacy(self):
        self.write({DAY: [0] * 48, "_future": {"n": 1}})
        data = read_state(self.path)
        data["_emergency"] = False
        bot.save_state(data, self.path)
        self.assertEqual(read_state(self.path)["_future"], {"n": 1})

    def test_missing_or_invalid(self):
        with self.assertRaises(StateError):
            bot.load_state(self.path)
        for raw in (b"", b"{}", b"null", b"[1]", b"{", b"\xff",
                    b'{"_emergency":false,"_emergency":true}', b'{"n":NaN}', b'{"x":1}'):
            self.path.write_bytes(raw)
            with self.assertRaises(StateError):
                bot.load_state(self.path)
            with self.assertRaises(StateError):
                bot.save_state({"_emergency": False}, self.path)
            self.assertEqual(self.path.read_bytes(), raw)

    def test_nested_validation(self):
        for key, value in (
            (DAY, [True] * 48), ("2026-02-30", [1]*48), ("_emergency", 1),
            ("_viber", []), ("_reminders", {"bad": {}}),
            ("_restore_reminders", {DAY+"T12:00": {"at": None}}),
            ("_schedule_publications", {DAY: {"slots": [0]*48}}),
            ("_official", {DAY: {"updated": "bad", "slots": [0]*48}}),
            ("_delivery_pending", {"emergency": {"attempts": 3}}),
            ("_delivery_limits", {"telegram": -5}),
            ("_monitor_watchdog", {"since": 0}),
        ):
            with self.subTest(key=key), self.assertRaises(StateError):
                validate_state({"_emergency": False, DAY: [1]*48, key: value})

    def test_write_failure_preserves_original(self):
        self.write({"_emergency": False})
        data = bot.load_state(self.path)
        original = self.path.read_bytes()
        data["_emergency"] = True
        for target in ("state_storage.os.fsync", "state_storage.Path.replace"):
            with patch(target, side_effect=OSError), self.assertRaises(StateError):
                bot.save_state(data, self.path)
            self.assertEqual(self.path.read_bytes(), original)
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        with patch.object(Path, "read_bytes", return_value=b"corrupt"), self.assertRaises(StateError):
            bot.save_state(data, self.path)
        self.assertEqual(self.path.read_bytes(), original)

    def test_external_change_and_deletion(self):
        self.write({"_emergency": False, DAY: [1]*48})
        data = bot.load_state(self.path)
        del data[DAY]
        with self.assertRaises(StateError):
            bot.save_state(data, self.path)
        data[DAY] = [0]*48
        self.path.write_bytes(b"external")
        with self.assertRaises(StateError):
            bot.save_state(data, self.path)
        self.assertEqual(self.path.read_bytes(), b"external")

    def cycle(self, fail=False):
        calls = []
        def send(*args, **kwargs):
            calls.append(args[1])
            return bot.Result.SENT_TEXT
        data = {DAY: dict(source="official", slots=[0]*48, updated=DAY+"T09:00:00+02:00")}
        with (
            patch.dict(os.environ, ENV, clear=True),
            patch.object(sys, "argv", ["bot.py"]),
            patch("bot.datetime", Clock),
            patch("bot.AdminIO", FakeAdminIO),
            patch("bot.group_state_file", side_effect=lambda group: self.path.parent/group if group=="5.1" else self.path),
            patch("bot.get_data", return_value={}),
            patch("bot.validate_lapka_data", return_value=({}, {"hasEmergency": True}, {})),
            patch("official_source.get_official_monitor", return_value=(data, {DAY: {"status":"verified"}}, 1)),
            patch("bot.run_platforms", side_effect=lambda names, handle: [handle(n, bot.direct) for n in names]),
            patch("bot.send_telegram_emergency", side_effect=send),
            patch("bot.send_telegram", side_effect=send),
            patch("bot.send_viber", side_effect=send),
            patch("requests.sessions.Session.request", side_effect=AssertionError),
            patch("state_storage.os.fsync", side_effect=OSError if fail else None),
            redirect_stdout(StringIO()),
            self.assertRaises(SystemExit),
        ):
            bot.main()
        return calls

    def test_platform_isolation(self):
        for invalid in (None, [], {"_emergency": 1}, {DAY: [0]}):
            self.write({"_emergency": False, "_viber": invalid})
            self.assertEqual(self.cycle(), ["telegram", "telegram"])
            current = bot.load_state(self.path)
            self.assertEqual(current["_viber"], invalid)
            self.assertIn(DAY, current)
            current["_viber"] = {"_emergency": True}
            with self.assertRaises(StateError):
                bot.save_state(current, self.path)
        self.write({"_emergency": "bad", "_viber": {"_emergency": False}})
        self.assertEqual(self.cycle(), ["first", "first"])
        current = bot.load_state(self.path)
        self.assertEqual(current["_emergency"], "bad")
        self.assertIn(DAY, current["_viber"])

    def test_first_delivery_write_failure(self):
        self.write({"_emergency": False, "_viber": {"_emergency": False},
                    "_official": {DAY: dict(source="official", slots=[0]*48,
                                            updated=DAY+"T09:00:00+02:00")}})
        original = self.path.read_bytes()
        self.assertEqual(self.cycle(fail=True), ["telegram"])
        self.assertEqual(self.path.read_bytes(), original)

    def test_future_fields_survive_updates(self):
        self.write({DAY: [0]*48, "_delivery_limits": {"future": {"nested": True}},
                    "_schedule_publications": {DAY: {"sent_at": DAY+"T09:00:00+02:00",
                                                     "slots": [0]*48, "extra": "kept"}}})
        state = read_state(self.path)
        bot.Policy(state, lambda: None, lambda: 100).prune(state)
        bot.remember_schedule_publication(state, DAY, [0]*48, Clock.now(bot.KYIV))
        bot.save_state(state, self.path)
        stored = read_state(self.path)
        self.assertEqual(stored["_schedule_publications"][DAY]["extra"], "kept")
        self.assertTrue(stored["_delivery_limits"]["future"]["nested"])

    def test_shared_failure_stops_all(self):
        self.write({"_emergency": False, "_viber": {"_emergency": False}, "_official": []})
        self.assertEqual(self.cycle(), [])
        self.write({"_emergency": False, "_viber": {"_emergency": False}})
        original = self.path.read_bytes()
        self.assertEqual(self.cycle(fail=True), [])
        self.assertEqual(self.path.read_bytes(), original)
