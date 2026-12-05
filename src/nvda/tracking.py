"""MLflow logging that never blocks or breaks training.

Compose points MLFLOW_TRACKING_URI at the MLflow server. Without a URI, runs go
to a local file store under MODELS_PATH/mlruns (MLflow 3 needs an explicit opt-in
for that). Any MLflow failure is logged and returns run_id=None.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)

# fail fast instead of MLflow's default multi-minute retry loop when the server is down
os.environ.setdefault("MLFLOW_HTTP_REQUEST_MAX_RETRIES", "0")
os.environ.setdefault("MLFLOW_HTTP_REQUEST_TIMEOUT", "5")
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

EXPERIMENT = "nvda-direction"


def log_run(tracking_uri: str | None, models_path: str, run_name: str, params: dict, metrics: dict,
            tags: dict, artifacts: list[str]) -> str | None:
    try:
        import mlflow

        if not tracking_uri:
            os.environ.setdefault("MLFLOW_ALLOW_FILE_STORE", "true")
            tracking_uri = "file://" + os.path.abspath(os.path.join(models_path, "mlruns"))
        mlflow.set_tracking_uri(tracking_uri)
        mlflow.set_experiment(EXPERIMENT)
        with mlflow.start_run(run_name=run_name) as run:
            mlflow.log_params({k: str(v)[:500] for k, v in params.items()})
            mlflow.log_metrics({k: float(v) for k, v in metrics.items() if isinstance(v, (int, float))})
            mlflow.set_tags({k: str(v) for k, v in tags.items()})
            for path in artifacts:
                mlflow.log_artifact(path)
            return run.info.run_id
    except Exception as e:  # noqa: BLE001 - tracking is evidence, not a serving dependency
        log.warning("MLflow logging failed (%s: %s); continuing without a run id", type(e).__name__, e)
        return None
