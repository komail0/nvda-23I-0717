"""Durable evidence store under EVIDENCE_PATH.

    predictions.jsonl      one line per prediction POST attempt
    agent_events.jsonl     local agent trace (every action)
    agent_receipts.jsonl   one line per central evidence POST attempt
    events/<event>.json    per-event state: pending payload, receipt, attempts
    outbox/<evidence>.json central evidence envelopes, persisted before sending
    snapshots/*.json       raw received bars responses, never overwritten
    agent_state.json, history.json, latest_prediction.json

Nothing here ever sees the bearer token.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

from .registry import write_json_atomic

_SAFE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


def safe_name(key: str) -> str:
    """Filesystem-safe, collision-free file stem for an id from the server."""
    key = str(key)
    if _SAFE.match(key):
        return key
    return re.sub(r"[^A-Za-z0-9._-]", "_", key)[:80] + "-" + hashlib.sha1(key.encode()).hexdigest()[:10]


class Store:
    def __init__(self, evidence_path):
        self.root = Path(evidence_path)
        for sub in ("events", "outbox", "snapshots"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    # --- JSON Lines ---
    def append(self, name: str, obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False, default=str) + "\n"
        with self._lock, open(self.root / name, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

    def read_jsonl(self, name: str) -> list[dict]:
        p = self.root / name
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]

    # --- small JSON documents ---
    def load(self, name: str, default=None):
        p = self.root / name
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

    def save(self, name: str, obj) -> None:
        with self._lock:
            write_json_atomic(self.root / name, obj)

    # --- per-event decision state ---
    def get_event(self, event_id: str) -> dict | None:
        return self.load(f"events/{safe_name(event_id)}.json")

    def put_event(self, event_id: str, rec: dict) -> None:
        self.save(f"events/{safe_name(event_id)}.json", rec)

    def set_latest_prediction(self, payload: dict) -> None:
        self.save("latest_prediction.json", payload)

    def latest_prediction(self) -> dict | None:
        """Last attempted prediction envelope (for GET /prediction/latest)."""
        return self.load("latest_prediction.json")

    # --- raw snapshots ---
    def archive_snapshot(self, name: str, raw_text: str) -> str:
        """Write the exact received text; an existing archive is never overwritten,
        so the original survives a later repaired snapshot of the same event."""
        stem = safe_name(name)
        with self._lock:
            for i in range(1, 10_000):
                p = self.root / "snapshots" / (f"{stem}.json" if i == 1 else f"{stem}.{i}.json")
                try:
                    with open(p, "x", encoding="utf-8") as f:
                        f.write(raw_text)
                    return str(p.relative_to(self.root))
                except FileExistsError:
                    continue
        raise RuntimeError(f"too many snapshots for {name}")

    # --- central evidence outbox ---
    def outbox_add(self, envelope: dict) -> bool:
        """Persist an evidence envelope before delivery. An id already present keeps
        its original payload (a restart must resend the identical envelope)."""
        p = self.root / "outbox" / f"{safe_name(envelope['evidence_id'])}.json"
        with self._lock:
            if p.exists():
                return False
            write_json_atomic(p, {"seq": time.time_ns(), "state": "pending", "attempts": 0,
                                  "receipt": None, "payload": envelope})
            return True

    def outbox_entries(self, state: str | None = None) -> list[dict]:
        with self._lock:
            items = [json.loads(p.read_text(encoding="utf-8")) for p in (self.root / "outbox").glob("*.json")]
        items = [e for e in items if state is None or e["state"] == state]
        return sorted(items, key=lambda e: e["seq"])

    def outbox_update(self, entry: dict) -> None:
        self.save(f"outbox/{safe_name(entry['payload']['evidence_id'])}.json", entry)
