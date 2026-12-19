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
    raise ValueError(f"Unknown source: {name}")
