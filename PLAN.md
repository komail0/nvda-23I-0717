# PLAN.md: NVDA Market Intelligence (nvda-23I-0717)

Owner: **Komail Raza**, Roll No. **23I-0717**, CS-A, GitHub `komail0`
Source of truth: `../Documentation.md` (Student pack v2.0). Status: **PLANNING, decisions D1–D12 answered (see `../decision.md`, kept outside the repo), waiting for `GO`**. Step-by-step view: `../step1.md` … `../step10.md`; hosting options: `../step11.md`.
Time budget: **150 min after GO** (see `../decision.md` D1). Every requirement below maps to a doc section in brackets.

---

## 0. Facts found on this machine (inputs to the plan)

| Item | Finding | Consequence |
|---|---|---|
| Dataset | `~/mlops-project/all_stocks_5yr.csv`, 505 tickers, columns `date,open,high,low,close,volume,Name` | Extract `Name=="NVDA"`, drop `Name` → `data/nvda.csv` (6 required columns, §4) |
| NVDA rows | 1259 rows, 2013-02-08 → 2018-02-07, sorted, no duplicates, no blanks, 0 OHLC violations, UP fraction 0.541 | Clean training base; replay continues after 2018-02-07 |
| Host ports in use | 9090 Prometheus, 3000 Grafana, 5000 MLflow, 8080 Airflow (host systemd) | Documentation.md fixes only one port: student API on host **8000** (used exactly). Others are free to choose (D10): Prometheus **9091**, Alertmanager **9093**, Grafana **3001**, MLflow **5001** |
| Docker | Docker Desktop 29.7.2, 8 CPU, 11.6 GB, Compose v5.5.1 | Build/run locally; no GPU needed |
| Python | 3.12.3 on host; image `python:3.12-slim` | Same minor version everywhere |
| DVC | `~/dvc-env/bin/dvc` 3.67.1 (host only) | DVC runs on host; container does not need DVC |
| Git identity | `user.name`/`user.email` unset | Set repo-local `komail0` / `152528467+komail0@users.noreply.github.com` (D5). No co-author trailers ever |
| GitHub | `gh` logged in as `komail0`, scopes repo+workflow+write:packages; repo absent | Claude creates **private** repo `komail0/nvda-23I-0717` and invites the 2 instructor emails as collaborators (read access) |
| Minikube | installed, no cluster | Bonus only (D7) |

---

## 1. Requirement checklist (nothing silently dropped)

Each line: requirement → where implemented → commit. `[ ]` = open, ticked during execution.

**Process / Git (§3, §6, rubric 10)**
- [ ] R1 Initial plan committed first: `PLAN.md` (D2: single file, serves as both your plan.md and the required PLAN.md) → C01
- [ ] R2 Meaningful incremental commits, traceable; plan evolution logged in PLAN.md §9 → all commits
- [ ] R3 `DECISIONS.md`: alternatives, risks, debugging, policy rationale (drift + gate thresholds justified) → C16 (seeded C02)
- [ ] R4 `challenge.md`: individualized exercise response + evidence → C17 (needs exercise text, `../mine.md` M4)
- [ ] R5 `prompts.jsonl` (keys: id,timestamp_utc,tool,task,prompt,response,parent_id,decision,verification,evidence_ref) + reflection on what AI got wrong → updated C02…C19
- [ ] R6 `submission.json` with challenge_path, roll_no, repo_url, plan_path, compose_path, test_command, train_command, evidence_path, prompt_log_path, model_manifest_path, ci_workflow_path → C16

**Data / DVC (§3, §4, rubric 10)**
- [ ] R7 Ingest + normalize CSV (6 required columns; tolerate extra cols; lowercase headers; parse ISO date) → `src/nvda/data.py` C04
- [ ] R8 Validation per §4 table: unique+chronological valid dates, finite positive prices, low≤open/close≤high, low≤high, volume nonnegative integer (0 allowed) → C04
- [ ] R9 Snapshot-level rules: duplicate dates, null close, negative volume, invalid OHLC, non-ascending → reject row, never fabricate (§5) → C04
- [ ] R10 DVC: initial snapshot v1 + changed snapshot v2, hashes recorded; only `.dvc` pointer files in Git; DVC remote = local dir outside the repo, mirrored as a packaged cache tarball on a private GitHub Release; `make data` restores it (D9) → C03, C14
- [ ] R11 Canonical data hash exactly `json.dumps(bars, sort_keys=True, separators=(',',':'), ensure_ascii=False, allow_nan=False)`, bars stable-sorted by date → C04

**ML (§4, rubric 15)**
- [ ] R12 Label: UP=1 iff next valid close > current close; ties DOWN; last row unlabeled → `features.py` C05
- [ ] R13 Past-only features; training cutoff (incl. labels) ≤ as_of; leakage tests → C05
- [ ] R14 Model selection by walk-forward (expanding window) out-of-sample eval: LogisticRegression vs HistGradientBoosting vs causal baseline (60-label UP fraction clipped [0.05,0.95]); report accuracy, balanced accuracy, Brier, log loss, coverage → C05
- [ ] R15 probability_up finite in [0,1]; direction UP iff >0.5 → C05/C08
- [ ] R16 Reproducible: fixed seeds, pinned deps, data hash + model sha256 recorded → C05/C06

