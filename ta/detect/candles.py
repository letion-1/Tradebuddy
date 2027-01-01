"""Common candlestick patterns, each with what it looks like and what people say it means.

`found` marks the LAST candle of each pattern, using only that candle and the ones before it.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

# key -> (name, textbook direction: "up" | "down" | "wait", what you see, what traders say it means)
PATTERNS = {
    "doji": ("Doji", "wait", "Open and close are almost the same, so the candle looks like a plus sign.",
             "Buyers and sellers ended even. It shows hesitation, not a direction."),
    "hammer": ("Hammer", "up", "After a fall: a small body at the top with a long wick below it.",
               "Sellers pushed the price down but buyers pulled it back up before the candle closed."),
    "hanging_man": ("Hanging man", "down", "After a rise: a small body at the top with a long wick below it.",
                    "The same shape as a hammer, but after a rise. Sellers are starting to show up."),
    "shooting_star": ("Shooting star", "down", "After a rise: a small body at the bottom with a long wick above it.",
                      "Buyers pushed the price up but sellers knocked it back down."),
    "inverted_hammer": ("Inverted hammer", "up", "After a fall: a small body at the bottom with a long wick above it.",
                        "Buyers made a first attempt to push the price up after a fall."),
    "bull_engulfing": ("Bullish engulfing", "up", "After a fall: a green candle whose body covers the whole red body before it.",
                       "Buyers took over and undid the previous candle's fall."),
    "bear_engulfing": ("Bearish engulfing", "down", "After a rise: a red candle whose body covers the whole green body before it.",
                       "Sellers took over and undid the previous candle's rise."),
    "morning_star": ("Morning star", "up", "After a fall: a big red candle, a small one, then a big green one.",
                     "Selling ran out of steam, paused, and buyers took over."),
    "evening_star": ("Evening star", "down", "After a rise: a big green candle, a small one, then a big red one.",
                     "Buying ran out of steam, paused, and sellers took over."),
    "three_soldiers": ("Three white soldiers", "up", "Three solid green candles in a row, each closing higher.",
                       "Steady buying. The move may continue, but much of it has already happened."),
    "three_crows": ("Three black crows", "down", "Three solid red candles in a row, each closing lower.",
                    "Steady selling. The move may continue, but much of it has already happened."),
}


def find_candles(df: pd.DataFrame) -> dict[str, np.ndarray]:
    """key -> True/False per candle."""
    o, h, lo, c = (df[k].astype(float) for k in ("open", "high", "low", "close"))
    body, rng = (c - o).abs(), h - lo
    top, bot = np.maximum(o, c), np.minimum(o, c)
    up_wick, dn_wick = h - top, bot - lo
    typical = rng.shift(1).rolling(14).mean()
    avg_body = body.shift(1).rolling(14).mean()
    real = rng > 0.5 * typical                       # ignore tiny, sleepy candles
    green, red, big = c > o, c < o, body > avg_body

    def moved(skip: int) -> tuple[pd.Series, pd.Series]:
        """Was price falling / rising over the 5 candles before the pattern began?"""
        ch = c.shift(skip) - c.shift(skip + 5)
        return ch < -typical, ch > typical

    fall1, rise1 = moved(1)
    fall2, rise2 = moved(2)
    fall3, rise3 = moved(3)
    low_wick = real & (dn_wick >= 2 * body) & (up_wick <= 0.15 * rng) & (body > 0.05 * rng)
    high_wick = real & (up_wick >= 2 * body) & (dn_wick <= 0.15 * rng) & (body > 0.05 * rng)
    covers = (top >= top.shift()) & (bot <= bot.shift()) & (body > body.shift()) & (body.shift() > 0.2 * avg_body) & big
    small_mid = body.shift() < 0.5 * avg_body
    mid1 = (o.shift(2) + c.shift(2)) / 2
    solid = body > 0.5 * rng
    row_up = green & solid & (body > 0.7 * avg_body) & (c > c.shift())
    row_dn = red & solid & (body > 0.7 * avg_body) & (c < c.shift())
    three_up, three_dn = (r & r.shift(1, fill_value=False) & r.shift(2, fill_value=False) for r in (row_up, row_dn))
    out = {
        "doji": (rng > typical) & (body <= 0.05 * rng),
        "hammer": low_wick & fall1, "hanging_man": low_wick & rise1,
        "shooting_star": high_wick & rise1, "inverted_hammer": high_wick & fall1,
        "bull_engulfing": covers & green & red.shift(fill_value=False) & fall2,
        "bear_engulfing": covers & red & green.shift(fill_value=False) & rise2,
        "morning_star": red.shift(2, fill_value=False) & big.shift(2, fill_value=False) & small_mid & green & big & (c > mid1) & fall3,
        "evening_star": green.shift(2, fill_value=False) & big.shift(2, fill_value=False) & small_mid & red & big & (c < mid1) & rise3,
        "three_soldiers": three_up & ~three_up.shift(fill_value=False),
        "three_crows": three_dn & ~three_dn.shift(fill_value=False),
    }
    return {k: v.fillna(False).to_numpy(bool) for k, v in out.items()}
