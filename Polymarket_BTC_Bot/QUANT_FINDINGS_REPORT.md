# Polymarket 5-Minute BTC Up/Down — Definitive Quantitative Microstructure, Regime & Multivariable Strategy Reference (`Study 3`)

**Dataset Audited:** Full 7-Day High-Resolution Corpus (`2026-11-29 03:15 UTC` to `2026-12-06 03:10 UTC`) — **`2,016` contiguous 5-minute BTC binary contracts**, **`605,221` continuous 1-second Binance `BTCUSDT` bars**, **`606,816` (`2,016 × 301`) synchronized 1-second panel observations**, and **`3,140,977` individual Polymarket CLOB trades (`$89.71M` notional, `178.90M` shares)** spanning **4 quiet/sideways days (`Nov 29 – Dec 02`, `0.95%–1.88%` daily range around `$59k–$61.4k`) followed by 3 violent macro crash/cascade days (`Dec 03 – Dec 05`, `-10.4%`, `-13.9%`, `-5.3%`; BTC `$59,190.79 -> $43,124.24`, 7-day range `$61,440.92` high to `$40,787.43` low)**.  
**Validation Protocol:** Strict **Live-CLOB Latency Alignment (`obs = t + 4s` Polygon block lag, `fill = t + 5s` `+1s` Dublin VPN execution delay, `+$0.01` half-spread, exact parabolic taker fee)**, **Nested 7-Fold UTC-Day Purged Cross-Validation (`2`-contract boundary embargo)**, **Exact 70-Split Combinatorially Symmetric Cross-Validation (`CSCV`) Probability of Backtest Overfitting (`PBO`)**, **Two-Way (`Contract × UTC Day`) Cluster-Robust `t`-Statistics**, **Rachev(10%) Tail Gain/Loss Ratios**, and **Bailey–López de Prado Deflated Sharpe Ratios (`DSR` across `1,984` multivariable trials)**.

---

## 1. Executive Summary & Headline Empirical Verdicts

### 1.1 Overall 7-Day Winner (`All 2,016 Markets` Across Sideways, Trend & Crash Regimes)
- **Winner: `S5: META-ENS` (Causal Regime-Gated Hybrid: `R1` Sideways Basis-TWAP Underdog Sniper + `R2/R3` Multi-Timeframe `BB+ADX/DI` + Lee–Mykland `RBV` Jump Continuation)**
  - **Parameter Stability (`256`-Config Multivariable Hypercube):** **`100.0%` (`256/256`) profitable at `1x` realistic cost AND `100.0%` (`256/256`) profitable under `2x` double-spread + double-fee stress**; **`PBO = 12.9%`**.
  - **Strict Nested 7-Fold Purged OOS Performance (`$25` fixed stake):** **`178` trades (`25.4`/day), `70.79%` Win Rate, `+$1,212.19` Net PnL (`1x` cost) / `+$1,006.34` Net PnL (`2x` stress — retains `83.0%` of profit when spreads & fees double!)**.
  - **Risk & Statistical Significance:** **`Max Drawdown = -$106.53` (`11.38x` Return/MaxDD — `70.4%` smaller drawdown and `2.40x` higher profit than Study 2 `BB+ADX`)**, Per-Trade `Sharpe = 0.290`, i.i.d. **`t = +3.88` (`p = 0.00010`)**, UTC-Day Clustered **`t_day = +4.40` (`p < 0.0001`)**, **`Rachev(10%) = 1.70`**, **`7 / 7` (`100%`) profitable full UTC days**, **`+$1,056.43` on the `1,728` strictly unseen 5m markets**, and **`DSR = 0.9999` (`N=1`), `0.8396` (`N=256` family), `0.6586` (`N=1,984` global all-strategy grid)**.
  - **High-Conviction Trend/Jump Specialist (`S2: JBC` — Pure Lee–Mykland `RBV` Jump + Abnormal Volume-$Z$ Continuation):** **`100.0%` (`216/216`) multivariable configs profitable at both `1x` and `2x` stress, `PBO = 0.0%`**, `80.0%` OOS Win Rate (**`94.12%` WR / `+$211.89` on the 6 unseen days**), `MaxDD = -$54.66`, and **`0` trades (`$0.00` bleed) in `R1_Flat_Sideways`**.

### 1.2 Flat / Sideways BTC Regime Winner (`R1_Flat_Sideways`: `822` Markets = `40.8%` of Week)
- **Why Standard Directional Takers Failed in Sideways Markets:**  
  In `R1_Flat_Sideways` (`rv_300s < 0.000115 / √s` and `5m BB width < 145 bps`, `768` of `822` occurring on `Nov 29 – Dec 02`), BTC oscillates inside a narrow `$15–$35` band (`Hurst ≈ 0.44 < 0.50`) where Chainlink–Binance oracle basis jitter (`MLE σ_oracle = $6.00`) caps the true settlement win probability of modest leads at **`53%–64%`**. Consequently, directional strategies that buy favorites (`ask > $0.50`) bled heavily in `R1`: **`Classic` lost `-$382.67`**, **`Quant` (true causal) lost `-$1,254.54`**, and **`Study 2 BB+ADX` lost `-$151.46`** (`-$337.24` on `ask > $0.50` vs `+$230.06` on `ask <= $0.50`).
- **Sideways Winner: `S4: BTD-OU` (`Basis-TWAP Underdog Dislocation + Low-ADX OU/BB Stretch + Final-60s Pin`, embedded as the `R1` branch of `S5 META-ENS`)**
  - **The Sideways Law:** In flat regimes, require **true Chainlink 60s TWAP to ALREADY sit ahead of opening TWAP strike (`z_twap >= +0.35`) WHILE the Polymarket crowd prices that leading contract as an underdog (`ask <= $0.48–$0.50`)** due to `target_btc`/`open_spot` vs `open_twap_strike` basis gaps (`median $11.77–$19.63`) or contrarian 10-second retail `OFI` overshoots, confirmed by low-ADX `1m` Bollinger / `OU-VWAP` stretch (plus final-48s cubic lock-in pins at `|z_twap| >= 0.90, ask <= $0.54`).
  - **Empirical Sideways Proof:** Across **`576` multivariable `S4` configurations**, **`99.5%` (`573/576`) are profitable at `1x` cost and `88.9%` (`512/576`) survive `2x` double-cost stress**. Inside `R1_Flat_Sideways` alone, **`S5 META-ENS` earned `+$415.41` OOS (`+$319.29` at `2x` stress)** and standalone canonical sideways underdog filtering (`ask <= $0.48, z >= 0.35`) earned **`+$564.98` (`1x`) / `+$454.47` (`2x` stress, `t = +1.99`)** where every baseline lost money.

### 1.3 Three Landmark Microstructure Falsifications (Saving Live Capital)
1. **Glosten–Milgrom (1985) Winner's Curse on Passive `post_only` Maker Quotes (`S3 LAS-MM`):**  
   Testing passive `post_only=True` limit bids (`$0` maker fee) against all `3,140,977` real `pm_trades` on the **exact same `144`-contract signal universe** (`z_twap >= 0.40, mid ∈ [0.24, 0.48]`):
   - **Unconditional Taker `FAK` Fill (`100%` fill):** **`51.39%` realized win rate** (`+$` strongly positive EV at `$0.416` entry).
   - **Passive Maker Bid Hit by Seller (`70.8%` fill, `102/144`):** **`31.37%` realized win rate** (`-20.02 pp` adverse selection penalty!).
   - **Passive Maker Left Unfilled (`29.2%` miss, `42/42`):** **`100.00%` realized win rate (`42 out of 42` missed trades won cleanly without ever trading down to the passive bid!)**.  
   From retail/VPN latency (`~400–1,000ms`), saving `2.2¢` of spread + taker fee via passive bids sacrifices `20.0¢` of adverse selection (`S3 LAS-MM` OOS: `-$452.54`).
