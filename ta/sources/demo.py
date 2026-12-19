"""Synthetic data so the whole system runs with no keys and no network (TA_DEMO=1).
Some symbols get an injected spike in the latest bars so alerts appear."""
from __future__ import annotations

import hashlib
from typing import Any

import numpy as np
import pandas as pd

from ..models import Instrument
from .base import Source, finalize

BASE_PRICE = {"crypto": 60000.0, "stocks": 180.0, "forex": 1.08, "futures": 5200.0, "options": 450.0}


def _seed(s: str) -> int:
    return int(hashlib.md5(s.encode()).hexdigest()[:8], 16)


class DemoSource(Source):
    name = "demo"

    def __init__(self, spike_every: int = 2):
        self.spike_every = spike_every

    def _spiked(self, inst: Instrument) -> bool:
        return _seed(inst.symbol) % self.spike_every == 0

    def bars(self, inst: Instrument, interval_min: int = 5, days: int = 20) -> pd.DataFrame:
        rng = np.random.default_rng(_seed(inst.key))
        end = pd.Timestamp.now(tz="UTC").floor(f"{interval_min}min")
        idx = pd.date_range(end=end, periods=days * 24 * 60 // interval_min, freq=f"{interval_min}min")
        n = len(idx)
        vol_scale = 0.002 if inst.market != "forex" else 0.0003
        rets = rng.normal(0, vol_scale, n)
        hour = idx.hour.values + idx.minute.values / 60
        intraday = 1 + 0.8 * np.exp(-((hour - 14.5) ** 2) / 4)          # busier mid-session
        volume = rng.lognormal(10, 0.35, n) * intraday
        if self._spiked(inst):                                            # inject a move
            rets[-3:] += vol_scale * 4
            volume[-3:] *= 5
        close = BASE_PRICE.get(inst.market, 100.0) * np.exp(np.cumsum(rets))
        open_ = np.r_[close[0], close[:-1]]
        spread = np.abs(rng.normal(0, vol_scale / 2, n)) * close
        df = pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + spread,
                           "low": np.minimum(open_, close) - spread, "close": close,
                           "volume": volume}, index=idx)
        return finalize(df, "UTC", 0, "Synthetic demo data")

    def snapshot(self, inst: Instrument) -> dict[str, Any]:
        rng = np.random.default_rng(_seed(inst.key) + 1)
        spiked = self._spiked(inst)
        now_ms = int(pd.Timestamp.now(tz="UTC").timestamp() * 1000)
        if inst.market == "crypto":
            oi0 = 5e9
            oi = [(now_ms - (30 - i) * 3_600_000, oi0 * (1 + (0.12 if spiked and i > 25 else 0) + rng.normal(0, .005)))
                  for i in range(30)]
            trades = [{"ts": now_ms, "side": "buy", "usd": float(rng.lognormal(10, 1))} for _ in range(500)]
            if spiked:
                trades += [{"ts": now_ms, "side": "buy", "usd": 2.5e6}, {"ts": now_ms, "side": "buy", "usd": 1.4e6}]
            return {"exchange": "demo", "funding": 0.0009 if spiked else 0.0001, "oi": oi, "trades": trades}
        if inst.market == "options":
            spot = 450.0
            rows = []
            for exp in ("2026-12-26", "2027-01-16"):
                for k in np.arange(spot * 0.9, spot * 1.1, 5):
                    for side in ("call", "put"):
                        oi = int(rng.integers(500, 20000))
                        vol = int(oi * rng.uniform(0.05, 0.6))
                        rows.append({"contractSymbol": f"{inst.symbol}{exp}{side[0].upper()}{int(k)}",
                                     "strike": float(k), "side": side, "expiry": exp, "volume": vol,
                                     "openInterest": oi, "impliedVolatility": 0.2 + abs(k - spot) / spot,
                                     "lastPrice": 3.0, "bid": 2.9, "ask": 3.1})
            if spiked:
                rows.append({"contractSymbol": f"{inst.symbol}261226C470", "strike": 470.0, "side": "call",
                             "expiry": "2026-12-26", "volume": 42000, "openInterest": 3100,
                             "impliedVolatility": 0.41, "lastPrice": 1.2, "bid": 1.15, "ask": 1.25})
            return {"chain": pd.DataFrame(rows), "spot": spot}
        return {}
