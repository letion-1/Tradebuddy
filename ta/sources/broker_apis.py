"""Free keyed APIs: OANDA practice (forex) and Alpaca IEX (stocks)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

from ..config import env
from ..models import Instrument
from .base import Source, finalize
from .yahoo import YahooSource


class OandaSource(Source):
    """Forex candles from an OANDA practice account. Volume = OANDA tick count, not global FX volume."""
    name = "oanda"
    URL = "https://api-fxpractice.oanda.com/v3/instruments/{sym}/candles"

    def __init__(self):
        self.token = env("OANDA_TOKEN")
        self.fallback = YahooSource()

    def bars(self, inst: Instrument, interval_min: int = 5, days: int = 20) -> pd.DataFrame:
        if not self.token:
            return self.fallback.bars(inst, interval_min, days)
        count = min(5000, days * 24 * 60 // interval_min)
        r = requests.get(self.URL.format(sym=inst.symbol), timeout=20,
                         headers={"Authorization": f"Bearer {self.token}"},
                         params={"granularity": f"M{interval_min}", "count": count, "price": "M"})
        r.raise_for_status()
        rows = [{
            "ts": c["time"], "open": c["mid"]["o"], "high": c["mid"]["h"],
            "low": c["mid"]["l"], "close": c["mid"]["c"], "volume": c["volume"],
        } for c in r.json()["candles"]]
        df = pd.DataFrame(rows)
        df.index = pd.to_datetime(df.pop("ts"), utc=True)
        return finalize(df, "UTC", 0, "OANDA tick count only, not global FX volume")


class AlpacaSource(Source):
    """Real-time US stock bars from Alpaca's free IEX feed. IEX is a small slice of total volume,
    so relative volume is compared IEX-to-IEX and stays meaningful."""
    name = "alpaca"
    URL = "https://data.alpaca.markets/v2/stocks/{sym}/bars"

    def __init__(self):
        self.key, self.secret = env("ALPACA_KEY_ID"), env("ALPACA_SECRET")
        self.fallback = YahooSource()

    def bars(self, inst: Instrument, interval_min: int = 5, days: int = 20) -> pd.DataFrame:
        if not (self.key and self.secret) or "." in inst.symbol:  # non-US tickers -> Yahoo
            return self.fallback.bars(inst, interval_min, days)
        start = (datetime.now(timezone.utc) - timedelta(days=days * 1.5)).isoformat()
        params = {"timeframe": f"{interval_min}Min", "start": start, "feed": "iex", "limit": 10000}
        headers = {"APCA-API-KEY-ID": self.key, "APCA-API-SECRET-KEY": self.secret}
        rows: list[dict] = []
        while True:
            r = requests.get(self.URL.format(sym=inst.symbol), params=params, headers=headers, timeout=20)
            r.raise_for_status()
            j = r.json()
            rows += j.get("bars") or []
            if not j.get("next_page_token"):
                break
            params["page_token"] = j["next_page_token"]
        if not rows:
            raise RuntimeError(f"Alpaca returned no bars for {inst.symbol}")
        df = pd.DataFrame(rows).rename(columns={"t": "ts", "o": "open", "h": "high", "l": "low",
                                                 "c": "close", "v": "volume"})
        df.index = pd.DatetimeIndex(pd.to_datetime(df.pop("ts"), utc=True)).tz_convert("America/New_York")
        df = df.between_time("09:30", "15:59")
        return finalize(df, "America/New_York", 0, "IEX venue volume only (free feed)")
