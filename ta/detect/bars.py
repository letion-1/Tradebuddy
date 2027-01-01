"""Volume and price detectors that work on any OHLCV series."""
from __future__ import annotations

import numpy as np
import pandas as pd


def _recent_count(df: pd.DataFrame, recent_min: int) -> int:
    """How many of the newest bars started within recent_min of the latest one (always at least 1).
    Goes by time, not bar count, so it never reaches back across a market close."""
    return max(1, int((df.index >= df.index[-1] - pd.Timedelta(minutes=recent_min)).sum()))


def time_of_day_rvol(df: pd.DataFrame, baseline_days: int = 20, min_days: int = 5,
                     recent_min: int = 0) -> dict[str, float] | None:
    """Compare the latest bar (and today's running total) with the same time of day on prior days.

    slot_rvol: bar volume / median volume of that same 5-min slot on previous days. This is the latest bar,
               or the busiest one in the last recent_min minutes, so a slower scan misses nothing in between
    cum_rvol:  today's volume so far / median volume by this time on previous days
    """
    if df.empty or df["volume"].sum() <= 0:
        return None
    local = df.index.tz_convert(df.attrs.get("tz", "UTC"))
    slot = local.hour * 60 + local.minute
    day = pd.Index(local.date)
    vol = df["volume"].to_numpy()
    last_day, last_slot = day[-1], slot[-1]

    best = None                                # (rvol, volume, baseline) of the busiest recent bar
    for i in range(len(df) - _recent_count(df, recent_min), len(df)):
        same_slot = vol[(day < day[i]) & (slot == slot[i])][-baseline_days:]
        if len(same_slot) < min_days or np.median(same_slot) <= 0:
            continue
        base = np.median(same_slot)
        if best is None or vol[i] / base > best[0]:
            best = (vol[i] / base, vol[i], base)
    if best is None:
        return None

    upto = pd.Series(vol, index=day)[slot <= last_slot]
    by_day = upto.groupby(level=0).sum()
    hist = by_day.drop(last_day, errors="ignore").iloc[-baseline_days:]
    cum_rvol = float(by_day.get(last_day, 0) / np.median(hist)) if len(hist) >= min_days and np.median(hist) > 0 else np.nan

    return {"slot_rvol": float(best[0]), "cum_rvol": cum_rvol,
            "last_volume": float(best[1]), "baseline_volume": float(best[2])}


def price_stats(df: pd.DataFrame, market: str, recent_min: int = 0) -> dict[str, float]:
    """z_3bar is the latest 3-bar move, or the sharpest one that ended in the last recent_min minutes.
    An earlier move only counts if the price has kept at least half of it, so a spike that already
    turned back is not reported late as if it were still going."""
    close = df["close"]
    rets = np.log(close).diff().dropna()
    n = _recent_count(df, recent_min)
    sd = rets.iloc[-500:-(n + 2)].std()        # leave the moves being judged out of "normal"
    z1 = rets.iloc[-1] / sd if sd > 0 else 0.0
    z3 = 0.0
    if sd > 0:
        r = rets.to_numpy()
        for end in range(len(r), max(2, len(r) - n), -1):
            move, kept = r[end - 3:end].sum(), r[end - 3:].sum()
            if (end == len(r) or kept * np.sign(move) >= abs(move) / 2) and abs(move) > abs(z3) * sd * np.sqrt(3):
                z3 = move / (sd * np.sqrt(3))

    local = df.index.tz_convert(df.attrs.get("tz", "UTC"))
    if market in ("crypto", "forex"):          # 24h markets: change over the last 24 hours
        ref = close[df.index <= df.index[-1] - pd.Timedelta(hours=24)]
        ref_price = ref.iloc[-1] if len(ref) else close.iloc[0]
    else:                                      # session markets: change since today's first bar
        today = local.date == local[-1].date()
        prev = close[~today]
        ref_price = prev.iloc[-1] if len(prev) else close[today].iloc[0]
    day_move = (close.iloc[-1] / ref_price - 1) * 100

    daily = df.resample("1D").agg({"high": "max", "low": "min", "close": "last"}).dropna()
    tr = pd.concat([daily["high"] - daily["low"],
                    (daily["high"] - daily["close"].shift()).abs(),
                    (daily["low"] - daily["close"].shift()).abs()], axis=1).max(axis=1)
    atr = tr.iloc[-15:-1].mean()
    atr_pct = atr / close.iloc[-1] * 100 if atr and atr > 0 else np.nan
    return {"price": float(close.iloc[-1]), "z_bar": float(z1), "z_3bar": float(z3),
            "day_move_pct": float(day_move), "atr_pct": float(atr_pct),
            "move_in_atr": float(abs(day_move) / atr_pct) if atr_pct and atr_pct > 0 else np.nan}


def bar_triggers(rv: dict | None, px: dict, th: dict) -> list[str]:
    trig = []
    if rv and (rv["slot_rvol"] >= th.get("rvol", 3) or (rv["cum_rvol"] == rv["cum_rvol"]
                                                         and rv["cum_rvol"] >= th.get("rvol", 3) * 0.75)):
        trig.append("volume_spike")
    if abs(px["z_3bar"]) >= th.get("price_z", 3) or abs(px["day_move_pct"]) >= th.get("day_move_pct", 4):
        trig.append("price_move")
    return trig
