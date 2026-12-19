# Tradebuddy

Scans a defined watchlist across crypto, stocks/ETFs, forex, futures and options. It flags unusual activity, investigates each event, ranks it and alerts you. It also tracks other traders' calls and keeps a paper portfolio, so you can measure whether any of it actually helps. It never places real trades.

## What each scan does

1. **Fetch** 5-minute bars for every instrument, plus extras: crypto funding, open interest and large trades; option chains.
2. **Detect**
   - Volume vs the **same time of day** on the previous 20 days (per bar and cumulative for the day)
   - Price move vs its own recent volatility (z-score) and the session/24h change
   - Crypto: extreme funding, open interest jump over 4h, trades over $1M
   - Options: contracts with volume ≥ 3x open interest, put/call volume, ATM IV percentile (builds daily history)
   - Futures: approximate rollover windows, flagged as a caveat
3. **Investigate** each hit: news and earnings (Finnhub), macro calendar for FX and index futures, tracked traders who called it beforehand. Then the caveats: already extended vs daily range, delayed data, volume that only covers one venue, options that could be hedges, and no catalyst found.
4. **Score** 0 to 100 and write a plain summary. Every alert shows its source, timestamp, supporting evidence, evidence against, and whether data is delayed.
5. **Push** alerts at or above `push_min_score` to Telegram, email and WhatsApp. Everything lands on the dashboard.
6. **Measure**: each alert is followed for 15m, 1h and 1d in the direction of its move, minus round-trip costs (Signal results tab). Trader calls are scored when their horizon passes.

## Data sources (free tier)

| Market | Source | Caveat shown on alerts |
|---|---|---|
| Crypto | ccxt, Binance public API (spot + USDⓈ-M perps) | One exchange's activity only |
| Stocks/ETFs | Yahoo (default) or Alpaca free IEX feed | IEX is a slice of total volume; rvol compares IEX to IEX |
| Forex | OANDA practice API, Yahoo fallback | Tick count, not global FX volume |
| Futures | Yahoo continuous front month | ~10 min delayed, rollover distortions |
| Options | Yahoo chains | ~15 min delayed snapshots |
| News | Finnhub free + public weekly macro calendar | |

Yahoo via yfinance is unofficial and for personal use. For anything commercial, swap in a licensed feed: each adapter is one class in `ta/sources/`. TradingView is not used as a data source.

## Run it

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # add keys you have, set DASHBOARD_PASSWORD

TA_DEMO=1 uvicorn ta.api:app --port 8080     # try it with synthetic data first
uvicorn ta.api:app --host 0.0.0.0 --port 8080   # live
```

### On Windows (PowerShell)

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env          # then edit it: notepad .env
uvicorn ta.api:app --port 8080
```

Set `TA_DEMO=1` in `.env` for demo data, `TA_DEMO=0` for live. Open http://127.0.0.1:8080. A variable set in the terminal (for example `$env:TA_DEMO=1`) wins over `.env`, so open a new window after changing modes.

Open `http://<server>:8080`. Put it behind nginx/Caddy with HTTPS before exposing it.

systemd unit (`/etc/systemd/system/tradebuddy.service`):

```ini
[Unit]
Description=Tradebuddy
After=network-online.target

[Service]
WorkingDirectory=/opt/tradebuddy
EnvironmentFile=/opt/tradebuddy/.env
ExecStart=/opt/tradebuddy/.venv/bin/uvicorn ta.api:app --host 127.0.0.1 --port 8080
Restart=always

[Install]
WantedBy=multi-user.target
```

Run a single scan from the shell: `python -m ta.scanner`

## Config

`config/watchlist.yaml` holds the symbols per market, the detection thresholds, the push score, the cooldown and the cost assumptions per market (fee, spread, slippage in basis points). Those costs feed paper fills, trader scoring and signal results.

## Trader tracking

Log calls in the dashboard (or `POST /api/traders/calls`, or CSV import): trader, market, strategy, symbol, direction, horizon, optional stop/target, post URL and post time. When the horizon passes, the call is scored with stop/target honoured, worst drawdown recorded and costs deducted.

- Rankings are **per market and strategy**. A trader's stock record has no weight on crypto alerts.
- Ranked by a conservative (Wilson lower bound) hit rate, then average return after costs. Under 20 calls is marked "too small".
- Labelled **tracked calls, not verified account returns**.
- Calls feed alerts: an aligned call made in the 48h before a move counts as evidence, weighted by that trader's record. An opposing call counts against.

## Testing a signal on unseen data

```bash
python -m ta.backtest crypto BTC/USDT --days 30
python -m ta.backtest stocks NVDA --days 59
```

Thresholds are picked on the first 70% of history and judged only on the last 30%, after costs. Then let it run live with paper trading for a few weeks before trusting any trigger type. The Signal results tab shows which trigger sets pay after costs, per market.

## Layout

```
ta/sources/     data adapters (ccxt, yahoo, oanda/alpaca, news, demo)
ta/detect/      volume/price detectors, crypto/options/futures logic
ta/research.py  evidence, conflicts, score, summary
ta/traders.py   call tracking and leaderboards
ta/paper.py     simulated fills, portfolio, alert outcome tracking
ta/notify.py    Telegram, email, WhatsApp
ta/scanner.py   one scan cycle
ta/api.py       FastAPI + scheduler + dashboard
ta/backtest.py  out-of-sample replay
```

## Next steps

- Websocket feeds for crypto liquidations and tick-level large trades
- Automatic ingest of public trader posts (X, TradingView ideas) into calls
- Licensed real-time feeds for futures/options once a strategy shows an edge
