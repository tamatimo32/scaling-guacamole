from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
import numpy as np
import pandas as pd
from tqdm import tqdm

from pm_bot.clients.btc_price_client import BtcPriceClient
from pm_bot.clients.data_api_v2 import PolymarketDataApiV2Client
from pm_bot.clients.gamma_client import GammaClient
from pm_bot.config import Config
from pm_bot.utils import log, normalize_epoch_sec, sf

# Post-Nov-20-2026 fee & Chainlink 60s TWAP regime start
REGIME_DEFAULT_START_UTC = datetime(2026, 11, 21, 0, 0, 0, tzinfo=timezone.utc)


def normalize_trade_row(
    raw: dict[str, Any],
    market: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """Convert a Polymarket `/v2/trades` dict into a typed, outcome-aligned CSV row."""
    ts = int(
        round(
            normalize_epoch_sec(
                raw.get("timestamp")
                or raw.get("block_timestamp")
                or raw.get("match_time")
                or raw.get("created_at")
            )
        )
    )
    px = sf(raw.get("price"))
    sz = sf(raw.get("size") or raw.get("amount"), 0.0) or 0.0
    if ts <= 0 or px is None or not (0.0 < px < 1.0) or sz <= 0:
        return None

    yes_tid = str(market.get("tokens", {}).get("yes", {}).get("token_id") or "")
    no_tid = str(market.get("tokens", {}).get("no", {}).get("token_id") or "")
    tid = str(raw.get("token_id") or raw.get("asset") or raw.get("asset_id") or "")
    raw_outcome = str(raw.get("outcome") or "").strip().lower()

    if tid and tid == yes_tid:
        outcome = "yes"
    elif tid and tid == no_tid:
        outcome = "no"
    elif raw_outcome in {"yes", "up"}:
        outcome = "yes"
    elif raw_outcome in {"no", "down"}:
        outcome = "no"
    else:
        return None

    yes_equiv_px = px if outcome == "yes" else (1.0 - px)
    side = str(raw.get("side") or "BUY").strip().upper()
    # Signed YES order flow: buying YES or selling NO pushes YES up (+size); selling YES or buying NO pushes YES down (-size)
    if (outcome == "yes" and side == "BUY") or (outcome == "no" and side == "SELL"):
        signed_yes_shares = sz
    else:
        signed_yes_shares = -sz

    end_ts = int(market["end_time"].timestamp())
    return {
        "ts_utc_sec": ts,
        "secs_to_close": end_ts - ts,
        "condition_id": market["condition_id"],
        "slug": market["slug"],
        "token_id": tid,
        "outcome": outcome,
        "side": side,
        "price": round(px, 6),
        "yes_equiv_price": round(yes_equiv_px, 6),
        "size_shares": round(sz, 6),
        "signed_yes_shares": round(signed_yes_shares, 6),
        "usdc_notional": round(px * sz, 6),
        "proxy_wallet": str(raw.get("proxy_wallet") or raw.get("proxyWallet") or ""),
        "tx_hash": str(raw.get("transaction_hash") or raw.get("transactionHash") or ""),
    }


def build_synced_1s_panel(
    markets_df: pd.DataFrame,
    trades_df: pd.DataFrame,
    btc_1s_df: pd.DataFrame,
) -> pd.DataFrame:
    """
    Build a leak-free, 1-second aligned research panel across all fetched 5-minute BTC markets:
    - Exact 1s UTC integer epochs `[start_ts, end_ts]` (`secs_to_close` from 300 down to 0)
    - `btc_close`, `btc_twap_60s`, `locked_settlement_twap` (running mean from `end_ts - 60` to `t`),
      `rv_60s_per_sqrt_sec`, `rv_300s_per_sqrt_sec`
    - Causal forward-filled `pm_yes_price` (strictly `<= ts_utc_sec`, zero look-ahead)
    - Rolling 10-second Polymarket trade flow imbalance `pm_trade_ofi_10s`
    """
    if markets_df.empty or btc_1s_df.empty:
        return pd.DataFrame()

    btc_indexed = btc_1s_df.drop_duplicates(subset=["ts_utc_sec"], keep="last").set_index("ts_utc_sec").sort_index()
    trades_by_cond: dict[str, pd.DataFrame] = {}
    if not trades_df.empty:
        for cid, grp in trades_df.groupby("condition_id"):
            trades_by_cond[str(cid)] = grp.sort_values("ts_utc_sec")

    panels: list[pd.DataFrame] = []
    for m in markets_df.itertuples(index=False):
        start_ts = int(m.start_ts)
        end_ts = int(m.end_ts)
        if end_ts <= start_ts:
            continue

        grid_ts = np.arange(start_ts, end_ts + 1, dtype=np.int64)
        sub = pd.DataFrame({"ts_utc_sec": grid_ts})
        sub["slug"] = m.slug
        sub["condition_id"] = m.condition_id
        sub["secs_to_close"] = end_ts - sub["ts_utc_sec"]
        sub["target_btc"] = m.target_btc
        sub["winning_outcome"] = m.winning_outcome
        sub["outcome_yes_won"] = 1 if str(m.winning_outcome) == "yes" else (0 if str(m.winning_outcome) == "no" else np.nan)

        # Merge 1s BTC features causally
        btc_slice = btc_indexed.reindex(grid_ts).ffill()
        sub["btc_close"] = btc_slice["close"].to_numpy()
        sub["btc_twap_60s"] = btc_slice["twap_60s"].to_numpy()
        sub["rv_60s_per_sqrt_sec"] = btc_slice["rv_60s_per_sqrt_sec"].to_numpy()
        sub["rv_300s_per_sqrt_sec"] = btc_slice["rv_300s_per_sqrt_sec"].to_numpy()

        # Compute exact running locked-in settlement TWAP inside the final 60s [end_ts - 60, t]
        in_settle = sub["ts_utc_sec"] >= (end_ts - 60)
        locked = pd.Series(np.nan, index=sub.index, dtype=float)
        if in_settle.any():
            locked.loc[in_settle] = sub.loc[in_settle, "btc_close"].expanding(min_periods=1).mean()
        sub["locked_settlement_twap"] = locked

        # Merge Polymarket trades causally onto the 1s grid
        t_grp = trades_by_cond.get(str(m.condition_id))
        if t_grp is not None and not t_grp.empty:
            per_sec = (
                t_grp.groupby("ts_utc_sec")
                .agg(
                    pm_yes_last=("yes_equiv_price", "last"),
                    pm_trade_vol_shares=("size_shares", "sum"),
                    pm_signed_yes_flow=("signed_yes_shares", "sum"),
                )
            )
            aligned = per_sec.reindex(grid_ts)
            # Also seed from any pre-open trade (`ts < start_ts`) without look-ahead
            pre_open = t_grp[t_grp["ts_utc_sec"] < start_ts]
            seed_px = float(pre_open.iloc[-1]["yes_equiv_price"]) if not pre_open.empty else np.nan
            if not np.isnan(seed_px) and pd.isna(aligned.iloc[0]["pm_yes_last"]):
                aligned.iloc[0, aligned.columns.get_loc("pm_yes_last")] = seed_px

            sub["pm_yes_price"] = aligned["pm_yes_last"].ffill().to_numpy()
            sub["pm_trade_vol_1s"] = aligned["pm_trade_vol_shares"].fillna(0.0).to_numpy()
            flow_1s = aligned["pm_signed_yes_flow"].fillna(0.0)
            sub["pm_trade_ofi_10s"] = flow_1s.rolling(window=10, min_periods=1).sum().to_numpy()
        else:
            sub["pm_yes_price"] = np.nan
            sub["pm_trade_vol_1s"] = 0.0
            sub["pm_trade_ofi_10s"] = 0.0

        panels.append(sub)

    if not panels:
        return pd.DataFrame()
    return pd.concat(panels, ignore_index=True)


def run_historical_download(
    *,
    start_dt: Optional[datetime] = None,
    end_dt: Optional[datetime] = None,
    days: Optional[float] = None,
    btc_symbol: Optional[str] = None,
    build_panel: bool = True,
    markets_csv: Optional[str] = None,
    trades_csv: Optional[str] = None,
    btc_csv: Optional[str] = None,
    panel_csv: Optional[str] = None,
) -> dict[str, Path]:
    """
    Download Polymarket BTC 5m markets + `/v2/trades` + free 1-second Binance BTC candles,
    saving clean CSVs ready for `evaluate_strategy.py`.
    """
    now_utc = datetime.now(timezone.utc)
    e_dt = (end_dt or now_utc).astimezone(timezone.utc)
    if start_dt is not None:
        s_dt = start_dt.astimezone(timezone.utc)
    elif days is not None:
        s_dt = e_dt - timedelta(days=float(days))
    else:
        # Default to post-Nov-21-2026 TWAP + v2 fee regime (capped to 14d max unless specified)
        s_dt = max(REGIME_DEFAULT_START_UTC, e_dt - timedelta(days=14))

    out_markets = Path(markets_csv or Config.HIST_MARKETS_CSV)
    out_trades = Path(trades_csv or Config.HIST_TRADES_CSV)
    out_btc = Path(btc_csv or Config.HIST_BTC_1S_CSV)
    out_panel = Path(panel_csv or Config.HIST_SYNCED_PANEL_CSV)
    for p in (out_markets, out_trades, out_btc, out_panel):
        p.parent.mkdir(parents=True, exist_ok=True)

    gamma = GammaClient()
    data_api = PolymarketDataApiV2Client()
    btc_client = BtcPriceClient(symbol=btc_symbol or Config.BTC_SYMBOL)

    log(f"[1/4] Discovering closed Polymarket BTC 5m markets from {s_dt.isoformat()} to {e_dt.isoformat()}...")
    markets = gamma.get_closed_btc_5m_markets(end_after=s_dt, end_before=e_dt)
    log(f"  -> Found {len(markets)} closed BTC 5m markets.")
    if not markets:
        raise RuntimeError("No closed BTC 5m markets returned by Gamma API for the requested window.")

    # Download 1s BTC series spanning [earliest_start - 360s, latest_end + 60s]
    min_start = min(m["start_time"] for m in markets) - timedelta(seconds=360)
    max_end = max(m["end_time"] for m in markets) + timedelta(seconds=60)
    log(f"[2/4] Downloading free 1-second BTC klines ({btc_client.symbol}) over [{min_start.isoformat()} .. {max_end.isoformat()}]...")
    btc_df = btc_client.fetch_1s_series(min_start, max_end)
    btc_df.to_csv(out_btc, index=False)
    log(f"  -> Saved {len(btc_df):,} 1-second BTC rows to {out_btc}")

    # Index 1s BTC close + twap_60s to fill missing opening `target_btc` accurately
    twap_lookup: dict[int, float] = {}
    if not btc_df.empty:
        twap_lookup = dict(zip(btc_df["ts_utc_sec"].astype(int), btc_df["twap_60s"].astype(float)))

    log("[3/4] Fetching tick-by-tick Polymarket trades via Data API v2 (`/v2/trades`)...")
    market_rows: list[dict[str, Any]] = []
    trade_rows: list[dict[str, Any]] = []

    for m in tqdm(markets, desc="Polymarket /v2/trades", unit="mkt"):
        start_ts = int(m["start_time"].timestamp())
        end_ts = int(m["end_time"].timestamp())
        target_btc = m["target_price"]
        target_src = "polymarket_metadata"
        if target_btc is None and start_ts in twap_lookup:
            target_btc = round(twap_lookup[start_ts], 2)
            target_src = "btc_open_twap_60s"

        cid = m["condition_id"]
        raw_trades = data_api.fetch_market_trades(
            cid,
            min_ts_sec=start_ts - 60,
            max_ts_sec=end_ts + 5,
            taker_only=True,
        )
        m_trades = [r for r in (normalize_trade_row(rt, m) for rt in raw_trades) if r is not None]
        trade_rows.extend(m_trades)

        # Infer winner from final settlement TWAP only if Gamma metadata omitted `winning`
        winning = m["winning"]
        if winning not in {"yes", "no"} and target_btc is not None and end_ts in twap_lookup:
            winning = "yes" if twap_lookup[end_ts] >= target_btc else "no"

        market_rows.append(
            {
                "market_id": m["market_id"],
                "condition_id": cid,
                "slug": m["slug"],
                "question": m["question"],
                "start_time_utc": m["start_time"].isoformat(),
                "end_time_utc": m["end_time"].isoformat(),
                "start_ts": start_ts,
                "end_ts": end_ts,
                "yes_token_id": m.get("tokens", {}).get("yes", {}).get("token_id", ""),
                "no_token_id": m.get("tokens", {}).get("no", {}).get("token_id", ""),
                "target_btc": target_btc,
                "target_source": target_src,
                "winning_outcome": winning,
                "trade_count": len(m_trades),
                "volume_usdc": m["volume_usdc"],
                "liquidity_usdc": m["liquidity_usdc"],
                "resolution_source": m["resolution_source"],
            }
        )

    markets_df = pd.DataFrame(market_rows)
    trades_df = pd.DataFrame(trade_rows)
    markets_df.to_csv(out_markets, index=False)
    trades_df.to_csv(out_trades, index=False)
    log(f"  -> Saved {len(markets_df):,} markets to {out_markets}")
    log(f"  -> Saved {len(trades_df):,} v2 trade ticks to {out_trades}")

    outputs = {"markets": out_markets, "trades": out_trades, "btc_1s": out_btc}
    if build_panel and not btc_df.empty:
        log("[4/4] Building leak-free 1-second synced panel (`synced_1s_panel.csv`)...")
        panel_df = build_synced_1s_panel(markets_df, trades_df, btc_df)
        panel_df.to_csv(out_panel, index=False)
        log(f"  -> Saved {len(panel_df):,} synced 1s rows to {out_panel}")
        outputs["panel"] = out_panel

    return outputs
