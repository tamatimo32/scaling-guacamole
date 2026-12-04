# Polymarket 5-Minute BTC Up/Down — Quantitative Research & Mathematical Report

**Dataset Audited:** `synced_1s_panel.csv` — `288` closed 5-minute BTC markets (`86,688` panel rows; `86,401` continuous 1-second BTC observations with `0` gaps; UTC `2026-12-03 03:15` to `2026-12-04 03:15`).  
**Market Regime:** High-volatility macro selloff (`BTC $59,332.47 -> $52,242.86`, `-11.95%`; `122` YES wins `[42.36%]` vs. `166` NO wins `[57.64%]`; median `46,674` shares traded per 5-minute market).

---

## 1. Executive Summary of Findings

1. **Historical On-Chain Trades Lag Live Order Books by 3–4 Seconds:**  
   Polymarket's `/v2/trades` timestamps reflect Polygon block confirmation (`3–4s` after the off-chain CLOB match). Naive `0s`-lag backtests create fake `$1,500+` profits by trading on stale prices. Every result in this report is evaluated on **Live-CLOB aligned quotes (`t + 4s`) with post-decision taker execution (`t + 5s` + `$0.01` half-spread + exact parabolic taker fee)**, plus `2x` cost stress tests.
2. **Opening 60-Second TWAP Solves the Settlement Basis Problem (`98.96%` Match):**  
   Polymarket resolves 5-minute BTC markets via Chainlink's 60-second average, not Binance spot candles (`88.89%` match). Replacing raw spot strike with the **opening 60-second TWAP** raises settlement agreement to **`98.96%` (`285/288`)**.
3. **Polymarket 10-Second Taker Flow Is Contrarian Retail FOMO:**  
   Across `282` market clusters, aggressive 10-second Polymarket market-order buying (`OFI`) negatively predicts settlement ($\beta = -0.33$ to $-0.66$). Informed market makers update limit quotes passively; retail traders chase late with market orders.
4. **Pure Math (`Study 1`) vs. Math + Bollinger Bands & Wilder ADX/DI (`Study 2`):**
   - **Best Raw Dollar PnL:** Pure Math contrarian OFI fading in `[55, 105]s` (`+$1,013.23` Net PnL, `70.3%` win rate, `t = +2.83`).
   - **Best Risk-Adjusted Return (Sharpe):** Adding multi-timeframe (`15s`, `1m`, `5m`) **Bollinger Bands + Wilder's `ADX`, `+DI`, `-DI`** lifts out-of-sample win rate from **`81.0%` to `90.7%`**, boosts per-trade Sharpe by **`+55%`** (`0.506 -> 0.785`, `t = +5.15`), cuts Max Drawdown to **`-$41.52`** (`+$529.06` fixed stake / **`+$799.61–$861.64` fractional Kelly**), and achieves a **97.9% Deflated Sharpe Ratio** (statistically significant after penalizing for multiple testing).

---

## 2. Step-by-Step Mathematical Foundations (Explained Simply)

### 2.1 How Settlement & Locked TWAP Work

A Polymarket 5-minute BTC contract (`YES` = Up, `NO` = Down) pays **`$1.00`** if the **60-second Time-Weighted Average Price (TWAP)** at the end of the 5-minute window is greater than or equal to the opening strike $K$, and **`$0.00`** otherwise.

#### Why the Final 60 Seconds Are Special
Let $\tau$ be the number of seconds left until the 5-minute market closes:
- **Before the final minute ($\tau > 60\text{s}$):** None of the settlement window has started yet. If BTC moves randomly from here without drift, our best estimate of the final 60-second average is simply today's live BTC price $S_t$.
- **Inside the final minute ($0 < \tau \le 60\text{s}$):** Exactly $(60 - \tau)$ seconds of the final average are **already recorded and locked in** at an average price $\bar{S}_{\text{locked}}$. Only the remaining $\tau$ seconds can still move.

$$\mu_{\text{TWAP}}(t) = \begin{cases} S_t, & \text{if } \tau > 60 \\[6pt] \left(\dfrac{60 - \tau}{60}\right)\bar{S}_{\text{locked}} + \left(\dfrac{\tau}{60}\right)S_t, & \text{if } \tau \le 60 \end{cases}$$

> **Simple Example:** Suppose the strike to beat is $K = \$55,000$. With $\tau = 20\text{s}$ left, the first $40\text{s}$ of the settlement window averaged $\bar{S}_{\text{locked}} = \$55,060$, and BTC suddenly dips to $S_t = \$54,970$.  
> Even though spot BTC is `$30` *below* strike right now, two-thirds of the average is already locked `+$60` above strike:
> $$\mu_{\text{TWAP}} = \frac{40}{60}(55,060) + \frac{20}{60}(54,970) = 36,706.67 + 18,323.33 = \$55,030 > \$55,000$$
> Spot looks like a loser (`NO`), while the true TWAP is still `+$30` ahead (`YES`)!

