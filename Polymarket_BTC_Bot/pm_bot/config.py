from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Optional
from dotenv import load_dotenv

BOT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = BOT_ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

# Load .env from Polymarket_BTC_Bot/.env first, then repository root .env if present
load_dotenv(BOT_ROOT / ".env")
load_dotenv(BOT_ROOT.parent / ".env")

VALID_STRATEGIES: tuple[str, ...] = ("classic", "quant", "bb_adx", "meta_ens")


def normalize_strategy_name(raw: Optional[str], default: str = "meta_ens") -> str:
    """Canonicalize `.env` or CLI strategy names while preserving unknown keys for validation."""
    key = (raw or "").strip().lower()
    if not key:
        return default
    if key in {"meta_ens", "s5", "s5_meta_ens", "meta", "ensemble"}:
        return "meta_ens"
    if key in {"bb_adx", "indicators", "dmi_bb"}:
        return "bb_adx"
    if key in {"quant", "pdf", "quant_pdf"}:
        return "quant"
    if key in {"classic", "momentum", "classic_late_entry"}:
        return "classic"
    return key


def _env_float(key: str, default: float) -> float:
    raw = os.getenv(key, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(key: str, default: int) -> int:
    raw = os.getenv(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _data_path(env_key: str, default_filename: str) -> str:
    raw = os.getenv(env_key, "").strip()
    if raw:
        p = Path(raw)
        return str(p if p.is_absolute() else (BOT_ROOT / p))
    return str(DATA_DIR / default_filename)


def _strategy_data_path(env_key: str, mode_prefix: str, strategy: str, suffix: str) -> str:
    """
    Resolve runtime output file path strictly isolated by BOTH mode (`dry_run` vs `real_live`)
    AND active strategy (`meta_ens`, `bb_adx`, `quant`, `classic`), while honoring explicit `.env`
    overrides (expanding `{strategy}` if present).
    """
    safe_strat = re.sub(r"[^a-z0-9_]+", "_", (strategy or "meta_ens").strip().lower()).strip("_") or "meta_ens"
    raw = os.getenv(env_key, "").strip()
    if raw:
        expanded = raw.replace("{strategy}", safe_strat)
        p = Path(expanded)
        return str(p if p.is_absolute() else (BOT_ROOT / p))
    return str(DATA_DIR / f"{mode_prefix}_{safe_strat}_{suffix}")


class Config:
    """Single-process configuration for Polymarket BTC 5-min trading & research."""

    # Market discovery
    MARKET_SLUG_PREFIX: str = os.getenv("MARKET_SLUG_PREFIX", "btc-updown-5m").strip()
    BTC_5M_WINDOW_SEC: int = 300

    # Active strategy controllable via `.env` (`ACTIVE_STRATEGY=meta_ens` or `ACTIVE_STRATEGY=bb_adx`, etc.)
    ACTIVE_STRATEGY: str = normalize_strategy_name(os.getenv("ACTIVE_STRATEGY"), default="meta_ens")

    # Classic end-of-market entry parameters & shared fixed stake
    ENTRY_WINDOW_MIN_SEC: float = _env_float("ENTRY_WINDOW_MIN_SEC", 25.0)
    ENTRY_WINDOW_MAX_SEC: float = _env_float("ENTRY_WINDOW_MAX_SEC", 65.0)
    ENTRY_TARGET_SEC: float = _env_float("ENTRY_TARGET_SEC", 45.0)
    MIN_SHARE_PRICE: float = _env_float("MIN_SHARE_PRICE", 0.52)
    MAX_SHARE_PRICE: float = _env_float("MAX_SHARE_PRICE", 0.88)
    RELAX_PRICE_BOUNDS: bool = _env_bool("RELAX_PRICE_BOUNDS", False)
    MIN_BTC_PRICE_DIFF: float = _env_float("MIN_BTC_PRICE_DIFF", 20.0)
    STAKE_USDC: float = _env_float("STAKE_USDC", 10.0)

    # Quantitative sizing & Study 1 (`quant`) / Study 2 (`bb_adx`) parameters
    QUANT_MIN_NET_EDGE: float = _env_float("QUANT_MIN_NET_EDGE", 0.025)
    QUANT_META_THRESHOLD: float = _env_float("QUANT_META_THRESHOLD", 0.55)
    QUANT_USE_KELLY_SIZING: bool = _env_bool("QUANT_USE_KELLY_SIZING", False)
    QUANT_BANKROLL_USDC: float = _env_float("QUANT_BANKROLL_USDC", 100.0)
    QUANT_MAX_STAKE_USDC: float = _env_float("QUANT_MAX_STAKE_USDC", 50.0)
    QUANT_ROLLING_BRIER: float = _env_float("QUANT_ROLLING_BRIER", 0.20)

    BB_ADX_MIN_SEC: float = _env_float("BB_ADX_MIN_SEC", 50.0)
    BB_ADX_MAX_SEC: float = _env_float("BB_ADX_MAX_SEC", 95.0)
    BB_ADX_MIN_PRICE: float = _env_float("BB_ADX_MIN_PRICE", 0.25)
    BB_ADX_MAX_PRICE: float = _env_float("BB_ADX_MAX_PRICE", 0.75)
    BB_ADX_MIN_NET_EDGE: float = _env_float("BB_ADX_MIN_NET_EDGE", 0.05)
    BB_ADX_MAX_SLIPPAGE: float = _env_float("BB_ADX_MAX_SLIPPAGE", 0.06)

    # Study 3 (`meta_ens` / S5: META-ENS) regime-gated ensemble parameters (7/7 purged-CV consensus)
    META_ENS_RV_GATE: float = _env_float("META_ENS_RV_GATE", 0.000115)
    META_ENS_BW_GATE_BPS: float = _env_float("META_ENS_BW_GATE_BPS", 165.0)
    META_ENS_R1_MIN_SEC: float = _env_float("META_ENS_R1_MIN_SEC", 22.0)
    META_ENS_R1_MAX_SEC: float = _env_float("META_ENS_R1_MAX_SEC", 110.0)
    META_ENS_R1_MIN_PRICE: float = _env_float("META_ENS_R1_MIN_PRICE", 0.24)
    META_ENS_R1_MAX_PRICE: float = _env_float("META_ENS_R1_MAX_PRICE", 0.49)
    META_ENS_R1_PIN_MAX_SEC: float = _env_float("META_ENS_R1_PIN_MAX_SEC", 48.0)
    META_ENS_R1_PIN_MIN_Z: float = _env_float("META_ENS_R1_PIN_MIN_Z", 0.90)
    META_ENS_R1_PIN_MAX_PRICE: float = _env_float("META_ENS_R1_PIN_MAX_PRICE", 0.54)
    META_ENS_R1_MIN_Z: float = _env_float("META_ENS_R1_MIN_Z", 0.35)
    META_ENS_R1_MIN_NET_EDGE: float = _env_float("META_ENS_R1_MIN_NET_EDGE", 0.055)
    META_ENS_TR_MIN_SEC: float = _env_float("META_ENS_TR_MIN_SEC", 45.0)
    META_ENS_TR_MAX_SEC: float = _env_float("META_ENS_TR_MAX_SEC", 95.0)
    META_ENS_TR_MIN_PRICE: float = _env_float("META_ENS_TR_MIN_PRICE", 0.28)
    META_ENS_TR_MAX_PRICE: float = _env_float("META_ENS_TR_MAX_PRICE", 0.72)
    META_ENS_TR_MIN_Z: float = _env_float("META_ENS_TR_MIN_Z", 0.55)
    META_ENS_TR_MIN_NET_EDGE: float = _env_float("META_ENS_TR_MIN_NET_EDGE", 0.050)
    META_ENS_TR_JUMP_WEIGHT: float = _env_float("META_ENS_TR_JUMP_WEIGHT", 0.30)
    META_ENS_MAX_SLIPPAGE: float = _env_float("META_ENS_MAX_SLIPPAGE", 0.04)

    # Exit & settlement timing controls
    TAKE_PROFIT_PCT_ENABLED: bool = _env_bool("TAKE_PROFIT_PCT_ENABLED", False)
    TAKE_PROFIT_PCT: float = _env_float("TAKE_PROFIT_PCT", 50.0)
    STOP_LOSS_PCT_ENABLED: bool = _env_bool("STOP_LOSS_PCT_ENABLED", True)
    STOP_LOSS_PCT: float = _env_float("STOP_LOSS_PCT", 25.0)
    PRE_CLOSE_CUT_LOSS_THRESHOLD: float = _env_float("PRE_CLOSE_CUT_LOSS_THRESHOLD", 0.50)
    PRE_CLOSE_EXIT_SEC: float = _env_float("PRE_CLOSE_EXIT_SEC", 3.0)
    RESOLUTION_GRACE_SEC: float = _env_float("RESOLUTION_GRACE_SEC", 12.0)
    MIN_EXIT_SHARES: float = 1e-6

    # Order book & execution microstructure guards
    BUY_WORST_SLIPPAGE: float = _env_float("BUY_WORST_SLIPPAGE", 0.02)
    SELL_WORST_SLIPPAGE: float = _env_float("SELL_WORST_SLIPPAGE", 0.02)
    ENTRY_MAX_FAVORABLE_DROP: float = _env_float("ENTRY_MAX_FAVORABLE_DROP", 0.03)
    MAX_SPREAD: float = _env_float("MAX_SPREAD", 0.04)
    ENTRY_DEAD_BOOK_SPREAD: float = _env_float("ENTRY_DEAD_BOOK_SPREAD", 0.50)
    ENTRY_LATE_SPREAD_WINDOW_SEC: float = _env_float("ENTRY_LATE_SPREAD_WINDOW_SEC", 60.0)
    MAX_SPREAD_LATE_ENTRY: float = _env_float("MAX_SPREAD_LATE_ENTRY", 0.06)
    ENTRY_MIN_BEST_BID_SIZE_SHARES: float = _env_float("ENTRY_MIN_BEST_BID_SIZE_SHARES", 8.0)
    ENTRY_MIN_TOP_BID_USDC: float = _env_float("ENTRY_MIN_TOP_BID_USDC", 4.0)
    ENTRY_MIN_BID_DEPTH_RATIO: float = _env_float("ENTRY_MIN_BID_DEPTH_RATIO", 0.10)
    ENTRY_MAX_REST_FALLBACK_STREAK: int = _env_int("ENTRY_MAX_REST_FALLBACK_STREAK", 10)
    ENTRY_USE_FAK: bool = _env_bool("ENTRY_USE_FAK", True)
    ENTRY_MIN_FAK_DEPTH_USDC: float = _env_float("ENTRY_MIN_FAK_DEPTH_USDC", 2.0)
    ENTRY_MAX_ATTEMPTS_PER_MARKET: int = _env_int("ENTRY_MAX_ATTEMPTS_PER_MARKET", 1)
    ENTRY_FOK_THEN_FAK: bool = _env_bool("ENTRY_FOK_THEN_FAK", False)
    CLOB_KEEPALIVE_INTERVAL_SEC: float = _env_float("CLOB_KEEPALIVE_INTERVAL_SEC", 20.0)
    EXIT_LADDER_MAX_SEC: float = _env_float("EXIT_LADDER_MAX_SEC", 1.40)
    EXIT_LADDER_TICK_STEPS: int = _env_int("EXIT_LADDER_TICK_STEPS", 1)

    # Polymarket fee model (Nov 20, 2026 schedule: 0.05 coefficient on BTC 5m/15m up/down)
    TAKER_FEE_COEFF_BTC_SHORT: float = _env_float("TAKER_FEE_COEFF_BTC_SHORT", 0.05)

    # Portfolio & risk limits
    HALT_ON_PORTFOLIO_MIN_FRACTION: bool = _env_bool("HALT_ON_PORTFOLIO_MIN_FRACTION", False)
    PORTFOLIO_MIN_FRACTION_OF_REF: float = _env_float("PORTFOLIO_MIN_FRACTION_OF_REF", 0.79)
    PORTFOLIO_HALT_CHECK_MIN_INTERVAL_SEC: float = _env_float("PORTFOLIO_HALT_CHECK_MIN_INTERVAL_SEC", 20.0)
    MAX_CONSECUTIVE_LOSSES: int = _env_int("MAX_CONSECUTIVE_LOSSES", 2)
    MAX_DAILY_LOSS_USDC: float = _env_float("MAX_DAILY_LOSS_USDC", 10.0)
    ENFORCE_RISK_LIMITS_DRY_RUN: bool = _env_bool("ENFORCE_RISK_LIMITS_DRY_RUN", False)
    BALANCE_CACHE_TTL_SEC: float = _env_float("BALANCE_CACHE_TTL_SEC", 50.0)
    RESET_DAILY_RISK_ON_START: bool = _env_bool("RESET_DAILY_RISK_ON_START", True)
    RESET_TOTAL_PNL_ON_START: bool = _env_bool("RESET_TOTAL_PNL_ON_START", False)
    MIN_BALANCE_USDC: float = _env_float("MIN_BALANCE_USDC", 5.0)
    COOLDOWN_AFTER_FAILURE_SEC: int = _env_int("COOLDOWN_AFTER_FAILURE_SEC", 2)
    COOLDOWN_AFTER_EXIT_SEC: int = _env_int("COOLDOWN_AFTER_EXIT_SEC", 10)

    # Retry & reconciliation timings
    ENTRY_API_MAX_RETRIES: int = _env_int("ENTRY_API_MAX_RETRIES", 4)
    ENTRY_API_RETRY_BASE_SEC: float = _env_float("ENTRY_API_RETRY_BASE_SEC", 0.35)
    ENTRY_API_RETRY_MAX_SEC: float = _env_float("ENTRY_API_RETRY_MAX_SEC", 4.0)
    ENTRY_POST_FILL_BALANCE_WAIT_SEC: float = _env_float("ENTRY_POST_FILL_BALANCE_WAIT_SEC", 8.0)
    ENTRY_POST_FILL_BALANCE_POLL_SEC: float = _env_float("ENTRY_POST_FILL_BALANCE_POLL_SEC", 0.35)
    EXIT_BALANCE_ALLOWANCE_MAX_RETRIES: int = _env_int("EXIT_BALANCE_ALLOWANCE_MAX_RETRIES", 5)
    EXIT_BALANCE_ALLOWANCE_RETRY_DELAY_SEC: float = _env_float("EXIT_BALANCE_ALLOWANCE_RETRY_DELAY_SEC", 0.6)
    ORDER_RECONCILE_TIMEOUT_SEC: int = _env_int("ORDER_RECONCILE_TIMEOUT_SEC", 20)

    # Loop & WebSocket timings
    POLL_SECONDS: float = _env_float("POLL_SECONDS", 1.0)
    HOT_POLL_WINDOW_SEC: float = _env_float("HOT_POLL_WINDOW_SEC", 60.0)
    HOT_POLL_SECONDS: float = _env_float("HOT_POLL_SECONDS", 0.4)
    POSITION_HOT_POLL_SEC: float = _env_float("POSITION_HOT_POLL_SEC", 0.2)
    FINAL_POLL_WINDOW_SEC: float = _env_float("FINAL_POLL_WINDOW_SEC", 30.0)
    FINAL_POLL_SECONDS: float = _env_float("FINAL_POLL_SECONDS", 0.2)
    NO_MARKETS_BACKOFF_SEC: int = _env_int("NO_MARKETS_BACKOFF_SEC", 30)
    MARKETS_LOG_INTERVAL_SEC: int = _env_int("MARKETS_LOG_INTERVAL_SEC", 15)
    REQUEST_TIMEOUT: int = _env_int("REQUEST_TIMEOUT", 20)
    WS_PING_INTERVAL_SEC: int = _env_int("WS_PING_INTERVAL_SEC", 10)
    WS_RECV_TIMEOUT_SEC: float = _env_float("WS_RECV_TIMEOUT_SEC", 45.0)
    WS_RECONNECT_INITIAL_SEC: int = 3
    WS_RECONNECT_MAX_SEC: int = 60
    WS_MAX_EXCESS_EVENT_LAG_SEC: float = _env_float("WS_MAX_EXCESS_EVENT_LAG_SEC", 1.0)
    MAX_BOOK_AGE_SEC: float = _env_float("MAX_BOOK_AGE_SEC", 2.5)
    ENTRY_MAX_BOOK_AGE_SEC: float = _env_float("ENTRY_MAX_BOOK_AGE_SEC", 2.0)
    REST_FALLBACK_MAX_AGE_SEC: float = _env_float("REST_FALLBACK_MAX_AGE_SEC", 0.50)
    MARKET_WS_STALE_BOOK_SEC: float = _env_float("MARKET_WS_STALE_BOOK_SEC", 12.0)
    MARKET_WS_STALE_RESUBSCRIBE_SEC: float = _env_float("MARKET_WS_STALE_RESUBSCRIBE_SEC", 4.0)
    MARKET_WS_MAX_STALE_RESUBS: int = _env_int("MARKET_WS_MAX_STALE_RESUBS", 3)
    BOOK_WAIT_RETRIES: int = _env_int("BOOK_WAIT_RETRIES", 8)
    BOOK_WAIT_SLEEP_SEC: float = _env_float("BOOK_WAIT_SLEEP_SEC", 0.2)
    STARTUP_CANCEL_ALL: bool = _env_bool("STARTUP_CANCEL_ALL", True)
    MAX_CONSECUTIVE_CONNECTIVITY_FAILURES: int = 8
    MAX_MAIN_LOOP_EXCEPTIONS: int = 12

    # Endpoints (Upgraded to Data API v2 + PolyBolt v2 + Binance Vision mirror)
    GAMMA_BASE: str = os.getenv("GAMMA_BASE", "https://gamma-api.polymarket.com").strip().rstrip("/")
    DATA_API_V2_BASE: str = os.getenv("POLY_DATA_API_V2_BASE", "https://data-api.polymarket.com/v2").strip().rstrip("/")
    CLOB_HOST: str = os.getenv("CLOB_HOST", "https://clob.polymarket.com").strip().rstrip("/")
    RELAYER_V2_URL: str = os.getenv("RELAYER_V2_URL", "https://relayer-v2.polymarket.com").strip().rstrip("/")
    WS_URL_MARKET: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    WS_URL_USER: str = "wss://ws-subscriptions-clob.polymarket.com/ws/user"
    WS_URL_POLYBOLT: str = "wss://ws-live-v2.polymarket.com/ws"
    BINANCE_API_BASES: tuple[str, ...] = (
        "https://data-api.binance.vision",
        "https://api.binance.com",
    )
    BINANCE_VISION_ARCHIVE_BASE: str = "https://data.binance.vision/data/spot/daily/klines"
    BTC_SYMBOL: str = os.getenv("BTC_SYMBOL", "BTCUSDC").strip().upper()
    USE_POLYBOLT_WS: bool = _env_bool("USE_POLYBOLT_WS", False)
    CHAIN_ID: int = 137

    # Credentials & 2026 Polymarket Relayer / Builder env var names
    ENV_PRIVATE_KEY: str = "POLY_PRIVATE_KEY"
    ENV_FUNDER: str = "POLY_FUNDER"
    ENV_SIGNATURE_TYPE: str = "POLY_SIGNATURE_TYPE"
    ENV_DATA_API_USER: str = "POLY_DATA_API_USER"
    ENV_RELAYER_API_KEY: str = "RELAYER_API_KEY"
    ENV_RELAYER_API_KEY_ADDRESS: str = "RELAYER_API_KEY_ADDRESS"
    ENV_BUILDER_CODE: str = "BUILDER_CODE"
    ENV_BUILDER_KEY: str = "BUILDER_KEY"
    ENV_BUILDER_SECRET: str = "BUILDER_SECRET"
    ENV_BUILDER_PASSPHRASE: str = "BUILDER_PASSPHRASE"
    POLY_WEB3_RPC_URL: str | None = os.getenv("POLY_WEB3_RPC_URL", "").strip() or None

    # Telegram notifications (auto-activates when TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID are set)
    ENV_TELEGRAM_BOT_TOKEN: str = "TELEGRAM_BOT_TOKEN"
    ENV_TELEGRAM_CHAT_ID: str = "TELEGRAM_CHAT_ID"
    ENV_TELEGRAM_THREAD_ID: str = "TELEGRAM_THREAD_ID"
    TELEGRAM_ENABLED: bool = _env_bool("TELEGRAM_ENABLED", True)
    TELEGRAM_NOTIFY_DRY_RUN: bool = _env_bool("TELEGRAM_NOTIFY_DRY_RUN", True)

    # Auto-redeem
    REDEEM_ENABLED: bool = _env_bool("REDEEM_ENABLED", True)
    REDEEM_SWEEP_ENABLED: bool = _env_bool("REDEEM_SWEEP_ENABLED", True)
    REDEEM_SWEEP_MIN_INTERVAL_SEC: float = _env_float("REDEEM_SWEEP_MIN_INTERVAL_SEC", 45.0)

    # Mode & strictly separated per-mode AND per-strategy output files
    DRY_RUN: bool = _env_bool("DRY_RUN", True)
    VERBOSE: bool = _env_bool("VERBOSE", True)
    ALLOW_SYNTHETIC_ENTRY_DRY_RUN: bool = _env_bool("ALLOW_SYNTHETIC_ENTRY_DRY_RUN", True)

    LEGACY_STATE_FILE: str = str(DATA_DIR / "live_state.json")
    STATE_FILE: str = ""
    LIVE_TRADES_CSV: str = ""
    AUDIT_JSONL: str = ""
    CONSOLE_LOG_FILE: str = ""

    @classmethod
    def bind_runtime_files(
        cls,
        dry_run: Optional[bool] = None,
        strategy: Optional[str] = None,
    ) -> None:
        """
        Bind strictly isolated state, CSV, audit, and console log paths per `(mode, strategy)`
        so `DRY_RUN` vs `LIVE` and `meta_ens` vs `bb_adx` vs `quant` vs `classic` never intermingle.
        """
        if dry_run is not None:
            cls.DRY_RUN = bool(dry_run)
        if strategy is not None:
            cls.ACTIVE_STRATEGY = normalize_strategy_name(strategy, default="meta_ens")
        else:
            cls.ACTIVE_STRATEGY = normalize_strategy_name(cls.ACTIVE_STRATEGY, default="meta_ens")

        strat = cls.ACTIVE_STRATEGY
        if cls.DRY_RUN:
            cls.STATE_FILE = _strategy_data_path("DRY_RUN_STATE_FILE", "dry_run", strat, "state.json")
            cls.LIVE_TRADES_CSV = _strategy_data_path("DRY_RUN_TRADES_CSV", "dry_run", strat, "trades.csv")
            cls.AUDIT_JSONL = _strategy_data_path("DRY_RUN_AUDIT_JSONL", "dry_run", strat, "audit.jsonl")
            cls.CONSOLE_LOG_FILE = _strategy_data_path("DRY_RUN_CONSOLE_LOG_FILE", "dry_run", strat, "console.log")
        else:
            cls.STATE_FILE = _strategy_data_path("REAL_LIVE_STATE_FILE", "real_live", strat, "state.json")
            cls.LIVE_TRADES_CSV = _strategy_data_path("REAL_LIVE_TRADES_CSV", "real_live", strat, "trades.csv")
            cls.AUDIT_JSONL = _strategy_data_path("REAL_LIVE_AUDIT_JSONL", "real_live", strat, "audit.jsonl")
            cls.CONSOLE_LOG_FILE = _strategy_data_path("REAL_LIVE_CONSOLE_LOG_FILE", "real_live", strat, "console.log")

    @classmethod
    def default_state_path(
        cls,
        dry_run: Optional[bool] = None,
        strategy: Optional[str] = None,
    ) -> str:
        is_dry = cls.DRY_RUN if dry_run is None else bool(dry_run)
        strat = normalize_strategy_name(strategy or cls.ACTIVE_STRATEGY, default="meta_ens")
        if is_dry:
            return _strategy_data_path("DRY_RUN_STATE_FILE", "dry_run", strat, "state.json")
        return _strategy_data_path("REAL_LIVE_STATE_FILE", "real_live", strat, "state.json")

    @classmethod
    def set_dry_run(cls, dry_run: bool, strategy: Optional[str] = None) -> None:
        """Switch mode (and optional strategy) and bind isolated output files."""
        cls.bind_runtime_files(dry_run=bool(dry_run), strategy=strategy)

    @classmethod
    def set_strategy(cls, strategy: str) -> None:
        """Switch active strategy and rebind strategy-isolated output files."""
        cls.bind_runtime_files(dry_run=cls.DRY_RUN, strategy=strategy)

    # Historical research CSV defaults
    HIST_MARKETS_CSV: str = _data_path("HIST_MARKETS_CSV", "pm_markets.csv")
    HIST_TRADES_CSV: str = _data_path("HIST_TRADES_CSV", "pm_trades.csv")
    HIST_BTC_1S_CSV: str = _data_path("HIST_BTC_1S_CSV", "btc_1s_prices.csv")
    HIST_SYNCED_PANEL_CSV: str = _data_path("HIST_SYNCED_PANEL_CSV", "synced_1s_panel.csv")
    LIVE_L2_BOOKS_CSV: str = _data_path("LIVE_L2_BOOKS_CSV", "live_l2_books.csv")
    EVAL_TRADES_CSV: str = _data_path("EVAL_TRADES_CSV", "evaluation_trades.csv")
    EVAL_REPORT_HTML: str = _data_path("EVAL_REPORT_HTML", "evaluation_report.html")


# Initialize default per-mode, per-strategy file bindings on module load
Config.bind_runtime_files()
