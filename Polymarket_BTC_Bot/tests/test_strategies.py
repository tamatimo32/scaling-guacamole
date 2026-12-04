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