---

### 2.2 Converting BTC Distance into a Fair Probability ($N(d_2)$ for TWAP)

Knowing that $\mu_{\text{TWAP}}$ is `+$30` above strike is not enough: `+$30` is huge in a dead-calm market, and tiny during a crash. We divide the dollar lead by **how much dollar uncertainty remains before close**.

#### Step 1: Per-Second Volatility ($\sigma_{\text{eff}}$)
From 1-second BTC log-returns $r_i = \ln(S_i / S_{i-1})$ over the past 300 seconds, realized volatility per $\sqrt{\text{second}}$ is:
$$\sigma_{300\text{s}} = \sqrt{\frac{1}{300}\sum_{i=1}^{300} r_i^2}$$
Because 1-second ticks bounce back and forth between the bid and ask ("microstructure noise"), raw 1-second volatility slightly overstates true multi-second price dispersion. Empirical calibration across all 288 markets found the optimal de-noised volatility is:
$$\sigma_{\text{eff}} = 0.80 \times \sigma_{300\text{s}}$$
*(In dollar terms, if $S_t = \$55,000$ and $\sigma_{\text{eff}} = 0.00012$, BTC moves roughly $\$55,000 \times 0.00012 = \$6.60$ per $\sqrt{\text{second}}$.)*

#### Step 2: Effective Remaining Time ($\tau_{\text{eff}}$) and the "Cubic Collapse"
For a standard spot option expiring in $\tau$ seconds, variance grows linearly with $\tau$.  
**For a 60-second average (Asian TWAP), averaging smooths out future swings by a factor of $1/3$:**
- **When $\tau > 60\text{s}$:** BTC wanders freely for $(\tau - 60)$ seconds, and then gets averaged over the final $60$ seconds ($60 / 3 = 20$ effective seconds of variance):
  $$\tau_{\text{eff}} = (\tau - 60) + \frac{60}{3} = \tau - 40$$
- **When $\tau \le 60\text{s}$:** Only a fraction $(\tau / 60)$ of the settlement average is still unlocked, and that unlocked piece has variance proportional to $\tau / 3$:
  $$\tau_{\text{eff}} = \left(\frac{\tau}{60}\right)^2 \times \frac{\tau}{3} = \frac{\tau^3}{10,800}$$

> **Why This Creates Alpha at $\tau \in [50, 95]\text{s}$:** Many market participants mentally price binary contracts using $\sqrt{\tau}$. At $\tau = 60\text{s}$, $\tau_{\text{eff}}$ is $20\text{s}$ (not $60\text{s}$); by $\tau = 30\text{s}$, $\tau_{\text{eff}} = 30^3 / 10,800 = \mathbf{2.5\text{s}}$! Uncertainty collapses **cubically**, so a moderate lead at `50–95s` is far safer than retail traders realize.

#### Step 3: Standardized $z$-Score and Normal Probability
Adding a small oracle/rounding noise floor $\sigma_{\text{oracle}} = \$2.00$, total remaining dollar standard deviation is:
$$\text{SD}_{\text{USD}} = \sqrt{(S_t \cdot \sigma_{\text{eff}})^2 \cdot \tau_{\text{eff}} + \sigma_{\text{oracle}}^2}$$
The number of standard deviations BTC's expected TWAP sits above strike is:
$$z_{\text{TWAP}} = \frac{\mu_{\text{TWAP}}(t) - K}{\text{SD}_{\text{USD}}}$$
And the pure structural probability that `YES` wins is the standard bell-curve cumulative probability $\Phi(z_{\text{TWAP}})$:
$$P_{\text{struct}} = \Phi(z_{\text{TWAP}}) = \frac{1}{2}\left[1 + \text{erf}\!\left(\frac{z_{\text{TWAP}}}{\sqrt{2}}\right)\right]$$
- $z_{\text{TWAP}} = 0 \implies P_{\text{struct}} = 50.0\%$ (exact coin flip)
- $z_{\text{TWAP}} = +1.0 \implies P_{\text{struct}} = 84.1\%$
- $z_{\text{TWAP}} = +1.5 \implies P_{\text{struct}} = 93.3\%$

---

### 2.3 Why We Use Log-Odds (Logits) to Combine Multiple Signals

