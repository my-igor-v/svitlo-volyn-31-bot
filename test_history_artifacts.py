import json
from copy import deepcopy
from io import BytesIO
from pathlib import Path
import re
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import history_artifacts as h
import test_state_sync as git_tests
from state_storage import encode
from state_sync import SyncError, production_context


def context():
    return dict(GITHUB_REPOSITORY="owner/repo", GITHUB_REPOSITORY_ID="77", GITHUB_RUN_ID="123",
                GITHUB_SHA="a"*40, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF=h.BRANCH,
                GITHUB_WORKFLOW_REF="owner/repo/"+h.WORKFLOW+"@"+h.BRANCH,
                RUN_MODE="normal", GITHUB_RUN_ATTEMPT="1")


def run_info():
    return dict(id=122, run_attempt=1, head_branch="main", head_sha="a"*40, event="workflow_dispatch",
                path=h.WORKFLOW, status="completed", conclusion="failure",
                display_title="history-v1 refs/heads/main normal",
                head_repository={"id": 77}, repository={"id": 77})


def current_run():
    return dict(run_info(), id=123, status="in_progress")


def archive(files):
    stream = BytesIO()
    with ZipFile(stream, "w") as z:
        for name, raw in files.items():
            z.writestr(name, raw)
    return stream.getvalue()


def metadata(raw):
    return dict(name=h.NAME, id=45, expired=False, size_in_bytes=len(raw),
                digest="sha256:"+h.digest(raw), workflow_run=dict(id=122, head_sha="a"*40,
                head_branch="main", repository_id=77, head_repository_id=77))


def api_for(raw):
    steps = ["Check publication history", "Check electricity schedules | 3.1", "Prepare publication backup", "Upload publication backup"]
    api = Mock()
    api.get.side_effect = [{"workflow_runs": [current_run(), run_info()]},
                           {"jobs": [{"name": "publish", "steps": [
                               {"name": n, "conclusion": "success"} for n in steps]}]},
                           {"artifacts": [metadata(raw)]}]
    api.download.return_value = raw
    return api


