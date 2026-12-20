"""Week-long market watch: log what happens, then look for patterns you can test.

Every hour it files the new headlines by topic (US politics, the Fed, tariffs and trade, oil,
metals and mining, wars, earnings) and notes the mood gauges. Once a day it sends a short digest.
After WATCH_DAYS (7 by default), or whenever you send /patterns, it lines each topic up against what
prices did in the hours after it, writes a plain-English report and saves the promising ideas as
strategies you can test in My strategies.

Uses only free data (news feeds, Yahoo hourly prices). The AI parts go through the analyst's key
and the same monthly cap; without a key you still get the numbers. It never trades.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from . import analyst
from .config import env
from .db import DB
from .sources import intel as intel_src

log = logging.getLogger("watch")

# What the watch follows. Yahoo symbols, all free.
ASSETS = {
    "SPY": "S&P 500 (SPY)", "QQQ": "Nasdaq 100 (QQQ)", "IWM": "Small caps (IWM)", "XLE": "Energy stocks (XLE)",
    "CL=F": "WTI crude oil", "BZ=F": "Brent crude oil", "XOM": "Exxon (XOM)",
    "GC=F": "Gold", "SI=F": "Silver", "HG=F": "Copper", "GDX": "Gold miners (GDX)",
    "FCX": "Freeport copper miner (FCX)", "LIT": "Lithium (LIT)", "URA": "Uranium (URA)",
    "DX-Y.NYB": "US dollar index", "^TNX": "US 10-year yield",
}

TOPICS = {
    "us_politics": ("US politics", r"\b(trump|white house|congress|senate|house speaker|republican|democrat|"
                    r"executive order|administration|election|shutdown|supreme court)\b"),
    "fed_rates": ("Fed and interest rates", r"\b(fed|fomc|powell|rate cut|rate hike|interest rates?|inflation|cpi|pce|"
                  r"payrolls|jobs report|unemployment|treasury yields?|bond yields?)\b"),
    "tariffs_trade": ("Tariffs, trade and sanctions", r"\b(tariffs?|trade (war|deal|talks)|sanctions?|export (ban|controls?)|"
                      r"import duties|customs)\b"),
    "oil_energy": ("Oil and energy", r"\b(oil|crude|brent|wti|opec\+?|refiner(y|ies)|gasoline|natural gas|lng|"
                   r"shale|barrels?)\b"),
    "metals_mining": ("Metals and mining", r"\b(gold|silver|copper|lithium|nickel|platinum|palladium|uranium|"
                      r"rare earths?|iron ore|aluminum|aluminium|mining|miners?|critical minerals)\b"),
    "geopolitics": ("Wars and geopolitics", r"\b(war|missiles?|strikes?|attack|invasion|ceasefire|military|"
                    r"ukraine|russia|israel|iran|gaza|taiwan|north korea|red sea)\b"),
    "earnings": ("Company earnings", r"\b(earnings|quarterly results|guidance|revenue|profit warning|beats|misses)\b"),
}
_TOPIC_RE = {k: re.compile(p, re.I) for k, (_, p) in TOPICS.items()}

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_headlines (
    id TEXT PRIMARY KEY, hour TEXT, title TEXT, source TEXT, topics TEXT
);
CREATE INDEX IF NOT EXISTS ix_watch_headlines_hour ON watch_headlines(hour);
CREATE TABLE IF NOT EXISTS watch_snapshots (
    hour TEXT PRIMARY KEY, fear_greed INTEGER, st_bull INTEGER, st_bear INTEGER, reddit TEXT
);
CREATE TABLE IF NOT EXISTS watch_meta (key TEXT PRIMARY KEY, value TEXT);
"""


def ensure_schema(db: DB) -> None:
    with db.lock:
        db.conn.executescript(SCHEMA)
        db.conn.commit()


def _meta(db: DB, key: str) -> str | None:
    r = db.one("SELECT value FROM watch_meta WHERE key=?", (key,))
    return r["value"] if r else None