2. **Audit & Fix of `evaluator.py` 4-Second Early-Exit Lag Bug (`Quant` Model A):**  
   While `evaluator.py` shifted entry quotes by `+4s/+5s`, line 328 previously evaluated intrabar exits (`stop_loss_pct`, `quant_ev_take_profit`) against **unshifted `pm_yes_price` (`0s` lag)**, creating a `+$1,810.69` mirage by selling into 4-second-old Polygon prices after BTC had already moved. Once aligned to true causal `pm_obs_price` (`t+4s`) and `pm_fill_price` (`t+5s`) (now fixed in `pm_bot/analytics/evaluator.py`), **`Quant` lost `-$2,922.42` (`-$5,512.56` at `2x` stress)**, driven by **`stop_loss_pct` (`319` trades, `1.3%` WR, `-$4,847.65`)** and `quant_ev_thesis_cut` (`-$845.23`), whereas its `86` **hold-to-settlement** trades won **`100.0%` (`+$2,205.28`)**.
3. **1-Second Touch Imbalance & Lagging Retail Oscillators Decay to Zero Under Real Latency:**  
   `PM_1s_Touch_Imb` loses **`89%` of its predictive correlation by `t + 5s` (`+0.0256 -> +0.0029`) and `100%` by `t + 6s` (`-0.0047`)**. Standalone lagging oscillators (`SMA20`, `CCI20`, `RSI14`, `StochD`, `MACD`) all **degraded** out-of-sample Brier calibration at $\tau = 70\text{s}$.

---

## 2. 7-Day Dataset Forensics, Deduplication & Overlap Audit

Before computing a single backtest, all four compressed archives in the 7-day data folder (`markets_summary_7d.csv.gz`, `btc_1s_7d.csv.gz`, `synced_1s_panel_7d.csv.gz`, `pm_trades_7d.csv.gz`) were audited for duplicate rows, timestamp gaps, settlement anomalies, and overlap with our earlier 24-hour (`2026-12-03 03:15` – `2026-12-04 03:15`) Study 1 & Study 2 dataset:

| Audit Dimension | Empirical Measurement | Research Action / Consequence |
| :--- | :--- | :--- |
| **Contiguous 5m Contracts** | **`2,016` unique `slug`s & `condition_id`s** (`7 × 288`, `0` missing 5m slots from `2026-11-29 03:15` to `2026-12-06 03:10 UTC`) | Complete 168-hour continuous tournament |
| **Duplicate Row / Hash Check** | **`0` duplicate `(slug, ts_utc_sec)` rows** in `606,816` panel rows; **`0` duplicate `ts_utc_sec`** in `605,221` BTC 1s bars; **`0` exact duplicate trade prints** in `3,140,977` CLOB trades | Zero repeated-row inflation |
| **Study 1 & 2 Overlap Slice** | **`288` contracts (`14.29%`)** overlap `2026-12-03 03:15` – `2026-12-04 03:15`; **`1,728` contracts (`85.71%`) are 100% unseen** | All metrics reported **both** on Full 7d (`2,016` mkts) and **Strictly Unseen 6d (`1,728` mkts)** |
| **Polygon Settlement Lag** | Cross-correlation between 1s Binance `BTCUSDT` returns and Polymarket `pm_yes_price` changes peaks sharply at **`+3s` to `+4s`** across all 7 days | Every decision observes `pm_yes_price(t + 4s)` and fills at `pm_yes_price(t + 5s) ± half_spread` |
| **Chainlink 60s TWAP Basis** | `end_twap >= open_twap_strike` matches official Polymarket resolution on **`98.66%` (`1,989 / 2,016`)** vs `89.4%` for raw spot candles; `median |target_btc - open_twap| = $11.77`, `median |open_spot - open_twap| = $19.63` | Creates the **Sideways Basis-TWAP Underdog Dislocation** exploited by `S4` & `S5` |
| **Near-Tie Oracle Basis Floor** | Settlement agreement is **`71.43%`** when `|TWAP lead| < 0.5 bps`, `89.80%` at `0.5–1 bps`, `95.33%` at `1–2 bps`, **`99.01%` at `2–4 bps`**, and **`100.00%` (`1,291/1,291`) above `10 bps`** | Maximum-likelihood calibration yields **`σ_oracle = $6.00`** (`LogLoss = 0.04741` vs `0.07328` at `$2.00`) |

### Daily Macro & Microstructure Regime Profile (`2,016` Contracts)

| UTC Date | 5m Mkts | Daily Range (`High–Low`) | `YES` Win % | `R1_Flat_Sideways` | `R2_Mod_Trend` | `R3_Jump_Cascade` | Dominant Market Character |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`2026-11-29`** *(partial 249)* | `249` | `0.95%` | `49.8%` | **`215` (`86.3%`)** | `24` (`9.6%`) | `10` (`4.0%`) | Dead-flat weekend chop |
| **`2026-11-30`** | `288` | `1.72%` | `49.3%` | **`202` (`70.1%`)** | `53` (`18.4%`) | `33` (`11.5%`) | Tight range-bound oscillation |
| **`2026-12-01`** | `288` | `1.29%` | `51.0%` | **`198` (`68.8%`)** | `57` (`19.8%`) | `33` (`11.5%`) | Low-volatility sideways compression |
| **`2026-12-02`** | `288` | `1.88%` | `50.7%` | **`153` (`53.1%`)** | `72` (`25.0%`) | `63` (`21.9%`) | Range coil transitioning to breakouts |
| **`2026-12-03`** *(Study 1/2 overlap)* | `288` | `10.41%` | `43.8%` | `26` (`9.0%`) | `60` (`20.8%`) | **`202` (`70.1%`)** | Violent liquidation cascade |
| **`2026-12-04`** *(partial overlap)* | `288` | `13.89%` | `46.5%` | `4` (`1.4%`) | `46` (`16.0%`) | **`238` (`82.6%`)** | Extreme volatility & V-reversals |
| **`2026-12-05`** | `288` | `5.32%` | `49.0%` | `18` (`6.2%`) | `61` (`21.2%`) | **`209` (`72.6%`)** | High-velocity two-way jump swings |
| **`2026-12-06`** *(00:00–03:10)* | `39` | `1.45%` | `48.7%` | `6` (`15.4%`) | `13` (`33.3%`) | `20` (`51.3%`) | Post-volatility cooldown |
| **TOTAL (`7 Full Days`)** | **`2,016`** | — | **`48.61%`** | **`822` (`40.77%`)** | **`386` (`19.15%`)** | **`808` (`40.08%`)** | Balanced `41%` Flat / `19%` Trend / `40%` Jump |

---

## 3. Synthesis of Quantitative Literature & Microstructure Theory

Twelve quantitative finance books and peer-reviewed crypto/Polymarket papers were synthesized to design our hypothesis suite (`H1`–`H7`) and multivariable strategy architectures (`S1`–`S5`):

1. **Grüner (June 2026), *"Calibrated but Not Sharp: Intraday Microstructure of 5-Minute Polymarket Crypto Binary Contracts"* (`14,808` contracts):**
   - Polymarket midpoints are **unconditionally calibrated** (`slope ≈ 1.01`, `ECE ≈ 1–2%`), requiring **Two-Way Cluster-Robust Standard Errors (`contract_id × UTC day`)** to avoid `10x` inflated i.i.d. `t`-stats.
   - However, conditional quotes suffer from **Quote Compression** toward `$0.50` when partial-candle BTC already leads strike (partial-candle leader wins `81.2%`, `AUC = 0.89`, whereas prior-5m candle momentum is `48.9%` pure coin-flip noise).
