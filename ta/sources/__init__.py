from __future__ import annotations

from functools import lru_cache

from .base import Source


@lru_cache(maxsize=None)
def get_source(name: str) -> Source:
    if name == "demo":
        from .demo import DemoSource
        return DemoSource()
    if name == "ccxt":
        from .crypto import CcxtSource
        return CcxtSource()
    if name == "yfinance":
        from .yahoo import YahooSource
        return YahooSource()
    if name == "oanda":
        from .broker_apis import OandaSource
        return OandaSource()
    if name == "alpaca":
        from .broker_apis import AlpacaSource
        return AlpacaSource()
    if name == "mt5":
        from ..live.trader import load_live_config
        from .mt5 import MT5Source
        off = load_live_config().get("mt5_server_utc_offset_hours")
        return MT5Source(fallback_offset_h=None if off in (None, "auto") else float(off))
    raise ValueError(f"Unknown source: {name}")
