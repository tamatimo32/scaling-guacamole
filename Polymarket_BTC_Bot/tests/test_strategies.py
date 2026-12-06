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


def test_bb_adx_live_ofi_zeroed_and_l1_depth_wick_guards(monkeypatch):
    monkeypatch.setattr(Config, "QUANT_USE_KELLY_SIZING", False)
    monkeypatch.setattr(Config, "STAKE_USDC", 5.0)
    strat = create_strategy("bb_adx")
    now = time.time()
    market = {
        "slug": "btc-updown-5m-forensic",
        "condition_id": "0xfor",
        "tokens": {"yes": {"token_id": "t_yes"}, "no": {"token_id": "t_no"}},
    }

    # Forensic Loss #1 replay: live WS `ofi_accum = -242.2` + severe 57:1 ask wall (`9.98` bid sh vs `577` ask sh)
    yb_wall = LiveBook(
        "t_yes",
        best_bid=0.58,
        best_ask=0.60,
        best_bid_size=9.98,
        best_ask_size=577.0,
        last_update_ts=now,
        source_event="price_change",
        ofi_accum=-242.2,
    )
    nb_wall = LiveBook(
        "t_no",
        best_bid=0.40,
        best_ask=0.42,
        best_bid_size=250.0,
        best_ask_size=40.0,
        last_update_ts=now,
        source_event="price_change",
        ofi_accum=242.2,
    )
    btc_marginal = BtcSnapshot(
        ts_utc=now,
        spot_price=68_630.0,
        twap_60s=68_628.0,
        target_price=68_610.0,
        rv_60s_per_sqrt_sec=0.00012,
    )
    reasons_1: list[str] = []
    assert strat.evaluate_entry(market, yb_wall, nb_wall, btc_marginal, 65.0, fail_reasons=reasons_1) is None

    # Forensic Loss #2 replay A: thin L1 ghost bid (`4.98` sh / `$3.04` < 8 sh / $4.00) -> blocked!
    yb_thin = LiveBook("t_yes", best_bid=0.61, best_ask=0.62, best_bid_size=4.98, best_ask_size=20.0, last_update_ts=now)
    nb_ok = LiveBook("t_no", best_bid=0.37, best_ask=0.39, best_bid_size=60.0, best_ask_size=60.0, last_update_ts=now)
    btc_strong = BtcSnapshot(
        ts_utc=now, spot_price=68_660.0, twap_60s=68_655.0, target_price=68_610.0, rv_60s_per_sqrt_sec=0.00012
    )
    assert strat.evaluate_entry(market, yb_thin, nb_ok, btc_strong, 75.0) is None

    # Forensic Loss #2 replay B: fake spot wick above strike (`+$20.00`, `z=+0.64 < 0.85`) at `tau=90s`
    # while trailing 60s TWAP sits `-$36.42` deeply below strike -> blocked by pre-TWAP wick guard!
    yb_deep = LiveBook("t_yes", best_bid=0.60, best_ask=0.62, best_bid_size=80.0, best_ask_size=40.0, last_update_ts=now)
    btc_wick = BtcSnapshot(
        ts_utc=now,
        spot_price=68_630.00,
        twap_60s=68_573.58,
        target_price=68_610.00,
        rv_60s_per_sqrt_sec=0.00008,
    )
    reasons_wick: list[str] = []
    assert strat.evaluate_entry(market, yb_deep, nb_ok, btc_wick, 90.0, fail_reasons=reasons_wick) is None
    assert any("wick" in r for r in reasons_wick)