def _set_meta(db: DB, key: str, value: str) -> None:
    db.execute("INSERT INTO watch_meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _hour(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0).isoformat()


def topics_of(title: str) -> list[str]:
    return [k for k, rx in _TOPIC_RE.items() if rx.search(title)]


def days() -> int:
    return int(env("WATCH_DAYS", "7"))


def started_at(db: DB) -> datetime | None:
    ensure_schema(db)
    v = _meta(db, "started")
    return datetime.fromisoformat(v) if v else None


def start(db: DB) -> datetime:
    ensure_schema(db)
    now = datetime.now(timezone.utc)
    _set_meta(db, "started", now.isoformat())
    _set_meta(db, "reported", "")
    return now


# ---------------------------------------------------------------- hourly log
def tick(db: DB, intel: intel_src.Intel | None = None) -> int:
    """File new headlines and the mood gauges. Returns how many new headlines were logged."""
    ensure_schema(db)
    if started_at(db) is None:
        start(db)
    intel = intel or intel_src.gather(db, ["SPY", "QQQ", "XLE", "GLD", "USO"])
    now = datetime.now(timezone.utc)
    new = 0
    for h in intel.headlines:
        hid = hashlib.sha1(h.title.lower().encode()).hexdigest()[:16]
        when = now
        if h.published:
            try:
                when = min(now, datetime.fromisoformat(h.published))
            except ValueError:
                pass
        if when < now - timedelta(hours=36):        # old story resurfacing in a feed
            continue
        cur = db.execute("INSERT OR IGNORE INTO watch_headlines VALUES(?,?,?,?,?)",
                         (hid, _hour(when), h.title, h.source, json.dumps(topics_of(h.title))))
        new += cur.rowcount
    bull = sum(v["bull"] for v in intel.stocktwits.values())
    bear = sum(v["bear"] for v in intel.stocktwits.values())
    top_reddit = [p.text for p in sorted((p for p in intel.social if p.source.startswith("Reddit")),
                                         key=lambda p: p.score, reverse=True)[:5]]
    db.execute("INSERT OR REPLACE INTO watch_snapshots VALUES(?,?,?,?,?)",
               (_hour(now), (intel.fear_greed or {}).get("value"), bull, bear, json.dumps(top_reddit)))
    return new


def topic_counts(db: DB, since: datetime) -> pd.DataFrame:
    """Rows = hours, columns = topics, values = number of headlines on that topic."""
    rows = db.query("SELECT hour, topics FROM watch_headlines WHERE hour >= ?", (_hour(since),))
    recs = [{"hour": r["hour"], t: 1} for r in rows for t in json.loads(r["topics"])]
    if not recs:
        return pd.DataFrame(columns=list(TOPICS))
    df = pd.DataFrame(recs).groupby("hour").sum()
    df.index = pd.to_datetime(df.index, utc=True)
    return df.reindex(columns=list(TOPICS), fill_value=0).fillna(0)


def status(db: DB) -> str:
    s = started_at(db)
    if s is None:
        return "The market watch hasn't started yet. It starts on its own within the hour."
    n = db.one("SELECT COUNT(*) AS n FROM watch_headlines WHERE hour >= ?", (_hour(s),))["n"]
    day = min(days(), (datetime.now(timezone.utc) - s).days + 1)
    counts = topic_counts(db, s).sum().sort_values(ascending=False)
    top = ", ".join(f"{TOPICS[k][0]} {int(v)}" for k, v in counts.items() if v)[:300]
    return (f"Market watch: day {day} of {days()}, {n} headlines logged.\n"
            f"Most covered: {top or 'nothing yet'}\nSend /patterns any time for the report so far.")


# ---------------------------------------------------------------- prices
def hourly_prices(period: str = "1mo") -> pd.DataFrame:
    import yfinance as yf
    raw = yf.download(list(ASSETS), period=period, interval="1h", progress=False, auto_adjust=True,
                      group_by="column", threads=True)
    close = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]]
    close.index = pd.to_datetime(close.index, utc=True).floor("h")
    return close.groupby(level=0).last().ffill(limit=3)