Suppose our structural math says `YES` has a `75%` chance ($P_{\text{struct}} = 0.75$), the Polymarket order book midpoint is `68%` ($P_{\text{mkt}} = 0.68$), and technical indicators add bullish confirmation.  
**You cannot simply add percentages** (`75% + 30% = 105%`, which is impossible because probabilities must stay between `0%` and `100%`).

Instead, probability theory converts probabilities into **Log-Odds (Logits)**:
$$L = \text{logit}(p) = \ln\!\left(\frac{p}{1 - p}\right)$$
- $p = 0.50 \implies \text{odds } 1:1 \implies L = \ln(1) = \mathbf{0.00}$
- $p = 0.75 \implies \text{odds } 3:1 \implies L = \ln(3) = \mathbf{+1.10}$
- $p = 0.25 \implies \text{odds } 1:3 \implies L = \ln(1/3) = \mathbf{-1.10}$
- $p = 0.90 \implies \text{odds } 9:1 \implies L = \ln(9) = \mathbf{+2.20}$

In log-odds space, `0.50` is `0`, upside and downside are perfectly symmetric, and independent pieces of evidence **add together cleanly like linear regression**:
$$L_{\text{posterior}} = w_1 L_{\text{struct}} + w_2 L_{\text{mkt}} + w_3 X_3 + \dots$$
Once added, the **Sigmoid** function maps any number $(-\infty, +\infty)$ smoothly back into a valid probability $(0, 1)$:
$$P_{\text{posterior}} = \sigma(L_{\text{posterior}}) = \frac{1}{1 + e^{-L_{\text{posterior}}}}$$

*(Crucial empirical lesson: We force the regression intercept $w_0 = 0$. On a day where BTC fell `-12%`, `NO` won `57.6%` of markets; allowing a free negative intercept memorizes that one bear day and hurts out-of-sample accuracy when BTC bounces.)*

---

### 2.4 Order Flow Imbalance (`OFI`) — Why Retail Sweeps Mean-Revert

Over the trailing 10 seconds on Polymarket, let $V_{\text{buy,yes}}$ be aggressive market-order volume lifting `YES` (or selling `NO`), and $V_{\text{sell,yes}}$ be aggressive volume selling `YES` (or lifting `NO`). Normalized Order Flow Imbalance is:
$$\text{ofi}_{\text{norm}} = \frac{V_{\text{buy,yes}} - V_{\text{sell,yes}}}{100 + V_{\text{total,10s}}} \in (-1, +1)$$
*(Adding `100` in the denominator prevents a tiny 5-share trade in an empty second from looking like a `100%` whale sweep.)*

**Empirical Regression Result (`Model A` — Pure Math, No Indicators):**
$$L_A = +0.3582\,L_{\text{struct}} + 0.6558\,L_{\text{mkt}} - 0.3273\,\text{ofi}_{\text{norm}}$$
Why is the weight on $\text{ofi}_{\text{norm}}$ **negative** (`-0.3273`, and `-0.6630` on unshifted prints)?  
Professional market makers watch Binance 1-second ticks and move their passive limit quotes instantaneously without generating market-order volume. Retail traders react seconds later with market orders, temporarily pushing Polymarket's price *past* fair value. Fading extreme retail taker flow (`ofi_norm <= -0.30` against our side) generated the highest raw dollar PnL in Study 1 (`+$1,013.23`).

---

### 2.5 Multi-Timeframe Bollinger Bands, Wilder's ADX, `+DI`, and `-DI` (`Study 2`)

Pure `Model A` assumes BTC's future drift over the next `50–95` seconds is **zero** ($\mu = 0$). Technical indicators improve upon pure math **only if they distinguish when a short-term BTC move will snap back (mean-revert) vs. keep running (trend continuation).**

#### A. Bollinger Band $z$-Score ($z_{\text{BB}}$) — Measuring Price Stretch
On completed causal bars (`15s`, `1m`, or `5m`), let $\text{SMA}_N$ and $\text{SD}_N$ be the moving average and standard deviation of the last $N$ bar closes. Using live BTC spot $S_t$:
$$z_{\text{BB}} = \frac{S_t - \text{SMA}_N}{\text{SD}_N}$$
- $z_{\text{BB}} = +2.0$: BTC is sitting right on the upper Bollinger Band (`2` standard deviations rich).
- $z_{\text{BB}} = -2.0$: BTC is sitting right on the lower Bollinger Band (`2` standard deviations cheap).

**The Band-Walking Trap:** Testing naked Bollinger Band mean reversion (`|z_BB| >= 1.5`) across our 288 markets lost money on **every** timeframe (`-$6.26`/bar on `1m`, `-$49.21`/bar on `5m`) because during real trends, price "walks the band" downward or upward.

