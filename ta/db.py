"""SQLite storage. One file, no server."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument_key TEXT, market TEXT, symbol TEXT, kind TEXT,
    headline TEXT, summary TEXT, score REAL, detected_at TEXT, price REAL,
    metrics TEXT, evidence TEXT, conflicts TEXT,
    data_delay_min INTEGER, data_note TEXT,
    pushed INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_alerts_key ON alerts(instrument_key, kind, detected_at);

CREATE TABLE IF NOT EXISTS alert_outcomes (
    alert_id INTEGER, horizon TEXT, ret_pct REAL, ret_after_cost_pct REAL, evaluated_at TEXT,
    PRIMARY KEY (alert_id, horizon)
);

CREATE TABLE IF NOT EXISTS trader_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trader TEXT, market TEXT, strategy TEXT, symbol TEXT, instrument_key TEXT,
    direction TEXT, called_at TEXT, ref_price REAL, horizon_hours REAL,
    stop REAL, target REAL, source_url TEXT, note TEXT,
    status TEXT DEFAULT 'open', exit_price REAL, ret_pct REAL, ret_after_cost_pct REAL,
    max_adverse_pct REAL, closed_at TEXT
);

CREATE TABLE IF NOT EXISTS paper_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument_key TEXT, market TEXT, symbol TEXT, side TEXT, qty REAL,
    ref_price REAL, fill_price REAL, fees REAL, created_at TEXT, alert_id INTEGER, note TEXT
);

CREATE TABLE IF NOT EXISTS paper_account (
    id INTEGER PRIMARY KEY CHECK (id = 1), cash REAL, start_cash REAL
);

CREATE TABLE IF NOT EXISTS equity_curve (ts TEXT PRIMARY KEY, equity REAL);

CREATE TABLE IF NOT EXISTS iv_history (
    symbol TEXT, day TEXT, atm_iv REAL, PRIMARY KEY (symbol, day)
);

CREATE TABLE IF NOT EXISTS llm_spend (month TEXT PRIMARY KEY, usd REAL, calls INTEGER);

CREATE TABLE IF NOT EXISTS x_usage (day TEXT PRIMARY KEY, posts INTEGER);

CREATE TABLE IF NOT EXISTS prices (
    instrument_key TEXT PRIMARY KEY, price REAL, ts TEXT
);
"""

JSON_COLS = {"metrics", "evidence", "conflicts"}


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def execute(self, sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def query(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for c in JSON_COLS & d.keys():
                if d[c]:
                    d[c] = json.loads(d[c])
            out.append(d)
        return out

    def one(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    # convenience -----------------------------------------------------------
    def set_price(self, key: str, price: float, ts: str) -> None:
        self.execute(
            "INSERT INTO prices(instrument_key, price, ts) VALUES(?,?,?) "
            "ON CONFLICT(instrument_key) DO UPDATE SET price=excluded.price, ts=excluded.ts",
            (key, price, ts),
        )

    def get_price(self, key: str) -> float | None:
        r = self.one("SELECT price FROM prices WHERE instrument_key=?", (key,))
        return r["price"] if r else None
