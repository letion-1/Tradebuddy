"""Simulated portfolio and signal evaluation. Nothing here touches a real broker."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .db import DB

START_CASH = 100_000.0
HORIZONS = {"15m": timedelta(minutes=15), "1h": timedelta(hours=1), "1d": timedelta(days=1)}


def round_trip_bps(costs: dict, market: str) -> float:
    c = costs.get(market, {})
    return c.get("fee_bps", 0) * 2 + c.get("spread_bps", 0) + c.get("slippage_bps", 0) * 2


def _account(db: DB) -> dict:
    acc = db.one("SELECT * FROM paper_account WHERE id=1")
    if not acc:
        db.execute("INSERT INTO paper_account(id, cash, start_cash) VALUES(1,?,?)", (START_CASH, START_CASH))
        acc = {"cash": START_CASH, "start_cash": START_CASH}
    return acc


def place_order(db: DB, costs: dict, *, instrument_key: str, side: str, qty: float,
                ref_price: float | None = None, alert_id: int | None = None, note: str | None = None) -> dict:
    """Fill at last price, worse by half the spread plus slippage, then pay the fee.
    Optional execution delay is modelled by using the price stored at scan time (it is already stale)."""
    side = side.lower()
    if side not in ("buy", "sell") or qty <= 0:
        raise ValueError("side must be buy/sell and qty > 0")
    market, symbol = instrument_key.split(":", 1)
    px = ref_price or db.get_price(instrument_key)
    if not px:
        raise ValueError(f"No price yet for {instrument_key}; wait for the next scan")
    c = costs.get(market, {})
    adverse = (c.get("spread_bps", 0) / 2 + c.get("slippage_bps", 0)) / 10_000
    fill = px * (1 + adverse) if side == "buy" else px * (1 - adverse)
    fees = fill * qty * c.get("fee_bps", 0) / 10_000
    acc = _account(db)
    cash = acc["cash"] - fill * qty - fees if side == "buy" else acc["cash"] + fill * qty - fees
    db.execute("UPDATE paper_account SET cash=? WHERE id=1", (cash,))
    cur = db.execute("INSERT INTO paper_orders(instrument_key, market, symbol, side, qty, ref_price, fill_price, fees,"
                     " created_at, alert_id, note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (instrument_key, market, symbol, side, qty, px, fill, fees,
                      datetime.now(timezone.utc).isoformat(), alert_id, note))
    return {"id": cur.lastrowid, "fill_price": fill, "fees": fees, "cash": cash}


def positions(db: DB) -> list[dict]:
    rows = db.query("SELECT instrument_key, market, symbol,"
                    " SUM(CASE WHEN side='buy' THEN qty ELSE -qty END) AS qty,"
                    " SUM(CASE WHEN side='buy' THEN qty*fill_price ELSE -qty*fill_price END) AS cost,"
                    " SUM(fees) AS fees FROM paper_orders GROUP BY instrument_key")
    out = []
    for r in rows:
        if abs(r["qty"]) < 1e-12:
            continue
        last = db.get_price(r["instrument_key"])
        avg = r["cost"] / r["qty"]
        value = (last or avg) * r["qty"]
        out.append({**r, "avg_price": avg, "last": last, "value": value,
                    "unrealized": value - r["cost"]})
    return out


def summary(db: DB) -> dict:
    acc = _account(db)
    pos = positions(db)
    equity = acc["cash"] + sum(p["value"] for p in pos)
    return {"cash": acc["cash"], "equity": equity, "start_cash": acc["start_cash"],
            "return_pct": (equity / acc["start_cash"] - 1) * 100, "positions": pos,
            "fees_paid": sum((o["fees"] or 0) for o in db.query("SELECT fees FROM paper_orders"))}


def snapshot_equity(db: DB) -> None:
    s = summary(db)
    db.execute("INSERT OR REPLACE INTO equity_curve(ts, equity) VALUES(?,?)",
               (datetime.now(timezone.utc).replace(second=0, microsecond=0).isoformat(), s["equity"]))


# ---------------------------------------------------------------- signal evaluation
def evaluate_alerts(db: DB, costs: dict, price_at) -> int:
    """For each alert, record the move after 15m / 1h / 1d in the alert's direction, minus round-trip costs.
    price_at(key, iso_time) -> price at or just after that time, or None if not yet available."""
    now = datetime.now(timezone.utc)
    n = 0
    for a in db.query("SELECT id, instrument_key, market, detected_at, price, metrics FROM alerts"
                      " WHERE detected_at > ?", ((now - timedelta(days=3)).isoformat(),)):
        if not a["price"]:
            continue
        direction = 1 if (a["metrics"] or {}).get("day_move_pct", 0) >= 0 else -1
        for h, delta in HORIZONS.items():
            t = datetime.fromisoformat(a["detected_at"]) + delta
            if t > now or db.one("SELECT 1 FROM alert_outcomes WHERE alert_id=? AND horizon=?", (a["id"], h)):
                continue
            px = price_at(a["instrument_key"], t.isoformat())
            if not px:
                continue
            ret = direction * (px / a["price"] - 1) * 100
            db.execute("INSERT INTO alert_outcomes VALUES(?,?,?,?,?)",
                       (a["id"], h, ret, ret - round_trip_bps(costs, a["market"]) / 100, now.isoformat()))
            n += 1
    return n


def signal_stats(db: DB) -> list[dict]:
    """Does following the alert direction pay after costs? Grouped by market, trigger set and horizon."""
    return db.query(
        "SELECT a.market, a.kind, o.horizon, COUNT(*) AS n,"
        " AVG(o.ret_after_cost_pct) AS avg_after_cost_pct,"
        " AVG(CASE WHEN o.ret_after_cost_pct > 0 THEN 1.0 ELSE 0 END) AS hit_rate"
        " FROM alert_outcomes o JOIN alerts a ON a.id = o.alert_id"
        " GROUP BY a.market, a.kind, o.horizon ORDER BY a.market, n DESC")