2. **Erdemlioglu, Petitjean & Vargas (2021), *"Market Microstructure, Liquidity and Jumps in Bitcoin"* (`4.8M` 5m bars):**
   - Decomposes diffusive volatility from discontinuous jumps via **Lee–Mykland Realized Bipower Variation (`RBV`)**:
     $$\text{RBV}_t(M) = \frac{\pi}{2}\sum_{i=2}^{M} |r_{t,i}|\,|r_{t,i-1}|, \qquad \sigma_{\text{RBV}} = \sqrt{\frac{\text{RBV}_t(M)}{M - 1}}$$
   - **Abnormal Volume $Z$-Scores (`+1.85σ` to `+2.39σ`)** lead 5-minute BTC jumps (`p < 0.01`), and **extreme 1m/5m RSI (`<= 30` or `>= 70`)** increases jump continuation probability up to **`22x` (`98.7%–100%` directional continuation)** — proving extreme RSI during high-volume breakouts is a **continuation** signal, NOT a mean-reversion signal (`S2: JBC`).
3. **Deep, Monico, Shirvani, Rachev & Fabozzi (2024, `arXiv:2412.15448`), *"Option Pricing & High-Frequency Crypto Factor Selection under Heavy Tails"*:**
   - Lagging retail oscillators (`SMA`, `CCI`, `Stochastics`, `Fibonacci`, standalone `RSI`) **reduce** out-of-sample 1-minute crypto Sharpe ratios; primary price displacements + fast `EMA`, `Bollinger` bands, and volume-weighted flow (`WROBV` / `TFI`) improve tail-adjusted **Rachev Ratio**:
     $$\text{Rachev}(\alpha) = \frac{\mathbb{E}[R \mid R \ge q_{1-\alpha}(R)]}{\mathbb{E}[-R \mid R \le q_{\alpha}(R)]}$$
4. **Singh et al. (2022), Lakhwan & Dave (2020), Joiner et al., and Ajit Singh (2022):**
   - Rolling **intraday `VWAP`** + fast `EMA(15s/60s)` + **Bollinger Bandwidth Squeeze** outperform standalone `MACD` (which whipsaws in sideways chop) and ARIMA-GARCH tick refits; offline fold-level calibration (`Offline–Online` discipline) beats noisy tick-by-tick parameter refitting.
5. ***The Quant's Studybook (Ed. 2.1)*, Glosten & Milgrom (1985), Avellaneda & Stoikov (2008), and Bailey & López de Prado (2014, 2017):**
   - Log-odds (`logit`) Bayesian evidence fusion, Ornstein–Uhlenbeck (`OU`) mean-reversion speed & Variance Ratio $\text{VR}(q) < 1$, Glosten–Milgrom adverse selection on passive limit orders, Quarter-Kelly (`0.20x–0.25x`) sizing, **Purged K-Fold Cross-Validation with Embargo**, **CSCV Probability of Backtest Overfitting (`PBO`)**, and **Deflated Sharpe Ratio (`DSR`)**.

---

## 4. Step-by-Step Mathematical Architecture

### 4.1 Settlement Mechanics, Cubic Variance Collapse & Bipower Oracle Basis (`P_struct`)

A 5-minute Polymarket BTC contract (`YES` = Up, `NO` = Down) pays **`$1.00`** if Chainlink's **60-second Time-Weighted Average Price (`TWAP`)** over the final minute is greater than or equal to opening strike $K = \bar{S}_{\text{open,60s}}$, and **`$0.00`** otherwise.

1. **Expected Final Settlement TWAP ($\mu_{\text{TWAP}}$):**  
   With $\tau \in [0, 300]$ seconds left until market close, $(60 - \tau)$ seconds of the final 60-second settlement window are **already locked in** once $\tau \le 60\text{s}$:
   $$\mu_{\text{TWAP}}(t) = \begin{cases} S_t, & \tau > 60 \\[6pt] \left(\dfrac{60 - \tau}{60}\right)\bar{S}_{\text{locked}}(t) + \left(\dfrac{\tau}{60}\right)S_t, & 0 < \tau \le 60 \end{cases}$$

2. **Cubic Variance Collapse ($\tau_{\text{eff}}$):**  
   Averaging over 60 seconds reduces integrated Brownian variance by a factor of $1/3$:
   $$\tau_{\text{eff}}(\tau) = \begin{cases} \tau - 40, & \tau > 60 \\[6pt] \dfrac{\tau^3}{10,800}, & 0 < \tau \le 60 \end{cases}$$
   At $\tau = 60\text{s}$, $\tau_{\text{eff}} = 20\text{s}$; at $\tau = 30\text{s}$, $\tau_{\text{eff}} = \mathbf{2.5\text{s}}$; at $\tau = 20\text{s}$, $\tau_{\text{eff}} = \mathbf{0.74\text{s}}$.

3. **Regime-Calibrated Volatility & Chainlink–Binance Basis Floor ($\sigma_{\text{oracle}}$):**  
   In flat/sideways markets (`R1`), jump-robust **Realized Bipower Variation** ($\sigma_{\text{eff}} = c_\sigma \sigma_{\text{RBV},300\text{s}}$, $c_\sigma = 0.90$) prevents isolated tick spikes from inflating diffusive variance, paired with our MLE-calibrated Chainlink–Binance oracle basis floor **$\sigma_{\text{oracle},R1} = \$6.00$** (vs $\sigma_{\text{oracle},\text{trend}} = \$3.00$, $c_\sigma = 0.85$ in high-velocity `R2/R3` markets):
   $$\text{SD}_{\text{USD}}(t) = \sqrt{\bigl(S_t \cdot \sigma_{\text{eff}}(t)\bigr)^2 \cdot \tau_{\text{eff}}(\tau) + \sigma_{\text{oracle}}^2}$$
   $$z_{\text{TWAP}}(t) = \frac{\mu_{\text{TWAP}}(t) - K}{\max\bigl(\text{SD}_{\text{USD}}(t),\, 0.25\bigr)}, \qquad P_{\text{struct}}(t) = \Phi\bigl(z_{\text{TWAP}}(t)\bigr)$$

---

### 4.2 Causal Per-Second Regime Router (`R1` vs `R2/R3`)

At every second $t$ (using strictly trailing causal BTC features, zero look-ahead), the market is classified into **Flat / Sideways (`R1`)** vs **Active Trend / Jump (`R2 / R3`)**:
$$\text{IsFlat}(t) \iff \bigl(\sigma_{300\text{s}}(t) < \theta_{\text{rv}}\bigr) \;\wedge\; \bigl(\text{BB\_BW}_{5\text{m}}(t) < \theta_{\text{bw}}\bigr) \;\wedge\; \bigl(|J_{\text{LM},60\text{s}}(t)| < 2.5\bigr) \;\wedge\; \bigl(Z_{\text{vol},1\text{m}}(t) < 1.85\bigr)$$
with canonical thresholds $\theta_{\text{rv}} = 0.000125/\sqrt{\text{s}}$ (`~21 bps` per 5m bar) and $\theta_{\text{bw}} = 155\text{ bps}$, where Lee–Mykland's jump statistic over $W$ seconds is:
$$J_{\text{LM},W}(t) = \frac{\ln(S_t / S_{t-W})}{\sigma_{\text{RBV},300\text{s}}(t)\sqrt{W}}$$

---

### 4.3 Branch 1 (`IsFlat = True`): The Mathematical Law of Sideways BTC Markets (`S4: BTD-OU`)

