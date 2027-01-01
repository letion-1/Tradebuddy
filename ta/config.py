"""Loads watchlist.yaml and environment settings."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .models import TITLES, Instrument

ROOT = Path(__file__).resolve().parent.parent


def find_dotenv() -> Path:
    """.env in the project folder. Notepad sometimes saves it as .env.txt, so accept that too."""
    for name in (".env", ".env.txt"):
        if (ROOT / name).exists():
            return ROOT / name
    return ROOT / ".env"


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):       # Notepad "Unicode" (UTF-16)
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig", errors="replace")


def parse_dotenv(path: Path) -> list[tuple[int, str, str]]:
    """(line number, key, value) for every KEY=value line, in file order."""
    out = []
    for n, line in enumerate(_read_text(path).splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        v = v.strip()
        if v[:1] in ('"', "'") and v[:1] in v[1:]:
            v = v[1:v.index(v[0], 1)]          # quoted value: keep everything inside the quotes
        else:
            v = "" if v.startswith("#") else re.split(r"\s+#", v, maxsplit=1)[0].strip()   # drop "  # comment"
        out.append((n, k, v))
    return out


def _load_dotenv(path: Path) -> None:
    """A key filled in further down the file wins over an empty copy above it (e.g. the template's blank line).
    Real environment variables that are already set win over the file."""
    if not path.exists():
        return
    values: dict[str, str] = {}
    for _, k, v in parse_dotenv(path):
        if v or k not in values:
            values[k] = v
    for k, v in values.items():
        if not os.environ.get(k):
            os.environ[k] = v


_load_dotenv(find_dotenv())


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


def _add_mt5_names(instruments: list[Instrument]) -> None:
    from .live.symbols import mt5_symbol
    from .live.trader import load_live_config
    live = load_live_config()
    for inst in instruments:
        inst.mt5_name = mt5_symbol(live, inst.key) or ""
        TITLES[inst.key] = inst.title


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

    _add_mt5_names(instruments)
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
