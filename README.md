# nvda-23I-0717: NVDA next-session direction service

A self-operating ML service. After each completed NVDA trading session it estimates
P(next close > today's close), submits the decision to the instructor's central API
during replay, watches its own data and performance for drift, retrains automatically
behind a quality gate, and reports itself through Prometheus, Grafana and Slack.

Roll number `23I-0717`. Plan: [PLAN.md](PLAN.md). Rationale and measured results:
[DECISIONS.md](DECISIONS.md). Exercise: [challenge.md](challenge.md).

> Simulated research service. Not investment advice, no trading, no guarantee of returns.

## Live deployment

**Live service: [http://13.70.25.17:8000](http://13.70.25.17:8000)** (Azure VM, eastasia; offline mode until the replay credentials are set)

**"Get notified" popup (works from anywhere): [http://13.70.25.17:8000/](http://13.70.25.17:8000/)**. Click *Get notified*, enter an `https://` webhook URL, and every new prediction is POSTed to it.

| Endpoint | Live link |
|---|---|
| Home page with **Get notified** popup | **[http://13.70.25.17:8000/](http://13.70.25.17:8000/)** |
| Health | **[http://13.70.25.17:8000/health](http://13.70.25.17:8000/health)** |
| Readiness | **[http://13.70.25.17:8000/ready](http://13.70.25.17:8000/ready)** |
| Latest prediction | **[http://13.70.25.17:8000/prediction/latest](http://13.70.25.17:8000/prediction/latest)** |
| Agent status | **[http://13.70.25.17:8000/agent/status](http://13.70.25.17:8000/agent/status)** |
| Prometheus metrics | **[http://13.70.25.17:8000/metrics](http://13.70.25.17:8000/metrics)** |
| Interactive API docs | **[http://13.70.25.17:8000/docs](http://13.70.25.17:8000/docs)** |

Only port 8000 is public. Grafana, Prometheus, Alertmanager and MLflow on the server are
reachable through an SSH tunnel only. Alertmanager has no login and could be used to
silence alerts, and Grafana uses the admin password, so they are not exposed:
`ssh -L 3001:localhost:3001 -L 9091:localhost:9091 -L 9093:localhost:9093 -L 5001:localhost:5001 azureuser@13.70.25.17`,
then use the local links below. Deployment and verification: [challenge.md](challenge.md).

## Start

Requires Docker with Compose v2, `make`, and the GitHub CLI (`gh`, logged in with read
access to this repo) for the data download.

```bash
git clone https://github.com/komail0/nvda-23I-0717 && cd nvda-23I-0717
cp .env.example .env        # offline by default; set SLACK_WEBHOOK_URL for alert delivery
make data                   # restore data/nvda.csv (DVC snapshot v2) and verify its md5
make up                     # docker compose up --build -d
curl localhost:8000/ready   # 200 once the startup model is trained (~10 s)
```

**Offline mode** (`DATA_MODE=offline`, the default) uses only `data/nvda.csv` and never
contacts the instructor API. At startup the agent trains, gates and serves a model from the
CSV, with no manual step.

**Replay mode** uses the same command and switches by configuration only. Set these in `.env`
and run `docker compose up -d`:

```bash
DATA_MODE=replay
MARKET_API_URL=<instructor base URL, without /v1>
MARKET_API_TOKEN=<private token>
SESSION_ID=<session id>
```

The polling listener starts with the service. If any of these values is missing, the app
exits at startup with an error naming the variable.

**Local replay demo:** `make mock-replay` runs the full agent against a local mock of the
contract (24 events with a malformed bar, a volatility and volume shift, and injected 503s)
as a separate compose project with its own volumes. Follow it with `make mock-status`,
export its evidence with `make mock-export`, and return to the main stack with
`make mock-stop`. Its recorded results are in `evidence/replay_mock/`.

## Test, train, data

| Command | What it does |
|---|---|
| `make test` | `pytest -q` inside the deployment image (100 tests: data quality, leakage, contract, duplicates/idempotency, promotion/rejection/fallback, drift, API, end-to-end replay against the mock) |
| `make train` | `python -m nvda.train` in the running app: trains on the CSV, applies the quality gate, promotes or rejects, logs to MLflow. The API picks up a promoted model on its next request. |
| `make data` | `scripts/fetch_data.sh`: downloads the packaged DVC cache from the private `data-cache` release (unless already present), runs `dvc checkout` or copies by md5, then verifies the md5 |
| `git checkout data-v1 -- data/nvda.csv.dvc && make data` | Restores snapshot v1 (through 2017-02-07). Tag `data-v2` is the full history. |
| `make export-evidence` | Copies the runtime evidence volume to `evidence/runtime/` |

You can also run the tests without Docker: `python -m venv .venv && .venv/bin/pip install -r requirements.txt -e . && .venv/bin/pytest -q`.

## Ports and endpoints

| Service | Link (local run, or through the SSH tunnel) | |
|---|---|---|
| App (FastAPI) | **[http://localhost:8000](http://localhost:8000)** ([API docs](http://localhost:8000/docs)) | `GET /health`, `/ready`, `/prediction/latest`, `/metrics`, `/agent/status` |
| Grafana | **[http://localhost:3001](http://localhost:3001)** | provisioned "NVDA Market Intelligence" dashboard (user `admin`, password from `GRAFANA_ADMIN_PASSWORD`) |
| Prometheus | **[http://localhost:9091](http://localhost:9091)** ([targets](http://localhost:9091/targets), [alerts](http://localhost:9091/alerts)) | scrapes `app:8000/metrics` every 5 s; alert rules in `monitoring/alerts.yml` |
| Alertmanager | **[http://localhost:9093](http://localhost:9093)** | routes every alert to Slack (webhook read from `.env`) |
| MLflow | **[http://localhost:5001](http://localhost:5001)** | experiment `nvda-direction` |
| GitHub Actions | [CI runs](https://github.com/komail0/nvda-23I-0717/actions) | tests, image build, GHCR publish |
| Container image | [ghcr.io/komail0/nvda-23i-0717](https://github.com/komail0/nvda-23I-0717/pkgs/container/nvda-23i-0717) | private, tags `latest`, `main`, `sha-*`, semver |

**Optional "Get notified" (customer webhooks):** open `http://localhost:8000/` and click
*Get notified*, or call the API directly:

```bash
curl -X POST localhost:8000/subscriptions -H 'content-type: application/json' -d '{"url":"https://example.com/hook"}'
curl -X DELETE localhost:8000/subscriptions -H 'content-type: application/json' -d '{"url":"https://example.com/hook"}'
```

Each new prediction envelope (the same JSON as `/prediction/latest`) is POSTed to every
subscribed URL, at most once per event, in the background. Only public `https` URLs are
accepted. Subscriptions are kept in the `nvda_models` volume, never in exported evidence.
Notifications only fire when predictions are made, which happens in replay mode.
Delivery counts are in `nvda_customer_notifications_total`.

Port 8000 is this local service. The instructor API is a separate URL, `MARKET_API_URL`.

## Architecture

```
          instructor API (replay only)                     Slack
            ▲ GET session/events/bars  │ POST predictions,    ▲
            │                          ▼ agent-events         │
 ┌──────────┴───────────── app container ───────────┐   Alertmanager
 │ Agent thread (src/nvda/agent.py)                 │        ▲
 │  poll → FETCH → VALIDATE → DRIFT_CHECK → PREDICT │   Prometheus ◄── /metrics
 │       → SUBMIT (durable payload, retries)        │        ▲
 │  drift → RETRAIN_REQUESTED → TRAIN (background)  │     Grafana
 │       → QUALITY_CHECK → PROMOTE / REJECT         │
 │  evidence outbox thread → POST /v1/agent-events  │
 │ FastAPI (src/nvda/api.py) on :8000               │──► MLflow server (runs, artifacts)
 └──────┬──────────────────────┬────────────────────┘
   /evidence volume       /models volume
   snapshots, receipts,   nvda-vN/model.joblib + meta.json,
   traces, outbox         current.json, history.jsonl
```

| Module | Role |
|---|---|
| `config.py` | Settings from env; **frozen** drift and gate thresholds (`POLICY`); in replay mode env vars cannot override them |
| `data.py` | Bar validation, canonical SHA-256, snapshot authority |
| `features.py` | 13 past-only features and next-close labels |
| `model.py` | Logistic regression (C=0.003), causal baseline, walk-forward evaluation |
| `train.py` | `train_and_gate`: train → quality gate → promote/reject → MLflow |
| `registry.py` | Versioned, sha256-verified model store with promotion history and fallback |
| `drift.py` | KS test, volatility ratio, volume level ratio, matured-performance drift |
| `client.py`, `store.py` | Instructor API client and durable evidence store |
| `agent.py` | The autonomous decision loop |

Kubernetes (bonus): [k8s/README.md](k8s/README.md). One agent pod submits; the API-only
pods (`AGENT_ENABLED=false`) scale with a HorizontalPodAutoscaler.

### Agent states and actions

`GET /agent/status` reports the current `state`, `last_action`, `last_event_id`,
`model_version`, `drift_detected` and `last_receipt_id`.

| State | Meaning |
|---|---|
| `STARTING` | Loading or bootstrapping the model |
| `OFFLINE_READY` | Offline: model ready, no API calls ever made |
| `WAITING` | Replay session not open yet; warm-up history loaded |
| `PROCESSING` | Handling an OPEN event |
| `SUBMITTED` / `SUBMIT_FAILED` | Current event's decision accepted / not accepted |
| `CLOSED` | Event window closed; waiting for the next one |
| `FINISHED` | Replay finished; outstanding evidence still being delivered |
| `ERROR` | Configuration, auth or session problem; keeps polling |
| `API_ONLY` | Kubernetes API replica without an agent |

**Actions** (written to `agent_events.jsonl`; lifecycle actions are also posted centrally):
`FETCH`, `VALIDATE`, `DRIFT_CHECK`, `RETRAIN_REQUESTED`, `TRAIN`, `QUALITY_CHECK`,
`PROMOTE`, `REJECT`, `PREDICT`, `SUBMIT`, `ABSTAIN`, `ERROR`. If the latest bar is invalid,
the agent submits an `INVALID_DATA` abstention. If no model can be loaded, it submits
`MODEL_UNAVAILABLE`. It never abstains just because a prediction is uncertain.

## Evidence

| Path | Contents |
|---|---|
| `evidence/model_manifest.json` | Serving model: path, version, sha256, training cutoff, dataset hash and DVC md5, MLflow run id, holdout and baseline metrics, every version |
| `evidence/mlflow_runs.json`, `evidence/model_registry_history.jsonl` | MLflow runs and the promote/reject record |
| `evidence/data_manifest.json`, `evidence/model_selection_v1.json` | Data snapshot hashes; walk-forward model comparison |
| `evidence/replay_mock/` | Full mock replay: raw snapshots, receipts, predictions, agent traces, outbox |
| `evidence/slack_alert.md`, `.png`, `evidence/grafana_dashboard.png` | Monitoring delivery evidence |
| `evidence/test_report.txt`, `evidence/k8s_scaling.txt` | Test run; Kubernetes scaling demo |
| `evidence/ai_transcript.redacted.jsonl` | Redacted AI conversation that [prompts.jsonl](prompts.jsonl) points to |

During the live replay, the raw snapshots and logs stay on the `nvda_evidence` and
`nvda_models` named volumes.

## Limitations

- **Small edge.** Next-session direction is close to a coin flip. The model's out-of-sample
  Brier score is only slightly better than the 60-label base-rate baseline (0.2444 vs 0.2499
  on the unseen 2017-18 rows). Balanced accuracy is about 0.50: it mostly leans UP in a rising
  market. Treat its probabilities as calibrated but weak, not as confident calls.
- **Data.** It uses only NVDA daily OHLCV: no news, no other tickers, no intraday data. It
  needs 21 valid sessions before it can make features and 300 labeled rows before it can
  retrain. If the latest bar is invalid, it abstains instead of filling in data.
- **Drift.** A 20-session window detects shifts only after roughly 10 shifted sessions (10 in
  the mock replay). The thresholds trade some false alarms for detection (see DECISIONS §6).
  Performance drift waits for at least 20 matured labels. Retraining only adapts once enough
  post-shift labels exist.
- **No guarantee of returns.** This is a simulated research service, not investment advice
  and not an order-execution system.
- **Operations.** It runs on one host. The `nvda_models` and `nvda_evidence` volumes hold the
  state, and deleting them loses it. The data cache needs read access to this private repo.
