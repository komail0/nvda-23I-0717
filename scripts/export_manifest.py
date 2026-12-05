"""Write evidence/model_manifest.json, evidence/mlflow_runs.json and
evidence/model_registry_history.jsonl from the running deployment.

    docker compose exec app python scripts/export_manifest.py > /dev/null   # writes into /evidence/export
    make export-evidence                                                   # copies them out

Run inside the app container: it reads MODELS_PATH and the MLflow server.
"""
import json
import os
import shutil
import urllib.request

from nvda.config import Settings
from nvda.registry import Registry

s = Settings.from_env()
reg = Registry(s.models_path)
out = os.path.join(s.evidence_path, "export")
os.makedirs(out, exist_ok=True)

cur = reg.current_version()
meta = reg.meta(cur)
manifest = {
    "serving_version": cur,
    "model_path": meta["model_path"],
    "model_sha256": meta["model_sha256"],
    "family": meta["family"],
    "features": meta.get("features"),
    "trained_through": meta["trained_through"],
    "train_start": meta.get("train_start"),
    "n_train": meta.get("n_train"),
    "dataset_canonical_sha256": meta.get("data_sha256"),
    "dvc_md5": meta.get("dvc_md5"),
    "dvc_file": "data/nvda.csv.dvc (git tag data-v2 for md5 42b76342...)",
    "mlflow_run_id": meta.get("mlflow_run_id"),
    "mlflow_experiment": "nvda-direction",
    "validation": {"holdout": meta.get("holdout_metrics"), "baseline_on_same_rows": meta.get("baseline_metrics"),
                   "gate": meta.get("gate")},
    "all_versions": {v: {k: reg.meta(v).get(k) for k in ("model_sha256", "family", "trained_through", "outcome",
                                                         "mlflow_run_id", "dvc_md5")} for v in reg.versions()},
}
json.dump(manifest, open(os.path.join(out, "model_manifest.json"), "w"), indent=2, default=str)
shutil.copy(os.path.join(s.models_path, "history.jsonl"), os.path.join(out, "model_registry_history.jsonl"))

runs = []
if s.mlflow_tracking_uri:
    def post(path, body):
        req = urllib.request.Request(s.mlflow_tracking_uri + path, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req, timeout=10))
    exp = json.load(urllib.request.urlopen(
        s.mlflow_tracking_uri + "/api/2.0/mlflow/experiments/get-by-name?experiment_name=nvda-direction", timeout=10))
    for r in post("/api/2.0/mlflow/runs/search", {"experiment_ids": [exp["experiment"]["experiment_id"]],
                                                   "max_results": 100}).get("runs", []):
        d = r["data"]
        runs.append({"run_id": r["info"]["run_id"], "run_name": r["info"].get("run_name"),
                     "status": r["info"]["status"], "start_time": r["info"]["start_time"],
                     "artifact_uri": r["info"]["artifact_uri"],
                     "params": {p["key"]: p["value"] for p in d.get("params", [])},
                     "metrics": {m["key"]: m["value"] for m in d.get("metrics", [])},
                     "tags": {t["key"]: t["value"] for t in d.get("tags", []) if not t["key"].startswith("mlflow.")}})
json.dump(sorted(runs, key=lambda r: r["start_time"]), open(os.path.join(out, "mlflow_runs.json"), "w"), indent=2)
print(json.dumps({"serving": cur, "runs": len(runs), "out": out}))
