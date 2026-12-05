"""Versioned model artifacts with sha256, a `current.json` pointer and fallback.

Layout under MODELS_PATH:
    nvda-v1/model.joblib, nvda-v1/meta.json, ...
    current.json      {"version": ...}  (the serving model)
    history.jsonl     one line per promote/reject/fallback
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import joblib


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json_atomic(path, obj) -> None:
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str))
    os.replace(tmp, path)


class Registry:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def versions(self) -> list[str]:
        vs = [p.name for p in self.root.glob("nvda-v*") if (p / "meta.json").exists()]
        return sorted(vs, key=lambda v: int(re.sub(r"\D", "", v)))

    def save(self, model, meta: dict) -> dict:
        """Store a candidate (not yet serving). Returns meta with version + sha256."""
        nums = [int(re.sub(r"\D", "", v)) for v in self.versions()]
        version = f"nvda-v{max(nums, default=0) + 1}"
        d = self.root / version
        d.mkdir()
        joblib.dump(model, d / "model.joblib")
        meta = {**meta, "version": version, "model_path": str(d / "model.joblib"),
                "model_sha256": sha256_file(d / "model.joblib"), "created_utc": now_utc()}
        write_json_atomic(d / "meta.json", meta)
        return meta

    def meta(self, version: str) -> dict:
        return json.loads((self.root / version / "meta.json").read_text())

    def load(self, version: str):
        """Load an artifact, refusing it if its bytes no longer match the recorded sha256."""
        meta = self.meta(version)
        path = self.root / version / "model.joblib"
        if sha256_file(path) != meta["model_sha256"]:
            raise ValueError(f"{version}: sha256 mismatch")
        return joblib.load(path), meta

    def log(self, **event) -> None:
        with open(self.root / "history.jsonl", "a") as f:
            f.write(json.dumps({"timestamp_utc": now_utc(), **event}, default=str) + "\n")

    def history(self) -> list[dict]:
        p = self.root / "history.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []

    def current_version(self) -> str | None:
        p = self.root / "current.json"
        return json.loads(p.read_text())["version"] if p.exists() else None

    def promote(self, version: str, **details) -> None:
        previous = self.current_version()
        write_json_atomic(self.root / "current.json", {"version": version, "promoted_utc": now_utc()})
        self.log(action="PROMOTE", version=version, previous=previous, **details)

    def load_current(self):
        """(model, meta) of the serving model. If it is missing or corrupt, fall back
        to the most recently promoted earlier version that still loads; None if none."""
        cur = self.current_version()
        promoted = [e["version"] for e in self.history() if e.get("action") == "PROMOTE"]
        order = ([cur] if cur else []) + [v for v in reversed(promoted) if v != cur]
        for v in dict.fromkeys(order):
            try:
                model, meta = self.load(v)
            except Exception as e:  # noqa: BLE001 - any unreadable artifact means: try the previous one
                self.log(action="LOAD_FAILED", version=v, error=str(e))
                continue
            if v != cur:
                write_json_atomic(self.root / "current.json", {"version": v, "promoted_utc": now_utc()})
                self.log(action="FALLBACK", version=v, previous=cur)
            return model, meta
        return None
