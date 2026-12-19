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