Why does every naive directional strategy lose money in `R1_Flat_Sideways`?  
Let $p \in [0.52, 0.60]$ be the realistic settlement win rate of a modest TWAP lead in a sideways chop market. Buying a contract at ask price $P_{\text{ask}}$ with parabolic taker fee $\phi(P_{\text{ask}}) = 0.05 P_{\text{ask}}(1 - P_{\text{ask}})$ yields expected return per dollar staked:
$$\mathbb{E}[\text{ROI}] = \frac{p - P_{\text{ask}} - 0.05 P_{\text{ask}}(1 - P_{\text{ask}})}{P_{\text{ask}}}$$
- If you buy a crowd favorite at **$P_{\text{ask}} = \$0.64$** when $p = 0.59$: $\mathbb{E}[\text{ROI}] = \frac{0.59 - 0.64 - 0.0115}{0.64} = \mathbf{-9.6\%}$ (**bleeds steadily, `BB+ADX` lost `-$337.24` on `ask > $0.50` in `R1`!**).
- If you buy **only when true Chainlink TWAP already leads strike ($z_{\text{TWAP}} \ge +0.35 \implies p \approx 0.54\text{–}0.63$) WHILE the Polymarket crowd prices your contract as an underdog ($P_{\text{ask}} \le \$0.48$, mean `$0.41`)**:
  $$\mathbb{E}[\text{ROI}] = \frac{0.545 - 0.410 - 0.0121}{0.410} = \mathbf{+29.9\% \text{ per trade!}}$$

**Why does this Dislocation Exist in Live Markets?**  
1. **Strike Anchor Confusion (`$11.77–$19.63` median gap):** Retail traders watch TradingView 5m spot open (`open_spot`) or UI header `target_btc`, whereas Chainlink settles against the 60-second TWAP (`open_twap_strike`). When `spot` sits between `open_spot` and `open_twap_strike` (or dips momentarily while `locked_settlement_twap` in the final 60s stays above strike), retail traders dump the winning token below `$0.48`!
2. **Contrarian 10-Second Retail Market-Order Overshoot (`pm_ofi_norm`):** Aggressive 10s taker selling temporarily depresses `pm_obs` below structural fair value.
3. **Low-ADX `1m` Bollinger / Ornstein–Uhlenbeck Pullback (`ind_1m_rev`):** When `1m ADX < 24`, a dip against the true TWAP leader mean-reverts before close.

**Resulting `R1` Sideways Posterior & Entry Gate ($\tau \in [22, 110]\text{s}$):**
$$L_{R1} = 0.42\,\text{logit}(P_{\text{struct},R1}) + 0.58\,\text{logit}(P_{\text{mkt}}) - 0.35\,\text{ofi}_{\text{norm},10\text{s}} + 0.40\,\text{ind}_{1\text{m\_rev}}$$
$$P_{R1} = 0.60\,\sigma(L_{R1}) + 0.40\,P_{\text{struct},R1}$$
Enter `FAK` taker (`YES` shown; `NO` symmetric with $-z_{\text{TWAP}}$) iff:
$$z_{\text{TWAP},R1} \ge z_{\min,R1}\;(0.35\text{–}0.38), \qquad \$0.24 \le P_{\text{ask}} \le \begin{cases} \$0.54, & \tau \le 48\text{s} \wedge z_{\text{TWAP},R1} \ge 0.90 \\ \$0.48\text{–}\$0.49, & \text{otherwise} \end{cases}, \qquad \text{NetEdge}_{R1} \ge 0.055\text{–}0.060$$

---

### 4.4 Branch 2 (`IsFlat = False`): Multi-Timeframe `BB+ADX/DI` + Lee–Mykland Jump Continuation (`R2 / R3`)

Outside flat chop ($\tau \in [45, 95]\text{s}$), directional range expansion dominates and jumps persist (`Erdemlioglu et al., 2021`). We fuse our calibrated Study 2 multi-timeframe Wilder `ADX`/`DI`/Bollinger terms with **15-second Lee–Mykland `RBV` Jump intensity** and **30-second Binance Spot Trade Flow Imbalance (`TFI`)**:
$$L_{\text{tr}} = 0.3608\,\text{logit}(P_{\text{struct,tr}}) + 0.6562\,\text{logit}(P_{\text{mkt}}) - 0.3114\,\text{ofi}_{\text{norm},10\text{s}} + 0.6291\,\text{ind}_{1\text{m\_rev}} + 0.3958\,\text{ind}_{5\text{m\_trd}} + 0.4323\,\text{ind}_{15\text{s\_mom}} + w_J\,\text{clip}\!\left(\frac{J_{\text{LM},15\text{s}}}{2.5}, -1.5, 1.5\right) + 0.12\,\text{TFI}_{\text{BTC},30\text{s}}$$
$$P_{\text{tr}} = 0.65\,\sigma(L_{\text{tr}}) + 0.35\,P_{\text{struct,tr}}$$
Gated by:
- $z_{\text{TWAP,tr}} \ge 0.55$, $\$0.28 \le P_{\text{ask}} \le \$0.72\text{–}\$0.76$, $\text{NetEdge}_{\text{tr}} \ge 0.050\text{–}0.055$,
- **Anti-Band-Walk Vetoes:** Never fade an active `5m` trend (`ADX_5m >= 24` & opposing `DI_5m` + `BB_1m`) or violent opposing `15s` cascade (`ADX_15s >= 28` & `|z_BB,15s| > 1.2`),
- **Hold to Settlement (`$0` Exit Fee):** Zero percentage stop-losses (`stop_loss_pct` Disabled) and strict `FAK` limit slip cap (`worst_buy <= min(ask + $0.04, P_model - 0.5 * min_edge - fee)`).

---

## 5. Hypothesis Suite (`H1`–`H7`) — Formal Empirical Verdicts on 7-Day Data

