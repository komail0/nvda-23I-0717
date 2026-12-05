"""Local mock of the instructor market API (contract v1 + v2 agent-events).

Run:  MOCK_DATASET=data/nvda.csv uvicorn mock.mock_server:app --port 9000

Env: MOCK_TOKEN, MOCK_SESSION_ID, MOCK_DATASET, MOCK_WARMUP_UNTIL, MOCK_EVENTS,
MOCK_WINDOW_SECONDS, MOCK_AUTO_ADVANCE_SECONDS, MOCK_SCENARIO (malformed,shift,flaky).
Admin (no auth): POST /mock/advance, GET /mock/state.

Phases: WAITING -> OPEN evt-0001 -> CLOSED -> OPEN evt-0002 -> ... -> CLOSED -> FINISHED.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from nvda.data import load_csv, validate_bars

PRED_KEYS = {"schema_version", "roll_no", "session_id", "event_id", "symbol", "as_of", "target_date", "status",
             "direction", "probability_up", "model_version", "model_sha256", "trained_through", "data_sha256",
             "drift_detected", "reason_code"}
EVIDENCE_KEYS = {"schema_version", "roll_no", "session_id", "event_id", "evidence_id", "timestamp_utc", "action",
                 "outcome", "model_version", "details"}
ACTIONS = {"FETCH", "VALIDATE", "DRIFT_CHECK", "RETRAIN_REQUESTED", "TRAIN", "QUALITY_CHECK", "PROMOTE", "REJECT",
           "PREDICT", "SUBMIT", "ABSTAIN", "ERROR"}
REASONS = {"INVALID_DATA", "INSUFFICIENT_DATA", "MODEL_UNAVAILABLE", "DRIFT_UNSAFE"}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
MAX_BODY = 64 * 1024


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _err(status: int, code: str, msg: str, headers=None) -> JSONResponse:
    return JSONResponse({"error_code": code, "message": msg}, status_code=status, headers=headers)


def _shift(bars: list[dict], start: int) -> list[dict]:
    """From index `start` on: daily log returns x3, volume x4 (a regime change)."""
    out = copy.deepcopy(bars)
    prev_orig, prev_new = bars[start - 1]["close"], out[start - 1]["close"]
    for i in range(start, len(bars)):
        c = bars[i]["close"]
        new_c = prev_new * math.exp(3 * math.log(c / prev_orig))
        f = new_c / c
        for k in ("open", "high", "low", "close"):
            out[i][k] = round(bars[i][k] * f, 4)
        out[i]["volume"] = int(bars[i]["volume"]) * 4
        prev_orig, prev_new = c, new_c
    return out


class MockState:
    def __init__(self, bars, token, session_id, warmup_until, events, window_seconds, auto_advance_seconds,
                 scenarios, malformed_event, evidence_seconds, poll_seconds, clock):
        bars = validate_bars(bars).valid  # the mock serves clean data; scenarios add the defects
        dates = [b["date"] for b in bars]
        self.w = dates.index(warmup_until) if warmup_until else len(bars) - 1 - 30
        self.n = max(1, min(int(events), len(bars) - 2 - self.w))
        self.scenarios = set(scenarios)
        if "shift" in self.scenarios:
            self.shift_from_event = self.n // 2 + 1
            bars = _shift(bars, self.w + self.shift_from_event)
        self.bars = bars
        self.malformed_event = (malformed_event or max(1, self.n // 3)) if "malformed" in self.scenarios else None
        self.token, self.session_id = token, session_id
        self.window, self.auto = float(window_seconds), float(auto_advance_seconds)
        self.evidence_seconds, self.poll_seconds, self.clock = evidence_seconds, poll_seconds, clock
        self.lock = threading.RLock()
        self.step = 0                     # 0 WAITING, 2k-1 OPEN k, 2k CLOSED k, 2n+1 FINISHED
        self.changed_at = clock()
        self.deadline = self.finished_at = None
        self.predictions: dict = {}       # (session, roll, event) -> {"payload", "receipt"}
        self.evidence: dict = {}          # (session, roll, evidence_id) -> {"payload", "receipt"}
        self.accepted_at: dict = {}       # event_id -> ts
        self.post_counts: dict = {}       # event_id -> number of prediction POSTs
        self.requests: list = []          # (method, path, status)
        self.inject: dict = {"session": [], "bars": [], "predictions": [], "agent-events": []}

    # --- phase machine ---
    @property
    def event(self) -> int | None:
        return (self.step + 1) // 2 if 0 < self.step <= 2 * self.n else None

    @property
    def phase(self) -> str:
        if self.step == 0:
            return "WAITING"
        if self.step > 2 * self.n:
            return "FINISHED"
        return "OPEN" if self.step % 2 else "CLOSED"

    def event_id(self, k) -> str:
        return f"evt-{k:04d}"

    def advance(self) -> None:
        with self.lock:
            if self.phase == "FINISHED":
                return
            self.step += 1
            now = self.changed_at = self.clock()
            self.deadline = now + self.window if self.phase == "OPEN" else None
            if self.phase == "FINISHED":
                self.finished_at = now

    def tick(self) -> None:
        """Apply time-based transitions (deadline close, auto-advance)."""
        with self.lock:
            for _ in range(4 * self.n + 4):
                now, ph = self.clock(), self.phase
                if ph == "OPEN" and now > self.deadline:
                    closed_at = self.deadline
                    self.advance()
                    self.changed_at = closed_at
                elif self.auto > 0 and ph == "WAITING" and now >= self.changed_at + self.auto:
                    self.advance()
                elif self.auto > 0 and ph == "OPEN" and \
                        now >= self.accepted_at.get(self.event_id(self.event), math.inf) + self.auto:
                    self.advance()
                    self.advance()
                elif self.auto > 0 and ph == "CLOSED" and now >= self.changed_at + self.auto:
                    self.advance()
                else:
                    return

    # --- views ---
    def as_of_index(self) -> int:
        if self.phase == "WAITING":
            return self.w
        if self.phase == "FINISHED":
            return self.w + self.n + 1
        return self.w + self.event

    def session(self) -> dict:
        ph, k, i = self.phase, self.event, self.as_of_index()
        live = ph in ("OPEN", "CLOSED")
        return {
            "session_id": self.session_id, "symbol": "NVDA", "mode": "REPLAY", "phase": ph,
            "as_of": None if ph == "WAITING" else self.bars[i]["date"],
            "next_session": self.bars[i + 1]["date"] if live else None,
            "event_id": self.event_id(k) if live else None,
            "deadline_utc": _iso(self.deadline) if live else None,
            "poll_seconds": self.poll_seconds,
            "evidence_deadline_utc": _iso(self.finished_at + self.evidence_seconds)
            if self.finished_at is not None and self.evidence_seconds is not None else None,
        }

    def bars_view(self, limit: int) -> dict:
        s = self.session()
        bars = copy.deepcopy(self.bars[: self.as_of_index() + 1])
        if self.event is not None and self.event == self.malformed_event:
            bars[-1]["close"] = None  # repaired on the next release (the clean copy is kept in self.bars)
        return {"session_id": self.session_id, "event_id": s["event_id"], "as_of": s["as_of"], "bars": bars[-limit:]}

    # --- validation ---
    def check_prediction(self, p) -> tuple[int, str, str] | None:
        if not isinstance(p, dict) or set(p) != PRED_KEYS:
            got = set(p) if isinstance(p, dict) else set()
            return 422, "INVALID_SCHEMA", f"keys mismatch: missing {sorted(PRED_KEYS - got)} extra {sorted(got - PRED_KEYS)}"
        problems = []
        if p["schema_version"] != "1.0":
            problems.append("schema_version")
        if not isinstance(p["roll_no"], str) or not p["roll_no"]:
            problems.append("roll_no")
        if p["symbol"] != "NVDA":
            problems.append("symbol")
        if not isinstance(p["drift_detected"], bool):
            problems.append("drift_detected")
        for k in ("model_sha256", "data_sha256"):
            if p[k] is not None and not (isinstance(p[k], str) and HEX64.match(p[k])):
                problems.append(k)
        if p["status"] == "PREDICTED":
            pr = p["probability_up"]
            if not isinstance(pr, (int, float)) or isinstance(pr, bool) or not 0 <= pr <= 1:
                problems.append("probability_up")
            elif p["direction"] != ("UP" if pr > 0.5 else "DOWN"):
                problems.append("direction")
            if p["reason_code"] != "OK":
                problems.append("reason_code")
            if p["data_sha256"] is None or p["model_version"] is None:
                problems.append("provenance")
        elif p["status"] == "ABSTAINED":
            if p["direction"] is not None or p["probability_up"] is not None:
                problems.append("abstained direction/probability must be null")
            if p["reason_code"] not in REASONS:
                problems.append("reason_code")
            if p["data_sha256"] is None and p["reason_code"] != "INVALID_DATA":
                problems.append("data_sha256")
        else:
            problems.append("status")
        if problems:
            return 422, "INVALID_PAYLOAD", "invalid: " + ", ".join(problems)
        return None

    def check_evidence(self, e) -> tuple[int, str, str] | None:
        if not isinstance(e, dict) or set(e) != EVIDENCE_KEYS:
            return 422, "INVALID_SCHEMA", "agent-event keys mismatch"
        ok = (e["schema_version"] == "1.0" and isinstance(e["roll_no"], str) and e["roll_no"]
              and isinstance(e["evidence_id"], str) and 0 < len(e["evidence_id"]) <= 128
              and isinstance(e["timestamp_utc"], str) and RFC3339.match(e["timestamp_utc"])
              and e["action"] in ACTIONS and isinstance(e["outcome"], str) and e["outcome"]
              and (e["model_version"] is None or isinstance(e["model_version"], str))
              and (e["event_id"] is None or isinstance(e["event_id"], str))
              and isinstance(e["details"], dict))
        if not ok:
            return 422, "INVALID_PAYLOAD", "invalid agent-event field"
        if e["session_id"] != self.session_id:
            return 409, "SESSION_MISMATCH", "unknown session"
        return None

    def snapshot(self) -> dict:
        return {"phase": self.phase, "event": self.event, "events": self.n, "session": self.session(),
                "scenarios": sorted(self.scenarios), "malformed_event": self.malformed_event,
                "shift_from_event": getattr(self, "shift_from_event", None),
                "predictions": [v | {"key": list(k)} for k, v in self.predictions.items()],
                "agent_events": [v | {"key": list(k)} for k, v in self.evidence.items()],
                "requests": [list(r) for r in self.requests]}


def create_app(bars: list[dict] | None = None, dataset: str | None = None, token: str = "mock-token",
               session_id: str = "mock-session", warmup_until: str | None = None, events: int = 10,
               window_seconds: float = 90, auto_advance_seconds: float = 0, scenarios=(),
               malformed_event: int | None = None, evidence_seconds: float | None = 600,
               poll_seconds: int = 5, clock=time.time) -> FastAPI:
    if bars is None:
        bars = load_csv(dataset or "/data/nvda.csv")
    st = MockState(bars, token, session_id, warmup_until, events, window_seconds, auto_advance_seconds,
                   scenarios, malformed_event, evidence_seconds, poll_seconds, clock)
    app = FastAPI(title="NVDA instructor API mock")
    app.state.mock = st

    def guard(request: Request, kind: str):
        """Auth + injected failures. Returns an error response or None."""
        if request.headers.get("authorization") != f"Bearer {st.token}":
            return _err(401, "UNAUTHORIZED", "invalid credentials")
        if st.inject[kind]:
            status, retry_after = st.inject[kind].pop(0)
            return _err(status, "INJECTED", f"injected {status}",
                        {"Retry-After": str(retry_after)} if retry_after is not None else None)
        return None

    @app.middleware("http")
    async def record(request: Request, call_next):
        resp = await call_next(request)
        if not request.url.path.startswith("/mock/"):
            st.requests.append((request.method, request.url.path, resp.status_code))
        return resp

    @app.get("/v1/session")
    def session(request: Request):
        with st.lock:
            st.tick()
            return guard(request, "session") or st.session()

    @app.get("/v1/bars")
    def get_bars(request: Request, limit: int = 750):
        with st.lock:
            st.tick()
            if (r := guard(request, "bars")) is not None:
                return r
            if not 1 <= limit <= 1500:
                return _err(422, "INVALID_LIMIT", "limit must be 1..1500")
            return st.bars_view(limit)

    async def _body(request: Request):
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return None, _err(413, "TOO_LARGE", f"body {len(raw)} bytes > {MAX_BODY}")
        try:
            return json.loads(raw), None
        except ValueError:
            return None, _err(422, "INVALID_JSON", "body is not JSON")

    @app.post("/v1/predictions")
    async def predictions(request: Request):
        p, bad = await _body(request)
        with st.lock:
            st.tick()
            if (r := guard(request, "predictions")) is not None:
                return r
            if bad is not None:
                return bad
            if (problem := st.check_prediction(p)) is not None:
                return _err(*problem)
            key = (p["session_id"], p["roll_no"], p["event_id"])
            if key in st.predictions:  # identical retry recovers the receipt even after close
                prev = st.predictions[key]
                return prev["receipt"] if prev["payload"] == p else _err(409, "CONFLICT", "different payload already accepted")
            if "flaky" in st.scenarios:
                n = st.post_counts[p["event_id"]] = st.post_counts.get(p["event_id"], 0) + 1
                if n == 1:
                    return _err(503, "UNAVAILABLE", "temporarily unavailable (flaky scenario)")
            s = st.session()
            if p["session_id"] != st.session_id:
                return _err(409, "SESSION_MISMATCH", "unknown or stale session")
            if s["phase"] != "OPEN" or p["event_id"] != s["event_id"]:
                return _err(409, "EVENT_CLOSED", "event is not open")
            if p["as_of"] != s["as_of"] or p["target_date"] != s["next_session"]:
                return _err(422, "INVALID_DATES", "as_of/target_date do not match the event")
            receipt = {"receipt_id": uuid.uuid4().hex, "accepted_at": _iso(st.clock()), "status": "ACCEPTED"}
            st.predictions[key] = {"payload": p, "receipt": receipt}
            st.accepted_at[p["event_id"]] = st.clock()
            return JSONResponse(receipt, status_code=201)

    @app.post("/v1/agent-events")
    async def agent_events(request: Request):
        e, bad = await _body(request)
        with st.lock:
            st.tick()
            if (r := guard(request, "agent-events")) is not None:
                return r
            if bad is not None:
                return bad
            if (problem := st.check_evidence(e)) is not None:
                return _err(*problem)
            key = (e["session_id"], e["roll_no"], e["evidence_id"])
            if key in st.evidence:
                prev = st.evidence[key]
                return prev["receipt"] if prev["payload"] == e else _err(409, "CONFLICT", "evidence_id reused")
            dl = st.session()["evidence_deadline_utc"]
            if dl is not None and _iso(st.clock()) > dl:
                return _err(409, "EVIDENCE_CLOSED", "evidence cutoff passed")
            receipt = {"receipt_id": uuid.uuid4().hex, "accepted_at": _iso(st.clock()), "status": "ACCEPTED"}
            st.evidence[key] = {"payload": e, "receipt": receipt}
            return JSONResponse(receipt, status_code=201)

    @app.post("/mock/advance")
    def advance():
        with st.lock:
            st.advance()
            return st.session()

    @app.get("/mock/state")
    def state():
        with st.lock:
            return st.snapshot()

    return app


def create_app_from_env() -> FastAPI:
    env = lambda k, d=None: os.environ.get(k) or d  # noqa: E731 - compose passes unset keys as ""
    return create_app(
        dataset=env("MOCK_DATASET", "/data/nvda.csv"), token=env("MOCK_TOKEN", "mock-token"),
        session_id=env("MOCK_SESSION_ID", "mock-session"), warmup_until=env("MOCK_WARMUP_UNTIL") or None,
        events=int(env("MOCK_EVENTS", "10")), window_seconds=float(env("MOCK_WINDOW_SECONDS", "90")),
        auto_advance_seconds=float(env("MOCK_AUTO_ADVANCE_SECONDS", "0")),
        scenarios=[s.strip() for s in env("MOCK_SCENARIO", "").split(",") if s.strip()])


_app = None


def __getattr__(name):  # lazy `app`, so importing the module (tests) needs no dataset file
    global _app
    if name == "app":
        if _app is None:
            _app = create_app_from_env()
        return _app
    raise AttributeError(name)