class Guards(unittest.TestCase):
    def test_all_nonproduction_modes_and_branches(self):
        workflow = (Path(__file__).parent / h.WORKFLOW).read_text(encoding="utf8")
        modes = re.findall(r"^          - (test-.*|check)$", workflow, re.M)
        self.assertEqual(len(modes), 15)
        for changes in ([{"RUN_MODE": mode} for mode in modes] + [
            {"GITHUB_REF": "refs/heads/platform-resilience"},
            {"GITHUB_WORKFLOW_REF": "owner/repo/other@refs/heads/main"},
            {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_EVENT_NAME": "pull_request"}]):
            env = {**context(), **changes}
            api, sync = Mock(), Mock()
            with self.subTest(changes=changes):
                with self.assertRaises(SyncError):
                    production_context(env)
                with self.assertRaises(SyncError):
                    h.recover(sync, api, env)
                with self.assertRaises(SyncError):
                    h.prepare(sync, None, env)
                self.assertFalse(api.mock_calls or sync.mock_calls)

    def test_clean_run_single_request(self):
        api = Mock()
        test = dict(run_info(), display_title="history-v1 refs/heads/main test-both")
        api.get.return_value = {"workflow_runs": [current_run(), test, dict(run_info(), conclusion="success")]}
        sync = Mock()
        self.assertFalse(h.recover(sync, api, context()))
        api.get.assert_called_once()
        api.download.assert_not_called()
        sync.run.assert_not_called()

    def test_verified_legacy_boundary(self):
        for count in (500, 501, 2500):
            with self.subTest(count=count):
                api, sync = Mock(), Mock()
                sync.oid.return_value = h.LEGACY_WORKFLOW_REVISION
                legacy = dict(run_info(), display_title="Svitlo Volyn", conclusion="success",
                              head_sha="b"*40)
                runs = [current_run()] + [dict(legacy, id=10000-i) for i in range(count)]
                api.get.side_effect = [{"workflow_runs": runs[i:i+100]} for i in range(0, len(runs), 100)]
                self.assertFalse(h.recover(sync, api, context()))
                api.get.assert_called_once()
                sync.git.assert_called_once_with("merge-base", "--is-ancestor", "b"*40, "a"*40)
                sync.oid.assert_called_once_with("log", "-1", "--format=%H", "b"*40, "--", h.WORKFLOW)
                sync.run.assert_not_called()

    def test_untrusted_legacy_boundary(self):
        legacy = dict(run_info(), display_title="Svitlo Volyn", conclusion="success")
        for changes in (dict(head_branch="test"), dict(head_repository={"id": 1}),
                        dict(path="other.yml"), dict(head_sha="--all"),
                        dict(conclusion="failure"), dict(status="in_progress"), {}):
            with self.subTest(changes=changes):
                api, sync = Mock(), Mock()
                sync.oid.return_value = "f"*40  # different revision, including a later revert
                api.get.return_value = {"workflow_runs": [current_run(), {**legacy, **changes}]}
                with self.assertRaises(SyncError):
                    h.recover(sync, api, context())
                sync.run.assert_not_called()
        sync.git.side_effect = SyncError("not an ancestor")
        sync.oid.return_value = h.LEGACY_WORKFLOW_REVISION
        with self.assertRaises(SyncError):
            h.recover(sync, api, context())

    def test_no_boundary_at_page_limit(self):
        api = Mock()
        test = dict(run_info(), display_title="history-v1 refs/heads/main check")
        api.get.side_effect = [{"workflow_runs": [current_run()] + [test]*99}] + [
            {"workflow_runs": [test]*100} for _ in range(4)]
        with self.assertRaises(SyncError):
            h.recover(Mock(), api, context())
        self.assertEqual(api.get.call_count, 5)

    def test_unsaved_first_run_precedes_legacy_boundary(self):
        api, sync = api_for(b""), Mock()
        runs, jobs = api.get(), api.get()
        runs["workflow_runs"].append(dict(run_info(), display_title="Svitlo Volyn", conclusion="success"))
        api.get.side_effect = [runs, jobs, {"artifacts": []}]
        with self.assertRaises(SyncError):
            h.recover(sync, api, context())
        sync.oid.assert_not_called()
        sync.run.assert_not_called()

    def test_missing_preflight_evidence(self):
        for runs in ([], [dict(run_info(), conclusion="success")]):
            api = Mock()
            api.get.return_value = {"workflow_runs": runs}
            with self.assertRaises(SyncError):
                h.recover(Mock(), api, context())

    def test_missing_backup_and_successful_git(self):
        for saved in (True, False):
            api = api_for(b"")
            runs, jobs = api.get(), api.get()
            if saved:
                jobs["jobs"][0]["steps"].append({"name": "Save publication history", "conclusion": "success"})
            api.get.side_effect = [runs, jobs, {"artifacts": []}]
            if saved:
                self.assertFalse(h.recover(Mock(), api, context()))
            else:
                with self.assertRaises(SyncError):
                    h.recover(Mock(), api, context())
            api.download.assert_not_called()

    def test_no_secrets(self):
        base = git_tests.initial()
        local = deepcopy(base)
        local["_lapka_watchdog"] = {"reason": "secret-detail", "since": "2026-12-24T12:00:00+02:00"}
        local["unknown"] = {"token": "secret-detail"}
        git_tests.publish(local)
        edits = h.delta(base, local)
        self.assertNotIn(b"secret-detail", encode(edits))
        self.assertIn(git_tests.DAY, h.apply_delta(base, edits))

    def test_no_token_forwarding(self):
        api = h.Actions(dict(context(), GH_TOKEN="fake"))
        with patch("requests.get") as get:
            get.return_value.status_code = 302
            get.return_value.headers = {"Location": "https://storage.example/file"}
            get.return_value.__enter__.return_value.status_code = 200
            get.return_value.__enter__.return_value.raw.read.return_value = b"ok"
            self.assertEqual(api.download(1), b"ok")
            self.assertNotIn("headers", get.call_args.kwargs)

    def test_invalid_or_missing_artifact(self):
        for field, value in (("expired", True), ("digest", "invalid"), ("name", "other")):
            api, sync = api_for(b"invalid"), Mock()
            api.get.side_effect = [api.get(), api.get(), {"artifacts": [{**metadata(b"invalid"), field: value}]}]
            with self.assertRaises(SyncError):
                h.recover(sync, api, context())
            sync.run.assert_not_called()

    def test_no_test_origin(self):
        for field, value in (("head_branch", "platform-resilience"), ("head_repository", {"id": 55}),
                             ("path", "another.yml"), ("event", "pull_request")):
            api, sync = Mock(), Mock()
            api.get.return_value = {"workflow_runs": [current_run(), {**run_info(), field: value}]}
            with self.assertRaises(SyncError):
                h.recover(sync, api, context())
            sync.run.assert_not_called()

    def test_recovery_only_outputs(self):
        with patch.object(h, "recover", return_value=True), patch("builtins.open", unittest.mock.mock_open()) as out:
            h.main("recover", dict(context(), GH_TOKEN="mock", GITHUB_OUTPUT="mock"))
            written = "".join(c.args[0] for c in out().write.call_args_list)
            self.assertIn("ready=false", written)


class Recovery(unittest.TestCase):
    # Reuse the file-only temporary Git fixture, without inheriting its tests.
    git = git_tests.LocalRepos.git
    setUp = git_tests.LocalRepos.setUp
    write = git_tests.LocalRepos.write
    remote = git_tests.LocalRepos.remote
    advance = git_tests.LocalRepos.advance

    def backup(self):
        folder = self.repo.parent / "backup"
        self.assertTrue(h.prepare(self.client, folder, dict(context(), GITHUB_RUN_ID="122")))
        return {p.name: p.read_bytes() for p in folder.iterdir()}

    def test_recover_missing_push_with_remote_changes(self):
        raw = archive(self.backup())
        self.advance()
        self.write(self.repo, git_tests.FIRST, git_tests.initial())
        with patch("bot.main", side_effect=AssertionError):
            for _ in range(2):
                self.assertTrue(h.recover(self.client, api_for(raw), context()))
        result = self.remote(git_tests.FIRST)
        self.assertIn(git_tests.DAY, result)
        self.assertIn(git_tests.DAY, result["_viber"])
        self.assertEqual(self.git(self.origin, "show", "main:bot.py"), b"remote code")
        self.assertEqual(self.git(self.origin, "rev-list", "--count", "main"), b"3")

    def test_methods_survive_backup_merge_and_recovery(self):
        expected = {}
        for name in h.FILES:
            state = git_tests.initial()
            for history, method in ((state, "SENT_PHOTO"), (state["_viber"], "SENT_FALLBACK")):
                git_tests.publish(history)
                history["_schedule_publications"][git_tests.DAY]["delivery_method"] = method
                history.update(_emergency=True, _emergency_method="SENT_TEXT")
                for key in ("_reminders", "_restore_reminders"):
                    history[key] = {git_tests.DAY+"T10:30": dict(status="sent",
                        at=git_tests.DAY+"T10:15:00+02:00", delivery_method="SENT_TEXT")}
            state["_admin_methods"] = {"admin:lapka-recovery": dict(
                via="viber", delivery_method="SENT_TEXT", at=100)}
            self.write(self.repo, name, state)
            expected[name] = state
        raw = archive(self.backup())
        for name in h.FILES:
            self.write(self.repo, name, git_tests.initial())
        self.write(self.peer, git_tests.FIRST, dict(git_tests.initial(), extra=True))
        self.git(self.peer, "commit", "-am", "independent metadata")
        self.git(self.peer, "push", "origin", "main")
        expected[git_tests.FIRST]["extra"] = True
        for _ in range(2):
            self.assertTrue(h.recover(self.client, api_for(raw), context()))
            for name in h.FILES:
                self.assertEqual(self.remote(name), expected[name])

    def test_reject_tampering(self):
        files = self.backup()
        for field, value in (("branch", "test"), ("run", 100), ("mode", "test-today"),
                             ("base", "0"*40), ("head", "1"*40), ("repository", 0)):
            manifest = json.loads(files["manifest.json"])
            manifest[field] = value
            raw = archive({**files, "manifest.json": encode(manifest)})
            with self.assertRaises(SyncError):
                h.recover(self.client, api_for(raw), context())
        for changes in ({"../x": b"bad"}, {git_tests.FIRST: b"[]"}):
            with self.assertRaises(SyncError):
                h.recover(self.client, api_for(archive({**files, **changes})), context())
        self.assertEqual(self.remote(git_tests.FIRST), git_tests.initial())

    def test_real_history_schema(self):
        for name in h.FILES:
            original = json.loads(Path(__file__).with_name(name).read_bytes())
            base = git_tests.initial()
            for previous, current in ((base, original), (base["_viber"], original["_viber"])):
                previous.update({k: {} for k, value in current.items() if value == {}})
            edits = h.delta(base, original)
            self.assertEqual(h.apply_delta(base, edits), original)

    def test_conflicting_confirmation(self):
        raw = archive(self.backup())
        self.advance(conflict=True)
        with self.assertRaises(SyncError):
            h.recover(self.client, api_for(raw), context())
        self.assertEqual(self.remote(git_tests.FIRST)[git_tests.DAY], [0]*48)
