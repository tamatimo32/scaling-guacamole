from __future__ import annotations

import math
import pytest

from pm_bot.strategies.quant_math import (
    bayesian_logit_update,
    brier_score,
    brier_tiered_kelly_fraction,
    deflated_sharpe_ratio,
    logit,
    logit_avellaneda_stoikov_quotes,
    polymarket_taker_fee_usdc,
    sigmoid,
    twap_binary_up_probability,
)


def test_logit_sigmoid_roundtrip():
    for p in (0.05, 0.25, 0.50, 0.75, 0.95):
        assert math.isclose(sigmoid(logit(p)), p, rel_tol=1e-6)


def test_twap_binary_up_probability_continuity_and_lock_in():
    # At tau=60s, pre-TWAP formula and active-TWAP formula must agree smoothly
    p_pre = twap_binary_up_probability(85_020.0, 85_000.0, 0.00015, 60.001, locked_twap_mean=85_020.0)
    p_in = twap_binary_up_probability(85_020.0, 85_000.0, 0.00015, 60.0, locked_twap_mean=85_020.0)
    assert abs(p_pre - p_in) < 1e-3

    # With 15s left (45s already locked +$120 above target), Up probability must be near 1.0 even if spot dips slightly
    p_locked = twap_binary_up_probability(
        spot_price=84_990.0,
        target_price=85_000.0,
        rv_per_sqrt_sec=0.00015,
        secs_to_close=15.0,
        locked_twap_mean=85_120.0,
    )
    assert p_locked > 0.99


def test_polymarket_nov2026_btc_short_fee():
    # 100 shares at $0.50 with coeff 0.05 => $1.25 max fee
    fee_50 = polymarket_taker_fee_usdc(100.0, 0.50, fee_coeff=0.05)
    assert math.isclose(fee_50, 1.25, rel_tol=1e-6)
    # 100 shares at $0.80 => 100 * 0.05 * 0.8 * 0.2 = $0.80
    fee_80 = polymarket_taker_fee_usdc(100.0, 0.80, fee_coeff=0.05)
    assert math.isclose(fee_80, 0.80, rel_tol=1e-6)


def test_bayesian_logit_update_and_las_bounds():
    p_post = bayesian_logit_update(0.50, [math.log(2.0)])
    assert math.isclose(p_post, 2.0 / 3.0, rel_tol=1e-5)

    bid, r, ask = logit_avellaneda_stoikov_quotes(
        mid_prob=0.97, inventory_q=5.0, gamma=0.1, sigma_logit=0.05, secs_left=45.0, kappa=1.5
    )
    assert 0.01 <= bid < ask <= 0.99
    assert 0.0 < r < 1.0


def test_brier_tiered_kelly_and_dsr():
    # Model p=0.70 vs market Pm=0.50 => full kelly = 0.20 / 0.50 = 0.40
    # High precision B=0.15 => alpha=0.40 => f_adj = 0.16
    f_hi = brier_tiered_kelly_fraction(0.70, 0.50, rolling_brier=0.15)
    f_lo = brier_tiered_kelly_fraction(0.70, 0.50, rolling_brier=0.28)
    assert math.isclose(f_hi, 0.16, rel_tol=1e-5)
    assert math.isclose(f_lo, 0.04, rel_tol=1e-5)
    assert brier_tiered_kelly_fraction(0.45, 0.50, rolling_brier=0.15) == 0.0

    assert math.isclose(brier_score([0.5, 0.5], [1, 0]), 0.25, rel_tol=1e-6)
    dsr_strong = deflated_sharpe_ratio(observed_sharpe=0.35, n_obs=250, n_trials=5)
    dsr_noise = deflated_sharpe_ratio(observed_sharpe=0.02, n_obs=30, n_trials=50)
    assert dsr_strong > 0.95
    assert dsr_noise < 0.10
