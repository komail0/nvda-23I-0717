"""Student-hosted REST API (host port 8000). Starts the autonomous agent with the service.

GET /health            200 {status:"ok", roll_no} while the process is alive
GET /ready             200/503 {ready, model_version}
GET /prediction/latest last attempted envelope, 404 before the first attempt
GET /metrics           Prometheus text exposition
GET /agent/status      {roll_no, last_event_id, state, last_action, model_version, drift_detected, last_receipt_id, ...}

Optional customer notifications (not part of the integration contract):
GET /                  page whose "Get notified" popup opens on load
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
body{font:16px/1.6 system-ui,sans-serif;margin:0;background:#0f172a;color:#e2e8f0}
main{max-width:40rem;margin:4rem auto;padding:0 1.25rem}
h1{color:#5eead4;margin-bottom:.5rem}
a{color:#fbbf24}
.note{color:#94a3b8;font-size:.9rem}
dialog{background:#1e293b;color:#e2e8f0;border:1px solid #5eead4;border-radius:10px;padding:1.5rem;max-width:28rem;width:90%}
dialog::backdrop{background:rgba(2,6,23,.7)}
h2{color:#5eead4;margin-top:0}
input{font:inherit;width:100%;box-sizing:border-box;padding:.55rem;margin:.5rem 0 1rem;border:1px solid #475569;border-radius:6px;background:#0f172a;color:#e2e8f0}
button{font:inherit;padding:.5rem 1rem;border-radius:6px;border:1px solid #5eead4;background:#5eead4;color:#0f172a;cursor:pointer;font-weight:600}
button.secondary{background:transparent;color:#5eead4}
small{color:#94a3b8}#msg{min-height:1.5em}.err{color:#f87171}.ok{color:#4ade80}
</style></head><body><main>
<h1>NVDA Market Intelligence</h1>
<p>Daily estimate of the probability that NVDA closes higher in the next trading session.</p>
<p><a href="/prediction/latest">Latest prediction</a> · <a href="/agent/status">Agent status</a> ·
<a href="/ready">Readiness</a> · <a href="/metrics">Metrics</a> · <a href="/docs">API docs</a></p>
<p class="note">Simulated research service, not investment advice.</p>
</main>
<dialog id="dlg"><form id="f" method="dialog">
<h2>Get notified</h2>
<label for="url">Webhook URL (https)</label>
<input id="url" type="url" required placeholder="https://example.com/hooks/nvda" autocomplete="off">
<small>Each new prediction is POSTed to this URL as JSON, at most once per trading session.</small>
<p id="msg" role="status"></p>
<button type="submit">Subscribe</button> <button type="button" class="secondary" id="unsub">Unsubscribe</button>
<button type="button" class="secondary" id="close">Close</button>
</form></dialog>
<script>
const d=document.getElementById('dlg'),m=document.getElementById('msg'),u=document.getElementById('url');
d.showModal();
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
