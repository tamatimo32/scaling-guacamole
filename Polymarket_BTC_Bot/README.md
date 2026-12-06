# Polymarket BTC 5-Min Quantitative Bot & Research Suite (v2)

Clean, modular Python architecture for **Polymarket 5-minute BTC Up/Down trading**, upgraded to **Polymarket Data API v2**, **Chainlink 60-second TWAP math**, and **free 1-second historical BTC data**.

---

## 1. Architecture Overview

```text
Polymarket_BTC_Bot/
├── run_live_bot.py            # [Executable 1] Dedicated Live & Dry-Run Trading Bot
├── fetch_historical_data.py   # [Executable 2] Free 1s Historical Downloader + Live L2 Book Recorder
├── evaluate_strategy.py       # [Executable 3] Offline Math, Calibration (Brier/DSR) & Strategy Backtester
├── .env.example               # Copy to `.env` for live wallet & risk settings
├── requirements.txt           # One-step PyCharm dependency installation
├── pm_bot/
│   ├── config.py              # Single-process typed configuration
│   ├── models.py              # Dataclasses (LiveBook, BtcSnapshot, TradeDecision, LivePosition)
│   ├── clients/
│   │   ├── gamma_client.py    # Active & historical closed 5m BTC market discovery
│   │   ├── data_api_v2.py     # Polymarket Data API v2 (/v2/trades cursor pagination, /v2/positions, /v2/value)
│   │   ├── btc_price_client.py# Free 1s Binance Vision ZIP + REST klines + live 60s TWAP / PolyBolt v2
│   │   ├── clob_ws.py         # Real-time L2 Market WebSocket (Micro-price & OFI) + User Order Reconciler
│   │   ├── telegram_notifier.py# Non-blocking async Telegram Bot API alerts (entries, exits, settlements, halts)
│   │   └── trader.py          # L1/L2 CLOB execution + keyless DRY_RUN fallback + CTF Auto-Redeem
│   ├── strategies/
│   │   ├── quant_math.py      # Logit/Sigmoid, TWAP-aware N(d2), Bayesian Log-Odds, LAS, Nov-2026 Fees, Brier-Kelly, DSR
│   │   ├── custom_indicators.py # Causal Wilder DMI (ADX/+DI/-DI), Bollinger Bands & contrarian OFI filter
│   │   ├── classic_late_entry.py# Classic end-of-market leading-side strategy (legacy clutter removed)
│   │   ├── quant_pdf_strategy.py# Study 1: Quantitative TWAP-N(d2) + Contrarian OFI + Brier-Kelly strategy
│   │   ├── bb_adx_strategy.py   # Study 2: Multi-TF (15s/1m/5m) Bollinger Band + Wilder ADX/+DI/-DI + TWAP strategy
│   │   └── meta_ens_strategy.py # Study 3 (S5): Causal Regime-Gated Multi-Strategy Ensemble (Default)
│   ├── data_pipeline/         # Historical CSV builder & live WebSocket L2 book recorder
│   ├── analytics/             # Leak-free 1s replay engine, Brier calibration & HTML dashboard
│   └── execution/             # Hardened single-process live/dry-run engine
└── tests/                     # Pytest suite verifying math, v2 pagination, strategies & CSV schema
```

---

## 2. One-Time PyCharm Setup

