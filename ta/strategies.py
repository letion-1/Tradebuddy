"""Your own techniques: describe a strategy as simple rules, test it on past prices, get a plain verdict.

A strategy is a list of conditions that must ALL be true on a candle, e.g.
    "RSI(14) crosses above 30" and "price above SMA(50)".
When they are, the test buys (or sells) at the next candle's open, then exits at the stop, the target
or after a set number of candles, whichever comes first. Costs from watchlist.yaml are taken off every trade.

Nothing here places orders. A watched strategy only tells you (dashboard and Telegram) when it fires;
a trade still goes through the normal proposal -> Approve flow and every limit in config/live.yaml.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import analyst, areas
from .db import DB
from .models import title_of
from .detect.levels import find_levels

log = logging.getLogger("strategies")

TIMEFRAMES = {"5m": "5min", "15m": "15min", "1h": "1h", "4h": "4h", "1d": "1D"}

# ---------------------------------------------------------------- indicators
# name -> (label, takes "n", takes "k", what it means in plain words)
INDICATORS = {
    "price":   ("Price (close)", False, False, "The last traded price of each candle."),
    "open":    ("Open", False, False, "The price at the start of the candle."),
    "high":    ("High", False, False, "The highest price inside the candle."),
    "low":     ("Low", False, False, "The lowest price inside the candle."),
    "volume":  ("Volume", False, False, "How much was traded during the candle."),
    "sma":     ("SMA (average price)", True, False, "Simple moving average: the average closing price of the last n candles. Smooths out noise to show the trend."),
    "ema":     ("EMA (fast average)", True, False, "Exponential moving average: like SMA but reacts faster to new prices."),
    "rsi":     ("RSI (0-100)", True, False, "Relative Strength Index. Above 70 is often called overbought (rose fast), below 30 oversold (fell fast)."),
    "macd":    ("MACD line", False, False, "Difference between the 12 and 26 EMAs. Above 0 means short-term momentum is up."),
    "macd_signal": ("MACD signal", False, False, "9-candle average of the MACD line. MACD crossing above it is a classic buy cue."),
    "bb_upper": ("Bollinger upper", True, True, "Average + k standard deviations. Price at the upper band is stretched high."),
    "bb_lower": ("Bollinger lower", True, True, "Average - k standard deviations. Price at the lower band is stretched low."),
    "atr":     ("ATR (typical range)", True, False, "Average True Range: how far price usually moves in one candle."),
    "highest": ("Highest high (n)", True, False, "Highest high of the previous n candles, not counting this one. Price above it is a breakout."),
    "lowest":  ("Lowest low (n)", True, False, "Lowest low of the previous n candles, not counting this one. Price below it is a breakdown."),
    "peak_level": ("Repeated peak level (n peaks)", True, False, "A price where at least n peaks turned back (3 is usual). This is the lower edge of that zone. Blank when there is none."),
    "low_level": ("Repeated low level (n lows)", True, False, "A price where at least n lows turned back up (3 is usual). This is the upper edge of that zone. Blank when there is none."),
    "vol_avg": ("Average volume (n)", True, False, "Average volume of the previous n candles."),
    "change":  ("% change over n", True, False, "Percent move from n candles ago to now."),
    "number":  ("A number", False, False, "A fixed value, like 30 for RSI."),
}
OPS = {">": "is above", "<": "is below", "cross_above": "crosses above", "cross_below": "crosses below"}


def _rsi(close: pd.Series, n: int) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(100.0).where(dn.notna())


def _repeat_level(df: pd.DataFrame, kind: str, n: int) -> pd.Series:
    """Near edge of the active level with at least n touches (the closest one to price), candle by candle."""
    out = np.full(len(df), np.nan)
    for lv in find_levels(df, kind):
        stops = lv.confirmed[1:] + [lv.end if lv.end is not None else len(df)]
        for j, (a, b) in enumerate(zip(lv.confirmed, stops)):
            if j + 1 >= n:
                out[a:b] = (np.fmin if kind == "peak" else np.fmax)(out[a:b], lv.history[j][0])
    return pd.Series(out, index=df.index)


def series(df: pd.DataFrame, op: dict) -> pd.Series:
    kind = op.get("ind", "price")
    n = max(1, int(op.get("n") or 14))
    c = df["close"]
    if kind == "number":
        return pd.Series(float(op.get("value", 0)), index=df.index)
    if kind == "price":
        return c
    if kind in ("open", "high", "low", "volume"):
        return df[kind]
    if kind == "sma":
        return c.rolling(n).mean()
    if kind == "ema":
        return c.ewm(span=n, adjust=False, min_periods=n).mean()
    if kind == "rsi":
        return _rsi(c, n)
    if kind in ("macd", "macd_signal"):
        m = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
        return m if kind == "macd" else m.ewm(span=9, adjust=False).mean()
    if kind in ("bb_upper", "bb_lower"):
        k = float(op.get("k") or 2)
        mid, sd = c.rolling(n).mean(), c.rolling(n).std()
        return mid + k * sd if kind == "bb_upper" else mid - k * sd
    if kind == "atr":
        tr = pd.concat([df["high"] - df["low"], (df["high"] - c.shift()).abs(), (df["low"] - c.shift()).abs()], axis=1).max(axis=1)
        return tr.rolling(n).mean()
    if kind == "highest":
        return df["high"].shift(1).rolling(n).max()
    if kind == "lowest":
        return df["low"].shift(1).rolling(n).min()
    if kind in ("peak_level", "low_level"):
        return _repeat_level(df, "peak" if kind == "peak_level" else "low", n)
    if kind == "vol_avg":
        return df["volume"].shift(1).rolling(n).mean()
    if kind == "change":
        return (c / c.shift(n) - 1) * 100
    raise ValueError(f"Unknown indicator {kind!r}")


def _mult(s: pd.Series, op: dict) -> pd.Series:
    m = op.get("mult")
    return s * float(m) if m not in (None, "", 1, 1.0) else s


def condition_mask(df: pd.DataFrame, cond: dict) -> pd.Series:
    a = _mult(series(df, cond["left"]), cond["left"])
    b = _mult(series(df, cond["right"]), cond["right"])
    op = cond.get("op", ">")
    if op == ">":
        m = a > b
    elif op == "<":
        m = a < b
    elif op == "cross_above":
        m = (a > b) & (a.shift() <= b.shift())
    elif op == "cross_below":
        m = (a < b) & (a.shift() >= b.shift())
    else:
        raise ValueError(f"Unknown comparison {op!r}")
    return m.fillna(False)


def describe_operand(op: dict) -> str:
    kind = op.get("ind", "price")
    if kind == "number":
        return f"{float(op.get('value', 0)):g}"
    base = {"price": "price", "open": "open", "high": "high", "low": "low", "volume": "volume",
            "macd": "MACD", "macd_signal": "MACD signal"}.get(kind)
    if base is None:
        n = int(op.get("n") or 14)
        base = {"sma": f"SMA({n})", "ema": f"EMA({n})", "rsi": f"RSI({n})", "atr": f"ATR({n})",
                "bb_upper": f"upper Bollinger({n}, {op.get('k') or 2})", "bb_lower": f"lower Bollinger({n}, {op.get('k') or 2})",
                "highest": f"highest high of last {n}", "lowest": f"lowest low of last {n}",
                "peak_level": f"the level of {n}+ repeated peaks", "low_level": f"the level of {n}+ repeated lows",
                "vol_avg": f"average volume of last {n}", "change": f"% change over {n} candles"}[kind]
    m = op.get("mult")
    return f"{float(m):g} x {base}" if m not in (None, "", 1, 1.0) else base


def describe(strat: dict) -> str:
    if strat.get("area"):
        return areas.describe(strat["area"], strat.get("trade", False))
    conds = " AND ".join(f"{describe_operand(c['left'])} {OPS.get(c.get('op'), c.get('op'))} {describe_operand(c['right'])}"
                         for c in strat.get("conditions", []))
    side = "Buy" if strat.get("side", "long") == "long" else "Sell (short)"
    ex = []
    if strat.get("stop_pct"):
        ex.append(f"stop {strat['stop_pct']}%")
    if strat.get("target_pct"):
        ex.append(f"target {strat['target_pct']}%")
    ex.append(f"or exit after {strat.get('max_bars', 24)} candles")
    return f"{side} on {strat.get('timeframe', '1h')} candles when {conds or '(no conditions)'}; {', '.join(ex)}."


# ---------------------------------------------------------------- templates for beginners
def _o(ind, n=None, **kw):
    d = {"ind": ind}
    if n is not None:
        d["n"] = n
    d.update(kw)
    return d


TEMPLATES = [
    {"name": "RSI bounce", "side": "long", "timeframe": "1h", "stop_pct": 2, "target_pct": 3, "max_bars": 24,
     "description": "Buy when the price has fallen hard (RSI under 30) and starts to recover, but only in an uptrend.",
     "conditions": [{"left": _o("rsi", 14), "op": "cross_above", "right": _o("number", value=30)},
                    {"left": _o("price"), "op": ">", "right": _o("sma", 100)}]},
    {"name": "Golden cross (trend follow)", "side": "long", "timeframe": "1h", "stop_pct": 3, "target_pct": 6, "max_bars": 48,
     "description": "Buy when the fast average crosses above the slow average: a new uptrend may be starting.",
     "conditions": [{"left": _o("ema", 20), "op": "cross_above", "right": _o("ema", 50)}]},
    {"name": "Breakout with volume", "side": "long", "timeframe": "15m", "stop_pct": 1.5, "target_pct": 3, "max_bars": 32,
     "description": "Buy when price breaks above its recent high on at least double the usual volume.",
     "conditions": [{"left": _o("price"), "op": ">", "right": _o("highest", 48)},
                    {"left": _o("volume"), "op": ">", "right": _o("vol_avg", 48, mult=2)}]},
    {"name": "Bollinger snap-back", "side": "long", "timeframe": "1h", "stop_pct": 2, "target_pct": 2, "max_bars": 12,
     "description": "Buy when price dips below the lower Bollinger band, betting it snaps back to the average.",
     "conditions": [{"left": _o("price"), "op": "cross_below", "right": _o("bb_lower", 20, k=2)}]},
    {"name": "Fourth visit to a triple peak", "side": "short", "timeframe": "1h", "stop_pct": 1, "target_pct": 1, "max_bars": 48,
     "description": "Sell when price comes back to a level where it already peaked 3 times, betting it turns back a 4th time. "
                    "In our test on 27 markets this lost a little after costs, so use it to learn and get alerts, not as a money maker.",
     "conditions": [{"left": _o("high"), "op": "cross_above", "right": _o("peak_level", 3)}]},
    {"name": "MACD momentum short", "side": "short", "timeframe": "1h", "stop_pct": 2, "target_pct": 3, "max_bars": 24,
     "description": "Sell when momentum turns down (MACD crosses below its signal) while price is under its 50 average.",
     "conditions": [{"left": _o("macd"), "op": "cross_below", "right": _o("macd_signal")},
                    {"left": _o("price"), "op": "<", "right": _o("sma", 50)}]},
]


# ---------------------------------------------------------------- storage
SCHEMA = """
CREATE TABLE IF NOT EXISTS strategies (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, spec TEXT, watch INTEGER DEFAULT 0,
    created_at TEXT, updated_at TEXT, last_review TEXT, last_review_at TEXT
);
CREATE TABLE IF NOT EXISTS strategy_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, strategy_id INTEGER, instrument_key TEXT, bar_ts TEXT,
    side TEXT, price REAL, created_at TEXT, UNIQUE(strategy_id, instrument_key, bar_ts)
);
"""


def ensure_schema(db: DB) -> None:
    with db.lock:
        db.conn.executescript(SCHEMA)
        db.conn.commit()


def clean_spec(d: dict) -> dict:
    if d.get("area"):       # a stretch of chart to watch, not trading rules: see areas.py
        symbols = [s for s in (d.get("symbols") or []) if s]
        if len(symbols) != 1:
            raise ValueError("A marked area belongs to one market")
        return {"name": (d.get("name") or "Marked area").strip()[:80], "description": (d.get("description") or "").strip()[:2000],
                "side": "short", "timeframe": d["timeframe"] if d.get("timeframe") in TIMEFRAMES else "1h",
                "symbols": symbols, "conditions": [], "area": areas.clean(d["area"]),
                "trade": bool(d.get("trade"))}
    conds = d.get("conditions") or []
    if not conds:
        raise ValueError("Add at least one condition")
    for c in conds:
        for side in ("left", "right"):
            if c.get(side, {}).get("ind") not in INDICATORS:
                raise ValueError(f"Unknown indicator in a condition: {c.get(side)}")
        if c.get("op") not in OPS:
            raise ValueError(f"Unknown comparison {c.get('op')!r}")
    tf = d.get("timeframe", "1h")
    if tf not in TIMEFRAMES:
        raise ValueError(f"Timeframe must be one of {', '.join(TIMEFRAMES)}")

    def pos(name, default):
        v = d.get(name, default)
        return None if v in (None, "", 0) else float(v)

    return {"name": (d.get("name") or "My strategy").strip()[:80], "description": (d.get("description") or "").strip()[:2000],
            "side": "short" if d.get("side") == "short" else "long", "timeframe": tf,
            "symbols": [s for s in (d.get("symbols") or []) if s], "conditions": conds,
            "stop_pct": pos("stop_pct", 2), "target_pct": pos("target_pct", 3),
            "max_bars": max(1, int(d.get("max_bars") or 24))}


def _row(r: dict) -> dict:
    spec = json.loads(r["spec"])
    return {**spec, "id": r["id"], "watch": bool(r["watch"]), "rules_text": describe(spec),
            "created_at": r["created_at"], "updated_at": r["updated_at"],
            "last_review": r["last_review"], "last_review_at": r["last_review_at"]}


def list_all(db: DB) -> list[dict]:
    ensure_schema(db)
    at = areas.states(db)
    return [{**_row(r), "area_state": at.get(r["id"])} for r in db.query("SELECT * FROM strategies ORDER BY id DESC")]


def get(db: DB, sid: int) -> dict:
    ensure_schema(db)
    r = db.one("SELECT * FROM strategies WHERE id=?", (sid,))
    if not r:
        raise KeyError(sid)
    return _row(r)


def save(db: DB, d: dict, sid: int | None = None) -> int:
    ensure_schema(db)
    spec = clean_spec(d)
    now = datetime.now(timezone.utc).isoformat()
    if sid:
        old = get(db, sid)
        db.execute("UPDATE strategies SET name=?, spec=?, watch=?, updated_at=? WHERE id=?",
                   (spec["name"], json.dumps(spec), int(bool(d.get("watch"))), now, sid))
        if spec.get("area") and (spec["area"] != old.get("area") or not old["watch"]):
            areas.reset(db, sid)
        return sid
    sid = db.execute("INSERT INTO strategies(name, spec, watch, created_at, updated_at) VALUES(?,?,?,?,?)",
                      (spec["name"], json.dumps(spec), int(bool(d.get("watch"))), now, now)).lastrowid
    if spec.get("area"):
        areas.reset(db, sid)
    return sid


def delete(db: DB, sid: int) -> None:
    ensure_schema(db)
    db.execute("DELETE FROM strategies WHERE id=?", (sid,))
    db.execute("DELETE FROM strategy_signals WHERE strategy_id=?", (sid,))
    areas.forget(db, sid)


# ---------------------------------------------------------------- testing on past prices
def resample(df: pd.DataFrame, tf: str) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    rule = TIMEFRAMES.get(tf, "1h")
    if rule == "5min":
        return df[["open", "high", "low", "close", "volume"]]
    out = df.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna(subset=["close"])
    return out


def signals(df: pd.DataFrame, strat: dict) -> pd.Series:
    mask = pd.Series(bool(strat["conditions"]), index=df.index)      # a marked area has no trading rules
    for c in strat["conditions"]:
        mask &= condition_mask(df, c)
    return mask


def backtest(df: pd.DataFrame, strat: dict, cost_pct: float = 0.0) -> dict:
    """Bar-by-bar replay. Enter at the next candle's open; exit at stop, target (stop first if a candle hits
    both: the cautious assumption) or after max_bars at the close. Returns are % after round-trip costs."""
    sig = signals(df, strat).to_numpy()
    o, h, lo, c = (df[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    idx = df.index
    sgn = 1 if strat["side"] == "long" else -1
    stop, target, max_bars = strat.get("stop_pct"), strat.get("target_pct"), int(strat.get("max_bars") or 24)
    trades, i, n = [], 0, len(df)
    while i < n - 1:
        if not sig[i]:
            i += 1
            continue
        e = i + 1
        entry = o[e]
        sl = entry * (1 - sgn * stop / 100) if stop else None
        tp = entry * (1 + sgn * target / 100) if target else None
        exit_px, why, j = None, "time", e
        for j in range(e, min(n, e + max_bars)):
            hit_sl = sl is not None and (lo[j] <= sl if sgn > 0 else h[j] >= sl)
            hit_tp = tp is not None and (h[j] >= tp if sgn > 0 else lo[j] <= tp)
            if hit_sl:
                exit_px, why = sl, "stop"
                break
            if hit_tp:
                exit_px, why = tp, "target"
                break
        else:
            exit_px = c[j]
            if e + max_bars > n:
                why = "open"   # still running at the last candle: shown, but not counted in the stats
        ret = sgn * (exit_px / entry - 1) * 100 - cost_pct
        trades.append({"entry_ts": idx[e].isoformat(), "exit_ts": idx[j].isoformat(), "entry": float(entry),
                       "exit": float(exit_px), "ret_pct": round(float(ret), 4), "exit_reason": why,
                       "signal_ts": idx[i].isoformat()})
        i = j + 1
    return {**_stats(trades), "trades": trades, "bars": n,
            "period": f"{idx[0]:%d %b %H:%M} to {idx[-1]:%d %b %H:%M} UTC" if n else "",
            "buy_hold_pct": round(float((c[-1] / c[0] - 1) * 100 * sgn), 3) if n > 1 else None,
            "signal_now": bool(sig[-1]) if n else False}


def _stats(trades: list[dict]) -> dict:
    rets = np.array([t["ret_pct"] for t in trades if t["exit_reason"] != "open"], float)
    if not len(rets):
        return {"n": 0, "win_rate": None, "avg_pct": None, "total_pct": None, "max_dd_pct": None,
                "profit_factor": None, "best_pct": None, "worst_pct": None, "equity": [0.0]}
    eq = np.cumprod(1 + rets / 100)
    peak = np.maximum.accumulate(np.r_[1.0, eq])[1:]
    wins, losses = rets[rets > 0].sum(), -rets[rets < 0].sum()
    return {"n": int(len(rets)), "win_rate": float((rets > 0).mean()), "avg_pct": float(rets.mean()),
            "total_pct": float((eq[-1] - 1) * 100), "max_dd_pct": float(((eq / peak) - 1).min() * 100),
            "profit_factor": float(wins / losses) if losses > 0 else None,
            "best_pct": float(rets.max()), "worst_pct": float(rets.min()),
            "equity": [0.0] + [round(float((x - 1) * 100), 3) for x in eq]}


def run_test(scanner, strat: dict, keys: list[str] | None = None) -> dict:
    """Test one strategy on every chosen symbol the scanner has prices for."""
    from .paper import round_trip_bps
    keys = keys or strat.get("symbols") or [i.key for i in scanner.s.instruments if i.market != "options"]
    per, missing = [], []
    for key in keys:
        raw = scanner.bars.get(key)
        if raw is None or raw.empty:
            missing.append(key)
            continue
        market = key.split(":", 1)[0]
        cost = round_trip_bps(scanner.s.costs, market) / 100
        df = resample(raw, strat["timeframe"])
        res = backtest(df, strat, cost)
        res.update(instrument_key=key, market=market, cost_pct=cost)
        per.append(res)
    all_trades = [t for r in per for t in r["trades"]]
    overall = _stats(sorted(all_trades, key=lambda t: t["exit_ts"]))
    overall.pop("equity", None)
    out = {"strategy": strat.get("name"), "rules_text": describe(strat), "timeframe": strat["timeframe"],
           "overall": overall, "per_symbol": per, "missing": missing,
           "verdict": verdict(overall, per)}
    return out


def verdict(overall: dict, per: list[dict]) -> dict:
    """Plain-words grade a beginner can read. Deliberately cautious."""
    n = overall.get("n") or 0
    if n == 0:
        return {"grade": "no-trades", "title": "It never triggered",
                "text": "Your conditions were never all true at once in the price history we have. Loosen one "
                        "condition (for example RSI 35 instead of 30) or try a shorter timeframe."}
    avg, wr, pf = overall["avg_pct"], overall["win_rate"], overall.get("profit_factor")
    good_syms = [r["instrument_key"] for r in per if r["n"] >= 3 and (r["avg_pct"] or 0) > 0]
    if n < 20:
        grade, title = "too-few", "Not enough trades to judge"
        text = (f"Only {n} trades. Even a coin flip can look great or awful over so few, so treat any result as a "
                "hint, not proof. Watch it live in paper trading before risking money.")
    elif avg > 0 and (pf or 0) >= 1.3:
        grade, title = "promising", "Promising, after costs"
        text = (f"{n} trades, won {wr:.0%} of the time, average {avg:+.2f}% per trade after costs. That is a good "
                "start, but it is only a few weeks of history. Paper trade it next and see if it keeps working.")
    elif avg > 0:
        grade, title = "marginal", "Barely profitable"
        text = (f"{n} trades, average {avg:+.2f}% after costs. The edge is thin: small changes in costs or "
                "market mood could wipe it out.")
    else:
        grade, title = "losing", "Lost money after costs"
        text = (f"{n} trades, won {wr:.0%} of the time, average {avg:+.2f}% per trade after costs. In this "
                "history it would have lost money. Try a different filter, a wider target, or another market.")
    if good_syms and grade != "promising":
        text += " It did best on " + ", ".join(good_syms[:4]) + "."
    return {"grade": grade, "title": title, "text": text}


# ---------------------------------------------------------------- AI review
REVIEW_SYSTEM = """You are a patient trading coach and a skeptical quant reviewer. The person has NEVER traded \
before. They wrote their own technique, it was turned into rules, and the rules were tested on a few weeks of \
recent prices with costs taken off. You get: their own description, the exact rules, the test results per \
symbol, and a snapshot of the market now.

