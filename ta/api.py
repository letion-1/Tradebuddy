"""Dashboard + API + scheduler in one process.

    uvicorn ta.api:app --host 0.0.0.0 --port 8080
"""
from __future__ import annotations

import csv
import io
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

from . import paper, traders
from .config import env
from .live import LiveTrader
from .analyst import TelegramAnalyst
from .telegram_bot import TelegramButtons
from .scanner import Scanner

LOG_FILE = Path(env("TA_LOG", str(Path(__file__).resolve().parent.parent / "data" / "tradebuddy.log")))
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                    handlers=[logging.StreamHandler(), logging.FileHandler(LOG_FILE, encoding="utf-8")])
# The 30-second MT5 guard would flood the log with "Running job" lines; keep only scheduler warnings.
logging.getLogger("apscheduler").setLevel(logging.WARNING)

from .winconsole import disable_quick_edit  # noqa: E402

disable_quick_edit()   # a stray click in the Tradebuddy window would otherwise freeze the server
STATIC = Path(__file__).parent / "static"
scanner: Scanner | None = None
live: LiveTrader | None = None
telegram: TelegramButtons | None = None   # shared Telegram poller: register_command / register_callback
sched = BackgroundScheduler(timezone="UTC")
security = HTTPBasic(auto_error=False)


def auth(creds: HTTPBasicCredentials | None = Depends(security)):
    pw = env("DASHBOARD_PASSWORD")
    if not pw:
        return
    if not creds or not (secrets.compare_digest(creds.username, env("DASHBOARD_USER", "admin"))
                         and secrets.compare_digest(creds.password, pw)):
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})


@asynccontextmanager
async def lifespan(_: FastAPI):
    global scanner, live, telegram
    scanner = Scanner()
    live = LiveTrader(scanner.db)
    scanner.live = live
    if env("TA_NO_SCHEDULER") != "1":
        sched.add_job(scanner.run, "interval", minutes=scanner.s.scan_interval_min,
                      id="scan", max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc))
        sched.add_job(live.guard, "interval", seconds=30, id="live_guard", max_instances=1, coalesce=True)
        sched.start()
        telegram = TelegramButtons(live)
        if telegram.configured:
            analyst = TelegramAnalyst(scanner, telegram)
            analyst.register()
            every = int(env("MARKET_UPDATE_EVERY_MIN", "60"))
            if every > 0:
                sched.add_job(analyst.scheduled, "interval", minutes=every, id="market_update",
                              max_instances=1, coalesce=True)
        telegram.start()
    yield
    if env("TA_NO_SCHEDULER") != "1":
        telegram.stop.set()
    if sched.running:
        sched.shutdown(wait=False)


app = FastAPI(title="Tradebuddy", lifespan=lifespan, dependencies=[Depends(auth)])


def S() -> Scanner:
    assert scanner is not None
    return scanner


def L() -> LiveTrader:
    assert live is not None
    return live


# ---------------------------------------------------------------- pages
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


# ---------------------------------------------------------------- status & watchlist
@app.get("/api/status")
def status():
    s = S()
    job = sched.get_job("scan") if sched.running else None
    nxt = job.next_run_time.isoformat() if job and job.next_run_time else None
    return {"last_run": s.last_run, "next_run": nxt, "running": s.running, "demo": s.s.demo,
            "interval_min": s.s.scan_interval_min,
            "push_min_score": s.s.alert_min_score, "errors": s.errors,
            "channels": {"telegram": bool(env("TELEGRAM_BOT_TOKEN")), "email": bool(env("SMTP_HOST")),
                         "whatsapp": bool(env("WHATSAPP_TOKEN"))},
            "keys": {"finnhub": bool(env("FINNHUB_TOKEN")), "oanda": bool(env("OANDA_TOKEN")),
                     "alpaca": bool(env("ALPACA_KEY_ID")),
                     "anthropic": bool(env("ANTHROPIC_API_KEY")), "openrouter": bool(env("OPENROUTER_API_KEY")), "x": bool(env("X_BEARER_TOKEN"))}}


def _mt5_reason(why: str) -> str:
    w = why.lower()
    if "not found" in w and "symbol" in w:
        return "symbol not at broker"
    if "package not available" in w:
        return "MT5 package not installed"
    if "ipc" in w or "could not connect" in w:
        return "MT5 not open"
    return "MT5 unavailable"


def _effective_source(name: str, inst=None) -> tuple[str, str]:
    """(short label for the table, full explanation for the tooltip)"""
    if name == "mt5" and inst is not None:
        from .sources import get_source
        why = get_source("mt5").fell_back.get(inst.key)
        fb, fb_detail = _effective_source(inst.extra.get("fallback_source", "yfinance"))
        if why:
            return f"{fb} · {_mt5_reason(why)}", f"Using {fb} because MT5 prices failed: {why}. {fb_detail}".strip()
        return f"mt5 {inst.extra.get('mt5')} (real-time)", "Real-time bars from your MT5 terminal"
    if name == "oanda" and not env("OANDA_TOKEN"):
        return "yfinance", "No OANDA_TOKEN in .env, so Yahoo is used"
    if name == "alpaca":
        missing = [k for k in ("ALPACA_KEY_ID", "ALPACA_SECRET") if not env(k)]
        if missing:
            return "yfinance (no Alpaca key yet)", f"{' and '.join(missing)} not found in .env. Run: .venv\\Scripts\\python -m ta.check_env"
        return "alpaca (real-time)", "Alpaca free IEX feed"
    return name, ""


