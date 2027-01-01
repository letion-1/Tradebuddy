"""The dashboard assistant: a chat that teaches and advises, plus a plain-words read of any chart.

With OPENROUTER_API_KEY or ANTHROPIC_API_KEY it answers with the AI (same model, monthly cap and spend record as the Telegram
analyst). Without it, it still answers for free: a technical read of any symbol you name, definitions of
trading words, and the rule-based market summary.

It never places trades.
"""
from __future__ import annotations

import logging
import re

import numpy as np
import pandas as pd

from . import analyst, patterns, strategies
from .models import title_of
from .sources import intel as intel_src

log = logging.getLogger("assistant")

GLOSSARY = {
    "candle": "One bar on the chart covering a fixed time (say 1 hour). Its body runs from the open price to the "
              "close; the thin lines (wicks) show the high and low. Green = closed higher than it opened, red = lower.",
    "long": "Buying because you expect the price to go up. You profit if it rises.",
    "short": "Selling first because you expect the price to fall, buying back later. You profit if it drops.",
    "stop loss": "An order that closes your trade automatically if the price moves against you by a set amount. "
                 "It caps how much one trade can lose. Always use one.",
    "take profit": "An order that closes your trade automatically once it reaches your target profit.",
    "target": "The price where you plan to take profit.",
    "lot": "The trade size unit in MetaTrader. 1 lot of EUR/USD is 100,000 euros; 0.01 is a micro lot (1,000). "
           "Your hard limit here is 0.10 lot.",
    "spread": "The gap between the buy price and the sell price. You pay it on every trade, so it is a cost.",
    "volume": "How much was traded. A move on high volume is more meaningful than one on low volume.",
    "volatility": "How much the price swings. High volatility = bigger moves both ways, so more risk.",
    "trend": "The general direction over time. Higher highs and higher lows = uptrend; the opposite = downtrend.",
    "support": "A price level where buyers have stepped in before, so falls often pause there.",
    "resistance": "A price level where sellers have stepped in before, so rises often pause there.",
    "triple top": "Three peaks at about the same price. In our own test a 4th turn came 47% of the time after three, no "
                  "better than random charts (50%), so treat it as a level to watch, not a prediction.",
    "candlestick pattern": "A shape made by 1 to 3 candles, such as a hammer. It shows who was stronger, buyers or sellers. "
                           "In our test these shapes did not predict the next move.",
    "breakout": "When price moves above resistance (or below support) and keeps going.",
    "sma": "Simple Moving Average: the average close of the last n candles. Price above a rising SMA suggests an uptrend.",
    "ema": "Exponential Moving Average: like the SMA but weights recent candles more, so it reacts faster.",
    "rsi": "Relative Strength Index, 0 to 100. Above 70 = rose fast (overbought), below 30 = fell fast (oversold). "
           "It is a warning light, not a buy or sell button.",
    "macd": "Momentum indicator built from two EMAs. MACD above its signal line = momentum turning up.",
    "bollinger": "Bands drawn 2 standard deviations above and below a 20-candle average. Price outside them is stretched.",
    "atr": "Average True Range: how far price typically moves in one candle. Handy for placing stops.",
    "drawdown": "The drop from a high point of your account to a later low. Max drawdown = the worst such drop.",
    "win rate": "The share of trades that made money. A low win rate can still be profitable if winners are bigger than losers.",
    "profit factor": "Money won divided by money lost. Above 1 means it made money; above 1.5 is solid.",
    "backtest": "Testing a strategy on past prices to see how it would have done. Past results do not guarantee the future.",
    "paper trading": "Trading with pretend money to practise. The Paper tab here does that.",
    "demo account": "A broker account with fake money but real prices. Your MetaTrader account is a demo.",
    "leverage": "Borrowed buying power. It multiplies gains and losses. Beginners should keep it very low.",
    "risk per trade": "How much of your account you can lose on one trade. Many traders keep it at 1% or less.",
    "fear & greed": "A 0-100 mood gauge for crypto. Very high greed often comes before pullbacks; extreme fear before bounces.",
    "alert score": "Tradebuddy's 0-100 rating of how unusual and well-supported a market move is. 60+ gets sent to Telegram.",
}

