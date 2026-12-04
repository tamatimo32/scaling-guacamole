from __future__ import annotations

import math
from typing import Iterable, Optional


EPS = 1e-6


def clamp_prob(p: float, eps: float = EPS) -> float:
    return min(1.0 - eps, max(eps, float(p)))


def logit(p: float) -> float:
    """Log-odds transform L = ln(p / (1 - p)) mapping (0, 1) -> (-inf, +inf)."""
    pc = clamp_prob(p)
    return math.log(pc / (1.0 - pc))


def sigmoid(log_odds: float) -> float:
    """Inverse logit mapping (-inf, +inf) -> (0, 1)."""
    if log_odds >= 35.0:
        return 1.0 - EPS
    if log_odds <= -35.0:
        return EPS
    return 1.0 / (1.0 + math.exp(-log_odds))


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution Phi(x)."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_ppf(p: float) -> float:
    """Inverse standard normal CDF Phi^-1(p) via Python stdlib NormalDist."""
    from statistics import NormalDist
    return NormalDist().inv_cdf(clamp_prob(p, 1e-9))


def twap_binary_up_probability(
    spot_price: float,
    target_price: float,
    rv_per_sqrt_sec: float,
    secs_to_close: float,
    *,
    locked_twap_mean: Optional[float] = None,
    twap_window_sec: float = 60.0,
) -> float:
    """
    Volatility-scaled fair probability P(TWAP_final >= target_price) for Polymarket BTC contracts
    settling on a `twap_window_sec` (60s) Chainlink TWAP:

    - Pre-TWAP window (`secs_to_close > W`):
      Effective log-average variance from t to [T-W, T] is sigma^2 * ((tau - W) + W / 3).
    - Active TWAP lock-in (`0 < secs_to_close <= W`):
      `(W - tau)` seconds are already locked at `locked_twap_mean`, so the remaining `tau`
      seconds must average at least `K_req = (W * K - (W - tau) * S_locked) / tau`, with
      remaining average variance `sigma^2 * (tau / 3)`.
    """
    if spot_price <= 0 or target_price <= 0:
        return 0.5
    tau = max(0.0, float(secs_to_close))
    w = max(1.0, float(twap_window_sec))
    sigma = max(1e-7, float(rv_per_sqrt_sec))

    if tau <= 0.0:
        ref = locked_twap_mean if locked_twap_mean is not None else spot_price
        return 1.0 - EPS if ref >= target_price else EPS

    if tau > w or locked_twap_mean is None:
        eff_time = max(1e-3, (tau - w) + (w / 3.0)) if tau > w else max(1e-3, tau / 3.0)
        vol_term = sigma * math.sqrt(eff_time)
        d2 = (math.log(spot_price / target_price) - 0.5 * (vol_term ** 2)) / vol_term
        return clamp_prob(norm_cdf(d2))

    # Active TWAP lock-in: 0 < tau <= W
    locked_weight = w - tau
    k_req = (w * target_price - locked_weight * locked_twap_mean) / tau
    if k_req <= 0:
        return 1.0 - EPS

    eff_time = max(1e-4, tau / 3.0)
    vol_term = sigma * math.sqrt(eff_time)
    d2 = (math.log(spot_price / k_req) - 0.5 * (vol_term ** 2)) / vol_term
    return clamp_prob(norm_cdf(d2))


def bayesian_logit_update(prior_prob: float, log_likelihood_ratios: Iterable[float]) -> float:
    """
    Additive log-odds Bayesian update (Studybook Ch. 1.4, Horacle Sec. 2.2):
        logit(p_post) = logit(p_prior) + sum_k ln(LR_k)
    """
    post_logit = logit(prior_prob) + sum(float(x) for x in log_likelihood_ratios)
    return sigmoid(post_logit)


def polymarket_taker_fee_usdc(shares: float, fill_price: float, fee_coeff: float = 0.05) -> float:
    """
    Exact Polymarket taker fee formula (Nov 20, 2026 schedule):
        fee = shares * feeRate * price * (1 - price)
    where `feeRate = 0.05` on BTC 5m/15m up/down markets (max $1.25 per 100 shares at p = 0.50).
    """
    p = clamp_prob(fill_price)
    return max(0.0, float(shares) * float(fee_coeff) * p * (1.0 - p))


