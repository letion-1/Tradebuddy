from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ta import analyst, assistant, strategies
from ta.db import DB
from ta.models import Instrument
from ta.sources.demo import DemoSource


def bars(closes, freq="1h"):
    idx = pd.date_range("2026-12-01", periods=len(closes), freq=freq, tz="UTC")
    c = np.array(closes, float)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.001, "low": np.minimum(o, c) * 0.999,
                         "close": c, "volume": 100.0}, index=idx)


def spec(**kw):
    base = {"name": "t", "side": "long", "timeframe": "1h", "stop_pct": 2, "target_pct": 3, "max_bars": 5,
            "conditions": [{"left": {"ind": "price"}, "op": "cross_above", "right": {"ind": "number", "value": 100}}]}
    base.update(kw)
    return strategies.clean_spec(base)


def test_cross_enters_next_open_and_hits_target():
    df = bars([99, 99, 101, 102, 104, 106, 106, 106])
    res = strategies.backtest(df, spec(), cost_pct=0.1)
    assert res["n"] == 1
    t = res["trades"][0]
    assert t["signal_ts"] == df.index[2].isoformat() and t["entry"] == df["open"].iloc[3]
    assert t["exit_reason"] == "target" and t["ret_pct"] == pytest.approx(3 - 0.1)


def test_stop_wins_when_a_candle_hits_both():
    df = bars([99, 101, 101, 101])
    df.iloc[2, df.columns.get_loc("high")] = 200
    df.iloc[2, df.columns.get_loc("low")] = 50
    t = strategies.backtest(df, spec())["trades"][0]
    assert t["exit_reason"] == "stop" and t["ret_pct"] == pytest.approx(-2)


def test_short_side_and_time_exit():
    df = bars([101, 101, 99, 98.5, 98.4, 98.3, 98.2, 98.1, 98, 98])
    s = spec(side="short", target_pct=50, stop_pct=50, max_bars=3,
             conditions=[{"left": {"ind": "price"}, "op": "cross_below", "right": {"ind": "number", "value": 100}}])
    t = strategies.backtest(df, s)["trades"][0]
    assert t["exit_reason"] == "time" and t["ret_pct"] > 0


def test_indicators_and_validation():
    df = bars(list(range(100, 160)))
    assert strategies.series(df, {"ind": "rsi", "n": 14}).iloc[-1] > 90
    assert strategies.series(df, {"ind": "highest", "n": 5}).iloc[-1] == pytest.approx(df["high"].iloc[-6:-1].max())
    with pytest.raises(ValueError):
        strategies.clean_spec({"conditions": []})
    with pytest.raises(ValueError):
        strategies.clean_spec({"conditions": [{"left": {"ind": "magic"}, "op": ">", "right": {"ind": "number"}}]})
    assert "RSI(14) crosses above 30" in strategies.describe(strategies.TEMPLATES[0])


def demo_scanner(tmp_path):
    db = DB(tmp_path / "t.db")
    insts = [Instrument("BTC/USDT", "crypto", "demo"), Instrument("EUR_USD", "forex", "demo")]
    src = DemoSource()
    b = {i.key: src.bars(i, 5, 22) for i in insts}
    for k, df in b.items():
        db.set_price(k, float(df["close"].iloc[-1]), df.index[-1].isoformat())
    costs = {"crypto": {"fee_bps": 10, "spread_bps": 4, "slippage_bps": 5}, "forex": {"fee_bps": 0, "spread_bps": 1.5}}
    return SimpleNamespace(db=db, bars=b, s=SimpleNamespace(instruments=insts, costs=costs, scan_interval_min=15))


def test_templates_run_on_demo_data_and_watch(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    sc = demo_scanner(tmp_path)
    for tpl in strategies.TEMPLATES:
        res = strategies.run_test(sc, strategies.clean_spec(tpl))
        assert res["verdict"]["title"] and len(res["per_symbol"]) == 2
    sid = strategies.save(sc.db, {**strategies.TEMPLATES[0], "watch": True})
    rev = strategies.review(sc, sid)
    assert rev["by"] == "free" and "OPENROUTER_API_KEY" in rev["review"]
    assert strategies.get(sc.db, sid)["last_review"] == rev["review"]
    # a strategy that is always true fires once per symbol, and only once
    always = {"name": "always", "watch": True, "timeframe": "5m",
              "conditions": [{"left": {"ind": "price"}, "op": ">", "right": {"ind": "number", "value": 0}}]}
    strategies.save(sc.db, always)
    sent = []
    assert len(strategies.check_watched(sc, sent.append)) == 2
    assert strategies.check_watched(sc, sent.append) == [] and len(sent) == 2


def test_assistant_free_mode_teaches_and_reads(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    sc = demo_scanner(tmp_path)
    r = assistant.answer(sc, [{"role": "user", "content": "what is a stop loss and how does bitcoin look?"}])
    assert r["by"] == "free" and "STOP LOSS" in r["reply"] and "crypto:BTC/USDT" in r["reply"]
    read = assistant.technical_read(sc.bars["crypto:BTC/USDT"], "1h")
    assert {i["label"] for i in read["items"]} >= {"Trend", "RSI(14)"}


def test_assistant_uses_claude_with_snapshot(tmp_path, monkeypatch):
    sc = demo_scanner(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    seen = {}

    def fake_chat(db, system, messages, max_tokens=0):
        seen.update(system=system, messages=messages)
        return "Wait for now."
    monkeypatch.setattr(analyst, "ai_chat", fake_chat)
    monkeypatch.setattr(assistant.intel_src, "gather", lambda *a, **k: assistant.intel_src.Intel())
    r = assistant.answer(sc, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
                              {"role": "user", "content": "should I buy EUR/USD?"}])
    assert r["reply"] == "Wait for now." and r["symbols"] == ["forex:EUR_USD"]
    assert "TECHNICAL READ forex:EUR_USD" in seen["messages"][0]["content"] and "NEVER traded" in seen["system"]


def test_ai_chat_routes_to_openrouter(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    monkeypatch.setattr(analyst, "openrouter_chat", lambda db, system, msgs, mt=0: f"OR:{msgs[-1]['content']}")
    db = DB(tmp_path / "t.db")
    assert analyst.ai_blocked(db) is None
    assert analyst.ai_chat(db, "sys", [{"role": "user", "content": "hi"}]) == "OR:hi"


def test_watch_catches_a_candle_that_finished_between_scans(tmp_path):
    sc = demo_scanner(tmp_path)
    key = next(iter(sc.bars))
    df = sc.bars[key].copy()
    df["close"] = 100.0
    df.iloc[-3, df.columns.get_loc("close")] = 120.0       # true for one 5-minute candle only
    sc.bars = {key: df}
    strategies.save(sc.db, {"name": "pop", "watch": True, "timeframe": "5m", "symbols": [key],
                            "conditions": [{"left": {"ind": "price"}, "op": ">", "right": {"ind": "number", "value": 110}}]})
    assert len(strategies.check_watched(sc)) == 1
    assert strategies.check_watched(sc) == []
