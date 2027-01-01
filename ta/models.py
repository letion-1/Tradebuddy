"""Shared data types."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Instrument:
    symbol: str             # symbol as the source expects it, e.g. "BTC/USDT", "AAPL", "EUR_USD", "ES=F"
    market: str             # crypto | stocks | forex | futures | options
    source: str             # adapter name
    label: str = ""         # display name
    extra: dict[str, Any] = field(default_factory=dict)
    mt5_name: str = ""      # what MetaTrader calls it, e.g. "XAUUSD" for gold ("" when it has no MT5 symbol)

    @property
    def key(self) -> str:
        return f"{self.market}:{self.symbol}"

    @property
    def title(self) -> str:
        """The name to show people: "Gold (XAUUSD)", or just "EURUSD" where MetaTrader's name says it all."""
        name = self.label or self.symbol
        if not self.mt5_name:
            return name
        same = "".join(c for c in name if c.isalnum()).upper() == self.mt5_name.upper()
        return self.mt5_name if same else f"{name} ({self.mt5_name})"


TITLES: dict[str, str] = {}      # instrument key -> title, filled when the watchlist is loaded


def title_of(key: str) -> str:
    """Display name for code that only has the key."""
    return TITLES.get(key) or key.split(":", 1)[-1]


@dataclass
class Evidence:
    text: str
    source: str
    timestamp: str | None = None
    url: str | None = None


@dataclass
class Anomaly:
    instrument: Instrument
    kind: str                       # volume_spike, price_move, funding_extreme, oi_jump, options_unusual, large_trades, ...
    detected_at: datetime
    metrics: dict[str, float]
    headline: str
    data_delay_min: int = 0
    data_note: str = ""


@dataclass
class Alert:
    instrument_key: str
    market: str
    symbol: str
    kind: str
    headline: str
    summary: str
    score: float
    detected_at: str
    price: float | None
    metrics: dict[str, float]
    evidence: list[Evidence]
    conflicts: list[Evidence]
    data_delay_min: int
    data_note: str
    id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d
