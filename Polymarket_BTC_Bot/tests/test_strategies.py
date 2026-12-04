from __future__ import annotations

import time
import pytest

from pm_bot.config import Config
from pm_bot.models import BtcSnapshot, LiveBook
from pm_bot.strategies.base import create_strategy


def test_unwanted_strategies_removed():
    with pytest.raises(ValueError):
        create_strategy("target_follow")
    with pytest.raises(ValueError):
        create_strategy("target_fade")


def test_classic_late_entry_buys_leading_side_near_close(monkeypatch):
    monkeypatch.setattr(Config, "ENTRY_WINDOW_MIN_SEC", 25.0)
    monkeypatch.setattr(Config, "ENTRY_WINDOW_MAX_SEC", 65.0)
    monkeypatch.setattr(Config, "MIN_SHARE_PRICE", 0.52)
    monkeypatch.setattr(Config, "MAX_SHARE_PRICE", 0.88)
    monkeypatch.setattr(Config, "MIN_BTC_PRICE_DIFF", 20.0)
    monkeypatch.setattr(Config, "STAKE_USDC", 10.0)

    strat = create_strategy("classic")
    now = time.time()
    market = {
        "slug": "btc-updown-5m-1764800300",
        "condition_id": "0x123",
        "tokens": {"yes": {"token_id": "t_yes"}, "no": {"token_id": "t_no"}},
    }
    yes_book = LiveBook("t_yes", best_bid=0.66, best_ask=0.68, best_bid_size=50.0, best_ask_size=50.0, last_update_ts=now)
    no_book = LiveBook("t_no", best_bid=0.32, best_ask=0.34, best_bid_size=50.0, best_ask_size=50.0, last_update_ts=now)
    btc = BtcSnapshot(
        ts_utc=now,
        spot_price=85_045.0,
        twap_60s=85_040.0,
        target_price=85_000.0,
        rv_60s_per_sqrt_sec=0.00012,
    )

    # Outside late window (120s left) -> rejected
    assert strat.evaluate_entry(market, yes_book, no_book, btc, secs_to_close=120.0) is None

    # Inside late window (45s left) -> buys leading side ("yes" @ 0.68) with passive vol telemetry attached
    dec = strat.evaluate_entry(market, yes_book, no_book, btc, secs_to_close=45.0)
    assert dec is not None
    assert dec.side == "yes"
    assert dec.ask == 0.68
    assert dec.model_prob is not None
    assert dec.est_fee_usdc > 0


def test_quant_pdf_strategy_fades_overpriced_crowd_odds(monkeypatch):
    monkeypatch.setattr(Config, "QUANT_MIN_NET_EDGE", 0.03)
    monkeypatch.setattr(Config, "QUANT_META_THRESHOLD", 0.50)

    strat = create_strategy("quant")
    now = time.time()
    market = {
        "slug": "btc-updown-5m-1764800300",
        "condition_id": "0x999",
        "tokens": {"yes": {"token_id": "t_yes"}, "no": {"token_id": "t_no"}},
    }
    # BTC barely +$5 above target with high volatility (true p_up ~ 0.52),
    # yet retail panic-bought YES up to 0.78 (meaning NO is on sale at ask=0.23 vs true p_no ~ 0.48!)
    yes_book = LiveBook("t_yes", best_bid=0.77, best_ask=0.79, best_bid_size=80.0, best_ask_size=80.0, last_update_ts=now)
    no_book = LiveBook("t_no", best_bid=0.21, best_ask=0.23, best_bid_size=80.0, best_ask_size=80.0, last_update_ts=now)
    btc = BtcSnapshot(
        ts_utc=now,
        spot_price=85_005.0,
        twap_60s=85_003.0,
        target_price=85_000.0,
        rv_60s_per_sqrt_sec=0.00035,
    )

    dec = strat.evaluate_entry(market, yes_book, no_book, btc, secs_to_close=50.0)
    assert dec is not None
    assert dec.side == "no"  # Contrarian mathematical fade against overpriced YES!
    assert dec.net_edge is not None and dec.net_edge > 0.15


def test_bb_adx_strategy_and_wilder_dmi_causal_bars(monkeypatch):
    import pandas as pd
    from pm_bot.strategies.custom_indicators import compute_wilder_dmi_and_bb_bars, evaluate_indicators

    # Contrarian OFI check: aggressive retail buying on OTHER side (ofi < 0 for our side) yields positive log-LR
    app_fade = evaluate_indicators(
        proposed_side="yes",
        secs_to_close=65.0,
        btc_spot=55_050.0,
        btc_twap_60s=55_045.0,
        btc_target=55_000.0,
        rv_per_sqrt_sec=0.00015,
        spread=0.02,
        ofi=-120.0,
        ofi_vol_10s=150.0,
    )
    assert app_fade.approved is True
    assert app_fade.log_lr_adjustment > 0.0

    # Causal Wilder DMI + Bollinger bar check (aligned on exact 60s UTC boundary 1764800040)
    ts = list(range(1764800040, 1764800040 + 60 * 35))
    closes = [55_000.0 + 1.2 * (i // 60) + (3.0 if i % 2 == 0 else -1.0) for i in range(len(ts))]
    sec_df = pd.DataFrame({"ts_utc_sec": ts, "btc_close": closes})
    bars = compute_wilder_dmi_and_bb_bars(sec_df, 60, adx_len=10, bb_len=12, prefix="tf1m_")
    assert not bars.empty
    assert bars["tf1m_adx"].dropna().iloc[-1] > 0.0
    assert bars["avail_ts"].iloc[0] == 1764800100  # Strictly after 60s bar completion

    # BbAdxStrategy end-to-end entry check in Zone A [50..95s]
    strat = create_strategy("bb_adx")
    now = time.time()
    market = {
        "slug": "btc-updown-5m-1764800300",
        "condition_id": "0x777",
        "tokens": {"yes": {"token_id": "t_yes"}, "no": {"token_id": "t_no"}},
    }
    yes_book = LiveBook("t_yes", best_bid=0.60, best_ask=0.62, best_bid_size=80.0, best_ask_size=80.0, last_update_ts=now)
    no_book = LiveBook("t_no", best_bid=0.36, best_ask=0.38, best_bid_size=80.0, best_ask_size=80.0, last_update_ts=now)
    btc = BtcSnapshot(
        ts_utc=now,
        spot_price=55_055.0,
        twap_60s=55_050.0,
        target_price=55_000.0,
        rv_60s_per_sqrt_sec=0.00012,
    )
    dec = strat.evaluate_entry(market, yes_book, no_book, btc, secs_to_close=75.0)
    assert dec is not None
    assert dec.side == "yes"
    assert dec.net_edge is not None and dec.net_edge >= 0.05

    # Verify fixed $10 stake when QUANT_USE_KELLY_SIZING is disabled (e.g. via --stake 10)
    monkeypatch.setattr(Config, "QUANT_USE_KELLY_SIZING", False)
    monkeypatch.setattr(Config, "STAKE_USDC", 10.0)
    dec_fixed = strat.evaluate_entry(market, yes_book, no_book, btc, secs_to_close=75.0)
    assert dec_fixed is not None
    assert dec_fixed.stake_usdc == 10.0