#### B. Wilder's `+DI`, `-DI`, and `ADX` — Separating Chop from Trend
J. Welles Wilder's Directional Movement system splits bar-by-bar movement into **direction** (`+DI`, `-DI`) and **trend strength** (`ADX`):
1. **True Range ($\text{TR}_i$):** Total high-low volatility of bar $i$ (including gaps from prior close $C_{i-1}$):
   $$\text{TR}_i = \max(H_i - L_i,\; |H_i - C_{i-1}|,\; |L_i - C_{i-1}|)$$
2. **Directional Movement ($+\text{DM}_i, -\text{DM}_i$):** Did the bar push higher than yesterday's high ($H_i - H_{i-1}$) or lower than yesterday's low ($L_{i-1} - L_i$)?
3. **Directional Indicators ($+\text{DI}, -\text{DI}$) & Normalized Spread ($\text{DI}_{\text{norm}}$):**  
   Smoothing $+\text{DM}$, $-\text{DM}$, and $\text{TR}$ over $M$ bars via Wilder's exponential rule ($\bar{X}_i = \bar{X}_{i-1} - \frac{\bar{X}_{i-1}}{M} + X_i$):
   $$+\text{DI} = 100 \times \frac{\overline{+\text{DM}}}{\overline{\text{TR}}}, \qquad -\text{DI} = 100 \times \frac{\overline{-\text{DM}}}{\overline{\text{TR}}}, \qquad \text{DI}_{\text{norm}} = \frac{+\text{DI} - -\text{DI}}{+\text{DI} + -\text{DI}} \in [-1, +1]$$
   - $\text{DI}_{\text{norm}} > 0$: Buyers dominate recent range expansion.
   - $\text{DI}_{\text{norm}} < 0$: Sellers dominate recent range expansion.
4. **Average Directional Index (`ADX`):**  
   `ADX` is the Wilder-smoothed average of $100 \times |\text{DI}_{\text{norm}}|$.  
   **Crucial property:** Because of the absolute value $|\cdot|$, **`ADX` is 100% direction-blind** — a violent crash and a violent rally both produce `ADX = 40`.
   - **`ADX < 22–24` (Range / Chop Regime):** Neither bulls nor bears control the tape. Stretched `1m` Bollinger moves **snap back** (`59.5%` reversal hit rate on `1m`; `57.1%` / `+$33.12` on `5m`).
   - **`ADX >= 22–25` & Rising ($\Delta\text{ADX} \ge 0$, Trend Regime):** One side is overpowering the book. `5m` moves **continue** in the direction of $\text{DI}_{\text{norm}}$ (`62.7%` continuation rate).
   - **Binary Option Nuance on `15s` Spikes:** When `15s ADX > 25` pushes BTC sharply past strike $K$ in the final 90 seconds, even if spot pulls back `$12` ("Peak-and-Hook"), the binary contract **still settles in the direction of the `15s` surge** because `$12` does not cross back over $K$.

#### C. Resulting Calibrated `Model B` Formula (`Study 2`)
$$L_B = 0.3608\,L_{\text{struct}} + 0.6562\,L_{\text{mkt}} - 0.3114\,\text{ofi}_{\text{norm}} + 0.6291\,\text{ind}_{1\text{m\_rev}} + 0.3958\,\text{ind}_{5\text{m\_trend}} + 0.4323\,\text{ind}_{15\text{s\_mom}}$$
where:
- $\text{ind}_{1\text{m\_rev}} = -z_{\text{BB},1\text{m}} \cdot \max\!\left(0, \frac{24 - \text{ADX}_{1\text{m}}}{24}\right)$ *(fades 1m BB extremes **only** when `1m ADX < 24`)*
- $\text{ind}_{5\text{m\_trend}} = \text{DI}_{\text{norm},5\text{m}} \cdot \max\!\left(0, \frac{\text{ADX}_{5\text{m}} - 22}{25}\right) \cdot \mathbb{I}(\Delta\text{ADX}_{5\text{m}} \ge 0)$ *(follows 5m DI trend **only** when `5m ADX > 22` & rising)*
- $\text{ind}_{15\text{s\_mom}} = z_{\text{BB},15\text{s}} \cdot \max\!\left(0, \frac{\text{ADX}_{15\text{s}} - 25}{25}\right)$ *(credits high-ADX 15s settlement carry)*

Out-of-sample across all 4 purged folds, **`Model B` beats both Polymarket's Live-CLOB and `Model A` on Brier Score (`0.04474` vs. `0.04496` CLOB / `0.04513` Model A) and Log-Loss (`0.14445` vs. `0.14804` CLOB, `-35.9 bps`).**

