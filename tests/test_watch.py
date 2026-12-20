import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd

from ta import analyst, watch
from ta.db import DB
from ta.models import Instrument
from ta.sources import intel as intel_src


def scanner(tmp_path):
    db = DB(tmp_path / "w.db")
    insts = [Instrument("CL=F", "futures", "yfinance"), Instrument("XLE", "stocks", "alpaca")]
    return SimpleNamespace(db=db, s=SimpleNamespace(instruments=insts), bars={})


def test_topics():
    assert watch.topics_of("OPEC+ agrees to cut oil output as Trump weighs tariffs") == \
        ["us_politics", "tariffs_trade", "oil_energy"]
    assert watch.topics_of("Gold hits record as copper miners rally") == ["metals_mining"]
    assert watch.topics_of("Apple unveils new phone") == []


def test_tick_logs_new_headlines_once(tmp_path):
    db = DB(tmp_path / "w.db")
    now = datetime.now(timezone.utc)
    intel = intel_src.Intel(
        headlines=[intel_src.Headline("Fed's Powell signals rate cut", "CNBC", now.isoformat()),
                   intel_src.Headline("Old oil story", "X", (now - timedelta(days=3)).isoformat())],
        social=[intel_src.SocialPost("Gold to 5k", "Reddit r/stocks", 50)],
        stocktwits={"SPY": {"bull": 3, "bear": 1}}, fear_greed={"value": 40, "label": "Fear"})
    assert watch.tick(db, intel) == 1           # the 3-day-old story is skipped
    assert watch.tick(db, intel) == 0           # same headline again: not double counted
    assert watch.started_at(db) is not None
    counts = watch.topic_counts(db, now - timedelta(hours=2))
    assert counts["fed_rates"].sum() == 1
    snap = db.one("SELECT * FROM watch_snapshots")
    assert snap["fear_greed"] == 40 and snap["st_bull"] == 3 and json.loads(snap["reddit"]) == ["Gold to 5k"]
    assert "day 1 of 7" in watch.status(db)


def _synthetic(hours=24 * 7, seed=1):
    """Oil news bursts every ~20h, and crude rises 1% in the 4 hours after each one."""
    idx = pd.date_range("2026-12-01", periods=hours, freq="1h", tz="UTC")
    rng = np.random.default_rng(seed)
    rets = pd.DataFrame(rng.normal(0, 0.002, (hours, 2)), index=idx, columns=["CL=F", "GC=F"])
    counts = pd.DataFrame(0, index=idx, columns=list(watch.TOPICS))
    counts.loc[idx[np.arange(5, hours - 10, 20)], "metals_mining"] = 1   # never busy enough
    for t in range(5, hours - 10, 20):
        counts.iloc[t, list(watch.TOPICS).index("oil_energy")] = 6
        rets.iloc[t + 1:t + 5, 0] += 0.0025
    prices = 100 * (1 + rets).cumprod()
    return counts, prices


def test_find_patterns_spots_oil_effect():
    counts, prices = _synthetic()
    pats = watch.find_patterns(counts, prices)
    top = pats[0]
    assert (top["topic"], top["asset"], top["hours"]) == ("oil_energy", "CL=F", 4)
    assert top["avg_after_pct"] > 0.8 and top["up_share"] == 1.0 and top["events"] >= 7
    assert not any(p["topic"] == "metals_mining" for p in pats)


def test_report_with_ai_saves_valid_strategies(tmp_path, monkeypatch):
    sc = scanner(tmp_path)
    watch.start(sc.db)
    counts, prices = _synthetic()
    monkeypatch.setattr(watch, "topic_counts", lambda db, since: counts)
    monkeypatch.setattr(watch, "started_at", lambda db: prices.index[0].to_pydatetime())
    monkeypatch.setattr(analyst, "ai_blocked", lambda db: None)
    seen = {}

    def fake_chat(db, system, messages, max_tokens=6000):
        seen["ctx"] = messages[0]["content"]
        good = {"name": "Oil momentum", "description": "Tests oil news bursts.", "side": "long", "timeframe": "1h",
                "symbols": ["futures:CL=F", "stocks:NOPE"], "stop_pct": 1, "target_pct": 2, "max_bars": 4,
                "conditions": [{"left": {"ind": "change", "n": 2}, "op": ">", "right": {"ind": "number", "value": 0.5}}]}
        bad = {"name": "Broken", "conditions": [{"left": {"ind": "moon"}, "op": ">", "right": {"ind": "number"}}]}
        return "WHAT HAPPENED THIS WEEK: oil was busy.\n===STRATEGIES===\n" + json.dumps([good, bad])
    monkeypatch.setattr(analyst, "ai_chat", fake_chat)

    out = watch.report(sc, prices)
    assert "oil was busy" in out and "Saved 1 idea" in out and "Pattern: Oil momentum" in out
    assert "Oil and energy -> WTI crude oil next 4h" in seen["ctx"]
    assert "futures:CL=F" in seen["ctx"]
    from ta import strategies
    saved = strategies.list_all(sc.db)
    assert len(saved) == 1 and saved[0]["symbols"] == ["futures:CL=F"] and not saved[0]["watch"]


def test_report_without_ai_is_plain_numbers(tmp_path, monkeypatch):
    sc = scanner(tmp_path)
    counts, prices = _synthetic()
    monkeypatch.setattr(watch, "topic_counts", lambda db, since: counts)
    monkeypatch.setattr(watch, "started_at", lambda db: prices.index[0].to_pydatetime())
    monkeypatch.setattr(analyst, "ai_blocked", lambda db: "AI is off")
    out = watch.report(sc, prices)
    assert "numbers only" in out and "After oil and energy news, WTI crude oil rose" in out and "AI is off" in out


def test_hourly_sends_report_once_after_a_week(tmp_path, monkeypatch):
    sc = scanner(tmp_path)
    sent = []
    mw = watch.MarketWatch(sc, SimpleNamespace(send=sent.append, register_command=lambda *a: None))
    monkeypatch.setattr(watch, "tick", lambda db: 0)
    monkeypatch.setattr(watch, "report", lambda s: "REPORT")
    monkeypatch.setenv("WATCH_DIGEST_HOUR", "99")      # no digest in this test
    watch.start(sc.db)
    mw.hourly()
    assert sent == []
    watch._set_meta(sc.db, "started", (datetime.now(timezone.utc) - timedelta(days=7, hours=1)).isoformat())
    mw.hourly()
    mw.hourly()
    assert sent == ["REPORT"]
    assert "restarted" in mw.on_watch("/watch restart") and watch._meta(sc.db, "reported") == ""
