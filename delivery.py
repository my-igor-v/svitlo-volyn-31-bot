"""Delivery policy for a single sequential group run."""
from collections import Counter
from contextvars import ContextVar
from enum import StrEnum
from time import monotonic, sleep, time
from email.utils import parsedate_to_datetime
from math import ceil
import socket

import requests


class Result(StrEnum):
    SENT_TEXT = "SENT_TEXT"
    SENT_PHOTO = "SENT_PHOTO"
    SENT_FALLBACK = "SENT_FALLBACK"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    DEFERRED = "DEFERRED"
    SKIPPED = "SKIPPED"


class DeliveryError(RuntimeError):
    def __init__(self, reason, result=Result.FAILED, *, retry=0, block=None, media=False):
        super().__init__(f"{result}: {reason}")
        self.reason = reason
        self.result, self.retry, self.block, self.media = result, retry, block, media


def telegram_confirmed(result):
    return isinstance(result, dict) and result.get("ok") is True


def viber_confirmed(result):
    return isinstance(result, dict) and type(result.get("status")) is int and result["status"] == 0


def retry_seconds(data, headers):
    params = data.get("parameters")
    wait = params.get("retry_after") if isinstance(params, dict) else None
    if type(wait) is not int or wait <= 0:
        wait = 0
    header = headers.get("Retry-After")
    if isinstance(header, str):
        try:
            seconds = (int(header) if header.isascii() and header.isdigit()
                       else ceil(parsedate_to_datetime(header).timestamp() - time()))
            wait = max(wait, seconds)
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return wait or 60


# Also checked in the worker after image generation/upload and before fallback.
valid_until = ContextVar("valid_until", default=None)


def post(platform, url, **kwargs):
    expires = valid_until.get()
    if expires is not None and time() > expires:
        raise DeliveryError("source expired before POST", Result.DEFERRED)
    try:
        response = requests.post(url, **kwargs)
    except (requests.ConnectTimeout, socket.gaierror) as exc:
        raise DeliveryError(type(exc).__name__, retry=1) from None
    except requests.RequestException as exc:
        cause = getattr(exc.args[0], "reason", None) if exc.args else None
        if isinstance(getattr(cause, "__cause__", None), socket.gaierror):
            raise DeliveryError("DNS", retry=1) from None
        raise DeliveryError(type(exc).__name__, Result.UNKNOWN) from None

    http = response.status_code
    try:
        data = response.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    tg = platform == "tg"
    code = data.get("error_code" if tg else "status")
    code = code if type(code) is int else None
    if 200 <= http < 300:
        if (telegram_confirmed if tg else viber_confirmed)(data):
            return
        if (tg and data.get("ok") is not False) or (not tg and (code is None or code < 1)):
            raise DeliveryError("invalid API confirmation", Result.UNKNOWN)
    elif not 400 <= http < 500 or http == 408:
        raise DeliveryError(f"HTTP {http}", Result.UNKNOWN)

    reason = f"HTTP {http}, API {code}"
    status = http if http >= 400 else code
    if http == 429 or code == (429 if tg else 12):
        raise DeliveryError(reason, Result.DEFERRED, retry=retry_seconds(data, response.headers))
    if status in (401, 404) or (not tg and code == 2):
        raise DeliveryError(reason, block="token")
    if status == 403 or (not tg and code in (5, 6, 7, 8, 9, 15, 18)):
        raise DeliveryError(reason, block="target")
    detail = str(data.get("description" if tg else "status_message", "")).lower()
    media = (status == 400 or (not tg and code in (3, 4))) and any(
        item in detail for item in ("photo", "image", "media", "caption", "file is too big"))
    raise DeliveryError(reason, media=media)


