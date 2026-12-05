"""Optional customer notifications ("Get notified").

A customer registers an https webhook URL; every new prediction envelope (the same
JSON as GET /prediction/latest) is POSTed to it. Best-effort, at most once per event,
in a background thread, so it never delays the submission to the instructor API.

Safety: the server makes requests to customer-supplied URLs, so only public https
addresses are accepted (no loopback, private, link-local or cloud-metadata targets),
the address is re-checked before every send, redirects are not followed, and the
subscriber list is capped. URLs can embed secrets (e.g. Slack webhooks), so they are
kept under MODELS_PATH (never exported as evidence) and never logged or returned.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import threading
import urllib.parse
import urllib.request

from . import metrics as M
from .registry import write_json_atomic

log = logging.getLogger("nvda.notify")

MAX_SUBSCRIBERS = 100
TIMEOUT_SECONDS = 5


class InvalidURL(ValueError):
    pass


def check_url(url: str, allow_private: bool = False) -> str:
    url = (url or "").strip()
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password or len(url) > 2048:
        raise InvalidURL("an https:// webhook URL is required")
    if not allow_private:
        try:
            infos = socket.getaddrinfo(u.hostname, u.port or 443, proto=socket.IPPROTO_TCP)
        except (socket.gaierror, UnicodeError, ValueError):
            raise InvalidURL("the webhook host does not resolve") from None
        if not infos or any(not ipaddress.ip_address(sa[0]).is_global for *_, sa in infos):
            raise InvalidURL("private, loopback and link-local addresses are not allowed")
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect could point at an internal address


_opener = urllib.request.build_opener(_NoRedirect)


def _post(url: str, body: bytes) -> None:
    req = urllib.request.Request(url, body, {"Content-Type": "application/json",
                                             "User-Agent": "nvda-notify/1.0"}, method="POST")
    with _opener.open(req, timeout=TIMEOUT_SECONDS) as r:
        r.read(1024)


class Notifier:
    def __init__(self, models_path: str, sender=_post, allow_private: bool = False):
        self.path = os.path.join(models_path, "subscriptions.json")
        self.sender, self.allow_private = sender, allow_private
        self._lock = threading.Lock()

    def _load(self) -> list[str]:
        try:
            with open(self.path) as f:
                return list(json.load(f))
        except (OSError, ValueError):
            return []

    def subscribe(self, url: str) -> bool:
        """Returns True if added, False if already subscribed. Raises InvalidURL / OverflowError."""
        url = check_url(url, self.allow_private)
        with self._lock:
            subs = self._load()
            if url in subs:
                return False
            if len(subs) >= MAX_SUBSCRIBERS:
                raise OverflowError("subscriber limit reached")
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            write_json_atomic(self.path, subs + [url])
        return True

    def unsubscribe(self, url: str) -> bool:
        url = (url or "").strip()
        with self._lock:
            subs = self._load()
            if url not in subs:
                return False
            write_json_atomic(self.path, [s for s in subs if s != url])
        return True

    def count(self) -> int:
        return len(self._load())

    def deliver(self, envelope: dict) -> int:
        """POST the envelope to every subscriber; returns the number delivered."""
        body, ok = json.dumps(envelope).encode(), 0
        for url in self._load():
            host = urllib.parse.urlsplit(url).hostname  # log the host only: URLs can hold secrets
            try:
                self.sender(check_url(url, self.allow_private), body)
                ok += 1
                M.NOTIFICATIONS.labels(outcome="sent").inc()
            except Exception as e:  # noqa: BLE001 - a customer endpoint must never affect the agent
                M.NOTIFICATIONS.labels(outcome="failed").inc()
                log.warning("notification to %s failed: %s", host, type(e).__name__)
        return ok

    def notify_async(self, envelope: dict) -> None:
        threading.Thread(target=self.deliver, args=(envelope,), name="nvda-notify", daemon=True).start()
