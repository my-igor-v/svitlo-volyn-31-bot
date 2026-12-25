"""Preflight recovery and preparation of state-only GitHub Actions backups."""
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from zipfile import ZipFile

import requests

from state_storage import DELIVERY_METHODS, PLATFORM_EVENTS, PLATFORM_ISSUES, decode, encode, validate_update
from state_sync import BRANCH, FILES, MODES, WORKFLOW, Sync, SyncError, production_context, same

# Last change to schedule.yml on main before history-v1. Subsequent state-only
# commits keep this revision. A later rollback of the YAML must not qualify.
LEGACY_WORKFLOW_REVISION = "59aa573c3e731a7c552a2019fb8d1f4d556439aa"
NAME = "publication-history-v1"
LIMIT = 4 * 1024 * 1024
TITLES = {f"history-v1 {BRANCH} {mode}": mode for mode in MODES}
# Only structured fields of the bot may cross the artifact boundary.
FIELDS = set("""delivery_method _emergency_method _admin_methods _official _viber _emergency _reminders _restore_reminders _schedule_publications
_delivery_limits _delivery_pending _monitor_watchdog _lapka_watchdog slots date source updated
off_minutes sent_at dual_preview status at telegram admin viber version attempts next expires
since last_alert_at recovered_at last_recovery_attempt_at reported_via emergency""".split())
FIELDS.update("""_platform_watchdog telegram_channel viber_channel admin_telegram admin_viber
issue failures cycle alerted checked attempt via recovering""".split())
FIELDS.update("admin:" + event for event in PLATFORM_EVENTS)
KEY = re.compile(r"(?:(?:schedule|start|restore):)?[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2})?|admin:(?:monitor|lapka)(?:-recovery)?")
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.][0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2}))?)?")


def check(ok):
    if not ok:
        raise SyncError("Перевірка походження або цілісності історії не пройдена")


def digest(raw):
    return sha256(raw).hexdigest()


def allowed(value):
    if type(value) is list:
        return len(value) == 48 and all(type(x) is int and x in (0, 1) for x in value)
    if isinstance(value, str):
        return value in (*DELIVERY_METHODS, "sent", "suppressed", "telegram", "viber", "github", "official", *PLATFORM_ISSUES) or bool(STAMP.fullmatch(value))
    return value is None or type(value) in (int, float, bool)


def delta(before, after):
    # Keep unknown extensions in Git. Never package arbitrary text (including watchdog reasons).
    edits = []
    def walk(old, new, path):
        for key in sorted(old.keys() | new.keys()):
            if key not in FIELDS and not KEY.fullmatch(key):
                continue
            target = path + [key]
            if key not in new:
                edits.append([target])
            elif key in old and same(old[key], new[key]):
                continue
            elif isinstance(new[key], dict):
                child = old.get(key, {})
                check(isinstance(child, dict))
                walk(child, new[key], target)
            else:
                check(allowed(new[key]))
                edits.append([target, new[key]])
    walk(before, after, [])
    return edits


def apply_delta(base, edits):
    result = deepcopy(base)
    check(isinstance(edits, list))
    for edit in edits:
        check(isinstance(edit, list) and len(edit) in (1, 2))
        path = edit[0]
        check(isinstance(path, list) and 0 < len(path) <= 8)
        obj = result
        for key in path[:-1]:
            obj = obj.setdefault(key, {})
        if len(edit) == 1:
            del obj[path[-1]]
        else:
            obj[path[-1]] = edit[1]
    validate_update(base, result)
    check(same(delta(base, result), edits))
    return result


def prepare(sync, folder, env):
    production_context(env)
    check(re.fullmatch("[0-9a-f]{40}", env["GITHUB_SHA"]))
    folder.mkdir(exist_ok=False)
    files = {}
    for name, (base, local) in sync.changes().items():
        edits = delta(base, local)
        if not edits:
            continue
        apply_delta(base, edits)
        raw = encode(edits)
        (folder / name).write_bytes(raw)
        files[name] = {"base": digest(encode(base)), "edits": digest(raw)}
    if not files:
        return False
    manifest = dict(schema=1, repository=int(env["GITHUB_REPOSITORY_ID"]),
                    run=int(env["GITHUB_RUN_ID"]), attempt=1, branch=BRANCH,
                    mode=env["RUN_MODE"], head=env["GITHUB_SHA"],
                    base=sync.oid("rev-parse", "HEAD"), files=files)
    (folder / "manifest.json").write_bytes(encode(manifest))
    return True


def verify(sync, raw, artifact, run, repo_id):
    check(len(raw) <= LIMIT and artifact["name"] == NAME and artifact["expired"] is False)
    check(artifact["digest"] == "sha256:" + digest(raw))
    origin = artifact["workflow_run"]
    check(origin["id"] == run["id"] and origin["head_branch"] == "main"
          and origin["head_sha"] == run["head_sha"]
          and origin["repository_id"] == origin["head_repository_id"] == repo_id)
    with ZipFile(BytesIO(raw)) as archive:
        names = archive.namelist()
        check(len(names) == len(set(names)) and set(names) <= {*FILES, "manifest.json"})
        check(sum(i.file_size for i in archive.infolist()) <= LIMIT)
        manifest = decode(archive.read("manifest.json"))
        files = manifest["files"]
        check(files and set(names) == {*files, "manifest.json"} and set(files) <= set(FILES))
        check(manifest["schema"] == 1 and manifest["repository"] == repo_id
              and manifest["run"] == run["id"] and manifest["attempt"] == 1
              and manifest["branch"] == BRANCH and manifest["head"] == run["head_sha"]
              and manifest["mode"] == TITLES[run["display_title"]])
        base_sha = manifest["base"]
        check(re.fullmatch("[0-9a-f]{40}", base_sha))
        sync.git("merge-base", "--is-ancestor", base_sha, "HEAD")
        changes = {}
        for name, hashes in files.items():
            before = decode(sync.git("cat-file", "blob", base_sha + ":" + name))
            payload = archive.read(name)
            check(hashes == {"base": digest(encode(before)), "edits": digest(payload)})
            changes[name] = before, apply_delta(before, decode(payload))
        return changes


