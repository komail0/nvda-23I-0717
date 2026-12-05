"""Train a candidate, apply the frozen quality gate, promote or reject.

`train_and_gate` is the agent's train_fn. `python -m nvda.train` (`make train`)
runs the same path: offline on DATASET_PATH, in replay on the agent's currently
visible valid history (EVIDENCE_PATH/history.json).

Gate (all must hold, thresholds in config.POLICY, rationale in DECISIONS.md §5):
  1. >= min_train_rows labeled rows through as_of (else BLOCKED, retried later)
  2. trained_through <= as_of
  3. every holdout probability finite and within [0, 1]
  4. holdout Brier <= baseline Brier + margin   (same holdout rows)
  5. Brier <= incumbent Brier + margin on holdout rows the incumbent never trained on
     (rows dated >= its trained_through; skipped if fewer than gate_min_unseen_rows)
  6. the saved artifact reloads (sha256 verified) and reproduces the probabilities
Pass -> refit on all labeled rows, save, promote. Fail -> incumbent keeps serving.
If nothing serves yet and the candidate fails, the causal baseline is promoted
so the service can still predict (never abstain merely for lack of an ML model).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import tempfile

import numpy as np

from .config import POLICY, Settings
from .data import canonical_sha256, load_csv, to_frame, validate_bars
from .features import labeled_dataset
from .model import causal_baseline, fit, make_model, metrics
from .registry import Registry
from .tracking import log_run

log = logging.getLogger(__name__)
FAMILY = "logistic"  # selected by walk-forward on snapshot v1 (DECISIONS.md §4)


def _dvc_md5(dataset_path: str) -> str | None:
    try:
        txt = open(dataset_path + ".dvc").read()
        return re.search(r"md5: (\w+)", txt).group(1)
    except (OSError, AttributeError):
        return None


def _brier(p, y) -> float:
    return float(np.mean((np.asarray(p, float) - np.asarray(y, float)) ** 2))


def train_and_gate(bars: list[dict], as_of: str, trigger: dict, *, settings: Settings,
                   registry: Registry | None = None, family: str = FAMILY) -> dict:
    policy = settings.policy
    registry = registry or Registry(settings.models_path)
    valid = [b for b in validate_bars(bars).valid if b["date"] <= as_of]
    data_sha = canonical_sha256(valid)
    res = {"outcome": "failed", "version": None, "previous_version": registry.current_version(), "gate": {},
           "candidate_metrics": {}, "incumbent_metrics": None, "mlflow_run_id": None, "data_sha256": data_sha,
           "trained_through": None, "error": None, "family": family}
    df = to_frame(valid) if valid else None
    X, y, through = labeled_dataset(df, as_of) if df is not None else ([], [], None)
    res["trained_through"] = through
    if len(y) < policy.min_train_rows:
        res.update(outcome="blocked", error=f"{len(y)} labeled rows < {policy.min_train_rows}",
                   gate={"min_train_rows": policy.min_train_rows, "labeled_rows": len(y), "passed": False})
        registry.log(action="BLOCKED", trigger=trigger, labeled_rows=len(y))
        return res

    # chronological holdout: candidate fit on the earlier part only
    cut = int(len(y) * (1 - policy.holdout_fraction))
    Xtr, ytr, Xho, yho = X.iloc[:cut], y.iloc[:cut], X.iloc[cut:], y.iloc[cut:]
    cand = make_model(family, policy).fit(Xtr, ytr)
    p_c = cand.predict_proba(Xho)[:, 1]
    p_b = causal_baseline(y, policy)[cut:]
    cm, bm = metrics(yho, p_c), metrics(yho, p_b)

    # Scoring the incumbent on rows it was trained on would flatter it (in-sample), so both
    # models are compared only on holdout rows after the incumbent's training cutoff.
    incumbent = registry.load_current()
    inc_brier = cand_unseen_brier = inc_meta = None
    unseen_n = 0
    if incumbent and incumbent[1].get("family") != "baseline":
        inc_model, inc_meta = incumbent
        unseen = Xho.index >= inc_meta["trained_through"]
        unseen_n = int(unseen.sum())
        if unseen_n >= policy.gate_min_unseen_rows:
            p_i = inc_model.predict_proba(Xho[unseen])[:, 1]
            res["incumbent_metrics"] = {"version": inc_meta["version"], **metrics(yho[unseen], p_i)}
            inc_brier, cand_unseen_brier = _brier(p_i, yho[unseen]), _brier(p_c[unseen], yho[unseen])

    gate = {
        "labeled_rows": int(len(y)), "min_train_rows": policy.min_train_rows,
        "holdout_rows": int(len(yho)), "holdout_start": Xho.index[0], "holdout_end": Xho.index[-1],
        "trained_through": through, "as_of": as_of, "cutoff_ok": through <= as_of,
        "probs_valid": bool(np.all(np.isfinite(p_c)) and np.all((p_c >= 0) & (p_c <= 1))),
        "candidate_brier": cm["brier"], "baseline_brier": bm["brier"],
        "margin_vs_baseline": policy.gate_brier_margin_vs_baseline,
        "beats_baseline": cm["brier"] <= bm["brier"] + policy.gate_brier_margin_vs_baseline,
        "incumbent_version": inc_meta["version"] if inc_meta else None, "incumbent_brier": inc_brier,
        "candidate_brier_on_unseen": cand_unseen_brier, "unseen_rows": unseen_n,
        "min_unseen_rows": policy.gate_min_unseen_rows,
        "incumbent_check": ("compared" if inc_brier is not None else
                            "skipped: no ML incumbent" if inc_meta is None else
                            f"skipped: {unseen_n} unseen rows < {policy.gate_min_unseen_rows}"),
        "margin_vs_incumbent": policy.gate_brier_margin_vs_incumbent,
        "beats_incumbent": inc_brier is None or cand_unseen_brier <= inc_brier + policy.gate_brier_margin_vs_incumbent,
    }

    # final model: refit on every labeled row, then check the stored artifact round-trips
    final, info = fit(df, family, as_of, policy)
    meta = {**info, "trigger": trigger, "data_sha256": data_sha, "dvc_md5": _dvc_md5(settings.dataset_path)
            if trigger.get("source") == "dataset" else None, "as_of": as_of,
            "holdout_metrics": cm, "baseline_metrics": bm, "gate": gate}
    saved = registry.save(final, meta)
    reloaded, _ = registry.load(saved["version"])
    gate["reload_ok"] = bool(np.allclose(reloaded.predict_proba(Xho)[:, 1], final.predict_proba(Xho)[:, 1]))
    gate["passed"] = all(gate[k] for k in ("cutoff_ok", "probs_valid", "beats_baseline", "beats_incumbent", "reload_ok"))
    res.update(version=saved["version"], gate=gate, candidate_metrics=cm, trained_through=info["trained_through"])

    if gate["passed"]:
        registry.promote(saved["version"], trigger=trigger, gate=gate)
        res["outcome"] = "promoted"
    else:
        registry.log(action="REJECT", version=saved["version"], trigger=trigger, gate=gate)
        res["outcome"] = "rejected"
        if incumbent is None:  # nothing serves yet: fall back to the causal baseline
            bl, bl_info = fit(df, "baseline", as_of, policy)
            bl_meta = registry.save(bl, {**bl_info, "trigger": trigger, "data_sha256": data_sha, "as_of": as_of,
                                          "reason": "fallback: no ML candidate passed the gate"})
            registry.promote(bl_meta["version"], trigger=trigger, reason="baseline fallback")
            res["fallback_version"] = bl_meta["version"]

    with tempfile.TemporaryDirectory() as tmp:
        gpath = os.path.join(tmp, "gate.json")
        with open(gpath, "w") as f:
            json.dump({"gate": gate, "candidate": cm, "baseline": bm, "incumbent": res["incumbent_metrics"],
                       "outcome": res["outcome"]}, f, indent=2, default=str)
        res["mlflow_run_id"] = log_run(
            settings.mlflow_tracking_uri, settings.models_path, run_name=f"{saved['version']}-{trigger.get('type')}",
            params={"family": family, "as_of": as_of, "trained_through": info["trained_through"],
                    "train_start": info["train_start"], "n_train": info["n_train"], "trigger": trigger.get("type"),
                    "features": ",".join(info["features"]), "holdout_fraction": policy.holdout_fraction,
                    "data_sha256": data_sha, "dvc_md5": meta["dvc_md5"]},
            metrics={**{f"holdout_{k}": v for k, v in cm.items()}, **{f"baseline_{k}": v for k, v in bm.items()},
                     **({"incumbent_brier": inc_brier} if inc_brier is not None else {}),
                     "gate_passed": int(gate["passed"])},
            tags={"model_version": saved["version"], "model_sha256": saved["model_sha256"],
                  "outcome": res["outcome"], "promoted": gate["passed"], "data_version": meta["dvc_md5"] or data_sha},
            artifacts=[saved["model_path"], os.path.join(os.path.dirname(saved["model_path"]), "meta.json"), gpath])
    # final gate result + run id next to the artifact (provenance for the model manifest)
    m = registry.meta(saved["version"])
    m["mlflow_run_id"], m["gate"], m["outcome"] = res["mlflow_run_id"], gate, res["outcome"]
    from .registry import write_json_atomic
    write_json_atomic(registry.root / saved["version"] / "meta.json", m)
    return res


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Train, gate and promote/reject an NVDA model.")
    ap.add_argument("--data", help="CSV path (default: DATASET_PATH offline, visible history in replay)")
    ap.add_argument("--as-of", help="last date usable (default: last valid date)")
    a = ap.parse_args(argv)
    s = Settings.from_env()
    if a.data or not s.is_replay:
        path = a.data or s.dataset_path
        bars, source = load_csv(path), "dataset"
    else:
        hist = os.path.join(s.evidence_path, "history.json")
        bars, source = json.load(open(hist)), "replay_history"
        if isinstance(bars, dict):
            bars = bars.get("bars", [])
    valid = validate_bars(bars).valid
    as_of = a.as_of or valid[-1]["date"]
    res = train_and_gate(bars, as_of, {"type": "manual", "source": source},
                         settings=s if not a.data else Settings.from_env({**os.environ, "DATASET_PATH": a.data}))
    print(json.dumps({k: res[k] for k in ("outcome", "version", "previous_version", "trained_through",
                                          "mlflow_run_id", "data_sha256")} | {"gate_passed": res["gate"].get("passed")},
                     indent=2, default=str))
    return 0 if res["outcome"] in ("promoted", "rejected") else 1


if __name__ == "__main__":
    raise SystemExit(main())
