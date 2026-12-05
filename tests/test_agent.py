"""Agent behaviour against the in-process mock (no network, no real sleeps)."""
import threading
import time

import httpx
import pytest
from conftest import make_bars
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from mock.mock_server import create_app
from nvda.agent import Agent
from nvda.client import MarketClient
from nvda.config import Settings
from nvda.data import canonical_sha256, to_frame
from nvda.model import fit
from nvda.registry import Registry

TOKEN = "s3cret-mock-token-xyz"
SESSION = "mock-session"


class Crash(BaseException):
    """Simulates the process dying (not caught by the agent's error handling)."""


def metric(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def make_train_fn(registry, outcomes=None, gate=None):
    """Fake train_fn: really fits a logistic model, saves and (if promoted) promotes it.
    `outcomes` scripts the result of each call (default: promoted)."""
    outcomes = list(outcomes or [])
    calls = []

    def train_fn(bars, as_of, trigger):
        calls.append({"as_of": as_of, "trigger": trigger, "n": len(bars)})
        outcome = outcomes.pop(0) if outcomes else "promoted"
        if gate is not None and trigger.get("type") != "startup":
            assert gate.wait(30)
        prev = registry.current_version()
        if outcome == "blocked":
            return {"outcome": "blocked", "version": None, "previous_version": prev, "gate": {},
                    "candidate_metrics": {}, "incumbent_metrics": None, "mlflow_run_id": None,
                    "data_sha256": canonical_sha256(bars), "trained_through": None,
                    "error": "insufficient labeled rows"}
        model, info = fit(to_frame(bars), "logistic", as_of)
        meta = registry.save(model, {**info, "data_sha256": canonical_sha256(bars)})
        gate_res = {"brier_vs_baseline": {"candidate": 0.249, "baseline": 0.25, "margin": 0.005,
                                          "pass": outcome == "promoted"}}
        if outcome == "promoted":
            registry.promote(meta["version"])
        return {"outcome": outcome, "version": meta["version"], "previous_version": prev, "gate": gate_res,
                "candidate_metrics": {"brier": 0.249}, "incumbent_metrics": None, "mlflow_run_id": None,
                "data_sha256": meta["data_sha256"], "trained_through": info["trained_through"], "error": None}

    train_fn.calls = calls
    return train_fn


def scripted_drift(actionable_calls=(1,)):
    """Fake drift_fn: actionable on the given call numbers (1-based)."""
    n = {"calls": 0}

    def drift_fn(bars, matured, reference_end, state):
        n["calls"] += 1
        hit = n["calls"] in actionable_calls
        return {"detected": hit, "actionable": hit, "statistics": {"fake_stat": float(hit)},
                "thresholds": {"fake_stat": 0.5}, "window": {"current": 20}, "reason": "scripted"}

    return drift_fn


def replay_settings(tmp_path, roll="23I-0717", bars_limit=750):
    return Settings.from_env({"DATA_MODE": "replay", "ROLL_NO": roll, "MARKET_API_URL": "http://mock",
                              "BARS_LIMIT": str(bars_limit),
                              "MARKET_API_TOKEN": TOKEN, "SESSION_ID": SESSION, "POLL_SECONDS": "1",
                              "EVIDENCE_PATH": str(tmp_path / "evidence"), "MODELS_PATH": str(tmp_path / "models")})


class Rig:
    """Mock app + agent wired through TestClient; drive with poll() / advance()."""

    def __init__(self, tmp_path, roll="23I-0717", drift_fn=None, outcomes=None, gate=None, bars=None,
                 dataset=None, bars_limit=750, **app_kw):
        app_kw.setdefault("events", 4)
        if dataset is None:
            bars = bars or make_bars(420)
        self.app = create_app(bars=bars, dataset=dataset, token=TOKEN, session_id=SESSION, **app_kw)
        self.mock = self.app.state.mock
        self.http = TestClient(self.app, base_url="http://mock")
        self.sleeps = []
        self.settings = replay_settings(tmp_path, roll, bars_limit)
        self.registry = Registry(self.settings.models_path)
        self.drift_fn = drift_fn
        self.train_fn = make_train_fn(self.registry, outcomes, gate)
        self.agent = self.new_agent()

    def new_agent(self):
        client = MarketClient("http://mock", TOKEN, http=self.http, sleep=self.sleeps.append)
        return Agent(self.settings, self.registry, client=client, drift_fn=self.drift_fn, train_fn=self.train_fn)

    def poll(self, n=1):
        for _ in range(n):
            self.agent.poll_once()

    def advance(self, n=1):
        for _ in range(n):
            self.mock.advance()

    def to_open(self):
        """WAITING warm-up (bootstraps v1), then release the first event."""
        self.poll()
        self.advance()

    def log(self, name):
        return self.agent.store.read_jsonl(name)

    def actions(self, action=None):
        return [e for e in self.log("agent_events.jsonl") if action is None or e["action"] == action]

    def posts(self, path="/v1/predictions"):
        return [r for r in self.mock.requests if r[0] == "POST" and r[1] == path]


def test_waiting_warmup_bootstraps_model_without_predicting(tmp_path):
    rig = Rig(tmp_path)
    rig.poll(3)
    assert rig.agent.state == "WAITING" and rig.agent.ready
    assert rig.agent.meta["version"] == "nvda-v1"
    assert len(rig.train_fn.calls) == 1 and rig.train_fn.calls[0]["trigger"]["type"] == "startup"
    assert len([r for r in rig.mock.requests if r[1] == "/v1/bars"]) == 1  # once per as_of, not every poll
    assert rig.posts() == []


def test_repeated_polls_make_one_decision(tmp_path):
    rig = Rig(tmp_path)
    rig.to_open()
    before = metric("nvda_predictions_total", status="PREDICTED")
    rig.poll(4)
    assert len(rig.posts()) == 1 and len(rig.mock.predictions) == 1
    assert len(rig.log("predictions.jsonl")) == 1
    assert len(rig.actions("PREDICT")) == 1 and len(rig.actions("DRIFT_CHECK")) == 1
    assert rig.agent.state == "SUBMITTED"
    st = rig.agent.status()
    assert st["last_event_id"] == "evt-0001" and st["last_receipt_id"] == rig.log("predictions.jsonl")[0]["receipt"]["receipt_id"]
    assert metric("nvda_predictions_total", status="PREDICTED") == before + 1
    assert rig.agent.store.latest_prediction() == rig.log("predictions.jsonl")[0]["payload"]


def test_restart_mid_event_resends_identical_payload(tmp_path):
    rig = Rig(tmp_path)
    rig.to_open()
    agent1 = rig.agent
    real_post = agent1.client.post

    def post_then_die(path, payload):
        real_post(path, payload)  # server accepts, but we die before persisting the receipt
        raise Crash()

    agent1.client.post = post_then_die
    with pytest.raises(Crash):
        agent1.poll_once()
    pending = agent1.store.get_event("evt-0001")
    assert pending["payload"] and pending["receipt"] is None

    rig.agent = rig.new_agent()  # "restart" on the same evidence dir
    rig.poll(2)
    server = rig.mock.predictions[(SESSION, "23I-0717", "evt-0001")]
    lines = rig.log("predictions.jsonl")
    assert len(lines) == 1 and lines[0]["http_status"] == 200  # identical retry
    assert lines[0]["payload"] == pending["payload"] == server["payload"]
    assert lines[0]["receipt"]["receipt_id"] == server["receipt"]["receipt_id"]
    assert rig.agent.store.get_event("evt-0001")["receipt"]["receipt_id"] == server["receipt"]["receipt_id"]
    assert len(rig.actions("PREDICT")) == 1  # no second decision


@pytest.mark.parametrize("status", [409, 422, 401])
def test_non_retryable_submission_errors_are_not_retried(tmp_path, status):
    rig = Rig(tmp_path)
    rig.to_open()
    rig.mock.inject["predictions"].append((status, None))
    before = metric("nvda_submission_failures_total")
    rig.poll(3)
    lines = rig.log("predictions.jsonl")
    assert len(lines) == 1 and lines[0]["http_status"] == status and lines[0]["receipt"] is None
    assert lines[0]["error"]
    assert len(rig.posts()) == 1 and rig.sleeps == []
    assert rig.agent.state == "SUBMIT_FAILED"
    assert metric("nvda_submission_failures_total") == before + 1


def test_503_then_201_retries_same_payload(tmp_path):
    rig = Rig(tmp_path)
    rig.to_open()
    rig.mock.inject["predictions"].append((503, None))
    rig.poll()
    lines = rig.log("predictions.jsonl")
    assert [l["http_status"] for l in lines] == [503, 201]
    assert [l["attempt_no"] for l in lines] == [1, 2]
    assert lines[0]["payload"] == lines[1]["payload"]
    assert rig.sleeps == [1.0]
    assert rig.agent.state == "SUBMITTED"


def test_429_honours_retry_after(tmp_path):
    rig = Rig(tmp_path)
    rig.to_open()
    rig.mock.inject["predictions"].append((429, 7))
    rig.poll()
    assert [l["http_status"] for l in rig.log("predictions.jsonl")] == [429, 201]
    assert rig.sleeps == [7.0]


def test_poll_429_and_auth_errors(tmp_path):
    rig = Rig(tmp_path)
    rig.mock.inject["session"].append((429, 12))
    assert rig.agent.poll_once() == 12.0
    rig.mock.inject["session"].append((401, None))
    assert rig.agent.poll_once() >= 30  # config error: keep polling, slower
    assert rig.agent.state == "ERROR" and "MARKET_API_TOKEN" in rig.agent.status()["last_error"]
    rig.poll()
    assert rig.agent.state == "WAITING"


def test_session_id_mismatch_is_an_error(tmp_path):
    rig = Rig(tmp_path)
    rig.mock.session_id = "other-session"
    rig.poll()
    assert rig.agent.state == "ERROR" and "SESSION_ID" in rig.agent.last_error
    assert [r for r in rig.mock.requests if r[1] == "/v1/bars"] == []


def test_event_mismatch_between_session_and_bars_is_discarded(tmp_path):
    rig = Rig(tmp_path)
    rig.to_open()
    real = rig.agent.client.get_bars

    def stale_bars(limit):
        body, raw = real(limit)
        return {**body, "event_id": "evt-9999"}, raw

    rig.agent.client.get_bars = stale_bars
    rig.poll()
    assert rig.posts() == [] and rig.actions("FETCH")[-1]["outcome"] == "MISMATCH"
    assert rig.actions("PREDICT") == [] and rig.actions("ABSTAIN") == []
    rig.agent.client.get_bars = real
    rig.poll()
    assert len(rig.posts()) == 1


def test_closed_makes_no_new_submission(tmp_path):
    rig = Rig(tmp_path)
    rig.to_open()
    rig.advance()  # closes before the agent saw the event
    rig.poll(3)
    assert rig.posts() == [] and rig.agent.state == "CLOSED"
    assert rig.agent.store.get_event("evt-0001") is None


def test_closed_with_pending_payload_tries_one_identical_retry(tmp_path):
    rig = Rig(tmp_path)
    rig.to_open()
    real_post = rig.agent.client.post
    rig.agent.client.post = lambda path, payload: (_ for _ in ()).throw(Crash())
    with pytest.raises(Crash):
        rig.poll()
    rig.agent.client.post = real_post
    rig.advance()  # CLOSED; the server never accepted it
    rig.poll(3)
    lines = rig.log("predictions.jsonl")
    assert len(lines) == 1 and lines[0]["http_status"] == 409  # one retry, then give up
    assert rig.agent.store.get_event("evt-0001")["given_up"]


def test_finished_stops_polling(tmp_path):
    rig = Rig(tmp_path, events=1)
    rig.to_open()
    rig.poll()
    rig.advance(2)
    rig.poll()
    assert rig.mock.phase == "FINISHED" and rig.agent.state == "FINISHED" and rig.agent.finished
    n = len(rig.mock.requests)
    rig.poll(3)
    assert len(rig.mock.requests) == n
    # the event's label matured from the final bar
    ledger = rig.agent.pstate["ledger"]
    assert len(ledger) == 1 and ledger[0]["outcome"] in (0, 1)


def test_invalid_latest_bar_abstains_and_original_snapshot_is_kept(tmp_path):
    rig = Rig(tmp_path, scenarios=["malformed"], malformed_event=1)
    rig.to_open()
    rig.poll()
    payload = rig.log("predictions.jsonl")[-1]["payload"]
    assert payload["status"] == "ABSTAINED" and payload["reason_code"] == "INVALID_DATA"
    assert payload["direction"] is None and payload["probability_up"] is None
    assert len(payload["data_sha256"]) == 64
    assert rig.actions("VALIDATE")[-1]["outcome"] == "FAIL"
    rig.advance(2)
    rig.poll()
    assert rig.log("predictions.jsonl")[-1]["payload"]["status"] == "PREDICTED"  # repaired release
    raw = (tmp_path / "evidence" / "snapshots" / "evt-0001.json").read_text()
    assert '"close":null' in raw.replace(" ", "")


def test_actionable_drift_retrains_in_background_and_promotes(tmp_path):
    gate = threading.Event()
    rig = Rig(tmp_path, drift_fn=scripted_drift((1,)), gate=gate)
    rig.to_open()
    before = metric("nvda_model_retrains_total", outcome="promoted")
    rig.poll()
    assert rig.agent.retraining  # training blocked on the gate, in its own thread
    assert rig.actions("RETRAIN_REQUESTED")[0]["outcome"] == "STARTED"
    p1 = rig.log("predictions.jsonl")[-1]["payload"]
    assert p1["model_version"] == "nvda-v1" and p1["drift_detected"] is True

    rig.advance(2)  # polling and predicting continue while training runs
    rig.poll()
    p2 = rig.log("predictions.jsonl")[-1]["payload"]
    assert p2["event_id"] == "evt-0002" and p2["model_version"] == "nvda-v1"
    assert rig.agent.status()["retraining"] is True

    gate.set()
    rig.agent.wait_training(30)
    promote = rig.actions("PROMOTE")[-1]
    assert promote["details"]["old_version"] == "nvda-v1" and promote["details"]["new_version"] == "nvda-v2"
    assert promote["details"]["serving_confirmed"] is True
    assert rig.actions("QUALITY_CHECK")[-1]["outcome"] == "PASS"
    assert rig.actions("TRAIN")[-1]["details"]["trigger"]["trigger_evidence_id"] == "evt-0001-DRIFT_CHECK-1"
    assert metric("nvda_model_retrains_total", outcome="promoted") == before + 1

    rig.advance(2)
    rig.poll()
    p3 = rig.log("predictions.jsonl")[-1]["payload"]
    assert p3["event_id"] == "evt-0003" and p3["model_version"] == "nvda-v2"
    assert p3["model_sha256"] == rig.registry.meta("nvda-v2")["model_sha256"]


def test_rejected_candidate_keeps_incumbent(tmp_path):
    rig = Rig(tmp_path, drift_fn=scripted_drift((1,)), outcomes=["promoted", "rejected"])
    rig.to_open()
    rig.poll()
    rig.agent.wait_training(30)
    assert rig.actions("QUALITY_CHECK")[-1]["outcome"] == "FAIL"
    assert rig.actions("REJECT")[-1]["details"]["candidate_version"] == "nvda-v2"
    assert rig.agent.meta["version"] == "nvda-v1" and rig.registry.current_version() == "nvda-v1"


def test_blocked_retrain_is_retried_on_a_later_event(tmp_path):
    rig = Rig(tmp_path, drift_fn=scripted_drift((1,)), outcomes=["promoted", "blocked", "promoted"])
    rig.to_open()
    before = metric("nvda_retrain_blocked_total")
    rig.poll()
    rig.agent.wait_training(30)
    assert rig.actions("TRAIN")[-1]["outcome"] == "BLOCKED"
    assert rig.agent.status()["retrain_pending"] is True
    assert metric("nvda_retrain_blocked_total") == before + 1

    rig.advance(2)
    rig.poll()  # no new alert, but the blocked retrain is retried
    rig.agent.wait_training(30)
    req = rig.actions("RETRAIN_REQUESTED")
    assert len(req) == 2 and req[1]["details"]["trigger"]["type"] == "retry_pending"
    assert rig.actions("PROMOTE") and rig.agent.status()["retrain_pending"] is False

    rig.advance(2)
    rig.poll()
    assert len(rig.actions("RETRAIN_REQUESTED")) == 2


def test_late_start_without_warmup_bootstraps_and_predicts(tmp_path):
    rig = Rig(tmp_path)
    rig.advance()  # already OPEN when the agent first polls
    rig.poll()
    payload = rig.log("predictions.jsonl")[-1]["payload"]
    assert payload["status"] == "PREDICTED" and payload["model_version"] == "nvda-v1"
    assert rig.train_fn.calls[0]["as_of"] <= payload["as_of"]


def test_no_model_and_no_train_fn_abstains_model_unavailable(tmp_path):
    rig = Rig(tmp_path)
    rig.agent.train_fn = None
    rig.to_open()
    rig.poll()
    payload = rig.log("predictions.jsonl")[-1]["payload"]
    assert payload["status"] == "ABSTAINED" and payload["reason_code"] == "MODEL_UNAVAILABLE"
    assert payload["model_version"] is None and payload["drift_detected"] is False
    assert any(e["details"].get("where") == "train" for e in rig.actions("ERROR"))


def test_insufficient_history_abstains(tmp_path):
    rig = Rig(tmp_path, bars_limit=5)
    bars = make_bars(420)
    rig.train_fn(bars, bars[-1]["date"], {"type": "startup"})  # a model exists, but the API window is tiny
    rig.agent.reload_model()
    rig.to_open()
    rig.poll()
    payload = rig.log("predictions.jsonl")[-1]["payload"]
    assert payload["status"] == "ABSTAINED" and payload["reason_code"] == "INSUFFICIENT_DATA"
    assert payload["model_version"] == "nvda-v1"


def test_offline_mode_makes_zero_http_calls(tmp_path, monkeypatch, settings):
    calls = []
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError))
    bars = make_bars(400)
    with open(settings.dataset_path, "w") as f:
        f.write("date,open,high,low,close,volume\n")
        f.writelines(f"{b['date']},{b['open']},{b['high']},{b['low']},{b['close']},{b['volume']}\n" for b in bars)
    registry = Registry(settings.models_path)
    agent = Agent(settings, registry, train_fn=make_train_fn(registry))
    agent.start()
    for _ in range(300):
        if agent.state == "OFFLINE_READY":
            break
        time.sleep(0.05)
    agent.stop()
    assert agent.state == "OFFLINE_READY" and agent.ready and agent.client is None
    assert calls == []
    assert agent.store.outbox_entries() == []
    train = [e for e in agent.store.read_jsonl("agent_events.jsonl") if e["action"] == "TRAIN"]
    assert train and train[0]["event_id"] is None
    assert agent.status()["model_version"] == "nvda-v1"