---

### 2.6 Fees, Net Edge, Kelly Sizing & Statistical Validation Metrics

1. **Polymarket Parabolic Taker Fee & Net Edge:**  
   On 5-minute BTC markets, taker fee per share at fill price $P_{\text{ask}}$ is:
   $$\text{Fee}(P_{\text{ask}}) = 0.05 \times P_{\text{ask}} \times (1 - P_{\text{ask}})$$
   *(At `$0.50`, fee is `$0.0125`/share [`1.25¢`]; at `$0.70`, fee is `$0.0105`/share [`1.05¢`].)*  
   Expected profit per share held to settlement is simply:
   $$\text{Net Edge} = P_{\text{model}} - P_{\text{ask}} - \text{Fee}(P_{\text{ask}})$$
   We only enter when $\text{Net Edge} \ge \text{threshold}$ (`2¢` to `5¢`). Exiting early via tight stop-losses forces you to cross the bid-ask spread **twice** and pay the taker fee **twice**, turning positive-EV setups into net losers (`classic` lost `-$101.17` due to `25%` SL churn).

2. **Fractional Kelly Position Sizing:**  
   For a binary bet costing $P_{\text{ask}}$ that pays `$1.00` with probability $p$, the full Kelly bankroll fraction is:
   $$f^* = \frac{p - P_{\text{ask}}}{1 - P_{\text{ask}}}$$
   Full Kelly is too volatile for real trading; scaling by **`0.25x` (Quarter-Kelly)** capped between `$8` and `$50` (`$500` reference bankroll) maximizes compounding while keeping Max Drawdown under `-$50`.

3. **Brier Score & Deflated Sharpe Ratio (`DSR`):**
   - **Brier Score:** $\frac{1}{N}\sum (p_i - y_i)^2$, where $y_i \in \{0, 1\}$ is the actual outcome. Lower is better (`0.00` = perfection, `0.25` = blind `50%` coin flip). On actual trades taken by `BbAdxStrategy`, model Brier was **`0.1359` vs. `0.1706` for Polymarket's price** (`-347 bps` cleaner calibration).
   - **$t$-Statistic & Deflated Sharpe Ratio (`DSR`):** $t = \frac{\text{Mean PnL}}{\text{Std PnL}} \sqrt{N}$. When testing thousands of parameter combinations, a strategy with $t = 2.0$ can appear by pure luck. Bailey & López de Prado's `DSR` computes the probability that the strategy's true Sharpe is genuinely above zero *after subtracting the expected best luck-driven Sharpe across $M$ trials*. A `DSR >= 0.95` (`95%`) is the institutional standard; Study 2's Sharpe configuration achieved **`t = +5.15, DSR = 0.979` (`97.9%`)**.

---

## 3. Final Out-of-Sample Strategy Comparison (`obs = t+4s -> fill = t+5s`)

All strategies below are 100% out-of-sample across the 288 markets, profitable in **all 4/4 six-hour quarters**, and profitable under **2x spread + 2x fee stress**:

| Strategy Profile | Trades (`YES%`) | Win Rate | Net PnL (`1x` Cost) | Net PnL (`2x` Stress) | Max Drawdown | Per-Trade Sharpe / `t`-Stat | Deflated Sharpe (`DSR`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Baseline `classic` (`25%` SL)** | `65` | `40.0%` | `-$101.17` | `-$129.87` | `-$97.70` | `-0.391` / `-3.16` | `0.000` |
| **Study 1 (No Ind.) — Max PnL** | `64` (`47%`) | `70.3%` | **`+$1,013.23`** | **`+$927.54`** | `-$155.01` | `0.354` / `+2.83` | `0.555` |
| **Study 1 (No Ind.) — Max Sharpe** | `58` (`47%`) | `81.0%` | `+$528.96` | `+$485.11` | `-$59.71` | `0.506` / `+3.86` | `0.861` |
| **Study 2 (BB+ADX/DI) — Max PnL** | `74` (`45%`) | `71.6%` | **`+$966.74`** | **`+$877.47`** | `-$113.64` | `0.282` / `+2.42` | `0.363` |
| **Study 2 (BB+ADX/DI) — Max Sharpe (`$25`)** | `43` (`49%`) | **`90.7%`** | `+$529.06` | `+$491.55` | **`-$41.52`** | **`0.785` / `+5.15`** | **`0.979`** |
| **Study 2 (BB+ADX/DI) — Kelly Hybrid** | `43` (`49%`) | **`90.7%`** | **`+$799.61`** | **`+$745.93`** | **`-$48.68`** | **`0.743` / `+4.87`** | **`0.965`** |
