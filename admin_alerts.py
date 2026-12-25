"""Private alert routing and incident tracking. No public or test fallback."""
from copy import deepcopy
import os
from time import monotonic

import requests

from delivery import DeliveryError, Policy, Result, post, telegram_confirmed, viber_confirmed
from delivery_worker import Worker
from state_storage import StateError

PROBE_INTERVAL = 900
REPEAT = 10800
CONFIG_REPEAT = 21600
ADMIN_SECONDS = 10
LABELS = {"telegram": "Telegram API", "telegram_channel": "Telegram канал",
          "viber": "Viber API", "viber_channel": "Viber канал"}
ISSUES = {"network": "немає підтвердження API", "token": "відмовлено в авторизації",
          "target": "немає доступу до каналу", "config": "помилка налаштувань",
          "rate": "тривале обмеження частоти запитів"}


def diagnostic(text, level="warning"):
    print(f"::{level}::{text}", flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf8") as output:
                output.write(f"- {text}\n")
        except OSError:
            print("Не вдалося записати підсумок Actions")


def platform_switches(env):
    """Missing means enabled. None isolates a malformed switch."""
    return {
        name: {"true": True, "false": False}.get(
            env.get(name.upper() + "_ENABLED", "true").strip().lower())
        for name in ("telegram", "viber")
    }


def destinations(env):
    enabled = platform_switches(env)
    routes = {}
    token = env.get("MONITOR_ALERT_BOT_TOKEN", "").strip()
    chat = env.get("MONITOR_ALERT_CHAT_ID", "").strip()
    if enabled["telegram"]:
        if token and chat.isascii() and chat.isdecimal() and len(chat) <= 19 and int(chat) > 0:
            routes["telegram"] = (token, chat)
        else:
            diagnostic("Службовий Telegram не налаштовано")
    if not enabled["viber"]:
        return routes
    token = env.get("VIBER_ADMIN_CHANNEL_TOKEN", "").strip()
    sender = env.get("VIBER_ADMIN_SENDER_ID", "").strip()
    reserved = {env.get(key, "").strip() for key in
                ("VIBER_CHANNEL_TOKEN", "VIBER_CHANNEL_TOKEN_5_1", "VIBER_TEST_CHANNEL_TOKEN")}
    if token and sender and token not in reserved:
        routes["viber"] = (token, sender)
    elif token or sender:
        diagnostic("Неповний або небезпечний службовий адресат Viber", "error")
    return routes


def send_private_viber(message, token, sender):
    post("vb", "https://chatapi.viber.com/pa/post",
         headers={"X-Viber-Auth-Token": token},
         json={"auth_token": token, "from": sender, "type": "text", "text": message},
         timeout=4, allow_redirects=False)
    return Result.SENT_TEXT


def probe(platform, token):
    if platform == "telegram":
        response = requests.get(f"https://api.telegram.org/bot{token}/getMe",
                                timeout=3, allow_redirects=False)
        valid = telegram_confirmed
    else:
        response = requests.post("https://chatapi.viber.com/pa/get_account_info",
                                 headers={"X-Viber-Auth-Token": token}, json={"auth_token": token},
                                 timeout=3, allow_redirects=False)
        valid = viber_confirmed
    return response.status_code == 200 and valid(response.json())


class AdminIO:
    """Lazy, bounded worker, separate from both publication workers."""
    def __init__(self, deadline):
        self.deadline = min(deadline, monotonic() + ADMIN_SECONDS)
        self.worker = None

    def __call__(self, function, *args):
        remaining = self.deadline - monotonic()
        if remaining < 0.5:
            raise DeliveryError("admin budget", Result.DEFERRED)
        if self.worker is None or self.worker.stopped:
            self.worker = Worker("Admin", seconds=remaining)
        self.worker.deadline = min(self.deadline, monotonic() + 5)
        return self.worker(function, *args)

    def close(self):
        if self.worker:
            self.worker.close()


class Router:
    def __init__(self, state, persist, clock, io, telegram_send, peer_limit=0):
        self.routes = destinations(os.environ)
        self.policy = Policy(state, persist, clock, shared_admin=False)
        self.policy.deadline = io.deadline
        self.policy.router = self
        self.io, self.telegram_send = io, telegram_send
        self.peer_limit = peer_limit
        self.last = "github"
        self.unavailable = set()
        self.peer_limits = {}

    def notify(self, message, event, version, preferred="telegram"):
        self.last = "github"
        policy = self.policy
        order = ["telegram", "viber"]
        if preferred == "viber" or event in policy.root.get("_delivery_pending", {}):
            order.reverse()

        def deliver():
            for route in order:
                if route not in self.routes or route in self.unavailable:
                    continue
                token, target = self.routes[route]
                limits = policy.root.get("_delivery_limits", {})
                shared = route == "telegram" and token == os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
                key = "telegram" if shared else "admin_" + route
                if policy.clock() < max(limits.get(key, 0), self.peer_limit if shared else self.peer_limits.get(key, 0)):
                    continue
                try:
                    result = self.io(self.telegram_send if route == "telegram" else send_private_viber,
                                     message, token, target)
                    if result != Result.SENT_TEXT:
                        raise DeliveryError("admin confirmation", Result.UNKNOWN)
                except DeliveryError as error:
                    diagnostic(f"Службовий {route}: {error.result}")
                    if error.result == Result.UNKNOWN:
                        # Never make an immediate second delivery after a lost response.
                        raise
                    if error.result == Result.DEFERRED and error.retry:
                        policy.root.setdefault("_delivery_limits", {})[key] = policy.clock() + error.retry
                        policy.persist()
                    self.unavailable.add(route)
                    continue
                self.last = route
                diagnostic(f"{event}: підтверджено через {route}", "notice")
                return result
            raise DeliveryError("no private route")

        try:
            result = policy.run(policy.root, event, version, deliver)
            # The caller checkpoints this together with the watchdog transition.
            # Keep the confirmation even when recovery clears the incident.
            receipt = policy.root.setdefault("_admin_methods", {}).setdefault(event, {})
            receipt.update(delivery_method=str(result), via=self.last, at=policy.clock())
        except StateError:
            raise
        except DeliveryError as error:
            diagnostic(f"{event}: службове сповіщення не підтверджено ({error.result})", "error")
            return False
        return True


def observe(router, group, peer, observations, tokens, cycle):
    """One observation per platform per run. Only Telegram API health is shared."""
    policy = router.policy
    state = policy.root
    now = policy.clock()
    records = state.get("_platform_watchdog", {})
    failed = False
    enabled = platform_switches(os.environ)
    for key, label in LABELS.items():
        platform = key.split("_")[0]
        channel = key.endswith("_channel")
        outcome = observations.get(platform)
        if not enabled[platform] or outcome == "isolated":
            continue
        previous = records.get(key, {})
        if key == "telegram":
            other = peer.get("_platform_watchdog", {}).get(key, {})
            if other.get("updated", 0) > previous.get("updated", 0):
                previous = other
        record = deepcopy(previous)
        if channel:
            if outcome not in ("ok", "target", "channel_config"):
                outcome = None
            if outcome == "channel_config":
                outcome = "config"
        elif outcome in ("target", "channel_config", "rejected"):
            outcome = None

        if not outcome and not record:
            continue
        if (not outcome and not channel and record.get("issue") in ("network", "token", "config", "rate")
                and observations.get(platform) != "channel_config"):
            limited = state if platform == "telegram" else state.get("_viber", {})
            until = limited.get("_delivery_limits", {}).get(platform, 0)
            if platform == "telegram":
                until = max(until, router.peer_limit)
            if (tokens.get(platform) and now >= until and
                    now - record.get("checked", now) >= PROBE_INTERVAL):
                try:
                    outcome = "ok" if router.io(probe, platform, tokens[platform]) else record["issue"]
                except DeliveryError as error:
                    if error.result != Result.DEFERRED:
                        outcome = record["issue"]
        down = "admin:" + key + "-down"
        up = "admin:" + key + "-up"
        pending = state.get("_delivery_pending", {})
        if outcome == "ok" and record.get("issue"):
            pending.pop(down, None)
            record = {"updated": now, "since": record["since"], "via": record.get("via", "github"),
                      "recovering": "alerted" in record}
        elif outcome in ISSUES:
            pending.pop(up, None)
            if record.get("issue") != outcome:
                pending.pop(down, None)
                record = {"issue": outcome, "since": now, "failures": 0}
            if record.get("cycle") != cycle:
                record["failures"] += 1
            record.update(updated=now, checked=now, cycle=cycle)
        elif not record.get("issue") and not record.get("recovering"):
            continue

        event = up if record.get("recovering") else down
        issue = record.get("issue")
        if issue:
            interval = CONFIG_REPEAT if issue == "config" else REPEAT
            threshold = (issue in ("token", "target", "config") or
                         (record["failures"] >= 2 and (issue != "rate" or now-record["since"] >= PROBE_INTERVAL)))
            due = threshold and ("alerted" not in record or now-record["alerted"] >= interval)
            text = f"⚠️ {label}: {ISSUES[issue]}"
        else:
            due = record.get("recovering") and now-record.get("attempt", 0) >= 600
            text = f"✅ {label}: роботу відновлено"
        if key != "telegram":
            text += f" | Група {group}"
        retry = pending.get(event)
        if retry and retry["version"] == record["since"]:
            due = retry["attempts"] == 1 and now >= retry["next"]
        if issue and not due and "alerted" in record:
            diagnostic(f"{label}: інцидент триває ({ISSUES[issue]})")
        if due:
            diagnostic(text, "error" if issue else "notice")
            preferred = ("viber" if key == "telegram" else "telegram") if issue else record.get("via", "telegram")
            delivered = router.notify(text, event, record["since"], preferred)
            record["updated"] = now
            if issue:
                record.update(alerted=now, via=router.last)
            else:
                record.update(attempt=now, recovering=not delivered)
            failed |= not delivered
        if record != previous:
            state.setdefault("_platform_watchdog", {})[key] = record
            policy.persist()
    return failed
