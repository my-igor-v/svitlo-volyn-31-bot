from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

import state_sync as sync
from state_storage import StateError

DAY = "2026-12-25"
FIRST, SECOND = sync.FILES


def initial():
    return {"_emergency": False, "_viber": {"_emergency": False}}


def publish(history, value=1):
    history[DAY] = [value]*48
    history.setdefault("_schedule_publications", {})[DAY] = {
        "slots": [value]*48, "sent_at": DAY + "T11:00:00+02:00"}


class MergeTests(unittest.TestCase):
    def test_independent_dates_and_limits(self):
        base, local, remote = initial(), initial(), initial()
        local["_delivery_limits"] = {"telegram": 90}
        remote["_delivery_limits"] = {"telegram": 180}
        local["2026-12-24"] = [0]*48
        publish(remote)
        merged = sync.merge_state(base, local, remote)
        self.assertEqual(merged["_delivery_limits"]["telegram"], 180)
        self.assertIn("2026-12-24", merged)
        self.assertEqual(merged[DAY], remote[DAY])

    def test_receipt_wins_over_matching_pending_only(self):
        base, local, remote = initial(), initial(), initial()
        publish(local)
        remote["_delivery_pending"] = {"schedule:"+DAY: {
            "attempts": 1, "next": 200, "version": [1]*48}}
        self.assertNotIn("_delivery_pending", sync.merge_state(base, local, remote))
        remote["_delivery_pending"]["schedule:"+DAY]["version"] = [0]*48
        with self.assertRaises(sync.SyncError):
            sync.merge_state(base, local, remote)

    def test_remote_dropped_platform(self):
        base, local = initial(), initial()
        publish(local["_viber"])
        with self.assertRaises(StateError):
            sync.merge_state(base, local, {"_emergency": True})

    def test_atomic_schedule_and_receipt(self):
        base = initial()
        publish(base)
        local, remote = deepcopy(base), deepcopy(base)
        local[DAY] = [0]*48
        remote["_schedule_publications"][DAY]["sent_at"] = DAY+"T13:00:00+02:00"
        with self.assertRaises(sync.SyncError):
            sync.merge_state(base, local, remote)

    def test_conflicting_delivery_methods(self):
        base, local, remote = initial(), initial(), initial()
        for state, method in ((local, "SENT_PHOTO"), (remote, "SENT_FALLBACK")):
            publish(state)
            state["_schedule_publications"][DAY]["delivery_method"] = method
        with self.assertRaises(sync.SyncError):
            sync.merge_state(base, local, remote)

    def test_partial_f11(self):
        base = {"_emergency": "bad", "_viber": {"_emergency": False}}
        local, remote = deepcopy(base), deepcopy(base)
        publish(local["_viber"])
        remote["_viber"]["_emergency"] = True
        result = sync.merge_state(base, local, remote)
        self.assertEqual(result["_emergency"], "bad")
        self.assertTrue(result["_viber"]["_emergency"])
        self.assertIn(DAY, result["_viber"])


