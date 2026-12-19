"""Crypto via ccxt public endpoints (no key). One exchange's activity, not the whole market."""
from __future__ import annotations

import time
from functools import lru_cache
from typing import Any

import pandas as pd

from ..models import Instrument
from .base import Source, finalize


@lru_cache(maxsize=8)
def _exchange(name: str):
    import ccxt
    ex = getattr(ccxt, name)({"enableRateLimit": True})
    ex.load_markets()
    return ex


class CcxtSource(Source):
    name = "ccxt"

    def __init__(self, spot: str = "binance", perp: str = "binanceusdm"):
        self.spot_name, self.perp_name = spot, perp

    def bars(self, inst: Instrument, interval_min: int = 5, days: int = 20) -> pd.DataFrame:
        ex = _exchange(inst.extra.get("exchange", self.spot_name))
        tf = f"{interval_min}m"
        since = ex.milliseconds() - days * 86_400_000
        rows: list[list] = []
        while True:
            batch = ex.fetch_ohlcv(inst.symbol, tf, since=since, limit=1000)
            if not batch:
                break
            rows += batch
            since = batch[-1][0] + interval_min * 60_000
            if len(batch) < 1000 or since > ex.milliseconds():
                break
            time.sleep(ex.rateLimit / 1000)
        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        df.index = pd.to_datetime(df.pop("ts"), unit="ms", utc=True)
        df["volume"] = df["volume"] * df["close"]  # base units -> quote notional
        return finalize(df, "UTC", 0, f"{ex.id} spot volume only (quote notional)")

    def snapshot(self, inst: Instrument) -> dict[str, Any]:
        out: dict[str, Any] = {"exchange": inst.extra.get("exchange", self.spot_name)}
        ex = _exchange(out["exchange"])
        try:
            trades = ex.fetch_trades(inst.symbol, limit=1000)
            out["trades"] = [{"ts": t["timestamp"], "side": t["side"], "usd": t["cost"] or t["amount"] * t["price"]}
                             for t in trades]
        except Exception as e:  # noqa: BLE001
            out["trades_error"] = str(e)

        perp_symbol = inst.extra.get("perp")
        if perp_symbol:
            perp = _exchange(inst.extra.get("perp_exchange", self.perp_name))
            try:
                out["funding"] = float(perp.fetch_funding_rate(perp_symbol)["fundingRate"])
            except Exception as e:  # noqa: BLE001
                out["funding_error"] = str(e)
            try:
                hist = perp.fetch_open_interest_history(perp_symbol, "1h", limit=30)
                out["oi"] = [(h["timestamp"], float(h.get("openInterestValue") or h.get("openInterestAmount") or 0))
                             for h in hist]
            except Exception as e:  # noqa: BLE001
                out["oi_error"] = str(e)
        return out