**Lifecycle / MLflow (§3, rubric 10)**
- [ ] R17 MLflow initial run (v1 data) + subsequent run (v2 data / drift retrain): params, metrics, data version (DVC md5 + data_sha256), artifacts (model file, metrics json) → C06, C14
- [ ] R18 Versioned reloadable model: `models/<version>/model.joblib` + `current.json` pointer + `history.jsonl` → `registry.py` C05/C06
- [ ] R19 Explicit promotion gate + rollback/fallback (incumbent kept; corrupted current → previous) → C06
- [ ] R20 Model manifest: path, version, sha256, trained_through, dataset hash/DVC rev, MLflow run id, validation metrics → `evidence/model_manifest.json` C14

**API (§3, student endpoints)**
- [ ] R21 `GET /health` → 200 `{status:"ok",roll_no}` → C09
- [ ] R22 `GET /ready` → 200/503 `{ready,model_version}` → C09
- [ ] R23 `GET /prediction/latest` → last attempted envelope, 404 before first, no secrets → C09
- [ ] R24 `GET /metrics` with all 6 required metrics, exposed before first event → C09
- [ ] R25 `GET /agent/status` `{roll_no,last_event_id,state,last_action,model_version,drift_detected,last_receipt_id}`; states/actions documented in README → C09

**Agent / replay (§5, contract, rubric 15)**
- [ ] R26 Modes offline|replay via `DATA_MODE`; offline never calls central API; replay rejects missing creds clearly → `config.py` C02
- [ ] R27 Listener auto-starts with the service; GET polling with bearer token; obeys server `poll_seconds`, fallback `POLL_SECONDS` → `agent.py` C08
- [ ] R28 Phases WAITING (warm-up bars, prep model), OPEN (fetch, verify session_id/event_id/as_of match, else discard + re-poll), CLOSED (no new submission), FINISHED (settle labels, flush, stop prediction polling, keep evidence delivery to cutoff) → C08
- [ ] R29 Exactly one decision per event; repeated poll ≠ new day; durable pending/receipt store survives restart; identical retry only → `store.py` C08
- [ ] R30 Submission error handling: 201/200 accept; 401/403 config error; 422 contract error; 409 closed/conflict → log, no blind retry; 429/503/network → retry same payload within deadline honoring Retry-After → `client.py` C08
- [ ] R31 Abstentions with reason codes INVALID_DATA, INSUFFICIENT_DATA, MODEL_UNAVAILABLE, DRIFT_UNSAFE; data_sha256 null only for INVALID_DATA serialization failure; no abstention for mere uncertainty → C08
- [ ] R32 Raw snapshot archived per event (original kept even if later repaired); snapshot authoritative for covered dates; separate valid-history store → C08
- [ ] R33 Delayed-label settlement: performance stats only when labels mature → C08
- [ ] R34 Evidence JSONL: `predictions.jsonl` (per attempt), `agent_events.jsonl`, `agent_receipts.jsonl`; no tokens → C08
- [ ] R35 `POST /v1/agent-events`: DRIFT_CHECK every processed event + validation failures, alerts, retrain requests/results, quality checks, promote/reject; unique evidence_id ≤128 chars; ≤64 KiB; durable outbox retried until `evidence_deadline_utc`; never delays a prediction → C08
- [ ] R36 Agent tool choice: FETCH/VALIDATE/DRIFT_CHECK/RETRAIN_REQUESTED/TRAIN/QUALITY_CHECK/PROMOTE/REJECT/PREDICT/SUBMIT/ABSTAIN/ERROR, traced → C08
- [ ] R37 Retraining runs in background; polling and predictions continue during training → C08

**Drift / adaptation (§5, rubric 15)**
- [ ] R38 Data drift + performance (bias) drift, thresholds and sample minimums fixed in code (`config.POLICY`), justified in DECISIONS.md; malformed data ≠ drift → `drift.py` C07
- [ ] R39 Every new actionable alert auto-triggers retrain; insufficient data → BLOCKED recorded, auto-resume later → C08
- [ ] R40 Gate: pass → auto-promote and actually serve (reload); fail → reject, incumbent stays; trigger/outcome/decision/deployment recorded → C06/C08
- [ ] R41 Dev tests demonstrate both promotion and rejection → C06

**DevOps (§3, deployment, rubric 15)**
- [ ] R42 `docker compose up --build -d` from repo root boots app + MLflow + Prometheus + Alertmanager + Grafana; named volumes persist; `down` keeps volumes → C11/C12
- [ ] R43 `.env.example` with ROLL_NO, DATA_MODE, DATASET_PATH, MARKET_API_URL, MARKET_API_TOKEN, SESSION_ID, POLL_SECONDS, BARS_LIMIT, EVIDENCE_PATH, SLACK_WEBHOOK_URL (+ documented optional keys); `.env` git-ignored → C02
- [ ] R44 `make test` and `make train` work inside the deployment → C11
- [ ] R45 GitHub Actions: tests + image build on every push; publish versioned image to GHCR on main/tag; only `GITHUB_TOKEN` → C13
- [ ] R46 No secrets in Git, logs, traces, dashboards → all; checked C19

