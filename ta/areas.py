"""Watch an area you marked on the chart: its highest price (the peak) and its lowest price (the low).

It is saved as an entry in My strategies and checked after every scan, using finished 5-minute candles:
  peak     price comes back to the peak (within a tenth of the area's height)
  drop     after that, a candle closes below the halfway price between peak and low
  broke    or instead, a candle closes above the peak by more than a tenth of the area's height
After a drop or a break, price has to be below halfway before the next visit to the peak counts.

This is a heads-up, not a trade signal. In our own test a repeated peak turned price back about as often as
chance (see patterns.py). Nothing here places orders. With "suggest a trade" on, a visit to the peak also makes
a normal MT5 proposal (LiveTrader.propose_from_area), which waits for Approve and keeps every limit in live.yaml.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

import pandas as pd

from .db import DB
from .models import title_of

EDGE = 0.1              # how close counts as "at the peak", as a share of the area's height
STOP = 0.25             # a suggested sell has its stop this far above the peak, same measure
BAR = pd.Timedelta(minutes=5)
SCHEMA = """CREATE TABLE IF NOT EXISTS area_watch (
    strategy_id INTEGER PRIMARY KEY, state TEXT,   -- NULL until the first check | waiting | at_peak | broke
    seen TEXT                                      -- end of the last candle looked at
)"""


def levels(area: dict) -> dict:
    hi, lo = area["high"], area["low"]
    edge = (hi - lo) * EDGE
    return {"near": hi - edge, "above": hi + edge, "half": (hi + lo) / 2,
            "stop": hi + (hi - lo) * STOP}


def clean(area: dict) -> dict:
    try:
        hi, lo = float(area["high"]), float(area["low"])
        out = {"high": hi, "low": lo, "from": int(area["from"]), "to": int(area["to"])}
    except (KeyError, TypeError, ValueError):
        raise ValueError("The marked area needs a peak price and a low price") from None
    if not (math.isfinite(hi) and math.isfinite(lo) and lo > 0 and hi > lo):
        raise ValueError("The peak price must be higher than the low price, and both above zero")
    return out


def describe(area: dict, trade: bool = False) -> str:
    lv = levels(area)
    return (f"Tells you when price comes back to the peak near {area['high']:.6g}, then when it drops below "
            f"{lv['half']:.6g} (halfway to the low of {area['low']:.6g}) or breaks above {lv['above']:.6g}. "
            + (f"At the peak it also suggests a sell on MT5 (stop {lv['stop']:.6g}, target {lv['half']:.6g}), which only "
               "happens if you press Approve." if trade else "A heads-up only: it never trades."))


def reset(db: DB, sid: int) -> None:
    """Start watching from now. Called when an area is saved, changed or switched on."""
    db.execute(SCHEMA)
    db.execute("INSERT OR REPLACE INTO area_watch VALUES(?, NULL, ?)", (sid, datetime.now(timezone.utc).isoformat()))


def forget(db: DB, sid: int) -> None:
    db.execute(SCHEMA)
    db.execute("DELETE FROM area_watch WHERE strategy_id=?", (sid,))


def states(db: DB) -> dict[int, str | None]:
    db.execute(SCHEMA)
    return {r["strategy_id"]: r["state"] for r in db.query("SELECT * FROM area_watch")}


def walk(area: dict, df: pd.DataFrame, state: str) -> tuple[str, list[tuple[str, pd.Timestamp]]]:
    """Follow finished candles one by one. Returns the new state and the events, each with its candle's start."""
    lv, events = levels(area), []
    for ts, high, close in zip(df.index, df["high"], df["close"]):
        if state == "waiting" and high >= lv["near"]:
            state = "at_peak"
            events.append(("peak", ts))
        if state == "at_peak" and close > lv["above"]:
            state = "broke"
            events.append(("broke", ts))
        elif close < lv["half"] and state != "waiting":
            if state == "at_peak":
                events.append(("drop", ts))
            state = "waiting"
    return state, events


def check(db: DB, sid: int, area: dict, raw: pd.DataFrame) -> list[tuple[str, pd.Timestamp]]:
    """New events since the last check."""
    db.execute(SCHEMA)
    row = db.one("SELECT * FROM area_watch WHERE strategy_id=?", (sid,))
    if row is None:
        reset(db, sid)
        row = db.one("SELECT * FROM area_watch WHERE strategy_id=?", (sid,))
    delay = pd.Timedelta(minutes=int(raw.attrs.get("delay_min", 0) or 0))
    if raw.index[-1] + BAR + delay > pd.Timestamp.now(tz="UTC"):
        raw = raw.iloc[:-1]                     # the newest candle is still forming
    if raw.empty:
        return []
    ends = raw.index + BAR
    fresh = raw[ends > pd.Timestamp(row["seen"])]
    state = row["state"]
    if state is None:                           # where was price when they started watching?
        before = raw[ends <= pd.Timestamp(row["seen"])]
        close = float(before["close"].iloc[-1] if len(before) else raw["open"].iloc[0])
        lv = levels(area)
        state = "broke" if close > lv["above"] else "at_peak" if close >= lv["near"] else "waiting"
    state, events = walk(area, fresh, state)
    seen = max(pd.Timestamp(row["seen"]), ends[-1]).isoformat()
    db.execute("UPDATE area_watch SET state=?, seen=? WHERE strategy_id=?", (state, seen, sid))
    return events


def message(name: str, key: str, area: dict, event: str, ts: pd.Timestamp, price: float) -> str:
    sym, lv = title_of(key), levels(area)
    head = {"peak": f"👀 {sym} is back at the peak you marked ({area['high']:.6g}).",
            "drop": f"📉 {sym} went to the peak you marked ({area['high']:.6g}) and has now dropped below {lv['half']:.6g}.",
            "broke": f"📈 {sym} went through the peak you marked ({area['high']:.6g}) instead of dropping."}[event]
    nxt = {"peak": f"I'll tell you if it drops below {lv['half']:.6g} or breaks above {lv['above']:.6g}. It can go either way.",
           "drop": f"The low you marked is {area['low']:.6g}. I'll keep watching for the next time it comes back.",
           "broke": f"I'll start watching for the peak again once price falls below {lv['half']:.6g}."}[event]
    late = ""
    if pd.Timestamp.now(tz="UTC") - ts > pd.Timedelta(hours=1):
        late = f"\nThis happened at {ts.to_pydatetime().astimezone():%d %b %H:%M}. I only saw it now."
    return f"{head}\nPrice now: {price:.6g}.{late}\n{nxt}\nFrom \"{name}\" in My strategies. A heads-up, not an order."
