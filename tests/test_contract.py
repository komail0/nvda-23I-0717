"""Exact contract shapes of everything the agent sends or logs."""
import json
import re

import pytest
from test_agent import SESSION, TOKEN, Rig, scripted_drift

from nvda.agent import ACTIONS, MAX_EVIDENCE_BYTES, build_evidence, build_prediction

PRED_KEYS = {"schema_version", "roll_no", "session_id", "event_id", "symbol", "as_of", "target_date", "status",
             "direction", "probability_up", "model_version", "model_sha256", "trained_through", "data_sha256",
             "drift_detected", "reason_code"}
ATTEMPT_KEYS = {"timestamp_utc", "roll_no", "session_id", "event_id", "attempt_no", "payload", "http_status",
                "receipt", "error"}
EVENT_KEYS = {"timestamp_utc", "roll_no", "session_id", "event_id", "action", "outcome", "model_version", "details"}
EVIDENCE_KEYS = {"schema_version", "roll_no", "session_id", "event_id", "evidence_id", "timestamp_utc", "action",
                 "outcome", "model_version", "details"}
RECEIPT_KEYS = {"payload", "http_status", "receipt", "timestamp_utc", "error"}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
RFC3339Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
ROLL = "0023I-0717"
META = {"version": "nvda-v3", "model_sha256": "a" * 64, "trained_through": "2025-03-05"}


def _envelope(p=0.63, reason="OK", meta=META, sha="b" * 64):
    return build_prediction(roll_no=ROLL, session_id="s", event_id="evt-0007", as_of="2025-03-06",
                            target_date="2025-03-07", probability_up=p, meta=meta, data_sha256=sha,
                            drift_detected=False, reason_code=reason)


def test_predicted_envelope_exact_keys_and_types():
    e = _envelope()
    assert set(e) == PRED_KEYS
    assert e["schema_version"] == "1.0" and e["symbol"] == "NVDA" and e["status"] == "PREDICTED"
    assert e["roll_no"] == ROLL and isinstance(e["roll_no"], str)
    assert e["direction"] == "UP" and e["probability_up"] == 0.63 and e["reason_code"] == "OK"
    assert e["drift_detected"] is False
    json.dumps(e, allow_nan=False)


def test_abstained_envelope_exact_keys_and_types():
    e = _envelope(p=None, reason="MODEL_UNAVAILABLE", meta=None)
    assert set(e) == PRED_KEYS
    assert e["status"] == "ABSTAINED" and e["direction"] is None and e["probability_up"] is None
    assert e["reason_code"] == "MODEL_UNAVAILABLE"
    assert e["model_version"] is None and e["model_sha256"] is None and e["trained_through"] is None
    assert isinstance(e["drift_detected"], bool)
    e = _envelope(p=None, reason="INVALID_DATA", sha=None)
    assert e["data_sha256"] is None and e["reason_code"] == "INVALID_DATA"


@pytest.mark.parametrize("p,expected", [(0.30, "DOWN"), (0.5, "DOWN"), (0.5000001, "UP"), (0.0, "DOWN"),
                                        (1.0, "UP")])
def test_direction_rule(p, expected):
    assert _envelope(p=p)["direction"] == expected


def test_evidence_envelope_trimmed_to_64k():
    env = build_evidence(roll_no=ROLL, session_id="s", event_id=None, evidence_id="x" * 128, action="TRAIN",
                         outcome="COMPLETED", model_version=None,
                         details={"huge": ["y" * 1000] * 200, "small": 1, "nan": float("nan")})
    assert set(env) == EVIDENCE_KEYS
    body = json.dumps(env, allow_nan=False).encode()
    assert len(body) <= MAX_EVIDENCE_BYTES
    assert env["details"]["small"] == 1 and env["details"]["nan"] is None
    assert env["details"]["huge"].startswith("<trimmed")


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    """A short replay with drift + retrain + a malformed event; evidence delivered."""
    tmp = tmp_path_factory.mktemp("contract")
    rig = Rig(tmp, roll=ROLL, drift_fn=scripted_drift((2,)), scenarios=["malformed"], malformed_event=1)
    rig.to_open()
    for _ in range(3):
        rig.poll()
        rig.agent.wait_training(30)
        rig.advance(2)
    rig.poll()
    for _ in range(5):
        if rig.agent.deliver_evidence_once() == 0:
            break
    return rig, tmp


