"""Source interface. Every adapter returns OHLCV bars with a tz-aware index.

bars(): DataFrame[open, high, low, close, volume], ascending, index tz-aware.
         df.attrs["tz"]          timezone used for "time of day" comparisons
         df.attrs["delay_min"]   how stale the data is
         df.attrs["volume_note"] what the volume number actually represents
snapshot(): market-specific extras (funding, open interest, option chains ...)
"""
from __future__ import annotations

from typing import Any

import pandas as pd

from ..models import Instrument


class Source:
    name = "base"

    def bars(self, inst: Instrument, interval_min: int = 5, days: int = 20) -> pd.DataFrame:
        raise NotImplementedError

    def snapshot(self, inst: Instrument) -> dict[str, Any]:
        return {}


def finalize(df: pd.DataFrame, tz: str, delay_min: int, volume_note: str) -> pd.DataFrame:
    df = df[["open", "high", "low", "close", "volume"]].astype(float).sort_index()
    df = df[~df.index.duplicated(keep="last")]
    df.attrs.update(tz=tz, delay_min=delay_min, volume_note=volume_note)
    return df