SYSTEM = """You are Tradebuddy, a friendly trading coach and market assistant inside the person's dashboard. \
The person has NEVER traded before. Teach as you advise: define any trading word the first time you use it, \
keep sentences short, and use small concrete examples with the numbers given.

You get a data snapshot: their watchlist prices, a technical read of symbols they mention, recent scanner \
alerts, their own saved strategies with test results, news and social mood. Use only that data for prices and \
levels; never invent a number. If the data is missing, say so.

When they ask about a trade: give a clear view (buy, sell or wait), the reason, where a stop loss would go, \
what would prove the idea wrong, and how big the risk is in plain money terms where possible. Waiting is often \
the right answer. Remind them gently that everything runs on a demo account and every real order needs their \
Approve tap, with hard limits (max 0.10 lot, daily loss cap). Never promise returns.

Format: plain text for a chat bubble. Short paragraphs, "- " bullets, no tables, no # headings. Under 350 words \
unless they ask for detail."""


# ---------------------------------------------------------------- plain-words technical read
def technical_read(df: pd.DataFrame, timeframe: str = "1h") -> dict:
    """A few numbers that matter, each with what it means. df = 5-minute bars from the scanner."""
    d = strategies.resample(df, timeframe)
    if len(d) < 20:
        return {"items": [], "summary": "Not enough candles yet. Wait for a few scans."}
    c = d["close"]
    last = float(c.iloc[-1])
    items, score = [], 0
    n_slow = 50 if len(d) >= 60 else 20
    sma = c.rolling(n_slow).mean()
    if not np.isnan(sma.iloc[-1]):
        above = last > sma.iloc[-1]
        slope = sma.iloc[-1] - sma.iloc[-6] if len(sma.dropna()) > 6 else 0
        score += 1 if above and slope > 0 else -1 if not above and slope < 0 else 0
        trend = ("Uptrend" if above and slope > 0 else "Downtrend" if not above and slope < 0 else "Sideways / unclear")
        items.append({"label": "Trend", "value": trend,
                      "why": f"Price is {'above' if above else 'below'} its {n_slow}-candle average "
                             f"({sma.iloc[-1]:.6g}), which is {'rising' if slope > 0 else 'falling'}."})
    rsi = strategies._rsi(c, 14).iloc[-1]
    if not np.isnan(rsi):
        state = "Overbought (rose fast)" if rsi > 70 else "Oversold (fell fast)" if rsi < 30 else "Neutral"
        items.append({"label": "RSI(14)", "value": f"{rsi:.0f} · {state}",
                      "why": "Above 70 often means a pause or pullback is due, below 30 a bounce. It is a warning, not a signal on its own."})
    tr = pd.concat([d["high"] - d["low"], (d["high"] - c.shift()).abs(), (d["low"] - c.shift()).abs()], axis=1).max(axis=1)
    atr = float(tr.rolling(14).mean().iloc[-1])
    if atr == atr:
        items.append({"label": "Typical move per candle", "value": f"{atr:.6g} ({atr / last * 100:.2f}%)",
                      "why": f"A stop closer than this is likely to get hit by normal noise. 1.5 x this is {1.5 * atr:.6g}."})
    look = d.iloc[-min(len(d), 100):]
    hi, lo = float(look["high"].max()), float(look["low"].min())
    pos = (last - lo) / (hi - lo) * 100 if hi > lo else 50
    items.append({"label": "Recent range", "value": f"{lo:.6g} to {hi:.6g}",
                  "why": f"Price sits {pos:.0f}% of the way up its range of the last {len(look)} candles. "
                         "Near the top can act as resistance, near the bottom as support."})
    if len(df) > 288:
        ch = (float(df["close"].iloc[-1]) / float(df["close"].iloc[-289]) - 1) * 100
        items.append({"label": "24h change", "value": f"{ch:+.2f}%", "why": "Move over the last 24 hours."})
        score += 1 if ch > 1 else -1 if ch < -1 else 0
    if rsi == rsi:
        score += -1 if rsi > 75 else 1 if rsi < 25 else 0
    mood = "leaning up" if score >= 2 else "leaning down" if score <= -2 else "mixed"
    return {"items": items, "price": last, "timeframe": timeframe,
            "summary": f"On {timeframe} candles the picture is {mood}. This is a description of the chart, not advice."}


