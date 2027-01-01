"""Live trading tests against a fake MetaTrader5 module. No terminal, no network."""
from types import SimpleNamespace as NS

import pytest

from ta.db import DB
from ta.live.mt5_broker import MT5Broker
from ta.live.risk import Limits, check_order, normalize_volume
from ta.live.trader import LiveTrader
from ta.models import Alert


class FakeMT5:
    def __init__(self, trade_mode=0, equity=10_000.0):
        self.trade_mode, self.equity = trade_mode, equity
        self.bid, self.ask = 1.1000, 1.1002
        self.sent, self.positions = [], []
        self.terminal_trade_allowed = True
        self.next_ticket = 1

    def initialize(self, **kw): return True
    def shutdown(self): pass
    def last_error(self): return (0, "ok")
    def terminal_info(self): return NS(trade_allowed=self.terminal_trade_allowed)
    def account_info(self):
        return NS(login=123, server="Demo", currency="USD", balance=10_000, equity=self.equity, margin_free=9_000,
                  trade_mode=self.trade_mode, trade_allowed=True)
    def symbol_info(self, s):
        return NS(visible=True, digits=5, point=0.00001, volume_min=0.01, volume_max=100, volume_step=0.01,
                  trade_stops_level=0, filling_mode=2)
    def symbol_select(self, s, on): return True
    def symbol_info_tick(self, s): return NS(bid=self.bid, ask=self.ask, time=0)
    def order_calc_profit(self, t, sym, vol, a, b):  # 1 lot EURUSD = 100k units
        return (b - a) * vol * 100_000 * (1 if t == 0 else -1)
    def order_check(self, req): return NS(retcode=0, comment="Done")
    def order_send(self, req):
        self.sent.append(req)
        t = self.next_ticket; self.next_ticket += 1
        if "position" in req:
            self.positions = [p for p in self.positions if p.ticket != req["position"]]
        else:
            self.positions.append(NS(ticket=t, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                                     price_open=req["price"], sl=req.get("sl", 0), tp=req.get("tp", 0),
                                     price_current=req["price"], profit=0.0, time=0, magic=req["magic"], comment=""))
        return NS(retcode=10009, comment="Request executed", order=t, deal=t, price=req["price"], volume=req["volume"])
    def positions_get(self): return tuple(self.positions)


CFG = {"enabled": True, "require_approval": True, "allow_real_account": False, "propose_min_score": 70,
       "proposal_ttl_minutes": 10, "max_price_drift_pct": 0.3, "default_lot": 0.05, "magic": 7,
       "limits": {"max_lot": 0.1, "max_total_lots": 0.3, "max_open_positions": 3, "max_loss_per_trade": 50,
                  "daily_loss_limit": 150, "daily_loss_limit_pct": 2.0},
       "stops": {"forex": {"stop_pct": 0.3, "target_pct": 0.6}}}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVE_TRADING", "1")
    monkeypatch.delenv("LIVE_ALLOW_REAL", raising=False)
    monkeypatch.setattr("ta.notify.telegram", lambda text: False)
    fake = FakeMT5()
    lt = LiveTrader(DB(tmp_path / "t.db"), dict(CFG), MT5Broker(fake, magic=7))
    return lt, fake


def alert(score=80, move=2.0):
    return Alert(instrument_key="forex:EUR_USD", market="forex", symbol="EUR_USD", kind="price_move",
                 headline="EUR/USD jumps", summary="", score=score, detected_at="", price=1.1,
                 metrics={"day_move_pct": move}, evidence=[], conflicts=[], data_delay_min=0, data_note="", id=1)


def test_volume_rounds_down_to_step():
    assert normalize_volume(0.057, 0.01, 0.01, 100) == 0.05
    assert normalize_volume(0.004, 0.01, 0.01, 100) == 0.0


