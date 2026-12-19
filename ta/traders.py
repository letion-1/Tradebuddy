"""Trader tracking. Calls are logged with a timestamp and a reference price, then scored
after their horizon with costs deducted. Rankings are kept separately per market and strategy.

These are TRACKED CALLS from public posts, not verified account returns."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import numpy as np

from .db import DB

MIN_SAMPLE = 20
LABEL = "Tracked calls, not verified account returns"


def add_call(db: DB, *, trader: str, market: str, strategy: str, symbol: str, direction: str,
             ref_price: float, horizon_hours: float, called_at: str | None = None, stop: float | None = None,
             target: float | None = None, source_url: str | None = None, note: str | None = None) -> int:
    direction = direction.lower()
    if direction not in ("long", "short"):
        raise ValueError("direction must be long or short")
    called_at = called_at or datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT INTO trader_calls(trader, market, strategy, symbol, instrument_key, direction, called_at, ref_price,"
        " horizon_hours, stop, target, source_url, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (trader, market, strategy, symbol, f"{market}:{symbol}", direction, called_at, ref_price,
         horizon_hours, stop, target, source_url, note))
    return cur.lastrowid


def close_due_calls(db: DB, price_of, cost_bps: dict[str, float], path_of=None) -> int:
    """Score every open call whose horizon has passed. price_of(key) -> latest price.
    path_of(key, start_iso) -> list of prices since the call, for worst drawdown (optional)."""
    now = datetime.now(timezone.utc)
    n = 0
    for c in db.query("SELECT * FROM trader_calls WHERE status='open'"):
        due = datetime.fromisoformat(c["called_at"]) + timedelta(hours=c["horizon_hours"])
        if due > now:
            continue
        px = price_of(c["instrument_key"])
        if px is None:
            continue
        sign = 1 if c["direction"] == "long" else -1
        exit_px, reason = px, "horizon"
        path = path_of(c["instrument_key"], c["called_at"]) if path_of else None
        mae = 0.0
        if path:
            arr = np.array(path, dtype=float)
            excursions = sign * (arr / c["ref_price"] - 1) * 100
            mae = float(min(0.0, excursions.min()))
            # honour stop / target if price touched them first
            for p in arr:
                if c["stop"] and ((sign > 0 and p <= c["stop"]) or (sign < 0 and p >= c["stop"])):
                    exit_px, reason = c["stop"], "stop"
                    break
                if c["target"] and ((sign > 0 and p >= c["target"]) or (sign < 0 and p <= c["target"])):
                    exit_px, reason = c["target"], "target"
                    break
        ret = sign * (exit_px / c["ref_price"] - 1) * 100
        cost = cost_bps.get(c["market"], 10) / 100
        db.execute("UPDATE trader_calls SET status=?, exit_price=?, ret_pct=?, ret_after_cost_pct=?,"
                   " max_adverse_pct=?, closed_at=? WHERE id=?",
                   (f"closed:{reason}", exit_px, ret, ret - cost, mae, now.isoformat(), c["id"]))
        n += 1
    return n


def _wilson_lower(wins: int, n: int, z: float = 1.64) -> float:
    if n == 0:
        return 0.0
    p = wins / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - margin) / denom


def leaderboard(db: DB, market: str | None = None, strategy: str | None = None) -> list[dict]:
    sql = "SELECT * FROM trader_calls WHERE status LIKE 'closed%'"
    params: list = []
    if market:
        sql += " AND market=?"
        params.append(market)
    if strategy:
        sql += " AND strategy=?"
        params.append(strategy)
    rows = db.query(sql + " ORDER BY closed_at", params)
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["trader"], r["market"], r["strategy"]), []).append(r)

    out = []
    for (trader, mkt, strat), calls in groups.items():
        rets = np.array([c["ret_after_cost_pct"] for c in calls])
        wins = int((rets > 0).sum())
        equity = np.cumsum(rets)
        drawdown = float((equity - np.maximum.accumulate(np.r_[0, equity])[1:]).min()) if len(rets) else 0.0
        out.append({
            "trader": trader, "market": mkt, "strategy": strat, "calls": len(calls),
            "hit_rate": wins / len(calls), "hit_rate_lower": _wilson_lower(wins, len(calls)),
            "avg_ret_after_cost_pct": float(rets.mean()), "total_ret_after_cost_pct": float(rets.sum()),
            "worst_call_pct": float(rets.min()), "max_drawdown_pct": drawdown,
            "avg_adverse_pct": float(np.mean([c["max_adverse_pct"] or 0 for c in calls])),
            "sufficient_sample": len(calls) >= MIN_SAMPLE, "label": LABEL,
        })
    # rank on the conservative hit-rate bound, then average return
    out.sort(key=lambda r: (r["sufficient_sample"], r["hit_rate_lower"], r["avg_ret_after_cost_pct"]), reverse=True)
    return out


def quality(db: DB, trader: str, market: str, strategy: str) -> float:
    """0..1 weight for this trader in this market/strategy only. Unproven = 0.25."""
    for r in leaderboard(db, market, strategy):
        if r["trader"] == trader:
            if not r["sufficient_sample"]:
                return 0.25
            return max(0.0, min(1.0, (r["hit_rate_lower"] - 0.4) / 0.3)) * (1 if r["avg_ret_after_cost_pct"] > 0 else 0.3)
    return 0.25


def recent_calls_on(db: DB, instrument_key: str, before_iso: str, hours: int = 48) -> list[dict]:
    since = (datetime.fromisoformat(before_iso) - timedelta(hours=hours)).isoformat()
    return db.query("SELECT * FROM trader_calls WHERE instrument_key=? AND called_at BETWEEN ? AND ?"
                    " ORDER BY called_at DESC", (instrument_key, since, before_iso))