class Actions:
    def __init__(self, env):
        self.url = "https://api.github.com/repos/" + production_context(env) + "/actions/"
        self.headers = {"Authorization": "Bearer " + env["GH_TOKEN"], "Accept": "application/vnd.github+json"}

    def get(self, path):
        response = requests.get(self.url + path, headers=self.headers, timeout=10, allow_redirects=False)
        check(response.status_code == 200)
        return response.json()

    def download(self, artifact_id):
        check(type(artifact_id) is int)
        response = requests.get(self.url + f"artifacts/{artifact_id}/zip", headers=self.headers,
                                timeout=10, allow_redirects=False)
        check(response.status_code == 302)
        url = response.headers["Location"]
        check(url.startswith("https://"))
        # Never forward the repository token to the signed storage URL.
        with requests.get(url, timeout=15, stream=True, allow_redirects=False) as download:
            check(download.status_code == 200)
            raw = download.raw.read(LIMIT + 1)
            check(len(raw) <= LIMIT)
            return raw


def recover(sync, api, env):
    production_context(env)
    repo_id = int(env["GITHUB_REPOSITORY_ID"])
    # Only the latest production run that reached delivery can have unresolved
    # changes: all later deliveries themselves require a successful preflight.
    found_current = False
    for page in range(1, 6):
        runs = api.get("workflows/schedule.yml/runs?branch=main&event=workflow_dispatch"
                       f"&per_page=100&page={page}")["workflow_runs"]
        for run in runs:
            if run["id"] == int(env["GITHUB_RUN_ID"]):
                check(TITLES.get(run["display_title"]) == env["RUN_MODE"])
                found_current = True
                continue
            if run["display_title"] == "Svitlo Volyn":
                # Stop only at a verified, completed pre-migration dispatch.
                sha = run["head_sha"]
                check(found_current and run["status"] == "completed" and run["conclusion"] == "success"
                      and run["head_branch"] == "main" and run["event"] == "workflow_dispatch"
                      and run["path"].split("@")[0] == WORKFLOW
                      and run["repository"]["id"] == run["head_repository"]["id"] == repo_id
                      and re.fullmatch("[0-9a-f]{40}", sha))
                sync.git("merge-base", "--is-ancestor", sha, env["GITHUB_SHA"])
                check(sync.oid("log", "-1", "--format=%H", sha, "--", WORKFLOW)
                      == LEGACY_WORKFLOW_REVISION)
                return False
            if run["display_title"] not in TITLES:
                continue
            check(run["head_branch"] == "main" and run["event"] == "workflow_dispatch"
                  and run["path"].split("@")[0] == WORKFLOW
                  and run["repository"]["id"] == run["head_repository"]["id"] == repo_id)
            if run["status"] in ("queued", "pending", "waiting", "requested"):
                continue
            check(found_current and run["status"] == "completed")
            if run["conclusion"] == "success" and run["run_attempt"] == 1:
                return False
            prefix = f"runs/{int(run['id'])}"
            jobs = api.get(prefix + "/attempts/1/jobs")["jobs"]
            production = [job for job in jobs if job["name"] == "publish"]
            if not production and run["conclusion"] == "cancelled" and not jobs:
                continue
            check(len(production) == 1)
            steps = {s["name"]: s["conclusion"] for s in production[0]["steps"]}
            if steps.get("Save publication history") == "success":
                return False
            if not any(name.startswith("Check electricity schedules |") and status != "skipped"
                       for name, status in steps.items()):
                continue
            check(steps.get("Check publication history") == "success"
                  and steps.get("Prepare publication backup") == "success"
                  and steps.get("Upload publication backup") == "success")
            candidates = [a for a in api.get(prefix + "/artifacts")["artifacts"] if a["name"] == NAME]
            check(len(candidates) == 1)
            artifact = candidates[0]
            check(not artifact["expired"] and artifact["size_in_bytes"] <= LIMIT)
            check(artifact["workflow_run"]["id"] == run["id"]
                  and artifact["workflow_run"]["head_branch"] == "main")
            changes = verify(sync, api.download(artifact["id"]), artifact, run, repo_id)
            sync.run(changes)
            return True
        if len(runs) < 100:
            check(found_current)
            return False
    raise SyncError("Неможливо підтвердити попередню історію")


def main(command, env):
    production_context(env)
    with TemporaryDirectory() as temp:
        sync = Sync(Path.cwd(), Path(temp) / "index", monotonic() + 90)
        if command == "prepare":
            changed = prepare(sync, Path(env["RUNNER_TEMP"]) / "history-backup", env)
            output = f"changed={str(changed).lower()}"
        else:
            check(command == "recover")
            restored = recover(sync, Actions(env), env)
            if restored:
                print("Історію відновлено. Публікації у цьому запуску пропущено.")
            output = "production=true\nready=" + str(not restored).lower()
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf8") as stream:
            print(output, file=stream)


if __name__ == "__main__":
    try:
        main(sys.argv[1], os.environ)
    except SyncError as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        # Signed URLs, authorization headers and API bodies must stay private.
        raise SystemExit(f"Помилка резервування історії ({type(error).__name__})") from None
