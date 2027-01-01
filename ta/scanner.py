"""One scan = fetch every instrument, detect, investigate, store, push. Then score due calls and alerts."""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

import pandas as pd

from . import notify, paper, predictions, strategies, traders
from .config import Settings, load_settings
from .db import DB
from .detect.bars import bar_triggers, price_stats, time_of_day_rvol
from .detect.derivs import crypto_metrics, options_metrics, roll_window
from .models import Alert, Instrument
from .research import investigate
from .sources import get_source

log = logging.getLogger("scanner")


class Scanner:
    def __init__(self, settings: Settings | None = None, db: DB | None = None):
        self.s = settings or load_settings()
        self.db = db or DB(self.s.db_path)
        self.bars: dict[str, pd.DataFrame] = {}
        self.errors: dict[str, str] = {}
        self.last_run: str | None = None
        self.running = False
        self._lock = threading.Lock()
        self._refreshed: dict[str, float] = {}   # instrument key -> when refresh() last ran
        self.live = None   # LiveTrader, attached by the API process when MT5 trading is configured

    # ------------------------------------------------------------ price helpers
    def price_at(self, key: str, iso: str) -> float | None:
        df = self.bars.get(key)
        if df is None:
            return None
        after = df[df.index >= pd.Timestamp(iso)]
        return float(after["close"].iloc[0]) if len(after) else None

    def path_since(self, key: str, iso: str) -> list[float] | None:
        df = self.bars.get(key)
        if df is None:
            return None
        return df[df.index >= pd.Timestamp(iso)]["close"].tolist()

    def refresh(self, key: str, max_age_s: int = 60) -> bool:
        """Top up one market's bars between scans, so the open chart and new predictions use a current price.
        Returns True when new prices came in. Any failure keeps the bars from the last scan."""
        inst = next((i for i in self.s.instruments if i.key == key), None)
        old = self.bars.get(key)
        if inst is None or old is None or old.empty or self.s.demo:    # demo prices are made up anew on each call
            return False
        if time.monotonic() - self._refreshed.get(key, float("-inf")) < max_age_s:
            return False
        self._refreshed[key] = time.monotonic()
        try:
            new = get_source(inst.source).bars(inst, 5, 3)
        except Exception as e:  # noqa: BLE001
            log.info("refresh %s failed: %s", key, e)
            return False
        if new.empty or new.attrs.get("volume_note") != old.attrs.get("volume_note"):
            return False                          # another feed answered; don't mix two feeds in one chart
        new.index = new.index.tz_convert(old.index.tz)
        df = pd.concat([old[old.index < new.index[0]], new])
        df.attrs.update(old.attrs)
        self.bars[key] = df
        self.db.set_price(key, float(df["close"].iloc[-1]), datetime.now(timezone.utc).isoformat())
        return True

    # ------------------------------------------------------------ per instrument
    def _scan_one(self, inst: Instrument) -> Alert | None:
        src = get_source(inst.source)
        th = self.s.thresholds
        df = src.bars(inst, 5, self.s.baseline_days + 2)
        self.bars[inst.key] = df
        now = datetime.now(timezone.utc).isoformat()
        self.db.set_price(inst.key, float(df["close"].iloc[-1]), now)

        # Look at every bar since the last scan, including the one that was still forming back then.
        rv = time_of_day_rvol(df, self.s.baseline_days, recent_min=self.s.scan_interval_min)
        px = price_stats(df, inst.market, recent_min=self.s.scan_interval_min)
        metrics = {**(rv or {}), **px}
        triggers: list[str] = [] if inst.market == "options" else bar_triggers(rv, px, th)
        contracts: list[dict] = []
        delay = int(df.attrs.get("delay_min", 0))
        note = df.attrs.get("volume_note", "")

        if inst.market in ("crypto", "options"):
            snap = src.snapshot(inst)
            if inst.market == "crypto":
                m, t = crypto_metrics(snap, th)
            else:
                hist = [r["atm_iv"] for r in self.db.query(
                    "SELECT atm_iv FROM iv_history WHERE symbol=? ORDER BY day DESC LIMIT 250", (inst.symbol,))]
                m, t, contracts = options_metrics(snap, th, hist)
                if m.get("atm_iv"):
                    self.db.execute("INSERT OR REPLACE INTO iv_history VALUES(?,?,?)",
                                    (inst.symbol, str(datetime.now(timezone.utc).date()), m["atm_iv"]))
                delay = max(delay, 15)
                note = "Delayed option chain snapshot"
            metrics.update(m)
            triggers += t

        if not triggers:
            return None
        kind = "+".join(sorted(triggers))
        since = (datetime.now(timezone.utc) - timedelta(minutes=self.s.cooldown_min)).isoformat()
        if self.db.one("SELECT 1 FROM alerts WHERE instrument_key=? AND kind=? AND detected_at>?",
                       (inst.key, kind, since)):
            return None

        roll_note = roll_window(inst.extra.get("roll"))[1] if inst.market == "futures" else ""
        alert = investigate(self.db, inst, triggers, metrics, th=th, delay_min=delay, volume_note=note,
                            roll_note=roll_note, contracts=contracts, fetch_news=not self.s.demo)
        return self._save(alert)

    def _save(self, a: Alert) -> Alert:
        d = asdict(a)
        cur = self.db.execute(
            "INSERT INTO alerts(instrument_key, market, symbol, kind, headline, summary, score, detected_at, price,"
            " metrics, evidence, conflicts, data_delay_min, data_note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (a.instrument_key, a.market, a.symbol, a.kind, a.headline, a.summary, a.score, a.detected_at, a.price,
             json.dumps(d["metrics"]), json.dumps(d["evidence"]), json.dumps(d["conflicts"]),
             a.data_delay_min, a.data_note))
        a.id = cur.lastrowid
        return a

    # ------------------------------------------------------------ full run
    def run(self) -> list[Alert]:
        if not self._lock.acquire(blocking=False):
            log.info("scan already running, skipped")
            return []
        self.running = True
        try:
            return self._run()
        finally:
            self.running = False
            self._lock.release()

    def _run(self) -> list[Alert]:
        alerts: list[Alert] = []
        log.info("scan started: %d instruments", len(self.s.instruments))

        def work(inst: Instrument):
            try:
                res = self._scan_one(inst)
                self.errors.pop(inst.key, None)
                return res
            except Exception as e:  # noqa: BLE001
                self.errors[inst.key] = f"{type(e).__name__}: {e}"
                log.warning("scan %s failed: %s", inst.key, e)
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            alerts = [a for a in pool.map(work, self.s.instruments) if a is not None]

        alerts.sort(key=lambda a: a.score, reverse=True)
        for a in alerts:
            if a.score >= self.s.alert_min_score:
                sent = notify.push(a)
                if sent:
                    self.db.execute("UPDATE alerts SET pushed=1 WHERE id=?", (a.id,))
            if self.live is not None:
                try:
                    self.live.propose_from_alert(a)
                except Exception as e:  # noqa: BLE001
                    log.warning("live proposal for %s failed: %s", a.instrument_key, e)

        cost_bps = {m: paper.round_trip_bps(self.s.costs, m) for m in self.s.costs}
        traders.close_due_calls(self.db, self.db.get_price, cost_bps, self.path_since)
        paper.evaluate_alerts(self.db, self.s.costs, self.price_at)
        paper.snapshot_equity(self.db)
        try:
            strategies.check_watched(self, notify.telegram)
        except Exception as e:  # noqa: BLE001
            log.warning("strategy watch failed: %s", e)
        try:
            predictions.score(self.db, self.bars, notify.telegram)
        except Exception as e:  # noqa: BLE001
            log.warning("scoring predictions failed: %s", e)
        self.last_run = datetime.now(timezone.utc).isoformat()
        log.info("scan done: %d alerts, %d errors", len(alerts), len(self.errors))
        return alerts


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    for a in Scanner().run():
        print(f"{a.score:5.1f}  {a.headline}\n       {a.summary}\n")