def test_risk_rules_refuse():
    lim = Limits()
    base = dict(side="buy", entry=1.1, tp=None, positions=[], kill=False, day_start_equity=10_000,
                equity=10_000, loss_at_stop=10, account_ok=[])
    assert check_order(lim, volume=0.05, sl=1.09, **base) == []
    assert any("max_lot" in r for r in check_order(lim, volume=0.5, sl=1.09, **base))
    assert any("No stop loss" in r for r in check_order(lim, volume=0.05, sl=None, **base))
    assert any("wrong side" in r for r in check_order(lim, volume=0.05, sl=1.2, **base))
    assert any("Kill" in r for r in check_order(lim, volume=0.05, sl=1.09, **{**base, "kill": True}))
    assert any("Daily loss" in r for r in check_order(lim, volume=0.05, sl=1.09, **{**base, "equity": 9_800}))
    assert any("max_loss_per_trade" in r for r in check_order(lim, volume=0.05, sl=1.09, **{**base, "loss_at_stop": 80}))


def test_alert_becomes_pending_proposal_and_nothing_is_sent(setup):
    lt, fake = setup
    pid = lt.propose_from_alert(alert())
    p = lt.db.one("SELECT * FROM live_proposals WHERE id=?", (pid,))
    assert p["status"] == "pending" and p["side"] == "buy" and p["mt5_symbol"] == "EURUSD"
    assert fake.sent == []
    assert lt.propose_from_alert(alert(score=50)) is None


def test_approve_sends_order_with_stop_and_target(setup):
    lt, fake = setup
    pid = lt.propose_from_alert(alert())
    r = lt.approve(pid)
    assert r["status"] == "filled", r["status_note"]
    req = fake.sent[0]
    assert req["magic"] == 7 and req["volume"] == 0.05
    assert req["sl"] < req["price"] < req["tp"]


AREA = {"high": 1.1010, "low": 1.0910, "from": 1, "to": 2}      # stop 1.1035, target 1.0960; bid is 1.1000


def test_marked_peak_waits_for_approval_then_sells_with_stop_and_target(setup):
    lt, fake = setup
    pid = lt.propose_from_area("forex:EUR_USD", AREA, "my peak")
    assert fake.sent == [] and lt.db.one("SELECT status FROM live_proposals")["status"] == "pending"
    assert lt.approve(pid)["status"] == "filled"
    req = fake.sent[0]
    assert req["type"] == 1 and req["sl"] == pytest.approx(1.1035) and req["tp"] == pytest.approx(1.0960)


@pytest.mark.parametrize("bid", [1.0985, 1.1025, 1.2])
def test_marked_peak_suggests_nothing_when_mt5_price_is_elsewhere(setup, bid):
    lt, fake = setup
    fake.bid = bid
    assert lt.propose_from_area("forex:EUR_USD", AREA, "my peak") is None
    assert "no longer close enough" in lt.db.one("SELECT text FROM live_events ORDER BY id DESC")["text"]


def test_marked_peak_says_why_a_market_cannot_be_traded(setup, monkeypatch):
    lt, fake = setup
    assert lt.tradable("forex:EUR_USD") == (True, "")
    assert not lt.tradable("crypto:BTC/USDT")[0]
    lt.set_kill(True)
    assert lt.propose_from_area("forex:EUR_USD", AREA, "my peak") is None
    monkeypatch.setenv("LIVE_TRADING", "0")
    assert not lt.tradable("forex:EUR_USD")[0]


def test_real_account_refused(setup):
    lt, fake = setup
    fake.trade_mode = 2
    r = lt.approve(lt.propose("forex:EUR_USD", "sell"))
    assert r["status"] == "refused" and "Real-money" in r["status_note"]
    assert fake.sent == []


def test_not_armed_without_env(setup, monkeypatch):
    lt, fake = setup
    monkeypatch.setenv("LIVE_TRADING", "0")
    r = lt.approve(lt.propose("forex:EUR_USD", "buy"))
    assert r["status"] == "refused" and fake.sent == []


def test_price_drift_refused(setup):
    lt, fake = setup
    pid = lt.propose("forex:EUR_USD", "buy")
    fake.ask = 1.1100
    assert lt.approve(pid)["status"] == "refused"


def test_daily_loss_trips_kill_switch_and_closes(setup):
    lt, fake = setup
    lt.approve(lt.propose("forex:EUR_USD", "buy"))
    assert len(fake.positions) == 1
    fake.equity = 9_800      # down 200 > limit 150
    lt.guard()
    assert lt.killed and fake.positions == []
    r = lt.approve(lt.propose("forex:EUR_USD", "buy"))
    assert r["status"] == "refused" and "Kill" in r["status_note"]


