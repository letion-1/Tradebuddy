from types import SimpleNamespace

import pandas as pd
import pytest

from ta import analyst
from ta.db import DB
from ta.models import Instrument
from ta.sources import intel as intel_src

RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Fed holds rates &amp; signals cuts</title><link>https://x.test/a</link>
<pubDate>Sun, 20 Dec 2026 21:00:00 GMT</pubDate></item>
<item><title>  </title></item>
<item><title>Oil jumps 3%</title></item>
</channel></rss>"""


def fake_scanner(tmp_path):
    db = DB(tmp_path / "t.db")
    inst = Instrument("BTC/USDT", "crypto", "ccxt")
    idx = pd.date_range("2026-12-19 20:00", periods=300, freq="5min", tz="UTC")
    df = pd.DataFrame({"close": [100.0] * 299 + [110.0]}, index=idx)
    db.set_price(inst.key, 110.0, idx[-1].isoformat())
    return SimpleNamespace(db=db, s=SimpleNamespace(instruments=[inst]), bars={inst.key: df})


def sample_intel():
    return intel_src.Intel(
        headlines=[intel_src.Headline("Fed holds rates", "CNBC", "2026-12-20T21:00:00+00:00")],
        social=[intel_src.SocialPost("BTC to the moon", "Reddit r/CryptoCurrency", 900)],
        stocktwits={"BTC.X": {"bull": 20, "bear": 5}},
        fear_greed={"value": 72, "label": "Greed", "yesterday": 65},
        failed=["reddit:stocks"])


def test_rss_parsing(monkeypatch):
    monkeypatch.setattr(intel_src, "_get", lambda url, **kw: SimpleNamespace(content=RSS))
    hs = intel_src.rss("CNBC", "https://feed")
    assert [h.title for h in hs] == ["Fed holds rates & signals cuts", "Oil jumps 3%"]
    assert hs[0].published.startswith("2026-12-20T21:00") and hs[0].url == "https://x.test/a"


def test_context_has_prices_moves_limits_and_failures(tmp_path):
    ctx = analyst.build_context(fake_scanner(tmp_path), sample_intel())
    assert "crypto BTC/USDT: 110 (+10.0% 24h)" in ctx
    assert "max 0.1 lot" in ctx and "approval required" in ctx
    assert "$BTC.X: 20 bullish / 5 bearish" in ctx
    assert "reddit:stocks" in ctx


def test_rule_based_without_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(intel_src, "gather", lambda *a, **k: sample_intel())
    out = analyst.market_update(fake_scanner(tmp_path))
    assert "Risk-on (simple tally, no AI)" in out and "Add OPENROUTER_API_KEY" in out


class FakeClient:
    calls = []

    def __init__(self, **kw):
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        FakeClient.calls.append(kw)
        return SimpleNamespace(stop_reason="end_turn", usage=SimpleNamespace(input_tokens=10_000, output_tokens=2_000),
                               content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text="VERDICT: Mixed")])


def test_claude_call_records_spend_and_stops_at_cap(tmp_path, monkeypatch):
    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    monkeypatch.setattr(intel_src, "gather", lambda *a, **k: sample_intel())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("ANALYST_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("ANALYST_MONTHLY_CAP_USD", "0.003")
    sc = fake_scanner(tmp_path)
    FakeClient.calls.clear()

    out = analyst.market_update(sc)
    assert "VERDICT: Mixed" in out and "Approve" in out
    assert analyst.spent_this_month(sc.db) == pytest.approx((10_000 * 0.10 + 2_000 * 0.50) / 1e6)
    assert "fallbacks" not in FakeClient.calls[0]          # Haiku: plain messages.create

    monkeypatch.setenv("ANALYST_MONTHLY_CAP_USD", "0.001")   # now over the cap
    out = analyst.market_update(sc)
    assert "AI is paused" in out and len(FakeClient.calls) == 1


def test_sonnet_uses_server_side_fallback(tmp_path, monkeypatch):
    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    monkeypatch.setenv("ANALYST_MODEL", "claude-sonnet-5-5")
    FakeClient.calls.clear()
    analyst.ask_claude(DB(tmp_path / "t.db"), "ctx", "is gold a buy?")
    kw = FakeClient.calls[0]
    assert kw["fallbacks"] == "default" and "is gold a buy?" in kw["messages"][0]["content"]


class FakeTG:
    def __init__(self):
        self.commands, self.sent = {}, []

    def register_command(self, name, fn):
        self.commands[name] = fn

    def send(self, text):
        self.sent.append(text)


def test_telegram_commands(tmp_path, monkeypatch):
    tg = FakeTG()
    a = analyst.TelegramAnalyst(fake_scanner(tmp_path), tg)
    a.register()
    ran = []
    monkeypatch.setattr(a, "_run_async", lambda q: ran.append(q) or "working")
    assert tg.commands["market"]("market update") == "working"
    assert tg.commands["market"]("market is closed?") is None     # plain chat starting with "market"
    assert tg.commands["update"]("/update") == "working"
    assert tg.commands["ask"]("/ask buy NVDA?") == "working"
    assert "Type your question" in tg.commands["ask"]("/ask")
    assert ran == [None, None, "buy NVDA?"]
    assert "AI analyst" in tg.commands["spend"]("/spend")


def test_async_update_sends_result(tmp_path, monkeypatch):
    tg = FakeTG()
    a = analyst.TelegramAnalyst(fake_scanner(tmp_path), tg)
    monkeypatch.setattr(analyst, "market_update", lambda sc, q: f"report {q}")
    assert "30 seconds" in a._run_async("x")
    import time
    for _ in range(50):
        if tg.sent:
            break
        time.sleep(0.05)
    assert tg.sent == ["report x"]


def test_x_daily_cap(tmp_path, monkeypatch):
    db = DB(tmp_path / "t.db")
    monkeypatch.setenv("X_BEARER_TOKEN", "t")
    monkeypatch.setenv("X_MAX_POSTS_PER_DAY", "30")
    monkeypatch.setenv("X_POSTS_PER_UPDATE", "20")
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(intel_src, "_x_last", {"at": 0.0, "posts": []})
    monkeypatch.setattr(intel_src.time, "time", lambda: clock["t"])
    calls = []

    def fake_get(url, **kw):
        calls.append(kw["params"]["query"])
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"data": [{"text": "hi", "public_metrics": {"like_count": 5}}] * 20})
    monkeypatch.setattr(intel_src.requests, "get", fake_get)
    assert len(intel_src.x_search(db)) == 20
    assert len(intel_src.x_search(db)) == 20     # too soon: last posts reused, nothing billed
    clock["t"] += 90_000
    assert len(intel_src.x_search(db)) == 20     # 20 + 20 > 30: over the daily cap, still nothing billed
    assert "min_likes:" in calls[0] and "min_faves" not in calls[0]     # X's API rejects min_faves
    assert len(calls) == 1 and intel_src.x_posts_used_today(db) == 20


def test_openrouter_brain_uses_reported_cost_and_cap(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("ANALYST_MONTHLY_CAP_USD", "0.01")
    monkeypatch.setattr(intel_src, "gather", lambda *a, **k: sample_intel())
    sent = []

    def fake_post(url, **kw):
        sent.append((url, kw))
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {
            "choices": [{"message": {"content": "VERDICT: Risk-off"}}],
            "usage": {"prompt_tokens": 9000, "completion_tokens": 900, "cost": 0.006}})
    import requests
    monkeypatch.setattr(requests, "post", fake_post)
    sc = fake_scanner(tmp_path)

    out = analyst.market_update(sc, "gold?")
    assert "VERDICT: Risk-off" in out and "via OpenRouter" in out
    url, kw = sent[0]
    assert url.endswith("/chat/completions") and kw["json"]["model"] == "anthropic/claude-haiku-5.5"
    assert kw["headers"]["Authorization"] == "Bearer sk-or-test"
    assert "gold?" in kw["json"]["messages"][1]["content"]
    assert analyst.spent_this_month(sc.db) == pytest.approx(0.006)

    analyst.market_update(sc)                      # 0.012 now, over the cap
    assert "AI is paused" in analyst.market_update(sc) and len(sent) == 2


def test_openrouter_out_of_credit_falls_back(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr(intel_src, "gather", lambda *a, **k: sample_intel())
    import requests
    monkeypatch.setattr(requests, "post", lambda url, **kw: SimpleNamespace(status_code=402))
    out = analyst.market_update(fake_scanner(tmp_path))
    assert "out of credit" in out and "simple tally" in out
