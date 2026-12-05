"""Data drift and performance (bias) drift. The agent's drift_fn.

Data drift: compare the most recent `drift_current_window` valid sessions with a
reference window of `drift_reference_window` sessions ending at the serving model's
training cutoff (never overlapping the current window):
  * two-sample KS test on daily log returns       (p < drift_ks_pvalue)
  * volatility ratio std(current)/std(reference)  (outside [low, high])
  * volume level: median volume of the current window / median of the
    `drift_volume_ref_window` sessions just before it (outside [low, high]).
    A short volume reference because NVDA volume trends over years; a 250-day
    reference would alarm constantly. Thresholds were measured on the full NVDA
    history (false-alarm rate vs power for injected shifts): DECISIONS.md §6.

Performance drift: Brier of the last `drift_current_window` matured predictions
versus the causal baseline on the same records, once >= perf_min_matured exist.

Only valid bars reach this function, so malformed rows can't look like drift.
Actionable = newly detected, or still detected `drift_cooldown_events` events after
the last alert (state is persisted by the agent).
"""
from __future__ import annotations

import numpy as np
from scipy.stats import ks_2samp

from .config import POLICY, Policy
from .data import to_frame
from .features import make_labels


def _series(bars):
    df = to_frame(bars)
    r = np.log(df["close"].astype(float)).diff()
    return df, r, df["volume"].astype(float)


def data_drift(bars: list[dict], reference_end: str | None, policy: Policy = POLICY) -> dict:
    cw, rw = policy.drift_current_window, policy.drift_reference_window
    df, r, vol = _series(bars)
    cur_idx = df.index[-cw:]
    ref_pool = df.index[(df.index < cur_idx[0]) & ((df.index <= reference_end) if reference_end else True)]
    ref_idx = ref_pool[-rw:]
    window = {"current_start": cur_idx[0] if len(cur_idx) else None, "current_end": df.index[-1] if len(df) else None,
              "current_n": int(len(cur_idx)), "reference_start": ref_idx[0] if len(ref_idx) else None,
              "reference_end": ref_idx[-1] if len(ref_idx) else None, "reference_n": int(len(ref_idx))}
    min_ref = max(60, rw // 4)  # sample requirement: below this the reference is too thin to test
    if len(cur_idx) < cw or len(ref_idx) < min_ref:
        return {"detected": False, "sufficient": False, "statistics": {}, "window": window,
                "reason": f"insufficient samples (current {len(cur_idx)}/{cw}, reference {len(ref_idx)}/{min_ref})"}
    rc, rr = r.loc[cur_idx].dropna(), r.loc[ref_idx].dropna()
    ks_r = ks_2samp(rc, rr)
    ratio = float(rc.std() / rr.std()) if rr.std() > 0 else float("inf")
    vref = vol[df.index < cur_idx[0]].iloc[-policy.drift_volume_ref_window:]
    vratio = float(vol.loc[cur_idx].median() / vref.median()) if vref.median() > 0 else float("inf")
    stats = {"ks_return_stat": float(ks_r.statistic), "ks_return_p": float(ks_r.pvalue),
             "volatility_ratio": ratio, "volume_ratio": vratio}
    reasons = []
    if ks_r.pvalue < policy.drift_ks_pvalue:
        reasons.append("return distribution")
    if not policy.drift_vol_ratio_low <= ratio <= policy.drift_vol_ratio_high:
        reasons.append("volatility ratio")
    if not policy.drift_volume_ratio_low <= vratio <= policy.drift_volume_ratio_high:
        reasons.append("volume level")
    return {"detected": bool(reasons), "sufficient": True, "statistics": stats, "window": window,
            "reason": ", ".join(reasons) or "no data drift"}


def performance_drift(bars: list[dict], matured: list[dict], policy: Policy = POLICY) -> dict:
    recent = sorted(matured, key=lambda m: m["as_of"])[-policy.drift_current_window:]
    if len(matured) < policy.perf_min_matured:
        return {"detected": False, "sufficient": False, "statistics": {"matured": len(matured)},
                "reason": f"{len(matured)} matured < {policy.perf_min_matured}"}
    y_all = make_labels(to_frame(bars))
    dates = list(y_all.index)
    p_m, p_b, y = [], [], []
    for m in recent:
        if m["as_of"] not in y_all.index:
            continue
        i = dates.index(m["as_of"])
        prior = y_all.iloc[max(0, i - policy.baseline_window):i].dropna()
        b = float(np.clip(prior.mean(), policy.baseline_clip_low, policy.baseline_clip_high)) if len(prior) else 0.5
        p_m.append(m["probability_up"]), p_b.append(b), y.append(m["outcome"])
    y = np.asarray(y, float)
    model_brier = float(np.mean((np.asarray(p_m) - y) ** 2)) if len(y) else None
    base_brier = float(np.mean((np.asarray(p_b) - y) ** 2)) if len(y) else None
    detected = model_brier is not None and model_brier > base_brier + policy.perf_brier_margin
    return {"detected": bool(detected), "sufficient": True,
            "statistics": {"matured": len(matured), "window_n": int(len(y)), "model_brier": model_brier,
                           "baseline_brier": base_brier},
            "reason": "model Brier worse than baseline by more than margin" if detected else "no performance drift"}


def check_drift(bars: list[dict], matured: list[dict], reference_end: str | None, state: dict,
                policy: Policy = POLICY) -> dict:
    d = data_drift(bars, reference_end, policy)
    p = performance_drift(bars, matured, policy)
    detected = d["detected"] or p["detected"]
    since = state.get("events_since_alert", 0) + 1
    actionable = detected and (not state.get("active", False) or since >= policy.drift_cooldown_events)
    state["active"] = detected
    state["events_since_alert"] = 0 if actionable else since
    stats = {**d["statistics"], **{f"perf_{k}": v for k, v in p["statistics"].items()}}
    return {
        "detected": detected, "actionable": actionable, "statistics": stats,
        "thresholds": {"ks_pvalue": policy.drift_ks_pvalue, "volatility_ratio_low": policy.drift_vol_ratio_low,
                       "volatility_ratio_high": policy.drift_vol_ratio_high,
                       "volume_ratio_low": policy.drift_volume_ratio_low,
                       "volume_ratio_high": policy.drift_volume_ratio_high,
                       "perf_brier_margin": policy.perf_brier_margin, "perf_min_matured": policy.perf_min_matured,
                       "cooldown_events": policy.drift_cooldown_events},
        "window": d["window"],
        "data_drift": d["detected"], "performance_drift": p["detected"],
        "reason": f"data: {d['reason']}; performance: {p['reason']}",
        # headline numbers for the central DRIFT_CHECK evidence (statistic/threshold)
        "statistic": d["statistics"].get("volatility_ratio"),
        "threshold": [policy.drift_vol_ratio_low, policy.drift_vol_ratio_high],
    }
