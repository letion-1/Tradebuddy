import os
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from ta.db import DB
from ta.detect.bars import price_stats, time_of_day_rvol
from ta.detect.derivs import crypto_metrics, options_metrics, roll_window
from ta.models import Instrument
from ta.sources.base import finalize
from ta.sources.demo import DemoSource
from ta import paper, traders
from ta.backtest import walk_forward

COSTS = {"stocks": {"fee_bps": 2, "spread_bps": 4, "slippage_bps": 3}}


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "t.db")


def make_bars(days=25, spike=1.0, tz="UTC"):
    idx = pd.date_range(end=pd.Timestamp("2026-12-18 15:00", tz=tz), periods=days * 288, freq="5min")
    rng = np.random.default_rng(1)
    vol = rng.lognormal(10, 0.2, len(idx))
    vol[-1] *= spike
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, len(idx))))
    df = pd.DataFrame({"open": close, "high": close * 1.001, "low": close * 0.999, "close": close, "volume": vol}, index=idx)
    return finalize(df, tz, 0, "")


def test_rvol_flat_is_about_one():
    rv = time_of_day_rvol(make_bars())
    assert 0.6 < rv["slot_rvol"] < 1.6
    assert 0.8 < rv["cum_rvol"] < 1.25


def test_rvol_detects_spike_at_same_slot():
    rv = time_of_day_rvol(make_bars(spike=6))
    assert rv["slot_rvol"] > 4


def test_rvol_skips_zero_volume():
    df = make_bars()
    df["volume"] = 0
    assert time_of_day_rvol(df) is None


def test_price_stats_day_move():
    df = make_bars()
    df.iloc[-3:, df.columns.get_loc("close")] *= 1.05
    px = price_stats(df, "stocks")
    assert px["day_move_pct"] > 3
    assert px["z_3bar"] > 3


def test_crypto_metrics():
    snap = {"funding": 0.001, "oi": [(i, 100.0) for i in range(4)] + [(5, 112.0)],
            "trades": [{"side": "buy", "usd": 2e6}, {"side": "sell", "usd": 1e3}]}
    m, trig = crypto_metrics(snap, {"funding_abs": 0.0005, "oi_change_pct": 8, "large_trade_usd": 1e6})
    assert set(trig) == {"funding_extreme", "oi_jump", "large_trades"}
    assert m["large_trades_buy_share"] == 1.0


def test_options_unusual():
    snap = DemoSource(spike_every=1).snapshot(Instrument("SPY", "options", "demo"))
    m, trig, contracts = options_metrics(snap, {"options_vol_oi": 3, "options_min_volume": 1000}, [])
    assert "options_unusual" in trig and contracts[0]["volume"] == 42000
    assert "atm_iv" in m


def test_roll_window():
    assert roll_window("quarterly", date(2026, 12, 14))[0]       # week before Dec 18 expiry
    assert not roll_window("quarterly", date(2026, 11, 10))[0]
    assert roll_window("monthly", date(2026, 12, 15))[0]


def test_paper_fill_costs(db):
    db.set_price("stocks:AAPL", 100.0, "x")
    buy = paper.place_order(db, COSTS, instrument_key="stocks:AAPL", side="buy", qty=10)
    assert buy["fill_price"] == pytest.approx(100 * (1 + 5 / 10_000))
    sell = paper.place_order(db, COSTS, instrument_key="stocks:AAPL", side="sell", qty=10)
    s = paper.summary(db)
    assert s["positions"] == []
    assert s["equity"] < paper.START_CASH                          # round trip lost money to costs
    assert s["fees_paid"] == pytest.approx(buy["fees"] + sell["fees"])


def test_trader_scoring_and_leaderboard(db):
    past = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    for i in range(25):
        traders.add_call(db, trader="alice", market="stocks", strategy="swing", symbol="AAPL",
                         direction="long", ref_price=100, horizon_hours=24, called_at=past)
    traders.add_call(db, trader="bob", market="stocks", strategy="swing", symbol="AAPL",
                     direction="short", ref_price=100, horizon_hours=24, called_at=past)
    n = traders.close_due_calls(db, lambda k: 103.0, {"stocks": 14})
    assert n == 26
    lb = traders.leaderboard(db, "stocks")
    assert lb[0]["trader"] == "alice" and lb[0]["sufficient_sample"]
    assert lb[0]["avg_ret_after_cost_pct"] == pytest.approx(3 - 0.14)
    assert lb[1]["trader"] == "bob" and lb[1]["avg_ret_after_cost_pct"] < 0
    assert traders.quality(db, "alice", "stocks", "swing") > traders.quality(db, "bob", "stocks", "swing")
    assert traders.quality(db, "alice", "crypto", "swing") == 0.25  # no transfer across markets


