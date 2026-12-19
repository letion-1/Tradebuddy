"""Yahoo Finance via yfinance. Free, unofficial, personal use only, delayed for many venues.

Used for: stocks/ETFs (default), futures (continuous front month), options chains,
and as a forex fallback when no OANDA key is set.
"""
from __future__ import annotations

from typing import Any

import pandas as pd

from ..models import Instrument
from .base import Source, finalize

DELAY = {"stocks": 0, "futures": 10, "forex": 0, "options": 15}
VOLUME_NOTE = {
    "stocks": "Consolidated volume as reported by Yahoo",
    "futures": "Continuous front-month contract volume (Yahoo)",
    "forex": "Yahoo reports no real FX volume",
    "options": "Delayed option chain snapshot",
}


def _yf():
    import yfinance as yf  # imported lazily so tests run without network
    return yf


class YahooSource(Source):
    name = "yfinance"

    def bars(self, inst: Instrument, interval_min: int = 5, days: int = 20) -> pd.DataFrame:
        symbol = inst.extra.get("yahoo", inst.symbol)
        days = min(days, 59)  # Yahoo keeps ~60 days of 5m bars
        raw = _yf().Ticker(symbol).history(period=f"{days}d", interval=f"{interval_min}m",
                                           auto_adjust=False, prepost=False)
        if raw.empty:
            raise RuntimeError(f"Yahoo returned no bars for {symbol}")
        raw = raw.rename(columns=str.lower)
        tz = str(raw.index.tz) if raw.index.tz else "UTC"
        return finalize(raw, tz, DELAY.get(inst.market, 15), VOLUME_NOTE.get(inst.market, ""))

    def snapshot(self, inst: Instrument) -> dict[str, Any]:
        if inst.market != "options":
            return {}
        t = _yf().Ticker(inst.symbol)
        expiries = list(t.options)[: int(inst.extra.get("expiries", 3))]
        frames = []
        for exp in expiries:
            ch = t.option_chain(exp)
            for side, df in (("call", ch.calls), ("put", ch.puts)):
                df = df.copy()
                df["side"], df["expiry"] = side, exp
                frames.append(df)
        chain = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        hist = t.history(period="5d", interval="1d")
        spot = float(hist["Close"].iloc[-1]) if not hist.empty else None
        return {"chain": chain, "spot": spot}
