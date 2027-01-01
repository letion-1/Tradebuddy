"""Repeated peaks: price climbs to about the same high several times and turns back each time.

Everything is worked out candle by candle using only what was known at that moment. A peak is only confirmed
SWING candles after it happened, so a test on past prices cannot peek at the future. Lows work the same way,
upside down.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

SWING = 3          # a peak is the highest high of the 3 candles on each side
TOL_ATR = 0.5      # peaks within half a typical candle range of each other count as "the same" high
PULLBACK_ATR = 1.5 # price must drop at least this far between two peaks, or it is one peak, not two
MAX_GAP = 150      # a level is forgotten when no new peak forms within this many candles


@dataclass
class Level:
    mean: float                  # the repeated price
    near: float                  # near edge of the zone: reaching it is "a new visit"
    far: float                   # a close beyond this is a break
    peaks: list[int] = field(default_factory=list)       # candle positions
    confirmed: list[int] = field(default_factory=list)   # when each peak became known
    history: list[tuple[float, float]] = field(default_factory=list)   # (near, far) after each confirmation
    end: int | None = None
    ended: str | None = None     # "broken", "expired" or None while still active


def atr(h: np.ndarray, lo: np.ndarray, c: np.ndarray, n: int = 14) -> np.ndarray:
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - lo, np.maximum(abs(h - pc), abs(lo - pc)))
    return pd.Series(tr).rolling(n).mean().to_numpy()


def find_levels(df: pd.DataFrame, kind: str = "peak") -> list[Level]:
    """Every level with at least one peak (kind="peak") or low (kind="low"), oldest first."""
    h, lo, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    a = atr(h, lo, c) if len(df) else h
    flip = kind == "low"
    if flip:
        h, lo, c = -lo, -h, -c
    done: list[Level] = []
    active: list[Level] = []
    for t in range(2 * SWING, len(df)):
        keep = []
        for lv in active:
            if c[t] > lv.far:
                lv.end, lv.ended = t, "broken"
            elif t - lv.peaks[-1] > MAX_GAP:
                lv.end, lv.ended = t, "expired"
            (done if lv.ended else keep).append(lv)
        active = keep
        i = t - SWING
        p, tol = h[i], TOL_ATR * a[i]
        if not tol > 0 or p < h[i - SWING:t + 1].max() or p == h[i - SWING:i].max():
            continue
        near_by = [lv for lv in active if abs(p - lv.mean) <= tol]
        lv = min(near_by, key=lambda v: abs(p - v.mean)) if near_by else None
        if lv is None:
            lv = Level(p, p, p)
            active.append(lv)
        elif lo[lv.peaks[-1]:i + 1].min() > lv.mean - PULLBACK_ATR * a[i]:
            continue
        lv.peaks.append(i)
        lv.confirmed.append(t)
        lv.mean = float(np.mean(h[lv.peaks]))
        lv.near, lv.far = float(lv.mean - tol), float(lv.mean + tol)
        lv.history.append((lv.near, lv.far))
    out = sorted(done + active, key=lambda v: v.peaks[0])
    if flip:
        for lv in out:
            lv.mean, lv.near, lv.far = -lv.mean, -lv.near, -lv.far
            lv.history = [(-n, -f) for n, f in lv.history]
    return out
