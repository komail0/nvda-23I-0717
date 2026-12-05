"""Runtime settings (from environment) and frozen decision policy.

POLICY holds every drift / quality-gate threshold. It is part of the frozen
source: replay mode always uses it unchanged. Offline mode may override the
drift settings through DRIFT_* variables for experiments (docs: "configurable
drift settings"; "runtime settings must not override frozen criteria during replay").
Rationale for each value: DECISIONS.md.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import Mapping


class ConfigError(ValueError):
    """Invalid or missing configuration."""


@dataclass(frozen=True)
class Policy:
    # data
    min_history_bars: int = 21          # longest feature lookback (20) + current bar
    # training / evaluation
    random_seed: int = 42
    min_train_rows: int = 300           # below this a retrain is BLOCKED
    holdout_fraction: float = 0.2       # last 20% of labeled rows = chronological holdout
    walk_forward_folds: int = 5
    baseline_window: int = 60           # instructor baseline: UP fraction of last 60 labels
    baseline_clip_low: float = 0.05
    baseline_clip_high: float = 0.95
    # quality gate: candidate holdout Brier may exceed baseline/incumbent by at most this
    gate_brier_margin_vs_baseline: float = 0.005
    gate_brier_margin_vs_incumbent: float = 0.005
    gate_min_unseen_rows: int = 20      # incumbent compared only on rows after its training cutoff
    # data drift
    drift_reference_window: int = 250   # ~1 trading year of training data
    drift_current_window: int = 20      # ~1 trading month of recent valid bars
    drift_ks_pvalue: float = 0.01
    drift_vol_ratio_high: float = 2.0
    drift_vol_ratio_low: float = 0.5
    drift_volume_ref_window: int = 60   # volume level vs the previous ~3 months (volume trends over years)
    drift_volume_ratio_low: float = 0.4
    drift_volume_ratio_high: float = 2.5
    # performance (bias) drift on matured labels
    perf_min_matured: int = 20
    perf_brier_margin: float = 0.05
    drift_cooldown_events: int = 10     # re-alert while drift persists only after this many events


POLICY = Policy()

_DRIFT_OVERRIDES = {  # env var -> (Policy field, type); offline only
    "DRIFT_REFERENCE_WINDOW": ("drift_reference_window", int),
    "DRIFT_CURRENT_WINDOW": ("drift_current_window", int),
    "DRIFT_KS_PVALUE": ("drift_ks_pvalue", float),
}


def _int(env: Mapping[str, str], key: str, default: int, lo: int, hi: int) -> int:
    raw = env.get(key) or str(default)
    try:
        val = int(raw)
    except ValueError:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from None
    if not lo <= val <= hi:
        raise ConfigError(f"{key} must be in [{lo}, {hi}], got {val}")
    return val


@dataclass(frozen=True)
class Settings:
    data_mode: str
    roll_no: str | None
    dataset_path: str
    market_api_url: str | None
    market_api_token: str | None
    session_id: str | None
    poll_seconds: int
    bars_limit: int
    evidence_path: str
    models_path: str
    mlflow_tracking_uri: str | None
    agent_enabled: bool
    policy: Policy

    def __repr__(self) -> str:  # never print the token
        token = "***" if self.market_api_token else None
        return f"Settings(data_mode={self.data_mode!r}, roll_no={self.roll_no!r}, session_id={self.session_id!r}, token={token})"

    @property
    def is_replay(self) -> bool:
        return self.data_mode == "replay"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        get = lambda k: (env.get(k) or "").strip() or None  # noqa: E731

        mode = (get("DATA_MODE") or "offline").lower()
        if mode not in ("offline", "replay"):
            raise ConfigError(f"DATA_MODE must be 'offline' or 'replay', got {mode!r}")

        url = get("MARKET_API_URL")
        if url:
            url = url.rstrip("/")
            if url.endswith("/v1"):  # docs: base URL without /v1; tolerate it
                url = url[: -len("/v1")]

        if mode == "replay":
            missing = [k for k in ("ROLL_NO", "MARKET_API_URL", "MARKET_API_TOKEN", "SESSION_ID") if not get(k)]
            if missing:
                raise ConfigError(f"DATA_MODE=replay requires {', '.join(missing)} (set them in .env)")
            policy = POLICY
        else:
            url = None  # offline never contacts the instructor API
            policy = POLICY
            for key, (name, typ) in _DRIFT_OVERRIDES.items():
                if get(key):
                    try:
                        policy = replace(policy, **{name: typ(get(key))})
                    except ValueError:
                        raise ConfigError(f"{key} must be {typ.__name__}, got {get(key)!r}") from None

        return cls(
            data_mode=mode,
            roll_no=get("ROLL_NO"),  # string: leading zeros preserved
            dataset_path=get("DATASET_PATH") or "/data/nvda.csv",
            market_api_url=url,
            market_api_token=get("MARKET_API_TOKEN") if mode == "replay" else None,
            session_id=get("SESSION_ID"),
            poll_seconds=_int(env, "POLL_SECONDS", 5, 1, 3600),
            bars_limit=_int(env, "BARS_LIMIT", 750, 1, 1500),
            evidence_path=get("EVIDENCE_PATH") or "/evidence",
            models_path=get("MODELS_PATH") or "/models",
            mlflow_tracking_uri=get("MLFLOW_TRACKING_URI"),
            agent_enabled=(get("AGENT_ENABLED") or "true").lower() not in ("0", "false", "no"),
            policy=policy,
        )