# ---------------------------------------------------------------- pattern finder
def find_patterns(counts: pd.DataFrame, prices: pd.DataFrame, horizons=(1, 4, 24), min_events: int = 3) -> list[dict]:
    """For each topic, the hours with unusually many headlines ("busy hours") are compared with
    all hours: how did each asset move over the next 1, 4 and 24 hours? Bigger, steadier gaps rank higher."""
    if counts.empty or prices.empty:
        return []
    fwd = {h: prices.shift(-h) / prices - 1 for h in horizons}
    out = []
    for topic in counts.columns:
        c = counts[topic]
        busy_cut = max(2.0, c.mean() + c.std())
        busy = c[c >= busy_cut].index
        # one event per burst: drop busy hours within 3h of the previous one
        events = [t for i, t in enumerate(busy) if i == 0 or t - busy[i - 1] > pd.Timedelta(hours=3)]
        events = [t for t in events if t in prices.index]
        if len(events) < min_events:
            continue
        for h, f in fwd.items():
            for asset in prices.columns:
                after = f.loc[events, asset].dropna()
                base = f[asset].dropna()
                if len(after) < min_events or len(base) < 20 or base.std() == 0:
                    continue
                gap = after.mean() - base.mean()
                score = gap / (base.std() / np.sqrt(len(after)))        # rough t-score
                out.append({"topic": topic, "topic_label": TOPICS[topic][0], "asset": asset,
                            "asset_label": ASSETS.get(asset, asset), "hours": h, "events": len(after),
                            "avg_after_pct": round(after.mean() * 100, 3), "avg_normal_pct": round(base.mean() * 100, 3),
                            "up_share": round(float((after > 0).mean()), 2), "score": round(float(score), 2)})
    out.sort(key=lambda r: abs(r["score"]), reverse=True)
    return out


def correlations(prices: pd.DataFrame, since: datetime) -> list[dict]:
    p = prices[prices.index >= pd.Timestamp(since)]
    r = p.pct_change(fill_method=None).dropna(how="all")
    if len(r) < 20:
        return []
    cm = r.corr()
    pairs = []
    cols = list(cm.columns)
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            v = cm.loc[a, b]
            if pd.notna(v) and abs(v) >= 0.5:
                pairs.append({"a": ASSETS.get(a, a), "b": ASSETS.get(b, b), "corr": round(float(v), 2)})
    return sorted(pairs, key=lambda x: -abs(x["corr"]))[:12]


def week_moves(prices: pd.DataFrame, since: datetime) -> list[str]:
    p = prices[prices.index >= pd.Timestamp(since)].dropna(how="all")
    out = []
    for a in p.columns:
        s = p[a].dropna()
        if len(s) > 1:
            out.append(f"{ASSETS.get(a, a)}: {(s.iloc[-1] / s.iloc[0] - 1) * 100:+.1f}%")
    return out


# ---------------------------------------------------------------- report
REPORT_SYSTEM = """You are a patient trading coach writing for a complete beginner. You get one week of logged \
market data: which news topics were busy, how prices moved after them, which assets moved together, plus \
sample headlines. Write the report in plain English for Telegram: no tables, no markdown symbols, short lines, \
under 3,000 characters. Sections:

WHAT HAPPENED THIS WEEK: 3 to 5 lines.
PATTERNS WORTH A LOOK: up to 5. For each: the pattern in one sentence, how many times it happened, and how \
much to trust it (with under 10 events, say clearly that it could be luck).
WHAT IS PROBABLY NOISE: 1 to 3 lines.
NEXT STEP: one line.

Never call a pattern proven. Explain any jargon in a few words. These are ideas to test, not orders.

Then, after a line containing only ===STRATEGIES===, output a JSON list (and nothing else) of up to 3 \
strategies the trader can test on PRICE DATA ONLY, as proxies for the patterns (the tester cannot read news). \
Each item: {"name", "description" (one plain sentence naming the pattern it tests), "side": "long"|"short", \
"timeframe": "1h"|"4h"|"1d", "symbols": [watchlist keys from the list given], "stop_pct", "target_pct", \
"max_bars", "conditions": [{"left": OPERAND, "op": ">"|"<"|"cross_above"|"cross_below", "right": OPERAND}]}. \
OPERAND is {"ind": NAME, "n": int (when needed), "k": number (bollinger only), "value": number (number only), \
"mult": number (optional)}. NAME is one of: price, open, high, low, volume, sma, ema, rsi, macd, macd_signal, \
bb_upper, bb_lower, atr, highest, lowest, vol_avg, change, number. Use [] if nothing fits."""


