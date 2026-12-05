"""Ingestion, validation and canonical hashing of daily OHLCV bars.

Bars are plain dicts {date, open, high, low, close, volume}, exactly as the market
API returns them. Invalid rows are reported and dropped, never repaired or invented.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import date as _date

import pandas as pd

FIELDS = ("date", "open", "high", "low", "close", "volume")
PRICES = ("open", "high", "low", "close")


@dataclass
class ValidationReport:
    valid: list[dict] = field(default_factory=list)      # sorted by date
    failures: list[dict] = field(default_factory=list)   # {"date", "rule", "detail"}

    @property
    def ok(self) -> bool:
        return not self.failures


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _bar_problem(bar) -> tuple[str, str] | None:
    """First broken rule of a single bar, or None if the bar is valid."""
    if not isinstance(bar, dict):
        return "not_an_object", type(bar).__name__
    missing = [k for k in FIELDS if bar.get(k) is None]
    if missing:
        return "missing_field", ",".join(missing)
    d = bar["date"]
    try:
        if not isinstance(d, str) or len(d) != 10:
            raise ValueError
        _date.fromisoformat(d)
    except ValueError:
        return "invalid_date", repr(d)
    for k in PRICES:
        v = bar[k]
        if not _num(v):
            return "non_numeric_price", f"{k}={v!r}"
        if not math.isfinite(v):
            return "non_finite_price", f"{k}={v!r}"
        if v <= 0:
            return "non_positive_price", f"{k}={v!r}"
    o, h, l, c = (bar[k] for k in PRICES)
    if not (l <= min(o, c) and max(o, c) <= h and l <= h):
        return "invalid_ohlc", f"o={o} h={h} l={l} c={c}"
    v = bar["volume"]
    if not _num(v) or not math.isfinite(v):
        return "non_numeric_volume", repr(v)
    if v < 0:
        return "negative_volume", repr(v)
    if isinstance(v, float) and not v.is_integer():
        return "fractional_volume", repr(v)
    return None


def validate_bars(bars: list) -> ValidationReport:
    """Validate a snapshot. Duplicate dates reject every copy (we can't know which
    one is right); out-of-order rows are reported, then sorted (no data invented)."""
    rep = ValidationReport()
    counts: dict[str, int] = {}
    for b in bars:
        if isinstance(b, dict) and isinstance(b.get("date"), str):
            counts[b["date"]] = counts.get(b["date"], 0) + 1
    prev = None
    for b in bars:
        d = b.get("date") if isinstance(b, dict) else None
        problem = _bar_problem(b)
        if problem is None and counts.get(d, 0) > 1:
            problem = ("duplicate_date", d)
        if problem:
            rep.failures.append({"date": d if isinstance(d, str) else None, "rule": problem[0], "detail": problem[1]})
            continue
        if prev is not None and d < prev:
            rep.failures.append({"date": d, "rule": "non_chronological", "detail": f"{d} after {prev}"})
        prev = d if prev is None or d > prev else prev
        rep.valid.append({k: b[k] for k in PRICES} | {"date": d, "volume": int(b["volume"])})
    rep.valid.sort(key=lambda x: x["date"])
    return rep


def canonical_sha256(bars: list) -> str | None:
    """Contract hash of the received snapshot; None if it can't be serialized (NaN etc.)."""
    try:
        ordered = sorted(bars, key=lambda b: str(b.get("date")) if isinstance(b, dict) else "")
        s = json.dumps(ordered, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError):
        return None
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _parse(x: str):
    x = (x or "").strip()
    if not x:
        return None
    try:
        return int(x)
    except ValueError:
        try:
            return float(x)
        except ValueError:
            return x  # left for validation to reject


def load_csv(path: str) -> list[dict]:
    """Read a development CSV into API-shaped bars. Tolerates extra columns and a
    multi-ticker `Name` column (keeps NVDA). Headers are matched case-insensitively."""
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    rows = [{(k or "").strip().lower(): v for k, v in r.items()} for r in rows]
    if rows and "name" in rows[0]:
        rows = [r for r in rows if r["name"] == "NVDA"]
    bars = []
    for r in rows:
        b = {k: _parse(r.get(k)) for k in FIELDS}
        b["date"] = (r.get("date") or "").strip() or None
        if isinstance(b["open"], int):  # prices are floats in the API contract
            b.update({k: float(b[k]) for k in PRICES if isinstance(b[k], int)})
        bars.append(b)
    return bars


def to_frame(bars: list[dict]) -> pd.DataFrame:
    """Valid bars -> DataFrame indexed by date string, ascending."""
    df = pd.DataFrame(bars, columns=list(FIELDS))
    return df.set_index("date").sort_index().astype({"volume": "int64"})


class ValidHistory:
    """Valid bars by date. The latest snapshot is authoritative for the dates it
    covers: a covered date is replaced by its new valid version or, if the new
    version is invalid, dropped (an earlier value is not silently kept)."""

    def __init__(self, bars: list[dict] | None = None):
        self.by_date = {b["date"]: b for b in bars or []}

    def merge(self, snapshot: list, report: ValidationReport) -> None:
        covered = {b.get("date") for b in snapshot if isinstance(b, dict) and isinstance(b.get("date"), str)}
        for d in covered:
            self.by_date.pop(d, None)
        for b in report.valid:
            self.by_date[b["date"]] = b

    def bars(self) -> list[dict]:
        return [self.by_date[d] for d in sorted(self.by_date)]
