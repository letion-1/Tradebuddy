"""Real-time bars from the MetaTrader 5 terminal: the same prices you trade on at your broker.

Used for every watchlist instrument that has an MT5 symbol (config/live.yaml) when use_mt5_prices is on.
If MT5 is not installed, not running, or lacks the symbol, the instrument's normal source is used instead,
and after a failure MT5 is not retried for a few minutes so scans stay fast.
"""
from __future__ import annotations

import logging
import time

import pandas as pd

from ..models import Instrument
from .base import Source, finalize

log = logging.getLogger("mt5-source")
RETRY_AFTER_S = 300


class MT5Source(Source):
    name = "mt5"

    def __init__(self, broker=None, fallback_offset_h: float | None = None):
        self._broker = broker
        self.fallback_offset_h = fallback_offset_h
        self.down_until = 0.0
        self.last_error: str | None = None
        self.fell_back: dict[str, str] = {}      # instrument key -> why it used the fallback source

    @property
    def broker(self):
        if self._broker is None:
            from ..live.mt5_broker import shared_broker
            self._broker = shared_broker()
        return self._broker

    def _fallback(self, inst: Instrument):
        from . import get_source
        return get_source(inst.extra.get("fallback_source") or "yfinance")

    def bars(self, inst: Instrument, interval_min: int = 5, days: int = 20) -> pd.DataFrame:
        sym = inst.extra.get("mt5")
        why = None
        if not sym:
            why = "no MT5 symbol"
        elif time.time() < self.down_until:
            why = self.last_error or "MT5 unavailable"
        else:
            try:
                rows, real = self.broker.rates(sym, interval_min, days * 24 * 60 // interval_min,
                                               self.fallback_offset_h)
                df = pd.DataFrame(rows)
                df.index = pd.to_datetime(df.pop("ts"), unit="s", utc=True)
                self.fell_back.pop(inst.key, None)
                self.last_error = None
                return finalize(df, "UTC", 0, "Broker exchange volume (MT5)" if real
                                else f"MT5 tick count at your broker ({sym}), not exchange volume")
            except Exception as e:  # noqa: BLE001  (ImportError on Linux, BrokerError, anything from MT5)
                why = str(e)
                if "not found" not in why:   # terminal-wide problem: pause MT5 for a while
                    self.down_until = time.time() + RETRY_AFTER_S
                    self.last_error = why
                    log.warning("MT5 prices unavailable, using fallback sources: %s", why)
        self.fell_back[inst.key] = why
        df = self._fallback(inst).bars(inst, interval_min, days)
        note = df.attrs.get("volume_note", "")
        df.attrs["volume_note"] = f"{note} (MT5 prices unavailable: {why[:80]})".strip()
        return df

    def snapshot(self, inst: Instrument):
        return self._fallback(inst).snapshot(inst)
