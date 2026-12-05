import numpy as np
import pytest

from nvda.config import Settings


def make_bars(n=400, start="2016-01-04", seed=0, vol=0.02, volume=30_000_000):
    """Synthetic valid daily bars (business days), as list of dicts like the API."""
    import pandas as pd

    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(start, periods=n).strftime("%Y-%m-%d")
    close = 100 * np.exp(np.cumsum(rng.normal(0, vol, n)))
    open_ = close * np.exp(rng.normal(0, vol / 4, n))
    high = np.maximum(open_, close) * (1 + rng.uniform(0, vol, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, vol, n))
    vols = rng.integers(int(volume * 0.5), int(volume * 1.5), n)
    return [{"date": d, "open": round(float(o), 4), "high": round(float(h), 4), "low": round(float(l), 4),
             "close": round(float(c), 4), "volume": int(v)}
            for d, o, h, l, c, v in zip(dates, open_, high, low, close, vols)]


@pytest.fixture
def bars():
    return make_bars()


@pytest.fixture
def settings(tmp_path):
    return Settings.from_env({"DATA_MODE": "offline", "ROLL_NO": "23I-0717",
                              "EVIDENCE_PATH": str(tmp_path / "evidence"),
                              "MODELS_PATH": str(tmp_path / "models"),
                              "DATASET_PATH": str(tmp_path / "nvda.csv")})
