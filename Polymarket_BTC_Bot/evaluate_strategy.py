#!/usr/bin/env python3
"""
Executable #3 — Offline Quantitative Strategy, Calibration & Fairness Evaluator.

Reads the CSVs created by `fetch_historical_data.py` and runs:
1. Comparative Probability Calibration (Model TWAP-N(d2)+OFI Brier & Log Score vs. Polymarket Crowd)
2. Leak-free 1-second replay of `meta_ens`, `bb_adx`, `quant`, `classic`, or `compare` (all four side-by-side)
3. 1x Cost and 2x Stress-Cost Net P&L, Purged Walk-Forward Out-of-Sample check,
   effective t-statistic, and Deflated Sharpe Ratio (DSR)
4. Saves per-strategy differentiated outputs:
   - `data/evaluation_trades_{strategy}.csv`
   - `data/evaluation_report_{strategy}.html`
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from pm_bot.analytics.evaluator import (
    load_or_build_panel,
    simulate_strategy_on_panel,
    write_html_evaluation_report,
)
from pm_bot.config import VALID_STRATEGIES, Config


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Evaluate & verify Polymarket BTC 5m strategies on historical CSVs")
    p.add_argument(
        "--strategy",
        choices=[*VALID_STRATEGIES, "compare"],
        default="compare",
        help="Strategy to evaluate (`meta_ens`, `bb_adx`, `quant`, `classic`, or `compare` for all four side-by-side)",
    )
    p.add_argument(
        "--half-spread",
        type=float,
        default=0.01,
        help="Assumed effective half-spread in USDC per share on historical trade prints (default 0.01 = 2c spread)",
    )
    p.add_argument(
        "--obs-lag-sec",
        type=int,
        default=4,
        help="Polygon /v2/trades block-timestamp lag alignment for live CLOB observation (default 4s; pass 0 for raw tape)",
    )
    p.add_argument(
        "--fill-lag-sec",
        type=int,
        default=5,
        help="Post-decision taker fill timestamp shift (default 5s = 4s Polygon block lag + 1s taker latency; pass 0 for raw tape)",
    )
    p.add_argument(
        "--trials",
        type=int,
        default=4,
        help="Number of strategy/indicator variants tested (used to penalize Deflated Sharpe Ratio)",
    )
    p.add_argument("--panel-csv", type=str, default=None, help="Path to `synced_1s_panel.csv`")
    p.add_argument("--out-csv", type=str, default=None, help="Optional custom output CSV path (single-strategy mode)")
    p.add_argument("--out-html", type=str, default=None, help="Optional custom output HTML path (single-strategy mode)")
    p.add_argument("--entry-min-sec", type=float, default=None, help="Override ENTRY_WINDOW_MIN_SEC")
    p.add_argument("--entry-max-sec", type=float, default=None, help="Override ENTRY_WINDOW_MAX_SEC")
    p.add_argument("--min-net-edge", type=float, default=None, help="Override QUANT_MIN_NET_EDGE (e.g. 0.025)")
    return p


def _print_summary(label: str, metrics: dict) -> None:
    print(f"\n==================== {label.upper()} ====================")
    for k in (
        "trades",
        "win_rate",
        "settled_win_rate",
        "total_net_pnl_usdc",
        "avg_net_pnl_usdc",
        "total_net_pnl_2x_cost_usdc",
        "max_drawdown_usdc",
        "t_statistic",
        "deflated_sharpe_prob",
        "oos_trades",
        "oos_total_pnl_usdc",
        "trade_brier_model",
        "trade_brier_market",
    ):
        if k in metrics:
            print(f"  {k:<28}: {metrics[k]}")


def main() -> int:
    args = build_parser().parse_args()
    if args.entry_min_sec is not None:
        Config.ENTRY_WINDOW_MIN_SEC = args.entry_min_sec
    if args.entry_max_sec is not None:
        Config.ENTRY_WINDOW_MAX_SEC = args.entry_max_sec
    if args.min_net_edge is not None:
        Config.QUANT_MIN_NET_EDGE = args.min_net_edge

    panel_df = load_or_build_panel(panel_csv=args.panel_csv)
    print(f"Loaded synced 1s panel: {len(panel_df):,} rows across {panel_df['slug'].nunique()} BTC 5m markets.")

    strategies = ["classic", "quant", "bb_adx", "meta_ens"] if args.strategy == "compare" else [args.strategy]
    last_metrics = None

    for strat in strategies:
        trades_df, metrics = simulate_strategy_on_panel(
            panel_df,
            strategy_name=strat,
            assumed_half_spread=args.half_spread,
            n_trials_tested=args.trials,
            obs_lag_sec=args.obs_lag_sec,
            fill_lag_sec=args.fill_lag_sec,
        )
        _print_summary(f"Strategy: {strat}", metrics)

        if args.out_csv and len(strategies) == 1:
            out_csv = Path(args.out_csv)
        else:
            out_csv = Path(Config.EVAL_TRADES_CSV).with_name(f"evaluation_trades_{strat}.csv")
        out_csv.parent.mkdir(parents=True, exist_ok=True)
        trades_df.to_csv(out_csv, index=False)

        if args.out_html and len(strategies) == 1:
            out_html_path = str(Path(args.out_html))
        else:
            out_html_path = str(Path(Config.EVAL_REPORT_HTML).with_name(f"evaluation_report_{strat}.html"))
        html_path = write_html_evaluation_report(trades_df, metrics, output_path=out_html_path)

        print(f"  Saved trade log              -> {out_csv}")
        print(f"  Saved HTML dashboard         -> {html_path}")
        last_metrics = metrics

    if last_metrics and last_metrics.get("calibration"):
        print("\n=== Probability Calibration Benchmark (TWAP-N(d2)+OFI vs. Polymarket Crowd) ===")
        print(json.dumps(last_metrics["calibration"], indent=2))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