def test_stop_is_honoured(db):
    past = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    traders.add_call(db, trader="c", market="stocks", strategy="s", symbol="X", direction="long",
                     ref_price=100, horizon_hours=24, called_at=past, stop=95)
    traders.close_due_calls(db, lambda k: 110.0, {}, lambda k, s: [100, 94, 110])
    c = db.one("SELECT * FROM trader_calls")
    assert c["status"] == "closed:stop" and c["exit_price"] == 95 and c["max_adverse_pct"] == pytest.approx(-6)


def test_backtest_runs_out_of_sample():
    df = DemoSource().bars(Instrument("BTC/USDT", "crypto", "demo"), 5, 40)
    res = walk_forward(df, 0.3)
    assert "unseen_test" in res or "error" in res


def test_dotenv_strips_inline_comments(tmp_path, monkeypatch):
    from ta.config import _load_dotenv
    f = tmp_path / ".env"
    f.write_text('\ufeffTB_A=abc123   # a comment\nTB_B=\t# only a comment\nTB_C="x # y"\nTB_D=p#ss\n', encoding="utf-8")
    for k in ("TB_A", "TB_B", "TB_C", "TB_D"):
        monkeypatch.delenv(k, raising=False)
    _load_dotenv(f)
    assert os.environ["TB_A"] == "abc123"
    assert os.environ["TB_B"] == ""
    assert os.environ["TB_C"] == "x # y"
    assert os.environ["TB_D"] == "p#ss"


def test_dotenv_later_filled_value_beats_empty_template_line(tmp_path, monkeypatch):
    from ta.config import _load_dotenv
    f = tmp_path / ".env"
    f.write_text("TB_K=                # template comment\nTB_S=\nTB_K=AKREAL123\nTB_S=sec ret\n")
    monkeypatch.delenv("TB_K", raising=False)
    monkeypatch.setenv("TB_S", "")          # empty OS variable must not block the file
    _load_dotenv(f)
    assert os.environ["TB_K"] == "AKREAL123" and os.environ["TB_S"] == "sec ret"


def test_dotenv_reads_notepad_utf16(tmp_path, monkeypatch):
    from ta.config import _load_dotenv
    f = tmp_path / ".env"
    f.write_bytes("TB_U=abc\r\n".encode("utf-16"))
    monkeypatch.delenv("TB_U", raising=False)
    _load_dotenv(f)
    assert os.environ["TB_U"] == "abc"


def test_alpaca_bars_parse(monkeypatch):
    from ta.sources import broker_apis
    monkeypatch.setenv("ALPACA_KEY_ID", "k")
    monkeypatch.setenv("ALPACA_SECRET", "s")
    times = pd.date_range("2026-12-18 14:30", periods=78, freq="5min", tz="UTC")
    bars = [{"t": t.isoformat().replace("+00:00", "Z"), "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 100} for t in times]

    class R:
        def raise_for_status(self): pass
        def json(self): return {"bars": bars, "next_page_token": None}
    monkeypatch.setattr(broker_apis.requests, "get", lambda *a, **k: R())
    df = broker_apis.AlpacaSource().bars(Instrument("AAPL", "stocks", "alpaca"), 5, 2)
    assert len(df) == 78 and str(df.index.tz) == "America/New_York"
    assert df.attrs["delay_min"] == 0


def test_spike_between_scans_is_still_seen():
    df = make_bars()
    df.iloc[-3, df.columns.get_loc("volume")] *= 8         # 10 minutes before the latest bar
    assert time_of_day_rvol(df)["slot_rvol"] < 2           # the latest bar alone misses it
    assert time_of_day_rvol(df, recent_min=15)["slot_rvol"] > 4


def test_move_between_scans_counts_only_if_it_held():
    close = make_bars().columns.get_loc("close")
    held, faded = make_bars(), make_bars()
    held.iloc[-4:, close] *= 1.02                          # jumped 15 minutes ago and stayed there
    faded.iloc[-4:-1, close] *= 1.02                       # jumped, then came all the way back
    assert abs(price_stats(held, "crypto")["z_3bar"]) < 3
    assert price_stats(held, "crypto", recent_min=15)["z_3bar"] > 3
    assert price_stats(faded, "crypto", recent_min=15)["z_3bar"] < 3


def test_lookback_does_not_reach_across_a_market_close():
    df = make_bars()
    df = df[(df.index.hour >= 9) & (df.index.hour < 15)]
    df = df[df.index <= pd.Timestamp("2026-12-18 09:00", tz="UTC")]      # first bar of a new day
    df.iloc[-2, df.columns.get_loc("volume")] *= 20                      # yesterday's closing spike
    assert time_of_day_rvol(df, recent_min=15)["slot_rvol"] < 2
