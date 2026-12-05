import hashlib
import json
import math
import os
from pathlib import Path

import pytest

from nvda.data import ValidHistory, canonical_sha256, load_csv, to_frame, validate_bars

FX = Path(__file__).parent / "fixtures"
clean = json.loads((FX / "bars_clean.json").read_text())
malformed = json.loads((FX / "bars_malformed.json").read_text())


def test_clean_snapshot_passes():
    rep = validate_bars(clean)
    assert rep.ok and [b["date"] for b in rep.valid] == ["2025-03-06", "2025-03-07", "2025-03-10"]


def test_malformed_rows_rejected_with_rule_names():
    rep = validate_bars(malformed)
    rules = {(f["date"], f["rule"]) for f in rep.failures}
    assert rules == {("2025-03-06", "missing_field"), ("2025-03-07", "negative_volume"),
                     ("2025-03-10", "invalid_ohlc"), ("2025-03-11", "duplicate_date"),
                     ("2025-03-12", "fractional_volume"), ("2025-13-01", "invalid_date")}
    assert [b["date"] for b in rep.valid] == ["2025-03-05"]  # nothing repaired or invented


@pytest.mark.parametrize("patch,rule", [
    ({"close": float("nan")}, "non_finite_price"), ({"open": -1.0}, "non_positive_price"),
    ({"low": 0.0}, "non_positive_price"), ({"high": "124"}, "non_numeric_price"),
    ({"volume": True}, "non_numeric_volume"), ({"high": 122.0}, "invalid_ohlc"),
])
def test_single_rule_violations(patch, rule):
    assert validate_bars([{**clean[0], **patch}]).failures[0]["rule"] == rule


def test_zero_volume_allowed_and_integral_float_volume_normalised():
    rep = validate_bars([{**clean[0], "volume": 0}, {**clean[1], "volume": 5.0}])
    assert rep.ok and rep.valid[1]["volume"] == 5 and isinstance(rep.valid[1]["volume"], int)


def test_out_of_order_reported_then_sorted():
    rep = validate_bars([clean[1], clean[0]])
    assert [f["rule"] for f in rep.failures] == ["non_chronological"]
    assert [b["date"] for b in rep.valid] == ["2025-03-06", "2025-03-07"]


def test_canonical_hash_matches_contract_reference():
    shuffled = [clean[2], clean[0], clean[1]]
    ref = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    assert canonical_sha256(shuffled) == hashlib.sha256(ref.encode()).hexdigest()
    assert len(canonical_sha256(clean)) == 64 and canonical_sha256(clean).islower()


def test_canonical_hash_none_when_not_serialisable():
    assert canonical_sha256([{**clean[0], "close": math.nan}]) is None


def test_history_snapshot_authoritative_for_covered_dates():
    h = ValidHistory()
    h.merge(malformed, validate_bars(malformed))
    assert [b["date"] for b in h.bars()] == ["2025-03-05"]
    repaired = [{**clean[0]}, {**clean[1]}]  # later release repairs 03-06 and 03-07
    h.merge(repaired, validate_bars(repaired))
    assert [b["date"] for b in h.bars()] == ["2025-03-05", "2025-03-06", "2025-03-07"]
    broken_again = [{**clean[0], "close": None}]
    h.merge(broken_again, validate_bars(broken_again))
    assert "2025-03-06" not in [b["date"] for b in h.bars()]


def test_load_csv_multi_ticker_and_case(tmp_path):
    p = tmp_path / "x.csv"
    p.write_text("Date,Open,High,Low,Close,Volume,Name\n"
                 "2025-03-06,120,124,119,123,210000000,NVDA\n2025-03-06,1,2,1,1,5,AAL\n"
                 "2025-03-07,123.0,126,122,125,,NVDA\n")
    bars = load_csv(str(p))
    assert len(bars) == 2 and bars[0]["open"] == 120.0 and isinstance(bars[0]["open"], float)
    assert bars[1]["volume"] is None
    rep = validate_bars(bars)
    assert len(rep.valid) == 1 and rep.failures[0]["rule"] == "missing_field"
    assert list(to_frame(rep.valid).columns) == ["open", "high", "low", "close", "volume"]


def test_real_dataset_is_clean_if_present():
    p = Path(os.environ.get("DATASET_PATH") or Path(__file__).parents[1] / "data" / "nvda.csv")
    if not p.exists():
        pytest.skip("data/nvda.csv not pulled")
    rep = validate_bars(load_csv(str(p)))
    assert rep.ok and len(rep.valid) >= 1000
