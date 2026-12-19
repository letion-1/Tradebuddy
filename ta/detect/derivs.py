"""Market-specific detectors: crypto perps, options chains, futures rollover."""
from __future__ import annotations

import calendar
from datetime import date, timedelta

import numpy as np
import pandas as pd


# ---------------------------------------------------------------- crypto
def crypto_metrics(snap: dict, th: dict) -> tuple[dict[str, float], list[str]]:
    m: dict[str, float] = {}
    trig: list[str] = []
    if "funding" in snap:
        m["funding_8h_pct"] = snap["funding"] * 100
        if abs(snap["funding"]) >= th.get("funding_abs", 0.0005):
            trig.append("funding_extreme")
    oi = snap.get("oi") or []
    if len(oi) >= 5:
        now, past = oi[-1][1], oi[-5][1]
        if past > 0:
            m["oi_change_4h_pct"] = (now / past - 1) * 100
            if abs(m["oi_change_4h_pct"]) >= th.get("oi_change_pct", 8):
                trig.append("oi_jump")
    trades = snap.get("trades") or []
    if trades:
        big = [t for t in trades if t["usd"] >= th.get("large_trade_usd", 1e6)]
        m["large_trades"] = float(len(big))
        m["large_trades_usd"] = float(sum(t["usd"] for t in big))
        buys = sum(t["usd"] for t in big if t["side"] == "buy")
        m["large_trades_buy_share"] = buys / m["large_trades_usd"] if big else np.nan
        if big:
            trig.append("large_trades")
    return m, trig


# ---------------------------------------------------------------- options
def options_metrics(snap: dict, th: dict, iv_history: list[float]) -> tuple[dict[str, float], list[str], list[dict]]:
    chain: pd.DataFrame = snap.get("chain")
    spot = snap.get("spot")
    if chain is None or chain.empty or not spot:
        return {}, [], []
    c = chain.fillna({"volume": 0, "openInterest": 0})
    c = c[c["volume"] > 0]
    m: dict[str, float] = {}
    trig: list[str] = []

    c = c.assign(vol_oi=c["volume"] / c["openInterest"].clip(lower=1))
    unusual = c[(c["vol_oi"] >= th.get("options_vol_oi", 3)) & (c["volume"] >= th.get("options_min_volume", 1000))]
    top = unusual.sort_values("volume", ascending=False).head(3)
    contracts = [{"contract": r.contractSymbol, "side": r.side, "strike": float(r.strike), "expiry": r.expiry,
                  "volume": int(r.volume), "open_interest": int(r.openInterest),
                  "iv": float(r.impliedVolatility)} for r in top.itertuples()]
    if contracts:
        trig.append("options_unusual")

    calls, puts = c[c.side == "call"]["volume"].sum(), c[c.side == "put"]["volume"].sum()
    m["put_call_volume"] = float(puts / calls) if calls else np.nan

    near = chain[chain["expiry"] == chain["expiry"].min()]
    if not near.empty:
        k = near.iloc[(near["strike"] - spot).abs().argsort()[:2]]
        m["atm_iv"] = float(k["impliedVolatility"].mean())
        if len(iv_history) >= 20:
            m["iv_percentile"] = float((np.array(iv_history) < m["atm_iv"]).mean() * 100)
            if m["iv_percentile"] >= 90:
                trig.append("iv_spike")
    return m, trig, contracts


# ---------------------------------------------------------------- futures
def _third_friday(y: int, mth: int) -> date:
    c = calendar.Calendar().itermonthdates(y, mth)
    fridays = [d for d in c if d.month == mth and d.weekday() == 4]
    return fridays[2]


def roll_window(rule: str | None, today: date | None = None) -> tuple[bool, str]:
    """Approximate front-month roll windows. Continuous contracts can jump or show
    volume shifts here that are rollover mechanics, not real buying or selling."""
    today = today or date.today()
    if rule == "quarterly":  # equity index: expiry 3rd Friday of Mar/Jun/Sep/Dec, volume rolls ~8 days earlier
        for mth in (3, 6, 9, 12):
            exp = _third_friday(today.year, mth)
            if exp - timedelta(days=10) <= today <= exp:
                return True, f"Within the quarterly roll window (expiry {exp})"
    elif rule == "monthly":  # crude: front month expires around the 20th; roll activity ~days 12-22
        if 12 <= today.day <= 22:
            return True, "Within the monthly crude roll window (approx. days 12-22)"
    elif rule == "bimonthly":  # gold: active months even; roll late in the prior odd month
        if today.month % 2 == 1 and today.day >= 20:
            return True, "Within the gold roll window (late odd month)"
    return False, ""
