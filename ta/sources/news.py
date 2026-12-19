"""Catalysts: company news + earnings (Finnhub free key) and the weekly economic calendar."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import time

import requests

from ..config import env
from ..models import Evidence, Instrument

FINNHUB = "https://finnhub.io/api/v1"
FF_CAL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def _finnhub(path: str, **params):
    token = env("FINNHUB_TOKEN")
    if not token:
        return None
    params = {("from" if k == "_from" else k): v for k, v in params.items()}
    r = requests.get(f"{FINNHUB}{path}", params={**params, "token": token}, timeout=15)
    r.raise_for_status()
    return r.json()


@lru_cache(maxsize=4)
def _econ_calendar(cache_bucket: int) -> list[dict]:
    try:
        r = requests.get(FF_CAL, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception:  # noqa: BLE001
        return []


def news_for(inst: Instrument, hours: int = 24) -> list[Evidence]:
    """Headlines that could explain a move. Empty when no key or nothing found."""
    out: list[Evidence] = []
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    try:
        if inst.market in ("stocks", "options"):
            today = date.today()
            items = _finnhub("/company-news", symbol=inst.symbol.split(".")[0],
                             _from=str(today - timedelta(days=2)), to=str(today)) or []
        elif inst.market == "crypto":
            base = inst.symbol.split("/")[0].upper()
            items = [i for i in (_finnhub("/news", category="crypto") or [])
                     if base in (i.get("headline", "") + i.get("related", "")).upper()]
        else:
            items = []
    except Exception:  # noqa: BLE001
        items = []
    for i in items[:50]:
        ts = datetime.fromtimestamp(i.get("datetime", 0), timezone.utc)
        if ts >= since:
            out.append(Evidence(i.get("headline", ""), i.get("source", "Finnhub"), ts.isoformat(), i.get("url")))
    return out[:5]


def earnings_today(symbol: str) -> Evidence | None:
    try:
        today = str(date.today())
        j = _finnhub("/calendar/earnings", _from=today, to=today, symbol=symbol.split(".")[0]) or {}
    except Exception:  # noqa: BLE001
        return None
    for e in j.get("earningsCalendar", []):
        surprise = ""
        if e.get("epsActual") is not None and e.get("epsEstimate") is not None:
            surprise = f" EPS {e['epsActual']} vs est. {e['epsEstimate']}."
        return Evidence(f"Earnings released today ({e.get('hour', '')}).{surprise}", "Finnhub earnings calendar", today)
    return None


def econ_events_for(inst: Instrument, hours: int = 6) -> list[Evidence]:
    """High/medium impact macro releases near now for the currencies in a pair (or USD for index futures)."""
    if inst.market == "forex":
        ccys = set(inst.symbol.replace("/", "_").split("_"))
    elif inst.market == "futures":
        ccys = {"USD"}
    else:
        return []
    now = datetime.now(timezone.utc)
    out = []
    for e in _econ_calendar(int(time.time() // 3600)):
        if e.get("country") not in ccys or e.get("impact") not in ("High", "Medium"):
            continue
        try:
            ts = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
        except Exception:  # noqa: BLE001
            continue
        if abs((ts - now).total_seconds()) <= hours * 3600:
            detail = f" (forecast {e.get('forecast') or 'n/a'}, previous {e.get('previous') or 'n/a'})"
            out.append(Evidence(f"{e['country']} {e['title']}, {e['impact']} impact{detail}",
                                "Economic calendar", ts.isoformat()))
    return out