def logit_avellaneda_stoikov_quotes(
    mid_prob: float,
    inventory_q: float,
    gamma: float,
    sigma_logit: float,
    secs_left: float,
    kappa: float,
    *,
    boundary_eps: float = 0.01,
) -> tuple[float, float, float]:
    """
    Logit Avellaneda-Stoikov (LAS) reservation price & bounded bid/ask quotes
    (Horacle Capital Paper, Section 2.4.2, Definition 1 & Proposition 1).
    Returns `(bid_quote, reservation_prob, ask_quote)`.
    """
    L = logit(mid_prob)
    tau = max(0.0, float(secs_left))
    res_logit = L - float(inventory_q) * float(gamma) * (float(sigma_logit) ** 2) * tau
    spread_logit = float(gamma) * (float(sigma_logit) ** 2) * tau + (2.0 / float(gamma)) * math.log(
        1.0 + float(gamma) / max(1e-6, float(kappa))
    )
    r_prob = sigmoid(res_logit)
    bid_q = max(boundary_eps, min(1.0 - boundary_eps, sigmoid(res_logit - 0.5 * spread_logit)))
    ask_q = max(boundary_eps, min(1.0 - boundary_eps, sigmoid(res_logit + 0.5 * spread_logit)))
    if ask_q <= bid_q:
        ask_q = min(1.0 - boundary_eps, bid_q + 0.01)
    return bid_q, r_prob, ask_q


def brier_score(probs: Iterable[float], outcomes: Iterable[int | float]) -> float:
    """Mean squared error B = (1/N) * sum((p_i - o_i)^2); 0.0 = perfect, 0.25 = coin flip."""
    pairs = [(clamp_prob(p), float(o)) for p, o in zip(probs, outcomes)]
    if not pairs:
        return 0.25
    return sum((p - o) ** 2 for p, o in pairs) / len(pairs)


def log_score(probs: Iterable[float], outcomes: Iterable[int | float]) -> float:
    """Proper logarithmic scoring loss (lower is better; ln(2) ~ 0.6931 is coin flip)."""
    pairs = [(clamp_prob(p, 1e-6), float(o)) for p, o in zip(probs, outcomes)]
    if not pairs:
        return math.log(2.0)
    return -sum(o * math.log(p) + (1.0 - o) * math.log(1.0 - p) for p, o in pairs) / len(pairs)


def brier_tiered_kelly_fraction(
    model_prob: float,
    market_price: float,
    rolling_brier: float = 0.20,
) -> float:
    """
    Brier-Score-Tiered Kelly capital fraction (Horacle Paper, Section 3.2, Definition 2):
        f* = (p - P_m) / (1 - P_m)
        f_adj = alpha(B) * f*
    """
    pm = clamp_prob(market_price, 1e-4)
    p = clamp_prob(model_prob, 1e-4)
    if p <= pm:
        return 0.0

    full_kelly = (p - pm) / (1.0 - pm)
    b = float(rolling_brier)
    if b < 0.18:
        alpha = 0.40
    elif b < 0.22:
        alpha = 0.25
    elif b < 0.26:
        # Linear interpolation between 0.25 at B=0.22 and 0.10 at B=0.26
        alpha = 0.25 - (b - 0.22) * (0.15 / 0.04)
    else:
        alpha = 0.10

    return max(0.0, min(0.40, alpha * full_kelly))


def z_score_bet_fraction(meta_prob: float) -> float:
    """Lopez de Prado meta-label bet sizing (Studybook Ch. 18): 2 * Phi(z) - 1 for p > 0.5."""
    p = clamp_prob(meta_prob, 1e-4)
    if p <= 0.5:
        return 0.0
    z = (p - 0.5) / math.sqrt(p * (1.0 - p))
    return max(0.0, min(1.0, 2.0 * norm_cdf(z) - 1.0))


def deflated_sharpe_ratio(
    observed_sharpe: float,
    n_obs: int,
    n_trials: int = 1,
    skew: float = 0.0,
    kurt: float = 3.0,
) -> float:
    """
    Bailey & Lopez de Prado Deflated Sharpe Ratio (Studybook Ch. 19-20):
    Probability that true Sharpe exceeds the expected maximum Sharpe from `n_trials` noise tests.
    """
    if n_obs <= 2:
        return 0.0
    euler_gamma = 0.5772156649
    nt = max(1, int(n_trials))
    if nt == 1:
        sr_star = 0.0
    else:
        z1 = norm_ppf(1.0 - 1.0 / nt)
        z2 = norm_ppf(1.0 - 1.0 / (nt * math.e))
        sr_star = ((1.0 - euler_gamma) * z1 + euler_gamma * z2) / math.sqrt(max(1, n_obs - 1))

    denom_var = 1.0 - skew * observed_sharpe + ((kurt - 1.0) / 4.0) * (observed_sharpe ** 2)
    denom = math.sqrt(max(1e-9, denom_var / max(1, n_obs - 1)))
    return norm_cdf((observed_sharpe - sr_star) / denom)
