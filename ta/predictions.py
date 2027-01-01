"""Your own price predictions, placed on the Charts page and scored when their time is up.

A prediction is a guess for practice: "up" or "down" by a set time, with an optional target price.
It never places a trade, not even a paper one.

How they are scored, always from the scanner's 5-minute bars:
  no target    right if the price at the due time is on the side you picked
  with target  right as soon as the price touches the target before the due time, otherwise wrong
If the market is closed at the due time, the first price after it reopens is used.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone

import pandas as pd

from .db import DB
from .models import title_of

log = logging.getLogger("predictions")

HORIZONS = {"1h": timedelta(hours=1), "4h": timedelta(hours=4), "1d": timedelta(days=1),
            "3d": timedelta(days=3), "1w": timedelta(days=7)}       # the scanner only holds ~3 weeks of bars
CANCEL_WINDOW = timedelta(minutes=10)     # long enough to undo a misclick, too short to hide a bad guess
CLOSED_AFTER = timedelta(minutes=45)      # no new bar for this long = the market looks closed
MIN_SAMPLE = 20

SCHEMA = """CREATE TABLE IF NOT EXISTS predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument_key TEXT, direction TEXT, horizon TEXT, target REAL, note TEXT,
    created_at TEXT, due_at TEXT,
    start_price REAL, start_ts TEXT,      -- the 5-minute bar the start price came from
    start_extreme REAL,                   -- that bar's high (up) or low (down) when the prediction was placed
    status TEXT DEFAULT 'open',           -- open | right | wrong | flat | void
    end_price REAL, end_ts TEXT, move_pct REAL, closed_at TEXT
)"""


def ensure_schema(db: DB) -> None:
    db.execute(SCHEMA)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(ts: pd.Timestamp) -> str:
    return ts.tz_convert("UTC").isoformat()


# ---------------------------------------------------------------- placing
def place(db: DB, df: pd.DataFrame | None, *, instrument_key: str, direction: str, horizon: str,
          target: float | None = None, note: str | None = None) -> dict:
    """df = the instrument's newest 5-minute bars. The start price is the latest one in it."""
    if direction not in ("up", "down"):
        raise ValueError("Choose up or down")
    if horizon not in HORIZONS:
        raise ValueError(f"Time must be one of {', '.join(HORIZONS)}")
    if df is None or df.empty:
        raise ValueError("No price yet for this market. Wait for the next scan, then try again.")
    last = df.iloc[-1]
    price = float(last["close"])
    if target is not None:
        if not math.isfinite(target) or target <= 0:
            raise ValueError("The target price must be a number above zero")
        if (target <= price) if direction == "up" else (target >= price):
            raise ValueError(f"The price is now {price:.6g}. For \"{direction}\", the target must be "
                             f"{'above' if direction == 'up' else 'below'} that.")
        if abs(target / price - 1) > 0.5:
            raise ValueError(f"That target is more than 50% away from the price now ({price:.6g}). Check the number.")
    ensure_schema(db)
    now = _now()
    pid = db.execute(
        "INSERT INTO predictions(instrument_key, direction, horizon, target, note, created_at, due_at, start_price,"
        " start_ts, start_extreme) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (instrument_key, direction, horizon, target, (note or "").strip()[:300] or None, now.isoformat(),
         (now + HORIZONS[horizon]).isoformat(), price, _utc(df.index[-1]),
         float(last["high"] if direction == "up" else last["low"]))).lastrowid
    return {**get(db, pid), "market_closed": bool(now - df.index[-1] > CLOSED_AFTER)}


def get(db: DB, pid: int) -> dict:
    ensure_schema(db)
    row = db.one("SELECT * FROM predictions WHERE id=?", (pid,))
    if not row:
        raise KeyError(pid)
    return row


def cancel(db: DB, pid: int) -> None:
    """Undo a misclick. Older predictions stay, so the score is honest."""
    p = get(db, pid)
    if p["status"] != "open" or _now() - datetime.fromisoformat(p["created_at"]) > CANCEL_WINDOW:
        raise ValueError("A prediction can only be cancelled in its first 10 minutes. After that it stays, "
                         "so your score is honest.")
    db.execute("DELETE FROM predictions WHERE id=? AND status='open'", (pid,))