def test_unmapped_symbol_is_never_proposed(setup):
    lt, _ = setup
    with pytest.raises(ValueError):
        lt.propose("stocks:AAPL", "buy")


# ---------------------------------------------------------------- MT5 price source
import time as _time

from ta.models import Instrument
from ta.sources.mt5 import MT5Source


class FakeRatesMT5(FakeMT5):
    OFFSET = 2 * 3600   # broker server runs at UTC+2

    def symbol_info(self, s):
        return None if s == "NOPE" else super().symbol_info(s)

    def symbol_info_tick(self, s):
        return NS(bid=self.bid, ask=self.ask, time=int(_time.time()) + self.OFFSET)

    def copy_rates_from_pos(self, sym, tf, start, count):
        now = (int(_time.time()) // 300) * 300 + self.OFFSET
        return [{"time": now - 300 * i, "open": 1.1, "high": 1.11, "low": 1.09, "close": 1.1 + i * 1e-5,
                 "tick_volume": 100 + i, "real_volume": 0} for i in range(count)][::-1]


class StubFallback:
    def bars(self, inst, interval_min, days):
        import pandas as pd
        df = pd.DataFrame({"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [0.0]},
                          index=pd.to_datetime(["2026-12-19"], utc=True))
        df.attrs.update(tz="UTC", delay_min=10, volume_note="yahoo")
        return df


def test_mt5_source_converts_server_time_to_utc():
    src = MT5Source(MT5Broker(FakeRatesMT5()))
    df = src.bars(Instrument("EUR_USD", "forex", "mt5", extra={"mt5": "EURUSD"}), 5, 1)
    assert len(df) == 288 and df.attrs["delay_min"] == 0
    assert abs((pd_now() - df.index[-1]).total_seconds()) < 600   # last bar is now, not 2h in the future
    assert "tick count" in df.attrs["volume_note"]


def pd_now():
    import pandas as pd
    return pd.Timestamp.now(tz="UTC")


def test_mt5_source_falls_back_when_terminal_missing(monkeypatch):
    class Broken(FakeRatesMT5):
        def initialize(self, **kw): return False
    src = MT5Source(MT5Broker(Broken()))
    monkeypatch.setattr(src, "_fallback", lambda inst: StubFallback())
    inst = Instrument("ES=F", "futures", "mt5", extra={"mt5": "US500", "fallback_source": "yfinance"})
    df = src.bars(inst, 5, 1)
    assert df.attrs["delay_min"] == 10 and "MT5 prices unavailable" in df.attrs["volume_note"]
    assert src.down_until > _time.time()          # paused, so the next scan doesn't wait on MT5 again
    assert inst.key in src.fell_back


def test_unknown_symbol_falls_back_without_pausing_mt5(monkeypatch):
    src = MT5Source(MT5Broker(FakeRatesMT5()))
    monkeypatch.setattr(src, "_fallback", lambda inst: StubFallback())
    src.bars(Instrument("X", "futures", "mt5", extra={"mt5": "NOPE"}), 5, 1)
    assert src.down_until == 0


def test_settings_route_forex_and_futures_to_mt5(monkeypatch):
    monkeypatch.delenv("TA_DEMO", raising=False)
    from ta.config import load_settings
    by_key = {i.key: i for i in load_settings().instruments}
    assert by_key["forex:EUR_USD"].source == "mt5" and by_key["forex:EUR_USD"].extra["mt5"] == "EURUSD"
    assert by_key["futures:ES=F"].extra["fallback_source"] == "yfinance"
    assert by_key["crypto:BTC/USDT"].source == "ccxt"
    assert by_key["options:SPY"].source == "yfinance"


# ---------------------------------------------------------------- Telegram Approve / Reject buttons
from ta.telegram_bot import TelegramButtons


class FakeTelegram:
    def __init__(self, updates=()):
        self.updates, self.calls = list(updates), []

    def post(self, url, json=None, timeout=None):
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, json))
        result = True
        if method == "getUpdates":
            off = json.get("offset")
            result = [u for u in self.updates if off is None or off < 0 or u["update_id"] >= off]
            if off == -1:
                result = result[-1:]
        return NS(status_code=200, raise_for_status=lambda: None, json=lambda: {"ok": True, "result": result})


