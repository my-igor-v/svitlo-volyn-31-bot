"""Publish only validated state changes on top of the current main tree."""
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from state_storage import StateError, decode, encode, validate_state, validate_update

FILES = ("state.json", "state_5_1.json")
BRANCH = "refs/heads/main"
MISSING = object()
RECORDS = {"_admin_methods", "_platform_watchdog", "_official", "_reminders", "_restore_reminders", "_delivery_pending",
           "_delivery_limits", "_schedule_publications"}


class SyncError(Exception):
    pass


class Transient(SyncError):
    pass


def same(a, b):
    if a is MISSING or b is MISSING:
        return a is b
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def choose(base, local, remote, field):
    if same(local, base) or same(local, remote):
        return remote
    if same(remote, base):
        return local
    raise SyncError(f"Неоднозначний конфлікт: {field}")


def keys(*maps):
    return sorted(set().union(*maps))


def put(target, key, value):
    if value is not MISSING:
        target[key] = value


def confirmed(history, event):
    kind, _, key = event.partition(":")
    if kind == "schedule":
        return history.get("_schedule_publications", {}).get(key, MISSING)
    if event == "emergency":
        return history.get("_emergency", MISSING)
    if kind in ("start", "restore"):
        field = "_reminders" if kind == "start" else "_restore_reminders"
        return history.get(field, {}).get(key, MISSING)
    return MISSING


def merge_pending(event, histories, values):
    base, local, remote = histories
    for delivery, pending in ((local, values[2]), (remote, values[1])):
        receipt = confirmed(delivery, event)
        if pending is MISSING or receipt is MISSING or same(receipt, confirmed(base, event)):
            continue
        version = pending["version"]
        if event.startswith("schedule:"):
            matches = receipt["slots"] == version
        elif event == "emergency":
            matches = receipt is version
        else:
            matches = receipt["status"] == "sent" and event.endswith(":" + version)
        if matches:
            return MISSING
        raise SyncError("Конфлікт підтвердження та невизначеної доставки")
    return choose(*values, "_delivery_pending")


def merge_platform(base, local, remote):
    if same(local, base) or same(local, remote):
        return remote
    if same(remote, base):
        return local
    histories = (base, local, remote)
    result = {}
    publications = {}
    dates = set()
    for history in histories:
        dates.update(k for k in history if re.fullmatch(r"\d{4}-\d{2}-\d{2}", k))
        dates.update(history.get("_schedule_publications", {}))
    # Treat slots and their receipt as one version, including past-only updates.
    for day in sorted(dates):
        versions = [
            {k: v for k, v in (("slots", h.get(day, MISSING)),
                               ("receipt", h.get("_schedule_publications", {}).get(day, MISSING)))
             if v is not MISSING} for h in histories
        ]
        selected = choose(*versions, day)
        put(result, day, selected.get("slots", MISSING))
        put(publications, day, selected.get("receipt", MISSING))

    # The transition and its optional confirmation must come from one version.
    emergency = ("_emergency", "_emergency_method")
    versions = [{k: h[k] for k in emergency if k in h} for h in histories]
    result.update(choose(*versions, "_emergency"))
    for key in keys(*histories):
        if key in dates or key in emergency:
            continue
        values = [h.get(key, MISSING) for h in histories]
        if key == "_schedule_publications":
            result[key] = publications
        elif key == "_viber":
            if any(same(values[i], values[j]) for i, j in ((0, 1), (0, 2), (1, 2))):
                put(result, key, choose(*values, key))
            else:
                result[key] = merge_platform(*(v if v is not MISSING else {} for v in values))
        elif key in RECORDS:
            maps = [v if v is not MISSING else {} for v in values]
            records = {}
            for item in keys(*maps):
                entries = [m.get(item, MISSING) for m in maps]
                if key == "_delivery_limits" and item in ("telegram", "viber", "admin", "admin_telegram", "admin_viber"):
                    value = max(entries[1:]) if MISSING not in entries[1:] else choose(*entries, key)
                elif key == "_delivery_pending":
                    value = merge_pending(item, histories, entries)
                else:
                    value = choose(*entries, key)
                put(records, item, value)
            if records or key not in ("_delivery_pending", "_delivery_limits"):
                result[key] = records
        else:
            put(result, key, choose(*values, "поле історії"))
    return result


def merge_state(base, local, remote):
    validate_update(base, local)
    validate_update(base, remote)
    if "Telegram" in validate_state(base, allow_partial=True):
        # Keep the isolated root fields untouched, including their key order.
        shared = ("_official", "_viber")
        parts = [{k: h[k] for k in shared if k in h} for h in (base, local, remote)]
        merged = {**remote, **merge_platform(*parts)}
    else:
        merged = merge_platform(base, local, remote)
    validate_update(remote, merged)
    validate_update(local, merged)
    return merged


