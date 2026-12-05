"""HTTP client for the instructor market API (contract v1/v2).

The bearer token lives only in request headers; it never appears in results,
errors or logs.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import httpx


@dataclass
class Result:
    status: int | None          # None = transport error (timeout, connection refused, ...)
    body: Any = None
    text: str = ""
    error: str | None = None
    retry_after: float | None = None

    @property
    def accepted(self) -> bool:
        b = self.body
        return (self.status in (200, 201) and isinstance(b, dict)
                and bool(b.get("receipt_id")) and b.get("status") == "ACCEPTED")

    @property
    def transient(self) -> bool:
        """Worth retrying the same payload: network, 429, 5xx, or a 2xx without a receipt."""
        if self.accepted:
            return False
        s = self.status
        return s is None or s == 429 or s >= 500 or 200 <= s < 300


class ApiError(Exception):
    def __init__(self, res: Result):
        super().__init__(f"HTTP {res.status}: {res.error}")
        self.result = res
        self.status = res.status
        self.retry_after = res.retry_after


def parse_utc(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _retry_after(r: httpx.Response) -> float | None:
    v = r.headers.get("Retry-After")
    if v is None:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:  # HTTP-date form
        try:
            from email.utils import parsedate_to_datetime
            return max(0.0, parsedate_to_datetime(v).timestamp() - time.time())
        except (TypeError, ValueError):
            return None


class MarketClient:
    def __init__(self, base_url: str, token: str, http: httpx.Client | None = None, timeout: float = 10.0,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        # `http` lets tests pass a fastapi TestClient (an httpx.Client) bound to the mock.
        self._http = http or httpx.Client(base_url=base_url, timeout=timeout)
        self._auth = {"Authorization": f"Bearer {token}"}
        self.sleep, self.clock = sleep, clock

    @classmethod
    def from_settings(cls, settings) -> "MarketClient":
        return cls(settings.market_api_url, settings.market_api_token)

    def _request(self, method: str, path: str, **kw) -> Result:
        headers = {**self._auth, **kw.pop("headers", {})}
        try:
            r = self._http.request(method, path, headers=headers, **kw)
        except httpx.HTTPError as e:
            return Result(None, error=f"{type(e).__name__}: {e}")
        try:
            body = r.json()
        except ValueError:
            body = None
        error = None
        if not 200 <= r.status_code < 300:
            error = (f"{body.get('error_code')}: {body.get('message')}" if isinstance(body, dict)
                     else r.text[:300])
        return Result(r.status_code, body, r.text, error, _retry_after(r))

    def _get_json(self, path: str, **params) -> Result:
        res = self._request("GET", path, params=params or None)
        if res.status != 200:
            raise ApiError(res)
        if not isinstance(res.body, dict):
            res.error = "response is not a JSON object"
            raise ApiError(res)
        return res

    def get_session(self) -> dict:
        return self._get_json("/v1/session").body

    def get_bars(self, limit: int) -> tuple[dict, str]:
        """(parsed body, exact received text) - the text is archived verbatim."""
        res = self._get_json("/v1/bars", limit=limit)
        return res.body, res.text

    def post(self, path: str, payload: dict) -> Result:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return self._request("POST", path, content=data, headers={"Content-Type": "application/json"})

    def submit(self, path: str, payload: dict, deadline_utc: str | None,
               on_attempt: Callable[[Result], None], max_attempts: int | None = None) -> Result:
        """POST the same payload until accepted, a non-transient error, or the deadline.
        Sleeps Retry-After when given, else a short exponential backoff."""
        deadline = parse_utc(deadline_utc)
        if deadline is None and max_attempts is None:
            max_attempts = 5  # no deadline known: bounded, never endless
        backoff, attempt = 1.0, 0
        while True:
            res = self.post(path, payload)
            attempt += 1
            on_attempt(res)
            if res.accepted or not res.transient:
                return res
            if max_attempts is not None and attempt >= max_attempts:
                return res
            wait = res.retry_after if res.retry_after is not None else backoff
            backoff = min(backoff * 2, 8.0)
            if deadline is not None and self.clock() + wait >= deadline:
                return res
            self.sleep(wait)
