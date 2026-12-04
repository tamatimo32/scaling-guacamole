#!/usr/bin/env python3
"""
Executable #2 — Historical 1-Second Data Downloader & Live L2 Book Recorder.

Modes:
1. Default (Historical CSV Download):
   Downloads closed Polymarket BTC 5m markets (Gamma), tick-by-tick fills via
   Polymarket Data API v2 (`/v2/trades`), and free 1-second Binance BTC candles,
   saving:
     - `data/pm_markets.csv`
     - `data/pm_trades.csv`
     - `data/btc_1s_prices.csv`
     - `data/synced_1s_panel.csv` (aligned 1s UTC grid ready for math & indicators)

2. `--record-books` (Live L2 Order Book Recorder):
   Streams live Polymarket WebSocket bid/ask depth, micro-price, OFI, and BTC 1s
   reference prices to `data/live_l2_books.csv`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from dateutil import parser as dateparser
from pm_bot.config import Config
from pm_bot.data_pipeline.historical_fetcher import REGIME_DEFAULT_START_UTC, run_historical_download
from pm_bot.data_pipeline.live_book_recorder import run_live_l2_recorder


def _parse_utc(raw: str) -> datetime:
    dt = dateparser.parse(raw)
    if dt is None:
        raise SystemExit(f"Invalid date/time: {raw!r}")
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Polymarket BTC 5m Historical 1s CSV Downloader & L2 Recorder")
    p.add_argument(
        "--days",
        type=float,
        default=None,
        help="Lookback window in days (e.g. `--days 3` or `--days 13`). Defaults to post-Nov-21-2026 regime.",
    )
    p.add_argument("--start-date", type=str, default=None, help="Explicit UTC start ISO date (e.g. 2026-11-21)")
    p.add_argument("--end-date", type=str, default=None, help="Explicit UTC end ISO date (defaults to now)")
    p.add_argument("--symbol", type=str, default=Config.BTC_SYMBOL, help="Binance spot symbol (`BTCUSDC` or `BTCUSDT`)")
    p.add_argument("--no-panel", action="store_true", help="Skip building merged `synced_1s_panel.csv`")

    # Live L2 Order Book Recording mode
    p.add_argument(
        "--record-books",
        action="store_true",
        help="Record live sub-second Polymarket L2 order books + BTC reference to `data/live_l2_books.csv`",
    )
    p.add_argument("--duration-min", type=float, default=None, help="Duration in minutes for `--record-books`")
    p.add_argument("--interval-sec", type=float, default=0.5, help="Sampling interval in seconds for `--record-books`")
    return p


def main() -> int:
    args = build_parser().parse_args()

    if args.record_books:
        run_live_l2_recorder(
            duration_minutes=args.duration_min,
            sample_interval_sec=args.interval_sec,
        )
        return 0

    s_dt = _parse_utc(args.start_date) if args.start_date else None
    e_dt = _parse_utc(args.end_date) if args.end_date else None
    if s_dt is None and args.days is None:
        print(
            f"Using recommended post-regime-break start date: {REGIME_DEFAULT_START_UTC.strftime('%Y-%m-%d %H:%M UTC')} "
            "(pass `--days N` to customize)."
        )

    outputs = run_historical_download(
        start_dt=s_dt,
        end_dt=e_dt,
        days=args.days,
        btc_symbol=args.symbol,
        build_panel=not args.no_panel,
    )
    print("\n=== Historical CSV Download Complete ===")
    for name, path in outputs.items():
        print(f"  {name:<10} -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
