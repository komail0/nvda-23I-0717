"""Student-hosted REST API (host port 8000). Starts the autonomous agent with the service.

GET /health            200 {status:"ok", roll_no} while the process is alive
GET /ready             200/503 {ready, model_version}
GET /prediction/latest last attempted envelope, 404 before the first attempt
GET /metrics           Prometheus text exposition
GET /agent/status      {roll_no, last_event_id, state, last_action, model_version, drift_detected, last_receipt_id, ...}

Optional customer notifications (not part of the integration contract):
GET /                  small page with a "Get notified" popup
POST /subscriptions    {url}: POST every new prediction envelope to this https webhook
DELETE /subscriptions  {url}: stop
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from functools import partial

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .agent import Agent
from .config import Settings
from .drift import check_drift
from .notify import InvalidURL, Notifier
from .registry import Registry
from .train import train_and_gate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


def build_agent(settings: Settings) -> Agent:
    registry = Registry(settings.models_path)
    return Agent(settings, registry,
                 drift_fn=partial(check_drift, policy=settings.policy),
                 train_fn=lambda bars, as_of, trigger: train_and_gate(bars, as_of, trigger,
                                                                      settings=settings, registry=registry))


def create_app(settings: Settings | None = None, agent: Agent | None = None) -> FastAPI:
    settings = settings or Settings.from_env()  # replay without credentials fails here, clearly
    agent = agent or build_agent(settings)
    notifier = Notifier(settings.models_path)
    agent.on_prediction = notifier.notify_async

    @asynccontextmanager
    async def lifespan(_app):
        if settings.agent_enabled:
            agent.start()  # replay listener / offline bootstrap starts with the service, no manual step
        else:
            agent.reload_model()  # API-only replica (Kubernetes scaling); one agent pod submits
            agent.state = "API_ONLY"
        yield
        agent.stop()

    app = FastAPI(title="NVDA Market Intelligence", version="1.0.0", lifespan=lifespan)
    app.state.agent, app.state.settings, app.state.notifier = agent, settings, notifier

    def sync_model():
        """Pick up a model promoted outside the agent thread (e.g. `make train`)."""
        cur = agent.registry.current_version()
        if cur and (agent.meta is None or agent.meta.get("version") != cur):
            agent.reload_model()

    @app.get("/health")
    def health():
        return {"status": "ok", "roll_no": settings.roll_no}

    @app.get("/ready")
    def ready():
        sync_model()
        ok = agent.ready and os.access(settings.evidence_path, os.W_OK)
        body = {"ready": bool(ok), "model_version": agent.meta.get("version") if agent.meta else None}
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.get("/prediction/latest")
    def latest():
        env = agent.store.latest_prediction()
        if env is None:
            return JSONResponse({"error_code": "NOT_FOUND", "message": "no prediction attempted yet"}, 404)
        return env

    @app.get("/metrics")
    def metrics():
        sync_model()
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/agent/status")
    def status():
        sync_model()
        return agent.status()

    @app.get("/", response_class=HTMLResponse)
    def home():
        return PAGE

    @app.post("/subscriptions")
    def subscribe(url: str = Body(..., embed=True)):
        try:
            added = notifier.subscribe(url)
        except InvalidURL as e:
            return JSONResponse({"error_code": "INVALID_URL", "message": str(e)}, 422)
        except OverflowError as e:
            return JSONResponse({"error_code": "LIMIT_REACHED", "message": str(e)}, 429)
        except OSError:
            return JSONResponse({"error_code": "UNAVAILABLE", "message": "subscriptions are read-only here"}, 503)
        return JSONResponse({"subscribed": True, "new": added}, 201 if added else 200)

    @app.delete("/subscriptions")
    def unsubscribe(url: str = Body(..., embed=True)):
        if not notifier.unsubscribe(url):
            return JSONResponse({"error_code": "NOT_FOUND", "message": "not subscribed"}, 404)
        return {"subscribed": False}

    return app


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>NVDA Market Intelligence</title>
<style>
body{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:3rem auto;padding:0 1rem;color:#1a1a1a}
button{font:inherit;padding:.5rem 1rem;border-radius:6px;border:1px solid #1a1a1a;background:#1a1a1a;color:#fff;cursor:pointer}
button.secondary{background:#fff;color:#1a1a1a}
dialog{border:1px solid #ccc;border-radius:8px;padding:1.5rem;max-width:28rem;width:90%}
input{font:inherit;width:100%;box-sizing:border-box;padding:.5rem;margin:.5rem 0 1rem;border:1px solid #888;border-radius:6px}
#msg{min-height:1.5em}.err{color:#b00020}.ok{color:#0a6b2e}small{color:#555}
</style></head><body>
<h1>NVDA Market Intelligence</h1>
<p>Daily estimate of the probability that NVDA closes higher in the next trading session.
Latest: <a href="/prediction/latest">/prediction/latest</a>. Simulated research service, not investment advice.</p>
<button id="open">Get notified</button>
<dialog id="dlg"><form id="f" method="dialog">
<h2 style="margin-top:0">Get notified</h2>
<label for="url">Webhook URL (https)</label>
<input id="url" type="url" required placeholder="https://example.com/hooks/nvda" autocomplete="off">
<small>Each new prediction is POSTed to this URL as JSON, at most once per trading session.</small>
<p id="msg" role="status"></p>
<button type="submit">Subscribe</button> <button type="button" class="secondary" id="unsub">Unsubscribe</button>
<button type="button" class="secondary" id="close">Close</button>
</form></dialog>
<script>
const d=document.getElementById('dlg'),m=document.getElementById('msg'),u=document.getElementById('url');
document.getElementById('open').onclick=()=>{m.textContent='';d.showModal()};
document.getElementById('close').onclick=()=>d.close();
async function send(method){
  if(!u.reportValidity())return;
  const r=await fetch('/subscriptions',{method,headers:{'Content-Type':'application/json'},body:JSON.stringify({url:u.value})});
  const j=await r.json().catch(()=>({}));
  m.className=r.ok?'ok':'err';
  m.textContent=r.ok?(method==='POST'?'Subscribed. New predictions will be posted to this URL.':'Unsubscribed.'):(j.message||'Request failed');
}
document.getElementById('f').onsubmit=e=>{e.preventDefault();send('POST')};
document.getElementById('unsub').onclick=()=>send('DELETE');
</script></body></html>"""


def __getattr__(name):  # `uvicorn nvda.api:app` builds the app on first access, not at import
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