@app.get("/api/watchlist")
def watchlist():
    s = S()
    out = []
    for i in s.s.instruments:
        src, detail = _effective_source(i.source, i)
        p = s.db.one("SELECT price, ts FROM prices WHERE instrument_key=?", (i.key,))
        last = s.db.one("SELECT score, headline, detected_at FROM alerts WHERE instrument_key=?"
                        " ORDER BY detected_at DESC LIMIT 1", (i.key,))
        out.append({"key": i.key, "market": i.market, "symbol": i.symbol, "label": i.label, "source": src, "source_detail": detail,
                    "price": p and p["price"], "price_ts": p and p["ts"], "last_alert": last,
                    "error": s.errors.get(i.key)})
    return out


@app.post("/api/scan")
def scan_now():
    alerts = S().run()
    return {"alerts": len(alerts)}


# ---------------------------------------------------------------- alerts
@app.get("/api/alerts")
def alerts(market: str | None = None, min_score: float = 0, limit: int = 100):
    sql, p = "SELECT * FROM alerts WHERE score >= ?", [min_score]
    if market:
        sql += " AND market = ?"
        p.append(market)
    rows = S().db.query(sql + " ORDER BY detected_at DESC LIMIT ?", p + [limit])
    for r in rows:
        r["outcomes"] = S().db.query("SELECT horizon, ret_pct, ret_after_cost_pct FROM alert_outcomes"
                                     " WHERE alert_id=?", (r["id"],))
    return rows


@app.get("/api/signals/stats")
def signal_stats():
    return paper.signal_stats(S().db)


# ---------------------------------------------------------------- traders
class CallIn(BaseModel):
    trader: str
    market: str
    strategy: str
    symbol: str
    direction: str
    horizon_hours: float = 24
    ref_price: float | None = None
    called_at: str | None = None
    stop: float | None = None
    target: float | None = None
    source_url: str | None = None
    note: str | None = None


def _add(c: CallIn) -> int:
    ref = c.ref_price or S().db.get_price(f"{c.market}:{c.symbol}")
    if not ref:
        raise HTTPException(400, "No reference price: give ref_price, or add the symbol to the watchlist")
    data = c.model_dump()
    data["ref_price"] = ref
    try:
        return traders.add_call(S().db, **data)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/traders/calls")
def add_call(c: CallIn):
    return {"id": _add(c)}


@app.post("/api/traders/import")
def import_calls(body: dict):
    """CSV text with header: trader,market,strategy,symbol,direction,horizon_hours,ref_price,called_at,source_url"""
    n = 0
    for row in csv.DictReader(io.StringIO(body.get("csv", ""))):
        row = {k: (v or None) for k, v in row.items() if k}
        _add(CallIn(**row))
        n += 1
    return {"imported": n}


@app.get("/api/traders/calls")
def list_calls(limit: int = 200):
    return S().db.query("SELECT * FROM trader_calls ORDER BY called_at DESC LIMIT ?", (limit,))


@app.get("/api/traders/leaderboard")
def leaderboard(market: str | None = None, strategy: str | None = None):
    return {"label": traders.LABEL, "rows": traders.leaderboard(S().db, market, strategy)}


# ---------------------------------------------------------------- paper portfolio
class OrderIn(BaseModel):
    instrument_key: str
    side: str
    qty: float
    alert_id: int | None = None
    note: str | None = None


@app.post("/api/paper/orders")
def place(o: OrderIn):
    try:
        return paper.place_order(S().db, S().s.costs, **o.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/paper")
def portfolio():
    db = S().db
    return {**paper.summary(db),
            "orders": db.query("SELECT * FROM paper_orders ORDER BY created_at DESC LIMIT 100"),
            "equity_curve": db.query("SELECT * FROM equity_curve ORDER BY ts DESC LIMIT 2000")[::-1]}


# ---------------------------------------------------------------- live trading (MT5)
class ProposalIn(BaseModel):
    instrument_key: str
    side: str
    volume: float | None = None
    sl: float | None = None
    tp: float | None = None


class ApproveIn(BaseModel):
    volume: float | None = None
    sl: float | None = None
    tp: float | None = None


class KillIn(BaseModel):
    on: bool
    close_positions: bool | None = None
    reason: str = "Manual"


@app.get("/api/live")
def live_status():
    lt = L()
    lt.expire_old()
    return {**lt.status(),
            "proposals": lt.db.query("SELECT * FROM live_proposals ORDER BY id DESC LIMIT 100"),
            "events": lt.db.query("SELECT * FROM live_events ORDER BY id DESC LIMIT 100")}


def _live_call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:  # noqa: BLE001  (BrokerError and anything MT5 throws)
        raise HTTPException(502, f"{type(e).__name__}: {e}") from e


@app.post("/api/live/proposals")
def live_propose(p: ProposalIn):
    if not L().enabled:
        raise HTTPException(400, "Live trading is off in config/live.yaml")
    return {"id": _live_call(L().propose, p.instrument_key, p.side, volume=p.volume, sl=p.sl, tp=p.tp,
                             reason="Manual proposal from the dashboard")}


@app.post("/api/live/proposals/{pid}/approve")
def live_approve(pid: int, body: ApproveIn | None = None):
    b = body or ApproveIn()
    return _live_call(L().approve, pid, volume=b.volume, sl=b.sl, tp=b.tp)


@app.post("/api/live/proposals/{pid}/reject")
def live_reject(pid: int):
    return _live_call(L().reject, pid)


@app.post("/api/live/kill")
def live_kill(k: KillIn):
    return _live_call(L().set_kill, k.on, k.reason, k.close_positions)


@app.post("/api/live/close_all")
def live_close_all():
    return {"closed": _live_call(L().close_all)}
