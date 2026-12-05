"""Full replay against the mock: warm-up, events with malformed + shifted data and
a flaky server, drift-triggered retrain, FINISHED, evidence delivered."""
import time

from conftest import make_bars
from test_agent import SESSION, Rig

N_EVENTS = 6


def volume_drift(bars, matured, reference_end, state):
    """Small real detector for the test: last-5 mean volume vs the previous 60."""
    vols = [b["volume"] for b in bars]
    ratio = (sum(vols[-5:]) / 5) / (sum(vols[-65:-5]) / 60)
    detected = ratio > 2.0
    actionable = detected and not state.get("active")  # rising edge only
    state["active"] = detected
    return {"detected": detected, "actionable": actionable, "statistics": {"volume_ratio": ratio},
            "thresholds": {"volume_ratio": 2.0}, "window": {"current": 5, "reference": 60},
            "reason": f"volume ratio {ratio:.2f}"}


def write_csv(path, bars):
    with open(path, "w") as f:
        f.write("date,open,high,low,close,volume\n")
        f.writelines(f"{b['date']},{b['open']},{b['high']},{b['low']},{b['close']},{b['volume']}\n" for b in bars)


def test_full_replay_with_malformed_shift_and_flaky(tmp_path):
    csv = tmp_path / "nvda.csv"
    write_csv(csv, make_bars(600, seed=3))
    rig = Rig(tmp_path, dataset=str(csv), drift_fn=volume_drift, events=N_EVENTS,
              scenarios=["malformed", "shift", "flaky"])
    m = rig.mock
    rig.poll()  # WAITING warm-up -> startup model
    assert rig.agent.state == "WAITING" and rig.agent.meta["version"] == "nvda-v1"
    while m.phase != "FINISHED":
        rig.advance()
        rig.poll(2)  # a repeated poll must never create a second decision
    rig.agent.wait_training(60)
    assert rig.agent.state == "FINISHED" and rig.agent.finished

    # every OPEN event: exactly one accepted record, receipt persisted locally
    lines = rig.log("predictions.jsonl")
    for k in range(1, N_EVENTS + 1):
        eid = f"evt-{k:04d}"
        accepted = [l for l in lines if l["event_id"] == eid and l["receipt"]]
        assert len(accepted) == 1, eid
        assert [l["http_status"] for l in lines if l["event_id"] == eid] == [503, 201]  # flaky, then retried
        server = m.predictions[(SESSION, "23I-0717", eid)]
        assert rig.agent.store.get_event(eid)["receipt"] == server["receipt"] == accepted[0]["receipt"]

    payloads = {p["payload"]["event_id"]: p["payload"] for p in lines if p["receipt"]}
    bad = f"evt-{m.malformed_event:04d}"
    assert payloads[bad]["status"] == "ABSTAINED" and payloads[bad]["reason_code"] == "INVALID_DATA"
    assert all(p["status"] == "PREDICTED" for e, p in payloads.items() if e != bad)

    # the volume x4 shift is detected, retraining promotes a model that then serves
    assert any(e["outcome"] == "DETECTED" for e in rig.actions("DRIFT_CHECK"))
    assert rig.actions("RETRAIN_REQUESTED") and rig.actions("PROMOTE")
    assert rig.agent.meta["version"] == "nvda-v2"
    assert any(p["drift_detected"] for e, p in payloads.items() if int(e[-4:]) >= m.shift_from_event)
    assert not any(p["drift_detected"] for e, p in payloads.items() if int(e[-4:]) < m.shift_from_event)

    # labels matured, including the last event from the FINISHED bar
    ledger = rig.agent.pstate["ledger"]
    assert len(ledger) == N_EVENTS - 1 and all(r["outcome"] in (0, 1) for r in ledger)

    # central evidence: everything delivered, nothing left pending
    for _ in range(5):
        if rig.agent.deliver_evidence_once() == 0:
            break
    assert rig.agent.store.outbox_entries("pending") == []
    delivered = rig.agent.store.outbox_entries("delivered")
    assert len(delivered) == len(m.evidence) > N_EVENTS
    drift_events = {e["payload"]["event_id"] for e in delivered if e["payload"]["action"] == "DRIFT_CHECK"}
    assert drift_events == {f"evt-{k:04d}" for k in range(1, N_EVENTS + 1)}

    # the original malformed snapshot survives the repaired release
    raw = (tmp_path / "evidence" / "snapshots" / f"{bad}.json").read_text()
    assert '"close":null' in raw.replace(" ", "")


def test_threaded_listener_runs_unattended(tmp_path):
    """start() alone drives a short auto-advancing replay to FINISHED and delivers evidence."""
    rig = Rig(tmp_path, events=3, auto_advance_seconds=0.2, poll_seconds=0.05)
    agent = rig.agent
    agent.start()
    try:
        deadline = time.time() + 60
        while time.time() < deadline and not (agent.finished and not agent._delivery.is_alive()):
            time.sleep(0.1)
    finally:
        agent.stop()
    assert agent.state == "FINISHED"
    assert len(rig.mock.predictions) == 3
    assert rig.agent.store.outbox_entries("pending") == []
    assert len(rig.mock.evidence) >= 3
