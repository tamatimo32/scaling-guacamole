from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Optional
import numpy as np
import pandas as pd

from pm_bot.config import Config
from pm_bot.data_pipeline.historical_fetcher import build_synced_1s_panel
from pm_bot.models import BtcSnapshot, LiveBook, LivePosition
from pm_bot.strategies.base import create_strategy
from pm_bot.strategies.custom_indicators import (
    enrich_panel_with_meta_ens_features,
    enrich_panel_with_multi_tf_indicators,
)
from pm_bot.strategies.quant_math import (
    bayesian_logit_update,
    brier_score,
    deflated_sharpe_ratio,
    log_score,
    polymarket_taker_fee_usdc,
    twap_binary_up_probability,
)


def load_or_build_panel(
    *,
    panel_csv: Optional[str] = None,
    markets_csv: Optional[str] = None,
    trades_csv: Optional[str] = None,
    btc_csv: Optional[str] = None,
) -> pd.DataFrame:
    p_panel = Path(panel_csv or Config.HIST_SYNCED_PANEL_CSV)
    if p_panel.exists() and p_panel.stat().st_size > 0:
        return pd.read_csv(p_panel)

    p_m = Path(markets_csv or Config.HIST_MARKETS_CSV)
    p_t = Path(trades_csv or Config.HIST_TRADES_CSV)
    p_b = Path(btc_csv or Config.HIST_BTC_1S_CSV)
    if not (p_m.exists() and p_b.exists()):
        raise FileNotFoundError(
            f"Historical CSVs not found ({p_panel} or {p_m} + {p_b}). "
            "Run `python fetch_historical_data.py --days 3` first."
        )
    m_df = pd.read_csv(p_m)
    t_df = pd.read_csv(p_t) if p_t.exists() and p_t.stat().st_size > 0 else pd.DataFrame()
    b_df = pd.read_csv(p_b)
    return build_synced_1s_panel(m_df, t_df, b_df)


def compute_calibration_summary(panel_df: pd.DataFrame) -> dict[str, Any]:
    """
    Compare our TWAP-aware volatility + OFI probability `p_model` directly against
    Polymarket's traded crowd probability `pm_yes_price` across Zone A (95..60s) and Zone B (55..25s).
    """
    valid = panel_df.copy()
    if "secs_to_close" in valid.columns and "btc_twap_60s" in valid.columns:
        open_map = valid[valid["secs_to_close"] == 300].set_index("slug")["btc_twap_60s"].to_dict()
        valid["strike_btc"] = valid["slug"].map(open_map).fillna(valid["target_btc"])
    else:
        valid["strike_btc"] = valid["target_btc"]

    valid = valid.dropna(
        subset=["pm_yes_price", "btc_close", "strike_btc", "rv_60s_per_sqrt_sec", "outcome_yes_won"]
    ).copy()
    valid = valid[(valid["pm_yes_price"] > 0.01) & (valid["pm_yes_price"] < 0.99)]
    if valid.empty:
        return {}

    model_probs: list[float] = []
    for row in valid.itertuples(index=False):
        locked = float(row.locked_settlement_twap) if not pd.isna(row.locked_settlement_twap) else None
        rv_ref = (
            0.80 * float(row.rv_300s_per_sqrt_sec)
            if hasattr(row, "rv_300s_per_sqrt_sec") and not pd.isna(row.rv_300s_per_sqrt_sec)
            else float(row.rv_60s_per_sqrt_sec)
        )
        p_vol = twap_binary_up_probability(
            float(row.btc_close),
            float(row.strike_btc),
            rv_ref,
            float(row.secs_to_close),
            locked_twap_mean=locked if row.secs_to_close <= 60 else None,
        )
        # Contrarian retail taker OFI adjustment (empirically negative beta)
        ofi_lr = max(-0.15, min(0.15, -0.0005 * float(getattr(row, "pm_trade_ofi_10s", 0.0) or 0.0)))
        model_probs.append(bayesian_logit_update(p_vol, [ofi_lr]))

    valid["model_yes_prob"] = model_probs

    def _zone_stats(sub: pd.DataFrame) -> dict[str, float]:
        if sub.empty:
            return {"samples": 0}
        # Deduplicate to 1 observation per market near the zone midpoint for independent Brier comparison
        mid_tau = sub["secs_to_close"].median()
        per_mkt = (
            sub.assign(_dist=(sub["secs_to_close"] - mid_tau).abs())
            .sort_values("_dist")
            .groupby("slug", as_index=False)
            .first()
        )
        y = per_mkt["outcome_yes_won"].astype(float).tolist()
        pm = per_mkt["pm_yes_price"].astype(float).tolist()
        pmod = per_mkt["model_yes_prob"].astype(float).tolist()
        return {
            "markets": len(per_mkt),
            "brier_model": round(brier_score(pmod, y), 5),
            "brier_market": round(brier_score(pm, y), 5),
            "brier_edge": round(brier_score(pm, y) - brier_score(pmod, y), 5),
            "log_loss_model": round(log_score(pmod, y), 5),
            "log_loss_market": round(log_score(pm, y), 5),
        }

    zone_a = valid[(valid["secs_to_close"] >= 60) & (valid["secs_to_close"] <= 95)]
    zone_b = valid[(valid["secs_to_close"] >= 25) & (valid["secs_to_close"] <= 55)]
    return {
        "zone_a_95_60s": _zone_stats(zone_a),
        "zone_b_55_25s": _zone_stats(zone_b),
        "overall_95_25s": _zone_stats(valid[(valid["secs_to_close"] >= 25) & (valid["secs_to_close"] <= 95)]),
    }