def _report_context(db: DB, since: datetime, pats: list[dict], corr: list[dict], moves: list[str],
                    watch_keys: list[str]) -> str:
    counts = topic_counts(db, since).sum()
    lines = [f"Watch period: {since:%Y-%m-%d %H:%M} UTC to now.", "",
             "HEADLINES PER TOPIC: " + ", ".join(f"{TOPICS[k][0]} {int(v)}" for k, v in counts.items()), "",
             "PRICE CHANGE OVER THE PERIOD:"] + moves + ["", "AFTER BUSY NEWS HOURS vs NORMAL (score above 2 or "
             "below -2 is notable; 'up' is the share of events followed by a rise):"]
    lines += [f"- {p['topic_label']} -> {p['asset_label']} next {p['hours']}h: {p['avg_after_pct']:+.2f}% vs normal "
              f"{p['avg_normal_pct']:+.2f}%, up {p['up_share']:.0%} of {p['events']} events, score {p['score']}"
              for p in pats[:25]] or ["(not enough events yet)"]
    lines += ["", "ASSETS THAT MOVED TOGETHER (hourly correlation):"]
    lines += [f"- {c['a']} and {c['b']}: {c['corr']}" for c in corr] or ["(not enough data)"]
    lines += ["", "SAMPLE HEADLINES PER TOPIC:"]
    for k in TOPICS:
        rows = db.query("SELECT title, source FROM watch_headlines WHERE hour >= ? AND topics LIKE ? "
                        "ORDER BY hour DESC LIMIT 4", (_hour(since), f'%"{k}"%'))
        if rows:
            lines.append(f"{TOPICS[k][0]}: " + " | ".join(r["title"] for r in rows))
    lines += ["", "WATCHLIST KEYS THE TESTER HAS PRICES FOR: " + ", ".join(watch_keys)]
    return "\n".join(lines)


def free_report(pats: list[dict], corr: list[dict], moves: list[str], why: str) -> str:
    lines = ["PATTERN REPORT (numbers only, no AI)", ""]
    lines += ["Biggest moves:"] + [f"- {m}" for m in moves[:8]]
    lines += ["", "After busy news hours:"]
    for p in pats[:6]:
        word = "rose" if p["avg_after_pct"] > p["avg_normal_pct"] else "fell"
        lines.append(f"- After {p['topic_label'].lower()} news, {p['asset_label']} {word} more than usual over the "
                     f"next {p['hours']}h ({p['avg_after_pct']:+.2f}% vs {p['avg_normal_pct']:+.2f}%, "
                     f"{p['events']} times). Small sample: could be luck.")
    if not pats:
        lines.append("- Not enough news bursts yet to compare. Give it a few more days.")
    if corr:
        lines += ["", "Moved together:"] + [f"- {c['a']} and {c['b']} ({c['corr']})" for c in corr[:5]]
    return "\n".join(lines + ["", why])


def report(scanner, prices: pd.DataFrame | None = None) -> str:
    db = scanner.db
    since = started_at(db) or start(db)
    try:
        prices = prices if prices is not None else hourly_prices()
    except Exception as e:  # noqa: BLE001
        return f"Couldn't get price history from Yahoo right now ({str(e)[:100]}). Try /patterns again later."
    pats = find_patterns(topic_counts(db, since), prices[prices.index >= pd.Timestamp(since) - pd.Timedelta(hours=1)])
    corr, moves = correlations(prices, since), week_moves(prices, since)
    head = f"Market watch report ({(datetime.now(timezone.utc) - since).days + 1} days of data)\n\n"
    blocked = analyst.ai_blocked(db)
    if blocked:
        return head + free_report(pats, corr, moves, blocked)
    keys = [i.key for i in scanner.s.instruments if i.market != "options"]
    try:
        text = analyst.ai_chat(db, REPORT_SYSTEM, [{"role": "user", "content":
                                                    _report_context(db, since, pats, corr, moves, keys)}], 6000)
    except Exception as e:  # noqa: BLE001
        return head + free_report(pats, corr, moves, f"The AI was unavailable ({str(e)[:100]}).")
    body, _, js = text.partition("===STRATEGIES===")
    saved = save_strategies(db, js, keys)
    tail = (f"\n\nSaved {len(saved)} idea(s) to My strategies on the dashboard: " + ", ".join(saved) +
            ". Open each one and press Test to see how it did on past prices." if saved else "")
    return head + body.strip() + tail + "\n\nIdeas to test, not orders. Every trade still needs your Approve tap."


