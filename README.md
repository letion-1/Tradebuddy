# Tradebuddy

Scans a defined watchlist across crypto, stocks/ETFs, forex, futures and options. It flags unusual activity, investigates each event, ranks it and alerts you. It also tracks other traders' calls and keeps a paper portfolio, so you can measure whether any of it actually helps. It can also send trades to MetaTrader 5 (demo account first, your approval on every trade, hard limits): see [Live trading (MT5)](#live-trading-mt5).

## What each scan does

Scans run every 15 minutes (`interval_minutes` in `config/watchlist.yaml`). Each one checks every 5-minute bar since the scan before it, so a short spike in between is still caught.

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

### On Windows: double-click `Tradebuddy.bat`

It pulls the latest `main` from GitHub, installs any new packages, opens the dashboard and starts the app. `.env`, `data\` and `.venv\` are left alone. It needs Git for Windows and the folder to be a git clone of this repo; without those it skips the update and just starts.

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

## Dashboard

Home shows every market as a card with its price, 24h move and a small line of the last day; tap one for its chart.
Markets with a MetaTrader symbol in `config/live.yaml` show it in their name, such as "Gold (XAUUSD)".
Beginner help (on by default, toggle at the bottom left) adds plain-words explanations on every page; there is also a light theme.

- **Charts & predictions**: candles on 5m to 1d (MetaTrader-style: mouse wheel or + and − to zoom, drag or arrow keys to scroll back, drag the price scale to stretch, F or the button for fullscreen), SMA 20/50, Bollinger bands, volume and RSI, scanner alerts as dots, and the trades of any saved strategy. The "What the chart says" panel explains trend, RSI, typical move and range in plain words. The open chart tops up its prices about once a minute.
  - **Place a prediction**: up or down, by a set time (1 hour to 1 week), with an optional target price you set by clicking the chart. It is a guess for practice and never places a trade. After each scan, finished ones are scored from the 5-minute bars, shown on the chart and in "My predictions", and sent to Telegram if it is set up. Without a target, the price at the end time decides; with a target, it is right as soon as the price touches it in time. If the market is closed at the end time, the first price after it reopens counts. You can cancel one in its first 10 minutes only, so the score stays honest.
  - **Watch a peak**: press the button, drag across a peak and its drop, then "Add to My strategies". After each scan Tradebuddy tells you (Telegram and My strategies) when price comes back to the peak, and then whether it dropped below halfway to the low or broke above. It is a heads-up, not a trade signal. With "Suggest a trade too" on, a visit to the peak also creates a sell proposal on MT5 (stop a quarter of the height above the peak, target halfway to the low), which waits for Approve and obeys every limit below. Rules in `ta/areas.py`.
- **My strategies**: write a technique as rules (all must be true), e.g. "RSI(14) crosses above 30 AND price above SMA(100)", with stop %, target % and a time exit. "Test on past prices" replays the ~3 weeks of bars the scanner holds, entering at the next candle's open, stop first if a candle hits both, costs from watchlist.yaml taken off. "AI review" asks the AI to judge it for a beginner (free rule-based review without a key). "Watch it live" checks it after every scan and sends a Telegram heads-up when it fires. It never places orders.
- **Assistant**: a chat coach. With `ANTHROPIC_API_KEY` it answers with Claude using your prices, alerts, news and strategies (same model, `ANALYST_MONTHLY_CAP_USD` cap and spend record as the Telegram analyst). Without a key it still explains trading words, reads the chart of any symbol you name, and gives the free market summary.
- **Learn**: a first-timer's path and a glossary.
- **Patterns** (on Charts and Learn): marks prices where the chart turned back 3 or more times (numbered 1, 2, 3...) and 11 candlestick patterns, each explained in plain words next to how it did in our own test. None beat chance on the 27 watchlist markets (Jan 2027; numbers and method in `ta/patterns.py`). "Repeated peak level" is also a building block in My strategies, with a ready example, "Fourth visit to a triple peak".

## Live trading (MT5)

The assistant can place trades through **MetaTrader 5** with the official `MetaTrader5` Python package. MT4 has no official API, so it is not supported. The package only runs on **Windows**, and it talks to an MT5 terminal that is open and logged in on the same PC. So for live trading, run the whole app on that Windows PC (or a Windows VPS) instead of a Linux server.

### Real-time prices from MT5

Forex and futures in the watchlist read their 5-minute bars from your MT5 terminal whenever it is running, so alerts use the same real-time prices you would trade on. This works even with trading switched off. Futures map to your broker's index and commodity CFDs (`US500`, `XAUUSD` ...), so prices differ a little from the exchange contract. Volume is your broker's tick count, compared only with itself.

If MT5 is closed or a symbol isn't found, that instrument uses its normal source (Yahoo/OANDA, possibly delayed) and the Watchlist tab says so. Crypto stays on Binance and stocks on Alpaca/Yahoo; change `mt5_price_markets` in `config/live.yaml` to alter that, or set `use_mt5_prices: false` to switch it off.

### How a trade happens

1. An alert scores at or above `propose_min_score` (default 70) on an instrument that has an MT5 symbol mapping.
2. It becomes a **proposal** on the *Live (MT5)* tab, in the direction of the move, with a stop loss and target from `stops` in `config/live.yaml`. Telegram tells you if it is set up. You can also propose a trade by hand there.
3. You press **Approve** (and confirm). Unapproved proposals expire after 10 minutes.
4. Right before sending, every hard limit is checked again against the live account. If any fails, the order is refused and the reason is shown.
5. A market order goes out with its stop loss and take profit attached, tagged with the tool's magic number. The tool never touches positions it did not open.

### Safety rails (all in `config/live.yaml`)

| Rule | Default |
|---|---|
| Orders only on a **demo** account | Real accounts need `allow_real_account: true` **and** `LIVE_ALLOW_REAL=1` |
| **Your approval** on every trade | `require_approval: true` |
| Max lots per order / across open positions | 0.10 / 0.30 |
| Max open positions | 3 |
| Max loss per trade if the stop is hit | 50 (account currency) |
| Stop loss required | yes |
| **Daily loss cap** (realised + floating, since the day started) | 150 or 2% of equity, whichever comes first |
| Refuse if price moved since the proposal | 0.30% |

When the daily loss cap is hit, the **kill switch** turns on by itself (checked every 30 seconds): pending proposals are cancelled, the tool's positions are closed, and nothing else is sent until you turn it off. The dashboard has a kill switch button too. It stays on until you switch it off.

Start-of-day equity is recorded the first time the app sees the account each day (reset hour `day_reset_hour_utc`). If you start the app after losing money that day, the cap counts from that point.

### Setup on Windows

1. Install MetaTrader 5 from your broker and open a **demo account**. Log in.
2. In MT5: *Tools → Options → Expert Advisors* and tick *Allow algorithmic trading*. Make sure the *Algo Trading* button in the toolbar is green.
3. Install Python 3.11+, then in the project folder:
   ```bat
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements-mt5.txt
   copy .env.example .env
   ```
4. In `.env` set `LIVE_TRADING=1`. Leave `MT5_LOGIN` blank to use the account the terminal is logged into.
5. In `config/live.yaml` set `enabled: true`, and check the `symbols` map against your broker's *Market Watch* names (for example `US500` vs `SPX500`). Forex pairs map automatically.
6. Run `uvicorn ta.api:app --port 8080` and open the *Live (MT5)* tab. It shows the account, whether it is demo, today's loss against the cap, and anything blocking trades.

Keep it on demo until the *Signal results* tab and the demo record show an edge after costs. Alerts follow the direction of an unusual move, and that has not been proven to pay yet.

## AI market analyst (Telegram)

Text your bot **market update** (or `/update`) and it replies with a desk-style briefing: a verdict, what's driving it, up to 3 trade ideas with entry, stop and target, and the risks ahead. `/ask <question>` asks it anything, `/spend` shows what Claude has cost this month. It also sends a briefing every `MARKET_UPDATE_EVERY_MIN` minutes (60 by default, 0 turns it off; `MARKET_UPDATE_QUIET_HOURS=23-7` keeps nights quiet).

What it reads, all free: your scanner's prices and alerts, news feeds (CNBC, Yahoo Finance, MarketWatch, FXStreet, CoinDesk, Investing.com, Finnhub), Reddit hot posts, StockTwits bullish/bearish tags and trending list, the crypto Fear & Greed index, and the high-impact economic calendar. A source that fails is skipped and listed in the briefing.

The brain: with `OPENROUTER_API_KEY` set it asks `OPENROUTER_MODEL` through OpenRouter (Claude Haiku 5.5 by default); with `ANTHROPIC_API_KEY` it asks Claude directly (`ANALYST_MODEL`), and that key wins if both are set. Spend is tracked per call (OpenRouter reports the exact charge) and the AI pauses for the rest of the month once `ANALYST_MONTHLY_CAP_USD` is reached. Without a key, or past the cap, you get a free rule-based summary instead.

Reading X (Twitter) is optional and paid ($0.005 per post read). It's off unless `X_BEARER_TOKEN` is set. `X_MAX_POSTS_PER_DAY` (default 30, about $4.50 a month) caps it, and the reads are spread over the day.

### Tweet drafts (free)

Send `/tweet` (or `/tweet gold` for a topic) and Tradebuddy writes a short market post and sends it to Telegram. Tap **Post on X**: X opens with the text filled in, you edit it if you like, and press Post. Nothing goes public on its own, and it needs no X API key. One draft also arrives each day at `TWEET_DRAFT_HOUR` (18 by default, `-1` turns it off).

It never trades. Ideas are text only; real orders still go through the proposal, your Approve tap, and every limit in `config/live.yaml`.

## Week-long market watch

Every hour Tradebuddy files new headlines by topic: US politics, the Fed and rates, tariffs and trade, oil and energy, metals and mining, wars and geopolitics, and earnings. It also logs the mood gauges. Each evening (`WATCH_DIGEST_HOUR`) you get a short digest on Telegram. After `WATCH_DAYS` (7 by default), it lines every topic up against how US stocks, oil, gold, silver, copper, miners, lithium, uranium, the dollar and the 10-year yield moved in the 1, 4 and 24 hours after busy news hours. Then it sends a plain-English pattern report. It saves up to 3 price-only versions of the patterns to **My strategies**, where you can press Test.

Telegram: `/watch` shows progress, `/watch restart` starts the week over, and `/patterns` gives the report so far. It runs on free data, and the AI part (8 short calls a week) uses the analyst's key and monthly cap.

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
ta/strategies.py  your own rule-based strategies: indicators, backtest, AI review, live watch
ta/predictions.py your own up/down guesses from the Charts page, and their scores
ta/assistant.py   dashboard chat coach and plain-words chart read
ta/backtest.py  out-of-sample replay
ta/live/        MetaTrader 5: broker wrapper, hard limits, proposals and kill switch
```

## Next steps

- Websocket feeds for crypto liquidations and tick-level large trades
- Automatic ingest of public trader posts (X, TradingView ideas) into calls
- MT5 tick and bar data as a source, so alerts and fills use the same prices
- Licensed real-time feeds for futures/options once a strategy shows an edge