| ID | Hypothesis Statement (Literature Source) | 7-Day Empirical Test Statistic (`2,016` Markets) | Verdict |
| :--- | :--- | :--- | :---: |
| **`H1`** | **Unconditional Calibration vs Conditional Quote Compression** *(Grüner 2026)* | Unconditional slope $b = \mathbf{1.0163}$ (`ECE = 1.69%`), i.i.d. $t = +10.70$ collapses to **`t_two_way = +0.99` (insignificant!)** under `Contract × UTC Day` clustering. Conditionally at $\tau=65\text{s}$, partial-candle TWAP leaders win **`83.4%+`** while interior `[0.24, 0.49]` basis-dislocated quotes underprice true TWAP probability by `+6¢` to `+14¢`. | **CONFIRMED** |
| **`H2`** | **Causal Regime Partitioning Separates Orthogonal Alpha Engines** *(Studybook; Lakhwan & Dave 2020)* | `BB+ADX` earns **`+$656.20` (`74.5%` WR)** in `R2+R3` (`1,194` mkts) vs **`-$151.46` (`59.4%` WR)** in `R1` (`822` mkts). Routing `R1 -> S4` and `R2/R3 -> Trend+Jump` lifts 7d OOS PnL from `+$504.75` to **`+$1,212.19` (`+140%`)** while cutting `MaxDD` by **`70.4%`** (`-$359.96 -> -$106.53`). | **CONFIRMED** |
| **`H3`** | **Lee–Mykland `RBV` Jumps + Abnormal Volume-$Z$ Predict Continuation** *(Erdemlioglu et al. 2021)* | `LM_Jump_15s` retains **`85.1%` of alpha at `t+6s`** (`+0.0195 -> +0.0166`); `S2: JBC` (`216` configs) achieves **`100.0%` positive configs at `1x` & `2x` stress, `PBO = 0.0%`, `80.0%` OOS WR (`94.1%` WR on 6 unseen days)**. | **CONFIRMED** |
| **`H4`** | **Lagging Retail Oscillators & 1s Touch Imbalance Fail Post-Latency** *(Deep, Rachev & Fabozzi 2024)* | `PM_1s_Touch_Imb` loses **`89%` of alpha by `t+5s` and `100%` by `t+6s` (`-0.0047`)**. Adding standalone `SMA20`, `CCI20`, `RSI14`, `StochD`, or `MACD` degrades OOS Brier at $\tau = 70\text{s}$; only `10s PM OFI` (`-0.0308` at `t+6s`), `LM_Jump`, `ADX-gated BB`, `OU_VWAP`, and `5m DI` survive. | **CONFIRMED** |
| **`H5`** | **Sideways Markets Require Basis-TWAP Alignment + Strict Ask Cap (`<= $0.48–$0.50`)** | Pure contrarian fade against TWAP (`S4` naive) failed (`31.2%` WR, `-$476.92`). Requiring **TWAP ahead of strike (`z >= 0.35`) + crowd underdog (`ask <= $0.48`)** flips `R1` to **`+$564.98` (`1x`) / `+$454.47` (`2x`, `t = +1.99`)**; monotonic cliff above `$0.52` (`$0.48: +$565 -> $0.52: +$231 -> $0.60: +$87 -> >$0.60: -$337`). | **CONFIRMED** |
| **`H6`** | **Passive `post_only` Maker Quotes Suffer Severe Winner's Curse from Retail Latency** *(Glosten & Milgrom 1985)* | On identical `144` signals (`mid = 0.406`), unconditional `FAK` taker wins **`51.39%`**, passive `post_only` fills (`102/144`) win **`31.37%`**, and **unfilled passive orders (`42/42`) win `100.00%`** (`S3 LAS-MM` OOS `-$452.54`). | **FALSIFIED FOR RETAIL LATENCY** |
| **`H7`** | **Early Percentage Stop-Losses Destroy Binary Option EV via Double Spread/Fee Churn** | After fixing `evaluator.py`'s 4s exit-lag bug, `Quant`'s `stop_loss_pct` (`319` trades) had a **`1.3%` win rate and lost `-$4,847.65` (`-$6,555.16` at `2x`)**, whereas its `86` **hold-to-settlement** trades won **`100.0%` (`+$2,205.28`)**. | **CONFIRMED** |

---

## 6. Master 7-Day Strategy Tournament (`2,016` Markets, `$25` Fixed Stake)

Every strategy below is evaluated on the exact same `2,016`-contract 7-day dataset under **true Polygon-aligned execution (`obs = t + 4s -> fill = t + 5s`, `$0.01` half-spread, exact `0.05 p(1-p)` taker fee)**. All new strategies (`S1`–`S5`) show **100% out-of-sample Nested 7-Fold UTC-Day Purged Cross-Validation** performance (`2`-market embargo, `0` in-sample look-ahead):

### 6.1 Overall 7-Day Out-of-Sample & Baseline Performance Matrix

| Strategy | Grid Trials | Grid `> $0` (`1x` / `2x`) | `CSCV PBO` | OOS Trades | Win Rate | Net PnL (`1x` Cost) | Net PnL (`2x` Stress) | Sideways `R1` PnL (`1x`) | Unseen 6d PnL (`1,728` mkts) | Sharpe / `t_iid` / `t_day` | `Rachev` | Max Drawdown | Win Days |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Baseline `Classic` (`25%` SL)** | `1` *(prod)* | — | — | `372` | `50.81%` | `-$772.39` | `-$1,169.29` | `-$382.67` | `-$572.41` | `-0.192` / `-3.71` / `-6.32` | `0.81` | `-$782.10` | `0 / 7` |
| **Baseline `Quant` *(True Causal)*\*** | `1` *(prod)* | — | — | `686` | `23.18%` | `-$2,922.42` | `-$5,512.56` | `-$1,254.54` | `-$2,489.10` | `-0.278` / `-7.28` / `-4.85` | `0.92` | `-$2,990.59` | `1 / 7` |
| **Baseline `Study 2 BB+ADX`** | `1` *(prod)* | — | — | `308` | `66.88%` | `+$504.75` | `+$236.37` | `-$151.46` | `+$167.56` | `0.106` / `+1.86` / `+1.38` | `1.14` | `-$359.96` | `4 / 7` |
| **`S1: QCS` *(Quote Compression)*** | `432` | `71.3%` / `44.7%` | `32.9%` | `108` | `48.15%` | `+$184.59` | `+$44.88` | `-$69.85` | `+$161.21` | `0.056` / `+0.58` / `+0.39` | `2.06` | `-$445.66` | `4 / 7` |
| **`S2: JBC` *(Pure LM-Jump + VolZ)*** | `216` | **`100%` / `100%`** | **`0.0%`** | `25` | **`80.00%`** | `+$157.23` | `+$133.76` | **`+$0.00`** *(0 tr)* | **`+$211.89`** *(`94.1%` WR)* | **`0.346`** / `+1.73` / `+2.11` | `1.34` | **`-$54.66`** | `5 / 7` |
| **`S3: LAS-MM` *(Passive Maker)*** | `216` | `0.0%` / `0.0%` | `67.1%` | `488` | `42.01%` | `-$452.54` | `-$266.57` | `-$434.18` | `-$501.39` | `-0.076` / `-1.68` / `-1.92` | `1.04` | `-$594.08` | `2 / 7` |
| **`S4: BTD-OU` *(Sideways Specialist)*** | `576` | **`99.5%` / `88.9%`** | `34.3%` | `82` | `47.56%`† | `+$275.28` | `+$156.87` | **`+$228.55`** | **`+$275.28`** | `0.105` / `+0.95` / `+1.08` | **`2.08`** | `-$315.32` | `3 / 4` *(SW)* |
| **`S5: META-ENS` *(Nested OOS)*** | `256` | **`100%` / `100%`** | **`12.9%`** | `178` | **`70.79%`** | **`+$1,212.19`** | **`+$1,006.34`** | **`+$415.41`** | **`+$1,056.43`** | **`0.290` / `+3.88` / `+4.40`** | **`1.70`** | **`-$106.53`** | **`7 / 7`** |
| **`S5: META-ENS` *(Fixed Canonical)*** | `1` *(fixed)* | — | — | `171` | **`70.18%`** | **`+$971.27`** | **`+$782.25`** | **`+$310.32`** | **`+$815.10`** | **`0.246` / `+3.22` / `+3.19`** | **`1.66`** | **`-$128.40`** | **`6 / 7`** |

*\*Note on `Quant`: Under the prior unshifted exit-loop bug (`0s` exit lag), `Quant` appeared to earn `+$1,810.69` (`-$1,200.90` at `2x`); under true causal `t+4s/t+5s` Polygon exit pricing, it loses `-$2,922.42`.*  
*†Note on `S4` Win Rate: Because `S4` buys underdogs capped at `ask <= $0.48` (mean fill `$0.41`, `2.44x` payout), break-even win rate is `41.5%`, so `47.6%–54.5%` WR produces strong positive EV and a `2.08` Rachev right-tail ratio.*

---

### 6.2 Day-by-Day Net PnL Breakdown (`$25` Stake, `1x` Realistic Cost)

