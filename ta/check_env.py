"""Shows which settings Tradebuddy found in .env, without printing any secret.

    .venv\\Scripts\\python -m ta.check_env
"""
from __future__ import annotations

from .config import ROOT, env, find_dotenv, parse_dotenv

KEYS = ["ALPACA_KEY_ID", "ALPACA_SECRET", "FINNHUB_TOKEN", "OANDA_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
        "LIVE_TRADING", "MT5_LOGIN", "DASHBOARD_PASSWORD", "X_BEARER_TOKEN"]


def main() -> None:
    path = find_dotenv()
    print(f"Settings file: {path}" + ("" if path.exists() else "  <-- NOT FOUND"))
    others = sorted(p.name for p in ROOT.glob(".env*") if p.name not in (path.name, ".env.example"))
    if others:
        print(f"Other .env-like files in the folder (not used): {', '.join(others)}")
    lines = parse_dotenv(path) if path.exists() else []
    print()
    for key in KEYS:
        found = [(n, v) for n, k, v in lines if k == key]
        where = ", ".join(f"line {n} {'filled' if v else 'EMPTY'}" for n, v in found) or "not in file"
        val = env(key)
        shown = "" if not val else (val if key in ("LIVE_TRADING",) else f"{len(val)} characters, ends ...{val[-2:]}")
        print(f"{key:20} {'SET  ' if val else 'blank'} {shown:32} ({where})")
    near = sorted({k for _, k, _ in lines if k not in KEYS and "ALPACA" in k.upper()})
    if near:
        print(f"\nLooks like a misspelt Alpaca name: {', '.join(near)}. Use ALPACA_KEY_ID and ALPACA_SECRET")


if __name__ == "__main__":
    main()