def tap(uid, data, chat="42"):
    return {"update_id": uid, "callback_query": {"id": f"q{uid}", "data": data,
            "message": {"message_id": 7, "chat": {"id": int(chat)}, "text": "[MT5] Proposal"}}}


@pytest.fixture
def tg(setup, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "T")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    lt, fake = setup
    return lt, fake


def test_proposal_message_has_buttons(tg, monkeypatch):
    lt, _ = tg
    sent = []
    monkeypatch.setattr("ta.notify.telegram", lambda text, buttons=None: sent.append(buttons) or True)
    pid = lt.propose("forex:EUR_USD", "buy")
    assert sent[-1][0][0][1] == f"tb:a:{pid}" and sent[-1][0][1][1] == f"tb:r:{pid}"


def test_approve_tap_places_order_and_edits_message(tg):
    lt, fake = tg
    pid = lt.propose("forex:EUR_USD", "buy")
    http = FakeTelegram([tap(1, f"tb:a:{pid}")])
    bot = TelegramButtons(lt, http)
    bot.live._set("telegram_offset", "0")
    assert bot.poll_once(0) == 1
    assert len(fake.sent) == 1
    edit = [b for m, b in http.calls if m == "editMessageText"][0]
    assert "FILLED" in edit["text"] and "reply_markup" not in edit
    assert bot.poll_once(0) == 0           # offset moved: the same tap is never handled twice
    assert len(fake.sent) == 1


def test_reject_tap(tg):
    lt, fake = tg
    pid = lt.propose("forex:EUR_USD", "sell")
    bot = TelegramButtons(lt, FakeTelegram([tap(1, f"tb:r:{pid}")]))
    lt._set("telegram_offset", "0")
    bot.poll_once(0)
    assert lt.db.one("SELECT status FROM live_proposals WHERE id=?", (pid,))["status"] == "rejected"
    assert fake.sent == []


def test_tap_from_other_chat_is_ignored(tg):
    lt, fake = tg
    pid = lt.propose("forex:EUR_USD", "buy")
    bot = TelegramButtons(lt, FakeTelegram([tap(1, f"tb:a:{pid}", chat="999")]))
    lt._set("telegram_offset", "0")
    bot.poll_once(0)
    assert fake.sent == [] and lt.db.one("SELECT status FROM live_proposals WHERE id=?", (pid,))["status"] == "pending"


def test_old_taps_skipped_on_first_start(tg):
    lt, fake = tg
    pid = lt.propose("forex:EUR_USD", "buy")
    bot = TelegramButtons(lt, FakeTelegram([tap(5, f"tb:a:{pid}")]))
    bot._skip_backlog()
    assert lt._get("telegram_offset") == "6"
    assert bot.poll_once(0) == 0 and fake.sent == []


def test_tap_on_expired_proposal_says_so(tg):
    lt, fake = tg
    pid = lt.propose("forex:EUR_USD", "buy")
    lt.db.execute("UPDATE live_proposals SET expires_at='2000-01-01' WHERE id=?", (pid,))
    http = FakeTelegram([tap(1, f"tb:a:{pid}")])
    lt._set("telegram_offset", "0")
    TelegramButtons(lt, http).poll_once(0)
    assert fake.sent == []
    assert "expired" in [b for m, b in http.calls if m == "answerCallbackQuery"][0]["text"]


def test_registered_command_replies(tg):
    lt, _ = tg
    http = FakeTelegram([{"update_id": 1, "message": {"chat": {"id": 42}, "text": "/update now"}},
                         {"update_id": 2, "message": {"chat": {"id": 7}, "text": "/update"}}])
    bot = TelegramButtons(lt, http)
    bot.register_command("update", lambda text: f"got {text}")
    lt._set("telegram_offset", "0")
    bot.poll_once(0)
    replies = [b["text"] for m, b in http.calls if m == "sendMessage"]
    assert replies == ["got /update now"]       # the other chat is ignored
