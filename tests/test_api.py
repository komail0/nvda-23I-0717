import json
import time

import pytest
from fastapi.testclient import TestClient

from nvda.api import create_app
from nvda.config import ConfigError, Settings
from nvda.registry import Registry
from nvda.train import train_and_gate
from tests.test_promotion import signal_bars

REQUIRED_METRICS = ["nvda_predictions_total", "nvda_data_validation_failures_total", "nvda_drift_detected",
                    "nvda_model_retrains_total", "nvda_prediction_latency_seconds", "nvda_submission_failures_total"]


def offline_settings(tmp_path, csv=True, **extra):
    path = tmp_path / "nvda.csv"
    if csv:
        path.write_text("date,open,high,low,close,volume\n" + "".join(
            f"{b['date']},{b['open']},{b['high']},{b['low']},{b['close']},{b['volume']}\n" for b in signal_bars()))
    return Settings.from_env({"DATA_MODE": "offline", "ROLL_NO": "0023I-0717", "DATASET_PATH": str(path),
                              "EVIDENCE_PATH": str(tmp_path / "ev"), "MODELS_PATH": str(tmp_path / "m"), **extra})


def wait_ready(c, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = c.get("/ready")
        if r.status_code == 200:
            return r
        time.sleep(0.5)
    raise AssertionError("never became ready")


def test_endpoints_offline_bootstrap(tmp_path):
    with TestClient(create_app(offline_settings(tmp_path))) as c:
        h = c.get("/health")
        assert h.status_code == 200 and h.json() == {"status": "ok", "roll_no": "0023I-0717"}
        r = wait_ready(c)  # agent trained a model from the CSV on startup, no manual step
        assert r.json()["ready"] is True and r.json()["model_version"] == "nvda-v1"
        assert c.get("/prediction/latest").status_code == 404
        t0 = time.time()  # the state flips after training finishes logging (just after promotion)
        while c.get("/agent/status").json()["state"] != "OFFLINE_READY" and time.time() - t0 < 30:
            time.sleep(0.2)
        s = c.get("/agent/status").json()
        for k in ("roll_no", "last_event_id", "state", "last_action", "model_version", "drift_detected",
                  "last_receipt_id"):
            assert k in s
        assert s["state"] == "OFFLINE_READY" and s["model_version"] == "nvda-v1"


def test_ready_503_without_model(tmp_path):
    with TestClient(create_app(offline_settings(tmp_path, csv=False, AGENT_ENABLED="false"))) as c:
        r = c.get("/ready")
        assert r.status_code == 503 and r.json() == {"ready": False, "model_version": None}
        assert c.get("/health").status_code == 200


def test_metrics_exposed_before_first_event(tmp_path):
    with TestClient(create_app(offline_settings(tmp_path, csv=False, AGENT_ENABLED="false"))) as c:
        r = c.get("/metrics")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
        for m in REQUIRED_METRICS:
            assert m in r.text
        assert 'nvda_predictions_total{status="PREDICTED"}' in r.text
        assert 'nvda_model_retrains_total{outcome="promoted"}' in r.text


def test_model_promoted_outside_agent_is_reloaded(tmp_path):
    s = offline_settings(tmp_path, csv=False, AGENT_ENABLED="false")
    with TestClient(create_app(s)) as c:
        assert c.get("/ready").status_code == 503
        bars = signal_bars()
        res = train_and_gate(bars, bars[-1]["date"], {"type": "manual"}, settings=s, registry=Registry(s.models_path))
        r = c.get("/ready")
        assert r.status_code == 200 and r.json()["model_version"] == res["version"]


def test_latest_prediction_has_no_secret(tmp_path):
    s = offline_settings(tmp_path, csv=False, AGENT_ENABLED="false")
    app = create_app(s)
    env = {"schema_version": "1.0", "status": "ABSTAINED", "reason_code": "MODEL_UNAVAILABLE"}
    app.state.agent.store.save("latest_prediction.json", env)
    with TestClient(app) as c:
        r = c.get("/prediction/latest")
        assert r.status_code == 200 and r.json() == env and "token" not in json.dumps(r.json()).lower()


def test_replay_without_credentials_rejected():
    with pytest.raises(ConfigError, match="MARKET_API_TOKEN"):
        create_app(Settings.from_env({"DATA_MODE": "replay", "ROLL_NO": "1", "MARKET_API_URL": "http://x",
                                      "SESSION_ID": "s"}))
