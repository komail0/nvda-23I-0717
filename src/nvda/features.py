"""Past-only features and next-session labels.

Every feature at row t uses only rows <= t (shift / trailing rolling windows).
Label at t: 1 (UP) iff close[t+1] > close[t], ties DOWN; the last row has no label.
Rows are consecutive *valid sessions*; invalid bars were dropped before this step.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

FEATURES = ["r1", "r2", "r5", "r10", "r20", "vol5", "vol20", "vol_ratio",
            "ma20_gap", "range", "clv", "vol_z20", "dvol1"]


def make_features(df: pd.DataFrame) -> pd.DataFrame:
    c = df["close"].astype(float)
    lr = np.log(c / c.shift(1))
    out = pd.DataFrame(index=df.index)
    out["r1"] = lr
    for k in (2, 5, 10, 20):
        out[f"r{k}"] = np.log(c / c.shift(k))
    out["vol5"] = lr.rolling(5).std()
    out["vol20"] = lr.rolling(20).std()
    out["vol_ratio"] = out["vol5"] / out["vol20"]
    out["ma20_gap"] = c / c.rolling(20).mean() - 1
    hl = (df["high"] - df["low"]).astype(float)
    out["range"] = hl / c
    out["clv"] = ((c - df["low"]) / hl.where(hl > 0)).fillna(0.5)
    lv = np.log1p(df["volume"].astype(float))
    sd = lv.rolling(20).std()
    out["vol_z20"] = ((lv - lv.rolling(20).mean()) / sd.where(sd > 0)).fillna(0.0).where(sd.notna())
    out["dvol1"] = lv - lv.shift(1)
    return out.replace([np.inf, -np.inf], np.nan)[FEATURES]


def make_labels(df: pd.DataFrame) -> pd.Series:
    c = df["close"].astype(float)
    nxt = c.shift(-1)
    return (nxt > c).astype(float).where(nxt.notna())


def labeled_dataset(df: pd.DataFrame, as_of: str | None = None):
    """(X, y, dates) of rows with complete features and a known label, using only
    bars dated <= as_of. trained_through = date of the last close used (row t+1)."""
    if as_of is not None:
        df = df[df.index <= as_of]
    X, y = make_features(df), make_labels(df)
    keep = X.notna().all(axis=1) & y.notna()
    # latest observation used in fitting = the next-session close of the last labeled row
    trained_through = df.index[df.index.get_loc(keep[keep].index[-1]) + 1] if keep.any() else None
    return X[keep], y[keep].astype(int), trained_through