# ---------------------------------------------------------------- scoring
def judge(p: dict, df: pd.DataFrame) -> tuple[str, float | None, str | None] | None:
    """(status, end price, end time), or None while it is still undecided."""
    start, due = pd.Timestamp(p["start_ts"]), pd.Timestamp(p["due_at"])
    up = p["direction"] == "up"
    if p["target"]:
        path = df[(df.index >= start) & (df.index < due)]
        reach = path["high"] if up else path["low"]
        hit = reach >= p["target"] if up else reach <= p["target"]
        if len(path) and path.index[0] == start and reach.iloc[0] == p["start_extreme"]:
            hit.iloc[0] = False             # that high or low was already there when the prediction was placed
        if hit.any():
            return "right", float(p["target"]), _utc(hit.idxmax())
    after = df[df.index >= due]
    if after.empty:
        return None
    if df.index[0] > (start if p["target"] else due):
        return "void", None, None           # the app was off so long that the prices needed are gone
    end, ts = float(after["open"].iloc[0]), _utc(after.index[0])
    if p["target"]:
        return "wrong", end, ts
    if end == p["start_price"]:
        return "flat", end, ts
    return ("right" if (end > p["start_price"]) == up else "wrong"), end, ts


def score(db: DB, bars: dict[str, pd.DataFrame], notify_fn=None) -> list[dict]:
    """Close every open prediction that can be decided. Called after each scan."""
    ensure_schema(db)
    done = []
    for p in db.query("SELECT * FROM predictions WHERE status='open'"):
        df = bars.get(p["instrument_key"])
        res = judge(p, df) if df is not None and not df.empty else None
        if res is None:
            continue
        status, end, ts = res
        move = (end / p["start_price"] - 1) * 100 if end is not None else None
        db.execute("UPDATE predictions SET status=?, end_price=?, end_ts=?, move_pct=?, closed_at=? WHERE id=?",
                   (status, end, ts, move, _now().isoformat(), p["id"]))
        p.update(status=status, end_price=end, end_ts=ts, move_pct=move)
        done.append(p)
        if notify_fn and status != "void":
            try:
                notify_fn(message(p, stats(db)))
            except Exception as e:  # noqa: BLE001
                log.warning("prediction message failed: %s", e)
    return done


def message(p: dict, st: dict) -> str:
    sym = title_of(p["instrument_key"])
    said = f"You said {sym} would go {p['direction']}" + (f" to {p['target']:.6g}" if p["target"] else "")
    head = {"right": "✅ Your prediction was right.", "wrong": "❌ Your prediction was wrong.",
            "flat": "➖ No change, so this one does not count."}[p["status"]]
    return (f"{head}\n{said} within {p['horizon']}. It went from {p['start_price']:.6g} to {p['end_price']:.6g} "
            f"({p['move_pct']:+.2f}%).\nYour score: {st['right']} right out of {st['scored']}.")


def stats(db: DB) -> dict:
    ensure_schema(db)
    n = {r["status"]: r["n"] for r in db.query("SELECT status, COUNT(*) AS n FROM predictions GROUP BY status")}
    right, scored = n.get("right", 0), n.get("right", 0) + n.get("wrong", 0)
    return {"open": n.get("open", 0), "right": right, "scored": scored,
            "hit_rate": right / scored if scored else None, "enough": scored >= MIN_SAMPLE, "min_sample": MIN_SAMPLE}


def listing(db: DB, limit: int = 200) -> dict:
    ensure_schema(db)
    rows = db.query("SELECT * FROM predictions ORDER BY status='open' DESC, id DESC LIMIT ?", (limit,))
    now = _now()
    for r in rows:
        r["can_cancel"] = r["status"] == "open" and now - datetime.fromisoformat(r["created_at"]) <= CANCEL_WINDOW
    return {"predictions": rows, "stats": stats(db)}