**Monitoring (§3, rubric 15)**
- [ ] R47 Prometheus scrapes app `/metrics` → C12
- [ ] R48 Grafana dashboard (provisioned): data quality, drift, submissions, latency, model lifecycle → C12
- [ ] R49 Alert rules on data-quality and drift; Alertmanager → Slack real delivery; redacted delivery evidence kept → C12, C15

**Testing (rubric 5)**
- [ ] R50 pytest: data quality, date/label leakage, prediction contract, duplicates, promotion/fallback (+ drift, idempotency, restart, API) → C04…C10; green on fresh build in CI → C13

**Docs / limits (§checklist)**
- [ ] R51 README: start, test, train, architecture, limitations (uncertainty, data availability, drift, no guarantee of returns, not investment advice) → C16

**Bonus**
- [ ] R52 Minikube deployment with probes + demonstrated scaling → C18 (only if ahead of schedule, D7)

---

## 2. Architecture (fixed before GO so agents do not collide)

```
nvda-23I-0717/                 (repo root = planning root = compose root, D3)
├─ PLAN.md  README.md  DECISIONS.md  challenge.md
├─ submission.json  prompts.jsonl  compose.yaml  Dockerfile  .dockerignore  Makefile
├─ .env.example  .gitignore  requirements.txt  pyproject.toml
├─ .dvc/  data/nvda.csv.dvc  data/.gitignore   (data itself NOT in Git, D9)
├─ scripts/extract_nvda.py  scripts/fetch_data.sh  scripts/export_evidence.sh
├─ src/nvda/
│   config.py    env settings + frozen POLICY constants (drift/gate thresholds)
│   data.py      load/normalize CSV, validate_bars(), canonical_sha256(), ValidHistory
│   features.py  make_features(df) past-only, make_labels(df)
│   model.py     walk-forward eval, fit_candidate(), predict_proba_up(), baseline
│   registry.py  save/load artifacts, sha256, current pointer, history, fallback
│   tracking.py  MLflow logging (failure-tolerant)
│   train.py     CLI `python -m nvda.train` (make train): train → gate → promote/reject
│   drift.py     data drift (KS + volatility ratio) + performance drift (Brier vs baseline)
│   client.py    MarketClient: session/bars/predictions/agent-events, retries, deadlines
│   store.py     JSONL writers, atomic JSON, pending/receipt store, outbox, snapshot archive
│   agent.py     Agent loop: phase machine + tool policy + background retrain thread
│   metrics.py   prometheus_client metrics (6 required + extras)
│   api.py       FastAPI app; starts Agent thread on startup
├─ mock/mock_server.py         contract mock (sessions/bars/predictions/agent-events, scripted scenarios)
├─ tests/ conftest.py fixtures/ test_data_quality.py test_leakage.py test_model.py
│        test_promotion.py test_drift.py test_contract.py test_agent.py test_api.py test_replay_e2e.py
├─ monitoring/ prometheus.yml alerts.yml alertmanager.yml alertmanager-entrypoint.sh
│        grafana/provisioning/{datasources,dashboards}/*.yml grafana/dashboards/nvda.json
├─ .github/workflows/ci.yml
├─ evidence/   exported manifests, MLflow export, sample traces/receipts, Slack evidence
└─ k8s/        (bonus) deployment.yaml service.yaml hpa.yaml
```

**Compose services:** `app` (8000; volumes `evidence:/evidence`, `models:/models`, `mlruns:/mlruns`; `./data:/data:ro`), `mlflow` (5001→5000, serves `mlruns` volume sqlite backend + artifacts), `prometheus` (9091→9090), `alertmanager` (9093; entrypoint writes `SLACK_WEBHOOK_URL` to a tmpfs file used by `api_url_file`), `grafana` (3001→3000, provisioned), `mock` (profile `mock` only, internal 9000). One network `nvda`.

**Startup:** app loads `current.json`; if no model → trains from `DATASET_PATH` (offline) or from warm-up bars (replay) → gate (vs baseline) → promote. `/ready` 503 until model loaded.

