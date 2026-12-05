import numpy as np

from nvda.config import POLICY
from nvda.data import validate_bars
from nvda.drift import check_drift, data_drift, performance_drift
from tests.conftest import make_bars


def shifted(bars, ret_mul=1.0, vol_mul=1.0, last=20):
    """Scale the last `last` daily returns and volumes (a regime change), keeping bars valid."""
    out = [dict(b) for b in bars]
    k = len(out) - last
    base = out[k - 1]["close"]
    r = np.diff(np.log([b["close"] for b in out[k - 1:]])) * ret_mul
    for b, c in zip(out[k:], base * np.exp(np.cumsum(r))):
        f = c / b["close"]
        b.update(open=b["open"] * f, high=b["high"] * f, low=b["low"] * f, close=c, volume=int(b["volume"] * vol_mul))
    return out


def test_stable_data_no_drift():
    bars = make_bars(400, seed=3)
    d = data_drift(bars, bars[-21]["date"])
    assert d["sufficient"] and not d["detected"], d


def test_volatility_shift_detected():
    bars = shifted(make_bars(400, seed=3), ret_mul=3.0)
    d = data_drift(bars, bars[-21]["date"])
    assert d["detected"] and "volatility" in d["reason"] and d["statistics"]["volatility_ratio"] > 2.0


def test_volume_shift_detected():
    bars = shifted(make_bars(400, seed=3), vol_mul=4.0)
    d = data_drift(bars, bars[-21]["date"])
    assert d["detected"] and "volume level" in d["reason"] and d["statistics"]["volume_ratio"] > 2.5


def test_insufficient_samples_not_detected():
    bars = shifted(make_bars(60, seed=3), ret_mul=3.0)
    d = data_drift(bars, None)
    assert not d["sufficient"] and not d["detected"]


def test_reference_never_overlaps_current_window():
    bars = make_bars(400, seed=3)
    w = data_drift(bars, bars[-1]["date"])["window"]  # model trained through today
    assert w["reference_end"] < w["current_start"] and w["current_n"] == POLICY.drift_current_window


def test_malformed_rows_are_quality_issues_not_drift():
    bars = make_bars(400, seed=3)
    bars[-3]["close"] = None
    bars[-5]["volume"] = -1
    bars[-7]["high"] = bars[-7]["low"] / 2
    rep = validate_bars(bars)
    assert len(rep.failures) == 3
    assert not check_drift(rep.valid, [], rep.valid[-21]["date"], {})["detected"]


def _matured(bars, prob_fn):
    out = []
    for a, b in zip(bars[-41:-1], bars[-40:]):
        y = int(b["close"] > a["close"])
        out.append({"as_of": a["date"], "target_date": b["date"], "probability_up": prob_fn(y), "outcome": y})
    return out


def test_performance_drift_on_matured_labels():
    bars = make_bars(400, seed=3)
    wrong = performance_drift(bars, _matured(bars, lambda y: 0.9 if y == 0 else 0.1))
    good = performance_drift(bars, _matured(bars, lambda y: 0.55 if y == 1 else 0.45))
    assert wrong["detected"] and wrong["statistics"]["model_brier"] > wrong["statistics"]["baseline_brier"] + 0.05
    assert not good["detected"]
    assert not performance_drift(bars, _matured(bars, lambda y: 0.9)[:10])["sufficient"]


def test_actionable_on_rising_edge_and_after_cooldown():
    calm = make_bars(400, seed=3)
    hot = shifted(calm, ret_mul=3.0)
    state = {}
    assert not check_drift(calm, [], calm[-21]["date"], state)["actionable"]
    first = check_drift(hot, [], hot[-21]["date"], state)
    assert first["detected"] and first["actionable"]
    repeats = [check_drift(hot, [], hot[-21]["date"], state)["actionable"] for _ in range(POLICY.drift_cooldown_events)]
    assert repeats[:-1] == [False] * (POLICY.drift_cooldown_events - 1) and repeats[-1] is True
    assert not check_drift(calm, [], calm[-21]["date"], state)["actionable"]
