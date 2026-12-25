"""Exercise spawn, IPC and real atomic writes in a temporary directory only."""
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
import multiprocessing
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import bot
from delivery import DeliveryError, Result
from delivery_worker import Worker
from test_platform_resilience import FakeAdminIO, ENV


def simulated_send(message, token, destination, **kwargs):
    # The fake token carries the test directory and the desired failure mode.
    folder, behavior = token.rsplit("|", 1)
    name = multiprocessing.current_process().name
    path = Path(folder) / name
    first = not path.exists()
    if first != ("Аварійний режим" in message):
        raise AssertionError("unexpected event order")
    with path.open("a") as log:
        log.write(f"{os.getpid()} {int(first)}\n")
    if first:
        other = "Viber" if name == "Telegram" else "Telegram"
        while not (path.parent / other).exists():
            sleep(0.01)
    elif behavior == "hang":
        sleep(30)
    elif behavior == "crash":
        os._exit(7)
    elif behavior == "deny":
        raise DeliveryError("HTTP 401", block="token")
    return Result.SENT_TEXT


class WorkerTests(unittest.TestCase):
    def scenario(self, tg, vb):
        group = "3.1"
        day = datetime.now(bot.KYIV).date().isoformat()
        saves = []
        workers = []
        original_save = bot.save_state

        def record(data, path):
            original_save(data, path)
            saves.append((os.getpid(), bot.load_state(path)))

        def start(name):
            worker = Worker(name, seconds=3)
            workers.append(worker)
            return worker

        with TemporaryDirectory() as folder:
            root = Path(folder)
            # Production now requires a pre-existing, valid history.
            (root / "3.1.json").write_text('{"_emergency":false,"_viber":{"_emergency":false}}', encoding="utf8")
            env = dict(ENV, TELEGRAM_BOT_TOKEN=folder + "|" + tg,
                       VIBER_CHANNEL_TOKEN=folder + "|" + vb)
            official = {day: dict(source="official", slots=[0]*48,
                                  updated=datetime.now(bot.KYIV).isoformat())}
            with (
                patch.dict(os.environ, env),
                patch.object(sys, "argv", ["bot.py", "--group", group]),
                patch("bot.AdminIO", FakeAdminIO),
                patch("bot.group_state_file", side_effect=lambda g: root / (g + ".json")),
                patch("bot.save_state", side_effect=record),
                patch("bot.get_data", return_value={}),
                patch("bot.validate_lapka_data", return_value=({}, {"hasEmergency": True}, {})),
                patch("official_source.get_official_monitor",
                      return_value=(official, {day: {"status": "verified"}}, 0)),
                patch("bot.send_telegram_emergency", simulated_send),
                patch("bot.send_telegram", simulated_send),
                patch("bot.send_viber", simulated_send),
                patch("delivery_worker.Worker", side_effect=start),
                redirect_stdout(StringIO()),
            ):
                begin = monotonic()
                if tg == vb == "ok":
                    bot.main()
                else:
                    with self.assertRaises(SystemExit) as exc:
                        bot.main()
                    self.assertEqual(exc.exception.code, 1)
                self.assertLess(monotonic() - begin, 8)
            self.assertEqual(len(workers), 2)
            self.assertTrue(all(worker.stopped for worker in workers))
            self.assertTrue(all(pid == os.getpid() for pid, _ in saves))
            final = saves[-1][1]
            pids = set()
            for name, behavior in (("Telegram", tg), ("Viber", vb)):
                lines = (root / name).read_text().splitlines()
                self.assertEqual([line.split()[1] for line in lines], ["1", "0"])
                pids.update(int(line.split()[0]) for line in lines)
                history = final if name == "Telegram" else final["_viber"]
                self.assertTrue(history["_emergency"])
                self.assertEqual(day in history, behavior == "ok")
                pending = history.get("_delivery_pending", {})
                self.assertEqual("schedule:" + day in pending, behavior in ("crash", "hang"))
            self.assertEqual(len(pids), 2)
            self.assertNotIn(os.getpid(), pids)
            if tg == "hang" and vb == "ok":
                self.assertTrue(any(day in data.get("_viber", {}) and "_delivery_pending" not in data
                                    for _, data in saves))

    def test_parallel_success(self):
        self.scenario("ok", "ok")

    def test_hung_telegram(self):
        self.scenario("hang", "ok")

    def test_both_hung(self):
        self.scenario("hang", "hang")

    def test_crashed_viber(self):
        self.scenario("ok", "crash")

    def test_rejected_delivery(self):
        self.scenario("deny", "ok")