class LocalRepos(unittest.TestCase):
    """Every Git command uses a fresh temporary repo and local-only transport."""

    def git(self, repo, *args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE).strip()

    def write(self, repo, name, data):
        (repo/name).write_text(json.dumps(data), encoding="utf8")

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo, self.origin, self.peer = root/"runner", root/"origin.git", root/"peer"
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="fixture", GIT_AUTHOR_EMAIL="test@example.invalid",
                   GIT_COMMITTER_NAME="fixture", GIT_COMMITTER_EMAIL="test@example.invalid")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.git(root, "init", "-b", "main", "runner")
        for name in sync.FILES:
            self.write(self.repo, name, initial())
        (self.repo/"bot.py").write_text("raise AssertionError()")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "base")
        self.git(root, "clone", "--bare", "runner", "origin.git")
        self.git(self.repo, "remote", "add", "origin", str(self.origin))
        self.git(root, "clone", "origin.git", "peer")
        self.local = initial()
        publish(self.local)
        self.write(self.repo, FIRST, self.local)
        self.client = sync.Sync(self.repo, root/"index", monotonic()+90)
        self.original = self.client.git
        self.wait = self.enterContext(patch("state_sync.sleep"))
        self.pushes = 0

    def remote(self, name):
        return json.loads(self.git(self.origin, "show", "main:"+name))

    def advance(self, conflict=False):
        data = initial()
        publish(data if conflict else data["_viber"], 0)
        self.write(self.peer, FIRST, data)
        self.write(self.peer, SECOND, {**initial(), "_emergency": True})
        (self.peer/"bot.py").write_text("remote code")
        self.git(self.peer, "commit", "-am", "other")
        self.git(self.peer, "push", "origin", "main")

    def intercept(self, action):
        def run(*args, **kwargs):
            if args[0] != "push":
                return self.original(*args, **kwargs)
            self.pushes += 1
            self.assertNotIn("--force", args)
            self.assertFalse(args[-1].startswith("+"))
            return action(*args)
        self.client.git = run

    def test_race_preserves_code_both_groups_and_platforms(self):
        def race(*args):
            if self.pushes == 1:
                self.advance()
            return self.original(*args)
        self.intercept(race)
        (self.repo/"unrelated").write_text("private")
        self.git(self.repo, "add", "unrelated")
        index = self.git(self.repo, "write-tree")
        self.client.run()
        self.assertEqual(self.pushes, 2)
        self.assertEqual(self.git(self.origin, "show", "main:bot.py"), b"remote code")
        self.assertEqual(self.remote(FIRST)[DAY], [1]*48)
        self.assertEqual(self.remote(FIRST)["_viber"][DAY], [0]*48)
        self.assertTrue(self.remote(SECOND)["_emergency"])
        self.assertEqual(index, self.git(self.repo, "write-tree"))
        self.assertNotIn(b"unrelated", self.git(self.origin, "ls-tree", "main"))
        self.assertEqual(json.loads((self.repo/FIRST).read_bytes()), self.local)

    def test_lost_ack(self):
        def lost(*args):
            self.original(*args)
            raise sync.Transient("lost")
        self.intercept(lost)
        self.client.run()
        self.client.run()
        self.assertEqual(self.pushes, 1)
        self.assertEqual(self.remote(FIRST), self.local)

    def test_last_lost_ack(self):
        def lost(*args):
            if self.pushes == 3:
                self.original(*args)
            raise sync.Transient("timeout")
        self.intercept(lost)
        self.client.run()
        self.assertEqual(self.pushes, 3)
        self.assertEqual(self.remote(FIRST), self.local)

    def test_denied(self):
        def denied(*args):
            raise sync.SyncError("access denied")
        self.intercept(denied)
        with self.assertRaises(sync.SyncError):
            self.client.run()
        self.assertEqual(self.pushes, 1)
        self.wait.assert_not_called()

    def test_no_changes(self):
        self.write(self.repo, FIRST, initial())
        self.intercept(self.original)
        self.client.run()
        self.assertEqual(self.pushes, 0)

    def test_two_local_histories(self):
        second = initial()
        publish(second["_viber"])
        self.write(self.repo, SECOND, second)
        self.advance()
        self.client.run()
        self.assertEqual(self.remote(FIRST)[DAY], [1]*48)
        self.assertTrue(self.remote(SECOND)["_emergency"])
        self.assertEqual(self.remote(SECOND)["_viber"], second["_viber"])

    def test_exhaustion(self):
        def failure(*args):
            raise sync.Transient("offline")
        self.intercept(failure)
        with self.assertRaises(sync.SyncError):
            self.client.run()
        self.assertEqual(self.pushes, 3)
        self.assertEqual([c.args[0] for c in self.wait.call_args_list], [3, 8])
        self.assertEqual(self.remote(FIRST), initial())

    def test_conflict(self):
        self.advance(conflict=True)
        self.intercept(self.original)
        with self.assertRaises(sync.SyncError):
            self.client.run()
        self.assertEqual(self.pushes, 0)
        self.assertEqual(self.remote(FIRST)[DAY], [0]*48)

    def test_corrupt_remote(self):
        self.write(self.peer, FIRST, {})
        self.git(self.peer, "commit", "-am", "invalid")
        self.git(self.peer, "push", "origin", "main")
        self.intercept(self.original)
        with self.assertRaises(StateError):
            self.client.run()
        self.assertEqual(self.pushes, 0)

    def test_deadline(self):
        self.client.deadline = monotonic()-1
        with self.assertRaises(sync.SyncError):
            self.client.run()
