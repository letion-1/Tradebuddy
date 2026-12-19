"""Watchlist key -> MT5 symbol, from config/live.yaml. Shared by live trading and the MT5 price source."""
from __future__ import annotations


def mt5_symbol(cfg: dict, instrument_key: str) -> str | None:
    market, sym = instrument_key.split(":", 1)
    if market == "options":
        return None
    mapped = (cfg.get("symbols") or {}).get(instrument_key)
    if not mapped and market == "forex":
        mapped = sym.replace("_", "").replace("/", "")
    return f"{mapped}{cfg.get('symbol_suffix') or ''}" if mapped else None
