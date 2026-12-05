# DECISIONS.md

Alternatives considered, risks, debugging notes and the rationale for every frozen
policy value in `src/nvda/config.py` (`POLICY`). Filled in as each part is built.

## 1. Scope and architecture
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
- **Honest reading:** next-session direction is close to unpredictable. The edge over the baseline is small (~0.002 Brier), and balanced accuracy ~0.50 shows the model mostly leans UP. Its value is calibrated probabilities slightly better than the baseline, not confident calls. This is stated in the README limitations.
## 5. Quality gate, promotion and fallback
## 6. Drift / bias detection and retraining policy
## 7. Agent: event handling, idempotency, failure handling
## 8. Deployment, configuration and secrets
## 9. Monitoring and alerting
## 10. Risks and limitations
## 11. Debugging log