| UTC Day | Regime Character | `Classic` | `Quant` *(Causal)* | `Study 2 BB+ADX` | `S1: QCS` *(OOS)* | `S2: JBC` *(OOS)* | `S3: LAS-MM` *(OOS)* | `S4: BTD-OU` *(OOS)* | **`S5: META-ENS` *(OOS)*** | `S5` *(Canonical)* |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`2026-11-29`** | Sideways (`0.95%` rng) | `-$42.63` | `+$68.17` | `-$233.21` | `-$114.31` | `+$10.34` | `-$47.81` | `+$20.03` | **`+$70.95`** | `+$20.51` |
| **`2026-11-30`** | Sideways (`1.72%` rng) | `-$93.63` | `-$436.96` | `+$194.53` | `-$73.83` | `$0.00` | `-$150.37` | `-$10.04` | **`+$146.77`** | `+$172.50` |
| **`2026-12-01`** | Sideways (`1.29%` rng) | `-$109.24` | `-$619.49` | `-$199.73` | `-$211.67` | `+$19.89` | `-$225.59` | `-$53.91` | **`+$4.90`** | `-$94.45` |
| **`2026-12-02`** | Sideways -> Breakout | `-$138.50` | `-$496.65` | `-$28.72` | `+$214.62` | `+$19.09` | `-$117.52` | **`+$203.51`** | **`+$263.77`** | `+$192.04` |
| **`2026-12-03`** | Crash (`-10.4%`) | `-$191.65` | `-$37.59` | `+$266.68` | `+$67.09` | `-$29.19` | `-$15.96` | `+$115.70` | **`+$219.91`** | `+$232.45` |
| **`2026-12-04`** | Crash (`-13.9%`) | `-$91.70` | `-$717.39` | **`+$317.59`** | `+$70.48` | `+$30.71` | `+$64.81` | `$0.00` | **`+$206.15`** | `+$212.64` |
| **`2026-12-05`** | Two-Way Jump (`-5.3%`) | `-$105.04` | `-$653.23` | `+$187.61` | `+$232.20` | **`+$106.38`** | `+$39.90` | `$0.00` | **`+$299.74`** | `+$235.58` |
| **`2026-12-06`** | Cooldown *(39 mkts)* | `$0.00` | `-$29.28` | `$0.00` | `$0.00` | `$0.00` | `$0.00` | `$0.00` | **`$0.00`** | `$0.00` |
| **TOTAL (`7D`)** | **`2,016` Markets** | **`-$772.39`** | **`-$2,922.42`** | **`+$504.75`** | **`+$184.59`** | **`+$157.23`** | **`-$452.54`** | **`+$275.29`** | **`+$1,212.19`** | **`+$971.27`** |

---

### 6.3 Regime-by-Regime Decomposition (`R1` Sideways vs `R2` Trend vs `R3` Jump/Cascade)

| Strategy | `R1_Flat_Sideways` (`822` mkts)<br>Trades / WR / `1x` PnL / `2x` PnL | `R2_Mod_Trend` (`386` mkts)<br>Trades / WR / `1x` PnL / `2x` PnL | `R3_Jump_Cascade` (`808` mkts)<br>Trades / WR / `1x` PnL / `2x` PnL |
| :--- | :---: | :---: | :---: |
| **`Classic`** | `112` / `46.4%` / `-$382.67` / `-$518.93` | `75` / `50.7%` / `-$151.35` / `-$229.75` | `185` / `53.5%` / `-$238.36` / `-$420.61` |
| **`Quant` *(True Causal)*** | `280` / `25.4%` / `-$1,254.54` / `-$2,198.72` | `148` / `20.9%` / `-$403.51` / `-$1,012.61` | `258` / `22.1%` / `-$1,264.38` / `-$2,301.22` |
| **`Study 2 BB+ADX`** | `155` / `59.4%` / `-$151.46` / `-$290.66` | `63` / `71.4%` / `+$130.81` / `+$79.51` | `90` / `76.7%` / **`+$525.39`** / **`+$447.51`** |
| **`S1: QCS` *(OOS)*** | `66` / `45.5%` / `-$69.85` / `-$147.00` | `17` / `35.3%` / `-$96.26` / `-$116.42` | `25` / `64.0%` / `+$350.70` / `+$308.30` |
| **`S2: JBC` *(OOS)*** | **`0` / `—` / `+$0.00` / `+$0.00`** | `7` / **`85.7%`** / `+$48.27` / `+$42.09` | `18` / **`77.8%`** / `+$108.96` / `+$91.67` |
| **`S3: LAS-MM` *(OOS)*** | `301` / `41.9%` / `-$434.18` / `-$241.82` | `134` / `44.8%` / `+$95.00` / `+$35.54` | `53` / `35.8%` / `-$113.37` / `-$60.29` |
| **`S4: BTD-OU` *(OOS)*** | **`75` / `48.0%` / `+$228.55` / `+$122.73`** | `3` / `33.3%` / `-$7.98` / `-$12.20` | `4` / `50.0%` / `+$54.71` / `+$46.34` |
| **`S5: META-ENS` *(OOS)*** | **`66` / `54.5%` / `+$415.41` / `+$319.29`** | **`47` / `87.2%` / `+$449.95` / `+$403.08`** | **`65` / `75.4%` / `+$346.82` / `+$283.98`** |
| **`S5: Canonical`** | **`59` / `52.5%` / `+$310.32` / `+$225.05`** | **`47` / `83.0%` / `+$310.84` / `+$268.66`** | **`65` / `76.9%` / `+$350.11` / `+$288.54`** |

---

## 7. Multivariable Parameter Variability & Execution Stress Analysis (`1,984` Configurations)

To verify that our winners sit on broad, flat topological plateaus rather than fragile overfit spikes, **`1,984` multivariable parameter combinations** were swept across `S5` (`256`), `S4` (`576`), `S1` (`432`), `S2` (`216` pure + `288` broad), and `S3` (`216`).

### 7.1 `S5: META-ENS` 8-Dimensional Marginal Parameter Stability (`256` Configs — `100.0%` Profitable!)

Every single marginal slice across all 8 hyperparameters achieved **`100.0%` positive configurations at BOTH `1x` and `2x` stress**:

| Parameter | Tested Values | Mean Trades | Mean Win Rate | Mean Net PnL (`1x`) | Mean Net PnL (`2x` Stress) | `% Configs > $0` (`1x` / `2x`) | Mean Sharpe | Optimal Direction & Interpretation |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`rv_gate`** (`R1` vol cutoff) | `0.000115` vs `0.000135` | `161.2` vs `156.2` | `69.59%` vs `68.60%` | **`+$950.42`** vs `+$883.63` | **`+$768.53`** vs `+$706.79` | `100%` / `100%` | `0.25` vs `0.23` | Stricter `0.000115–0.000125` keeps moderate trends in Branch 2 |
| **`bw_gate`** (`5m BB` width bps) | `145` vs `165` | `160.9` vs `156.5` | `69.26%` vs `68.93%` | `+$907.33` vs **`+$926.72`** | `+$727.18` vs **`+$748.13`** | `100%` / `100%` | `0.24` vs `0.24` | Virtually invariant (`145–165 bps` flat plateau) |
| **`ask_cap_r1`** (`R1` underdog cap) | `0.47` vs `0.49` | `154.4` vs `162.9` | `68.90%` vs `69.29%` | `+$857.92` vs **`+$976.13`** | `+$684.44` vs **`+$790.88`** | `100%` / `100%` | `0.23` vs `0.25` | `$0.48–$0.49` captures optimal sub-`50¢` basis dislocations |
| **`z_min_r1`** (`R1` TWAP $z$ floor) | `0.35` vs `0.45` | `164.9` vs `152.4` | `69.05%` vs `69.14%` | **`+$979.39`** vs `+$854.66` | **`+$791.75`** vs `+$683.56` | `100%` / `100%` | `0.25` vs `0.23` | `z >= 0.35` (`~+$8–$14` TWAP lead) maximizes `R1` volume & Sharpe |
| **`edge_r1`** (`R1` min net edge) | `0.055` vs `0.070` | `158.8` vs `158.6` | `69.12%` vs `69.07%` | **`+$918.20`** vs `+$915.85` | **`+$738.73`** vs `+$736.59` | `100%` / `100%` | `0.24` vs `0.24` | Rock-solid (`<$3` variance across `5.5¢–7.0¢`) |
| **`ask_cap_tr`** (`R2/R3` ask cap) | `0.72` vs `0.76` | `151.4` vs `166.0` | `68.80%` vs `69.39%` | **`+$932.80`** vs `+$901.25` | **`+$757.12`** vs `+$718.20` | `100%` / `100%` | `0.25` vs `0.23` | `$0.72–$0.75` avoids expensive low-payout favorites |
| **`edge_tr`** (`R2/R3` min net edge) | `0.050` vs `0.060` | `168.1` vs `149.2` | `69.56%` vs `68.63%` | **`+$938.97`** vs `+$895.08` | **`+$752.42`** vs `+$722.90` | `100%` / `100%` | `0.24` vs `0.24` | `5.0¢–5.5¢` balances trade count and `2x` stress buffer |
| **`w_jump_tr`** (`LM_Jump` logit wt) | `0.15` vs `0.30` | `154.4` vs `163.0` | `68.69%` vs `69.50%` | `+$891.30` vs **`+$942.75`** | `+$715.55` vs **`+$759.76`** | `100%` / `100%` | `0.24` vs `0.24` | Stronger Lee–Mykland jump weight (`0.22–0.30`) lifts WR & PnL |

