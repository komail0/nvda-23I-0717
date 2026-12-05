# DECISIONS.md

Alternatives considered, risks, debugging notes and the rationale for every frozen
policy value in `src/nvda/config.py` (`POLICY`). Filled in as each part is built.

## 1. Scope and architecture
- **One container, two threads, one process:** the FastAPI app starts the agent thread in its lifespan, so `docker compose up` alone starts the listener (no cron, no Airflow: the documentation makes orchestration our choice, and a single loop with tool calls is easier to make idempotent than a scheduler plus workers). A background thread runs retraining so polling and deadlines are never blocked; another delivers central evidence from a durable outbox.
- **Rule-based agent, no LLM:** the documentation accepts "a decision-making policy with actual tool calls". Every decision (validate, abstain, drift, retrain, promote) must be reproducible and auditable; an LLM would add non-determinism, a paid key and latency without improving any of them.
- **State on named volumes:** `/models` (versioned artifacts, `current.json`, `history.jsonl`) and `/evidence` (raw snapshots, receipts, traces, outbox). Restarting the container resumes from them; nothing lives only in memory.
- **One model family in production:** logistic regression chosen by walk-forward (§4); the causal baseline is the safety fallback (§5). *Rejected:* an ensemble or tree model; it lost out-of-sample and would make the gate noisier.
## 2. Data: ingestion, validation, versioning
- **Source:** the instructor file `all_stocks_5yr.csv` holds 505 tickers + `Name`. `scripts/extract_nvda.py` keeps NVDA rows verbatim (no rounding, no second split adjustment): 1259 rows, 2013-02-08..2018-02-07, 0 duplicates, 0 OHLC violations.
- **Validation (`data.validate_bars`)**, per bar: all 6 fields present; ISO `YYYY-MM-DD` date; prices numeric (not bool/string), finite, > 0; `low <= min(open,close)`, `max(open,close) <= high`, `low <= high`; volume numeric, >= 0, integral (0 allowed). Per snapshot: **every copy of a duplicated date is rejected** (we can't tell which one is right, and picking one would be fabrication); out-of-order rows are reported, then sorted (reordering invents nothing).
- **Snapshot authority (`ValidHistory`):** the newest API snapshot wins for every date it covers. A repaired bar replaces the old one; a bar that becomes invalid is *removed*, not kept from an earlier snapshot. Raw snapshots are archived separately (agent, Step 4).
- **Canonical hash:** exactly the contract's reference `json.dumps(sorted_by_date, sort_keys=True, separators=(',',':'), ensure_ascii=False, allow_nan=False)`; NaN → `None` (allowed only for INVALID_DATA abstentions).
- **DVC:** only `data/nvda.csv.dvc` is in Git. Remote = `../dvc-remote` (outside the repo), mirrored as `dvc-cache.tar.gz` on the private Release `data-cache`; `scripts/fetch_data.sh` restores it with or without DVC and verifies the md5. *Alternative rejected:* committing the cache into Git (data in history, the user's objection); Google Drive remote (OAuth setup cost in WSL).
- **Snapshots:** v1 = rows through 2017-02-07 (1007 rows, md5 `41d3fbba…`), v2 = all 1259 rows (Step 8).
## 3. Features, labels and leakage control
- **13 features at session t**, all from rows <= t: log returns over 1/2/5/10/20 sessions; 5- and 20-session realized volatility and their ratio; distance from the 20-session mean; high-low range / close; close location in the day's range; 20-session z-score of log volume; 1-day log-volume change. Needs 21 valid sessions (`POLICY.min_history_bars`).
- **Label:** 1 iff next valid close > close (ties → 0); the last row is never labeled.
- **Cutoff:** `trained_through` = date of the latest close used in fitting (the t+1 close of the last labeled row), always <= `as_of`.
- **Tests (`tests/test_leakage.py`):** changing every future price leaves features at t unchanged; rows after `as_of` don't change the fit; walk-forward folds are strictly chronological.
## 4. Model selection and out-of-sample evaluation
- **Method:** expanding-window walk-forward. The first 300 labeled rows train; the remaining rows split into 5 contiguous test blocks, each predicted by a model trained only on rows before it. Metric for selection: out-of-sample **Brier score** (what the instructor scores), with accuracy, balanced accuracy, log loss and coverage reported. Comparison against the instructor's causal baseline (UP rate of the previous 60 labels, clipped to [0.05, 0.95]) on the same rows.
- **Families:** L2 logistic regression (standardized features), shallow HistGradientBoosting, and the baseline itself.
- **Results on snapshot v1** (686 out-of-sample rows, `evidence/model_selection_v1.json`):

| Model | Brier | Baseline Brier | Accuracy | Balanced acc. | Log loss |
|---|---|---|---|---|---|
| **Logistic, C=0.003 (selected)** | **0.2489** | 0.2508 | 0.535 | 0.505 | 0.6911 |
| Baseline (constant 60-label rate) | 0.2504 | 0.2508 | 0.534 | 0.524 | 0.6943 |
| HistGradientBoosting | 0.2682 | 0.2508 | 0.513 | 0.502 | 0.7341 |

- **Regularization grid** (logistic, same walk-forward): C=1.0 → 0.2609; 0.1 → 0.2572; 0.01 → 0.2509; **0.003 → 0.2489**; 0.001 → 0.2484. Weak regularization overfits noise and loses to the baseline. C=0.003 beats the baseline in **all 5 folds**. C=0.001 is only 0.0005 better (within noise) but halves the spread of the probabilities (sd 0.013 vs 0.023), i.e. it is closer to a constant; we keep the model that still uses its features. *Caveat:* C was chosen on the same walk-forward rows, so 0.2489 is mildly optimistic; the unseen 2017-02..2018-02 rows (snapshot v2) serve as the fresh check.
- **Fresh out-of-sample check (snapshot v2, done after C was frozen):** the 2017-02-13..2018-02-06 rows (248 sessions) did not exist when C was chosen. On them, the v1-trained model (`nvda-v2`, trained through 2017-02-07) scored Brier **0.2444 vs baseline 0.2499** (edge 0.0055, larger than the v1 walk-forward estimate), and the v2 candidate (`nvda-v3`, fit on the first 80%) 0.2449, accuracy 0.565, balanced accuracy 0.496. So the selection held up on unseen data, though the balanced accuracy again shows a model that mostly leans UP in a rising year.
- **Honest reading:** next-session direction is close to unpredictable. The edge over the baseline is small (~0.002 Brier), and balanced accuracy ~0.50 shows the model mostly leans UP. Its value is calibrated probabilities slightly better than the baseline, not confident calls. This is stated in the README limitations.
## 5. Quality gate, promotion and fallback
Implemented in `src/nvda/train.py` (`train_and_gate`); thresholds in `config.POLICY` (frozen; replay can't override them).

| # | Criterion | Why |
|---|---|---|
| 1 | >= 300 labeled rows through as_of, else **BLOCKED** (recorded, retried automatically on later events) | Fewer rows can't fill the walk-forward/holdout split, and the 21-row feature warm-up eats into small samples |
| 2 | `trained_through <= as_of` | No future information (contract) |
| 3 | All holdout probabilities finite and in [0,1] | Contract validity of what we would submit |
| 4 | Holdout Brier <= baseline Brier + 0.005 on the same chronological holdout (last 20% of labeled rows; the candidate is fit on the earlier 80%) | The instructor scores Brier relative to this baseline; the model must not be materially worse than the free alternative |
| 5 | Brier <= incumbent Brier + 0.005, measured only on holdout rows dated >= the incumbent's `trained_through` (rows it never trained on); skipped and recorded if fewer than 20 such rows | A retrain must not degrade the serving model, and the comparison must be out-of-sample for **both** models (see debugging log, 2026-12-05) |
| 6 | Stored artifact reloads (sha256 verified) and reproduces the holdout probabilities | The promoted file is what actually serves |

- **Why a 0.005 margin, not 0:** with ~200 holdout rows the standard error of a Brier difference between two near-constant models is about 0.003–0.005, so a strict `<` would reject on noise as often as on real degradation. 0.005 is about one standard error. Real degradation (e.g. a model that ignores a regime change) costs far more: the deliberately bad test model is worse by >0.15.
- **Measured on snapshot v1:** holdout 2016-04-26..2017-02-06 (198 rows): candidate 0.2470, baseline 0.2458. The candidate is 0.0012 *worse* than the baseline here, inside the margin, so it passes. That is consistent with §4: the edge over the baseline is tiny and not stable across periods.
- **Pass:** refit on every labeled row, save `nvda-vN` (model.joblib + meta.json with sha256, trained_through, data sha256, DVC md5 when trained from the CSV, gate, MLflow run id), atomically switch `current.json`, log PROMOTE in `history.jsonl`. The agent reloads and records PROMOTE with old/new version + hash and `serving_confirmed`.
- **Fail:** the artifact is kept for provenance but not served; REJECT is logged; the incumbent keeps serving.
- **Fallback:** if nothing serves yet and the first candidate fails, the causal baseline itself is saved and promoted, so events are PREDICTED rather than abstained (an abstention scores Brier 1). If `current.json` points at a corrupt or missing artifact, `Registry.load_current` falls back to the most recent earlier promoted version (sha256-checked).
- **Tests (`tests/test_promotion.py`):** a good candidate is promoted and served; a deliberately bad candidate (P(UP)=0.95 always) is rejected and the incumbent stays; a bad first candidate falls back to the baseline; too little data is BLOCKED; bars after as_of are never used; an unreachable MLflow server doesn't block training.
## 6. Drift / bias detection and retraining policy
Implemented in `src/nvda/drift.py` (`check_drift`, the agent's drift_fn). Thresholds were **measured on the full NVDA development history** (1259 sessions; a rolling check every 1–5 sessions, ~190–970 checks) before being frozen.

**Data drift:** current window = the last 20 valid sessions; reference = up to 250 sessions ending at the serving model's training cutoff, never overlapping the current window; >= 60 reference sessions required (else "insufficient samples", no alarm).

| Check | Threshold | False-alarm rate on unshifted history | Detection of injected shift |
|---|---|---|---|
| Volatility ratio std(current returns)/std(reference) | outside [0.5, 2.0] | 6.4% | 83% for 3x volatility |
| Volume level: median(current volume)/median(previous 60 sessions) | outside [0.4, 2.5] | 0.0% | ~100% for 4x volume |
| KS two-sample test on daily log returns | p < 0.01 | 0.0% | (catches distribution-shape/mean shifts) |

- *Alternatives measured and rejected:* volatility band [0.4, 2.5] (3.6% false alarms, but only 57% detection) and [0.33, 3.0] (0.7% / 41%). We prefer catching real shifts: a false alarm only costs a retrain, and the quality gate stops a worse model from deploying. A KS test on daily volume *changes* never fired, and can't see a sustained volume level shift (only its first day differs), so it was replaced by the volume-level ratio. Volume *levels* are compared with the previous ~3 months only, because NVDA volume trends over years (a 250-day reference would alarm constantly).
- **Performance (bias) drift:** once >= 20 predictions have matured (labels known only after the next bar is released), the Brier score of the last 20 is compared with the causal baseline's Brier on the same records; drift if worse by > 0.05 (roughly 2 standard errors at n=20, so ordinary bad luck doesn't trigger it).
- **Malformed data is not drift:** only bars that passed validation reach the drift checks. Invalid rows count as data-quality failures (`nvda_data_validation_failures_total`, its own alert), not as distribution change.
- **Actionable alert → automatic retrain:** an alert is actionable when drift is newly detected (rising edge), or still detected 10 events after the last alert (cooldown, so a persistent regime gets one more retrain after more post-shift labels exist, without retraining every event). The agent then records RETRAIN_REQUESTED and runs `train_and_gate` in a background thread on all valid visible history (polling and predictions continue). BLOCKED (< 300 labeled rows) stays pending and is retried on every later event until it can run.
- **Measured in the mock replay** (`evidence/replay_mock/`, 24 events, scenario `malformed,shift,flaky`): returns x3 and volume x4 began at event 13; drift was detected at **event 23** (volume ratio 3.25 > 2.5; volatility ratio 1.45 still inside its band). The detection delay (~10 sessions) is the cost of the 20-session window and the low false-alarm thresholds: the window must be about half filled with shifted bars before the medians and spread move. The retrain started in the background at event 23, passed the gate (candidate 0.2212 vs incumbent 0.2248 on rows the incumbent never saw) and was serving within the same event; event 24 was predicted by the new model.
- **DRIFT_UNSAFE** abstention is not used: while drift is detected the incumbent keeps predicting (or the baseline fallback), and `drift_detected` is reported in each envelope. Abstaining scores Brier 1 and isn't justified by drift alone (no abstention for ordinary uncertainty).
## 7. Agent: event handling, idempotency, failure handling
- One accepted decision per event; the exact envelope is persisted before the first POST and only that payload is ever resent (restart-safe). 401/403/409/422 are not retried; 429/503/network are retried with the same payload until the deadline (Retry-After honoured). Mock replay: 48 attempts for 24 events (each event's first POST got an injected 503), 24 accepted, 0 duplicates.
- Central evidence (`POST /v1/agent-events`) goes through a durable outbox and a separate thread, so it never delays a prediction; deterministic evidence ids make restart resends identical. Mock replay: 33/33 evidence posts accepted.
- The mock demo runs as a separate compose project (`make mock-replay`, project `nvda-mock`) with its own volumes, so mock predictions and the drift ledger never mix with the real replay's evidence.
## 8. Deployment, configuration and secrets
- **Compose:** `app` (host 8000, required), `mlflow` (5001), `prometheus` (9091), `alertmanager` (9093), `grafana` (3001), and a `mock` service behind a profile. Non-8000 host ports are shifted from the defaults (5000/9090/3000) to avoid collisions on the development machine; the documentation fixes only 8000. All services share the `nvda` network and use service names (`http://mlflow:5000`, `app:8000`).
- **One command, configuration-only switch:** `DATA_MODE=offline|replay` in `.env`. Replay without `ROLL_NO`, `MARKET_API_URL`, `MARKET_API_TOKEN` or `SESSION_ID` fails at startup with a message naming the missing keys (`test_replay_without_credentials_rejected`). Offline never builds an API client.
- **Frozen policy:** drift and gate thresholds live in `config.POLICY`; `DRIFT_*` env overrides apply only in offline mode, so runtime settings cannot change decision criteria during replay (`tests/test_config.py`).
- **Secrets:** `.env` is git-ignored; `.env.example` has empty placeholders. The market token is excluded from `repr`, logs and `/agent/status`. The Slack webhook is written to a file inside the Alertmanager container at start (`api_url_file`), so it never appears in the repo or the rendered config. CI publishes with the built-in `GITHUB_TOKEN`; no registry secret exists in source. A secret scan of the full git history runs before the freeze (§11).
- **Image:** `python:3.12-slim`, runs as uid 1000, pinned dependency versions; CI tests, builds, and publishes `ghcr.io/komail0/nvda-23i-0717` (tags `main`, `latest`, `sha-<short>`, and the semver of `v*` release tags), private and linked to this repository.
- **Data reproducibility without the dataset in Git:** the DVC cache is a release asset of this private repo (`make data`); *rejected:* a cloud bucket (credentials to manage) and committing the CSV (the user's objection, D9).
## 9. Monitoring and alerting
- Prometheus scrapes `app:8000/metrics` every 5 s; 6 alert rules (validation failures, drift, submission failures, rejected/failed retrains, app down, not ready). Alertmanager routes everything to Slack; the webhook is read from a file written at container start, so it is absent from git and from the rendered config. Delivery evidence: `evidence/slack_alert.md` (3 Slack notifications, 0 failures, during the mock replay) and `evidence/slack_alert.png`.
- Grafana dashboard (provisioned, `evidence/grafana_dashboard.png`): data quality, drift, submissions, latency (p50 1.5 s / p95 1.95 s per event in the mock replay, including the 503 retry), model lifecycle and firing alerts.
## 10. Risks and limitations
| Risk | Likelihood / impact | Mitigation |
|---|---|---|
| Model has almost no edge (Brier ~0.005 better than baseline) | High / scored skill near zero | Gate never deploys a model worse than baseline + 0.005; fallback is the baseline itself, so the floor is the baseline, not an abstention (Brier 1) |
| Instructor API slow, 5xx or 429 | Medium / missed deadline | Same payload retried with backoff until the deadline, Retry-After honoured; evidence posting is decoupled from predictions |
| Malformed or repaired bars | High (announced) / wrong features | Strict validation, INVALID_DATA abstention for an invalid latest bar, newest snapshot authoritative, original snapshot archived |
| Regime change in price/volume | High (announced) / stale model | Drift checks every event, automatic retrain, gate on rows the incumbent never saw; detection lag ~10 sessions (§6) |
| False drift alarms | Medium / needless retrains | Bands measured on real history; cooldown 10 events; gate stops a worse model |
| Container restart mid-event | Low / duplicate or lost submission | Payload persisted before first POST; receipts and event state on volumes; one decision per event (tested) |
| Corrupt model artifact | Low / no predictions | sha256 check on load, fallback to the previous promoted version, then the baseline |
| MLflow down | Low / lost lineage | Logging is non-blocking with short retries; run id recorded as null rather than blocking training |
| Secrets leak | Low / account compromise | `.env` ignored, token hidden, webhook via file, history scanned before freeze |
| Laptop-hosted replay (sleep, network) | Medium / missed events | Poll loop resumes automatically after reconnects; hosting options in step 11 (outside the repo) |

Limitations for users are in the README: weak predictive edge, NVDA daily OHLCV only, drift detection lag, single host, not investment advice.
## 11. Debugging log
- **2026-12-05, Azure deployment (challenge.md §3).** (1) Half the SSH connections timed out: the ISP sends traffic out through two NAT addresses and the firewall allowed only one; both are allowed now. (2) MLflow's default 4 workers used 2.4 GB of the VM's 3.8 GB: `--workers=1`, now 575 MiB. (3) The startup run lost its MLflow lineage again because MLflow booted slower on the VM; fixed by (2), not by longer retries, which would delay a replay-time bootstrap when MLflow is really down.
- **2026-12-05, gate compared an in-sample incumbent (fixed).** In the deployed stack, `make train` on unchanged data was *rejected*: the incumbent `nvda-v1` scored Brier 0.2416 on the holdout rows, but it had been trained on those rows (in-sample), while the candidate scored 0.2470 honestly out-of-sample. The same bias would block legitimate retrains after drift. Fix: compare against the incumbent only on holdout rows after its training cutoff (>= 20 required, else skipped and recorded). Regression test: `test_incumbent_never_scored_on_its_own_training_rows`.
- **2026-12-05, first startup run missing from MLflow (fixed).** On `docker compose up` the app trained its bootstrap model about 1 s after the MLflow container started, before the server accepted connections. The fail-safe worked (model promoted, run id null) but lineage was lost. Fix: `tracking.log_run` retries refused connections up to 4 times, 5 s apart (<= 15 s extra, still inside an event window). Rejected alternative: making the app wait for MLflow `service_healthy`; if MLflow ever broke, the predictor would never start.
- **2026-12-05, mock crashed on empty env values (fixed before commit).** Compose passes unset keys as `""`; `int("")` raised. Empty values now fall back to defaults.
- **2026-12-05, baseline lost to the first model attempt (design change).** Logistic C=0.1 lost to the baseline out-of-sample; resolved by the regularization grid (§4).

## 12. Optional customer notifications ("Get notified")
Added after `v1.0.0` at the user's request. This goes beyond the documentation's scope, which says a REST API is the commercial interface and advises against a customer UI. So it is optional and kept small: one static page (`GET /`) with a popup, plus `POST`/`DELETE /subscriptions`.
- **Hook:** the agent calls `on_prediction` once per new decision, right after persisting the payload and before submitting. Delivery runs in a background thread and errors are caught, so a slow or broken customer endpoint cannot delay or block the instructor submission (`test_failing_hook_does_not_block_submission`). Repeated polls and resends after a restart do not notify again: delivery is at most once per event, best-effort, with no retries. *Rejected:* a durable outbox with retries like the evidence outbox. Customers can read `/prediction/latest` if they miss one, so it isn't worth the complexity.
- **Server-side request forgery:** the server POSTs to URLs supplied by customers. Only `https` URLs whose host resolves to public addresses are accepted. Loopback, private, link-local and the cloud metadata address `169.254.169.254` are rejected. The address is re-checked before every send, redirects are not followed, requests time out after 5 s, and at most 100 subscribers are allowed. *Residual risk:* DNS rebinding between the check and the connect; acceptable for an unauthenticated demo feature.
- **Privacy:** a webhook URL can contain a secret (e.g. a Slack webhook). URLs are stored under `MODELS_PATH`, so they never reach exported evidence. They are never logged (host only), and there is no endpoint that lists them.
- **No authentication:** anyone who can reach port 8000 can subscribe. That is fine locally; if the port is exposed publicly, the cap and URL checks limit the abuse. On Kubernetes, the API-only pods mount the model volume read-only, so they answer `503` to subscribe requests.
- Tests: `tests/test_notify.py` (18 tests). Screenshot: `evidence/notify_popup.png`.

