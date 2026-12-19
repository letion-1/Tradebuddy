"""Replay the volume + price detector over history and check it on data it never saw.

Thresholds are chosen on the first 70% of the history, then judged only on the last 30%.
Returns are in the direction of the triggering move, after round-trip costs.

    python -m ta.backtest crypto BTC/USDT --days 30
    python -m ta.backtest stocks NVDA --days 59
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

from .config import load_settings
from .models import Instrument
from .paper import round_trip_bps
from .sources import get_source

HORIZON_BARS = {"15m": 3, "1h": 12, "4h": 48}


def features(df: pd.DataFrame, baseline_days: int = 20) -> pd.DataFrame:
    local = df.index.tz_convert(df.attrs.get("tz", "UTC"))
    f = pd.DataFrame(index=df.index)
    f["slot"] = local.hour * 60 + local.minute
    # same-slot median over previous days, never including the current bar
    f["base"] = (df["volume"].groupby(f["slot"].values)
                 .transform(lambda s: s.shift(1).rolling(baseline_days, min_periods=5).median()))
    f["rvol"] = df["volume"] / f["base"]
    r = np.log(df["close"]).diff()
    sd = r.shift(3).rolling(500, min_periods=200).std()
    f["z3"] = r.rolling(3).sum() / (sd * np.sqrt(3))
    for h, n in HORIZON_BARS.items():
        f[f"fwd_{h}"] = (df["close"].shift(-n) / df["close"] - 1) * 100
    return f.dropna(subset=["rvol", "z3"])


def evaluate(f: pd.DataFrame, rvol_th: float, z_th: float, cost_pct: float) -> dict:
    sig = f[(f["rvol"] >= rvol_th) & (f["z3"].abs() >= z_th)]
    # one signal per cluster: skip triggers within 12 bars of the previous one
    keep, last = [], None
    for ts in sig.index:
        if last is None or (ts - last) > pd.Timedelta(hours=1):
            keep.append(ts)
            last = ts
    sig = sig.loc[keep]
    out = {"signals": len(sig)}
    direction = np.sign(sig["z3"])
    for h in HORIZON_BARS:
        ret = (direction * sig[f"fwd_{h}"]).dropna() - cost_pct
        out[f"avg_{h}"] = float(ret.mean()) if len(ret) else np.nan
        out[f"hit_{h}"] = float((ret > 0).mean()) if len(ret) else np.nan
    return out


def walk_forward(df: pd.DataFrame, cost_pct: float, baseline_days: int = 20) -> dict:
    f = features(df, baseline_days)
    cut = int(len(f) * 0.7)
    train, test = f.iloc[:cut], f.iloc[cut:]
    best, best_key = None, None
    for rv in (2.0, 3.0, 4.0, 5.0):
        for z in (2.0, 3.0, 4.0):
            res = evaluate(train, rv, z, cost_pct)
            if res["signals"] < 10:
                continue
            score = res["avg_1h"]
            if best is None or (score == score and score > best):
                best, best_key = score, (rv, z)
    if best_key is None:
        return {"error": "Too few signals in the training period to pick thresholds"}
    return {"chosen_thresholds": {"rvol": best_key[0], "price_z": best_key[1]},
            "train": evaluate(train, *best_key, cost_pct),
            "unseen_test": evaluate(test, *best_key, cost_pct),
            "test_period": f"{test.index[0]} to {test.index[-1]}", "cost_round_trip_pct": cost_pct}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("market")
    ap.add_argument("symbol")
    ap.add_argument("--days", type=int, default=30)
    a = ap.parse_args()
    s = load_settings()
    match = next((i for i in s.instruments if i.market == a.market and i.symbol == a.symbol), None)
    inst = match or Instrument(a.symbol, a.market, "demo" if s.demo else
                               {"crypto": "ccxt", "forex": "oanda"}.get(a.market, "yfinance"))
    df = get_source(inst.source).bars(inst, 5, a.days)
    res = walk_forward(df, round_trip_bps(s.costs, a.market) / 100, s.baseline_days)
    import json
    print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
    main()
