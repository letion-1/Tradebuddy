"""Market intelligence for the analyst: headlines, social chatter and mood gauges.

Everything here is free except X (Twitter), which is off unless X_BEARER_TOKEN is set and
has its own daily post cap. Every fetch is best-effort: a source that fails or is blocked
is skipped and named in `Intel.failed`, so one dead feed never stops an update.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape

import requests

from ..config import env
from . import news

log = logging.getLogger("intel")
UA = {"User-Agent": "Tradebuddy/1.0 (personal market dashboard)"}

RSS_FEEDS = {
    "CNBC Markets": "https://www.cnbc.com/id/20910258/device/rss/rss.html",
    "CNBC World": "https://www.cnbc.com/id/100727362/device/rss/rss.html",
    "Yahoo Finance": "https://finance.yahoo.com/news/rssindex",
    "MarketWatch": "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "FXStreet": "https://www.fxstreet.com/rss/news",
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "Investing.com": "https://www.investing.com/rss/news_25.rss",
    "CNBC Politics": "https://www.cnbc.com/id/10000113/device/rss/rss.html",
    "CNBC Energy": "https://www.cnbc.com/id/19836768/device/rss/rss.html",
    "OilPrice.com": "https://oilprice.com/rss/main",
    "Mining.com": "https://www.mining.com/feed/",
}
SUBREDDITS = ["wallstreetbets", "stocks", "investing", "Forex", "CryptoCurrency", "economics"]


@dataclass
class Headline:
    title: str
    source: str
    published: str | None = None
    url: str | None = None


@dataclass
class SocialPost:
    text: str
    source: str            # "Reddit r/stocks", "StockTwits $NVDA", "X"
    score: int = 0         # upvotes / likes
    sentiment: str | None = None   # "Bullish" / "Bearish" when the platform tags it


@dataclass
class Intel:
    headlines: list[Headline] = field(default_factory=list)
    social: list[SocialPost] = field(default_factory=list)
    stocktwits: dict[str, dict] = field(default_factory=dict)   # symbol -> {bull, bear, msgs}
    trending: list[str] = field(default_factory=list)
    fear_greed: dict | None = None
    calendar: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", unescape(s or ""))).strip()


def _get(url: str, **kw) -> requests.Response:
    r = requests.get(url, headers=UA, timeout=12, **kw)
    r.raise_for_status()
    return r


# ---------------------------------------------------------------- news
def rss(name: str, url: str, limit: int = 8) -> list[Headline]:
    root = ET.fromstring(_get(url).content)
    out = []
    for item in root.iter():
        if item.tag.split("}")[-1] not in ("item", "entry"):
            continue
        get = {c.tag.split("}")[-1]: c for c in item}
        title = _clean(get["title"].text if "title" in get else "")
        if not title:
            continue
        link = get.get("link")
        link = (link.text or link.get("href")) if link is not None else None
        when = None
        for k in ("pubDate", "published", "updated"):
            if k in get and get[k].text:
                try:
                    when = parsedate_to_datetime(get[k].text).astimezone(timezone.utc).isoformat()
                except Exception:  # noqa: BLE001
                    try:
                        when = datetime.fromisoformat(get[k].text.replace("Z", "+00:00")).isoformat()
                    except Exception:  # noqa: BLE001
                        pass
                break
        out.append(Headline(title, name, when, link))
        if len(out) >= limit:
            break
    return out


def finnhub_general(limit: int = 10) -> list[Headline]:
    out = []
    for cat in ("general", "forex", "crypto"):
        for i in (news._finnhub("/news", category=cat) or [])[:limit]:
            ts = datetime.fromtimestamp(i.get("datetime", 0), timezone.utc).isoformat()
            out.append(Headline(_clean(i.get("headline", "")), f"Finnhub/{i.get('source', cat)}", ts, i.get("url")))
    return out


def econ_calendar(hours_ahead: int = 36) -> list[str]:
    now = datetime.now(timezone.utc)
    out = []
    for e in news._econ_calendar(int(time.time() // 3600)):
        if e.get("impact") != "High":
            continue
        try:
            ts = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
        except Exception:  # noqa: BLE001
            continue
        hrs = (ts - now).total_seconds() / 3600
        if -6 <= hrs <= hours_ahead:
            when = "already out" if hrs < 0 else f"in {hrs:.0f}h"
            extra = f" (forecast {e.get('forecast')}, prior {e.get('previous')})" if e.get("forecast") else ""
            out.append(f"{e.get('country')} {e.get('title')} {when}{extra}")
    return out[:10]


# ---------------------------------------------------------------- social
def reddit(sub: str, limit: int = 8) -> list[SocialPost]:
    j = _get(f"https://www.reddit.com/r/{sub}/hot.json", params={"limit": limit + 2}).json()
    out = []
    for c in j.get("data", {}).get("children", []):
        d = c.get("data", {})
        if d.get("stickied"):
            continue
        out.append(SocialPost(_clean(d.get("title", "")), f"Reddit r/{sub}", int(d.get("score", 0))))
    return out[:limit]


def stocktwits(symbol: str) -> dict:
    """Bullish/bearish tags on the latest ~30 StockTwits messages for one symbol."""
    j = _get(f"https://api.stocktwits.com/api/2/streams/symbol/{symbol}.json").json()
    bull = bear = 0
    msgs = []
    for m in j.get("messages", []):
        s = ((m.get("entities") or {}).get("sentiment") or {}).get("basic")
        bull += s == "Bullish"
        bear += s == "Bearish"
        if len(msgs) < 3:
            msgs.append(SocialPost(_clean(m.get("body", ""))[:200], f"StockTwits ${symbol}",
                                   int((m.get("likes") or {}).get("total", 0)), s))
    return {"bull": bull, "bear": bear, "msgs": msgs}


def stocktwits_trending() -> list[str]:
    j = _get("https://api.stocktwits.com/api/2/trending/symbols.json").json()
    return [s.get("symbol") for s in j.get("symbols", [])][:15]


def fear_greed() -> dict:
    d = _get("https://api.alternative.me/fng/", params={"limit": 2}).json()["data"]
    return {"value": int(d[0]["value"]), "label": d[0]["value_classification"],
            "yesterday": int(d[1]["value"]) if len(d) > 1 else None}


# ---------------------------------------------------------------- X (paid, optional)
_x_lock = threading.Lock()
_x_last: dict = {"at": 0.0, "posts": []}


def x_posts_used_today(db) -> int:
    day = datetime.now(timezone.utc).date().isoformat()
    r = db.one("SELECT posts FROM x_usage WHERE day=?", (day,))
    return r["posts"] if r else 0


def x_search(db, query: str | None = None) -> list[SocialPost]:
    """X recent search. Billed per post returned, so it is capped by X_MAX_POSTS_PER_DAY.

    Reads are spread evenly over the day (30 posts a day, 10 at a time = every 8 hours). In between,
    the posts from the last read are reused for free."""
    token = env("X_BEARER_TOKEN")
    if not token:
        return []
    cap = int(env("X_MAX_POSTS_PER_DAY", "30"))
    per_call = max(10, min(100, int(env("X_POSTS_PER_UPDATE", "10"))))
    gap_s = 86400 / max(1, cap // per_call)
    with _x_lock:
        if _x_last["at"] and time.time() - _x_last["at"] < gap_s:
            return _x_last["posts"]
        used = x_posts_used_today(db)
        if used + per_call > cap:
            log.info("X daily cap reached (%d/%d), skipping", used, cap)
            return _x_last["posts"]
        q = query or env("X_QUERY", "(stocks OR forex OR bitcoin OR fed OR earnings) lang:en -is:retweet min_likes:50")
        r = requests.get("https://api.x.com/2/tweets/search/recent", timeout=15,
                         headers={"Authorization": f"Bearer {token}"},
                         params={"query": q, "max_results": per_call, "tweet.fields": "public_metrics"})
        r.raise_for_status()
        data = r.json().get("data", [])
        day = datetime.now(timezone.utc).date().isoformat()
        db.execute("INSERT INTO x_usage(day, posts) VALUES(?, ?) "
                   "ON CONFLICT(day) DO UPDATE SET posts = posts + excluded.posts", (day, len(data)))
        posts = [SocialPost(_clean(t.get("text", ""))[:240], "X",
                            int((t.get("public_metrics") or {}).get("like_count", 0))) for t in data]
        _x_last.update(at=time.time(), posts=posts)
    return posts


# ---------------------------------------------------------------- gather everything
_cache: dict = {"at": 0.0, "intel": None}
_cache_lock = threading.Lock()


def gather(db=None, stock_symbols: list[str] | None = None, max_age_s: int = 600) -> Intel:
    """Fetch every free source in parallel. Cached for 10 minutes so repeated asks cost nothing."""
    with _cache_lock:
        if _cache["intel"] is not None and time.time() - _cache["at"] < max_age_s:
            return _cache["intel"]
    intel = Intel()
    symbols = (stock_symbols or ["SPY", "QQQ", "NVDA", "TSLA", "BTC.X", "ETH.X"])[:8]

    jobs: dict[str, callable] = {f"news:{n}": (lambda n=n, u=u: rss(n, u)) for n, u in RSS_FEEDS.items()}
    jobs["news:Finnhub"] = finnhub_general
    jobs.update({f"reddit:{s}": (lambda s=s: reddit(s)) for s in SUBREDDITS})
    jobs.update({f"stocktwits:{s}": (lambda s=s: stocktwits(s)) for s in symbols})
    jobs["stocktwits:trending"] = stocktwits_trending
    jobs["fear_greed"] = fear_greed
    jobs["calendar"] = econ_calendar
    if db is not None and env("X_BEARER_TOKEN"):
        jobs["x"] = lambda: x_search(db)

    def run(item):
        name, fn = item
        try:
            return name, fn(), None
        except Exception as e:  # noqa: BLE001
            return name, None, f"{type(e).__name__}: {str(e)[:80]}"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(run, jobs.items()))

    seen = set()
    for name, val, err in results:
        if err:
            intel.failed.append(name)
            log.info("intel %s failed: %s", name, err)
            continue
        kind = name.split(":")[0]
        if kind == "news":
            for h in val:
                k = h.title.lower()[:70]
                if k not in seen:
                    seen.add(k)
                    intel.headlines.append(h)
        elif kind in ("reddit", "x"):
            intel.social += val
        elif name == "stocktwits:trending":
            intel.trending = val
        elif kind == "stocktwits":
            sym = name.split(":", 1)[1]
            intel.stocktwits[sym] = {"bull": val["bull"], "bear": val["bear"]}
            intel.social += val["msgs"]
        elif name == "fear_greed":
            intel.fear_greed = val
        elif name == "calendar":
            intel.calendar = val

    intel.headlines.sort(key=lambda h: h.published or "", reverse=True)
    with _cache_lock:
        _cache.update(at=time.time(), intel=intel)
    return intel
