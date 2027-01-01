from urllib.parse import parse_qs, urlparse

from ta import analyst, notify, tweets
from ta.sources import intel as intel_src
from tests.test_analyst import FakeTG, fake_scanner, sample_intel


def test_tidy_strips_links_mentions_and_fits():
    assert tweets.tidy('"Gold is up 2%, says @CNBC https://t.co/x"') == "Gold is up 2%, says CNBC"
    assert tweets.tweet_length(tweets.tidy("word " * 100)) <= 280
    assert tweets.tweet_length(tweets.tidy("🚀 " * 200)) <= 280


def test_post_link_round_trips():
    text = "BTC +2.1% & gold flat\n#markets 🚀"
    u = urlparse(tweets.post_link(text))
    assert u.netloc == "x.com" and parse_qs(u.query)["text"] == [text]


def test_ai_draft_sent_with_buttons_and_no_account_details(tmp_path, monkeypatch):
    monkeypatch.setattr(intel_src, "gather", lambda *a, **k: sample_intel())
    monkeypatch.setattr(analyst, "ai_blocked", lambda db: None)
    asked, posted = [], []
    monkeypatch.setattr(analyst, "ai_chat", lambda db, s, m, n: asked.append(m[0]["content"]) or "Bitcoin is up 10% today.")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")

    class R:
        def raise_for_status(self): pass
    monkeypatch.setattr(notify.requests, "post", lambda url, json, timeout: posted.append(json) or R())
    tweets.TweetDrafts(fake_scanner(tmp_path), FakeTG()).send_draft("bitcoin")
    assert "about: bitcoin" in asked[0] and "BTC/USDT: 110" in asked[0]
    assert "loss cap" not in asked[0] and "to the moon" not in asked[0]
    (post,), (again,) = posted[0]["reply_markup"]["inline_keyboard"]
    assert post["url"] == tweets.post_link("Bitcoin is up 10% today.") and "callback_data" not in post
    assert again == {"text": "Write another", "callback_data": "tw:new"}


def test_free_draft_when_ai_is_off_or_fails(tmp_path, monkeypatch):
    sc = fake_scanner(tmp_path)
    monkeypatch.setattr(analyst, "ai_blocked", lambda db: "AI is off")
    text, note = tweets.draft(sc)
    assert "BTC/USDT +10.0%" in text and note == "AI is off"
    monkeypatch.setattr(analyst, "ai_blocked", lambda db: None)
    monkeypatch.setattr(intel_src, "gather", lambda *a, **k: 1 / 0)
    assert "BTC/USDT +10.0%" in tweets.draft(sc)[0]


def test_empty_prices_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(analyst, "ai_blocked", lambda db: "AI is off")
    sc, tg = fake_scanner(tmp_path), FakeTG()
    sc.bars = {}
    tweets.TweetDrafts(sc, tg).send_draft()
    assert "no prices" in tg.sent[0]
