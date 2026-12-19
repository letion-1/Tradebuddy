"""Volume and price detectors that work on any OHLCV series."""
from __future__ import annotations

import numpy as np
import pandas as pd


def time_of_day_rvol(df: pd.DataFrame, baseline_days: int = 20, min_days: int = 5) -> dict[str, float] | None:
    """Compare the latest bar (and today's running total) with the same time of day on prior days.

    slot_rvol: latest bar volume / median volume of that same 5-min slot on previous days
    cum_rvol:  today's volume so far / median volume by this time on previous days
    """
    if df.empty or df["volume"].sum() <= 0:
        return None
    local = df.index.tz_convert(df.attrs.get("tz", "UTC"))
    slot = local.hour * 60 + local.minute
    day = pd.Index(local.date)
    vol = df["volume"].to_numpy()
    last_day, last_slot = day[-1], slot[-1]

    prior = day != last_day
    same_slot = vol[prior & (slot == last_slot)][-baseline_days:]
    if len(same_slot) < min_days or np.median(same_slot) <= 0:
        return None
    slot_rvol = vol[-1] / np.median(same_slot)

    upto = pd.Series(vol, index=day)[slot <= last_slot]
    by_day = upto.groupby(level=0).sum()
    hist = by_day.drop(last_day, errors="ignore").iloc[-baseline_days:]
    cum_rvol = float(by_day.get(last_day, 0) / np.median(hist)) if len(hist) >= min_days and np.median(hist) > 0 else np.nan

    return {"slot_rvol": float(slot_rvol), "cum_rvol": cum_rvol,
            "last_volume": float(vol[-1]), "baseline_volume": float(np.median(same_slot))}


def price_stats(df: pd.DataFrame, market: str) -> dict[str, float]:
    close = df["close"]
    rets = np.log(close).diff().dropna()
    sd = rets.iloc[-500:-3].std()
    z1 = rets.iloc[-1] / sd if sd > 0 else 0.0
    z3 = rets.iloc[-3:].sum() / (sd * np.sqrt(3)) if sd > 0 else 0.0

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
