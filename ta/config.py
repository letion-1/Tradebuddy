"""Loads watchlist.yaml and environment settings."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .models import Instrument

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if v[:1] in ('"', "'") and v[:1] in v[1:]:
            v = v[1:v.index(v[0], 1)]          # quoted value: keep everything inside the quotes
        else:
            v = "" if v.startswith("#") else re.split(r"\s+#", v, maxsplit=1)[0].strip()   # drop "  # comment"
        os.environ.setdefault(k.strip(), v)


_load_dotenv(ROOT / ".env")


def env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


@dataclass
class Settings:
    db_path: Path
    demo: bool
    scan_interval_min: int
    alert_min_score: float
    cooldown_min: int
    baseline_days: int
    instruments: list[Instrument] = field(default_factory=list)
    thresholds: dict = field(default_factory=dict)
    costs: dict = field(default_factory=dict)


def _use_mt5_prices(instruments: list[Instrument]) -> None:
    """Instruments your broker offers read real-time prices from MT5, falling back to their normal source."""
    from .live.symbols import mt5_symbol
    from .live.trader import load_live_config
    live = load_live_config()
    if not live.get("use_mt5_prices", True):
        return
    markets = live.get("mt5_price_markets", ["forex", "futures"])
    for inst in instruments:
        if inst.market not in markets:
            continue
        sym = mt5_symbol(live, inst.key)
        if sym:
            inst.extra.update(mt5=sym, fallback_source=inst.source)
            inst.source = "mt5"


def load_settings(path: Path | None = None) -> Settings:
    path = path or Path(env("TA_WATCHLIST", str(ROOT / "config" / "watchlist.yaml")))
    cfg = yaml.safe_load(path.read_text())
    demo = env("TA_DEMO", "0") == "1"

    instruments: list[Instrument] = []
    for market, block in (cfg.get("markets") or {}).items():
        if not block or not block.get("enabled", True):
            continue
        source = "demo" if demo else block["source"]
        for item in block.get("symbols", []):
            if isinstance(item, str):
                item = {"symbol": item}
            sym = item.pop("symbol")
            instruments.append(Instrument(
                symbol=sym, market=market, source=source,
                label=item.pop("label", sym), extra=item,
            ))

    if not demo:
        _use_mt5_prices(instruments)

    s = cfg.get("scanner", {})
    return Settings(
        db_path=Path(env("TA_DB", str(ROOT / "data" / "assistant.db"))),
        demo=demo,
        scan_interval_min=int(s.get("interval_minutes", 5)),
        alert_min_score=float(s.get("push_min_score", 60)),
        cooldown_min=int(s.get("cooldown_minutes", 90)),
        baseline_days=int(s.get("baseline_days", 20)),
        instruments=instruments,
        thresholds=cfg.get("thresholds", {}),
        costs=cfg.get("costs", {}),
    )