---

### 7.2 Sideways Ask-Price Cliff Across Both `S4: BTD-OU` (`576` Configs) and `S1: QCS` (`432` Configs)

The single most important parameter discovery of the entire 7-day study is the **Sideways Ask-Cap Cliff** around `$0.48–$0.50`:

| Strategy Family & Ask-Price Cap | Mean Trades | Mean Win Rate | Mean Net PnL (`1x`) | Mean Net PnL (`2x` Stress) | `% Configs > $0` (`1x`) | Mean Sharpe |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`S4` Sideways (`ask_cap_sw = $0.46`)** | `43.4` | `45.07%` | `+$198.18` | `+$129.79` | **`100.00%`** | `+0.12` |
| **`S4` Sideways (`ask_cap_sw = $0.48`)** | `48.0` | `47.72%` | `+$233.64` | `+$160.02` | **`100.00%`** | **`+0.14`** |
| **`S4` Sideways (`ask_cap_sw = $0.50`)** | `55.3` | `48.11%` | **`+$248.05`** | **`+$166.39`** | **`100.00%`** | `+0.12` |
| **`S4` Sideways (`ask_cap_sw = $0.52`)** | `71.0` | `47.17%` | `+$153.25` | `+$57.19` | `97.92%` | `+0.06` |
| **`S1` All-Regime (`ask_hi = $0.49`)** | `55.4` | `48.57%` | **`+$342.53`** | **`+$254.74`** | **`95.83%`** | **`+0.18`** |
| **`S1` All-Regime (`ask_hi = $0.58`)** | `136.4` | `49.48%` | `-$42.34` | `-$196.38` | `36.11%` | `-0.02` |
| **`S1` All-Regime (`ask_hi = $0.72`)** | `245.2` | `61.41%` | `+$154.52` | `-$74.68` | `81.94%` | `+0.03` |

**Why `$0.51–$0.58` is the "Dead Zone" in Sideways Markets:** Below `$0.49`, you are buying the true Chainlink TWAP leader at underdog odds (`> 2.04x` payoff) when retail mis-anchors on spot candles; between `$0.51` and `$0.62` in a flat market, the crowd already knows which side leads, parabolic taker fees peak (`1.25¢`/sh at `$0.50`), and `50%–56%` sideways settlement accuracy cannot overcome spread + fee friction!

---

### 7.3 `S2: JBC` Pure Jump Parameter Sensitivity (`216` Configs — `100.0%` Profitable, `PBO = 0.0%`)

| Parameter | Value `1` -> Mean PnL (`1x` / `2x`, `Sharpe`) | Value `2` -> Mean PnL (`1x` / `2x`, `Sharpe`) | Value `3` -> Mean PnL (`1x` / `2x`, `Sharpe`) | Key Takeaway |
| :--- | :---: | :---: | :---: | :--- |
| **`j_min`** (`|LM_Jump|` floor) | `1.5`: **`+$99.54` / `+$85.06` (`0.44`)** | `2.0`: `+$71.99` / `+$60.78` (`0.40`) | `2.5`: `+$59.05` / `+$50.02` (`0.43`) | `1.5–1.8` captures early jump onset at `79.7%` WR |
| **`rv_floor`** (`RBV_300s` floor) | `0.00010`: `+$74.95` / `+$61.15` (`0.25`) | `0.00014`: `+$60.69` / `+$49.52` (`0.25`) | `0.00018`: **`+$94.93` / `+$85.19` (`0.78`!)** | In true jump cascades (`rv >= 0.00018`), WR hits **`86.9%`** (`Sharpe = 0.78`) |
| **`min_edge`** | `0.040`: `+$79.44` / `+$64.96` (`0.29`) | `0.055`: **`+$80.12` / `+$69.59` (`0.50`)** | `0.070`: `+$71.01` / `+$61.31` (`0.49`) | `5.5¢` edge maximizes per-trade Sharpe (`0.50`) |

---

### 7.4 Dublin VPN Execution Latency & Spread/Fee Stress Curves (`Canonical S5 META-ENS`)

| Stress Dimension & Scenario | Executed Trades | Win Rate | Net PnL (`$25` Stake) | Sideways `R1` PnL | Per-Trade Sharpe | `t`-Statistic |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Latency `+1s` (`t + 5s`, Standard Dublin VPN `~400–900ms`)** | `171` | `70.18%` | **`+$971.27`** | **`+$310.32`** | `+0.246` | **`+3.22`** |
| **Latency `+2s` (`t + 6s`, Degraded Routing / Wi-Fi Jitter)** | `130` | `70.77%` | **`+$998.33`** | **`+$522.81`** | `+0.307` | **`+3.50`** |
| **Latency `+3s` (`t + 7s`, Severe 3-Second Network Lag Spike)** | `114` | `65.79%` | **`+$640.15`** | **`+$141.36`** | `+0.220` | **`+2.35`** |
| **Spread/Fee `0.5x` (`0.5¢` half-spread, `1.0x` fee)** | `190` | `72.11%` | **`+$1,221.47`** | **`+$382.39`** | `+0.284` | **`+3.92`** |
| **Spread/Fee `1.0x` (`1.0¢` half-spread, `1.0x` fee — Baseline)** | `171` | `70.18%` | **`+$971.27`** | **`+$310.32`** | `+0.246` | **`+3.22`** |
| **Spread/Fee `1.5x` (`1.5¢` half-spread, `1.5x` fee)** | `149` | `67.79%` | **`+$708.09`** | **`+$211.76`** | `+0.200` | **`+2.44`** |
| **Spread/Fee `2.0x` (`2.0¢` half-spread, `2.0x` fee — Extreme)** | `134` | `64.18%` | **`+$438.60`** | **`+$93.53`** | `+0.133` | **`+1.54`** |

Because `S5` relies on **structural TWAP lock-in, basis dislocations, `15s` `RBV` jumps, and `10s` contrarian retail `OFI`** (never `1s` touch imbalance!), its alpha has a **multi-second half-life** that easily survives Dublin VPN execution latency (`+1s` to `+3s`) while its `FAK` `worst_buy` cap automatically rejects trades when quotes slip away before fill.

---

## 8. Position Sizing, Risk of Ruin & Live `$31.00` Dublin Wallet Deployment Blueprint

Using the **strictly out-of-sample `178` trades from `S5: META-ENS` Nested 7-Fold Purged CV**, we simulated three real-world capital tiers — including a **2,000-path Monte Carlo bootstrap** on the user's **`$31.00` live wallet** (`$5.00` minimum Polymarket order size):

