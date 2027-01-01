"""Trade proposals, approval, execution and the kill switch.

Flow: strong alert -> proposal (pending) -> you approve on the dashboard -> hard limits re-checked
against the live account -> market order with stop loss and take profit -> result logged.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from .. import areas
from ..config import ROOT, env
from ..db import DB
from .mt5_broker import BrokerError, MT5Broker, shared_broker
from .symbols import mt5_symbol
from .risk import Limits, check_order, daily_limit_hit, daily_loss, normalize_volume

log = logging.getLogger("live")

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT, expires_at TEXT, source TEXT, alert_id INTEGER,
    instrument_key TEXT, market TEXT, mt5_symbol TEXT, side TEXT, volume REAL,
    ref_price REAL, sl REAL, tp REAL, stop_pct REAL, target_pct REAL, reason TEXT,
    status TEXT DEFAULT 'pending',          -- pending | filled | refused | failed | rejected | expired
    status_note TEXT, decided_at TEXT, ticket INTEGER, fill_price REAL, fill_volume REAL
);
CREATE TABLE IF NOT EXISTS live_state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS live_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, text TEXT
);
"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def load_live_config(path: Path | None = None) -> dict:
    path = path or Path(env("TA_LIVE_CONFIG", str(ROOT / "config" / "live.yaml")))
    return (yaml.safe_load(path.read_text()) or {}) if path.exists() else {"enabled": False}


class LiveTrader:
    def __init__(self, db: DB, cfg: dict | None = None, broker: MT5Broker | None = None):
        self.db = db
        self.cfg = cfg if cfg is not None else load_live_config()
        self.lim = Limits.from_dict(self.cfg.get("limits"))
        self.broker = broker or shared_broker(magic=int(self.cfg.get("magic", 551177)),
                                              deviation=int(self.cfg.get("deviation_points", 20)))
        with db.lock:
            db.conn.executescript(SCHEMA)
            db.conn.commit()

    # ------------------------------------------------------------ state
    def _get(self, key: str) -> str | None:
        r = self.db.one("SELECT value FROM live_state WHERE key=?", (key,))
        return r["value"] if r else None

    def _set(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO live_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))

    def event(self, text: str, level: str = "info", push: bool = False,
              buttons: list[list[tuple[str, str]]] | None = None) -> None:
        self.db.execute("INSERT INTO live_events(ts, level, text) VALUES(?,?,?)", (now().isoformat(), level, text))
        getattr(log, "warning" if level != "info" else "info")(text)
        if push:
            try:
                from .. import notify
                notify.telegram(f"[MT5] {text}", buttons=buttons)
            except Exception as e:  # noqa: BLE001
                log.warning("push failed: %s", e)

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled"))

    def armed(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "Live trading is off (config/live.yaml enabled: false)"
        if env("LIVE_TRADING", "0") != "1":
            return False, "Live trading is off (LIVE_TRADING is not 1 in .env)"
        return True, ""

    @property
    def killed(self) -> bool:
        return self._get("kill") == "1"

    def trading_day(self) -> str:
        return (now() - timedelta(hours=self.lim.day_reset_hour_utc)).date().isoformat()

    def day_start_equity(self) -> float | None:
        v = self._get(f"day_start:{self.trading_day()}")
        return float(v) if v else None

    # ------------------------------------------------------------ symbols
    def mt5_symbol(self, instrument_key: str) -> str | None:
        return mt5_symbol(self.cfg, instrument_key)

    # ------------------------------------------------------------ proposals
    def propose_from_alert(self, alert: Any) -> int | None:
        """Called by the scanner for every new alert. Returns the proposal id, or None if skipped."""
        if not (self.enabled and self.cfg.get("auto_propose", True)):
            return None
        if alert.score < float(self.cfg.get("propose_min_score", 70)):
            return None
        if alert.market not in self.cfg.get("propose_markets", ["forex", "futures", "crypto", "stocks"]):
            return None
        move = (alert.metrics or {}).get("day_move_pct") or 0
        if not move:
            return None
        side = "buy" if move > 0 else "sell"
        reason = f"Alert #{alert.id} (score {alert.score:.0f}): {alert.headline}. Follows the move direction."
        try:
            return self.propose(alert.instrument_key, side, alert_id=alert.id, reason=reason, source="alert")
        except (BrokerError, ValueError) as e:
            self.event(f"No proposal for {alert.instrument_key}: {e}", "warn")
            return None

    def tradable(self, instrument_key: str) -> tuple[bool, str]:
        """Could this market be traded on the connected account at all? The reason is shown to a beginner."""
        ok, why = self.armed()
        if not ok:
            return False, why
        symbol = self.mt5_symbol(instrument_key)
        if not symbol:
            return False, "This market isn't linked to MT5"
        try:
            self.broker.symbol(symbol)
        except BrokerError as e:
            return False, str(e)
        return True, ""

    def propose_from_area(self, instrument_key: str, area: dict, name: str) -> int | None:
        """Price is back at a peak they marked: suggest a sell with its stop above the peak and its target halfway
        to the low. Goes through propose(), so approval and every limit apply. Says why when it can't."""
        lv = areas.levels(area)
        try:
            ok, why = self.tradable(instrument_key)
            if ok and self.killed:
                ok, why = False, "the kill switch is on"
            if not ok:
                raise ValueError(why)
            bid = self.broker.symbol(self.mt5_symbol(instrument_key))["bid"]
            # The levels come from the chart. Check them against MT5's own price: it may have moved on, or differ.
            if bid > lv["above"] or bid - lv["half"] < lv["stop"] - bid:
                raise ValueError(f"the MT5 price ({bid:.6g}) is no longer close enough to the peak")
            return self.propose(instrument_key, "sell", sl=lv["stop"], tp=lv["half"], source="area",
                                reason=f"Price is back at the peak you marked in \"{name}\". Stop loss {lv['stop']:.6g}, "
                                       f"target {lv['half']:.6g}. It can go either way: in our test, selling at an old "
                                       "peak won about half the time and lost a little after costs.")
        except (BrokerError, ValueError) as e:
            self.event(f"No trade suggested for \"{name}\": {e}", "warn", push=True)
            return None

    def propose(self, instrument_key: str, side: str, *, volume: float | None = None, sl: float | None = None,
                tp: float | None = None, alert_id: int | None = None, reason: str = "", source: str = "manual") -> int:
        side = side.lower()
        if side not in ("buy", "sell"):
            raise ValueError("side must be buy or sell")
        market = instrument_key.split(":", 1)[0]
        symbol = self.mt5_symbol(instrument_key)
        if not symbol:
            raise ValueError(f"{instrument_key} has no MT5 symbol mapping in config/live.yaml")
        if self.db.one("SELECT 1 FROM live_proposals WHERE instrument_key=? AND status='pending'", (instrument_key,)):
            raise ValueError(f"There is already a pending proposal for {instrument_key}")
        st = (self.cfg.get("stops") or {}).get(market, {})
        q = self.broker.symbol(symbol)
        ref = q["ask"] if side == "buy" else q["bid"]
        t = now()
        cur = self.db.execute(
            "INSERT INTO live_proposals(created_at, expires_at, source, alert_id, instrument_key, market, mt5_symbol,"
            " side, volume, ref_price, sl, tp, stop_pct, target_pct, reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t.isoformat(), (t + timedelta(minutes=int(self.cfg.get("proposal_ttl_minutes", 10)))).isoformat(),
             source, alert_id, instrument_key, market, symbol, side,
             float(volume or self.cfg.get("default_lot", 0.01)), ref, sl, tp,
             st.get("stop_pct"), st.get("target_pct"), reason))
        pid = cur.lastrowid
        needs_ok = self.cfg.get("require_approval", True)
        lots = float(volume or self.cfg.get("default_lot", 0.01))
        self.event(f"Proposal #{pid}: {side.upper()} {lots} lots {symbol} near {ref}. {reason}".strip(), push=True,
                   buttons=[[(f"✅ Approve {side.upper()} {lots} {symbol}", f"tb:a:{pid}"),
                             ("❌ Reject", f"tb:r:{pid}")]] if needs_ok else None)
        if not needs_ok:
            self.approve(pid, auto=True)
        return pid

    def _finish(self, pid: int, status: str, note: str, **cols) -> dict:
        sets = ", ".join(f"{k}=?" for k in cols)
        self.db.execute(f"UPDATE live_proposals SET status=?, status_note=?, decided_at=?{', ' + sets if sets else ''}"
                        " WHERE id=?", (status, note, now().isoformat(), *cols.values(), pid))
        return self.db.one("SELECT * FROM live_proposals WHERE id=?", (pid,))

    def reject(self, pid: int) -> dict:
        p = self.db.one("SELECT * FROM live_proposals WHERE id=?", (pid,))
        if not p or p["status"] != "pending":
            raise ValueError("Proposal is not pending")
        return self._finish(pid, "rejected", "Rejected by you")

    def expire_old(self) -> int:
        cur = self.db.execute("UPDATE live_proposals SET status='expired', status_note='Not approved in time',"
                              " decided_at=? WHERE status='pending' AND expires_at < ?",
                              (now().isoformat(), now().isoformat()))
        return cur.rowcount

    def account_problems(self, acct: dict) -> list[str]:
        why = []
        if not acct["is_demo"]:
            if not (self.cfg.get("allow_real_account") and env("LIVE_ALLOW_REAL", "0") == "1"):
                why.append(f"Account {acct['login']} is a {acct['trade_mode']} account. Real-money trading is off "
                           "(needs allow_real_account: true in live.yaml and LIVE_ALLOW_REAL=1)")
        if not acct["terminal_trade_allowed"]:
            why.append("Algo Trading is switched off in the MT5 terminal")
        if not acct["account_trade_allowed"]:
            why.append("The broker does not allow trading on this account")
        return why

    def approve(self, pid: int, *, volume: float | None = None, sl: float | None = None, tp: float | None = None,
                auto: bool = False) -> dict:
        self.expire_old()
        p = self.db.one("SELECT * FROM live_proposals WHERE id=?", (pid,))
        if not p:
            raise ValueError("No such proposal")
        if p["status"] != "pending":
            raise ValueError(f"Proposal is {p['status']}, not pending")
        ok, why = self.armed()
        if not ok:
            return self._finish(pid, "refused", why)
        try:
            return self._execute(p, volume=volume, sl=sl, tp=tp, auto=auto)
        except BrokerError as e:
            self.event(f"Proposal #{pid} failed: {e}", "error", push=True)
            return self._finish(pid, "failed", str(e))

    def _execute(self, p: dict, *, volume, sl, tp, auto: bool) -> dict:
        b = self.broker
        acct = b.account()
        self._ensure_day_start(acct["equity"])
        q = b.symbol(p["mt5_symbol"])
        side = p["side"]
        entry = q["ask"] if side == "buy" else q["bid"]
        sign = 1 if side == "buy" else -1

        drift = abs(entry / p["ref_price"] - 1) * 100
        max_drift = float(self.cfg.get("max_price_drift_pct", 0.3))
        if drift > max_drift:
            return self._finish(p["id"], "refused", f"Price moved {drift:.2f}% since the proposal (max {max_drift}%)."
                                " Make a new proposal")

        sl = sl or p["sl"] or (entry * (1 - sign * p["stop_pct"] / 100) if p["stop_pct"] else None)
        tp = tp or p["tp"] or (entry * (1 + sign * p["target_pct"] / 100) if p["target_pct"] else None)
        vol = normalize_volume(float(volume or p["volume"]), q["volume_step"], q["volume_min"], q["volume_max"])
        positions = b.positions()
        loss_at_stop = b.loss_at_price(p["mt5_symbol"], side, vol, entry, sl) if (sl and vol) else None

        reasons = check_order(self.lim, side=side, volume=vol, entry=entry, sl=sl, tp=tp, positions=positions,
                              kill=self.killed, day_start_equity=self.day_start_equity(), equity=acct["equity"],
                              loss_at_stop=loss_at_stop, account_ok=self.account_problems(acct))
        if reasons:
            self.event(f"Proposal #{p['id']} refused: " + "; ".join(reasons), "warn")
            return self._finish(p["id"], "refused", "; ".join(reasons), sl=sl, tp=tp, volume=vol)

        fill = b.market_order(p["mt5_symbol"], side, vol, sl, tp, comment=f"tb#{p['id']}")
        if not fill.ok:
            self.event(f"Proposal #{p['id']} rejected by broker ({fill.retcode}): {fill.comment}", "error", push=True)
            return self._finish(p["id"], "failed", f"Broker: {fill.retcode} {fill.comment}", sl=sl, tp=tp, volume=vol)
        self.event(f"{'Auto-filled' if auto else 'Filled'} #{p['id']}: {side.upper()} {fill.volume or vol}"
                   f" {p['mt5_symbol']} at {fill.price}, SL {sl if sl else 'none'}, TP {tp if tp else 'none'}",
                   push=True)
        return self._finish(p["id"], "filled", fill.comment or "done", sl=sl, tp=tp, volume=vol,
                            ticket=fill.order, fill_price=fill.price, fill_volume=fill.volume or vol)

    # ------------------------------------------------------------ kill switch & guard
    def _ensure_day_start(self, equity: float) -> None:
        key = f"day_start:{self.trading_day()}"
        if self._get(key) is None:
            self._set(key, str(equity))

    def set_kill(self, on: bool, reason: str = "Manual", close: bool | None = None) -> dict:
        self._set("kill", "1" if on else "0")
        self._set("kill_reason", reason if on else "")
        closed: list[dict] = []
        if on:
            self.db.execute("UPDATE live_proposals SET status='rejected', status_note='Kill switch', decided_at=?"
                            " WHERE status='pending'", (now().isoformat(),))
            self.event(f"KILL SWITCH ON: {reason}", "error", push=True)
            if self.lim.close_positions_on_kill if close is None else close:
                closed = self.close_all()
        else:
            self.event("Kill switch off", push=True)
        return {"kill": on, "closed": closed}

    def close_all(self) -> list[dict]:
        out = []
        for pos in self.broker.positions():
            f = self.broker.close_position(pos)
            out.append({"ticket": pos["ticket"], "symbol": pos["symbol"], "ok": f.ok, "comment": f.comment})
            self.event(f"Close {pos['symbol']} #{pos['ticket']}: {'ok' if f.ok else f.comment}",
                       "info" if f.ok else "error")
        return out

    def guard(self) -> None:
        """Runs every 30 s: expire proposals, record start-of-day equity, trip the kill switch on the daily loss cap."""
        self.expire_old()
        if not self.enabled:
            return
        try:
            acct = self.broker.account()
        except BrokerError as e:
            self._set("last_error", str(e))
            return
        self._set("last_error", "")
        self._ensure_day_start(acct["equity"])
        hit = daily_limit_hit(self.lim, self.day_start_equity(), acct["equity"])
        if hit and not self.killed:
            self.set_kill(True, hit)

    def status(self) -> dict:
        ok, why = self.armed()
        out: dict[str, Any] = {"enabled": self.enabled, "armed": ok, "armed_reason": why, "kill": self.killed,
                               "kill_reason": self._get("kill_reason") or "", "require_approval":
                               bool(self.cfg.get("require_approval", True)), "limits": self.lim.__dict__,
                               "account": None, "positions": [], "error": None}
        if self.enabled:
            try:
                acct = self.broker.account()
                start = self.day_start_equity()
                out.update(account=acct, positions=self.broker.positions(), day_start_equity=start,
                           daily_loss=daily_loss(start, acct["equity"]), account_problems=self.account_problems(acct))
            except BrokerError as e:
                out["error"] = str(e)
        return out