**Key policy defaults (final values + justification go into DECISIONS.md; frozen in `config.POLICY`, not env-overridable):**
- Features (all at t, past-only): log returns 1/2/5/10/20d, 5d & 20d realized vol, vol ratio 5/20, (close−MA20)/MA20, high-low range/close, close location in range, log-volume z-score 20d, volume change 1d. Min history 21 valid contiguous bars.
- Models compared: LogisticRegression(C=0.1, L2, StandardScaler) vs HistGradientBoostingClassifier(shallow) vs baseline; select by walk-forward mean Brier (5 expanding folds, last 20% holdout). Expected winner: regularized logistic (calibrated, stable on ~1k rows).
- Quality gate (candidate must pass ALL): ≥300 labeled training rows; all holdout probs finite in [0,1]; holdout Brier ≤ baseline Brier + 0.005; holdout Brier ≤ incumbent Brier + 0.005 (on the same holdout); training cutoff ≤ as_of; artifact reload round-trip gives identical probs. Fail → REJECT, incumbent serves. If no ML model has ever passed (e.g. a first model can't beat the baseline), serve the causal baseline model (60-label UP fraction) as a versioned artifact, so events are always PREDICTED rather than abstained (abstained = Brier 1 in grading).
- Data drift: KS two-sample on 1d log returns and on log volume, reference = last 250 training rows, current = last 20 valid bars; drift if p < 0.01 on either OR 20d/250d vol ratio > 2.0 or < 0.5. Performance drift: ≥20 matured predictions, rolling Brier(20) > baseline Brier + 0.05. Actionable = newly detected (rising edge) or still detected after 10-event cooldown. Malformed rows excluded before drift stats.
- Retrain on actionable alert using all valid labeled visible history; blocked if <300 labeled rows → record BLOCKED, retry on each later event.
- DRIFT_UNSAFE abstention only if drift detected AND no model passed the gate AND incumbent unavailable (otherwise predict with incumbent; ordinary uncertainty never abstains).

---

## 3. Phases, tasks, dependencies

| ID | Task | Owner | Depends on | Parallel with | Slot (min after GO) |
|---|---|---|---|---|---|
| T1 | git init, repo-local identity, **private** GitHub repo, invite 2 instructor collaborators, C01 push | Lead (me) | GO | none | 0–5 |
| T2 | Skeleton: requirements, pyproject, config.py (env + POLICY), .env.example, .gitignore, Makefile stub, conftest → C02 | Lead | T1 | none | 5–12 |
| T3 | Extract NVDA, DVC init, packaged remote, snapshot v1 → C03 | Lead | T2 | T4,T6,T8 | 12–20 |
| T4 | data.py + features.py + model.py + registry.py + tests → C04, C05 | Agent **ML** | T2 | T6,T8 | 12–50 |
| T5 | drift.py + test_drift → C07 | Agent **ML** | T4 (data.py) | T6,T8 | 50–62 |
| T6 | client.py + store.py + agent.py + mock_server.py + tests (contract, agent, e2e) → C08, C10 | Agent **Runtime** | T2 (interfaces in plan §2) | T4,T8 | 12–75 |
| T7 | tracking.py + train.py + test_promotion → C06 | Lead | T4 | T5,T6,T8 | 50–65 |
| T8 | Dockerfile, compose.yaml, .dockerignore, Makefile, monitoring/*, ci.yml → C11, C12, C13 | Agent **Infra** | T2 | T4,T6 | 12–55 |
| T9 | metrics.py + api.py + test_api → C09 | Lead | T6 (agent status API), T7 | T5 | 65–80 |
| T10 | Integration: `docker compose up --build -d`, fix, `make test`, `make train`, CI green, GHCR image | Lead + Infra | T5–T9 | none | 80–95 |
| T11 | Snapshot v2 + retrain run + manifests + MLflow export → C14 | Lead | T10 | T12 | 95–102 |
| T12 | Mock replay demo: WAITING→OPEN×N (incl. malformed + shift)→FINISHED; drift→retrain promote & reject; Slack alert fired → C15 | Lead | T10, `../mine.md` M2 (webhook) | T11 | 95–110 |
| T13 | README, DECISIONS.md, submission.json, prompts.jsonl, reflection → C16 | Agent **Docs** (draft) + Lead (verify) | T10 | T11,T12 | 95–120 |
| T14 | challenge.md → C17 | Lead | `../mine.md` M4 (exercise text) | anytime after issued | when issued (≤20 min) |
| T15 | Bonus k8s on Minikube (probes + HPA scaling demo) → C18, **committed scope (D7)** | Agent **Infra** | T10 | T11,T12,T13 | 95–125 |
| T16 | Final: secret scan, fresh-clone `dvc pull` + build + test, tag `v1.0.0`, plan evolution, SHA to user → C19 | Lead | all | none | 135–150 |

**Critical path:** T1 → T2 → T4 → T7 → T9 → T10 → T12 → T16 (~ 120 min). Slack webhook (M2) is the only external dependency on it; ask at GO.

---

## 4. Dynamic agent strategy

- **Wave 0 (0–12):** Lead only (T1, T2). Interfaces are frozen in §2 + `config.py` so agents can start blind of each other.
- **Wave 1 (12–75):** spawn 3 background agents at once: **ML** (T4→T5), **Runtime** (T6), **Infra** (T8). Lead does T3, then T7, then T9. Each agent owns a disjoint file set (below) and must not edit others' files; cross-file needs are messaged to Lead.
- **Wave 2 (75–120):** Infra agent continues (fix CI / k8s if ahead); spawn **Docs** agent for T13 drafts once code is stable. ML/Runtime agents finish; if a bug lands in their files, re-message the same agent (SendMessage) instead of spawning a new one.
- **Progress:** subagents only report when they finish, so tasks are sized ≤ 25 min and each must end with: files changed, `pytest` output, open problems. Lead tracks status in §8 table below.
- **Stuck rule:** if an agent fails the same test twice with the same approach, it must try the alternative listed in its brief or stop and report; Lead decides. Lead never runs the same task in parallel with an agent.
- **Single git writer:** only Lead runs `git add/commit/push`, so commit order matches §5 and authorship stays `komail0`.

| Agent | Files it owns |
|---|---|
| ML | src/nvda/{data,features,model,registry,drift}.py, tests/{test_data_quality,test_leakage,test_model,test_drift}.py, tests/fixtures/* |
| Runtime | src/nvda/{client,store,agent}.py, mock/mock_server.py, tests/{test_contract,test_agent,test_replay_e2e}.py |
| Infra | Dockerfile, .dockerignore, compose.yaml, Makefile, monitoring/**, .github/workflows/ci.yml, k8s/** |
| Docs | README.md, DECISIONS.md, submission.json (Lead verifies every claim against running system) |
| Lead | everything else: config.py, tracking.py, train.py, metrics.py, api.py, test_promotion.py, test_api.py, conftest.py, DVC, evidence/, prompts.jsonl, PLAN.md (+ `../mine.md`, `../decision.md` outside the repo) |

---

## 5. Commit plan (all authored `komail0 <152528467+komail0@users.noreply.github.com>`, no co-author lines)

Each commit is pushed immediately after creation (CI runs from C13 on).

**C01 `docs: initial project plan`** (T1, min 0–5)
- Create: `PLAN.md`, `.gitignore` (`.env`, `__pycache__/`, `.venv/`, `/data/nvda.csv`, `.playwright-mcp/`, `mlruns/`, `*.joblib` outside evidence)
- State: private repo exists on GitHub with the plan as first commit (rubric "initial plan in Git history"); collaborator invites sent to both instructor emails.

**C02 `chore: project skeleton, configuration and test harness`** (T2, 5–12)
- Create: `requirements.txt` (pinned: fastapi, uvicorn, pandas, numpy, scikit-learn, joblib, scipy, mlflow-skinny, prometheus-client, httpx, pytest), `pyproject.toml` (package `nvda`, src layout, pytest config), `src/nvda/__init__.py`, `src/nvda/config.py` (Settings from env; offline needs no creds; replay raises clear error if MARKET_API_URL/TOKEN/SESSION_ID/ROLL_NO missing; `POLICY` frozen dataclass), `.env.example` (all 10 doc keys + optional `MLFLOW_TRACKING_URI`, `MODELS_PATH`, `GRAFANA_ADMIN_PASSWORD`, `AGENT_ENABLED` (default true; k8s API replicas set false)), `tests/conftest.py`, `tests/test_config.py`, `DECISIONS.md` (skeleton headings), `prompts.jsonl` (P001…)
- State: `pytest` runs (config tests pass); no app yet.

**C03 `data: extract NVDA snapshot v1 and version it with DVC`** (T3, 12–20)
- Create: `scripts/extract_nvda.py` (filter `Name==NVDA`, drop `Name`, optional `--until`), `.dvc/config` (default remote `local` → `/home/komail/mlops-project/dvc-remote`, outside the repo), `.dvc/.gitignore`, `.dvcignore`, `data/nvda.csv.dvc`, `data/.gitignore`, `scripts/fetch_data.sh` (`gh release download data-cache` → untar into the remote → `dvc pull`), `evidence/data_manifest.json` (v1: rows, first/last date, DVC md5, canonical sha256)
- Outside Git: `dvc push`, then `tar` the remote → upload as asset `dvc-cache.tar.gz` on private Release `data-cache` (`gh release create/upload --clobber`)
- v1 = NVDA rows through **2017-02-07** (~1007 rows). Git tag `data-v1`.
- State: on a fresh clone, `make data` restores `data/nvda.csv` (v1) with matching md5; no CSV bytes in Git history.

**C04 `feat(data): ingestion, validation and canonical snapshot hash`** (T4a, ML agent)
- Create: `src/nvda/data.py` (`load_csv`, `normalize`, `validate_bars(list[dict]) -> ValidationReport{valid_df, failures[{date,rule,value}]}`, `canonical_sha256(bars)`, `ValidHistory.merge(snapshot)` authoritative-for-covered-dates), `tests/test_data_quality.py` (each §4 rule, null close, duplicate date, negative/fractional volume, invalid OHLC, non-chronological, NaN serialization → hash None), `tests/fixtures/bars_clean.json`, `tests/fixtures/bars_malformed.json`
- State: validation + hashing done and tested.

**C05 `feat(ml): past-only features, labels, walk-forward model selection, artifact registry`** (T4b, ML agent)
- Create: `src/nvda/features.py`, `src/nvda/model.py` (walk-forward eval, baseline per instructor rule, `fit_candidate`, metrics: accuracy, balanced_accuracy, brier, log_loss, coverage), `src/nvda/registry.py` (save to `/models/<version>/model.joblib`+`meta.json`, sha256 of file, `current.json`, `history.jsonl`, `load_current()` with fallback to previous on hash mismatch/corruption), `tests/test_leakage.py` (perturbing rows after t never changes features at t; last row unlabeled; training cutoff ≤ as_of; walk-forward folds strictly chronological), `tests/test_model.py` (probs finite in [0,1], direction rule incl. 0.5 → DOWN, determinism with seed)
- State: a model can be trained, evaluated chronologically and saved/reloaded.

**C06 `feat(lifecycle): MLflow tracking, train CLI, promotion gate and fallback`** (T7, Lead)
- Create: `src/nvda/tracking.py`, `src/nvda/train.py` (`python -m nvda.train [--data PATH] [--trigger manual|startup|drift] [--as-of DATE]` → train → gate → promote/reject, logs MLflow run with params, metrics, `data_sha256`, `dvc_md5`, `trained_through`, artifact files; returns decision dict), `tests/test_promotion.py` (good candidate promoted and served; bad candidate (label-shuffled / degraded) rejected and incumbent kept; corrupted current falls back; insufficient rows → BLOCKED)
- Modify: `src/nvda/config.py` (gate constants if refined)
- State: `python -m nvda.train` works locally; promotion/rejection demonstrated by tests.

**C07 `feat(drift): data and performance drift detection`** (T5, ML agent)
- Create: `src/nvda/drift.py` (`check_drift(history, reference, matured) -> DriftResult{detected, actionable, statistics, thresholds, window, n}`), `tests/test_drift.py` (stable data → no drift; volatility ×3 / volume shift → detected; malformed rows excluded; performance drift needs ≥20 matured; cooldown/rising-edge logic)
- State: drift statistics computable per event.

**C08 `feat(agent): market client, durable evidence store and autonomous agent`** (T6, Runtime agent)
- Create: `src/nvda/client.py`, `src/nvda/store.py`, `src/nvda/agent.py`, `tests/test_contract.py` (envelope keys/types exact; PREDICTED vs ABSTAINED shape; hashes lowercase 64-hex; roll_no string with leading zeros; agent-event ≤64 KiB, evidence_id ≤128), `tests/test_agent.py` (repeated poll same event → one decision; restart with pending payload → identical resend, same receipt; 409/422/401 no blind retry; 503/429 retried with Retry-After within deadline; event mismatch → discard + re-poll; CLOSED → no submit; FINISHED → settle + stop; invalid latest bar → ABSTAIN INVALID_DATA; drift → retrain thread while polling continues; tokens never in logs)
- State: agent processes events against stubbed client in tests.

**C09 `feat(api): student REST endpoints and Prometheus metrics`** (T9, Lead)
- Create: `src/nvda/metrics.py` (required 6 + `nvda_model_info{version,sha}` gauge, `nvda_last_event_timestamp`, `nvda_rolling_brier`, `nvda_drift_statistic{feature}`, `nvda_evidence_delivery_failures_total`, `nvda_ready`), `src/nvda/api.py`, `tests/test_api.py` (all 5 endpoints, 404 before first prediction, /ready 503 without model, metrics present before first event)
- State: `uvicorn nvda.api:app` serves all endpoints; agent thread starts on startup.

**C10 `test: contract mock server and end-to-end replay test`** (T6b, Runtime agent)
- Create: `mock/mock_server.py` (FastAPI implementing §contract: WAITING→OPEN→CLOSED→…→FINISHED, deadline, 201/200/409/422/429/503 behaviors, scenario flags: malformed bar, repaired bar, volatility shift, transient 503), `tests/test_replay_e2e.py` (agent ↔ mock in-process: every event gets exactly one accepted record, abstains on malformed, drift → retrain recorded, receipts persisted)
- State: full replay is reproducible locally without the instructor API.

**C11 `build: Dockerfile, Compose stack and make targets`** (T8a, Infra agent)
- Create: `Dockerfile` (python:3.12-slim, non-root uid 1000, pip install, `CMD uvicorn nvda.api:app --host 0.0.0.0 --port 8000`, HEALTHCHECK /health), `.dockerignore`, `compose.yaml` (app, mlflow, mock[profile mock]; named volumes evidence/models/mlruns; env_file `.env`), `Makefile` (`test` = `docker compose run --rm app pytest -q`, `train` = `docker compose exec app python -m nvda.train`, `up`, `down`, `logs`, `mock-replay`, `export-evidence`)
- State: `docker compose up --build -d` boots app+MLflow; `make test`/`make train` work.

**C12 `ops: Prometheus, Alertmanager to Slack, Grafana dashboard`** (T8b, Infra agent)
- Create: `monitoring/prometheus.yml` (scrape app:8000 every 5s, rule_files, alertmanager target), `monitoring/alerts.yml` (`NvdaDataValidationFailures` increase>0 over 5m; `NvdaDriftDetected` ==1 for 0m; `NvdaSubmissionFailures` increase>0; `NvdaNotReady`), `monitoring/alertmanager.yml` (route → slack receiver, `api_url_file: /run/secrets-tmp/slack_url`, channel default, send_resolved), `monitoring/alertmanager-entrypoint.sh`, `monitoring/grafana/provisioning/datasources/prometheus.yml`, `monitoring/grafana/provisioning/dashboards/dashboards.yml`, `monitoring/grafana/dashboards/nvda.json` (panels: validation failures, drift gauge + statistics, predictions by status, submission failures, latency p50/p95, retrains by outcome, model version/info, ready)
- Modify: `compose.yaml` (prometheus, alertmanager, grafana services + volumes)
- State: dashboards load at :3001 with live data; alerts visible at :9091/:9093.

**C13 `ci: test, build and publish image to GHCR`** (T8c, Infra agent)
- Create: `.github/workflows/ci.yml` (on push/PR: setup-python 3.12, pip install, pytest; docker build; on `main` push and `v*` tags: login ghcr with `GITHUB_TOKEN`, push `ghcr.io/komail0/nvda-23i-0717:{sha-short, latest, tag}` via docker/metadata-action; `permissions: packages: write`)
- State: CI green; image published. Then verify: `gh api /user/packages/container/nvda-23i-0717 --jq .visibility` and that the package is linked to the repo (OCI label `org.opencontainers.image.source`), so collaborators inherit pull access (D12).

**C14 `data: snapshot v2 (full history), retrain and promote nvda-v2`** (T11, Lead)
- Modify: `data/nvda.csv.dvc` (v2 = full 1259 rows), `evidence/data_manifest.json` (v1+v2 hashes); re-upload `dvc-cache.tar.gz` (v1+v2 objects) to Release `data-cache`; create `evidence/model_manifest.json`, `evidence/mlflow_runs.json` (export of both runs: run ids, params, metrics, data version, artifact URIs), `evidence/model_registry_history.jsonl`. Git tag `data-v2`.
- State: two genuine MLflow runs (v1 initial, v2 subsequent) with lineage; deployed model identified.

**C15 `evidence: mock replay, drift-triggered retrain (promote and reject), Slack alert delivery`** (T12, Lead)
- Create: `evidence/replay_mock/{predictions.jsonl,agent_events.jsonl,agent_receipts.jsonl,snapshots/…}` (exported from volume), `evidence/slack_alert.md` (Alertmanager API/log lines showing Slack notify success, webhook redacted; screenshot from M2), `evidence/grafana_dashboard.png`, `evidence/test_report.txt`
- Modify: `PLAN.md` §8/§9 progress
- State: all operational behaviors have stored evidence.

**C16 `docs: README, DECISIONS, submission manifest, prompt log`** (T13)
- Create/modify: `README.md` (start offline/replay, test, train, architecture diagram, ports, states/actions, limitations), `DECISIONS.md` (alternatives, model/feature choice with walk-forward numbers, drift + gate thresholds rationale, risks, debugging log), `submission.json`, `prompts.jsonl` (+ reflection entry)
- State: repo self-explains; submission manifest complete.

**C17 `docs: individualized engineering exercise`** (T14) Create `challenge.md` (+ any evidence files it references).

**C18 `k8s: minikube deployment with probes and HPA (bonus)`** (T15, committed scope) Create `k8s/deployment.yaml` (liveness /health, readiness /ready; API replicas run with `AGENT_ENABLED=false`, single agent pod, so no event is ever submitted twice), `k8s/service.yaml`, `k8s/hpa.yaml`, `evidence/k8s_scaling.txt`.

**C19 `chore: final verification and freeze`** (T16) Modify `PLAN.md` (§9 evolution), `prompts.jsonl`. Tag `v1.0.0` (publishes release image). Report final SHA.

---

## 6. Milestones

| M | By min | Done when |
|---|---|---|
| M1 | 12 | C01–C02 pushed, agents launched |
| M2 | 55 | C03, C04, C05, C11, C12 committed |
| M3 | 80 | C06–C10, C13 committed; CI green |
| M4 | 95 | Stack boots via compose; make test/train pass in container; GHCR image exists |
| M5 | 125 | C14–C16, C18 committed; Slack delivery proven; k8s scaling shown |
| M6 | 150 | C17 and C19; final SHA handed over |

**Cut order if late (lowest marks lost first):** Grafana extra panels → HistGradientBoosting comparison (keep logistic vs baseline) → extra metrics. Never cut: submission idempotency, validation, gate/fallback, Slack delivery, CI, DVC, MLflow, required endpoints/metrics.

## 7. Verification per milestone (short, no repeated double-checks)
- After each agent returns: run its tests once; commit.
- M4: `docker compose up --build -d && curl :8000/health /ready /metrics && make test && make train`.
- M5: `make mock-replay` produces one ACCEPTED receipt per event; Prometheus alert firing → Alertmanager notify log success; Slack message seen (M2).
- C19: `gitleaks`-style grep for tokens/webhooks; fresh clone → `make data` → `docker compose up --build -d` → `/ready` 200.

## 8. Progress tracker (updated during execution)

| Task | Status | Agent | Note |
|---|---|---|---|
| T1 | done | Lead | private repo + first commit 0d4cd7e; instructor `abdullahbinzahid-cloud` invited (personal repos only allow write-level collaborators); 2nd instructor email has no public GitHub match → user invites via web |
| T2 | done | Lead | C02 defe7c5, 13 config tests pass |
| T3 | done | Lead | C03: v1 = 1007 rows 2013-02-08..2017-02-07, DVC md5 41d3fbba…; cache on private Release `data-cache`; tag `data-v1`; added `scripts/data_manifest.py` (manifest generator, not in original file list) |
| T4 | done | Lead (no agent: user approves one step at a time, so no parallel work existed) | C04+C05: 42 tests pass; walk-forward on v1 selects logistic C=0.003, Brier 0.2489 vs baseline 0.2508 (all 5 folds better) |
| T6 | done | Agent Runtime | C08 (client/store/agent + mock, since the agent tests use the mock) + C10 (e2e replay); 78 tests pass (verified by lead); agent smoke-tested over real HTTP against the mock: FINISHED, 4 accepted, malformed → INVALID_DATA. `metrics.py` written early by lead (shared by both agents). Agent added late-start bootstrap (train synchronously if OPEN arrives with no model) |
| T8 | done | Agent Infra + Lead | C11–C13. Agent verified configs (promtool/amtool SUCCESS, 6 rules), 4 support services healthy, volumes survive `down`. Lead verified app image (820 MB, uid 1000) runs the suite: 92 passed, 1 skipped. Lead fixes: mock crashed on empty env values from compose (`int("")`); removed hardcoded ROLL_NO default from compose. Agent overran its budget waiting on a ~1 GB Grafana pull |
| T7 | done | Lead | C06: tracking.py (MLflow, fail-fast, file-store opt-in when no server), train.py (gate + baseline fallback + CLI), test_promotion (7). Real v1 run: promoted nvda-v1, holdout Brier 0.2470 vs baseline 0.2458 (passes within margin), 8.5 s. Agent tweak: reload after a rejected first candidate (baseline fallback) |
| T5 | done | Lead (agent not needed) | C07: drift.py + test_drift (8). Thresholds measured on full NVDA history; volume-change KS replaced by volume-level ratio (0.4–2.5) |
| T9 | done | Lead | C09 api.py + test_api (6); lifespan starts the agent; models promoted outside the agent (`make train`) are reloaded on the next request |
| T10 | done | Lead | `docker compose up --build -d`: 5 services up, app healthy; offline agent bootstraps nvda-v1 and logs the MLflow run (DVC md5 as data version); Prometheus target up; Grafana proxies queries; Alertmanager config hides the webhook; `make test` in image 98 passed/1 skipped; `make train` → nvda-v2 promoted and served without restart; down/up keeps all volumes and the model. Two bugs found and fixed (gate in-sample incumbent; MLflow startup race), then step-7 volumes reset for clean lineage |
| T11 | done | Lead | C14: snapshot v2 (1259 rows, md5 42b76342), tag data-v2, release cache v1+v2; `make train` → nvda-v3 promoted; fresh OOS check: old model 0.2444 vs baseline 0.2499 on unseen 2017-18 rows; manifests + MLflow export (3 runs) |
| T12 | done | Lead | C15: mock replay (isolated compose project) 24/24 accepted, 1 INVALID_DATA abstention, drift at evt-0023 → background retrain → promoted, 33/33 evidence accepted; Slack: 3 alerts delivered + user screenshot; Grafana screenshot via Playwright; fix: nvda_baseline_brier was never set |
| T13 | done | Lead (no Docs agent: drafting alone was faster than briefing one) | C16: README, DECISIONS §1/§8/§10, submission.json (11 keys), prompts P014 + reflection, redacted transcript; 3 README claims corrected against the code before commit |
| T15 | done | Agent Infra | C18: Minikube v1.39 / k8s v1.37; HPA 1→4→1 under load, deleted pod replaced and Ready in 16 s; ~25 min lost to the first kicbase image download |
| T16 | done | Lead | C19: fresh clone of 0019b05 → `make data` (md5 OK) → image build → pytest 99 passed/1 skipped (real-CSV test, data excluded from image); main stack rebuilt, `/ready` 200 nvda-v3, `make test` 100 passed after making the real-data test read DATASET_PATH; tag v1.0.0 |
| T14 | done | Lead | exercise = the deployment itself: Azure VM 13.70.25.17 (eastasia, B2ls_v2), verified from outside; 3 deployment problems diagnosed and fixed (challenge.md §3); tag v1.1.0 |

## 9. Plan evolution log
- 2026-12-05: initial plan written from Documentation.md v2.0 before implementation.
- 2026-12-05: `mine.md`/`decision.md` moved outside the repo (user request); plan split into `../step1.md`…`../step10.md`, hosting options in `../step11.md`.
- 2026-12-05: decisions D1–D12 answered: 150 min; single `PLAN.md`; repo **private** + instructor collaborators; data out of Git (Release-hosted DVC cache); K8s bonus in scope; GHCR visibility verified via API after first publish.
- 2026-12-05: Step 9 (k8s) delegated to the Infra agent in parallel with Step 8; first `minikube start` needed ~25 min (kicbase + k8s images), so Step 10 docs started before Step 9 finished.
- 2026-12-05: freeze `v1.0.0` tagged before `challenge.md`: the exercise had not been issued. The challenge is added after the tag; the final SHA handed in is the commit that contains it.
- 2026-12-05: hosting decided outside the repo (`../step11.md` §6): Azure for Students VM running the `v1.0.0` code; no repo changes needed.
- 2026-12-05: after v1.0.0, at the user's request: optional "Get notified" customer webhooks (DECISIONS §12); README live and service links.
- 2026-12-05: exercise issued as "the deployment itself"; Step 11 (Azure) became challenge.md. MLflow `--workers=1` came out of the deployment's diagnosis. Final tag `v1.1.0`.