Write plain text for a web page (no markdown tables, no # headings; short paragraphs and "- " bullets are fine). \
Under 450 words. Use these sections, each starting on its own line in capitals:

IN PLAIN WORDS: what the strategy does, as if explaining to a friend. Define any jargon you use.
DOES IT WORK?: judge the numbers honestly. Mention sample size (under 20 trades is not proof), costs, and \
whether it beat simply holding. Never promise future returns.
WHERE IT FITS: which of the tested markets or symbols suit it, and what kind of market (trending, choppy) it needs.
RIGHT NOW: is the setup active or close on any symbol, using only the data given. Say "nothing is active" if so.
TRY NEXT: 2 or 3 specific tweaks to test (exact numbers), and one thing to learn about.

Rules: never invent prices or results you were not given. This is education, not a recommendation. Every real \
trade needs the person's own approval on a demo account."""


def _now_state(scanner, strat: dict) -> list[str]:
    out = []
    keys = strat.get("symbols") or [i.key for i in scanner.s.instruments if i.market != "options"]
    for key in keys[:12]:
        raw = scanner.bars.get(key)
        if raw is None or raw.empty:
            continue
        df = resample(raw, strat["timeframe"])
        bits = []
        for c in strat["conditions"]:
            a = series(df, c["left"]).iloc[-1]
            b = series(df, c["right"]).iloc[-1]
            ok = bool(condition_mask(df, c).iloc[-1])
            bits.append(f"{describe_operand(c['left'])}={a:.6g} vs {describe_operand(c['right'])}={b:.6g} "
                        f"({'met' if ok else 'not met'})")
        out.append(f"{key} last close {df['close'].iloc[-1]:.6g}: " + "; ".join(bits))
    return out


def review(scanner, sid: int) -> dict:
    """AI review when Claude is on, otherwise the free verdict. Saved on the strategy."""
    db = scanner.db
    strat = get(db, sid)
    res = run_test(scanner, strat)
    blocked = analyst.ai_blocked(db)
    text, by = None, "free"
    if blocked is None:
        lines = [f"THEIR DESCRIPTION: {strat.get('description') or '(none given)'}",
                 f"RULES: {describe(strat)}", "",
                 f"OVERALL: {json.dumps({k: v for k, v in res['overall'].items()}, default=str)}", "PER SYMBOL:"]
        for r in res["per_symbol"]:
            lines.append(f"- {r['instrument_key']}: trades {r['n']}, win rate {r['win_rate']}, avg after cost "
                         f"{r['avg_pct']}, total {r['total_pct']}, max drawdown {r['max_dd_pct']}, "
                         f"buy-and-hold {r['buy_hold_pct']}, cost per trade {r['cost_pct']}%, period {r['period']}")
        lines += ["", "CONDITIONS ON THE LATEST CANDLE:"] + (_now_state(scanner, strat) or ["(no prices yet)"])
        lines += ["", "MARKET NOW:"] + (analyst.market_snapshot(scanner) or ["(no prices yet)"])
        try:
            text = analyst.ai_chat(db, REVIEW_SYSTEM, [{"role": "user", "content": "\n".join(lines)}], 3000)
            by = analyst.ai_model()
        except Exception as e:  # noqa: BLE001
            log.warning("strategy review failed: %s", e)
            blocked = f"AI was unavailable ({str(e)[:120]}), so this is the free review."
    if text is None:
        v = res["verdict"]
        now = [r["instrument_key"] for r in res["per_symbol"] if r["signal_now"]]
        text = (f"{v['title'].upper()}\n{v['text']}\n\nRULES: {describe(strat)}\n\n"
                f"RIGHT NOW: {'Setup active on ' + ', '.join(now) if now else 'Nothing is active on the latest candle.'}"
                f"\n\n{blocked}")
    now_iso = datetime.now(timezone.utc).isoformat()
    db.execute("UPDATE strategies SET last_review=?, last_review_at=? WHERE id=?", (text, now_iso, sid))
    return {"review": text, "by": by, "at": now_iso, "test": res}


# ---------------------------------------------------------------- live watch (after each scan)
def check_watched(scanner, notify_fn=None) -> list[dict]:
    """For every watched strategy, record (and push) a signal when the latest finished candle fires,
    or an earlier one that finished since the previous scan. At most one signal per market per scan."""
    db = scanner.db
    ensure_schema(db)
    fired = []
    for strat in [s for s in list_all(db) if s["watch"]]:
        if strat.get("area"):
            try:
                fired += _check_area(scanner, strat, notify_fn)
            except Exception as e:  # noqa: BLE001
                log.warning("area watch %s failed: %s", strat["id"], e)
            continue
        keys = strat.get("symbols") or [i.key for i in scanner.s.instruments if i.market != "options"]
        for key in keys:
            raw = scanner.bars.get(key)
            if raw is None or len(raw) < 30:
                continue
            df = resample(raw, strat["timeframe"])
            if len(df) < 3:
                continue
            done = df.iloc[:-1] if strat["timeframe"] != "5m" else df   # the newest higher-TF candle is still forming
            if done.empty:
                continue
            ends = done.index + pd.Timedelta(TIMEFRAMES[strat["timeframe"]])
            fresh = ends >= raw.index[-1] - pd.Timedelta(minutes=scanner.s.scan_interval_min)
            fresh[-1] = True
            hits = done.index[signals(done, strat).to_numpy(bool) & fresh]
            if not len(hits):
                continue
            bar_ts = hits[-1].isoformat()
            price = float(raw["close"].iloc[-1])
            cur = db.execute("INSERT OR IGNORE INTO strategy_signals(strategy_id, instrument_key, bar_ts, side, price,"
                             " created_at) VALUES(?,?,?,?,?,?)",
                             (strat["id"], key, bar_ts, strat["side"], price, datetime.now(timezone.utc).isoformat()))
            if cur.rowcount:
                sig = {"strategy": strat["name"], "instrument_key": key, "side": strat["side"], "price": price}
                fired.append(sig)
                if notify_fn:
                    try:
                        notify_fn(f"Your strategy \"{strat['name']}\" fired on {title_of(key)} at {price:.6g} "
                                  f"({'buy' if strat['side'] == 'long' else 'sell'}).\n{describe(strat)}\n"
                                  "This is a heads-up, not an order. Check the chart first.")
                    except Exception as e:  # noqa: BLE001
                        log.warning("strategy push failed: %s", e)
    return fired


def _check_area(scanner, strat: dict, notify_fn=None) -> list[dict]:
    """Record every event since the last scan, but message only the newest: it says where things stand now."""
    key, db = strat["symbols"][0], scanner.db
    raw = scanner.bars.get(key)
    if raw is None or raw.empty:
        return []
    events = areas.check(db, strat["id"], strat["area"], raw)
    price, now = float(raw["close"].iloc[-1]), datetime.now(timezone.utc).isoformat()
    for event, ts in events:
        at = float(raw.at[ts, "high" if event == "peak" else "close"])
        db.execute("INSERT OR IGNORE INTO strategy_signals(strategy_id, instrument_key, bar_ts, side, price, created_at)"
                   " VALUES(?,?,?,?,?,?)", (strat["id"], key, f"{ts.isoformat()} {event}", event, at, now))
    if events and notify_fn:
        try:
            notify_fn(areas.message(strat["name"], key, strat["area"], *events[-1], price))
        except Exception as e:  # noqa: BLE001
            log.warning("area push failed: %s", e)
    live = getattr(scanner, "live", None)
    if events and events[-1][0] == "peak" and strat.get("trade") and live is not None:
        live.propose_from_area(key, strat["area"], strat["name"])
    return [{"strategy": strat["name"], "instrument_key": key, "side": e, "price": price} for e, _ in events]


def recent_signals(db: DB, limit: int = 50) -> list[dict]:
    ensure_schema(db)
    return db.query("SELECT g.*, s.name AS strategy FROM strategy_signals g LEFT JOIN strategies s ON s.id = g.strategy_id"
                    " ORDER BY g.id DESC LIMIT ?", (limit,))
