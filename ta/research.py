"""Investigates an anomaly before it reaches you: gathers supporting and conflicting
evidence, scores it, and writes a plain-language summary."""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np

from . import traders
from .db import DB
from .models import Alert, Evidence, Instrument
from .sources import news

PERIOD = {"crypto": "over 24h", "forex": "over 24h"}


def _fmt_pct(x: float) -> str:
    return f"{'up' if x >= 0 else 'down'} {abs(x):.1f}%"


def _ok(x) -> bool:
    return x is not None and not (isinstance(x, float) and np.isnan(x))


def investigate(db: DB, inst: Instrument, triggers: list[str], m: dict, *, th: dict,
                delay_min: int, volume_note: str, roll_note: str = "", contracts: list[dict] | None = None,
                fetch_news: bool = True) -> Alert:
    now = datetime.now(timezone.utc)
    ev: list[Evidence] = []
    con: list[Evidence] = []
    src = inst.source
    ts = now.isoformat()
    move = m.get("day_move_pct", 0.0)
    direction = 1 if (move or m.get("z_3bar", 0)) >= 0 else -1
    score = 0.0

    # --- volume & price ---------------------------------------------------
    if _ok(m.get("slot_rvol")):
        ev.append(Evidence(f"Volume is {m['slot_rvol']:.1f}x its usual level for this time of day"
                           + (f" (today so far: {m['cum_rvol']:.1f}x)" if _ok(m.get("cum_rvol")) else ""),
                           src, ts))
        score += min(25, max(0, (m["slot_rvol"] - 1) * 6))
    if "price_move" in triggers or abs(move) >= 1:
        ev.append(Evidence(f"Price is {_fmt_pct(move)} {PERIOD.get(inst.market, 'since the session open')}", src, ts))
    score += min(25, abs(m.get("z_3bar", 0)) * 5)
    if "volume_spike" in triggers and "price_move" in triggers:
        score += 10
    elif "price_move" in triggers and "volume_spike" not in triggers and _ok(m.get("slot_rvol")):
        con.append(Evidence("Price moved without unusual volume, so the move has weak participation", src, ts))
    elif "volume_spike" in triggers and "price_move" not in triggers:
        con.append(Evidence("Heavy volume but price has barely moved; could be absorption or a block trade", src, ts))

    # --- crypto derivatives -----------------------------------------------
    if "funding_extreme" in triggers:
        f = m["funding_8h_pct"]
        side = "longs" if f > 0 else "shorts"
        ev.append(Evidence(f"Perp funding is {f:.3f}% per 8h", src, ts))
        crowded_with_move = (f > 0) == (direction > 0)
        (con if crowded_with_move else ev).append(Evidence(
            f"{side.capitalize()} are paying to hold positions; crowded {side} raise squeeze risk", src, ts))
        score += 8
    if "oi_jump" in triggers:
        ev.append(Evidence(f"Open interest changed {m['oi_change_4h_pct']:+.1f}% in 4h, new leverage is entering", src, ts))
        score += 8
    if "large_trades" in triggers:
        share = m.get("large_trades_buy_share")
        side = f", {share * 100:.0f}% buyer-initiated" if _ok(share) else ""
        ev.append(Evidence(f"{int(m['large_trades'])} trades over ${th.get('large_trade_usd', 1e6) / 1e6:.0f}M"
                           f" (${m['large_trades_usd'] / 1e6:.1f}M total{side})", src, ts))
        score += 6

    # --- options ----------------------------------------------------------
    if contracts:
        for c in contracts:
            ev.append(Evidence(f"{c['volume']:,} {c['side']}s at {c['strike']:g} exp {c['expiry']} traded vs"
                               f" {c['open_interest']:,} open interest (IV {c['iv'] * 100:.0f}%)", src, ts))
        con.append(Evidence("A large options trade could be a hedge or one leg of a spread; direction is not certain",
                            "rule", ts))
        score += 12
    if "iv_spike" in triggers:
        ev.append(Evidence(f"ATM implied volatility {m['atm_iv'] * 100:.0f}% is in the top"
                           f" {100 - m['iv_percentile']:.0f}% of its tracked range", src, ts))
        score += 6

    # --- catalysts --------------------------------------------------------
    catalysts: list[Evidence] = []
    if fetch_news:
        if inst.market in ("stocks", "options"):
            e = news.earnings_today(inst.symbol)
            if e:
                catalysts.append(e)
        catalysts += news.news_for(inst)
        catalysts += news.econ_events_for(inst)
    if catalysts:
        ev += catalysts[:4]
        score += 10
    else:
        con.append(Evidence("No news or scheduled event found that explains the move", "research", ts))

    # --- tracked traders ---------------------------------------------------
    trader_bits = []
    for c in traders.recent_calls_on(db, inst.key, ts):
        aligned = (c["direction"] == "long") == (direction > 0)
        q = traders.quality(db, c["trader"], c["market"], c["strategy"])
        txt = (f"{c['trader']} ({c['strategy']}) posted a {c['direction']} call at {c['ref_price']:g}"
               f" on {c['called_at'][:16].replace('T', ' ')} UTC; track-record weight {q:.2f}")
        (ev if aligned else con).append(Evidence(txt, "trader tracking", c["called_at"], c.get("source_url")))
        score += (10 if aligned else -6) * q
        if aligned:
            trader_bits.append(c["trader"])

    # --- general caveats ---------------------------------------------------
    if _ok(m.get("move_in_atr")) and m["move_in_atr"] >= th.get("extended_atr", 2.5):
        con.append(Evidence(f"Price has already moved {m['move_in_atr']:.1f}x its average daily range;"
                            " much of the move may be done", "research", ts))
    if roll_note:
        con.append(Evidence(roll_note + "; volume and price jumps may be rollover mechanics", "rule", ts))
    if delay_min:
        con.append(Evidence(f"Data is about {delay_min} min delayed", src, ts))
    if inst.market in ("forex", "crypto") and volume_note:
        con.append(Evidence(volume_note, src, ts))

    score -= min(25, 5 * len(con)) + (5 if delay_min else 0)
    score = float(max(0, min(100, score)))

    # --- summary -----------------------------------------------------------
    name = inst.label or inst.symbol
    parts = []
    if _ok(m.get("slot_rvol")) and m["slot_rvol"] >= 1.5:
        parts.append(f"{name} volume is {m['slot_rvol']:.1f}x its usual level for this time of day, and its price is"
                     f" {_fmt_pct(move)} {PERIOD.get(inst.market, 'since the open')}.")
    else:
        parts.append(f"{name} is {_fmt_pct(move)} {PERIOD.get(inst.market, 'since the open')}.")
    if catalysts:
        parts.append(f"Likely catalyst: {catalysts[0].text.rstrip('.')}.")
    extra = [t for t in triggers if t not in ("volume_spike", "price_move")]
    if extra:
        parts.append("Also flagged: " + ", ".join(t.replace("_", " ") for t in extra) + ".")
    if trader_bits:
        parts.append(f"{len(trader_bits)} tracked trader{'s' if len(trader_bits) > 1 else ''} called this direction"
                     " before the move.")
    if con:
        parts.append(f"Caution: {con[0].text[0].lower() + con[0].text[1:]}.")
    parts.append("Needs further confirmation." if score < 70 else "Multiple signals agree.")

    headline = f"{name}: " + " + ".join(t.replace("_", " ") for t in triggers)
    return Alert(instrument_key=inst.key, market=inst.market, symbol=inst.symbol, kind="+".join(sorted(triggers)),
                 headline=headline, summary=" ".join(parts), score=round(score, 1), detected_at=ts,
                 price=m.get("price"), metrics={k: (None if not _ok(v) else round(float(v), 6)) for k, v in m.items()},
                 evidence=ev, conflicts=con, data_delay_min=delay_min, data_note=volume_note)
