from __future__ import annotations

import numpy as np
import pandas as pd

from pm_bot.analytics.evaluator import simulate_strategy_on_panel
from pm_bot.config import Config
from pm_bot.utils import LIVE_CSV_HEADER, append_live_csv


def test_evaluator_honest_intrabar_stop_loss_without_lookahead(monkeypatch):
    """
    Verify that a trade whose final outcome is a WIN (`winning_outcome='yes'`) STILL triggers
    Stop-Loss honestly if the contract price crashes mid-window after entry!
    (Fixes the survivorship/look-ahead bug from old Polymarket_Backtest_BTC_5min.py).
    """
    monkeypatch.setattr(Config, "ENTRY_WINDOW_MIN_SEC", 40.0)
    monkeypatch.setattr(Config, "ENTRY_WINDOW_MAX_SEC", 60.0)
    monkeypatch.setattr(Config, "MIN_SHARE_PRICE", 0.55)
    monkeypatch.setattr(Config, "MAX_SHARE_PRICE", 0.85)
    monkeypatch.setattr(Config, "MIN_BTC_PRICE_DIFF", 20.0)
    monkeypatch.setattr(Config, "STOP_LOSS_PCT_ENABLED", True)
    monkeypatch.setattr(Config, "STOP_LOSS_PCT", 25.0)
    monkeypatch.setattr(Config, "TAKE_PROFIT_PCT_ENABLED", False)

    rows = []
    start_ts = 1764800000
    end_ts = start_ts + 300
    for ts in range(start_ts, end_ts + 1):
        tau = end_ts - ts
        # At tau=60s, YES trades at 0.70; at tau=30s it dips to 0.45 (-36% -> triggers 25% SL!),
        # then rallies at close to win (`winning_outcome = 'yes'`).
        if tau >= 45:
            pm_px = 0.70
        elif tau >= 20:
            pm_px = 0.45
        else:
            pm_px = 0.92
        rows.append(
            {
                "ts_utc_sec": ts,
                "slug": "btc-updown-5m-test",
                "condition_id": "0xcond1",
                "secs_to_close": tau,
                "target_btc": 85_000.0,
                "winning_outcome": "yes",
                "outcome_yes_won": 1,
                "btc_close": 85_035.0,
                "btc_twap_60s": 85_035.0,
                "locked_settlement_twap": 85_035.0 if tau <= 60 else np.nan,
                "rv_60s_per_sqrt_sec": 0.00015,
                "rv_300s_per_sqrt_sec": 0.00015,
                "pm_yes_price": pm_px,
                "pm_trade_vol_1s": 20.0,
                "pm_trade_ofi_10s": 5.0,
            }
        )

    panel = pd.DataFrame(rows)
    trades_df, metrics = simulate_strategy_on_panel(panel, strategy_name="classic", assumed_half_spread=0.01)
    assert len(trades_df) == 1
    assert trades_df.iloc[0]["exit_reason"] == "stop_loss_pct"
    assert trades_df.iloc[0]["net_pnl_usdc"] < 0
    assert metrics["trades"] == 1


def test_analytical_live_csv_schema(tmp_path):
    csv_file = tmp_path / "live_trades.csv"
    append_live_csv(
        {
            "mode": "DRY_RUN",
            "action": "RESOLVED",
            "strategy": "classic",
            "market_slug": "btc-updown-5m-123",
            "condition_id": "0xabc",
            "side": "yes",
            "token_id": "999",
            "secs_to_close": 0.0,
            "price": 1.0,
            "btc_spot": 85_100.0,
            "btc_twap_60s": 85_090.0,
            "btc_target": 85_000.0,
            "model_prob": 0.74,
            "pnl_usdc": 4.25,
            "status": "settled_win",
        },
        csv_path=str(csv_file),
    )
    df = pd.read_csv(csv_file)
    assert list(df.columns) == list(LIVE_CSV_HEADER)
    assert len(df) == 1
    assert df.iloc[0]["action"] == "RESOLVED"
    assert float(df.iloc[0]["pnl_usdc"]) == 4.25