def test_meta_ens_strategy_regime_routing(monkeypatch):
    import pandas as pd

    monkeypatch.setattr(Config, "QUANT_USE_KELLY_SIZING", False)
    monkeypatch.setattr(Config, "STAKE_USDC", 5.0)
    strat = create_strategy("meta_ens")
    now = time.time()
    market = {
        "slug": "btc-updown-5m-meta",
        "condition_id": "0xmeta",
        "tokens": {"yes": {"token_id": "t_yes"}, "no": {"token_id": "t_no"}},
    }

    # 1. R1_flat regime (`rv=0.00008 < 0.000115`, `bw=110 < 165`):
    flat_hist = pd.DataFrame(
        [
            {
                "rv_300s_per_sqrt_sec": 0.00008,
                "rbv_300s_per_sqrt_sec": 0.000075,
                "b5m_bb_bw_bps": 110.0,
                "lm_jump_15s": 0.3,
                "lm_jump_60s": 0.4,
                "vol_z_1m": 0.1,
                "btc_tfi_30s": 0.15,
                "tf1m_adx": 14.0,
                "tf1m_bb_z": -1.4,
                "tf5m_adx": 16.0,
                "tf5m_adx_slope": -0.5,
                "tf5m_di_norm": 0.02,
                "tf15s_adx": 18.0,
                "tf15s_bb_z": 0.0,
            }
        ]
    )
    btc_flat_up = BtcSnapshot(
        ts_utc=now, spot_price=68_026.0, twap_60s=68_024.0, target_price=68_000.0, rv_60s_per_sqrt_sec=0.00008
    )

    # 1a. Overpriced $0.62 favorite in R1_flat chop is REJECTED (`ask > 0.49`)!
    yb_fav = LiveBook("t_yes", best_bid=0.60, best_ask=0.62, best_bid_size=60.0, best_ask_size=60.0, last_update_ts=now)
    nb_fav = LiveBook("t_no", best_bid=0.38, best_ask=0.40, best_bid_size=60.0, best_ask_size=60.0, last_update_ts=now)
    assert strat.evaluate_entry(market, yb_fav, nb_fav, btc_flat_up, 70.0, btc_1s_history=flat_hist) is None

    # 1b. Mispriced $0.44 underdog in R1_flat (`BTC +$26` above strike while crowd lags at 0.44) -> ACCEPTED (`r1_underdog`)!
    yb_udog = LiveBook("t_yes", best_bid=0.42, best_ask=0.44, best_bid_size=60.0, best_ask_size=60.0, last_update_ts=now)
    nb_udog = LiveBook("t_no", best_bid=0.56, best_ask=0.58, best_bid_size=60.0, best_ask_size=60.0, last_update_ts=now)
    dec_r1 = strat.evaluate_entry(market, yb_udog, nb_udog, btc_flat_up, 70.0, btc_1s_history=flat_hist)
    assert dec_r1 is not None
    assert dec_r1.side == "yes"
    assert dec_r1.stake_usdc == 5.0
    assert dec_r1.extra["regime"] == "R1_flat"
    assert dec_r1.extra["branch"] == "r1_underdog"

    # 1c. Final-48s High-Z TWAP Lock-In Pin (`tau=40s <= 48s`, `|z| >= 0.90`, `ask=0.52 <= 0.54`) -> ACCEPTED (`r1_pin`)!
    yb_pin = LiveBook("t_yes", best_bid=0.50, best_ask=0.52, best_bid_size=60.0, best_ask_size=60.0, last_update_ts=now)
    nb_pin = LiveBook("t_no", best_bid=0.48, best_ask=0.50, best_bid_size=60.0, best_ask_size=60.0, last_update_ts=now)
    dec_pin = strat.evaluate_entry(market, yb_pin, nb_pin, btc_flat_up, 40.0, btc_1s_history=flat_hist)
    assert dec_pin is not None
    assert dec_pin.extra["branch"] == "r1_pin"

    # 2. R2_trend regime (`rv=0.00015 >= 0.000115`, `bw=185`, `lm_jump_15s=+2.2`, `tfi30=+0.65`) -> routes to `tr_jbc` (`ask=0.62` allowed)!
    trend_hist = pd.DataFrame(
        [
            {
                "rv_300s_per_sqrt_sec": 0.00015,
                "rbv_300s_per_sqrt_sec": 0.00013,
                "b5m_bb_bw_bps": 185.0,
                "lm_jump_15s": 2.2,
                "lm_jump_60s": 1.6,
                "vol_z_1m": 1.1,
                "btc_tfi_30s": 0.65,
                "tf1m_adx": 28.0,
                "tf1m_bb_z": 0.8,
                "tf5m_adx": 30.0,
                "tf5m_adx_slope": 1.5,
                "tf5m_di_norm": 0.35,
                "tf15s_adx": 32.0,
                "tf15s_bb_z": 1.4,
            }
        ]
    )
    btc_trend_up = BtcSnapshot(
        ts_utc=now, spot_price=68_065.0, twap_60s=68_060.0, target_price=68_000.0, rv_60s_per_sqrt_sec=0.00015
    )
    dec_tr = strat.evaluate_entry(market, yb_fav, nb_fav, btc_trend_up, 70.0, btc_1s_history=trend_hist)
    assert dec_tr is not None
    assert dec_tr.side == "yes"
    assert dec_tr.extra["regime"] == "R2_trend"
    assert dec_tr.extra["branch"] == "tr_jbc"

