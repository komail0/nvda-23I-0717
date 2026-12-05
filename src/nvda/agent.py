"""Autonomous replay agent: polls the instructor API, decides once per event,
submits with durable idempotency, detects drift, retrains in the background and
delivers central evidence from a durable outbox.

Agent states (GET /agent/status "state"):
    STARTING       thread started, loading / bootstrapping the model
    OFFLINE_READY  offline mode: model bootstrapped, no API calls are ever made
    WAITING        replay session WAITING: warm-up history loaded, no prediction
    PROCESSING     handling an OPEN event (fetch, validate, drift, decide, submit)
    SUBMITTED      the current event's decision is accepted (receipt stored)
    SUBMIT_FAILED  the current event's decision was not accepted (4xx or deadline)
    CLOSED         event window closed; waiting for the next OPEN event
    FINISHED       replay finished; prediction polling stopped, evidence delivery continues
    ERROR          configuration/auth/session error or unexpected failure; keeps polling
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time

from . import metrics as M
from .client import MarketClient, Result, parse_utc
from .data import ValidHistory, canonical_sha256, load_csv, to_frame, validate_bars
from .model import direction as model_direction
from .model import predict_proba_up
from .registry import now_utc
from .store import Store

log = logging.getLogger("nvda.agent")

ACTIONS = ("FETCH", "VALIDATE", "DRIFT_CHECK", "RETRAIN_REQUESTED", "TRAIN", "QUALITY_CHECK",
           "PROMOTE", "REJECT", "PREDICT", "SUBMIT", "ABSTAIN", "ERROR")
CENTRAL_ACTIONS = {"DRIFT_CHECK", "RETRAIN_REQUESTED", "TRAIN", "QUALITY_CHECK", "PROMOTE", "REJECT",
                   "ABSTAIN", "ERROR"}  # + VALIDATE when it fails
MAX_EVIDENCE_BYTES = 64 * 1024
PRED_PATH, EVIDENCE_PATH = "/v1/predictions", "/v1/agent-events"


def no_drift(bars, matured, reference_end, state) -> dict:
    return {"detected": False, "actionable": False, "statistics": {}, "thresholds": {}, "window": {},
            "reason": "no drift detector configured"}


def clean(obj):
    """JSON-safe copy: numpy scalars -> python, non-finite floats -> None."""
    if isinstance(obj, dict):
        return {str(k): clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [clean(v) for v in obj]
    if hasattr(obj, "item") and callable(obj.item):  # numpy scalar
        obj = obj.item()
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if obj is None or isinstance(obj, (str, int, bool)):
        return obj
    return str(obj)


def build_prediction(*, roll_no, session_id, event_id, as_of, target_date, probability_up, meta,
                     data_sha256, drift_detected, reason_code="OK") -> dict:
    """Contract envelope. probability_up None => ABSTAINED with reason_code."""
    predicted = probability_up is not None
    return {
        "schema_version": "1.0",
        "roll_no": str(roll_no),
        "session_id": session_id,
        "event_id": event_id,
        "symbol": "NVDA",
        "as_of": as_of,
        "target_date": target_date,
        "status": "PREDICTED" if predicted else "ABSTAINED",
        "direction": model_direction(probability_up) if predicted else None,
        "probability_up": float(probability_up) if predicted else None,
        "model_version": meta.get("version") if meta else None,
        "model_sha256": meta.get("model_sha256") if meta else None,
        "trained_through": meta.get("trained_through") if meta else None,
        "data_sha256": data_sha256,
        "drift_detected": bool(drift_detected),
        "reason_code": "OK" if predicted else reason_code,
    }


def _size(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def build_evidence(*, roll_no, session_id, event_id, evidence_id, action, outcome, model_version,
                   details, timestamp_utc=None) -> dict:
    env = {"schema_version": "1.0", "roll_no": str(roll_no), "session_id": session_id, "event_id": event_id,
           "evidence_id": evidence_id, "timestamp_utc": timestamp_utc or now_utc(), "action": action,
           "outcome": str(outcome) or "UNKNOWN", "model_version": model_version, "details": clean(details or {})}
    # stay under the 64 KiB body limit: replace the largest detail values by a size note
    while _size(env) > MAX_EVIDENCE_BYTES - 512 and env["details"]:
        d = env["details"]
        big = max(d, key=lambda k: _size(d[k]))
        if isinstance(d[big], str) and d[big].startswith("<trimmed"):
            env["details"] = {"trimmed": True, "keys": list(d)[:50]}
            break
        d[big] = f"<trimmed {_size(d[big])} bytes>"
    return env


class Agent:
    def __init__(self, settings, registry, client=None, store=None, drift_fn=None, train_fn=None):
        self.settings = settings
        self.registry = registry
        self.replay = settings.is_replay
        self.store = store or Store(settings.evidence_path)
        if self.replay:
            self.client = client or MarketClient.from_settings(settings)
        else:
            self.client = None  # offline never talks to the instructor API
        self.drift_fn = drift_fn or no_drift
        self.train_fn = train_fn
        self.on_prediction = None  # optional hook: called once with each new decision (customer notifications)

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self.model = self.meta = None
        s = self.store.load("agent_state.json", {}) or {}
        self.pstate = {  # persisted between restarts
            "boot": int(s.get("boot", 0)) + 1,
            "drift_state": s.get("drift_state", {}),
            "ledger": s.get("ledger", []),
            "retrain_pending": bool(s.get("retrain_pending", False)),
            "last_event_id": s.get("last_event_id"),
            "last_receipt_id": s.get("last_receipt_id"),
            "drift_detected": s.get("drift_detected"),
        }
        self._save_state()
        self.history = ValidHistory(self.store.load("history.json", []) or [])

        self.state = "STARTING"
        self.phase = None
        self.last_action = None
        self.last_error = None
        self.evidence_deadline = None
        self.finished = False
        self._warmed: set = set()
        self._retrain_queued = False
        self._train_thread: threading.Thread | None = None
        self._thread = self._delivery = None
        self._ev_counts: dict = {}
        self._next_try: dict = {}
        self._last_error_key = None
        self._finished_ts = None

    # ------------------------------------------------------------------ public
    @property
    def ready(self) -> bool:
        return self.model is not None

    @property
    def retraining(self) -> bool:
        return self._train_thread is not None and self._train_thread.is_alive()

    def status(self) -> dict:
        with self._lock:
            return {
                "roll_no": self.settings.roll_no,
                "last_event_id": self.pstate["last_event_id"],
                "state": self.state,
                "last_action": self.last_action,
                "model_version": self.meta.get("version") if self.meta else None,
                "drift_detected": self.pstate["drift_detected"],
                "last_receipt_id": self.pstate["last_receipt_id"],
                "mode": self.settings.data_mode,
                "phase": self.phase,
                "retraining": self.retraining,
                "retrain_pending": self.pstate["retrain_pending"],
                "last_error": self.last_error,
            }

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="nvda-agent", daemon=True)
        self._thread.start()
        if self.replay:
            self._delivery = threading.Thread(target=self._deliver_loop, name="nvda-evidence", daemon=True)
            self._delivery.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for t in (self._thread, self._delivery):
            if t is not None:
                t.join(timeout)

    def reload_model(self) -> None:
        res = self.registry.load_current()
        with self._lock:
            old = self.meta.get("version") if self.meta else None
            self.model, self.meta = res if res else (None, None)
            M.MODEL_INFO.clear()
            if self.meta:
                M.MODEL_INFO.labels(version=self.meta["version"], sha256=self.meta["model_sha256"]).set(1)
                if self.meta["version"] != old:
                    M.MODEL_PROMOTED_TS.set(time.time())
            M.READY.set(1 if self.model is not None else 0)

    def wait_training(self, timeout: float | None = None) -> None:
        t = self._train_thread
        if t is not None:
            t.join(timeout)

    # --------------------------------------------------------------- internals
    def _save_state(self) -> None:
        with self._lock:
            self.store.save("agent_state.json", self.pstate)

    def _save_history(self) -> None:
        self.store.save("history.json", self.history.bars())

    def _evidence_id(self, event_id, action) -> str:
        # Deterministic: re-processing the same event after a restart yields the same
        # ids, and the outbox keeps the first persisted envelope for an id.
        scope = event_id if event_id is not None else f"session-b{self.pstate['boot']}"
        if len(scope) > 90:
            scope = hashlib.sha1(scope.encode()).hexdigest()[:20]
        with self._lock:
            n = self._ev_counts[(scope, action)] = self._ev_counts.get((scope, action), 0) + 1
        return f"{scope}-{action}-{n}"

    def _record(self, action, outcome, details=None, event_id=None, central=None) -> str | None:
        assert action in ACTIONS, action
        details = clean(details or {})
        with self._lock:
            mv = self.meta.get("version") if self.meta else None
            self.last_action = action
        self.store.append("agent_events.jsonl", {
            "timestamp_utc": now_utc(), "roll_no": self.settings.roll_no, "session_id": self.settings.session_id,
            "event_id": event_id, "action": action, "outcome": outcome, "model_version": mv, "details": details})
        if central is None:
            central = action in CENTRAL_ACTIONS
        if not (self.replay and central):
            return None
        eid = self._evidence_id(event_id, action)
        self.store.outbox_add(build_evidence(
            roll_no=self.settings.roll_no, session_id=self.settings.session_id, event_id=event_id,
            evidence_id=eid, action=action, outcome=outcome, model_version=mv, details=details))
        return eid

    def _error(self, where: str, msg: str, event_id=None, state=True) -> None:
        """Record an ERROR once per distinct (where, msg) in a row, so a stuck poll doesn't flood."""
        self.last_error = f"{where}: {msg}"
        if state:
            self.state = "ERROR"
        if self._last_error_key != (where, msg):
            self._last_error_key = (where, msg)
            log.error("%s: %s", where, msg)
            self._record("ERROR", where.upper(), {"where": where, "message": msg}, event_id)

    def _run(self) -> None:
        try:
            self.bootstrap()
        except Exception as e:  # noqa: BLE001 - the listener must keep running
            self._error("bootstrap", f"{type(e).__name__}: {e}", state=False)
        if not self.replay:
            self.state = "OFFLINE_READY"
            return
        while not self._stop.is_set() and not self.finished:
            try:
                wait = self.poll_once()
            except Exception as e:  # noqa: BLE001
                log.exception("poll failed")
                self._error("poll", f"{type(e).__name__}: {e}")
                wait = self.settings.poll_seconds
            self._stop.wait(wait)

    def bootstrap(self) -> None:
        """Load the serving model; offline, train one from the CSV if none exists."""
        self.reload_model()
        if self.model is None and not self.replay:
            bars = validate_bars(load_csv(self.settings.dataset_path)).valid
            if bars:
                self._train(bars, bars[-1]["date"], {"type": "startup", "source": "dataset"}, None)
        if self.replay:
            self.state = "STARTING"

    # ------------------------------------------------------------- replay loop
    def poll_once(self) -> float:
        """One listener iteration. Returns the seconds to wait before the next poll."""
        interval = float(self.settings.poll_seconds)
        if self.finished:
            return interval
        try:
            sess = self.client.get_session()
        except Exception as e:  # noqa: BLE001
            return self._poll_error("session", e, interval)
        ps = sess.get("poll_seconds")
        if isinstance(ps, (int, float)) and not isinstance(ps, bool) and ps > 0:
            interval = float(ps)
        if sess.get("session_id") != self.settings.session_id:
            self._error("session", f"server session_id {sess.get('session_id')!r} != configured SESSION_ID "
                                   f"{self.settings.session_id!r}; not submitting")
            return interval
        if "evidence_deadline_utc" in sess:
            self.evidence_deadline = sess.get("evidence_deadline_utc")
        self.phase = phase = sess.get("phase")
        try:
            if phase == "WAITING":
                self._waiting(sess)
            elif phase == "OPEN":
                self._open(sess)
            elif phase == "CLOSED":
                self._closed(sess)
            elif phase == "FINISHED":
                self._finish(sess)
            else:
                self._error("session", f"unknown phase {phase!r}")
                return interval
        except _PollError as e:
            return self._poll_error("bars", e.cause, interval)
        self._last_error_key = None
        return interval

    def _poll_error(self, what, e, interval) -> float:
        status = getattr(e, "status", None)
        if status in (401, 403):
            kind = "auth"
        elif status == 429:
            kind = "rate_limited"
        elif status is None:
            kind = "network"
        elif status >= 500:
            kind = "unavailable"
        else:
            kind = "bad_response"
        M.POLL_ERRORS.labels(kind=kind).inc()
        if kind == "auth":  # configuration problem: keep listening, but slowly
            self._error(what, f"{e} (check MARKET_API_TOKEN / ROLL_NO)")
            return max(30.0, 6 * interval)
        self._error(what, f"{kind}: {e}", state=False)
        retry_after = getattr(e, "retry_after", None)
        if kind == "rate_limited" and retry_after is not None:
            return max(interval, retry_after)
        return interval

    def _fetch(self, sess, name: str, check_event: bool):
        """GET bars, verify identity against the session; archive verified raw text."""
        try:
            body, raw = self.client.get_bars(self.settings.bars_limit)
        except Exception as e:  # noqa: BLE001
            raise _PollError(e) from e
        eid = sess.get("event_id")
        keys = ("session_id", "event_id", "as_of") if check_event else ("session_id",)
        mismatch = {k: [sess.get(k), body.get(k)] for k in keys if body.get(k) != sess.get(k)}
        if mismatch:
            M.POLL_ERRORS.labels(kind="mismatch").inc()
            self._record("FETCH", "MISMATCH", {"mismatch": mismatch, "action": "discarded, re-poll"}, eid)
            return None
        path = self.store.archive_snapshot(name, raw)
        bars = body.get("bars")
        n = len(bars) if isinstance(bars, list) else None
        self._record("FETCH", "OK", {"snapshot": path, "n_bars": n, "as_of": body.get("as_of")}, eid)
        return bars if isinstance(bars, list) else []

    def _validate_merge(self, bars, event_id):
        rep = validate_bars(bars)
        if rep.failures:
            M.VALIDATION_FAILURES.inc(len(rep.failures))
        details = {"n_bars": len(bars), "n_valid": len(rep.valid), "n_failures": len(rep.failures),
                   "failures": rep.failures[:50]}
        self._record("VALIDATE", "FAIL" if rep.failures else "PASS", details, event_id,
                     central=bool(rep.failures))
        with self._lock:
            self.history.merge(bars, rep)
        self._save_history()
        return rep

    def _settle(self) -> list[dict]:
        """Fill outcomes of past predictions whose as_of and target bars are valid."""
        by_date = self.history.by_date
        with self._lock:
            for r in self.pstate["ledger"]:
                if r.get("outcome") is None and r["as_of"] in by_date and r["target_date"] in by_date:
                    r["outcome"] = int(by_date[r["target_date"]]["close"] > by_date[r["as_of"]]["close"])
            matured = [{k: r[k] for k in ("as_of", "target_date", "probability_up", "outcome")}
                       for r in self.pstate["ledger"] if r.get("outcome") is not None]
        M.MATURED.set(len(matured))
        if matured:
            tail = matured[-20:]
            M.ROLLING_BRIER.set(sum((m["probability_up"] - m["outcome"]) ** 2 for m in tail) / len(tail))
        self._save_state()
        return matured

    def _waiting(self, sess) -> None:
        key = sess.get("as_of")
        if key not in self._warmed:
            bars = self._fetch(sess, f"warmup-{key or 'null'}", check_event=False)
            if bars is None:
                return
            self._validate_merge(bars, None)
            self._warmed.add(key)
        if self.model is None and not self.retraining:
            hist = self.history.bars()
            if hist:
                self._train(hist, hist[-1]["date"], {"type": "startup", "source": "warmup"}, None)
        self.state = "WAITING"

    def _open(self, sess) -> None:
        E = sess.get("event_id")
        rec = self.store.get_event(E) or {}
        self.pstate["last_event_id"] = E
        if rec.get("receipt"):
            self.state = "SUBMITTED"  # a repeated poll is not a new day
            return
        if rec.get("given_up"):
            self.state = "SUBMIT_FAILED"
            return
        if rec.get("payload"):
            self._submit(E, rec, sess.get("deadline_utc"), time.monotonic())  # resend the exact payload
            return
        self.state = "PROCESSING"
        t0 = time.monotonic()
        bars = self._fetch(sess, E, check_event=True)
        if bars is None:
            return
        payload = self._decide(sess, bars)
        rec = {"event_id": E, "payload": payload, "receipt": None, "http_status": None, "attempts": 0,
               "decided_utc": now_utc()}
        self.store.put_event(E, rec)  # persist before sending
        self.store.set_latest_prediction(payload)
        if self.on_prediction:  # must not block or break the submission
            try:
                self.on_prediction(payload)
            except Exception as e:  # noqa: BLE001
                log.warning("on_prediction hook failed: %s", e)
        self._submit(E, rec, sess.get("deadline_utc"), t0)

    def _decide(self, sess, bars) -> dict:
        E, as_of = sess.get("event_id"), sess.get("as_of")
        rep = self._validate_merge(bars, E)
        as_of_valid = any(b["date"] == as_of for b in rep.valid)
        hist = [b for b in self.history.bars() if b["date"] <= as_of]
        matured = self._settle()
        if self.model is None and not self.retraining and self.train_fn is not None and hist:
            # missed the WAITING warm-up (late start): bootstrap now from bars <= as_of
            self._train(hist, hist[-1]["date"], {"type": "startup", "source": "event"}, E)

        with self._lock:
            model, meta = self.model, self.meta
        try:
            dr = self.drift_fn(hist, matured, meta.get("trained_through") if meta else None,
                               self.pstate["drift_state"])
        except Exception as e:  # noqa: BLE001 - a drift bug must not cost the prediction
            dr = {**no_drift(None, None, None, None), "reason": f"drift check failed: {e}", "error": True}
        detected = bool(dr.get("detected"))
        M.DRIFT_DETECTED.set(int(detected))
        for k, v in (dr.get("statistics") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                M.DRIFT_STATISTIC.labels(name=k).set(v)
        base = (dr.get("statistics") or {}).get("perf_baseline_brier")
        if isinstance(base, (int, float)) and math.isfinite(base):
            M.BASELINE_BRIER.set(base)  # same matured window as the rolling model Brier
        with self._lock:
            self.pstate["drift_detected"] = detected
        outcome = "ERROR" if dr.get("error") else ("DETECTED" if detected else "NOT_DETECTED")
        drift_eid = self._record("DRIFT_CHECK", outcome, {
            "detected": detected, "actionable": bool(dr.get("actionable")), "statistics": dr.get("statistics"),
            "thresholds": dr.get("thresholds"), "window": dr.get("window"), "reason": dr.get("reason"),
            "n_matured": len(matured), "reference_end": meta.get("trained_through") if meta else None}, E)
        self._save_state()
        self._maybe_retrain(E, hist, as_of, dr, drift_eid)

        data_sha = canonical_sha256(bars)
        p, reason = None, None
        if not as_of_valid:
            reason = "INVALID_DATA"
        elif model is None:
            reason = "MODEL_UNAVAILABLE"
        else:
            try:
                p = predict_proba_up(model, to_frame(hist)) if len(hist) > 1 else None
            except Exception as e:  # noqa: BLE001
                self._error("predict", f"{type(e).__name__}: {e}", E, state=False)
                p, reason = None, "MODEL_UNAVAILABLE"
            if p is None and reason is None:
                reason = "INSUFFICIENT_DATA"
        if p is not None and data_sha is None:  # contract: null hash only for INVALID_DATA
            p, reason = None, "INVALID_DATA"
        payload = build_prediction(
            roll_no=self.settings.roll_no, session_id=self.settings.session_id, event_id=E, as_of=as_of,
            target_date=sess.get("next_session"), probability_up=p, meta=meta, data_sha256=data_sha,
            drift_detected=detected, reason_code=reason)
        if p is not None:
            self._record("PREDICT", "PREDICTED", {"probability_up": p, "direction": payload["direction"],
                                                  "data_sha256": data_sha, "n_history": len(hist)}, E)
        else:
            self._record("ABSTAIN", reason, {"reason_code": reason, "as_of_valid": as_of_valid,
                                             "n_history": len(hist), "model_loaded": model is not None,
                                             "data_sha256": data_sha}, E)
        return payload

    def _maybe_retrain(self, E, hist, as_of, dr, drift_eid) -> None:
        actionable = bool(dr.get("actionable"))
        with self._lock:
            pending = self.pstate["retrain_pending"]
            if not (actionable or pending):
                return
            running = self.retraining
            if running and not actionable:
                return  # already queued; don't re-record every event
            trigger = {"type": "drift" if actionable else "retry_pending", "event_id": E,
                       "trigger_evidence_id": drift_eid, "reason": dr.get("reason"),
                       "statistics": dr.get("statistics")}
            self.pstate["retrain_pending"] = True  # survives a restart until training completes
            if running:
                self._retrain_queued = True
        self._save_state()
        self._record("RETRAIN_REQUESTED", "QUEUED" if running else "STARTED",
                     {"trigger": trigger, "as_of": as_of, "n_bars": len(hist)}, E)
        if not running:
            self._train_thread = threading.Thread(target=self._train, args=(list(hist), as_of, trigger, E),
                                                  name="nvda-retrain", daemon=True)
            self._train_thread.start()

    def _train(self, bars, as_of, trigger, event_id) -> dict | None:
        """Run train_fn and record TRAIN / QUALITY_CHECK / PROMOTE|REJECT evidence."""
        if self.train_fn is None:
            with self._lock:
                self.pstate["retrain_pending"] = False
            self._save_state()
            self._error("train", "no train_fn configured; cannot train", event_id, state=False)
            return None
        with self._lock:
            old = dict(self.meta) if self.meta else None
        try:
            res = self.train_fn(bars, as_of, trigger) or {}
        except Exception as e:  # noqa: BLE001
            log.exception("train_fn failed")
            res = {"outcome": "failed", "error": f"{type(e).__name__}: {e}"}
        outcome = res.get("outcome") if res.get("outcome") in ("promoted", "rejected", "blocked") else "failed"
        self._record("TRAIN", {"blocked": "BLOCKED", "failed": "FAILED"}.get(outcome, "COMPLETED"), {
            "trigger": trigger, "as_of": as_of, "n_bars": len(bars), "data_sha256": res.get("data_sha256"),
            "label_cutoff": res.get("trained_through"), "candidate_version": res.get("version"),
            "mlflow_run_id": res.get("mlflow_run_id"), "error": res.get("error"), "result": outcome}, event_id)
        if outcome in ("promoted", "rejected"):
            self._record("QUALITY_CHECK", "PASS" if outcome == "promoted" else "FAIL", {
                "gate": res.get("gate"), "candidate_version": res.get("version"),
                "candidate_metrics": res.get("candidate_metrics"),
                "incumbent_version": old.get("version") if old else None,
                "incumbent_metrics": res.get("incumbent_metrics")}, event_id)
        if outcome == "promoted":
            self.reload_model()
            with self._lock:
                new = dict(self.meta) if self.meta else {}
            self._record("PROMOTE", "PROMOTED", {
                "old_version": old.get("version") if old else None,
                "old_sha256": old.get("model_sha256") if old else None,
                "new_version": res.get("version"), "new_sha256": new.get("model_sha256"),
                "serving_version": new.get("version"), "serving_sha256": new.get("model_sha256"),
                "serving_confirmed": new.get("version") == res.get("version"),
                "trained_through": new.get("trained_through"), "registry_pointer": "current.json"}, event_id)
        elif outcome == "rejected":
            self._record("REJECT", "REJECTED", {
                "candidate_version": res.get("version"), "incumbent_version": old.get("version") if old else None,
                "gate": res.get("gate"), "serving_version": self.meta.get("version") if self.meta else None},
                event_id)
        if self.model is None:  # a rejected first candidate still promotes the baseline fallback
            self.reload_model()
        if outcome == "blocked":
            M.RETRAIN_BLOCKED.inc()
        else:
            M.RETRAINS.labels(outcome=outcome).inc()
        with self._lock:
            # blocked: retried on each later event; otherwise only if a new alert queued meanwhile
            self.pstate["retrain_pending"] = outcome == "blocked" or self._retrain_queued
            self._retrain_queued = False
        self._save_state()
        return res

    def _submit(self, E, rec, deadline_utc, t0) -> None:
        payload = rec["payload"]

        def on_attempt(res: Result) -> None:
            rec["attempts"] = rec.get("attempts", 0) + 1
            rec["http_status"] = res.status
            ok = res.accepted
            self.store.append("predictions.jsonl", {
                "timestamp_utc": now_utc(), "roll_no": self.settings.roll_no,
                "session_id": self.settings.session_id, "event_id": E, "attempt_no": rec["attempts"],
                "payload": payload, "http_status": res.status, "receipt": res.body if ok else None,
                "error": None if ok else (res.error or f"HTTP {res.status} without receipt")})
            if ok:
                rec["receipt"] = res.body
            else:
                M.SUBMISSION_FAILURES.inc()
            self.store.put_event(E, rec)

        res = self.client.submit(PRED_PATH, payload, deadline_utc, on_attempt,
                                 max_attempts=1 if rec.get("closed_retry") else None)
        if res.accepted:
            status = payload["status"]
            M.PREDICTIONS.labels(status=status).inc()
            M.EVENTS.labels(decision=status).inc()
            M.LATENCY.observe(time.monotonic() - t0)
            M.LAST_EVENT_TS.set(time.time())
            with self._lock:
                self.pstate["last_receipt_id"] = res.body["receipt_id"]
                if status == "PREDICTED" and not any(r["event_id"] == E for r in self.pstate["ledger"]):
                    self.pstate["ledger"].append({"event_id": E, "as_of": payload["as_of"],
                                                  "target_date": payload["target_date"],
                                                  "probability_up": payload["probability_up"], "outcome": None})
            self._save_state()
            self._record("SUBMIT", "ACCEPTED", {"receipt": res.body, "http_status": res.status,
                                                "attempts": rec["attempts"]}, E)
            self.state = "SUBMITTED"
            return
        if not res.transient or rec.get("closed_retry"):
            rec["given_up"] = {"http_status": res.status, "error": res.error}  # no blind retry
            self.store.put_event(E, rec)
        self.state = "SUBMIT_FAILED"
        self._record("SUBMIT", "REJECTED" if not res.transient else "FAILED",
                     {"http_status": res.status, "error": res.error, "attempts": rec["attempts"]}, E)
        if not res.transient:
            self._error("submit", f"HTTP {res.status}: {res.error}", E, state=False)

    def _closed(self, sess) -> None:
        E = sess.get("event_id")
        rec = self.store.get_event(E) if E else None
        if rec and rec.get("payload") and not rec.get("receipt") and not rec.get("given_up") \
                and not rec.get("closed_retry"):
            rec["closed_retry"] = True  # one identical retry may recover a lost receipt
            self.store.put_event(E, rec)
            self._submit(E, rec, None, time.monotonic())
        self.state = "CLOSED"

    def _finish(self, sess) -> None:
        bars = self._fetch(sess, f"finished-{sess.get('as_of')}", check_event=False)
        if bars is None:
            return
        self._validate_merge(bars, None)
        self._settle()
        self._save_state()
        self.state = "FINISHED"
        self.finished = True
        self._finished_ts = time.time()

    # ------------------------------------------------------- evidence delivery
    def deliver_evidence_once(self) -> int:
        """Try every pending evidence envelope once (respecting backoff). Returns
        the number still pending."""
        deadline = parse_utc(self.evidence_deadline)
        pending = self.store.outbox_entries("pending")
        for entry in pending:
            now = time.time()
            if deadline is not None and now > deadline:
                break
            eid = entry["payload"]["evidence_id"]
            if self._next_try.get(eid, 0) > now:
                continue
            res = self.client.post(EVIDENCE_PATH, entry["payload"])
            ok = res.accepted
            self.store.append("agent_receipts.jsonl", {
                "timestamp_utc": now_utc(), "payload": entry["payload"], "http_status": res.status,
                "receipt": res.body if ok else None,
                "error": None if ok else (res.error or f"HTTP {res.status} without receipt")})
            entry["attempts"] += 1
            if ok:
                entry["state"], entry["receipt"] = "delivered", res.body
            else:
                M.EVIDENCE_FAILURES.inc()
                if res.transient:
                    delay = res.retry_after if res.retry_after is not None else min(2 ** entry["attempts"], 30)
                    self._next_try[eid] = now + delay
                else:
                    entry["state"], entry["error"] = "rejected", f"HTTP {res.status}: {res.error}"
            self.store.outbox_update(entry)
            if res.status == 429:
                break  # rate limited: wait before sending anything else
        return len(self.store.outbox_entries("pending"))

    def _deliver_loop(self) -> None:
        while not self._stop.is_set():
            finished = self.finished  # read before delivering, so nothing recorded meanwhile is skipped
            try:
                left = self.deliver_evidence_once()
            except Exception:  # noqa: BLE001
                log.exception("evidence delivery failed")
                left = -1
            if finished:
                # after FINISHED nothing new is produced once training is done, so stop when
                # the outbox is empty or the evidence cutoff has passed
                dl = parse_utc(self.evidence_deadline)
                if (dl is not None and time.time() > dl) or (left == 0 and not self.retraining):
                    return
            self._stop.wait(1.0)


class _PollError(Exception):
    def __init__(self, cause):
        super().__init__(str(cause))
        self.cause = cause