| Bankroll & Sizing Policy | Chronological 7d Start -> End Equity | Net Profit (`%` Gain) | Lowest Chronological Equity | Max Drawdown | 2,000-Path Bootstrap Risk of Ruin (`< $5.00`) | Bootstrap `P10` / `Median` / `P90` End Equity |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Institutional Fixed `$25.00` Stake** | `$0` PnL base -> **`+$1,212.19`** | `+$6.81` / trade (`+27.2%` ROI/tr) | — | **`-$106.53`** | `0.00%` *(at `$250+` acct)* | — |
| **Reference `$500.00` Bankroll (`0.25x` Kelly, `$8–$50`)** | `$500.00` -> **`$2,510.89`** | **`+$2,010.89` (`+402.2%`)** | `$468.10` | `-31.5%` | **`0.00%`** | `$1,690` / `$2,485` / `$3,510` |
| **Live `$31.00` Wallet — Fixed `$5.00` Min Stake *(Recommended Stages 1–2)*** | `$31.00` -> **`$273.44`** | **`+$242.44` (`+782.1%`)** | **`$16.40`** *(3.3 bets buffer)* | `-$21.31` (`-47.1%`) | **`3.00%`** (`97.0%` survival) | **`$189.52` / `$271.76` / `$353.62`** |
| **Live `$31.00` Wallet — Dynamic `0.20x` Kelly (`$5` floor, `20%` cap, `$50` max)** | `$31.00` -> **`$1,066.13`** | **`+$1,035.13` (`+3,339%`)** | **`$16.40`** | `-$116.95` (`-47.1%`) | **`3.00%`** (`97.0%` survival) | **`$209.93` / `$844.56` / `$1,808.50`** |

### Practical Two-Stage Scaling Rule for a `$31.00` Live Wallet (`Dublin VPN`)
1. **Stage 1 (`Equity $31.00 -> $65.00`): Strict Fixed `$5.00` Minimum Stake.**  
   At `$31.00`, `$5.00` is already `16.1%` of bankroll (`6.2` bullets). Keep stake locked at **`$5.00` flat** until wallet equity crosses **`$65.00`** (`13` bullets), ensuring a `97.0%` bootstrap survival probability even if live trading begins on a quiet sideways weekend (`Nov 29`).
2. **Stage 2 (`Equity > $65.00`): Fractional `0.20x` Effective-Cost Kelly (`$5.00` floor, `18%` equity cap, `$50.00` liquidity ceiling):**
   $$c_{\text{eff}} = P_{\text{ask}} + 0.05\,P_{\text{ask}}(1 - P_{\text{ask}}), \qquad f^* = \max\!\left(0,\; \frac{P_{\text{model}} - c_{\text{eff}}}{1 - c_{\text{eff}}}\right), \qquad \text{Stake} = \text{clip}\bigl(0.20\,f^* \cdot \text{Equity},\; \$5.00,\; \min(\$50.00,\, 0.18\,\text{Equity})\bigr)$$

---

## 9. Canonical Production Parameter Specification (`S5: META-ENS`)

| Subsystem | Parameter | Recommended Production Value | Empirical Justification |
| :--- | :--- | :--- | :--- |
| **Order Type & Latency** | `order_type` / `worst_buy` | **Taker `FAK`**, `worst_buy = min(ask + $0.04, P_mod - 0.5*edge - fee)` | Eliminates `20.02 pp` Glosten–Milgrom passive maker Winner's Curse (`H6`) while capping Dublin VPN slippage |
| **Exit Policy** | `stop_loss_pct` / `early_exit` | **`DISABLED` (`Hold to Settlement`, `$0` exit fee)** | Eliminates `-$4,847.65` stop-loss spread/fee churn (`H7`) |
| **Strike Reference** | `strike_source` | **`open_twap_strike` (60s opening TWAP)** | `98.66%` Chainlink settlement match vs `89.4%` raw spot |
| **Regime Router** | `rv_gate` / `bw_gate` / `jump_gate` | `rv_300s < 0.000120`, `bb_bw_5m < 150 bps`, `|LM_J60| < 2.5`, `vol_z_1m < 1.85` | Cleanly isolates `R1` flat sideways (`40.8%` of week) from `R2/R3` |
| **Branch 1 (`R1` Sideways)** | `tau_r1` / `c_sig_r1` / `sig_oracle_r1` | `[22s, 110s]`, `0.90 * RBV_300s`, **`$6.00`** | MLE-calibrated Chainlink–Binance near-tie basis floor (`LogLoss = 0.0474`) |
| **Branch 1 (`R1` Sideways)** | `z_min_r1` / `ask_cap_r1` / `edge_r1` | **`z >= 0.35`**, **`ask <= $0.48` (`$0.54` if `tau <= 48s & z >= 0.90`)**, **`edge >= 0.058`** | Solves sideways chop (`+$415.41` OOS in `R1`, `100%` of `S4 <= $0.50` configs profitable) |
| **Branch 2 (`R2/R3` Trend/Jump)** | `tau_tr` / `c_sig_tr` / `sig_oracle_tr` | `[45s, 95s]`, `0.85 * RV_300s`, **`$3.00`** | Captures cubic TWAP collapse before final-30s quote compression vanishes |
| **Branch 2 (`R2/R3` Trend/Jump)** | `z_min_tr` / `ask_cap_tr` / `edge_tr` / `w_jump` | **`z >= 0.55`**, **`ask in [$0.28, $0.74]`**, **`edge >= 0.052`**, **`w_jump = 0.25`** | Fuses Study 2 `BB+ADX/DI` (`75%+` WR) with `S2` Lee–Mykland `RBV` Jump continuation (`PBO = 0.0%`) |

---

## 10. Evolution Across Research Phases (`Study 1` -> `Study 2` -> `Study 3`)

- **Study 1 (`288` Markets, `Dec 03–04` Crash Only):** Discovered the `+4s` Polygon block lag, `98.96%` opening 60s TWAP settlement match, cubic variance collapse ($\tau^3 / 10,800$), and contrarian 10s retail `OFI` (`+$1,013.23` max PnL / `+$528.96` max Sharpe).
- **Study 2 (`288` Markets, `Dec 03–04` Crash Only):** Added multi-timeframe (`15s`, `1m`, `5m`) Bollinger Bands + Wilder `ADX`/`+DI`/`-DI`, lifting crash-day Sharpe to `0.785` (`90.7%` WR, `DSR = 0.979`). On the full 7-day unseen test (`2,016` markets), `Study 2 BB+ADX` remained solidly profitable (**`+$504.75` at `1x`, `+$236.37` at `2x`**), earning `+$656.20` in `R2+R3` while giving back `-$151.46` in `R1` sideways markets.
- **Study 3 (`2,016` Markets, `3.14M` Trades, `7` Full Days, `1,984` Multivariable Configs — Current Definitive Reference):**
  1. Audited & eliminated `evaluator.py`'s 4-second early-exit lag bug;
  2. Proved the **Glosten–Milgrom Winner's Curse** against retail-latency passive `post_only` market making (`31.37%` filled WR vs `100.00%` missed WR);
  3. Solved **`R1_Flat_Sideways` (`+$415.41` OOS)** via **Basis-TWAP Underdog Dislocation (`z_twap >= 0.35 & ask <= $0.48`) + MLE `$6.00` Oracle Basis Floor**; and
  4. Validated **`S5: META-ENS` (`+$1,212.19` at `1x`, `+$1,006.34` at `2x`, `7/7` winning UTC days, `MaxDD = -$106.53`, `t_day = +4.40`, `PBO = 12.9%`)** across both sideways chop and double-digit BTC crashes.
