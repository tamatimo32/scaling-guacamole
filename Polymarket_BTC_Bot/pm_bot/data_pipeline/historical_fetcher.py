from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import os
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

# Fast, reliable default lookback (1 day = 288 closed 5m BTC markets = 86,400 1s candles)
# Override via `--days N` or `HIST_DEFAULT_DAYS` in `.env`.
DEFAULT_HIST_DAYS = float(os.getenv("HIST_DEFAULT_DAYS", "1.0"))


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
    raw_idx = raw.get("outcome_index") if raw.get("outcome_index") is not None else raw.get("outcomeIndex")

    if tid and tid == yes_tid:
        outcome = "yes"
    elif tid and tid == no_tid:
        outcome = "no"
    elif raw_outcome in {"yes", "up"}:
        outcome = "yes"
    elif raw_outcome in {"no", "down"}:
        outcome = "no"
    elif str(raw_idx) == "0":
        outcome = "yes"
    elif str(raw_idx) == "1":
        outcome = "no"
    else:
        return None

    yes_equiv_px = px if outcome == "yes" else (1.0 - px)
    side = str(raw.get("side") or "BUY").strip().upper()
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
    Build a strictly leak-free 1-second time-synced panel over `[start_ts, end_ts]` (`301` rows
    per 5-minute contract) joining:
      - 1s BTC spot close, 60s rolling TWAP, locked settlement TWAP (`[end_ts-60, ts]`), 60s/300s RV
      - Last observed Polymarket implied YES probability (`pm_yes_price`, forward-filled causally)
      - 1s traded volume & trailing 10s signed YES order-flow imbalance (`pm_trade_ofi_10s`)
    """
    if markets_df.empty or btc_1s_df.empty:
        return pd.DataFrame()

    btc_idx = btc_1s_df.drop_duplicates(subset=["ts_utc_sec"], keep="last").set_index("ts_utc_sec").sort_index()
    trades_by_cond: dict[str, pd.DataFrame] = {}
    if not trades_df.empty:
        for cid, grp in trades_df.groupby("condition_id"):
            trades_by_cond[str(cid)] = grp.sort_values("ts_utc_sec")

    panels: list[pd.DataFrame] = []
    for m in markets_df.itertuples(index=False):
        start_ts = int(m.start_ts)
        end_ts = int(m.end_ts)
        grid_ts = np.arange(start_ts, end_ts + 1, dtype=np.int64)

        sub = pd.DataFrame({"ts_utc_sec": grid_ts})
        sub["slug"] = m.slug
        sub["condition_id"] = m.condition_id
        sub["secs_to_close"] = end_ts - sub["ts_utc_sec"]
        sub["target_btc"] = float(m.target_btc) if not pd.isna(m.target_btc) else np.nan
        sub["winning_outcome"] = m.winning_outcome
        sub["outcome_yes_won"] = 1 if m.winning_outcome == "yes" else (0 if m.winning_outcome == "no" else np.nan)

        btc_re = btc_idx.reindex(grid_ts).ffill()
        sub["btc_close"] = btc_re["close"].to_numpy()
        sub["btc_twap_60s"] = btc_re["twap_60s"].to_numpy()
        sub["rv_60s_per_sqrt_sec"] = btc_re["rv_60s_per_sqrt_sec"].to_numpy()
        sub["rv_300s_per_sqrt_sec"] = btc_re["rv_300s_per_sqrt_sec"].to_numpy()
        for opt_col in ("rbv_300s_per_sqrt_sec", "lm_jump_15s", "lm_jump_60s", "btc_tfi_30s", "vol_z_1m"):
            if opt_col in btc_re.columns:
                sub[opt_col] = btc_re[opt_col].to_numpy()

        # Inside the final 60s (`ts >= end_ts - 60`), compute the exact partial settlement TWAP locked in so far
        in_settle = sub["ts_utc_sec"] >= (end_ts - 60)
        locked = pd.Series(np.nan, index=sub.index, dtype=float)
        if in_settle.any():
            locked.loc[in_settle] = sub.loc[in_settle, "btc_close"].expanding(min_periods=1).mean()
        sub["locked_settlement_twap"] = locked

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
    trade_workers: int = 8,
) -> dict[str, Path]:
    """
    Download Polymarket BTC 5m markets + `/v2/trades` + free 1-second Binance BTC candles,
    saving clean CSVs ready for `evaluate_strategy.py`.
    """
    now_utc = datetime.now(timezone.utc)
    e_dt = min(now_utc, (end_dt or now_utc).astimezone(timezone.utc))
    if start_dt is not None:
        s_dt = start_dt.astimezone(timezone.utc)
    else:
        lookback_days = float(days) if (days is not None and days > 0) else DEFAULT_HIST_DAYS
        s_dt = e_dt - timedelta(days=lookback_days)

    if s_dt >= e_dt:
        raise ValueError(f"start_dt ({s_dt.isoformat()}) must be strictly before end_dt ({e_dt.isoformat()}).")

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
        raise RuntimeError(
            f"No closed BTC 5m markets returned by Gamma API between {s_dt.isoformat()} and {e_dt.isoformat()}."
        )

    min_start = min(m["start_time"] for m in markets) - timedelta(seconds=6300)
    max_end = max(m["end_time"] for m in markets) + timedelta(seconds=60)
    log(
        f"[2/4] Downloading free 1-second BTC klines ({btc_client.symbol}) "
        f"over [{min_start.isoformat()} .. {max_end.isoformat()}]..."
    )
    btc_df = btc_client.fetch_1s_series(min_start, max_end)
    btc_df.to_csv(out_btc, index=False)
    log(f"  -> Saved {len(btc_df):,} 1-second BTC rows to {out_btc}")

    twap_lookup: dict[int, float] = {}
    if not btc_df.empty:
        twap_lookup = dict(zip(btc_df["ts_utc_sec"].astype(int), btc_df["twap_60s"].astype(float)))

    log("[3/4] Fetching tick-by-tick Polymarket trades via Data API (`/v2/trades`)...")

    def _pull_market(m: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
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

        winning = m["winning"]
        if winning not in {"yes", "no"} and target_btc is not None and end_ts in twap_lookup:
            winning = "yes" if twap_lookup[end_ts] >= target_btc else "no"

        m_row = {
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
            "resolution_source": m["resolution_source"],
        }
        return m_row, m_trades

    market_rows: list[dict[str, Any]] = []
    trade_rows: list[dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=max(1, trade_workers)) as pool:
        futs = [pool.submit(_pull_market, m) for m in markets]
        for fut in tqdm(as_completed(futs), total=len(futs), desc="Polymarket /v2/trades", unit="mkt"):
            m_row, m_trades = fut.result()
            market_rows.append(m_row)
            trade_rows.extend(m_trades)

    markets_df = pd.DataFrame(market_rows).sort_values("end_ts").reset_index(drop=True)
    trades_df = (
        pd.DataFrame(trade_rows).sort_values(["ts_utc_sec", "condition_id"]).reset_index(drop=True)
        if trade_rows
        else pd.DataFrame(
            columns=[
                "ts_utc_sec",
                "secs_to_close",
                "condition_id",
                "slug",
                "token_id",
                "outcome",
                "side",
                "price",
                "yes_equiv_price",
                "size_shares",
                "signed_yes_shares",
                "usdc_notional",
                "proxy_wallet",
                "tx_hash",
            ]
        )
    )
    markets_df.to_csv(out_markets, index=False)
    trades_df.to_csv(out_trades, index=False)
    log(f"  -> Saved {len(markets_df)} markets to {out_markets} and {len(trades_df):,} trades to {out_trades}")

    outputs = {"markets": out_markets, "trades": out_trades, "btc_1s": out_btc}
    if build_panel:
        log("[4/4] Building leak-free synced 1-second analytical panel...")
        panel_df = build_synced_1s_panel(markets_df, trades_df, btc_df)
        panel_df.to_csv(out_panel, index=False)
        log(f"  -> Saved {len(panel_df):,} 1-second panel rows to {out_panel}")
        outputs["panel"] = out_panel

    return outputs
