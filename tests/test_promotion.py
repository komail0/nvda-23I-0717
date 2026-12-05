import time

import numpy as np
import pytest

import nvda.model as M
import nvda.train as T
from nvda.config import Settings
from nvda.registry import Registry
from nvda.train import train_and_gate
from tests.conftest import make_bars


def signal_bars(n=600, seed=1):
    """Bars whose next-day return follows today's (AR(1)), so a model can genuinely beat the baseline."""
    rng = np.random.default_rng(seed)
    r = np.zeros(n)
    for i in range(1, n):
        r[i] = 0.6 * r[i - 1] + rng.normal(0, 0.02)
    bars = make_bars(n, seed=seed)
    close = 100 * np.exp(np.cumsum(r))
    for b, c in zip(bars, close):
        b.update(open=round(c, 4), high=round(c * 1.01, 4), low=round(c * 0.99, 4), close=round(c, 4))
    return bars


class AlwaysUp:
    """A deliberately bad model: P(UP)=0.95 for every row."""
    def fit(self, X, y):
        return self

    def predict_proba(self, X):
        return np.column_stack([np.full(len(X), 0.05), np.full(len(X), 0.95)])


@pytest.fixture
def bad_family(monkeypatch):
    real = M.make_model
    fake = lambda family, policy=M.POLICY: AlwaysUp() if family == "bad" else real(family, policy)  # noqa: E731
    monkeypatch.setattr(M, "make_model", fake)
    monkeypatch.setattr(T, "make_model", fake)


def test_good_candidate_is_promoted_and_served(settings):
    bars = signal_bars()
    res = train_and_gate(bars, bars[-1]["date"], {"type": "test"}, settings=settings)
    assert res["outcome"] == "promoted" and res["gate"]["passed"]
    assert res["gate"]["candidate_brier"] < res["gate"]["baseline_brier"]
    reg = Registry(settings.models_path)
    model, meta = reg.load_current()
    assert meta["version"] == res["version"] and meta["trained_through"] <= bars[-1]["date"]
    assert res["mlflow_run_id"]  # local file-store run (no server configured in tests)


def test_bad_candidate_rejected_incumbent_keeps_serving(settings, bad_family):
    bars = signal_bars()
    first = train_and_gate(bars, bars[480]["date"], {"type": "test"}, settings=settings)  # older incumbent
    res = train_and_gate(bars, bars[-1]["date"], {"type": "drift"}, settings=settings, family="bad")
    assert res["outcome"] == "rejected" and not res["gate"]["passed"]
    assert res["gate"]["incumbent_check"] == "compared" and res["gate"]["unseen_rows"] >= 20
    assert not res["gate"]["beats_baseline"] and not res["gate"]["beats_incumbent"]
    assert Registry(settings.models_path).current_version() == first["version"]
    assert "fallback_version" not in res


def test_bad_first_candidate_falls_back_to_baseline(settings, bad_family):
    bars = signal_bars()
    res = train_and_gate(bars, bars[-1]["date"], {"type": "startup"}, settings=settings, family="bad")
    assert res["outcome"] == "rejected"
    model, meta = Registry(settings.models_path).load_current()
    assert meta["version"] == res["fallback_version"] and meta["family"] == "baseline"


def test_insufficient_labeled_data_is_blocked(settings):
    bars = make_bars(200)
    res = train_and_gate(bars, bars[-1]["date"], {"type": "drift"}, settings=settings)
    assert res["outcome"] == "blocked" and res["version"] is None
    assert Registry(settings.models_path).versions() == []


def test_training_ignores_bars_after_as_of(settings):
    bars = signal_bars()
    as_of = bars[450]["date"]
    res = train_and_gate(bars, as_of, {"type": "test"}, settings=settings)
    assert res["trained_through"] <= as_of and res["gate"]["holdout_end"] < as_of


def test_unreachable_mlflow_does_not_block_training(tmp_path):
    s = Settings.from_env({"MODELS_PATH": str(tmp_path / "m"), "MLFLOW_TRACKING_URI": "http://127.0.0.1:9"})
    bars = signal_bars()
    t0 = time.time()
    res = train_and_gate(bars, bars[-1]["date"], {"type": "test"}, settings=s)
    assert res["outcome"] == "promoted" and res["mlflow_run_id"] is None and time.time() - t0 < 30


def test_cli_trains_offline_from_csv(tmp_path, monkeypatch, capsys):
    csv = tmp_path / "nvda.csv"
    csv.write_text("date,open,high,low,close,volume\n" + "".join(
        f"{b['date']},{b['open']},{b['high']},{b['low']},{b['close']},{b['volume']}\n" for b in signal_bars()))
    monkeypatch.setenv("DATA_MODE", "offline")
    monkeypatch.setenv("DATASET_PATH", str(csv))
    monkeypatch.setenv("MODELS_PATH", str(tmp_path / "m"))
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    assert T.main([]) == 0
    assert '"outcome": "promoted"' in capsys.readouterr().out


def test_incumbent_never_scored_on_its_own_training_rows(settings):
    """Regression: an incumbent trained through as_of looked better in-sample and blocked every retrain."""
    bars = signal_bars()
    first = train_and_gate(bars, bars[-1]["date"], {"type": "test"}, settings=settings)
    again = train_and_gate(bars, bars[-1]["date"], {"type": "manual"}, settings=settings)
    assert again["gate"]["incumbent_check"].startswith("skipped") and again["gate"]["unseen_rows"] < 20
    assert again["outcome"] == "promoted"
    newer = train_and_gate(signal_bars(700), signal_bars(700)[-1]["date"], {"type": "drift"}, settings=settings)
    assert newer["gate"]["incumbent_check"] == "compared"
    assert newer["gate"]["holdout_start"] < first["trained_through"] <= newer["gate"]["holdout_end"]
