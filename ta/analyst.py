"""Market analyst: "market update" on Telegram, plus a timed briefing.

Pulls the scanner's prices and alerts, free news and social chatter (ta.sources.intel),
then asks Claude (directly or via OpenRouter) for a verdict and trade ideas. Without a key, or once the
monthly spending cap is reached, it falls back to a simple rule-based summary that costs nothing.

It never places trades. Ideas go to you as text; anything you want to trade still goes through
the normal proposal -> Approve flow and every hard limit in config/live.yaml.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

import pandas as pd

from .config import env
from .db import DB
from .sources import intel as intel_src

log = logging.getLogger("analyst")

# USD per million tokens (input, output). Source: platform.claude.com/docs/en/about-claude/pricing, Dec 2026.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5"}   # models that take server-side refusal fallbacks

SYSTEM = """You are the head of a small macro and cross-asset trading desk, writing a briefing for one \
retail trader who is a beginner. You get a snapshot of their watchlist (prices, 24h moves, the scanner's \
anomaly alerts), recent headlines, social chatter (Reddit, StockTwits, sometimes X) and mood gauges.

Write for Telegram: plain text, no markdown tables, no asterisks or #. Short lines. Under 2,800 characters.
Use exactly these sections:

VERDICT: one line, e.g. "Risk-off, medium confidence", then one sentence why.
WHAT'S DRIVING IT: 3 to 5 bullets ("- "), each naming its source (headline outlet, r/sub, StockTwits, alert).
TRADE IDEAS: up to 3, only for symbols in the watchlist. For each: symbol, buy or sell, entry zone, stop, \
target, timeframe, a one-line reason, and what would prove it wrong. Base levels on the prices given; never \
invent a price you were not given. If nothing is worth doing, say "No trade" and why: standing aside is a valid call.
RISK CHECK: events ahead, crowded trades, data that is thin or stale.

Rules: be specific and skeptical, like a hedge fund analyst. Social chatter is a crowd-positioning signal, \
not proof. Say plainly when sources disagree. Respect the trader's limits given in the data (max lot size, \
daily loss cap). Never promise returns. These are ideas, not orders: the trader approves every trade."""


# ---------------------------------------------------------------- spending cap
def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def spent_this_month(db: DB) -> float:
    r = db.one("SELECT usd FROM llm_spend WHERE month=?", (_month(),))
    return float(r["usd"]) if r else 0.0


def monthly_cap() -> float:
    return float(env("ANALYST_MONTHLY_CAP_USD", "5"))


def model_name() -> str:
    return env("ANALYST_MODEL", "claude-haiku-5-5")


def _record_spend(db: DB, usd: float) -> None:
    db.execute("INSERT INTO llm_spend(month, usd, calls) VALUES(?, ?, 1) ON CONFLICT(month) "
               "DO UPDATE SET usd = usd + excluded.usd, calls = calls + 1", (_month(), usd))


def cost_usd(model: str, usage) -> float:
    pin, pout = PRICES.get(model, PRICES["claude-opus-5-5"])   # unknown model: price it as the dearest
    inp = (getattr(usage, "input_tokens", 0) or 0) + 1.25 * (getattr(usage, "cache_creation_input_tokens", 0) or 0) \
        + 0.1 * (getattr(usage, "cache_read_input_tokens", 0) or 0)
    return (inp * pin + (getattr(usage, "output_tokens", 0) or 0) * pout) / 1e6


def provider() -> str | None:
    """Which AI service writes the briefing: ANTHROPIC_API_KEY wins, then OPENROUTER_API_KEY."""
    if env("ANTHROPIC_API_KEY"):
        return "anthropic"
    if env("OPENROUTER_API_KEY"):
        return "openrouter"
    return None


def openrouter_model() -> str:
    return env("OPENROUTER_MODEL", "anthropic/claude-haiku-5.5")


def claude_status(db: DB) -> str:
    p = provider()
    if p is None:
        return "AI off (no ANTHROPIC_API_KEY or OPENROUTER_API_KEY in .env)"
    model = model_name() if p == "anthropic" else f"{openrouter_model()} via OpenRouter"
    return f"{model}, ${spent_this_month(db):.2f} of ${monthly_cap():.2f} used this month"


# ---------------------------------------------------------------- snapshot of our own data
def _change_24h(df: pd.DataFrame | None) -> float | None:
    if df is None or df.empty:
        return None
    last_ts = df.index[-1]
    prior = df[df.index <= last_ts - pd.Timedelta(hours=24)]
    if prior.empty:
        prior = df.iloc[:1]
    ref = float(prior["close"].iloc[-1])
    return (float(df["close"].iloc[-1]) / ref - 1) * 100 if ref else None


def market_snapshot(scanner) -> list[str]:
    lines = []
    for inst in scanner.s.instruments:
        if inst.market == "options":
            continue
        px = scanner.db.get_price(inst.key)
        if px is None:
            continue
        ch = _change_24h(scanner.bars.get(inst.key))
        lines.append(f"{inst.market} {inst.symbol}: {px:.6g}" + (f" ({ch:+.1f}% 24h)" if ch is not None else ""))
    return lines


def recent_alerts(db: DB, hours: int = 12, limit: int = 8) -> list[str]:
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rows = db.query("SELECT symbol, market, headline, score, detected_at FROM alerts WHERE detected_at > ? "
                    "ORDER BY score DESC LIMIT ?", (since, limit))
    return [f"[{r['market']}] {r['headline']} (score {r['score']:.0f}, {r['detected_at'][11:16]} UTC)" for r in rows]


def _stock_symbols(scanner) -> list[str]:
    syms = [i.symbol for i in scanner.s.instruments if i.market == "stocks" and "." not in i.symbol]
    crypto = [i.symbol.split("/")[0] + ".X" for i in scanner.s.instruments if i.market == "crypto"]
    return (syms[:5] + crypto[:3]) or None


def _limits_line() -> str:
    try:
        from .live.trader import load_live_config
        lim = load_live_config().get("limits") or {}
        return (f"Trader's hard limits: max {lim.get('max_lot', 0.10)} lot per order, daily loss cap "
                f"{lim.get('daily_loss_limit', 150)} or {lim.get('daily_loss_limit_pct', 2.0)}%, demo account, "
                "approval required on every trade.")
    except Exception:  # noqa: BLE001
        return "Trader's hard limits: small size only, approval required on every trade."


def build_context(scanner, intel: intel_src.Intel) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    parts = [f"Time: {now}", _limits_line(), "", "WATCHLIST PRICES:"]
    parts += market_snapshot(scanner) or ["(no prices yet: the scanner has not finished its first run)"]
    parts += ["", "SCANNER ALERTS, LAST 12H:"] + (recent_alerts(scanner.db) or ["(none)"])
    if intel.fear_greed:
        fg = intel.fear_greed
        parts += ["", f"CRYPTO FEAR & GREED: {fg['value']} ({fg['label']}), yesterday {fg.get('yesterday')}"]
    if intel.stocktwits:
        parts += ["", "STOCKTWITS TAGS ON LATEST ~30 MESSAGES:"]
        parts += [f"${s}: {v['bull']} bullish / {v['bear']} bearish" for s, v in intel.stocktwits.items()]
    if intel.trending:
        parts.append("StockTwits trending: " + ", ".join(intel.trending))
    if intel.calendar:
        parts += ["", "HIGH-IMPACT ECONOMIC EVENTS:"] + intel.calendar
    parts += ["", "HEADLINES (newest first):"]
    parts += [f"- {h.title} [{h.source}{', ' + h.published[11:16] + ' UTC' if h.published else ''}]"
              for h in intel.headlines[:40]] or ["(none)"]
    social = sorted(intel.social, key=lambda p: p.score, reverse=True)[:30]
    parts += ["", "SOCIAL CHATTER (top by upvotes/likes):"]
    parts += [f"- [{p.source}{', ' + p.sentiment if p.sentiment else ''}, {p.score}] {p.text}" for p in social] or ["(none)"]
    if intel.failed:
        parts += ["", "Sources that failed this time: " + ", ".join(intel.failed)]
    return "\n".join(parts)


# ---------------------------------------------------------------- the two brains
def rule_based(scanner, intel: intel_src.Intel, why: str = "") -> str:
    """Free fallback: a simple tally, no AI."""
    votes, notes = [], []
    if intel.fear_greed:
        v = intel.fear_greed["value"]
        votes.append((v - 50) / 50)
        notes.append(f"Crypto Fear & Greed {v} ({intel.fear_greed['label']})")
    bull = sum(v["bull"] for v in intel.stocktwits.values())
    bear = sum(v["bear"] for v in intel.stocktwits.values())
    if bull + bear >= 10:
        votes.append((bull - bear) / (bull + bear))
        notes.append(f"StockTwits {bull} bullish vs {bear} bearish tags")
    score = sum(votes) / len(votes) if votes else 0
    mood = "Risk-on" if score > 0.15 else "Risk-off" if score < -0.15 else "Mixed"
    lines = [f"VERDICT: {mood} (simple tally, no AI)", ""]
    lines += [f"- {n}" for n in notes]
    alerts = recent_alerts(scanner.db, limit=4)
    if alerts:
        lines += ["", "SCANNER ALERTS:"] + [f"- {a}" for a in alerts]
    if intel.calendar:
        lines += ["", "EVENTS AHEAD:"] + [f"- {e}" for e in intel.calendar[:4]]
    lines += ["", "TOP HEADLINES:"] + [f"- {h.title} ({h.source})" for h in intel.headlines[:6]]
    top = sorted(intel.social, key=lambda p: p.score, reverse=True)[:3]
    if top:
        lines += ["", "LOUDEST ON SOCIAL:"] + [f"- {p.text[:120]} ({p.source})" for p in top]
    lines += ["", why or "Add OPENROUTER_API_KEY (or ANTHROPIC_API_KEY) to .env for AI verdicts and trade ideas."]
    return "\n".join(lines)


def claude_chat(db: DB, system: str, messages: list[dict], max_tokens: int = 6000) -> str:
    """One Claude call with the shared model, effort, spend record and fallback rules.
    Used by the Telegram analyst, the strategy reviewer and the dashboard assistant."""
    import anthropic

    model = model_name()
    kwargs = dict(model=model, max_tokens=max_tokens, system=system,
                  output_config={"effort": env("ANALYST_EFFORT", "medium")}, messages=messages)
    client = anthropic.Anthropic(timeout=120)
    if model in FALLBACK_MODELS:
        resp = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
    else:
        resp = client.messages.create(**kwargs)
    _record_spend(db, cost_usd(model, resp.usage))
    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude declined this request")
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    if not text:
        raise RuntimeError(f"empty answer (stop reason {resp.stop_reason})")
    return text


def openrouter_chat(db: DB, system: str, messages: list[dict], max_tokens: int = 6000) -> str:
    """OpenRouter's OpenAI-style chat endpoint. It reports the real charge in usage.cost (USD credits)."""
    import requests

    model = openrouter_model()
    r = requests.post("https://openrouter.ai/api/v1/chat/completions", timeout=120,
                      headers={"Authorization": f"Bearer {env('OPENROUTER_API_KEY')}",
                               "X-Title": "Tradebuddy"},
                      json={"model": model, "max_tokens": max_tokens,
                            "messages": [{"role": "system", "content": system}] + messages})
    if r.status_code == 402:
        raise RuntimeError("OpenRouter account is out of credit")
    r.raise_for_status()
    j = r.json()
    if j.get("error"):
        raise RuntimeError(str(j["error"].get("message", j["error"]))[:150])
    usage = j.get("usage") or {}
    cost = usage.get("cost")
    if cost is None:    # older responses: estimate from our own price table
        pin, pout = PRICES.get(model.split("/")[-1].replace(".", "-"), PRICES["claude-opus-5-5"])
        cost = ((usage.get("prompt_tokens") or 0) * pin + (usage.get("completion_tokens") or 0) * pout) / 1e6
    _record_spend(db, float(cost))
    text = ((j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    if not text.strip():
        raise RuntimeError(f"empty answer from {model}")
    return text.strip()


def ai_chat(db: DB, system: str, messages: list[dict], max_tokens: int = 6000) -> str:
    """One AI call through whichever service is set up (Anthropic first, then OpenRouter).
    Used by the Telegram analyst, the strategy reviewer and the dashboard assistant."""
    fn = claude_chat if provider() == "anthropic" else openrouter_chat
    return fn(db, system, messages, max_tokens)


def ai_model() -> str:
    return model_name() if provider() == "anthropic" else openrouter_model()


def ai_blocked(db: DB) -> str | None:
    """None when the AI can be called now, else a plain reason why not."""
    if provider() is None:
        return "AI is off (no OPENROUTER_API_KEY or ANTHROPIC_API_KEY in .env), so this is the free answer."
    if spent_this_month(db) >= monthly_cap():
        return (f"AI is paused: this month's ${monthly_cap():.2f} cap is used up. "
                "Raise ANALYST_MONTHLY_CAP_USD in .env to resume.")
    return None


def _briefing_ask(context: str, question: str | None) -> list[dict]:
    ask = (f"The trader asks: {question}\nAnswer that first, using the data, then give the briefing."
           if question else "Give the market briefing now.")
    return [{"role": "user", "content": f"{context}\n\n{ask}"}]


def ask_claude(db: DB, context: str, question: str | None = None) -> str:
    return claude_chat(db, SYSTEM, _briefing_ask(context, question))


def ask_openrouter(db: DB, context: str, question: str | None = None) -> str:
    return openrouter_chat(db, SYSTEM, _briefing_ask(context, question))


# ---------------------------------------------------------------- entry points
_busy = threading.Lock()


def market_update(scanner, question: str | None = None) -> str:
    intel = intel_src.gather(scanner.db, _stock_symbols(scanner))
    head = f"Market update {datetime.now(timezone.utc).strftime('%H:%M UTC')}\n\n"
    p = provider()
    if p is None:
        return head + rule_based(scanner, intel)
    if spent_this_month(scanner.db) >= monthly_cap():
        return head + rule_based(scanner, intel, f"The AI is paused: this month's ${monthly_cap():.2f} cap is "
                                                 "used up. Raise ANALYST_MONTHLY_CAP_USD in .env to resume.")
    try:
        ask = ask_claude if p == "anthropic" else ask_openrouter
        body = ask(scanner.db, build_context(scanner, intel), question)
    except Exception as e:  # noqa: BLE001  (bad key, no credit, network, refusal)
        log.warning("AI analyst (%s) failed: %s", p, e)
        return head + rule_based(scanner, intel, f"The AI was unavailable ({str(e)[:120]}), so this is the free summary.")
    foot = f"\n\nIdeas only. Nothing is placed without your Approve tap. ({claude_status(scanner.db)})"
    return head + body + foot


class TelegramAnalyst:
    """Hooks the analyst into the shared Telegram poller (ta.telegram_bot.TelegramButtons)."""

    HELP = ("Commands:\n"
            "market update  or  /update : verdict and trade ideas now\n"
            "/ask <question> : e.g. /ask is gold a buy this week?\n"
            "/spend : what the AI has cost this month\n"
            "/watch : the week-long market watch so far (/watch restart starts over)\n"
            "/patterns : what the news did to prices, plus ideas to test\n"
            "/tweet : write a tweet for you to post on X (or /tweet gold for a topic)")

    def __init__(self, scanner, telegram):
        self.scanner, self.tg = scanner, telegram

    def register(self) -> None:
        for name in ("update", "market", "brief"):
            self.tg.register_command(name, self.on_update)
        self.tg.register_command("ask", self.on_ask)
        self.tg.register_command("spend", lambda _t: f"AI analyst: {claude_status(self.scanner.db)}")
        self.tg.register_command("help", lambda _t: self.HELP)
        self.tg.register_command("start", lambda _t: self.HELP)

    def _run_async(self, question: str | None) -> str:
        """The poller waits for our reply, so do the slow part in a thread and answer later."""
        if not _busy.acquire(blocking=False):
            return "Already working on an update, one moment."

        def work():
            try:
                self.tg.send(market_update(self.scanner, question))
            except Exception as e:  # noqa: BLE001
                log.warning("market update failed: %s", e)
                self.tg.send(f"Market update failed: {e}")
            finally:
                _busy.release()
        threading.Thread(target=work, name="market-update", daemon=True).start()
        return "Scanning news, social and your markets. About 30 seconds..."

    def on_update(self, text: str) -> str | None:
        word = text.split(maxsplit=1)[0].lstrip("/").lower()
        if word == "market" and "update" not in text.lower():
            return None
        return self._run_async(None)

    def on_ask(self, text: str) -> str:
        q = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        return self._run_async(q) if q else "Type your question after /ask, e.g. /ask should I buy NVDA?"

    def scheduled(self) -> None:
        """Timed briefing, skipped during quiet hours (local PC time)."""
        quiet = env("MARKET_UPDATE_QUIET_HOURS", "")       # e.g. 23-7
        if quiet and "-" in quiet:
            a, b = (int(x) for x in quiet.split("-", 1))
            h = datetime.now().hour
            if (a <= h or h < b) if a > b else (a <= h < b):
                return
        self._run_async(None)
