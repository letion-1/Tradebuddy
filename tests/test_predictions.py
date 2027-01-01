from datetime import timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from ta import predictions, scanner as scanner_mod
from ta.db import DB
from ta.models import Instrument
from ta.scanner import Scanner
from ta.sources.base import finalize

KEY = "crypto:BTC/USDT"


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "t.db")


def bars(closes, end=None, hi=0.0, lo=0.0):
    """5-minute bars ending now; each opens at the close before it."""
    end = end or pd.Timestamp.now(tz="UTC").floor("5min")
    idx = pd.date_range(end=end, periods=len(closes), freq="5min")
    o = [closes[0], *closes[:-1]]
    return finalize(pd.DataFrame({"open": o, "high": [max(a, b) + hi for a, b in zip(o, closes)],
                                  "low": [min(a, b) - lo for a, b in zip(o, closes)], "close": closes,
                                  "volume": 1.0}, index=idx), "UTC", 0, "feed")


def put(db, df, direction="up", target=None, horizon="1h"):
    return predictions.place(db, df, instrument_key=KEY, direction=direction, horizon=horizon, target=target)


def later(df, closes, **kw):
    """df followed by more 5-minute bars."""
    more = bars([df["close"].iloc[-1], *closes], end=df.index[-1] + pd.Timedelta(minutes=5 * len(closes)), **kw)
    return finalize(pd.concat([df, more.iloc[1:]]), "UTC", 0, "feed")


@pytest.mark.parametrize("direction,end,status", [("up", 103, "right"), ("down", 103, "wrong"),
                                                  ("down", 97, "right"), ("up", 97, "wrong"), ("up", 100, "flat")])
def test_direction_is_judged_at_the_due_time(db, direction, end, status):
    df = bars([100.0] * 5)
    p = put(db, df, direction)
    assert p["start_price"] == 100 and not p["market_closed"]
    assert predictions.score(db, {KEY: later(df, [110.0] * 6)}) == []          # half an hour in: still open
    got = predictions.score(db, {KEY: later(df, [110.0] * 10 + [float(end)] * 6)})
    assert [g["status"] for g in got] == [status] and got[0]["end_price"] == end
    assert predictions.score(db, {KEY: later(df, [1.0] * 30)}) == []           # scored once, never again


def test_target_counts_when_touched_and_only_before_the_due_time(db):
    df = bars([100.0] * 5)
    put(db, df, "up", 105)
    got = predictions.score(db, {KEY: later(df, [104.5, 101.0], hi=1)})        # a wick is enough, and it ends early
    assert got[0]["status"] == "right" and got[0]["end_price"] == 105
    put(db, df, "up", 105)
    late = predictions.score(db, {KEY: later(df, [102.0] * 14 + [120.0] * 3)})
    assert late[0]["status"] == "wrong" and late[0]["end_price"] == 102


def test_a_spike_before_the_prediction_does_not_count(db):
    df = bars([100.0] * 5)
    df.iloc[-1, df.columns.get_loc("high")] = 106.0                            # already happened in this bar
    put(db, df, "up", 105)
    assert predictions.score(db, {KEY: later(df, [100.0] * 3)}) == []
    df.iloc[-1, df.columns.get_loc("high")] = 107.0                            # the same bar went on to a new high
    assert predictions.score(db, {KEY: df})[0]["status"] == "right"


def test_closed_market_waits_for_the_first_price_after_reopening(db):
    df = bars([100.0] * 5, end=pd.Timestamp.now(tz="UTC").floor("5min") - pd.Timedelta(hours=10))
    assert put(db, df)["market_closed"]
    assert predictions.score(db, {KEY: df}) == []
    reopened = bars([104.0] * 3, end=pd.Timestamp.now(tz="UTC").floor("5min") + pd.Timedelta(hours=20))
    got = predictions.score(db, {KEY: pd.concat([df, reopened])})
    assert got[0]["status"] == "right" and got[0]["end_price"] == 104


