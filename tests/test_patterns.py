import numpy as np
import pandas as pd
import pytest

from ta import patterns, strategies
from ta.detect.candles import PATTERNS, find_candles
from ta.detect.levels import find_levels


def frame(rows):
    idx = pd.date_range("2026-12-01", periods=len(rows), freq="1h", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx, dtype=float).assign(volume=1.0)


def zigzag(points, per=8):
    """Straight lines between turning points, each candle about 1 wide."""
    c = np.concatenate([np.linspace(a, b, per, endpoint=False) for a, b in zip(points, points[1:])] + [[points[-1]]])
    o = np.r_[c[0], c[:-1]]
    return frame(np.c_[o, np.maximum(o, c) + .2, np.minimum(o, c) - .2, c])


THREE = [90, 92, 90, 100, 92, 100.2, 92, 99.9, 92]


def test_three_peaks_make_one_level():
    lv = [v for v in find_levels(zigzag(THREE)) if len(v.peaks) >= 3]
    assert len(lv) == 1 and lv[0].ended is None and lv[0].mean == pytest.approx(100.2, abs=.3)
    low = [v for v in find_levels(zigzag([200 - p for p in THREE]), "low") if len(v.peaks) >= 3]
    assert len(low) == 1 and low[0].mean == pytest.approx(99.8, abs=.3) and low[0].near > low[0].mean > low[0].far


def test_different_heights_and_breaks():
    assert not [v for v in find_levels(zigzag([90, 92, 90, 100, 92, 104, 92, 108, 92])) if len(v.peaks) >= 3]
    lv = [v for v in find_levels(zigzag(THREE + [110])) if len(v.peaks) >= 3]
    assert lv[0].ended == "broken"
    shown = patterns.on_chart(zigzag(THREE + [110]))["levels"]
    assert "broken" in next(v for v in shown if v["kind"] == "peak")["text"]


def test_no_peeking_at_the_future():
    rng = np.random.default_rng(3)
    c = 100 + np.cumsum(rng.normal(0, .3, 600))
    o = np.r_[c[0], c[:-1]]
    df = frame(np.c_[o, np.maximum(o, c) + .1, np.minimum(o, c) - .1, c])
    op = {"ind": "peak_level", "n": 2}
    full, cs = strategies.series(df, op), find_candles(df)
    assert full.notna().any()
    for cut in (200, 333, 480):
        pd.testing.assert_series_equal(strategies.series(df.iloc[:cut], op), full.iloc[:cut])
        part = find_candles(df.iloc[:cut])
        assert all((part[k] == cs[k][:cut]).all() for k in cs)


def test_strategy_fires_on_the_fourth_visit_only():
    tpl = next(t for t in strategies.TEMPLATES if "triple peak" in t["name"])
    strat = strategies.clean_spec(tpl)
    assert not strategies.signals(zigzag(THREE), strat).any()
    df = zigzag(THREE + [100, 92])
    hits = np.flatnonzero(strategies.signals(df, strat))
    assert len(hits) == 1 and 64 < hits[0] <= 72
    assert "3+ repeated peaks" in strategies.describe(strat)


FALL = [[100 - i, 100.2 - i, 98.8 - i, 99 - i] for i in range(20)]      # ends at 80
RISE = [[60 + i, 61.2 + i, 59.8 + i, 61 + i] for i in range(20)]        # ends at 80


@pytest.mark.parametrize("key,rows", [
    ("doji", FALL + [[80, 81, 79, 80.01]]),
    ("hammer", FALL + [[80, 80.4, 78, 80.3]]),
    ("hanging_man", RISE + [[80, 80.4, 78, 80.3]]),
    ("shooting_star", RISE + [[80.3, 82, 79.9, 80]]),
    ("inverted_hammer", FALL + [[80.3, 82, 79.9, 80]]),
    ("bull_engulfing", FALL + [[79.8, 81.6, 79.6, 81.4]]),
    ("bear_engulfing", RISE + [[80.2, 80.4, 78.4, 78.6]]),
    ("morning_star", FALL[:-1] + [[81, 81.2, 78.3, 78.5], [78.4, 78.8, 78, 78.6], [78.6, 80.9, 78.5, 80.6]]),
    ("evening_star", RISE[:-1] + [[79, 81.7, 78.8, 81.5], [81.6, 82, 81.2, 81.4], [81.4, 81.5, 79.1, 79.4]]),
    ("three_soldiers", FALL + [[80, 81.1, 79.9, 81], [81, 82.1, 80.9, 82], [82, 83.1, 81.9, 83]]),
    ("three_crows", RISE + [[80, 80.1, 78.9, 79], [79, 79.1, 77.9, 78], [78, 78.1, 76.9, 77]]),
])
def test_each_candle_pattern_is_recognised(key, rows):
    assert find_candles(frame(rows))[key][-1]


def test_library_and_forming_candle():
    assert set(patterns.TESTED) == set(PATTERNS)
    now = pd.Timestamp.now(tz="UTC").floor("1h")
    df = zigzag(THREE)
    df.index = pd.date_range(end=now, periods=len(df), freq="1h")
    assert len(patterns.finished(df, "1h")) == len(df) - 1
    assert "3 repeated peaks" in patterns.summary(df)
