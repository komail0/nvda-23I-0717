"""Student-hosted REST API (host port 8000). Starts the autonomous agent with the service.

GET /health            200 {status:"ok", roll_no} while the process is alive
GET /ready             200/503 {ready, model_version}
GET /prediction/latest last attempted envelope, 404 before the first attempt
GET /metrics           Prometheus text exposition
GET /agent/status      {roll_no, last_event_id, state, last_action, model_version, drift_detected, last_receipt_id, ...}
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .agent import Agent
from .config import Settings
from .drift import check_drift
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
    app.state.agent, app.state.settings = agent, settings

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

    return app


def __getattr__(name):  # `uvicorn nvda.api:app` builds the app on first access, not at import
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
