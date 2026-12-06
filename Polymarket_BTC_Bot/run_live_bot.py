#!/usr/bin/env python3
"""
Executable #1 — Polymarket BTC 5-Min Live & Dry-Run Trading Bot.

Kept strictly separate from historical downloading and offline math scripts.
Defaults safely to DRY_RUN unless `--live` (or `DRY_RUN=false` in `.env`) is passed.
Active strategy (`meta_ens`, `bb_adx`, `quant`, `classic`) is controlled via `.env`
(`ACTIVE_STRATEGY=...`) or CLI `--strategy`, with completely isolated state, CSV,
audit, and console log files per `(mode, strategy)` pair!
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import sys

# Ensure package imports work regardless of PyCharm Working Directory
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from pm_bot.clients.btc_price_client import BtcPriceClient
from pm_bot.clients.data_api_v2 import PolymarketDataApiV2Client
from pm_bot.clients.gamma_client import GammaClient
from pm_bot.clients.telegram_notifier import TelegramNotifier
from pm_bot.clients.trader import RedeemManager, Trader, resolve_builder_code, resolve_relayer_api_key_creds
from pm_bot.config import VALID_STRATEGIES, Config, normalize_strategy_name
from pm_bot.execution.live_engine import LiveBotEngine
from pm_bot.strategies.base import create_strategy
from pm_bot.utils import log, parse_gamma_btc_market


def run_diagnostics() -> int:
    mode_lbl = "DRY_RUN" if Config.DRY_RUN else "LIVE"
    log(
        f"=== Polymarket BTC 5-Min Live Bot Diagnostics | "
        f"mode={mode_lbl} | strategy={Config.ACTIVE_STRATEGY} ==="
    )
    log(
        f"[0/3] Isolated files: state={Config.STATE_FILE} | "
        f"csv={Config.LIVE_TRADES_CSV} | log={Config.CONSOLE_LOG_FILE}"
    )
    gamma = GammaClient()
    raw = gamma.get_active_btc_5m_markets()
    parsed = [m for m in (parse_gamma_btc_market(r) for r in raw) if m]
    log(f"[1/3] Gamma active BTC 5m markets found: {len(parsed)}")
    for m in parsed[:3]:
        log(f"      slug={m['slug']} | end={m['end_time'].isoformat()} | target={m['target_price']}")

    btc = BtcPriceClient()
    spot, src = btc.get_live_spot()
    log(f"[2/3] Live BTC spot: {spot} ({src})")

    tr = Trader(require_auth=False)
    r_key, r_addr = resolve_relayer_api_key_creds(verify_remote=bool(tr.authenticated))
    b_code = resolve_builder_code()
    bal = tr.get_balance_usdc(force_refresh=True) if tr.authenticated else None
    redeem_mgr = RedeemManager(tr, PolymarketDataApiV2Client())
    log(
        f"[3/3] SDK={tr.sdk_backend} | Auth={'YES' if tr.authenticated else 'NO (read-only)'} | "
        f"Wallet={tr.funder or 'none'} ({tr.wallet_type}) | "
        f"RelayerKey={'YES (' + r_addr[:8] + '...)' if (r_key and r_addr) else 'none'} | "
        f"BuilderCode={'YES' if b_code else 'none'} | "
        f"Collateral={bal if bal is not None else 'n/a'} USD | "
        f"Redeem={redeem_mgr.status_summary()}"
    )
    return 0 if (parsed and spot) else 1


def show_status() -> int:
    mode_lbl = "DRY_RUN" if Config.DRY_RUN else "LIVE"
    p = Path(Config.STATE_FILE)
    summary = {
        "configured_mode": mode_lbl,
        "configured_strategy": Config.ACTIVE_STRATEGY,
        "files": {
            "state_file": Config.STATE_FILE,
            "trades_csv": Config.LIVE_TRADES_CSV,
            "audit_jsonl": Config.AUDIT_JSONL,
            "console_log": Config.CONSOLE_LOG_FILE,
        },
        "state_exists": p.exists(),
        "state": json.loads(p.read_text(encoding="utf-8")) if p.exists() else None,
    }
    print(json.dumps(summary, indent=2))
    return 0


def reset_halt() -> int:
    p = Path(Config.STATE_FILE)
    if p.exists():
        data = json.loads(p.read_text(encoding="utf-8"))
        data["halted"] = False
        data["halt_reason"] = ""
        data["consecutive_losses"] = 0
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        log(f"Cleared halt flag and reset consecutive_losses in {p} (strategy={Config.ACTIVE_STRATEGY})")
    else:
        log(f"No state file at {p}; nothing to reset.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Polymarket BTC 5-Min Live & Dry-Run Trading Bot")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Force safe simulated paper fills (no real orders)")
    mode.add_argument("--live", action="store_true", help="Enable REAL USDC order execution (requires .env keys)")

    p.add_argument(
        "--strategy",
        choices=list(VALID_STRATEGIES),
        default=None,
        help=(
            "Override .env ACTIVE_STRATEGY: 'meta_ens' (Study 3 S5 Regime-Gated Ensemble), "
            "'bb_adx' (Study 2 Multi-TF BB+ADX), 'quant' (Study 1 Pure Math), or 'classic'"
        ),
    )
    p.add_argument("--stake", type=float, default=None, help="Override STAKE_USDC per trade (disables Kelly sizing unless --kelly is passed)")
    p.add_argument("--kelly", action="store_true", help="Enable fractional Kelly sizing")
    p.add_argument("--no-kelly", action="store_true", help="Force fixed STAKE_USDC sizing on meta_ens / bb_adx / quant")
    p.add_argument("--entry-min-sec", type=float, default=None, help="Min seconds before close to enter (e.g. 25)")
    p.add_argument("--entry-max-sec", type=float, default=None, help="Max seconds before close to enter (e.g. 65)")
    p.add_argument("--min-price", type=float, default=None, help="Minimum share price gate (e.g. 0.52)")
    p.add_argument("--max-price", type=float, default=None, help="Maximum share price gate (e.g. 0.88)")
    p.add_argument("--min-btc-diff", type=float, default=None, help="Min |BTC_spot - BTC_target| in USD")
    p.add_argument("--stop-loss-pct", type=float, default=None, help="Stop-loss %% from entry (0 disables)")
    p.add_argument("--take-profit-pct", type=float, default=None, help="Take-profit %% from entry (0 disables)")
    p.add_argument("--duration-min", type=float, default=None, help="Optional max runtime in minutes")
    p.add_argument("--csv-out", type=str, default=None, help="Custom path for analytical trades CSV")
    p.add_argument("--quiet", action="store_true", help="Reduce routine scan log output")
    p.add_argument("--diagnose", action="store_true", help="Check Gamma + CLOB + BTC connectivity and exit")
    p.add_argument("--test-telegram", action="store_true", help="Send a test Telegram message using .env credentials and exit")
    p.add_argument("--no-telegram", action="store_true", help="Disable Telegram notifications for this run")
    p.add_argument("--status", action="store_true", help="Print current mode/strategy runtime state JSON and exit")
    p.add_argument("--reset-halt", action="store_true", help="Clear halted state for active (mode, strategy) and exit")
    return p


def main() -> int:
    args = build_parser().parse_args()

    target_dry_run = True if args.dry_run else (False if args.live else Config.DRY_RUN)
    target_strategy = normalize_strategy_name(args.strategy or Config.ACTIVE_STRATEGY)
    # Validate strategy name up front (so invalid .env ACTIVE_STRATEGY fails fast with a clear message)
    strategy = create_strategy(target_strategy)
    Config.bind_runtime_files(target_dry_run, strategy.name)

    if args.csv_out:
        Config.LIVE_TRADES_CSV = args.csv_out

    if args.status:
        return show_status()
    if args.reset_halt:
        return reset_halt()
    if args.diagnose:
        return run_diagnostics()
    if args.test_telegram:
        tg = TelegramNotifier(enabled=True)
        ok, detail = tg.send_sync(
            f"✅ Polymarket BTC Bot ({'DRY_RUN' if Config.DRY_RUN else 'LIVE'} · {Config.ACTIVE_STRATEGY}): "
            f"Telegram notification test succeeded!"
        )
        log(f"Telegram test: {'SUCCESS' if ok else 'FAILED'} ({detail})")
        return 0 if ok else 1

    if args.no_telegram:
        Config.TELEGRAM_ENABLED = False

    if args.stake is not None:
        Config.STAKE_USDC = args.stake
        if not args.kelly:
            Config.QUANT_USE_KELLY_SIZING = False
    if args.no_kelly:
        Config.QUANT_USE_KELLY_SIZING = False
    elif args.kelly:
        Config.QUANT_USE_KELLY_SIZING = True
    if args.entry_min_sec is not None:
        Config.ENTRY_WINDOW_MIN_SEC = args.entry_min_sec
    if args.entry_max_sec is not None:
        Config.ENTRY_WINDOW_MAX_SEC = args.entry_max_sec
    if args.min_price is not None:
        Config.MIN_SHARE_PRICE = args.min_price
    if args.max_price is not None:
        Config.MAX_SHARE_PRICE = args.max_price
    if args.min_btc_diff is not None:
        Config.MIN_BTC_PRICE_DIFF = args.min_btc_diff
    if args.stop_loss_pct is not None:
        Config.STOP_LOSS_PCT_ENABLED = args.stop_loss_pct > 0
        Config.STOP_LOSS_PCT = max(0.0, args.stop_loss_pct)
    if args.take_profit_pct is not None:
        Config.TAKE_PROFIT_PCT_ENABLED = args.take_profit_pct > 0
        Config.TAKE_PROFIT_PCT = max(0.0, args.take_profit_pct)
    if args.quiet:
        Config.VERBOSE = False

    engine = LiveBotEngine(strategy=strategy)

    def _sig_handler(signum, frame):
        engine.shutdown_requested = True

    signal.signal(signal.SIGINT, _sig_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _sig_handler)

    engine.run(duration_minutes=args.duration_min)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
