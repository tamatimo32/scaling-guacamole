# Trading Systems Monorepo (`scaling-guacamole`)

Organised workspace containing two independent projects:

1. **`Polymarket_BTC_Bot/`** — **Polymarket BTC 5-Min Live Trading Bot, Free 1-Second Historical Data Downloader (Data API v2), and Quantitative Strategy Evaluator.**
2. **`Futures_Trading/`** — Futures strategy simulator, grid optimizer, and web dashboard.

---

## Quick Control Guide for `Polymarket_BTC_Bot` (PyCharm)

Set your PyCharm Run Configuration **Working Directory** (or `cd` in the PyCharm Terminal) to `Polymarket_BTC_Bot/`:

```bash
cd Polymarket_BTC_Bot
pip install -r requirements.txt
cp .env.example .env
```

### 1. Live & Dry-Run Trading (`run_live_bot.py`)
```bash
# Check API + BTC connectivity
python run_live_bot.py --diagnose

# Safe simulated Dry-Run (classic end-of-market strategy; saves full analytics to data/live_trades.csv)
python run_live_bot.py --dry-run --strategy classic

# Real-money LIVE execution (requires POLY_PRIVATE_KEY and POLY_FUNDER in Polymarket_BTC_Bot/.env)
python run_live_bot.py --live --strategy classic --stake 10

# Switch to Quantitative PDF + Indicator strategy once validated on historical CSVs
python run_live_bot.py --dry-run --strategy quant
python run_live_bot.py --live --strategy quant
```

### 2. Retrieve Free 1-Second Historical CSVs (`fetch_historical_data.py`)
```bash
# Download closed 5m BTC markets + Polymarket Data API /v2/trades + free 1s Binance BTC candles
python fetch_historical_data.py --days 3

# Full post-Nov-21-2026 regime download (Chainlink 60s TWAP + 0.05 fee regime)
python fetch_historical_data.py

# Optional: passively record live sub-second L2 bid/ask order books via WebSocket
python fetch_historical_data.py --record-books --duration-min 60
```

### 3. Verify Math, Calibration & Strategy Fairness (`evaluate_strategy.py`)
```bash
# Compare classic vs. quant strategies + Brier Score vs. Polymarket crowd + 2x cost stress test
python evaluate_strategy.py --strategy compare
```

### 4. Plug In Your Technical Indicators
Edit [`Polymarket_BTC_Bot/pm_bot/strategies/custom_indicators.py`](Polymarket_BTC_Bot/pm_bot/strategies/custom_indicators.py) and re-run `python evaluate_strategy.py --strategy compare`.

See [`Polymarket_BTC_Bot/README.md`](Polymarket_BTC_Bot/README.md) for full parameter and CSV schema documentation.