# ---------------------------------------------------------------- symbol lookup in free text
def mentioned_keys(scanner, text: str) -> list[str]:
    t = text.upper().replace("/", "").replace("_", "").replace("-", "")
    words = set(re.findall(r"[A-Z0-9=.]+", t))
    aliases = {"BITCOIN": "BTC", "ETHEREUM": "ETH", "SOLANA": "SOL", "GOLD": "GC=F", "XAU": "GC=F", "OIL": "CL=F", "CRUDE": "CL=F",
               "EURO": "EURUSD", "POUND": "GBPUSD", "YEN": "USDJPY", "NASDAQ": "NQ=F", "S&P": "ES=F", "SP500": "ES=F",
               "APPLE": "AAPL", "NVIDIA": "NVDA", "TESLA": "TSLA", "MICROSOFT": "MSFT"}
    words |= {v for k, v in aliases.items() if k in t}
    out = []
    for inst in scanner.s.instruments:
        if inst.market == "options":
            continue
        sym = inst.symbol.upper().replace("/", "").replace("_", "")
        base = inst.symbol.split("/")[0].upper()
        label = (inst.label or "").upper()
        if sym in words or base in words or (inst.mt5_name and inst.mt5_name.upper() in words) or (inst.market == "futures" and label and label in t):
            out.append(inst.key)
    return out[:4]


def glossary_hits(text: str) -> list[tuple[str, str]]:
    t = text.lower()
    return [(k, v) for k, v in GLOSSARY.items() if re.search(rf"\b{re.escape(k)}\b", t)][:3]


# ---------------------------------------------------------------- answer
def _context(scanner, question: str, keys: list[str]) -> str:
    parts = [analyst.build_context(scanner, intel_src.gather(scanner.db, analyst._stock_symbols(scanner)))]
    for key in keys:
        df = scanner.bars.get(key)
        if df is None:
            continue
        for tf in ("15m", "1h", "4h"):
            r = technical_read(df, tf)
            parts.append(f"\nTECHNICAL READ {key} {tf}: " + "; ".join(f"{i['label']}: {i['value']}" for i in r["items"]))
            done = patterns.finished(strategies.resample(df, tf), strategies.TIMEFRAMES[tf])
            parts.append(f"CHART PATTERNS {key} {tf}: {patterns.summary(done)}")
    strats = strategies.list_all(scanner.db)[:6]
    if strats:
        parts.append("\nTHEIR SAVED STRATEGIES:")
        parts += [f"- {s['name']}: {s['rules_text']}" for s in strats]
    return "\n".join(parts)


def free_answer(scanner, question: str, keys: list[str], why: str) -> str:
    out = []
    for k, v in glossary_hits(question):
        out.append(f"{k.upper()}: {v}")
    for key in keys:
        df = scanner.bars.get(key)
        if df is None:
            out.append(f"{title_of(key)}: no prices yet. Wait for the next scan.")
            continue
        r = technical_read(df, "1h")
        out.append(f"{title_of(key)} now {r.get('price', 0):.6g}\n" + "\n".join(f"- {i['label']}: {i['value']}. {i['why']}"
                                                                       for i in r["items"]) + f"\n{r['summary']}")
    if not out:
        q = question.lower()
        if any(w in q for w in ("market", "update", "today", "news", "mood")):
            intel = intel_src.gather(scanner.db, analyst._stock_symbols(scanner))
            out.append(analyst.rule_based(scanner, intel, " "))
        else:
            out.append("I can explain trading words (try \"what is a stop loss?\"), read the chart of any symbol on "
                       "your watchlist (try \"how does BTC look?\"), or give a market update (try \"market update\").")
    out.append(why)
    return "\n\n".join(out)


def answer(scanner, messages: list[dict]) -> dict:
    msgs = [{"role": m["role"], "content": str(m["content"])[:4000]} for m in messages[-12:]
            if m.get("role") in ("user", "assistant") and m.get("content")]
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    if not msgs or msgs[-1]["role"] != "user":
        raise ValueError("Send a question")
    question = msgs[-1]["content"]
    keys = mentioned_keys(scanner, " ".join(m["content"] for m in msgs if m["role"] == "user")[-1500:])
    blocked = analyst.ai_blocked(scanner.db)
    if blocked is None:
        try:
            ctx = _context(scanner, question, keys)
            first = dict(msgs[0])
            first["content"] = f"DATA SNAPSHOT (refreshed now):\n{ctx}\n\n---\n{first['content']}"
            if len(msgs) > 1:
                msgs[-1] = {"role": "user", "content": f"(Fresh data is in the first message.)\n{question}"}
            text = analyst.ai_chat(scanner.db, SYSTEM, [first] + msgs[1:], 2500)
            return {"reply": text, "by": analyst.ai_model(), "symbols": keys,
                    "status": analyst.claude_status(scanner.db)}
        except Exception as e:  # noqa: BLE001
            log.warning("assistant Claude call failed: %s", e)
            blocked = f"AI was unavailable ({str(e)[:120]}), so this is the free answer."
    return {"reply": free_answer(scanner, question, keys, blocked), "by": "free", "symbols": keys,
            "status": analyst.claude_status(scanner.db)}