class Policy:
    def __init__(self, root, persist, clock, peer_limit=0, shared_admin=True):
        self.root, self.persist, self.clock = root, persist, clock
        self.peer_limit, self.shared_admin = peer_limit, shared_admin
        self.retries = {}
        self.blocked = set()
        self.deadline = None
        self.results = Counter()
        self.observation = None  # Last actual transport outcome, never a deduplication skip.
        self.source_expiry = {}

    def prune(self, history):
        now = self.clock()
        changed = False
        for field in ("_delivery_pending", "_delivery_limits"):
            entries = history.get(field, {})
            for key, value in list(entries.items()):
                if field == "_delivery_limits" and key not in ("telegram", "viber", "admin", "admin_telegram", "admin_viber"):
                    continue
                expires = value.get("expires") if field == "_delivery_pending" else value
                if expires is not None and expires <= now:
                    del entries[key]
                    changed = True
            if field in history and not entries:
                del history[field]
                changed = True
        if changed:
            self.persist()

    def run(self, history, event, version, send, *, until=None):
        kind, _, key = event.partition(":")
        expiry = self.source_expiry.get(kind)
        if kind in ("start", "restore"):
            expiry = self.source_expiry.get(key[:10], expiry)
            if key.endswith("T00:00"):
                expiry = self.source_expiry.get("midnight", expiry)
        token = valid_until.set(expiry)
        try:
            result = self._run(history, event, version, send, until=until)
        except DeliveryError as error:
            self.results[error.result] += 1
            raise
        else:
            self.results[result] += 1
            return result
        finally:
            valid_until.reset(token)

    def _run(self, history, event, version, send, *, until=None):
        kind = event.split(":")[0]
        admin = kind == "admin"
        channel = "telegram" if history is self.root else "viber"
        if admin and not self.shared_admin:
            channel = "admin"
        target = "private" if admin else "public"
        now = self.clock()
        pending = history.get("_delivery_pending", {})
        old = pending.get(event)
        if old and old["version"] != version:
            pending.pop(event)
            self.persist()
            old = None
        if old and old["attempts"] >= 2:
            raise DeliveryError(f"{event} UNKNOWN retry exhausted", Result.DEFERRED)
        if old and now < old["next"]:
            raise DeliveryError(f"{event} UNKNOWN pending", Result.DEFERRED)
        limits = history.get("_delivery_limits", {})
        limit = max(limits.get(channel, 0), self.peer_limit if channel == "telegram" else 0)
        if now < limit or channel in self.blocked or (channel, target) in self.blocked:
            raise DeliveryError(f"{event} blocked or rate limited", Result.DEFERRED)

        for attempt in range(2):
            if valid_until.get() is not None and self.clock() > valid_until.get():
                raise DeliveryError(f"{event} source expired", Result.DEFERRED)
            if self.deadline is not None and monotonic() >= self.deadline:
                raise DeliveryError(f"{event} budget exhausted", Result.DEFERRED)
            if until is not None and self.clock() >= until:
                raise DeliveryError(f"{event} expired", Result.SKIPPED)
            try:
                result = send()
            except DeliveryError as exc:
                error = exc
            except Exception as exc:
                error = DeliveryError(type(exc).__name__, Result.UNKNOWN)
            else:
                self.observation = "ok"
                if old:
                    pending.pop(event)
                return result

            now = self.clock()
            if error.block:
                self.observation = error.block
            elif error.result == Result.DEFERRED and error.retry:
                self.observation = "rate"
            elif error.result == Result.UNKNOWN or error.retry:
                self.observation = "network"
            elif error.result == Result.FAILED:
                self.observation = "rejected"
            if error.block:
                self.blocked.add(channel if error.block == "token" else (channel, target))
            if error.result == Result.DEFERRED and error.retry:
                history.setdefault("_delivery_limits", {})[channel] = now + error.retry
                self.persist()
            # An actual second attempt consumes the deferred retry even on rejection.
            if error.result == Result.DEFERRED and not error.retry:
                raise error
            if error.result == Result.UNKNOWN or old:
                delay = {"start": 180, "restore": 180, "emergency": 300}.get(kind, 600)
                history.setdefault("_delivery_pending", {})[event] = {
                    **(old or {}), "version": version, "attempts": 2 if old else 1, "next": now + delay,
                    "expires": until,
                }
                self.persist()
                if old:
                    raise DeliveryError(f"{event} retry exhausted ({error})", error.result)
                raise error
            if not error.retry or error.retry > 10:
                raise error
            if attempt or self.retries.get(channel, 0) >= 2:
                raise DeliveryError(f"retry exhausted ({error})", error.result)
            if self.deadline is not None and monotonic() + error.retry >= self.deadline:
                raise DeliveryError(f"{event} retry exceeds budget", Result.DEFERRED)
            if until is not None and now + error.retry >= until:
                raise error
            self.retries[channel] = self.retries.get(channel, 0) + 1
            sleep(error.retry)
