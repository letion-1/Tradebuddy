from types import SimpleNamespace

import pandas as pd
import pytest

from ta import areas, strategies
from ta.db import DB

AREA = {"high": 110, "low": 100, "from": 1, "to": 2}      # near 109, above 111, half 105
KEY = "crypto:BTC/USDT"


def bars(closes, end=None):
    end = end or pd.Timestamp.now(tz="UTC").floor("5min") - pd.Timedelta(minutes=5)
    idx = pd.date_range(end=end, periods=len(closes), freq="5min")
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1.0}, index=idx, dtype=float)


def names(closes, state="waiting"):
    state, ev = areas.walk(AREA, bars(closes), state)
    return state, [e for e, _ in ev]


def test_peak_then_drop_then_ready_for_the_next_visit():
    assert names([102, 108.9, 109, 110.5, 106, 104, 103, 109.5]) == ("at_peak", ["peak", "drop", "peak"])


def test_break_needs_a_fall_below_half_before_watching_again():
    assert names([109, 112, 109, 112]) == ("broke", ["peak", "broke"])
    assert names([109, 112, 104, 109]) == ("at_peak", ["peak", "broke", "peak"])


def test_wobbling_at_the_peak_says_it_once():
    assert names([109, 108, 110, 107, 109.5]) == ("at_peak", ["peak"])


@pytest.fixture
def sc(tmp_path):
    return SimpleNamespace(db=DB(tmp_path / "t.db"), bars={}, s=SimpleNamespace(instruments=[], scan_interval_min=15))


def add(sc, **kw):
    return strategies.save(sc.db, {"name": "my peak", "symbols": [KEY], "watch": True, "area": AREA, **kw})


def since(sc, sid, minutes):
    sc.db.execute("UPDATE area_watch SET seen=? WHERE strategy_id=?",
                  ((pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=minutes)).isoformat(), sid))


def test_scan_messages_once_and_ignores_what_came_before_marking(sc):
    sid, sent = add(sc), []
    sc.bars[KEY] = bars([109, 104, 103, 102, 102])          # a visit from before they marked it
    assert strategies.check_watched(sc, sent.append) == [] and strategies.list_all(sc.db)[0]["area_state"] == "waiting"
    since(sc, sid, 21)
    sc.bars[KEY] = bars([102, 102, 109, 109, 109])
    assert [f["side"] for f in strategies.check_watched(sc, sent.append)] == ["peak"]
    assert strategies.check_watched(sc, sent.append) == []
    assert len(sent) == 1 and "back at the peak" in sent[0] and "not an order" in sent[0]
    assert strategies.recent_signals(sc.db)[0]["side"] == "peak"


def test_peak_and_drop_between_two_scans_is_one_message(sc):
    sid, sent = add(sc), []
    since(sc, sid, 21)
    sc.bars[KEY] = bars([102, 102, 109, 104, 104])
    assert [f["side"] for f in strategies.check_watched(sc, sent.append)] == ["peak", "drop"]
    assert len(sent) == 1 and "dropped below 105" in sent[0]


def test_trade_is_only_suggested_at_the_peak_and_only_when_asked(sc):
    asked = []
    sc.live = SimpleNamespace(propose_from_area=lambda *a: asked.append(a))
    for trade, closes, n in ((False, [102, 102, 109, 109, 109], 0), (True, [102, 102, 109, 104, 104], 0),
                             (True, [102, 102, 109, 109, 109], 1)):
        sid = add(sc, trade=trade)
        since(sc, sid, 21)
        sc.bars[KEY] = bars(closes)
        strategies.check_watched(sc)
        strategies.delete(sc.db, sid)
        assert len(asked) == n


def test_candle_still_forming_is_left_for_the_next_scan(sc):
    sid = add(sc)
    since(sc, sid, 21)
    sc.bars[KEY] = bars([102, 102, 109], end=pd.Timestamp.now(tz="UTC").floor("5min"))
    assert strategies.check_watched(sc) == []


def test_marked_at_the_peak_does_not_announce_the_peak_but_does_the_drop(sc):
    sid = add(sc)
    since(sc, sid, 16)
    sc.bars[KEY] = bars([109.5, 109.5, 109.5, 109.5, 104])
    assert [f["side"] for f in strategies.check_watched(sc)] == ["drop"]


def test_saving_keeps_progress_unless_the_area_changes(sc):
    sid = add(sc)
    sc.db.execute("UPDATE area_watch SET state='at_peak'")
    strategies.save(sc.db, {**strategies.get(sc.db, sid), "name": "renamed"}, sid)
    assert areas.states(sc.db)[sid] == "at_peak"
    strategies.save(sc.db, {**strategies.get(sc.db, sid), "area": {**AREA, "high": 120}}, sid)
    assert areas.states(sc.db)[sid] is None
    strategies.delete(sc.db, sid)
    assert areas.states(sc.db) == {}


def test_bad_areas_are_refused_and_an_area_never_counts_as_a_trading_rule(sc):
    for bad in ({"high": 1, "low": 2}, {"high": "x", "low": 1}, {"high": 2, "low": 0}, {"high": float("inf"), "low": 1}):
        with pytest.raises(ValueError):
            add(sc, area={**AREA, **bad})
    with pytest.raises(ValueError):
        add(sc, symbols=[])
    s = strategies.get(sc.db, add(sc))
    assert "never trades" in s["rules_text"] and not strategies.signals(bars([1, 2, 3]), s).any()