def save_strategies(db: DB, js: str, keys: list[str]) -> list[str]:
    from . import strategies
    m = re.search(r"\[.*\]", js or "", re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    names = []
    for it in items[:3]:
        if not isinstance(it, dict):
            continue
        it["symbols"] = [s for s in it.get("symbols") or [] if s in keys]
        it["name"] = ("Pattern: " + str(it.get("name") or "idea"))[:80]
        it["watch"] = False
        try:
            strategies.save(db, it)
            names.append(it["name"])
        except Exception as e:  # noqa: BLE001  (bad indicator, timeframe ...)
            log.info("skipped AI strategy %r: %s", it.get("name"), e)
    return names


# ---------------------------------------------------------------- daily digest
DIGEST_SYSTEM = """Summarise today's market news for a beginner trader in plain English, for Telegram: no markdown, \
under 900 characters. Three short parts: the 2 or 3 stories that mattered (US politics, the Fed, oil, metals), \
how prices reacted, and one thing to watch tomorrow. Only use the data given."""


def digest(scanner) -> str:
    db = scanner.db
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    counts = topic_counts(db, since).sum()
    heads = db.query("SELECT title, topics FROM watch_headlines WHERE hour >= ? AND topics != '[]' "
                     "ORDER BY hour DESC LIMIT 40", (_hour(since),))
    try:
        moves = week_moves(hourly_prices("5d"), since)
    except Exception:  # noqa: BLE001
        moves = []
    s = started_at(db)
    day = (datetime.now(timezone.utc) - s).days + 1 if s else 1
    head = f"Market watch, day {min(day, days())} of {days()}\n\n"
    ctx = ("TOPIC COUNTS: " + ", ".join(f"{TOPICS[k][0]} {int(v)}" for k, v in counts.items())
           + "\nPRICES OVER 24H:\n" + "\n".join(moves) + "\nHEADLINES:\n" + "\n".join(h["title"] for h in heads))
    if analyst.ai_blocked(db) is None:
        try:
            return head + analyst.ai_chat(db, DIGEST_SYSTEM, [{"role": "user", "content": ctx}], 1500)
        except Exception as e:  # noqa: BLE001
            log.info("digest AI failed: %s", e)
    top = ", ".join(f"{TOPICS[k][0]} {int(v)}" for k, v in counts.sort_values(ascending=False).items() if v)
    return head + f"Most covered today: {top or 'quiet'}\n" + "\n".join(moves[:8])


# ---------------------------------------------------------------- Telegram + schedule
class MarketWatch:
    def __init__(self, scanner, telegram=None):
        self.scanner, self.tg = scanner, telegram
        ensure_schema(scanner.db)

    def register(self) -> None:
        self.tg.register_command("watch", self.on_watch)
        self.tg.register_command("patterns", self.on_patterns)

    def _send(self, text: str) -> None:
        if self.tg is not None:
            self.tg.send(text)

    def on_watch(self, text: str) -> str:
        if "restart" in text.lower():
            start(self.scanner.db)
            return f"Market watch restarted. I'll log the news every hour and report in {days()} days."
        return status(self.scanner.db)

    def on_patterns(self, _text: str) -> str:
        import threading

        def work():
            try:
                self._send(report(self.scanner))
            except Exception as e:  # noqa: BLE001
                log.warning("pattern report failed: %s", e)
                self._send(f"Pattern report failed: {e}")
        threading.Thread(target=work, name="watch-report", daemon=True).start()
        return "Lining up the news against prices. About a minute..."

    def hourly(self) -> None:
        db = self.scanner.db
        try:
            tick(db)
        except Exception as e:  # noqa: BLE001
            log.warning("watch tick failed: %s", e)
            return
        now_local = datetime.now()
        if now_local.hour == int(env("WATCH_DIGEST_HOUR", "21")) and _meta(db, "digest_day") != str(now_local.date()):
            _set_meta(db, "digest_day", str(now_local.date()))
            self._send(digest(self.scanner))
        s = started_at(db)
        if s and not _meta(db, "reported") and datetime.now(timezone.utc) - s >= timedelta(days=days()):
            _set_meta(db, "reported", datetime.now(timezone.utc).isoformat())
            self._send(report(self.scanner))
