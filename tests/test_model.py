import numpy as np
import pytest

from nvda.data import to_frame
from nvda.model import BaselineModel, causal_baseline, direction, fit, predict_proba_up
from nvda.registry import Registry
from tests.conftest import make_bars


@pytest.mark.parametrize("family", ["logistic", "hgb", "baseline"])
def test_probability_is_finite_in_unit_interval(family):
    df = to_frame(make_bars(400))
    model, _ = fit(df, family)
    p = predict_proba_up(model, df)
    assert p is not None and np.isfinite(p) and 0 <= p <= 1


def test_direction_rule_half_is_down():
    assert direction(0.5) == "DOWN" and direction(0.5000001) == "UP" and direction(0.30) == "DOWN"


def test_prediction_none_when_history_too_short():
    df = to_frame(make_bars(400))
    model, _ = fit(df, "logistic")
    assert predict_proba_up(model, df.iloc[:10]) is None


def test_deterministic_training():
    df = to_frame(make_bars(400))
    assert predict_proba_up(fit(df, "hgb")[0], df) == predict_proba_up(fit(df, "hgb")[0], df)


def test_baseline_matches_instructor_rule():
    y = np.array([1] * 70 + [0] * 5)
    assert BaselineModel().fit(None, y).p == pytest.approx(55 / 60)
    assert BaselineModel().fit(None, np.ones(10)).p == 0.95  # clipped
    cb = causal_baseline(np.array([1, 0, 1, 1]))
    assert cb[0] == 0.5 and cb[1] == 0.95 and cb[2] == 0.5  # uses labels strictly before i


def test_registry_roundtrip_hash_and_fallback(tmp_path):
    df = to_frame(make_bars(400))
    reg = Registry(tmp_path)
    m1, info = fit(df, "logistic")
    meta1 = reg.save(m1, info)
    reg.promote(meta1["version"])
    m2, _ = fit(df, "hgb")
    meta2 = reg.save(m2, info)
    reg.promote(meta2["version"])
    model, meta = reg.load_current()
    assert meta["version"] == "nvda-v2" and len(meta["model_sha256"]) == 64
    assert predict_proba_up(model, df) == predict_proba_up(m2, df)
    (tmp_path / "nvda-v2" / "model.joblib").write_bytes(b"corrupt")
    model, meta = reg.load_current()
    assert meta["version"] == "nvda-v1" and reg.current_version() == "nvda-v1"
    assert [e["action"] for e in reg.history()][-2:] == ["LOAD_FAILED", "FALLBACK"]


def test_registry_empty_returns_none(tmp_path):
    assert Registry(tmp_path).load_current() is None
