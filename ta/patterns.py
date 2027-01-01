"""What patterns are on this chart right now, in plain words, with how each one did in our own test.

The test (Jan 1 2027): the 27 crypto, stock, forex and futures markets on the watchlist, about 2 to 3 years of
1-hour candles each. "worked" = price moved 1.5 typical candle ranges the textbook way before moving as far the
other way; "any" = the same measurement taken from every candle, so it is what you get with no pattern at all.
"""
from __future__ import annotations

import pandas as pd

from .detect.candles import PATTERNS, find_candles
from .detect.levels import find_levels

# key -> (times seen, % that went the textbook way, % from any random candle)
TESTED = {
    "bear_engulfing": (2461, 50, 50), "bull_engulfing": (2406, 49, 50), "doji": (4109, 50, 50),
    "evening_star": (628, 48, 50), "hammer": (2558, 49, 50), "hanging_man": (2554, 52, 50),
    "inverted_hammer": (1889, 51, 51), "morning_star": (598, 50, 50), "shooting_star": (2110, 48, 50),
    "three_crows": (1167, 48, 50), "three_soldiers": (1471, 52, 51),
}
# After 3 matching peaks (or lows): seen, % turned back a 4th time, % broke through, % never came back,
# and the % that turned back a 4th time on charts with the same candles but random direction.
TESTED_LEVEL = {"peak": (2215, 47, 39, 14, 50), "low": (2265, 49, 35, 16, 50)}
MIN_TOUCHES = 3


def library() -> list[dict]:
    return [{"key": k, "name": n, "dir": d, "looks": looks, "means": means, "tested": TESTED[k]}
            for k, (n, d, looks, means) in PATTERNS.items()]


def finished(df: pd.DataFrame, tf_rule: str) -> pd.DataFrame:
    """Drop the newest candle while it is still forming: its shape can change until it closes."""
    if len(df) and df.index[-1] + pd.Timedelta(tf_rule) > pd.Timestamp.now(tz="UTC"):
        return df.iloc[:-1]
    return df


def _ts(df: pd.DataFrame, i: int) -> int:
    return int(df.index[i].timestamp())


def level_text(kind: str, n: int, ended: str | None) -> str:
    _, turned, broke, never, rnd = TESTED_LEVEL[kind]
    what, past = ("peaked", "above") if kind == "peak" else ("bottomed", "below")
    s = f"Price {what} at about this level {n} times."
    if ended == "broken":
        return s + f" It has since closed {past} it, so the level is broken."
    if ended == "expired":
        return s + " That was a while ago, so the level is no longer tracked."
    return s + (f" After 3 in a row, our test saw a 4th turn {turned}% of the time, a break through {broke}% and no "
                f"return {never}%. Random charts gave {rnd}%, so this is a level to watch, not a prediction.")


def on_chart(df: pd.DataFrame, show: int = 2000) -> dict:
    """df = finished candles of one timeframe. Only reports what falls in the last `show` candles."""
    first = max(0, len(df) - show)
    levels = []
    for kind in ("peak", "low"):
        for lv in find_levels(df, kind):
            if len(lv.peaks) < MIN_TOUCHES or lv.peaks[-1] < first:
                continue
            levels.append({"kind": kind, "price": lv.mean, "near": lv.near, "far": lv.far, "count": len(lv.peaks),
                           "touches": [_ts(df, i) for i in lv.peaks if i >= first], "skipped": sum(i < first for i in lv.peaks),
                           "end": _ts(df, lv.end) if lv.end is not None else None, "status": lv.ended or "active",
                           "text": level_text(kind, len(lv.peaks), lv.ended)})
    levels.sort(key=lambda v: (v["status"] == "active", v["touches"][-1]), reverse=True)
    found = [{"ts": _ts(df, i), "key": k} for k, m in find_candles(df).items() for i in range(first, len(df)) if m[i]] \
        if len(df) > 20 else []
    return {"levels": levels[:40], "candles": sorted(found, key=lambda f: f["ts"])}


def summary(df: pd.DataFrame) -> str:
    """One line for the assistant: active repeated levels plus patterns on the last 3 finished candles."""
    res = on_chart(df)
    bits = [f"{v['count']} repeated {'peaks' if v['kind'] == 'peak' else 'lows'} near {v['price']:.6g}"
            for v in res["levels"] if v["status"] == "active"]
    recent = {int(t.timestamp()) for t in df.index[-3:]}
    bits += [f"{PATTERNS[c['key']][0]} (textbook: {PATTERNS[c['key']][1]}, tested {TESTED[c['key']][1]}% vs "
             f"{TESTED[c['key']][2]}% for any candle)" for c in res["candles"] if c["ts"] in recent]
    return "; ".join(bits) or "none"