def test_logged_payloads_follow_the_contract(run):
    rig, _ = run
    lines = rig.log("predictions.jsonl")
    statuses = set()
    for line in lines:
        assert set(line) == ATTEMPT_KEYS
        assert line["roll_no"] == ROLL and isinstance(line["attempt_no"], int)
        assert isinstance(line["http_status"], int) or line["http_status"] is None
        p = line["payload"]
        assert set(p) == PRED_KEYS and p["roll_no"] == ROLL and p["session_id"] == SESSION
        for k in ("model_sha256", "data_sha256"):
            assert p[k] is None or HEX64.match(p[k])
        if p["status"] == "PREDICTED":
            assert 0 <= p["probability_up"] <= 1 and p["direction"] == ("UP" if p["probability_up"] > 0.5 else "DOWN")
            assert HEX64.match(p["model_sha256"]) and HEX64.match(p["data_sha256"])
        statuses.add(p["status"])
        assert line["receipt"] is None or set(line["receipt"]) == {"receipt_id", "accepted_at", "status"}
    assert statuses == {"PREDICTED", "ABSTAINED"}
    # the server stored exactly our logged payloads
    assert sorted(json.dumps(v["payload"], sort_keys=True) for v in rig.mock.predictions.values()) == \
        sorted({json.dumps(l["payload"], sort_keys=True) for l in lines if l["receipt"]})


def test_agent_events_follow_the_contract(run):
    rig, _ = run
    events = rig.log("agent_events.jsonl")
    assert events
    for e in events:
        assert set(e) == EVENT_KEYS
        assert e["action"] in ACTIONS and isinstance(e["outcome"], str) and e["outcome"]
        assert isinstance(e["details"], dict) and RFC3339Z.match(e["timestamp_utc"]) and e["roll_no"] == ROLL
    drift = [e for e in events if e["action"] == "DRIFT_CHECK"]
    assert all({"statistics", "thresholds", "window"} <= set(e["details"]) for e in drift)


def test_central_evidence_follows_the_contract(run):
    rig, _ = run
    receipts = rig.log("agent_receipts.jsonl")
    assert receipts and all(set(r) == RECEIPT_KEYS for r in receipts)
    sent = [r["payload"] for r in receipts]
    ids = [p["evidence_id"] for p in sent]
    assert len(set(ids)) == len(rig.mock.evidence)  # every envelope accepted once
    assert all(r["http_status"] == 201 and r["receipt"]["status"] == "ACCEPTED" for r in receipts)
    for p in sent:
        assert set(p) == EVIDENCE_KEYS and p["schema_version"] == "1.0" and p["roll_no"] == ROLL
        assert 0 < len(p["evidence_id"]) <= 128 and RFC3339Z.match(p["timestamp_utc"])
        assert len(json.dumps(p).encode()) <= MAX_EVIDENCE_BYTES
    actions = {p["action"] for p in sent}
    assert {"DRIFT_CHECK", "VALIDATE", "ABSTAIN", "RETRAIN_REQUESTED", "TRAIN", "QUALITY_CHECK", "PROMOTE"} <= actions
    # one DRIFT_CHECK per processed event
    assert sorted(p["event_id"] for p in sent if p["action"] == "DRIFT_CHECK") == ["evt-0001", "evt-0002", "evt-0003", "evt-0004"]


def test_no_token_anywhere_in_evidence(run):
    _, tmp = run
    files = [p for p in tmp.rglob("*") if p.is_file()]
    assert files
    for p in files:
        assert TOKEN.encode() not in p.read_bytes(), p
