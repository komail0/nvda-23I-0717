import numpy as np

from nvda.config import POLICY
from nvda.data import to_frame
from nvda.features import labeled_dataset, make_features, make_labels
from nvda.model import fit, walk_forward
from tests.conftest import make_bars


def test_features_at_t_ignore_future_rows():
    df = to_frame(make_bars(120))
    t = df.index[80]
    base = make_features(df).loc[:t]
    future = df.copy()
    future.iloc[81:, :4] *= 3.0  # change every future price
    future.iloc[81:, 4] *= 10
    assert np.allclose(make_features(future).loc[:t], base, equal_nan=True)


def test_labels_up_iff_next_close_higher_ties_down_last_unlabeled():
    df = to_frame([{"date": d, "open": c, "high": c, "low": c, "close": c, "volume": 1}
                   for d, c in [("2025-03-06", 123.0), ("2025-03-07", 125.0), ("2025-03-10", 121.0),
                                ("2025-03-11", 121.0), ("2025-03-12", 120.0)]])
    y = make_labels(df)
    assert list(y.iloc[:4]) == [1.0, 0.0, 0.0, 0.0] and np.isnan(y.iloc[-1])


def test_training_cutoff_never_exceeds_as_of():
    df = to_frame(make_bars(400))
    as_of = df.index[350]
    X, y, through = labeled_dataset(df, as_of)
    assert through <= as_of and X.index.max() < as_of
    _, info = fit(df, "logistic", as_of)
    assert info["trained_through"] == as_of  # label of row 349 uses close of 350 = as_of


def test_rows_after_as_of_do_not_change_the_fit():
    df = to_frame(make_bars(400))
    as_of = df.index[350]
    m1, _ = fit(df, "logistic", as_of)
    m2, _ = fit(df.loc[:as_of], "logistic")
    X, _, _ = labeled_dataset(df, as_of)
    assert np.allclose(m1.predict_proba(X), m2.predict_proba(X))


def test_walk_forward_folds_are_chronological():
    df = to_frame(make_bars(450))
    X, y, _ = labeled_dataset(df)
    res = walk_forward(X, y, "logistic")
    assert len(res["folds"]) == POLICY.walk_forward_folds
    for f in res["folds"]:
        assert f["train_end"] < f["test_start"] <= f["test_end"]
    for a, b in zip(res["folds"], res["folds"][1:]):
        assert a["test_end"] < b["test_start"]