def test_not_scored_when_the_prices_are_gone(db):
    put(db, bars([100.0] * 5))
    got = predictions.score(db, {KEY: bars([500.0] * 5, end=pd.Timestamp.now(tz="UTC").floor("5min") + pd.Timedelta(days=40))})
    assert got[0]["status"] == "void" and predictions.stats(db)["scored"] == 0


@pytest.mark.parametrize("kw", [{"direction": "sideways"}, {"horizon": "9y"}, {"target": 99}, {"target": 900},
                                {"direction": "down", "target": 101}, {"target": float("nan")}])
def test_bad_input_is_refused(db, kw):
    with pytest.raises(ValueError):
        put(db, bars([100.0] * 5), **kw)
    with pytest.raises(ValueError):
        put(db, None)


def test_cancel_only_in_the_first_minutes(db):
    pid = put(db, bars([100.0] * 5))["id"]
    old = put(db, bars([100.0] * 5))["id"]
    db.execute("UPDATE predictions SET created_at=? WHERE id=?",
               ((predictions._now() - timedelta(minutes=11)).isoformat(), old))
    predictions.cancel(db, pid)
    with pytest.raises(ValueError):
        predictions.cancel(db, old)
    assert [(p["id"], p["can_cancel"]) for p in predictions.listing(db)["predictions"]] == [(old, False)]


def test_result_message_and_a_failed_send(db):
    df, sent = bars([100.0] * 5), []
    put(db, df)
    predictions.score(db, {KEY: later(df, [103.0] * 15)}, sent.append)
    assert "was right" in sent[0] and "100 to 103 (+3.00%)" in sent[0] and "1 right out of 1" in sent[0]
    put(db, df)

    def broken(_):
        raise RuntimeError("no internet")
    assert predictions.score(db, {KEY: later(df, [97.0] * 15)}, broken)[0]["status"] == "wrong"
    assert predictions.stats(db)["scored"] == 2


def test_refresh_adds_new_bars_without_mixing_feeds(db, monkeypatch):
    inst = Instrument("BTC/USDT", "crypto", "ccxt")
    sc = Scanner(SimpleNamespace(instruments=[inst], demo=False), db)
    now = pd.Timestamp.now(tz="UTC").floor("5min")
    sc.bars[KEY] = bars([100.0] * 50, end=now - pd.Timedelta(minutes=15))
    fresh = bars([101.0] * 10, end=now)
    monkeypatch.setattr(scanner_mod, "get_source", lambda _: SimpleNamespace(bars=lambda *a: fresh.copy()))
    assert sc.refresh(KEY) and not sc.refresh(KEY)                             # second call is too soon
    df = sc.bars[KEY]
    assert len(df) == 53 and df.index.is_unique and df["close"].iloc[-1] == 101 and df.attrs["volume_note"] == "feed"
    assert db.get_price(KEY) == 101
    fresh.attrs["volume_note"] = "another feed"
    assert not sc.refresh(KEY, 0) and sc.bars[KEY] is df


def test_api_round_trip(tmp_path, monkeypatch):
    for k, v in {"TA_DEMO": "1", "TA_DB": str(tmp_path / "a.db"), "TA_LOG": str(tmp_path / "a.log"),
                 "TA_NO_SCHEDULER": "1", "DASHBOARD_PASSWORD": ""}.items():
        monkeypatch.setenv(k, v)
    from fastapi.testclient import TestClient
    from ta import api
    with TestClient(api.app) as c:
        body = {"instrument_key": KEY, "direction": "up", "horizon": "1d"}
        assert c.post("/api/predictions", json=body).status_code == 400        # no prices yet
        api.scanner.bars[KEY] = bars([100.0] * 5)
        assert "above" in c.post("/api/predictions", json={**body, "target": 90}).json()["detail"]
        pid = c.post("/api/predictions", json={**body, "target": 110}).json()["id"]
        got = c.get("/api/predictions").json()
        assert got["stats"]["open"] == 1 and got["predictions"][0]["target"] == 110
        assert c.delete(f"/api/predictions/{pid}").status_code == 200
        assert c.delete(f"/api/predictions/{pid}").status_code == 404
