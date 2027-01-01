from types import SimpleNamespace

from ta import assistant, predictions
from ta.config import load_settings
from ta.models import Instrument, title_of


def test_title_shows_the_metatrader_name():
    def title(sym, label="", mt5=""):
        return Instrument(sym, "futures", "x", label=label, mt5_name=mt5).title
    assert title("GC=F", "Gold", "XAUUSD") == "Gold (XAUUSD)"
    assert title("EUR_USD", "EUR_USD", "EURUSD") == "EURUSD"            # same name twice would be noise
    assert title("EUR_USD", "EUR_USD", "EURUSD.a") == "EUR_USD (EURUSD.a)"
    assert title("SI=F", "Silver") == "Silver" and title("AAPL") == "AAPL"


def test_watchlist_names_keep_their_keys(monkeypatch):
    insts = load_settings().instruments
    by_key = {i.key: i for i in insts}
    assert by_key["futures:GC=F"].title == "Gold (XAUUSD)" and by_key["forex:EUR_USD"].title == "EURUSD"
    assert by_key["options:SPY"].title == "SPY"
    assert title_of("futures:GC=F") == "Gold (XAUUSD)" and title_of("futures:NOPE") == "NOPE"
    scanner = SimpleNamespace(s=SimpleNamespace(instruments=insts))
    for text in ("how does XAUUSD look?", "how does Gold (XAUUSD) look?", "xau", "gold"):
        assert assistant.mentioned_keys(scanner, text) == ["futures:GC=F"]
    p = {"instrument_key": "futures:GC=F", "direction": "up", "target": None, "status": "right", "horizon": "1d",
         "start_price": 1, "end_price": 2, "move_pct": 100}
    assert "You said Gold (XAUUSD) would go up" in predictions.message(p, {"right": 1, "scored": 1})
