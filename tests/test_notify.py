"""Optional customer notifications: URL safety, persistence, delivery, agent hook, API."""
import json

import pytest
from fastapi.testclient import TestClient
from test_agent import Rig, metric

from nvda.api import create_app
from nvda.notify import MAX_SUBSCRIBERS, InvalidURL, Notifier, check_url
from tests.test_api import offline_settings


@pytest.mark.parametrize("url", [
    "http://8.8.8.8/hook",                     # not https
    "https://127.0.0.1/hook", "https://localhost/hook",
    "https://10.0.0.5/hook", "https://192.168.1.10/hook",
    "https://169.254.169.254/metadata",        # cloud metadata endpoint
    "https://[::1]/hook",
    "https://user:pw@8.8.8.8/hook",            # credentials in the URL
    "ftp://8.8.8.8/x", "", "not a url",
])
def test_unsafe_urls_rejected(url):
    with pytest.raises(InvalidURL):
        check_url(url)


def test_public_https_url_accepted():
    assert check_url(" https://8.8.8.8/hook ") == "https://8.8.8.8/hook"


def test_subscriptions_persist_outside_evidence_and_dedupe(tmp_path):
    n = Notifier(str(tmp_path / "models"))
    assert n.subscribe("https://8.8.8.8/a") is True
    assert n.subscribe("https://8.8.8.8/a") is False
    assert Notifier(str(tmp_path / "models")).count() == 1  # survives a restart
    assert n.unsubscribe("https://8.8.8.8/a") is True and n.count() == 0
    assert n.unsubscribe("https://8.8.8.8/a") is False


def test_subscriber_cap(tmp_path):
    n = Notifier(str(tmp_path))
    for i in range(MAX_SUBSCRIBERS):
        n.subscribe(f"https://8.8.8.8/{i}")
    with pytest.raises(OverflowError):
        n.subscribe("https://8.8.8.8/one-too-many")


def test_delivery_posts_envelope_and_survives_failures(tmp_path):
    sent = []

    def sender(url, body):
        if "bad" in url:
            raise ConnectionError("down")
        sent.append((url, json.loads(body)))

    n = Notifier(str(tmp_path), sender=sender)
    n.subscribe("https://8.8.8.8/bad")
    n.subscribe("https://8.8.8.8/good")
    failed0 = metric("nvda_customer_notifications_total", outcome="failed")
    env = {"status": "PREDICTED", "probability_up": 0.53, "event_id": "evt-0001"}
    assert n.deliver(env) == 1
    assert sent == [("https://8.8.8.8/good", env)]
    assert metric("nvda_customer_notifications_total", outcome="failed") == failed0 + 1


def test_agent_notifies_once_per_new_decision(tmp_path):
    rig = Rig(tmp_path)
    got = []
    rig.agent.on_prediction = got.append
    rig.to_open()
    rig.poll(4)  # repeated polls of the same event: one decision, one notification
    assert len(got) == 1 and got[0] == rig.agent.store.latest_prediction()
    for _ in range(3):  # OPEN -> CLOSED -> ... -> next OPEN
        if len(got) == 2:
            break
        rig.advance()
        rig.poll(2)
    assert [e["event_id"] for e in got] == ["evt-0001", "evt-0002"]


def test_failing_hook_does_not_block_submission(tmp_path):
    rig = Rig(tmp_path)

    def boom(_):
        raise RuntimeError("customer hook broke")

    rig.agent.on_prediction = boom
    rig.to_open()
    rig.poll()
    assert rig.agent.state == "SUBMITTED" and len(rig.mock.predictions) == 1


def test_api_page_and_subscription_endpoints(tmp_path):
    s = offline_settings(tmp_path, csv=False, AGENT_ENABLED="false")
    with TestClient(create_app(s)) as c:
        page = c.get("/")
        assert page.status_code == 200 and "Get notified" in page.text and "showModal()" in page.text
        assert c.post("/subscriptions", json={"url": "https://127.0.0.1/x"}).status_code == 422
        assert c.post("/subscriptions", json={"url": "https://8.8.8.8/x"}).status_code == 201
        assert c.post("/subscriptions", json={"url": "https://8.8.8.8/x"}).status_code == 200
        assert c.request("DELETE", "/subscriptions", json={"url": "https://8.8.8.8/x"}).status_code == 200
        assert c.request("DELETE", "/subscriptions", json={"url": "https://8.8.8.8/x"}).status_code == 404
        assert not (tmp_path / "ev" / "subscriptions.json").exists()  # never in exported evidence
