"""Thin wrapper around the official MetaTrader5 Python package.

The package only exists on Windows and talks to an MT5 terminal running on the same machine.
Everything that touches MT5 goes through this class, behind one lock, so the rest of the code
(and the tests) can use a fake module.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from ..config import env

log = logging.getLogger("mt5")

# MT5 constants, used when the module does not define them (fake module in tests)
DEFAULTS = {
    "TRADE_ACTION_DEAL": 1, "ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1, "ORDER_TIME_GTC": 0,
    "ORDER_FILLING_FOK": 0, "ORDER_FILLING_IOC": 1, "ORDER_FILLING_RETURN": 2,
    "SYMBOL_FILLING_FOK": 1, "SYMBOL_FILLING_IOC": 2,
    "TRADE_RETCODE_DONE": 10009, "TRADE_RETCODE_PLACED": 10008, "TRADE_RETCODE_DONE_PARTIAL": 10010,
    "ACCOUNT_TRADE_MODE_DEMO": 0, "ACCOUNT_TRADE_MODE_CONTEST": 1, "ACCOUNT_TRADE_MODE_REAL": 2,
    "POSITION_TYPE_BUY": 0, "POSITION_TYPE_SELL": 1,
}
TRADE_MODE_NAMES = {0: "demo", 1: "contest", 2: "real"}


class BrokerError(RuntimeError):
    pass


@dataclass
class Fill:
    ok: bool
    retcode: int
    comment: str
    order: int | None = None
    deal: int | None = None
    price: float | None = None
    volume: float | None = None


def _load_module():
    try:
        import MetaTrader5 as mt5  # type: ignore
    except ImportError as e:  # not Windows, or package not installed
        raise BrokerError("MetaTrader5 package not available. It only runs on Windows: "
                          "pip install -r requirements-mt5.txt") from e
    return mt5


class MT5Broker:
    def __init__(self, module: Any | None = None, magic: int = 551177, deviation: int = 20):
        self._mod = module
        self.magic = magic
        self.deviation = deviation
        self.lock = threading.RLock()
        self.connected = False
        self.server_offset_s: int | None = None   # broker server clock minus UTC, learned from live ticks

    # ------------------------------------------------------------ plumbing
    @property
    def mt5(self):
        if self._mod is None:
            self._mod = _load_module()
        return self._mod

    def c(self, name: str) -> int:
        return getattr(self.mt5, name, DEFAULTS[name])

    def _err(self) -> str:
        try:
            return str(self.mt5.last_error())
        except Exception:  # noqa: BLE001
            return "unknown error"

    def connect(self) -> None:
        with self.lock:
            if self.connected and self.mt5.terminal_info() is not None:
                return
            kw: dict[str, Any] = {}
            if env("MT5_PATH"):
                kw["path"] = env("MT5_PATH")
            if env("MT5_LOGIN"):
                kw.update(login=int(env("MT5_LOGIN")), password=env("MT5_PASSWORD", ""),
                          server=env("MT5_SERVER", ""))
            kw["timeout"] = 10_000   # ms; don't hang a scan if the terminal is slow or closed
            if not self.mt5.initialize(**kw):
                raise BrokerError(f"Could not connect to the MT5 terminal: {self._err()}. "
                                  "Is MetaTrader 5 open and logged in?")
            self.connected = True
            log.info("connected to MT5")

    def shutdown(self) -> None:
        with self.lock:
            if self.connected:
                self.mt5.shutdown()
                self.connected = False

    # ------------------------------------------------------------ reads
    def account(self) -> dict:
        with self.lock:
            self.connect()
            a = self.mt5.account_info()
            t = self.mt5.terminal_info()
            if a is None:
                raise BrokerError(f"No account info: {self._err()}")
            return {
                "login": a.login, "server": a.server, "currency": a.currency,
                "balance": a.balance, "equity": a.equity, "margin_free": a.margin_free,
                "trade_mode": TRADE_MODE_NAMES.get(a.trade_mode, str(a.trade_mode)),
                "is_demo": a.trade_mode == self.c("ACCOUNT_TRADE_MODE_DEMO"),
                "account_trade_allowed": bool(getattr(a, "trade_allowed", True)),
                "terminal_trade_allowed": bool(getattr(t, "trade_allowed", True)) if t is not None else False,
            }

    def symbol(self, name: str) -> dict:
        with self.lock:
            self.connect()
            info = self.mt5.symbol_info(name)
            if info is None:
                raise BrokerError(f"Symbol {name} not found at this broker. Check config/live.yaml symbols")
            if not info.visible and not self.mt5.symbol_select(name, True):
                raise BrokerError(f"Could not add {name} to Market Watch: {self._err()}")
            tick = self.mt5.symbol_info_tick(name)
            if tick is None or not tick.bid or not tick.ask:
                raise BrokerError(f"No live price for {name} (market closed?)")
            return {"name": name, "bid": tick.bid, "ask": tick.ask, "time": tick.time,
                    "digits": info.digits, "point": info.point,
                    "volume_min": info.volume_min, "volume_max": info.volume_max, "volume_step": info.volume_step,
                    "stops_level": getattr(info, "trade_stops_level", 0),
                    "filling_mode": getattr(info, "filling_mode", 0)}

    def learn_server_offset(self, tick_time: int) -> None:
        """MT5 stamps ticks and bars in the broker's server time (often UTC+2/+3). A fresh tick tells us the offset:
        round (tick time - real UTC) to the nearest half hour. Stale ticks (market closed) are ignored."""
        diff = tick_time - time.time()
        rounded = round(diff / 1800) * 1800
        if abs(diff - rounded) < 300 and abs(rounded) <= 14 * 3600:
            self.server_offset_s = int(rounded)

    def rates(self, symbol: str, timeframe_min: int, count: int, fallback_offset_h: float | None = None):
        """Latest `count` bars as a list of dicts with a UTC epoch 'ts'. Raises BrokerError if unavailable."""
        with self.lock:
            self.connect()
            info = self.mt5.symbol_info(symbol)
            if info is None:
                raise BrokerError(f"Symbol {symbol} not found at this broker")
            if not info.visible:
                self.mt5.symbol_select(symbol, True)
            tick = self.mt5.symbol_info_tick(symbol)
            if tick is not None and tick.time:
                self.learn_server_offset(int(tick.time))
            tf = getattr(self.mt5, f"TIMEFRAME_M{timeframe_min}", timeframe_min)
            raw = self.mt5.copy_rates_from_pos(symbol, tf, 0, count)
            if raw is None or len(raw) == 0:
                raise BrokerError(f"No bars for {symbol}: {self._err()}")
            offset = self.server_offset_s
            if offset is None:
                if fallback_offset_h is None:
                    raise BrokerError("Can't tell the broker's server time zone yet (no live ticks). "
                                      "Set mt5_server_utc_offset_hours in config/live.yaml")
                offset = int(fallback_offset_h * 3600)
            names = raw.dtype.names if hasattr(raw, "dtype") else raw[0].keys()
            use_real = "real_volume" in names and sum(float(r["real_volume"]) for r in raw) > 0
            return [{"ts": int(r["time"]) - offset, "open": float(r["open"]), "high": float(r["high"]),
                     "low": float(r["low"]), "close": float(r["close"]),
                     "volume": float(r["real_volume"] if use_real else r["tick_volume"])} for r in raw], use_real

    def positions(self) -> list[dict]:
        """Open positions opened by this tool (matching magic number) only."""
        with self.lock:
            self.connect()
            rows = self.mt5.positions_get() or ()
            buy = self.c("POSITION_TYPE_BUY")
            return [{"ticket": p.ticket, "symbol": p.symbol, "side": "buy" if p.type == buy else "sell",
                     "volume": p.volume, "price_open": p.price_open, "sl": p.sl, "tp": p.tp,
                     "price_current": p.price_current, "profit": p.profit, "time": p.time,
                     "comment": getattr(p, "comment", "")}
                    for p in rows if p.magic == self.magic]

    def loss_at_price(self, symbol: str, side: str, volume: float, entry: float, exit_: float) -> float | None:
        """Loss in account currency if a position opened at entry is closed at exit_. None if MT5 cannot tell."""
        with self.lock:
            self.connect()
            t = self.c("ORDER_TYPE_BUY") if side == "buy" else self.c("ORDER_TYPE_SELL")
            p = self.mt5.order_calc_profit(t, symbol, volume, entry, exit_)
            return None if p is None else -p

    # ------------------------------------------------------------ writes
    def _filling(self, sym: dict) -> int:
        fm = sym.get("filling_mode") or 0
        if fm & self.c("SYMBOL_FILLING_FOK"):
            return self.c("ORDER_FILLING_FOK")
        if fm & self.c("SYMBOL_FILLING_IOC"):
            return self.c("ORDER_FILLING_IOC")
        return self.c("ORDER_FILLING_RETURN")

    def _send(self, req: dict) -> Fill:
        chk = self.mt5.order_check(req)
        if chk is None:
            return Fill(False, -1, f"order_check failed: {self._err()}")
        # order_check returns retcode 0 when the request is fine
        if chk.retcode not in (0, self.c("TRADE_RETCODE_DONE")):
            return Fill(False, chk.retcode, f"Rejected by order check: {chk.comment}")
        res = self.mt5.order_send(req)
        if res is None:
            return Fill(False, -1, f"order_send failed: {self._err()}")
        ok = res.retcode in (self.c("TRADE_RETCODE_DONE"), self.c("TRADE_RETCODE_PLACED"),
                             self.c("TRADE_RETCODE_DONE_PARTIAL"))
        return Fill(ok, res.retcode, res.comment, getattr(res, "order", None), getattr(res, "deal", None),
                    getattr(res, "price", None), getattr(res, "volume", None))

    def market_order(self, symbol: str, side: str, volume: float, sl: float | None, tp: float | None,
                     comment: str = "tradebuddy") -> Fill:
        with self.lock:
            sym = self.symbol(symbol)
            buy = side == "buy"
            req = {
                "action": self.c("TRADE_ACTION_DEAL"), "symbol": symbol, "volume": float(volume),
                "type": self.c("ORDER_TYPE_BUY") if buy else self.c("ORDER_TYPE_SELL"),
                "price": sym["ask"] if buy else sym["bid"],
                "deviation": self.deviation, "magic": self.magic, "comment": comment[:31],
                "type_time": self.c("ORDER_TIME_GTC"), "type_filling": self._filling(sym),
            }
            if sl:
                req["sl"] = round(float(sl), sym["digits"])
            if tp:
                req["tp"] = round(float(tp), sym["digits"])
            return self._send(req)

    def close_position(self, pos: dict, comment: str = "tradebuddy close") -> Fill:
        with self.lock:
            sym = self.symbol(pos["symbol"])
            closing_buy = pos["side"] == "sell"
            req = {
                "action": self.c("TRADE_ACTION_DEAL"), "symbol": pos["symbol"], "volume": float(pos["volume"]),
                "type": self.c("ORDER_TYPE_BUY") if closing_buy else self.c("ORDER_TYPE_SELL"),
                "position": pos["ticket"], "price": sym["ask"] if closing_buy else sym["bid"],
                "deviation": self.deviation, "magic": self.magic, "comment": comment[:31],
                "type_time": self.c("ORDER_TIME_GTC"), "type_filling": self._filling(sym),
            }
            return self._send(req)


_shared: MT5Broker | None = None
_shared_lock = threading.Lock()


def shared_broker(magic: int = 551177, deviation: int = 20) -> MT5Broker:
    """One connection per process: the MetaTrader5 package can only talk to one terminal at a time."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = MT5Broker(magic=magic, deviation=deviation)
        else:
            _shared.magic, _shared.deviation = magic, deviation
        return _shared
