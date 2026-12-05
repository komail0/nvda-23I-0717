"""Prometheus metrics. The first six are required by the integration contract;
the rest are extra operational signals used by the Grafana dashboard and alerts."""
from prometheus_client import Counter, Gauge, Histogram

# --- required ---
PREDICTIONS = Counter("nvda_predictions_total", "Accepted prediction records by status", ["status"])
VALIDATION_FAILURES = Counter("nvda_data_validation_failures_total", "Bars rejected by data validation")
DRIFT_DETECTED = Gauge("nvda_drift_detected", "1 if the latest drift check detected drift, else 0")
RETRAINS = Counter("nvda_model_retrains_total", "Retraining attempts by outcome", ["outcome"])
LATENCY = Histogram("nvda_prediction_latency_seconds", "Event processing duration (excluding polling)",
                    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 90))
SUBMISSION_FAILURES = Counter("nvda_submission_failures_total", "Failed prediction submission attempts")

# --- extra ---
READY = Gauge("nvda_ready", "1 if a model is loaded and the service is ready")
MODEL_INFO = Gauge("nvda_model_info", "Serving model (value 1)", ["version", "sha256"])
MODEL_PROMOTED_TS = Gauge("nvda_model_promoted_timestamp_seconds", "When the serving model was loaded/promoted")
RETRAIN_BLOCKED = Counter("nvda_retrain_blocked_total", "Retrains blocked for insufficient labeled data")
DRIFT_STATISTIC = Gauge("nvda_drift_statistic", "Latest drift statistics", ["name"])
ROLLING_BRIER = Gauge("nvda_rolling_brier", "Brier score of recent matured predictions")
BASELINE_BRIER = Gauge("nvda_baseline_brier", "Baseline Brier on the same matured predictions")
MATURED = Gauge("nvda_matured_predictions", "Number of predictions with a known outcome")
EVENTS = Counter("nvda_events_processed_total", "OPEN events processed by decision", ["decision"])
EVIDENCE_FAILURES = Counter("nvda_evidence_delivery_failures_total", "Failed agent-evidence delivery attempts")
POLL_ERRORS = Counter("nvda_poll_errors_total", "Failed session/bars polls", ["kind"])
NOTIFICATIONS = Counter("nvda_customer_notifications_total", "Customer webhook notifications by outcome",
                        ["outcome"])
LAST_EVENT_TS = Gauge("nvda_last_event_timestamp_seconds", "Unix time of the last processed event")

# expose every labelled series from the start, so dashboards show 0 instead of "no data"
for s in ("PREDICTED", "ABSTAINED"):
    PREDICTIONS.labels(status=s)
for o in ("promoted", "rejected", "failed"):
    RETRAINS.labels(outcome=o)
for d in ("PREDICTED", "ABSTAINED", "SKIPPED"):
    EVENTS.labels(decision=d)
for o in ("sent", "failed"):
    NOTIFICATIONS.labels(outcome=o)
DRIFT_DETECTED.set(0)
READY.set(0)