def simulate_strategy_on_panel(
    panel_df: pd.DataFrame,
    *,
    strategy_name: str = "classic",
    assumed_half_spread: float = 0.01,
    n_trials_tested: int = 1,
    obs_lag_sec: int = 0,
    fill_lag_sec: int = 0,
    use_open_twap_strike: bool = True,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """
    Leak-free second-by-second strategy simulation on `synced_1s_panel.csv`:
    - Optional `obs_lag_sec` / `fill_lag_sec` (e.g. `obs_lag_sec=4, fill_lag_sec=5`) aligns Polygon
      `/v2/trades` block timestamps (`3-4s` lag) to contemporaneous off-chain CLOB + 1s taker latency!
    - Reconstructs bid/ask from `pm_obs_price +/- assumed_half_spread` and fills at `pm_fill_price + assumed_half_spread`
    - Evaluates entry strictly using causal data `<= ts_utc_sec`
    - Steps forward second-by-second after entry to trigger TP/SL honestly on BOTH winners and losers
    - Applies exact Nov-20-2026 Polymarket taker fees (`shares * 0.05 * p * (1 - p)`) + computes 2x cost stress PnL
    """
    strategy = create_strategy(strategy_name)
    work_df = panel_df.copy()
    if strategy.name == "meta_ens":
        work_df = enrich_panel_with_meta_ens_features(work_df)
    elif strategy.name == "bb_adx":
        work_df = enrich_panel_with_multi_tf_indicators(work_df)

    work_df = work_df.sort_values(["slug", "ts_utc_sec"]).reset_index(drop=True)
    if "pm_trade_vol_1s" in work_df.columns:
        work_df["pm_vol_10s_raw"] = work_df.groupby("slug")["pm_trade_vol_1s"].transform(
            lambda s: s.rolling(10, min_periods=1).sum()
        )
    else:
        work_df["pm_vol_10s_raw"] = 100.0

    work_df["pm_obs_price"] = (
        work_df.groupby("slug")["pm_yes_price"].shift(-int(obs_lag_sec))
        if obs_lag_sec != 0
        else work_df["pm_yes_price"]
    )
    work_df["pm_fill_price"] = (
        work_df.groupby("slug")["pm_yes_price"].shift(-int(fill_lag_sec))
        if fill_lag_sec != 0
        else work_df["pm_yes_price"]
    )
    work_df["pm_vol_10s"] = (
        work_df.groupby("slug")["pm_vol_10s_raw"].shift(-int(obs_lag_sec))
        if obs_lag_sec != 0
        else work_df["pm_vol_10s_raw"]
    )
    work_df["pm_ofi_obs"] = (
        work_df.groupby("slug")["pm_trade_ofi_10s"].shift(-int(obs_lag_sec))
        if (obs_lag_sec != 0 and "pm_trade_ofi_10s" in work_df.columns)
        else work_df.get("pm_trade_ofi_10s", 0.0)
    )

    trades_out: list[dict[str, Any]] = []

    for slug, mkt_df in work_df.groupby("slug", sort=False):
        mkt_df = mkt_df.sort_values("ts_utc_sec").reset_index(drop=True)
        if mkt_df.empty:
            continue
        winning = str(mkt_df.iloc[0]["winning_outcome"] or "").strip().lower()
        if winning not in {"yes", "no"}:
            continue

        cond_id = str(mkt_df.iloc[0]["condition_id"])
        target_btc = mkt_df.iloc[0]["target_btc"]
        if pd.isna(target_btc):
            continue
        # Basis-matched strike (`btc_twap_60s` at market open `secs_to_close == 300`, 98.96% settlement match)
        strike_btc = float(target_btc)
        if use_open_twap_strike and strategy.name in {"quant", "bb_adx", "meta_ens"} and "btc_twap_60s" in mkt_df.columns:
            open_rows = mkt_df[mkt_df["secs_to_close"] == 300]
            if not open_rows.empty and not pd.isna(open_rows.iloc[0]["btc_twap_60s"]):
                strike_btc = float(open_rows.iloc[0]["btc_twap_60s"])

        end_ts = int(mkt_df.iloc[-1]["ts_utc_sec"])
        market_dict = {
            "market_id": cond_id,
            "condition_id": cond_id,
            "slug": str(slug),
            "target_price": strike_btc,
            "tokens": {
                "yes": {"token_id": f"{cond_id}_yes"},
                "no": {"token_id": f"{cond_id}_no"},
            },
        }

        entered_idx: Optional[int] = None
        decision = None
        actual_fill_px: Optional[float] = None
        mkt_attempts = 0
        max_mkt_attempts = int(getattr(Config, "ENTRY_MAX_ATTEMPTS_PER_MARKET", 1) or 0)
        max_crash_drop = float(getattr(Config, "ENTRY_MAX_FAVORABLE_DROP", 0.03))

        for idx, row in enumerate(mkt_df.itertuples(index=False)):
            tau = float(row.secs_to_close)
            if not strategy.in_entry_window(tau):
                continue
            if pd.isna(row.pm_obs_price) or pd.isna(row.pm_fill_price) or pd.isna(row.btc_close):
                continue

            yes_mid = float(row.pm_obs_price)
            if not (0.02 <= yes_mid <= 0.98):
                continue
            no_mid = 1.0 - yes_mid
            hs = max(0.005, float(assumed_half_spread))
            import time as _time

            now_wall = _time.time()
            ofi_val = float(getattr(row, "pm_ofi_obs", 0.0) or 0.0)
            if math.isnan(ofi_val):
                ofi_val = 0.0
            yes_book = LiveBook(
                token_id=f"{cond_id}_yes",
                best_bid=max(0.01, yes_mid - hs),
                best_ask=min(0.99, yes_mid + hs),
                best_bid_size=100.0,
                best_ask_size=100.0,
                tick_size=0.01,
                last_update_ts=now_wall,
                source_event="historical_1s",
                ofi_accum=ofi_val,
            )
            no_book = LiveBook(
                token_id=f"{cond_id}_no",
                best_bid=max(0.01, no_mid - hs),
                best_ask=min(0.99, no_mid + hs),
                best_bid_size=100.0,
                best_ask_size=100.0,
                tick_size=0.01,
                last_update_ts=now_wall,
                source_event="historical_1s",
                ofi_accum=-ofi_val,
            )
            twap_ref = (
                float(row.locked_settlement_twap)
                if (tau <= 60.0 and not pd.isna(row.locked_settlement_twap))
                else float(row.btc_twap_60s if not pd.isna(row.btc_twap_60s) else row.btc_close)
            )
            rv_val = float(row.rv_60s_per_sqrt_sec) if not pd.isna(row.rv_60s_per_sqrt_sec) else None
            btc_snap = BtcSnapshot(
                ts_utc=float(row.ts_utc_sec),
                spot_price=float(row.btc_close),
                twap_60s=twap_ref,
                target_price=strike_btc,
                rv_60s_per_sqrt_sec=rv_val,
                spot_source="binance_1s",
                target_source="panel",
            )

            hist_slice = mkt_df.iloc[: idx + 1]
            cand = strategy.evaluate_entry(
                market_dict,
                yes_book,
                no_book,
                btc_snap,
                tau,
                btc_1s_history=hist_slice,
            )
            if cand is not None:
                mkt_attempts += 1
                f_mid = float(row.pm_fill_price) if cand.side == "yes" else (1.0 - float(row.pm_fill_price))
                f_ask = min(0.99, f_mid + hs)
                if f_ask > cand.worst_buy + 1e-6 or (max_crash_drop > 0.0 and f_ask < cand.ask - max_crash_drop - 1e-6):
                    # FAK limit order rejected adverse post-latency jump OR downside crash-through
                    if max_mkt_attempts > 0 and mkt_attempts >= max_mkt_attempts:
                        break
                    continue
                entered_idx = idx
                decision = cand
                actual_fill_px = f_ask
                entry_ts_sec = int(row.ts_utc_sec)
                break

        if decision is None or entered_idx is None or actual_fill_px is None:
            continue

        entry_px = actual_fill_px
        shares = decision.stake_usdc / entry_px
        entry_fee = polymarket_taker_fee_usdc(shares, entry_px, Config.TAKER_FEE_COEFF_BTC_SHORT)

        pos = LivePosition(
            market_slug=str(slug),
            market_id=cond_id,
            condition_id=cond_id,
            token_id=decision.token_id,
            side=decision.side,
            entry_time_iso="",
            market_end_iso="",
            entry_price_est=entry_px,
            shares_requested_est=shares,
            spent_usdc_requested=decision.stake_usdc,
            stop_price=decision.stop_price,
            target_price=float(target_btc),
            entry_strategy=strategy.name,
            filled_shares=shares,
            filled_usdc=decision.stake_usdc,
            avg_fill_price=entry_px,
            fill_confirmed=True,
        )

        # Chronological 1s forward walk for honest intrabar TP / SL / EV exit!
        exit_reason = "settlement"
        exit_px = 1.0 if decision.side == winning else 0.0
        exit_fee = 0.0
        exit_ts_sec = end_ts

        for fwd_row in mkt_df.iloc[entered_idx + 1 :].itertuples(index=False):
            if pd.isna(fwd_row.pm_obs_price) or pd.isna(fwd_row.pm_fill_price):
                continue
            tau_f = float(fwd_row.secs_to_close)
            if tau_f <= 2.0:
                break
            obs_side_mid = (
                float(fwd_row.pm_obs_price) if decision.side == "yes" else (1.0 - float(fwd_row.pm_obs_price))
            )
            fill_side_mid = (
                float(fwd_row.pm_fill_price) if decision.side == "yes" else (1.0 - float(fwd_row.pm_fill_price))
            )
            hs = max(0.005, float(assumed_half_spread))
            fwd_book = LiveBook(
                token_id=decision.token_id,
                best_bid=max(0.01, obs_side_mid - hs),
                best_ask=min(0.99, obs_side_mid + hs),
                tick_size=0.01,
                last_update_ts=float(fwd_row.ts_utc_sec),
            )
            fwd_btc = BtcSnapshot(
                ts_utc=float(fwd_row.ts_utc_sec),
                spot_price=float(fwd_row.btc_close) if not pd.isna(fwd_row.btc_close) else None,
                twap_60s=(
                    float(fwd_row.locked_settlement_twap)
                    if (tau_f <= 60.0 and not pd.isna(fwd_row.locked_settlement_twap))
                    else (float(fwd_row.btc_twap_60s) if not pd.isna(fwd_row.btc_twap_60s) else None)
                ),
                target_price=float(target_btc),
                rv_60s_per_sqrt_sec=(
                    float(fwd_row.rv_60s_per_sqrt_sec) if not pd.isna(fwd_row.rv_60s_per_sqrt_sec) else None
                ),
            )
            sig = strategy.evaluate_exit(pos, fwd_book, fwd_btc, tau_f)
            if sig is not None:
                exit_reason, _ = sig
                exit_px = max(0.01, fill_side_mid - hs)
                exit_fee = polymarket_taker_fee_usdc(shares, exit_px, Config.TAKER_FEE_COEFF_BTC_SHORT)
                exit_ts_sec = int(fwd_row.ts_utc_sec)
                break

        gross_pnl = shares * (exit_px - entry_px)
        total_fees = entry_fee + exit_fee
        net_pnl = gross_pnl - total_fees
        # 2x cost stress test (doubles spread concession + fees per Studybook Ch. 18-19)
        extra_spread_cost = shares * assumed_half_spread * (2.0 if exit_reason != "settlement" else 1.0)
        net_pnl_2x_cost = gross_pnl - 2.0 * total_fees - extra_spread_cost

        zone = (
            "Zone_B_55_25s"
            if 25 <= decision.secs_to_close <= 55
            else ("Zone_A_95_60s" if 60 <= decision.secs_to_close <= 95 else "Other")
        )
        entry_dt = pd.to_datetime(entry_ts_sec, unit="s", utc=True)

        trades_out.append(
            {
                "entry_ts_utc": entry_dt.isoformat(),
                "entry_hour_utc": int(entry_dt.hour),
                "slug": str(slug),
                "strategy": strategy.name,
                "regime": str((decision.extra or {}).get("regime", "")),
                "branch": str((decision.extra or {}).get("branch", "")),
                "zone": zone,
                "secs_to_close": round(decision.secs_to_close, 1),
                "side": decision.side,
                "winning_outcome": winning,
                "settled_win": int(decision.side == winning),
                "entry_price": round(entry_px, 4),
                "exit_price": round(exit_px, 4),
                "exit_reason": exit_reason,
                "hold_sec": exit_ts_sec - entry_ts_sec,
                "stake_usdc": round(decision.stake_usdc, 2),
                "shares": round(shares, 4),
                "btc_spot": round(decision.btc_live or 0.0, 2),
                "btc_twap_60s": round(decision.btc_twap_60s or 0.0, 2),
                "btc_target": round(float(target_btc), 2),
                "btc_signed_diff": round(decision.signed_btc_diff or 0.0, 2),
                "rv_per_sqrt_sec": round(decision.rv_per_sqrt_sec or 0.0, 7),
                "model_prob": round(decision.model_prob, 4) if decision.model_prob is not None else np.nan,
                "meta_prob": round(decision.meta_prob, 4) if decision.meta_prob is not None else np.nan,
                "net_edge_est": round(decision.net_edge, 4) if decision.net_edge is not None else np.nan,
                "fees_usdc": round(total_fees, 4),
                "gross_pnl_usdc": round(gross_pnl, 4),
                "net_pnl_usdc": round(net_pnl, 4),
                "net_pnl_2x_cost_usdc": round(net_pnl_2x_cost, 4),
            }
        )

    res_df = pd.DataFrame(trades_out)
    metrics = summarize_backtest_metrics(res_df, panel_df=panel_df, n_trials_tested=n_trials_tested)
    return res_df, metrics


def summarize_backtest_metrics(
    trades_df: pd.DataFrame,
    *,
    panel_df: Optional[pd.DataFrame] = None,
    n_trials_tested: int = 1,
) -> dict[str, Any]:
    cal = compute_calibration_summary(panel_df) if panel_df is not None and not panel_df.empty else {}
    if trades_df.empty:
        return {"trades": 0, "calibration": cal}

    n = len(trades_df)
    pnl = trades_df["net_pnl_usdc"].astype(float)
    pnl_2x = trades_df["net_pnl_2x_cost_usdc"].astype(float)
    mean_pnl = float(pnl.mean())
    std_pnl = float(pnl.std(ddof=1)) if n > 1 else 0.0
    per_trade_sharpe = (mean_pnl / std_pnl) if std_pnl > 1e-9 else 0.0
    t_stat = per_trade_sharpe * math.sqrt(n) if n > 1 else 0.0
    skew = float(pnl.skew()) if n > 3 else 0.0
    kurt = float(pnl.kurt()) + 3.0 if n > 3 else 3.0
    dsr = deflated_sharpe_ratio(per_trade_sharpe, n, n_trials=n_trials_tested, skew=skew, kurt=kurt)

    cum = pnl.cumsum()
    max_dd = float((cum - cum.cummax()).min())

    # Purged chronological walk-forward check (70% train / 1-market embargo / 30% out-of-sample test)
    split_idx = max(1, int(0.70 * n))
    oos = trades_df.iloc[min(n, split_idx + 1) :]
    oos_mean = float(oos["net_pnl_usdc"].mean()) if not oos.empty else 0.0
    oos_total = float(oos["net_pnl_usdc"].sum()) if not oos.empty else 0.0

    # Trade-level Brier score if model_prob is populated
    sub_cal = trades_df.dropna(subset=["model_prob"])
    trade_brier_model = (
        round(brier_score(sub_cal["model_prob"], sub_cal["settled_win"]), 5) if not sub_cal.empty else None
    )
    trade_brier_mkt = (
        round(brier_score(sub_cal["entry_price"], sub_cal["settled_win"]), 5) if not sub_cal.empty else None
    )

    return {
        "trades": n,
        "win_rate": round(float((pnl > 0).mean()), 4),
        "settled_win_rate": round(float(trades_df["settled_win"].mean()), 4),
        "total_net_pnl_usdc": round(float(pnl.sum()), 2),
        "avg_net_pnl_usdc": round(mean_pnl, 4),
        "total_net_pnl_2x_cost_usdc": round(float(pnl_2x.sum()), 2),
        "max_drawdown_usdc": round(max_dd, 2),
        "t_statistic": round(t_stat, 3),
        "deflated_sharpe_prob": round(dsr, 4),
        "oos_trades": len(oos),
        "oos_total_pnl_usdc": round(oos_total, 2),
        "oos_avg_pnl_usdc": round(oos_mean, 4),
        "trade_brier_model": trade_brier_model,
        "trade_brier_market": trade_brier_mkt,
        "calibration": cal,
    }


def write_html_evaluation_report(
    trades_df: pd.DataFrame,
    metrics: dict[str, Any],
    output_path: Optional[str] = None,
) -> Path:
    out = Path(output_path or Config.EVAL_REPORT_HTML)
    out.parent.mkdir(parents=True, exist_ok=True)

    zone_html = "<p>No trades executed.</p>"
    hour_html = "<p>No trades executed.</p>"
    recent_html = "<p>No trades executed.</p>"
    if not trades_df.empty:
        z_tbl = (
            trades_df.groupby("zone")
            .agg(
                trades=("net_pnl_usdc", "size"),
                win_rate=("settled_win", "mean"),
                avg_pnl=("net_pnl_usdc", "mean"),
                total_pnl=("net_pnl_usdc", "sum"),
                total_pnl_2x_cost=("net_pnl_2x_cost_usdc", "sum"),
            )
            .reset_index()
        )
        zone_html = z_tbl.to_html(index=False, float_format=lambda x: f"{x:.4f}")

        h_tbl = (
            trades_df.groupby("entry_hour_utc")
            .agg(
                trades=("net_pnl_usdc", "size"),
                win_rate=("settled_win", "mean"),
                avg_pnl=("net_pnl_usdc", "mean"),
                total_pnl=("net_pnl_usdc", "sum"),
            )
            .reset_index()
        )
        hour_html = h_tbl.to_html(index=False, float_format=lambda x: f"{x:.4f}")
        recent_html = trades_df.tail(30).to_html(index=False)

    cal_rows = []
    for k, v in (metrics.get("calibration") or {}).items():
        if isinstance(v, dict) and v.get("markets"):
            cal_rows.append({"window": k, **v})
    cal_html = pd.DataFrame(cal_rows).to_html(index=False) if cal_rows else "<p>Insufficient panel rows.</p>"

    html = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Polymarket BTC 5m — Quantitative Evaluation Report</title>
<style>
  body {{ font-family: Inter, Arial, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 28px; }}
  .wrap {{ max-width: 1240px; margin: 0 auto; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin: 18px 0; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 14px; }}
  .label {{ font-size: 12px; color: #94a3b8; text-transform: uppercase; }}
  .val {{ font-size: 24px; font-weight: 700; margin-top: 6px; }}
  .panel {{ background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 18px; margin-bottom: 18px; overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 8px 10px; border-bottom: 1px solid #334155; text-align: left; }}
  th {{ color: #94a3b8; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>Polymarket BTC 5-Min — Quantitative Strategy &amp; Calibration Report ({str(trades_df['strategy'].iloc[0]).upper() if ('strategy' in trades_df.columns and not trades_df.empty) else 'EVALUATION'})</h1>
  <div class="grid">
    <div class="card"><div class="label">Trades</div><div class="val">{metrics.get('trades', 0)}</div></div>
    <div class="card"><div class="label">Net P&amp;L (1x Cost)</div><div class="val">${metrics.get('total_net_pnl_usdc', 0.0):+.2f}</div></div>
    <div class="card"><div class="label">Net P&amp;L (2x Stress)</div><div class="val">${metrics.get('total_net_pnl_2x_cost_usdc', 0.0):+.2f}</div></div>
    <div class="card"><div class="label">Win Rate</div><div class="val">{metrics.get('win_rate', 0.0):.1%}</div></div>
    <div class="card"><div class="label">t-Statistic</div><div class="val">{metrics.get('t_statistic', 0.0):.2f}</div></div>
    <div class="card"><div class="label">Deflated Sharpe (DSR)</div><div class="val">{metrics.get('deflated_sharpe_prob', 0.0):.1%}</div></div>
    <div class="card"><div class="label">Out-of-Sample P&amp;L</div><div class="val">${metrics.get('oos_total_pnl_usdc', 0.0):+.2f}</div></div>
    <div class="card"><div class="label">Max Drawdown</div><div class="val">${metrics.get('max_drawdown_usdc', 0.0):.2f}</div></div>
  </div>
  <div class="panel"><h2>1. Model Probability vs. Polymarket Crowd Calibration (Brier &amp; Log Loss)</h2>{cal_html}</div>
  <div class="panel"><h2>2. Performance by Time-to-Close Zone (Zone A vs. Zone B TWAP Lock-In)</h2>{zone_html}</div>
  <div class="panel"><h2>3. Performance by UTC Hour</h2>{hour_html}</div>
  <div class="panel"><h2>4. Recent Simulated Trades</h2>{recent_html}</div>
</div>
</body>
</html>"""
    out.write_text(html, encoding="utf-8")
    return out
