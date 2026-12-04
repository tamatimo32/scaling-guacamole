from __future__ import annotations

import csv
import time
from pathlib import Path
from typing import Optional

from pm_bot.clients.btc_price_client import BtcPriceClient
from pm_bot.clients.clob_ws import MarketWsClient
from pm_bot.clients.gamma_client import GammaClient
from pm_bot.config import Config
from pm_bot.utils import dt_to_iso, log, parse_gamma_btc_market, utc_now

L2_CSV_HEADER = (
    "ts_utc",
    "ts_epoch_ms",
    "slug",
    "condition_id",
    "secs_to_close",
    "yes_bid",
    "yes_ask",
    "yes_spread",
    "yes_bid_size",
    "yes_ask_size",
    "yes_micro_price",
    "yes_ofi",
    "no_bid",
    "no_ask",
    "no_spread",
    "no_bid_size",
    "no_ask_size",
    "btc_spot",
    "btc_twap_60s",
    "btc_target",
    "rv_60s_per_sqrt_sec",
)


def run_live_l2_recorder(
    *,
    duration_minutes: Optional[float] = None,
    sample_interval_sec: float = 0.5,
    output_csv: Optional[str] = None,
) -> Path:
    """
    Record real-time Polymarket L2 top-of-book depth, micro-price, OFI, and BTC 1s reference
    metrics to `data/live_l2_books.csv` (since Polymarket provides no free historical order books).
    """
    out_path = Path(output_csv or Config.LIVE_L2_BOOKS_CSV)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not out_path.exists() or out_path.stat().st_size == 0:
        with out_path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(L2_CSV_HEADER)

    gamma = GammaClient()
    ws = MarketWsClient()
    btc_client = BtcPriceClient()
    btc_client.start(seed_history_sec=120)
    ws.start()

    deadline = (time.time() + duration_minutes * 60.0) if duration_minutes else None
    last_discovery = 0.0
    active_markets: list[dict] = []
    rows_written = 0

    log(f"Live L2 Order Book Recorder started -> {out_path} (interval={sample_interval_sec}s)")
    try:
        with out_path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            while deadline is None or time.time() < deadline:
                now_ts = time.time()
                if (now_ts - last_discovery) >= 15.0 or not active_markets:
                    raw = gamma.get_active_btc_5m_markets()
                    active_markets = [m for m in (parse_gamma_btc_market(x) for x in raw) if m]
                    tids = []
                    for m in active_markets:
                        for side in ("yes", "no"):
                            tid = m.get("tokens", {}).get(side, {}).get("token_id")
                            if tid:
                                tids.append(tid)
                    ws.ensure_assets_subscribed(tids)
                    last_discovery = now_ts

                now_dt = utc_now()
                for m in active_markets:
                    secs_left = (m["end_time"] - now_dt).total_seconds()
                    if not (-2.0 <= secs_left <= 305.0):
                        continue
                    ytid = m.get("tokens", {}).get("yes", {}).get("token_id")
                    ntid = m.get("tokens", {}).get("no", {}).get("token_id")
                    if not ytid or not ntid:
                        continue
                    yb = ws.get_live_book(ytid)
                    nb = ws.get_live_book(ntid)
                    if yb is None and nb is None:
                        continue
                    btc = btc_client.get_market_btc_snapshot(m)
                    writer.writerow(
                        [
                            dt_to_iso(now_dt),
                            int(now_ts * 1000),
                            m["slug"],
                            m["condition_id"],
                            round(secs_left, 2),
                            yb.best_bid if yb else "",
                            yb.best_ask if yb else "",
                            round(yb.spread, 4) if (yb and yb.spread is not None) else "",
                            yb.best_bid_size if yb else "",
                            yb.best_ask_size if yb else "",
                            round(yb.micro_price, 5) if (yb and yb.micro_price is not None) else "",
                            round(yb.ofi_accum, 3) if yb else "",
                            nb.best_bid if nb else "",
                            nb.best_ask if nb else "",
                            round(nb.spread, 4) if (nb and nb.spread is not None) else "",
                            nb.best_bid_size if nb else "",
                            nb.best_ask_size if nb else "",
                            btc.spot_price or "",
                            round(btc.twap_60s, 2) if btc.twap_60s else "",
                            btc.target_price or "",
                            round(btc.rv_60s_per_sqrt_sec, 7) if btc.rv_60s_per_sqrt_sec else "",
                        ]
                    )
                    rows_written += 1
                f.flush()
                time.sleep(max(0.1, sample_interval_sec))
    except KeyboardInterrupt:
        log("Recorder stopped by user.")
    finally:
        ws.stop()
        btc_client.stop()
        log(f"Saved {rows_written:,} L2 snapshots to {out_path}")
    return out_path