class Sync:
    def __init__(self, repo, index, deadline):
        self.repo = Path(repo)
        self.deadline = deadline
        self.env = dict(os.environ, GIT_INDEX_FILE=str(index), GIT_TERMINAL_PROMPT="0",
                        LC_ALL="C", GIT_AUTHOR_NAME="github-actions[bot]",
                        GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com")
        self.env.update(GIT_COMMITTER_NAME=self.env["GIT_AUTHOR_NAME"],
                        GIT_COMMITTER_EMAIL=self.env["GIT_AUTHOR_EMAIL"])

    def git(self, *args, data=None):
        remaining = self.deadline - monotonic()
        if args[0] == "push":
            remaining -= 15
        if remaining <= 0:
            raise SyncError("Вичерпано бюджет збереження")
        try:
            proc = subprocess.run(["git", *args], cwd=self.repo, env=self.env,
                                  input=data, capture_output=True, timeout=min(15, remaining))
        except subprocess.TimeoutExpired:
            raise Transient(f"git {args[0]}: таймаут") from None
        if proc.returncode:
            # Never print Git's raw remote diagnostics or credentials.
            detail = proc.stderr.lower()
            if any(x in detail for x in (b"authentication failed", b"permission denied",
                                         b"error: 403", b"error: 401", b"protected branch", b"denied to",
                                         b"could not read username", b"repository not found")):
                raise SyncError(f"git {args[0]}: немає доступу")
            error = Transient if args[0] in ("fetch", "push") else SyncError
            raise error(f"git {args[0]}: код {proc.returncode}")
        return proc.stdout

    def oid(self, *args, **kwargs):
        return self.git(*args, **kwargs).decode("ascii").strip()

    def fetch(self):
        self.git("fetch", "--no-tags", "--refmap=", "origin", BRANCH)
        return self.oid("rev-parse", "FETCH_HEAD")

    def plan(self, tip, changes):
        updates = {}
        for name, (base, local) in changes.items():
            remote = decode(self.git("cat-file", "blob", f"{tip}:{name}"))
            merged = merge_state(base, local, remote)
            if not same(merged, remote):
                updates[name] = encode(merged)
        return updates

    def prepare(self, tip, updates):
        self.git("read-tree", tip)
        for name, content in updates.items():
            mode = self.git("ls-tree", tip, "--", name).split()[0]
            if mode != b"100644":
                raise SyncError("Неприпустимий тип файлу історії")
            blob = self.oid("hash-object", "-w", "--stdin", data=content)
            self.git("update-index", "--cacheinfo", f"100644,{blob},{name}")
        tree = self.oid("write-tree")
        return self.oid("commit-tree", tree, "-p", tip, "-m", "Update publication history")

    def changes(self):
        changes = {}
        for name in FILES:
            raw = self.git("cat-file", "blob", "HEAD:" + name)
            path = self.repo / name
            if path.is_symlink():
                raise SyncError("Символічне посилання замість історії")
            current = path.read_bytes()
            if current == raw:
                continue
            base, local = decode(raw), decode(current)
            if not same(base, local):
                validate_update(base, local)
                changes[name] = base, local
        return changes

    def run(self, changes=None):
        if changes is None:
            changes = self.changes()
        if not changes:
            print("Історія без змін")
            return
        for attempt, backoff in enumerate((0, 3, 8), 1):
            if self.deadline - monotonic() <= backoff:
                break
            if backoff:
                sleep(backoff)
            try:
                tip = self.fetch()
                updates = self.plan(tip, changes)
                if not updates:
                    print("Віддалена історія вже актуальна")
                    return
                commit = self.prepare(tip, updates)
                # Leave enough of the 90 s budget to check a lost acknowledgement.
                if self.deadline - monotonic() < 20:
                    raise SyncError("Недостатньо часу для push та перевірки підтвердження")
                print(f"Збереження історії: спроба {attempt}/3", flush=True)
                try:
                    self.git("push", "origin", f"{commit}:{BRANCH}")
                except Transient:
                    # A lost acknowledgement can also occur on the last attempt.
                    actual = self.fetch()
                    if actual != commit and self.plan(actual, changes):
                        raise
                print("Збереження історії підтверджено")
                return
            except Transient as error:
                print(error, flush=True)
        raise SyncError("Збереження історії не підтверджено за відведені спроби або час")


WORKFLOW = ".github/workflows/schedule.yml"
MODES = ("normal", "today", "tomorrow", "both")


def production_context(env):
    repo = env["GITHUB_REPOSITORY"]
    if (env.get("GITHUB_REF") != BRANCH or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or env.get("GITHUB_WORKFLOW_REF") != f"{repo}/{WORKFLOW}@{BRANCH}"
            or env.get("RUN_MODE") not in MODES or env.get("GITHUB_RUN_ATTEMPT") != "1"):
        raise SyncError("Заборонений контекст збереження історії")
    return repo


def synchronize(repo):
    deadline = monotonic() + 90
    with TemporaryDirectory() as temp:
        Sync(repo, Path(temp) / "index", deadline).run()


if __name__ == "__main__":
    try:
        production_context(os.environ)
        synchronize(Path.cwd())
    except (SyncError, StateError) as error:
        raise SystemExit(str(error)) from None
    except OSError as error:
        raise SystemExit(f"Помилка файлової системи: {type(error).__name__}") from None
