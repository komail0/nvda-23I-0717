"""Model families, causal baseline, walk-forward evaluation and prediction."""
from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, balanced_accuracy_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from .config import POLICY, Policy
from .features import FEATURES, labeled_dataset, make_features


class BaselineModel:
    """Instructor's causal baseline: UP fraction of the last `window` labels,
    clipped. Also the last-resort serving model when no ML candidate passes."""

    family = "baseline"

    def __init__(self, policy: Policy = POLICY):
        self.window, self.lo, self.hi = policy.baseline_window, policy.baseline_clip_low, policy.baseline_clip_high
        self.p = 0.5

    def fit(self, X, y):
        tail = np.asarray(y)[-self.window:]
        self.p = float(np.clip(tail.mean(), self.lo, self.hi)) if len(tail) else 0.5
        return self

    def predict_proba(self, X):
        p = np.full(len(X), self.p)
        return np.column_stack([1 - p, p])


def make_model(family: str, policy: Policy = POLICY):
    if family == "logistic":
        return make_pipeline(StandardScaler(), LogisticRegression(C=0.003, max_iter=1000))  # C grid: DECISIONS.md §4
    if family == "hgb":
        return HistGradientBoostingClassifier(max_depth=3, learning_rate=0.05, max_iter=100,
                                              min_samples_leaf=40, random_state=policy.random_seed)
    if family == "baseline":
        return BaselineModel(policy)
    raise ValueError(f"unknown model family {family!r}")


FAMILIES = ("logistic", "hgb", "baseline")


def causal_baseline(y, policy: Policy = POLICY) -> np.ndarray:
    """Baseline probability for each row i from labels strictly before i."""
    y = np.asarray(y, dtype=float)
    out = np.empty(len(y))
    for i in range(len(y)):
        tail = y[max(0, i - policy.baseline_window):i]
        out[i] = np.clip(tail.mean(), policy.baseline_clip_low, policy.baseline_clip_high) if len(tail) else 0.5
    return out


def metrics(y, p) -> dict:
    y, p = np.asarray(y, dtype=int), np.asarray(p, dtype=float)
    pred = (p > 0.5).astype(int)
    pc = np.clip(p, 1e-6, 1 - 1e-6)
    return {
        "n": int(len(y)),
        "accuracy": float(accuracy_score(y, pred)),
        "balanced_accuracy": float(balanced_accuracy_score(y, pred)) if len(set(y)) == 2 else None,
        "brier": float(np.mean((p - y) ** 2)),
        "log_loss": float(-np.mean(y * np.log(pc) + (1 - y) * np.log(1 - pc))),
        "coverage": 1.0,  # offline evaluation predicts every row
        "up_rate": float(y.mean()),
        "pred_up_rate": float(pred.mean()),
    }


def walk_forward(X: pd.DataFrame, y: pd.Series, family: str, policy: Policy = POLICY) -> dict:
    """Expanding-window evaluation: `folds` contiguous test blocks after an initial
    `min_train_rows` training block; each fold trains only on rows before it."""
    n, start = len(y), policy.min_train_rows
    if n - start < policy.walk_forward_folds:
        raise ValueError(f"need > {start + policy.walk_forward_folds} labeled rows, have {n}")
    edges = np.linspace(start, n, policy.walk_forward_folds + 1).astype(int)
    probs, base, ys, folds = [], [], [], []
    for a, b in zip(edges[:-1], edges[1:]):
        m = make_model(family, policy).fit(X.iloc[:a], y.iloc[:a])
        p = m.predict_proba(X.iloc[a:b])[:, 1]
        bl = causal_baseline(y.iloc[:b], policy)[a:b]
        probs.append(p), base.append(bl), ys.append(y.iloc[a:b].to_numpy())
        folds.append({"train_end": X.index[a - 1], "test_start": X.index[a], "test_end": X.index[b - 1],
                      **metrics(ys[-1], p)})
    y_all, p_all, b_all = map(np.concatenate, (ys, probs, base))
    return {"family": family, "overall": metrics(y_all, p_all), "baseline": metrics(y_all, b_all), "folds": folds}


def select_family(df: pd.DataFrame, as_of: str | None = None, policy: Policy = POLICY) -> dict:
    """Walk-forward every family; pick the lowest out-of-sample Brier."""
    X, y, _ = labeled_dataset(df, as_of)
    results = {f: walk_forward(X, y, f, policy) for f in FAMILIES}
    best = min(results, key=lambda f: results[f]["overall"]["brier"])
    return {"best": best, "results": results}


def fit(df: pd.DataFrame, family: str, as_of: str | None = None, policy: Policy = POLICY):
    """Fit on every labeled row available through as_of. Returns (model, info)."""
    X, y, trained_through = labeled_dataset(df, as_of)
    if len(y) < policy.min_train_rows:
        raise InsufficientData(f"{len(y)} labeled rows < {policy.min_train_rows}")
    model = make_model(family, policy).fit(X, y)
    return model, {"family": family, "n_train": int(len(y)), "trained_through": trained_through,
                   "train_start": X.index[0], "features": FEATURES}


class InsufficientData(Exception):
    pass


def predict_proba_up(model, df: pd.DataFrame) -> float | None:
    """P(UP) for the last row of df, or None if its features are incomplete."""
    x = make_features(df).iloc[[-1]]
    if x.isna().any(axis=None):
        return None
    p = float(model.predict_proba(x)[0, 1])
    return p if np.isfinite(p) and 0.0 <= p <= 1.0 else None


def direction(p: float) -> str:
    return "UP" if p > 0.5 else "DOWN"