1. Open the repository in **PyCharm**.
2. Right-click the `Polymarket_BTC_Bot` folder $\to$ **Mark Directory as** $\to$ **Sources Root**.
3. Open the **PyCharm Terminal** and run:
   ```bash
   cd Polymarket_BTC_Bot
   pip install -r requirements.txt
   cp .env.example .env
   ```
   *(Includes Polymarket's unified 2026 `polymarket-client` SDK supporting **Deposit Wallets**, **Proxy/Safe/EOA auto-detection**, **Protocol V2 & CTF v1 markets**, **`pUSD` collateral**, **`RELAYER_API_KEY` gasless redemptions**, and **`BUILDER_CODE` order attribution**.)*
4. Edit `Polymarket_BTC_Bot/.env` with `POLY_PRIVATE_KEY`, `POLY_FUNDER` *(optional on Deposit Wallet accounts)*, and `RELAYER_API_KEY` *(from `polymarket.com -> Settings -> API Keys -> Relayer API Keys`)* **only when ready for `--live` trading** (`--dry-run` works immediately with zero keys).

---

## 3. Main Execution Commands (PyCharm Terminal or Run Configurations)

All commands below assume your working directory is `Polymarket_BTC_Bot/`.
*(In PyCharm **Run $\to$ Edit Configurations**, set **Working directory** to `.../scaling-guacamole/Polymarket_BTC_Bot`.)*

### A. Live & Dry-Run Trading Bot (`run_live_bot.py`)

Set `ACTIVE_STRATEGY=meta_ens` (or `bb_adx`, `quant`, `classic`) and `DRY_RUN=true` / `false` directly in `.env`, or override on the command line:

| Goal | Command |
| :--- | :--- |
| **1. Run Active `.env` Strategy (`DRY_RUN` + `ACTIVE_STRATEGY`)** | `run_live_bot.py` |
| **2. Safe Dry-Run — Study 3 `meta_ens` Regime Ensemble (Recommended)** | `run_live_bot.py --dry-run --strategy meta_ens` |
| **3. Safe Dry-Run — Study 2 `bb_adx` Multi-TF BB + Wilder ADX/DI** | `run_live_bot.py --dry-run --strategy bb_adx` |
| **4. Safe Dry-Run — Study 1 `quant` / `classic`** | `run_live_bot.py --dry-run --strategy quant` |
| **5. Real-Money LIVE Trading (`meta_ens` or `bb_adx`)** | `run_live_bot.py --live --strategy meta_ens` |
| **6. Connectivity & API Health Check** | `run_live_bot.py --diagnose` |
| **7. Inspect Saved Runtime State / PnL (per Mode + Strategy)** | `run_live_bot.py --status` *(or `--live --strategy bb_adx --status`)* |
| **8. Clear Safety Halt After Reviewing Logs** | `run_live_bot.py --reset-halt` *(or `--live --strategy bb_adx --reset-halt`)* |
| **9. Test Telegram `.env` Bot Token & Chat ID** | `run_live_bot.py --test-telegram` |

* **Per-Mode & Per-Strategy File Isolation:** Every `(mode, strategy)` pair writes to its own dedicated files so Dry-Run vs. Live and `meta_ens` vs. `bb_adx` never overwrite or contaminate each other:
  * `data/{dry_run|real_live}_{strategy}_state.json`
  * `data/{dry_run|real_live}_{strategy}_trades.csv` *(34 analytical columns + JSON regime/branch diagnostics in `reason_or_note`)*
  * `data/{dry_run|real_live}_{strategy}_audit.jsonl`
  * `data/{dry_run|real_live}_{strategy}_console.log`

---

### B. Historical 1-Second Data & L2 Book Recorder (`fetch_historical_data.py`)

| Goal | Command |
| :--- | :--- |
| **1. Recommended Post–Nov 21, 2026 Regime Download** *(60s TWAP + 0.05 Fee Regime)* | `fetch_historical_data.py` |
| **2. Quick N-Day 1-Second Download (e.g., Last 3 Days)** | `fetch_historical_data.py --days 3` |
| **3. Specific UTC Date Window** | `fetch_historical_data.py --start-date 2026-11-25 --end-date 2026-12-04` |
| **4. Record Live Sub-Second Polymarket L2 Order Books** *(Free local L2 archive)* | `fetch_historical_data.py --record-books --duration-min 120 --interval-sec 0.5` |

* **Generated CSVs in `Polymarket_BTC_Bot/data/`:**
  * `pm_markets.csv` — Closed 5m BTC contracts, UTC window timestamps, opening target $K$, resolved winner.
  * `pm_trades.csv` — Every historical trade tick from `GET /v2/trades` (1s timestamps, outcome, side, shares, wallet).
  * `btc_1s_prices.csv` — Free 1-second Binance BTC candles + rolling `twap_60s` + `rv_60s_per_sqrt_sec`.
  * `synced_1s_panel.csv` — Leak-free 1-second panel (`secs_to_close` $300 \to 0$) merging Polymarket odds, 10s OFI, BTC spot, locked settlement TWAP, and realised volatility.
  * `live_l2_books.csv` — Real-time L2 bid/ask/depth/micro-price/OFI snapshots from `--record-books`.

---

### C. Offline Math, Calibration & Strategy Verification (`evaluate_strategy.py`)

| Goal | Command |
| :--- | :--- |
| **1. Compare `classic`, `quant`, `bb_adx`, and `meta_ens` Side-by-Side** | `evaluate_strategy.py --strategy compare` |
| **2. Evaluate Study 3 `meta_ens` Regime-Gated Ensemble** | `evaluate_strategy.py --strategy meta_ens --obs-lag-sec 4 --fill-lag-sec 5 --trials 120` |
| **3. Evaluate Study 2 `bb_adx` Multi-TF BB + Wilder ADX/DI Strategy** | `evaluate_strategy.py --strategy bb_adx --obs-lag-sec 4 --fill-lag-sec 5 --trials 10` |

* **Per-Strategy Evaluation Outputs:**
  * `data/evaluation_trades_{classic|quant|bb_adx|meta_ens}.csv`
  * `data/evaluation_report_{classic|quant|bb_adx|meta_ens}.html` (open directly in your browser to view Brier calibration, Zone A `[95–60s]` vs. Zone B `[55–25s]` TWAP lock-in performance, 1x vs. 2x cost stress P&L, out-of-sample walk-forward P&L, $t$-stat, and Deflated Sharpe Ratio).

---

### D. Where to Add Your Custom Technical Indicators

Open **`pm_bot/strategies/custom_indicators.py`** and edit `evaluate_indicators(...)`:
* It receives the causal 1-second DataFrame `btc_1s_history` (`close`, `high`, `low`, `volume`, `twap_60s`, `rv_60s_per_sqrt_sec`), `secs_to_close`, `spread`, and `ofi`.
* Return `approved=False` to block unfavorable regimes, adjust `meta_prob` for position sizing, or pass `log_lr_adjustment` to shift log-odds.
* Run `evaluate_strategy.py --strategy compare` to verify whether your indicators improve out-of-sample Brier score and 2x-cost net P&L before switching `run_live_bot.py` to `--strategy quant`.

---

### E. Run Automated Unit Tests

```bash
pytest -q
```
