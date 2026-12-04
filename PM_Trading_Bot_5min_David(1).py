"""
POLYMARKET BTC 5-MIN LIVE BOT — MULTI-STRATEGY COPY (up to 10, no Telegram)
==========================================================================

Runs up to **ten** strategy configs in parallel as separate Python processes (same wallet
from `.env`). Telegram is **disabled** in this script. Each slot can be turned on or off in
`_STRATEGY_SLOTS` below defines **all trading parameters** listed in `_SLOT_ENV_KEYS` (entry window,
price band, relax bounds, stake, BTC diff, thesis, take-profit, stop-loss). Those are **not**
hard-coded in `Config` anymore: each **enabled** slot must include every `_SLOT_ENV_KEYS` entry.
Other settings (DRY_RUN, poll intervals, API hosts, redeem, …) still come from `.env` / defaults like upstream.

Trade logs, webhooks, and audit lines include the slot **label** (`PM_STRATEGY_LABEL`) so you
can see which strategy took a trade.

How to run:
- Default: starts one subprocess per **enabled** slot in `_STRATEGY_SLOTS`.
- `PM_MULTI_WORKER=1` or `PM_DUAL_WORKER=1` — one worker (set by the launcher; internal).
- `PM_MULTI_LAUNCHER=0` or `PM_DUAL_LAUNCHER=0` — single process, single `.env` strategy.

Each worker uses its own state/logs: `pm_live_state_slot_{A|B|…|J}.json`, matching CSV/audit/console files.
All strategies share one Polymarket account: balance and collateral are shared; size stakes accordingly.

If the launcher runs **multiple workers**, they attach to the **same parent stdout** (e.g. PyCharm / one terminal), so you can see **bunches** of similar lines at the same second — that is several processes, not one line duplicated. Every ``log()`` line is prefixed with ``[PM_STRATEGY_LABEL]`` when set; use ``pm_console_slot_A.log`` … ``pm_console_slot_J.log`` for clean per-strategy mirrors.

Adds (inherited from upstream):
- user websocket reconciliation for order/trade lifecycle
- exact fill state from user events instead of pure price estimates
- entry retries on transient API errors; optional FAK after FOK kill; post-entry conditional-balance wait
- exit sell retries on balance/allowance errors; CSV includes matched_shares + pnl columns
- DRY_RUN mode
- stricter startup checks
- halt on unresolved order reconciliation
- optional risk halts: portfolio fraction floor (see HALT_ON_PORTFOLIO_MIN_FRACTION); no fixed % wallet/PnL loss stop

Install:
    pip install py-clob-client requests python-dateutil python-dotenv websocket-client

    For auto-redeem (optional):
    pip install poly-web3 py-builder-relayer-client

Required env vars:
    POLY_PRIVATE_KEY=...
    POLY_FUNDER=...
    POLY_SIGNATURE_TYPE=0|1|2

Optional (auto-redeem winning shares after resolution via CTF / Builder relay):
    REDEEM_ENABLED=true
    REDEEM_SWEEP_ENABLED=true
    REDEEM_SWEEP_MIN_INTERVAL_SEC=300
    POLY_WEB3_RPC_URL=https://polygon-bor.publicnode.com
    BUILDER_KEY=...
    BUILDER_SECRET=...
    BUILDER_PASSPHRASE=...
    pip install poly-web3 py-builder-relayer-client py-builder-signing-sdk
"""

# noinspection PyBroadException,PyPep8Naming,PyMethodMayBeStatic,PyShadowingBuiltins,PyUnusedLocal

from __future__ import annotations

import csv
import http.server
import io
import json
import math
import os
import random
import signal
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, cast

import requests
import websocket
from dateutil import parser as dateparser

try:
    from websocket import WebSocketTimeoutException
except ImportError:
    WebSocketTimeoutException = getattr(websocket, "WebSocketTimeoutException", TimeoutError)
from dotenv import load_dotenv

from py_clob_client.client import ClobClient
from py_clob_client.clob_types import MarketOrderArgs, OrderType, OpenOrderParams

try:
    from py_clob_client.clob_types import TradeParams
except ImportError:
    TradeParams = None
try:
    from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
except ImportError:
    BalanceAllowanceParams = None
    AssetType = None
from py_clob_client.order_builder.constants import BUY, SELL

# Load .env from project root (parent of .venv if script lives in .venv), then cwd
_script_dir = Path(__file__).resolve().parent
_project_root = _script_dir.parent if _script_dir.name == ".venv" else _script_dir
load_dotenv(_project_root / ".env")
load_dotenv()

# ---------------------------------------------------------------------------
# Multi-strategy launcher (10 slots: A–J). Each row: (enabled, label, env_overrides).
# `label` appears in logs/alerts as [label] on entries/exits and in audit JSON as "strategy".
# `env` values are strings. **Each enabled slot must define every key in `_SLOT_ENV_KEYS`** (no in-code
# defaults for those — trading parameters for this script come only from slot dicts + launcher merge).
# Other `Config` fields (poll intervals, DRY_RUN, API hosts, …) still use `.env` / defaults as upstream.
# ---------------------------------------------------------------------------
_SLOT_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ENTRY_WINDOW_MIN_SEC",
        "ENTRY_WINDOW_MAX_SEC",
        "ENTRY_TARGET_SEC",
        "MIN_SHARE_PRICE",
        "MAX_SHARE_PRICE",
        "RELAX_PRICE_BOUNDS",
        "MIN_BTC_PRICE_DIFF",
        "TRADING_STRATEGY",
        "STAKE_USDC",
        "TAKE_PROFIT_PCT_ENABLED",
        "TAKE_PROFIT_PCT",
        "STOP_LOSS_PCT_ENABLED",
        "STOP_LOSS_PCT",
    }
)

_STRATEGY_SLOTS: list[tuple[bool, str, dict[str, str]]] = [
    (
        True,
        "momentum	FOK	62s	10%	75%	0.9	$60",
        {
            "TRADING_STRATEGY": "momentum",
            "MIN_BTC_PRICE_DIFF": "50",
            "MIN_SHARE_PRICE": "0.50",
            "MAX_SHARE_PRICE": "0.90",
            "RELAX_PRICE_BOUNDS": "false",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "10",
            "TAKE_PROFIT_PCT_ENABLED": "true",
            "TAKE_PROFIT_PCT": "75",
            "ENTRY_WINDOW_MIN_SEC": "57",
            "ENTRY_WINDOW_MAX_SEC": "67",
            "ENTRY_TARGET_SEC": "62",
        },
    ),
    (
        True,
        "momentum	FOK	30s	50%	—	0.6	$15",
        {
            "TRADING_STRATEGY": "momentum",
            "MIN_BTC_PRICE_DIFF": "12",
            "MIN_SHARE_PRICE": "0.5",
            "MAX_SHARE_PRICE": "0.6",
            "RELAX_PRICE_BOUNDS": "false",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "50",
            "TAKE_PROFIT_PCT_ENABLED": "false",
            "TAKE_PROFIT_PCT": "90",
            "ENTRY_WINDOW_MIN_SEC": "25",
            "ENTRY_WINDOW_MAX_SEC": "40",
            "ENTRY_TARGET_SEC": "30",
        },
    ),
    (
        True,
        "momentum	FOK	102s	15%	—	0.6	$15",
        {
            "TRADING_STRATEGY": "momentum",
            "MIN_BTC_PRICE_DIFF": "50",
            "MIN_SHARE_PRICE": "0.5",
            "MAX_SHARE_PRICE": "0.6",
            "RELAX_PRICE_BOUNDS": "false",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "12",
            "TAKE_PROFIT_PCT_ENABLED": "false",
            "TAKE_PROFIT_PCT": "50",
            "ENTRY_WINDOW_MIN_SEC": "97",
            "ENTRY_WINDOW_MAX_SEC": "110",
            "ENTRY_TARGET_SEC": "102",
        },
    ),
    (
        False,
        "target_follow	FOK	45s	20%	40%	0.50-0.85	$20",
        {
            "TRADING_STRATEGY": "target_follow",
            "MIN_BTC_PRICE_DIFF": "25",
            "MIN_SHARE_PRICE": "0.50",
            "MAX_SHARE_PRICE": "0.85",
            "RELAX_PRICE_BOUNDS": "false",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "20",
            "TAKE_PROFIT_PCT_ENABLED": "true",
            "TAKE_PROFIT_PCT": "40",
            "ENTRY_WINDOW_MIN_SEC": "40",
            "ENTRY_WINDOW_MAX_SEC": "52",
            "ENTRY_TARGET_SEC": "45",
        },
    ),
    (
        False,
        "target_fade	FOK	55s	25%	35%	0.45-0.80	$20",
        {
            "TRADING_STRATEGY": "target_fade",
            "MIN_BTC_PRICE_DIFF": "30",
            "MIN_SHARE_PRICE": "0.45",
            "MAX_SHARE_PRICE": "0.80",
            "RELAX_PRICE_BOUNDS": "false",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "25",
            "TAKE_PROFIT_PCT_ENABLED": "true",
            "TAKE_PROFIT_PCT": "35",
            "ENTRY_WINDOW_MIN_SEC": "48",
            "ENTRY_WINDOW_MAX_SEC": "62",
            "ENTRY_TARGET_SEC": "55",
        },
    ),
    (
        False,
        "momentum	FOK	75s	12%	60%	0.55-0.88	$25",
        {
            "TRADING_STRATEGY": "momentum",
            "MIN_BTC_PRICE_DIFF": "35",
            "MIN_SHARE_PRICE": "0.55",
            "MAX_SHARE_PRICE": "0.88",
            "RELAX_PRICE_BOUNDS": "false",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "12",
            "TAKE_PROFIT_PCT_ENABLED": "true",
            "TAKE_PROFIT_PCT": "60",
            "ENTRY_WINDOW_MIN_SEC": "68",
            "ENTRY_WINDOW_MAX_SEC": "82",
            "ENTRY_TARGET_SEC": "75",
        },
    ),
    (
        False,
        "momentum	FOK	15s	40%	—	0.52-0.72	$10",
        {
            "TRADING_STRATEGY": "momentum",
            "MIN_BTC_PRICE_DIFF": "8",
            "MIN_SHARE_PRICE": "0.52",
            "MAX_SHARE_PRICE": "0.72",
            "RELAX_PRICE_BOUNDS": "false",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "40",
            "TAKE_PROFIT_PCT_ENABLED": "false",
            "TAKE_PROFIT_PCT": "80",
            "ENTRY_WINDOW_MIN_SEC": "10",
            "ENTRY_WINDOW_MAX_SEC": "22",
            "ENTRY_TARGET_SEC": "15",
        },
    ),
    (
        False,
        "momentum	FOK	120s	18%	55%	0.48-0.82	$30",
        {
            "TRADING_STRATEGY": "momentum",
            "MIN_BTC_PRICE_DIFF": "40",
            "MIN_SHARE_PRICE": "0.48",
            "MAX_SHARE_PRICE": "0.82",
            "RELAX_PRICE_BOUNDS": "false",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "18",
            "TAKE_PROFIT_PCT_ENABLED": "true",
            "TAKE_PROFIT_PCT": "55",
            "ENTRY_WINDOW_MIN_SEC": "112",
            "ENTRY_WINDOW_MAX_SEC": "128",
            "ENTRY_TARGET_SEC": "120",
        },
    ),
    (
        False,
        "target_follow	FOK	35s	30%	45%	0.40-0.78	$15",
        {
            "TRADING_STRATEGY": "target_follow",
            "MIN_BTC_PRICE_DIFF": "18",
            "MIN_SHARE_PRICE": "0.40",
            "MAX_SHARE_PRICE": "0.78",
            "RELAX_PRICE_BOUNDS": "true",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "30",
            "TAKE_PROFIT_PCT_ENABLED": "true",
            "TAKE_PROFIT_PCT": "45",
            "ENTRY_WINDOW_MIN_SEC": "28",
            "ENTRY_WINDOW_MAX_SEC": "42",
            "ENTRY_TARGET_SEC": "35",
        },
    ),
    (
        False,
        "target_fade	FOK	90s	15%	—	0.50-0.75	$18",
        {
            "TRADING_STRATEGY": "target_fade",
            "MIN_BTC_PRICE_DIFF": "45",
            "MIN_SHARE_PRICE": "0.50",
            "MAX_SHARE_PRICE": "0.75",
            "RELAX_PRICE_BOUNDS": "false",
            "STAKE_USDC": "1",
            "STOP_LOSS_PCT_ENABLED": "true",
            "STOP_LOSS_PCT": "15",
            "TAKE_PROFIT_PCT_ENABLED": "false",
            "TAKE_PROFIT_PCT": "50",
            "ENTRY_WINDOW_MIN_SEC": "82",
            "ENTRY_WINDOW_MAX_SEC": "98",
            "ENTRY_TARGET_SEC": "90",
        },
    ),
]
def _first_enabled_slot() -> tuple[str, dict[str, str]]:
    for enabled, label, d in _STRATEGY_SLOTS:
        if enabled:
            return label, d
    raise RuntimeError(
        "No enabled strategy in _STRATEGY_SLOTS (at least one row must have enabled=True) "
        "so trading parameters can be loaded."
    )


def _validate_enabled_strategy_slots() -> None:
    for enabled, label, d in _STRATEGY_SLOTS:
        if not enabled:
            continue
        missing = sorted(_SLOT_ENV_KEYS - d.keys())
        if missing:
            raise RuntimeError(
                f"Enabled slot {label!r} is missing required keys {missing}. "
                f"Add them to its env dict (required set = _SLOT_ENV_KEYS)."
            )


_validate_enabled_strategy_slots()


def _trading_process_mode() -> str:
    if os.getenv("PM_MULTI_WORKER", "").strip().lower() in ("1", "true", "yes"):
        return "worker"
    if os.getenv("PM_DUAL_WORKER", "").strip().lower() in ("1", "true", "yes"):
        return "worker"
    single = os.getenv("PM_MULTI_LAUNCHER", os.getenv("PM_DUAL_LAUNCHER", "1")).strip().lower()
    if single in ("0", "false", "off", "single"):
        return "single"
    return "launcher_parent"


_config_slot_env_backup: dict[str, str | None] = {}


def _push_first_slot_env_for_config_class() -> None:
    """Temporarily set os.environ for slot-driven keys so `class Config` can read them."""
    global _config_slot_env_backup
    _config_slot_env_backup = {}
    mode = _trading_process_mode()
    if mode == "worker":
        for k in _SLOT_ENV_KEYS:
            if not os.getenv(k, "").strip():
                raise RuntimeError(
                    f"Worker process is missing {k!r} in environment. "
                    "The multi launcher should set every _SLOT_ENV_KEYS entry from _STRATEGY_SLOTS."
                )
        return
    label, d = _first_enabled_slot()
    if mode == "launcher_parent":
        for k in _SLOT_ENV_KEYS:
            _config_slot_env_backup[k] = os.environ.get(k)
            os.environ[k] = str(d[k])
        return
    # single-process: keep merged env for the whole run
    for k in _SLOT_ENV_KEYS:
        os.environ[k] = str(d[k])
    os.environ["PM_STRATEGY_LABEL"] = str(label)


def _restore_slot_env_after_config_class() -> None:
    """Undo temporary os.environ changes on the launcher parent so child Popen(env=...) stays clean."""
    if _trading_process_mode() != "launcher_parent":
        return
    for k, old in _config_slot_env_backup.items():
        if old is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = old
    _config_slot_env_backup.clear()


_push_first_slot_env_for_config_class()

# ============================================================
# CONFIG
# ============================================================

def _env_float(key: str, default: float) -> float:
    v = os.getenv(key)
    if v is None or v.strip() == "":
        return default
    try:
        return float(v.strip())
    except ValueError:
        return default

def _env_int(key: str, default: int) -> int:
    v = os.getenv(key)
    if v is None or v.strip() == "":
        return default
    try:
        return int(v.strip())
    except ValueError:
        return default

def _env_bool(key: str, default: bool) -> bool:
    v = os.getenv(key, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes")


def _cfg_int(name: str) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        raise RuntimeError(
            f"Missing or empty {name!r} in environment. "
            "Each enabled row in _STRATEGY_SLOTS must set every key in _SLOT_ENV_KEYS."
        )
    try:
        return int(float(str(raw).strip()))
    except ValueError as e:
        raise RuntimeError(f"Invalid integer for {name!r}: {raw!r}") from e


def _cfg_float(name: str) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        raise RuntimeError(
            f"Missing or empty {name!r} in environment. "
            "Each enabled row in _STRATEGY_SLOTS must set every key in _SLOT_ENV_KEYS."
        )
    try:
        return float(str(raw).strip())
    except ValueError as e:
        raise RuntimeError(f"Invalid float for {name!r}: {raw!r}") from e


def _cfg_bool(name: str) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        raise RuntimeError(f"Missing or empty {name!r} in environment (use true/false).")
    return raw in ("1", "true", "yes")


def _cfg_trading_strategy() -> str:
    raw = os.getenv("TRADING_STRATEGY", "").strip().lower()
    if not raw:
        raise RuntimeError("Missing or empty TRADING_STRATEGY in environment.")
    return raw


def _repo_data_path(env_key: str, default_filename: str) -> str:
    """Resolve STATE_FILE / logs relative to project root so cwd (IDE, deleted folders) cannot break I/O."""
    raw = os.getenv(env_key, "").strip()
    if raw:
        p = Path(raw)
        return str(p if p.is_absolute() else (_project_root / p))
    return str(_project_root / default_filename)


class Config:
    MARKET_SLUG_PREFIX = "btc-updown-5m"

    # Entry window, price band, thesis, stake, TP/SL: no literals here — only `_STRATEGY_SLOTS` / `_SLOT_ENV_KEYS`.
    # Semantics match backtest-app / OptimizerTab (seconds-to-close window, entryMid ≈ ENTRY_TARGET_SEC).
    ENTRY_WINDOW_MIN_SEC = _cfg_int("ENTRY_WINDOW_MIN_SEC")
    ENTRY_WINDOW_MAX_SEC = _cfg_int("ENTRY_WINDOW_MAX_SEC")
    ENTRY_TARGET_SEC = _cfg_float("ENTRY_TARGET_SEC")
    MIN_SHARE_PRICE = _cfg_float("MIN_SHARE_PRICE")
    MAX_SHARE_PRICE = _cfg_float("MAX_SHARE_PRICE")
    RELAX_PRICE_BOUNDS = _cfg_bool("RELAX_PRICE_BOUNDS")
    MIN_BTC_PRICE_DIFF = _cfg_float("MIN_BTC_PRICE_DIFF")
    # momentum | target_follow | target_fade (see upstream comments in backtest-app).
    TRADING_STRATEGY = _cfg_trading_strategy()
    STAKE_USDC = _cfg_float("STAKE_USDC")
    TAKE_PROFIT_PCT_ENABLED = _cfg_bool("TAKE_PROFIT_PCT_ENABLED")
    TAKE_PROFIT_PCT = _cfg_float("TAKE_PROFIT_PCT")
    STOP_LOSS_PCT_ENABLED = _cfg_bool("STOP_LOSS_PCT_ENABLED")
    STOP_LOSS_PCT = _cfg_float("STOP_LOSS_PCT")
    MIN_EXIT_SHARES = 1e-6

    # Order controls
    ENTRY_ORDER_TYPE = OrderType.FOK
    EXIT_ORDER_TYPE = OrderType.FOK
    BUY_WORST_SLIPPAGE = 0.02
    SELL_WORST_SLIPPAGE = 0.02
    # BacktestTab "Spread" default 0.02 (half used as halfSpread in simulateTrade for fill model).
    MAX_SPREAD = _env_float("MAX_SPREAD", 0.02)
    # simulateTrade skips books with spread > 0.50 ("dead"); normal cap is MAX_SPREAD above.
    ENTRY_DEAD_BOOK_SPREAD = _env_float("ENTRY_DEAD_BOOK_SPREAD", 0.50)
    # In the last N seconds before close, require a tighter spread for entry (regime filter).
    ENTRY_LATE_SPREAD_WINDOW_SEC = _env_float("ENTRY_LATE_SPREAD_WINDOW_SEC", 60.0)
    MAX_SPREAD_LATE_ENTRY = _env_float("MAX_SPREAD_LATE_ENTRY", 0.06)
    # Minimum size (shares) at best bid on the outcome token we would buy; 0 disables.
    ENTRY_MIN_BEST_BID_SIZE_SHARES = _env_float("ENTRY_MIN_BEST_BID_SIZE_SHARES", 5.0)
    # Skip new entries when REST book fallback was used this many main-loop ticks in a row.
    ENTRY_MAX_REST_FALLBACK_STREAK = _env_int("ENTRY_MAX_REST_FALLBACK_STREAK", 10)
    # In DRY_RUN, do not block entries by fallback streak unless explicitly enabled.
    ENTRY_ENFORCE_REST_FALLBACK_STREAK_IN_DRY_RUN = _env_bool("ENTRY_ENFORCE_REST_FALLBACK_STREAK_IN_DRY_RUN", True)

    # Emergency exit: time-boxed ladder — FOK then FAK, then worsen worst price by ticks until deadline.
    EXIT_LADDER_MAX_SEC = _env_float("EXIT_LADDER_MAX_SEC", 1.40)
    EXIT_LADDER_TICK_STEPS = _env_int("EXIT_LADDER_TICK_STEPS", 1)

    HALT_ON_RISK_LIMITS = _env_bool("HALT_ON_RISK_LIMITS", False)
    # Halt when estimated portfolio (cash + Data API /value) <= session_ref * PORTFOLIO_MIN_FRACTION_OF_REF.
    # Example: 0.7 => halt if portfolio drops to 70% of ref (about 30% drawdown). 0.3 => halt at 30% of ref (~70% drawdown).
    HALT_ON_PORTFOLIO_MIN_FRACTION = _env_bool("HALT_ON_PORTFOLIO_MIN_FRACTION", True)
    PORTFOLIO_MIN_FRACTION_OF_REF = _env_float("PORTFOLIO_MIN_FRACTION_OF_REF", 0.790)
    # Legacy env (no-op): kept so existing .env files do not break; portfolio halts use HALT_ON_PORTFOLIO_MIN_FRACTION only.
    HALT_DISABLE_CASH_LOSS_STOPS = _env_bool("HALT_DISABLE_CASH_LOSS_STOPS", True)
    # Throttle Data API / book reads used for portfolio halt (seconds).
    PORTFOLIO_HALT_CHECK_MIN_INTERVAL_SEC = _env_float("PORTFOLIO_HALT_CHECK_MIN_INTERVAL_SEC", 20.0)
    RESET_DAILY_RISK_ON_START = _env_bool("RESET_DAILY_RISK_ON_START", True)
    RESET_TOTAL_PNL_ON_START = _env_bool("RESET_TOTAL_PNL_ON_START", True)
    COOLDOWN_AFTER_FAILURE_SEC = 2
    COOLDOWN_AFTER_EXIT_SEC = 20

    # Entry: retry transient CLOB/API failures; optional FAK after FOK not fully filled
    ENTRY_API_MAX_RETRIES = _env_int("ENTRY_API_MAX_RETRIES", 4)
    ENTRY_API_RETRY_BASE_SEC = _env_float("ENTRY_API_RETRY_BASE_SEC", 0.35)
    ENTRY_API_RETRY_MAX_SEC = _env_float("ENTRY_API_RETRY_MAX_SEC", 4.0)
    ENTRY_FOK_THEN_FAK = _env_bool("ENTRY_FOK_THEN_FAK", False)
    # After entry: wait for conditional tokens to appear (reduces immediate sell balance/allowance races)
    ENTRY_POST_FILL_BALANCE_WAIT_SEC = _env_float("ENTRY_POST_FILL_BALANCE_WAIT_SEC", 8.0)
    ENTRY_POST_FILL_BALANCE_POLL_SEC = _env_float("ENTRY_POST_FILL_BALANCE_POLL_SEC", 0.35)
    # Exit: retry when API reports not enough balance / allowance (chain or indexer lag)
    EXIT_BALANCE_ALLOWANCE_MAX_RETRIES = _env_int("EXIT_BALANCE_ALLOWANCE_MAX_RETRIES", 5)
    EXIT_BALANCE_ALLOWANCE_RETRY_DELAY_SEC = _env_float("EXIT_BALANCE_ALLOWANCE_RETRY_DELAY_SEC", 0.6)
    # Startup CLOB /ok probe
    STARTUP_CLOB_OK_MAX_RETRIES = _env_int("STARTUP_CLOB_OK_MAX_RETRIES", 5)
    STARTUP_CLOB_OK_BASE_SEC = _env_float("STARTUP_CLOB_OK_BASE_SEC", 0.4)
    STARTUP_CLOB_OK_MAX_SEC = _env_float("STARTUP_CLOB_OK_MAX_SEC", 5.0)

    # Connectivity / infra
    POLL_SECONDS = _env_float("POLL_SECONDS", 1.0)
    HOT_POLL_WINDOW_SEC = _env_float("HOT_POLL_WINDOW_SEC", 60.0)
    HOT_POLL_SECONDS = _env_float("HOT_POLL_SECONDS", 0.5)
    POSITION_HOT_POLL_SEC = _env_float("POSITION_HOT_POLL_SEC", 0.2)  # faster when holding position (bids available)
    FINAL_POLL_WINDOW_SEC = _env_float("FINAL_POLL_WINDOW_SEC", 30.0)
    FINAL_POLL_SECONDS = _env_float("FINAL_POLL_SECONDS", 0.25)
    NO_MARKETS_BACKOFF_SEC = _env_int("NO_MARKETS_BACKOFF_SEC", 60)  # when 0 btc 5m, wait this long before next fetch
    MARKETS_LOG_INTERVAL_SEC = _env_int("MARKETS_LOG_INTERVAL_SEC", 15)  # log "Markets: ..." at most this often when nothing to trade
    REQUEST_TIMEOUT = 20
    STARTUP_CANCEL_ALL = True
    MAX_CONSECUTIVE_CONNECTIVITY_FAILURES = 8
    MAX_MAIN_LOOP_EXCEPTIONS = 12
    ORDER_RECONCILE_TIMEOUT_SEC = _env_int("ORDER_RECONCILE_TIMEOUT_SEC", 20)
    WS_PING_INTERVAL_SEC = 10
    HEARTBEAT_INTERVAL_SEC = _env_int("HEARTBEAT_INTERVAL_SEC", 14400)
    MIN_BALANCE_USDC = _env_float("MIN_BALANCE_USDC", 5.0)
    HEALTH_PORT = _env_int("HEALTH_PORT", 0)
    WS_RECONNECT_INITIAL_SEC = 3
    WS_RECONNECT_MAX_SEC = 60
    # Socket read/connect timeout for CLOB websockets. Idle books can go quiet; recv timeouts must not tear down the connection.
    WS_RECV_TIMEOUT_SEC = _env_float("WS_RECV_TIMEOUT_SEC", 45.0)
    WS_URL_USER = "wss://ws-subscriptions-clob.polymarket.com/ws/user"
    WS_URL_MARKET = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    MAX_BOOK_AGE_SEC = 2.5
    # Entry can tolerate slightly older books than in-position risk management.
    ENTRY_MAX_BOOK_AGE_SEC = _env_float("ENTRY_MAX_BOOK_AGE_SEC", 8.0)
    # When True (default), midpoint = (bid+ask)/2 only if both exist (strict). When False, use bid or ask alone if the other is missing (REST/one-sided books).
    MIDPOINT_REQUIRE_BID_AND_ASK = _env_bool("MIDPOINT_REQUIRE_BID_AND_ASK", False)
    # Used for MAX_SPREAD checks when only one side exists and MIDPOINT_REQUIRE_BID_AND_ASK is False (0.0 passes any positive MAX_SPREAD cap).
    ONE_SIDED_SYNTHETIC_SPREAD = _env_float("ONE_SIDED_SYNTHETIC_SPREAD", 0.0)
    # WS hardening: if no book updates for too long, resubscribe and eventually reconnect.
    MARKET_WS_STALE_BOOK_SEC = _env_float("MARKET_WS_STALE_BOOK_SEC", 12.0)
    MARKET_WS_STALE_RESUBSCRIBE_SEC = _env_float("MARKET_WS_STALE_RESUBSCRIBE_SEC", 4.0)
    MARKET_WS_MAX_STALE_RESUBS = _env_int("MARKET_WS_MAX_STALE_RESUBS", 3)
    # After subscribing to tokens, wait for first book update (WS can take 0.2–1.5s)
    BOOK_WAIT_RETRIES = _env_int("BOOK_WAIT_RETRIES", 8)
    BOOK_WAIT_SLEEP_SEC = _env_float("BOOK_WAIT_SLEEP_SEC", 0.2)
    # Last N seconds: relax book requirements (no forced exit — only %-stop sells mid-market).
    PRE_CLOSE_EXIT_SEC = _env_float("PRE_CLOSE_EXIT_SEC", 3.0)
    # Entry filter: skip if bid at/below this (weak odds); also stored on position as stop_price for logs.
    PRE_CLOSE_CUT_LOSS_THRESHOLD = _env_float("PRE_CLOSE_CUT_LOSS_THRESHOLD", 0.50)
    POSITION_FALLBACK_LOG_INTERVAL_SEC = _env_float("POSITION_FALLBACK_LOG_INTERVAL_SEC", 15.0)
    ALLOW_SYNTHETIC_ENTRY_DRY_RUN = _env_bool("ALLOW_SYNTHETIC_ENTRY_DRY_RUN", True)
    LIVE_PRICE_SOURCE = os.getenv("LIVE_PRICE_SOURCE", "binance_book_mid").strip().lower()
    LIVE_PRICE_CACHE_SEC = _env_float("LIVE_PRICE_CACHE_SEC", 0.35)

    # APIs
    GAMMA_BASE = "https://gamma-api.polymarket.com"
    DATA_API_BASE = os.getenv("POLY_DATA_API_BASE", "https://data-api.polymarket.com").strip().rstrip("/")
    # Portfolio logging: cash (CLOB collateral) + open positions MTM from Data API /value (matches Polymarket portfolio module).
    PORTFOLIO_USE_DATA_API = _env_bool("PORTFOLIO_USE_DATA_API", True)
    # Optional: override wallet for Data API if it differs from POLY_FUNDER (must be 0x + 40 hex).
    ENV_DATA_API_USER = "POLY_DATA_API_USER"
    CLOB_HOST = "https://clob.polymarket.com"
    BINANCE_TICKER = "https://api.binance.com/api/v3/ticker/price"
    BINANCE_BOOK_TICKER = "https://api.binance.com/api/v3/ticker/bookTicker"
    BINANCE_KLINES = "https://api.binance.com/api/v3/klines"
    CHAIN_ID = 137

    # Files (default under project root; override with absolute path or STATE_FILE=relative under project)
    STATE_FILE = _repo_data_path("STATE_FILE", "pm_live_state.json")
    LOG_CSV = _repo_data_path("LOG_CSV", "pm_live_log.csv")
    AUDIT_JSONL = _repo_data_path("AUDIT_JSONL", "pm_audit.jsonl")
    CONSOLE_LOG_FILE = _repo_data_path("CONSOLE_LOG_FILE", "pm_console.log")

    # Env var names (used with os.getenv); values go in .env or shell
    ENV_PRIVATE_KEY = "POLY_PRIVATE_KEY"
    ENV_FUNDER = "POLY_FUNDER"
    ENV_SIGNATURE_TYPE = "POLY_SIGNATURE_TYPE"

    # Auto-redeem (requires Builder API creds; see Polymarket Builders program).
    # After resolution, winning outcome tokens redeem ~$1/share USDC.e via CTF; losing side redeems to $0.
    REDEEM_ENABLED = _env_bool("REDEEM_ENABLED", True)
    REDEEM_SWEEP_ENABLED = _env_bool("REDEEM_SWEEP_ENABLED", True)
    REDEEM_SWEEP_MIN_INTERVAL_SEC = _env_float("REDEEM_SWEEP_MIN_INTERVAL_SEC", 300.0)
    # When market resolves, prefer Polymarket Data API cashPnl for this position (matches UI); fallback if API misses.
    RESOLVED_PNL_USE_DATA_API = _env_bool("RESOLVED_PNL_USE_DATA_API", True)
    ENV_BUILDER_KEY = "BUILDER_KEY"
    ENV_BUILDER_SECRET = "BUILDER_SECRET"
    ENV_BUILDER_PASSPHRASE = "BUILDER_PASSPHRASE"
    # Optional Polygon RPC for poly-web3 (helps if default RPC errors during redeem).
    POLY_WEB3_RPC_URL = (os.getenv("POLY_WEB3_RPC_URL", "").strip() or None)

    # Deployment
    DRY_RUN = _env_bool("DRY_RUN", True)
    VERBOSE = _env_bool("VERBOSE", True)
    # This script never contacts Telegram (even if TELEGRAM_* are set in .env).
    TELEGRAM_ALERTS_ENABLED = False
    TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    ALERT_WEBHOOK_URL = os.getenv("ALERT_WEBHOOK_URL", "").strip()
    # Set by launcher per worker (or manually) so logs/alerts identify the strategy slot.
    STRATEGY_LABEL = os.getenv("PM_STRATEGY_LABEL", "").strip()


_restore_slot_env_after_config_class()


def _strat_prefix() -> str:
    """Prefix for console lines when STRATEGY_LABEL is set (multi-worker trades)."""
    lab = (getattr(Config, "STRATEGY_LABEL", None) or "").strip()
    return f"[{lab}] " if lab else ""


# Polymarket collateral on Polygon is USDC.e, not native USDC.
_USDC_POLYGON = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
_POLYGON_RPC = "https://polygon-rpc.com"


def _get_usdc_balance_polygon_rpc(wallet_address: str, rpc_url: str = _POLYGON_RPC) -> Optional[float]:
    """Get USDC balance on Polygon via eth_call (ERC-20 balanceOf). Returns USDC units or None on error."""
    addr = (wallet_address or "").strip()
    if not addr or len(addr) < 40:
        return None
    if addr.startswith("0x"):
        addr = addr[2:]
    if len(addr) != 40:
        return None
    data_hex = "0x70a08231" + addr.lower().zfill(64)
    payload = {
        "jsonrpc": "2.0",
        "method": "eth_call",
        "params": [{"to": _USDC_POLYGON, "data": data_hex}, "latest"],
        "id": 1,
    }
    try:
        r = requests.post(rpc_url, json=payload, timeout=10)
        r.raise_for_status()
        out = r.json()
        result = out.get("result")
        if not result or result == "0x":
            return 0.0
        return round(int(result, 16) / 1_000_000, 2)
    except (requests.RequestException, ValueError, TypeError):
        return None


# ============================================================
# DATA MODELS
# ============================================================

@dataclass
class LivePosition:
    market_slug: str
    market_id: str
    condition_id: str
    token_id: str
    side: str
    entry_time_iso: str
    market_end_iso: str
    entry_price_est: float
    shares_requested_est: float
    spent_usdc_requested: float
    stop_price: float
    target_price: float | None = None
    entry_strategy: str | None = None
    entry_order_id: str | None = None
    entry_status: str | None = None

    # reconciled from user channel
    filled_shares: float = 0.0
    filled_usdc: float = 0.0
    avg_fill_price: float | None = None
    fill_confirmed: bool = False


@dataclass
class PendingOrder:
    order_id: str
    market_slug: str
    condition_id: str
    token_id: str
    side: str
    action: str           # ENTRY / EXIT
    created_at_iso: str
    requested_amount: float
    worst_price: float
    status: str = "submitted"
    matched_shares: float = 0.0
    matched_usdc: float = 0.0
    avg_price: float | None = None
    market_id: str | None = None
    market_end_iso: str | None = None
    stop_price: float | None = None
    target_price: float | None = None
    entry_strategy: str | None = None
    exit_bid_at_place: float | None = None  # bid we passed to place_exit (for PnL fallback when API gives wrong price)
    final: bool = False
    success: bool | None = None


@dataclass
class RuntimeState:
    position: dict | None
    pending_order: dict | None
    traded_slugs: list
    cooldown_until_iso: str | None
    last_realized_pnl_day: str | None
    realized_pnl_today: float
    realized_pnl_total: float
    consecutive_losses: int
    halted: bool
    halt_reason: str | None

@dataclass
class LiveBook:
    token_id: str
    best_bid: float | None = None
    best_ask: float | None = None
    best_bid_size: float | None = None
    best_ask_size: float | None = None
    tick_size: float = 0.01
    last_update_ts: float = 0.0
    source_event: str | None = None

# ============================================================
# UTIL
# ============================================================

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def dt_to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(s: str) -> datetime:
    """Parse Gamma/API datetimes as UTC. Prefer explicit Z suffix; avoid dateparser mis-guessing timezones."""
    raw = str(s).strip()
    if not raw:
        raise ValueError("parse_iso: empty string")
    if raw.endswith("Z"):
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    if len(raw) >= 19 and raw[10] == "T" and raw[4] == "-" and raw[7] == "-":
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    dt = dateparser.parse(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def today_utc_str() -> str:
    return utc_now().strftime("%Y-%m-%d")


def sf(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _pick(d: dict | None, *keys, default=None):
    if not isinstance(d, dict):
        return default
    for key in keys:
        if key in d and d.get(key) is not None:
            return d.get(key)
    return default


def _to_usdc_dollars(val) -> float | None:
    """Normalize USDC/notional from API: Polymarket often uses 6-decimal base units. Returns dollars."""
    v = sf(val)
    if v is None:
        return None
    if v == 0:
        return 0.0
    if abs(v) >= 1000 and (isinstance(val, int) or (isinstance(val, float) and val == int(val))):
        return v / 1_000_000.0
    if abs(v) >= 1000 and isinstance(val, str) and "." not in val:
        return float(val) / 1_000_000.0
    return float(v)


def _level_price(level) -> float | None:
    if level is None:
        return None
    if isinstance(level, dict):
        return sf(level.get("price"))
    return sf(getattr(level, "price", None))


def _best_bid_from_levels(levels) -> float | None:
    prices = [px for px in (_level_price(level) for level in (levels or [])) if px is not None]
    return max(prices) if prices else None


def _best_ask_from_levels(levels) -> float | None:
    prices = [px for px in (_level_price(level) for level in (levels or [])) if px is not None]
    return min(prices) if prices else None


def _level_size(level) -> float:
    if level is None:
        return 0.0
    if isinstance(level, dict):
        for k in ("size", "amount", "quantity", "qty"):
            v = level.get(k)
            if v is not None:
                return max(0.0, float(sf(v, 0.0) or 0.0))
    v = getattr(level, "size", None)
    return max(0.0, float(sf(v, 0.0) or 0.0)) if v is not None else 0.0


def _size_at_price(levels, price: float | None) -> float | None:
    if price is None:
        return None
    total = 0.0
    for level in levels or []:
        px = _level_price(level)
        if px is None:
            continue
        if abs(px - price) < 1e-9:
            total += _level_size(level)
    return total if total > 0 else None


def ms_to_ts(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    # 13-digit values are milliseconds; true microseconds are typically 15-16 digits.
    if v > 1e14:   # microseconds
        return v / 1_000_000.0
    if v > 1e11:   # milliseconds
        return v / 1000.0
    return v


def is_book_fresh(book: LiveBook | None, max_age_sec: float | None = None) -> bool:
    if book is None:
        return False
    if max_age_sec is None:
        max_age_sec = Config.MAX_BOOK_AGE_SEC
    if book.last_update_ts <= 0:
        return False
    return (time.time() - book.last_update_ts) <= max_age_sec

def floor_to_tick(price: float, tick: float) -> float:
    return math.floor(price / tick) * tick


def ceil_to_tick(price: float, tick: float) -> float:
    return math.ceil(price / tick) * tick


def tick_decimals(tick: float) -> int:
    s = f"{tick:.10f}".rstrip("0")
    return len(s.split(".")[1]) if "." in s else 0


def round_tick(price: float, tick: float) -> float:
    return round(price, tick_decimals(tick))


def log(msg: str) -> None:
    """Console + CONSOLE_LOG_FILE. With multiple workers, each process shares the parent terminal — prefix repeats the same text unless we tag the line (see PM_STRATEGY_LABEL / _STRATEGY_SLOTS label)."""
    pfx = _strat_prefix()
    if pfx and not str(msg).startswith(pfx):
        msg = pfx + msg
    line = f"[{utc_now().strftime('%Y-%m-%d %H:%M:%S')} UTC] {msg}"
    print(line, flush=True)
    try:
        with Path(Config.CONSOLE_LOG_FILE).open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _log_wallet_balance(trader: "Trader") -> None:
    """Log USDC wallet balance to terminal (e.g. after trade results)."""
    if Config.DRY_RUN:
        return
    try:
        bal = trader.get_balance_usdc()
        if bal is not None:
            log(f"Wallet: {bal:.2f} USDC")
    except (TypeError, ValueError, RuntimeError):
        pass


def _polymarket_data_api_user_address() -> str | None:
    """Profile address for Data API (?user=0x...). Must be 0x + 40 hex. Defaults to POLY_FUNDER."""
    raw = os.getenv(Config.ENV_DATA_API_USER, "").strip() or os.getenv(Config.ENV_FUNDER, "").strip()
    if len(raw) != 42 or not raw.startswith("0x"):
        return None
    try:
        int(raw[2:], 16)
    except ValueError:
        return None
    return raw


def fetch_data_api_total_position_value_usdc(user_address: str) -> float | None:
    """
    Polymarket Data API: total mark-to-market of all open positions for the user.
    See GET https://data-api.polymarket.com/value?user=0x...
    """
    if not user_address:
        return None
    url = f"{Config.DATA_API_BASE}/value"
    try:
        r = requests.get(
            url,
            params={"user": user_address},
            timeout=Config.REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
    except (requests.RequestException, ValueError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    total = 0.0
    for row in data:
        if not isinstance(row, dict):
            continue
        v = row.get("value")
        if v is None:
            continue
        try:
            total += float(v)
        except (TypeError, ValueError):
            pass
    return total


def fetch_data_api_redeemable_positions(user_address: str) -> list[tuple[str, str]]:
    """
    Positions the Data API marks as redeemable (resolved markets — cash out winning shares via CTF redeem).
    Returns deduped (condition_id, label_for_logs) pairs.
    """
    if not user_address:
        return []
    url = f"{Config.DATA_API_BASE}/positions"
    try:
        r = requests.get(
            url,
            params={
                "user": user_address,
                "redeemable": "true",
                "limit": 500,
            },
            timeout=Config.REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        rows = r.json()
    except (requests.RequestException, ValueError, TypeError):
        return []
    if not isinstance(rows, list):
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        cid = row.get("conditionId") or row.get("condition_id")
        if not cid or not isinstance(cid, str):
            continue
        if cid in seen:
            continue
        seen.add(cid)
        label = (
            row.get("slug")
            or row.get("eventSlug")
            or row.get("title")
            or cid[:16]
        )
        if not isinstance(label, str):
            label = cid[:16]
        out.append((cid, label[:120]))
    return out


def _norm_condition_id(cid: str) -> str:
    return str(cid).strip().lower()


def fetch_data_api_closed_position_realized_pnl(user_address: str, condition_id: str, token_id: str) -> float | None:
    """
    Settled trades: Polymarket lists finalized outcome rows on GET /closed-positions with realizedPnl.
    Open /positions often no longer has the row after close — use this first for book_pnl at resolution.
    """
    if not user_address or not condition_id:
        return None
    url = f"{Config.DATA_API_BASE}/closed-positions"
    want_cid = _norm_condition_id(condition_id)
    tid = str(token_id).strip()
    try:
        r = requests.get(
            url,
            params={"user": user_address, "market": condition_id, "limit": 50},
            timeout=Config.REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        rows = r.json()
    except (requests.RequestException, ValueError, TypeError):
        return None
    if not isinstance(rows, list):
        return None
    matches: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rcid = _norm_condition_id(str(row.get("conditionId") or row.get("condition_id") or ""))
        if rcid != want_cid:
            continue
        matches.append(row)
    if not matches:
        return None
    row: dict | None = None
    for r0 in matches:
        if str(r0.get("asset") or "") == tid:
            row = r0
            break
    if row is None and len(matches) == 1:
        row = matches[0]
    if row is None:
        return None
    v = row.get("realizedPnl")
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch_data_api_position_cash_pnl(user_address: str, condition_id: str, token_id: str) -> float | None:
    """
    Open-position PnL (cashPnl / realizedPnl on GET /positions) while the row still exists.
    Prefer fetch_data_api_closed_position_realized_pnl after the market has settled.
    """
    if not user_address or not condition_id:
        return None
    url = f"{Config.DATA_API_BASE}/positions"
    try:
        r = requests.get(
            url,
            params={"user": user_address, "limit": 500},
            timeout=Config.REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        rows = r.json()
    except (requests.RequestException, ValueError, TypeError):
        return None
    if not isinstance(rows, list):
        return None
    want_cid = _norm_condition_id(condition_id)
    tid = str(token_id).strip()
    cands: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rcid = _norm_condition_id(str(row.get("conditionId") or row.get("condition_id") or ""))
        if rcid != want_cid:
            continue
        cands.append(row)
    if not cands:
        return None
    row: dict | None = None
    for r0 in cands:
        if str(r0.get("asset") or "") == tid:
            row = r0
            break
    if row is None and len(cands) == 1:
        row = cands[0]
    if row is None:
        return None
    for key in ("cashPnl", "cash_pnl", "realizedPnl", "realized_pnl"):
        v = row.get(key)
        if v is None:
            continue
        try:
            return float(v)
        except (TypeError, ValueError):
            pass
    return None


def fetch_resolved_pnl_from_data_api(
    user_address: str,
    condition_id: str,
    token_id: str,
    *,
    allow_open_positions_fallback: bool = True,
) -> tuple[float | None, str]:
    """Prefer closed-positions.realizedPnl; optionally fall back to open positions cashPnl / realizedPnl.

    Open /positions cashPnl is mark-to-market and often wrong at resolution time; for live settlement
    recording, callers should pass allow_open_positions_fallback=False and use inference / redeem instead.
    """
    v = fetch_data_api_closed_position_realized_pnl(user_address, condition_id, token_id)
    if v is not None:
        return v, "data_api_closed_realized_pnl"
    if not allow_open_positions_fallback:
        return None, ""
    v = fetch_data_api_position_cash_pnl(user_address, condition_id, token_id)
    if v is not None:
        return v, "data_api_open_positions_pnl"
    return None, ""


def _estimate_positions_value_local_book(trader: "Trader", st: "RuntimeState") -> float:
    """Fallback: bot's tracked position × best bid (or entry)."""
    pos = get_position(st)
    if not pos:
        return 0.0
    shares = (
        pos.filled_shares
        if pos.fill_confirmed and (pos.filled_shares or 0) > 0
        else max(pos.shares_requested_est or 0.0, 0.0)
    )
    try:
        book = trader.get_live_book_synthetic(pos.token_id) if Config.DRY_RUN else trader.get_live_book_rest(pos.token_id)
    except (TypeError, ValueError, RuntimeError):
        return 0.0
    px = None
    if book is not None and book.best_bid is not None:
        px = float(book.best_bid)
    if px is None:
        px = pos.avg_fill_price if pos.avg_fill_price is not None else pos.entry_price_est
    if px is not None and shares > 0:
        return max(0.0, shares * px)
    return 0.0


def estimate_portfolio_usdc(trader: "Trader", st: "RuntimeState") -> tuple[float | None, float, float, str]:
    """
    Polymarket-style portfolio ≈ CLOB collateral (cash) + open positions value.

    Prefer Data API GET /value for positions (all markets, matches site portfolio module).
    Falls back to local book estimate for the bot's single tracked position if the API fails.
    Returns (total, cash, positions_value, source) where source is data_api_value | local_book | unavailable.
    """
    try:
        cash_o = trader.get_balance_usdc()
    except (TypeError, ValueError, RuntimeError):
        cash_o = None
    if cash_o is None:
        return None, 0.0, 0.0, "unavailable"
    cash = float(cash_o)
    addr = _polymarket_data_api_user_address()
    if Config.PORTFOLIO_USE_DATA_API and addr:
        api_pos = fetch_data_api_total_position_value_usdc(addr)
        if api_pos is not None:
            return cash + api_pos, cash, api_pos, "data_api_value"
    pos_val = _estimate_positions_value_local_book(trader, st)
    return cash + pos_val, cash, pos_val, "local_book"


def _log_portfolio_snapshot(trader: "Trader", st: "RuntimeState", note: str = "") -> None:
    """Informational: portfolio vs session reference; optional portfolio fraction halt if configured."""
    if Config.DRY_RUN:
        return
    global _portfolio_reference_total
    try:
        total, cash, pos_val, src = estimate_portfolio_usdc(trader, st)
    except Exception:
        return
    if total is None:
        return
    suffix = f" {note}" if note else ""
    if _portfolio_reference_total is not None:
        sess = total - _portfolio_reference_total
        log(
            f"Portfolio (est): {total:.2f} USDC (cash={cash:.2f} positions={pos_val:.2f} src={src}) "
            f"session_portfolio_pnl={sess:+.2f} vs_ref={_portfolio_reference_total:.2f}{suffix}"
        )
        audit(
            "portfolio_snapshot",
            portfolio_usdc=total,
            cash_usdc=cash,
            position_mtm_usdc=pos_val,
            positions_value_source=src,
            session_portfolio_pnl=sess,
            portfolio_ref_usdc=_portfolio_reference_total,
            note=note or None,
        )
    else:
        log(f"Portfolio (est): {total:.2f} USDC (cash={cash:.2f} positions={pos_val:.2f} src={src}){suffix}")
        audit(
            "portfolio_snapshot",
            portfolio_usdc=total,
            cash_usdc=cash,
            position_mtm_usdc=pos_val,
            positions_value_source=src,
            note=note or None,
        )


# Set at start of run() for structured audit and health
_run_id: str | None = None
_health_start_time: float = 0.0
_health_server: socketserver.TCPServer | None = None

def audit(event: str, **fields) -> None:
    payload = {"ts_utc": dt_to_iso(utc_now()), "event": event, **fields}
    if _run_id is not None:
        payload["run_id"] = _run_id
    lab = (getattr(Config, "STRATEGY_LABEL", None) or "").strip()
    if lab:
        payload.setdefault("strategy", lab)
    with Path(Config.AUDIT_JSONL).open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _health_handler_factory():
    class HealthHandler(http.server.BaseHTTPRequestHandler):
        # noinspection PyPep8Naming
        def do_GET(self):
            if self.path == "/health" or self.path == "/":
                uptime = time.time() - _health_start_time if _health_start_time else 0
                body = json.dumps({
                    "status": "ok",
                    "run_id": _run_id or "",
                    "uptime_sec": round(uptime, 1),
                    "dry_run": Config.DRY_RUN,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()
        def log_message(self, format_str, *args):
            pass
    return HealthHandler

def start_health_server(port: int) -> None:
    global _health_server
    if port <= 0:
        return
    try:
        handler = cast(
            Callable[[Any, Any, socketserver.TCPServer], socketserver.BaseRequestHandler],
            _health_handler_factory(),
        )
        _health_server = socketserver.TCPServer(("", port), handler)
        t = threading.Thread(target=_health_server.serve_forever, daemon=True)
        t.start()
        audit("health_server_started", port=port)
    except Exception as e:
        audit("health_server_failed", port=port, error=str(e))

def send_alert(level: str, text: str, **kwargs) -> None:
    """Send alert to Telegram and/or webhook. level: start|stop|halt|entry|exit|heartbeat|reconcile_timeout."""
    sp = _strat_prefix()
    if sp:
        text = f"{sp}{text}"
    payload = {"ts_utc": dt_to_iso(utc_now()), "level": level, "text": text, **kwargs}
    if _run_id is not None:
        payload["run_id"] = _run_id
    if Config.TELEGRAM_ALERTS_ENABLED and Config.TELEGRAM_TOKEN and Config.TELEGRAM_CHAT_ID:
        try:
            requests.post(
                f"https://api.telegram.org/bot{Config.TELEGRAM_TOKEN}/sendMessage",
                json={"chat_id": Config.TELEGRAM_CHAT_ID, "text": f"[PM-BOT] {level.upper()}: {text}"},
                timeout=5,
            )
        except requests.RequestException:
            pass
    if Config.ALERT_WEBHOOK_URL:
        try:
            requests.post(Config.ALERT_WEBHOOK_URL, json=payload, timeout=5)
        except requests.RequestException:
            pass


# ============================================================
# AUTO-REDEEM (optional, requires Builder API creds)
# ============================================================

_redeem_service_cache = None
_last_redeem_sweep_ts: float = 0.0
_redeem_import_error_logged: bool = False
_redeem_env_error_logged: bool = False
_redeem_ctor_error_logged: bool = False


class _RedeemServiceLike(Protocol):
    def redeem(self, condition_ids: list[str], batch_size: int = 5) -> Any:
        ...


def _get_redeem_service(trader: "Trader") -> "_RedeemServiceLike | None":
    """Lazy-init PolyWeb3Service if REDEEM_ENABLED and Builder creds are set."""
    global _redeem_service_cache, _redeem_import_error_logged, _redeem_env_error_logged, _redeem_ctor_error_logged
    if not Config.REDEEM_ENABLED or Config.DRY_RUN:
        return None
    if _redeem_service_cache is not None:
        return _redeem_service_cache
    try:
        from poly_web3 import PolyWeb3Service, RELAYER_URL
        from py_builder_relayer_client.client import RelayClient
        from py_builder_signing_sdk.config import BuilderConfig
        from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds
    except (ImportError, ModuleNotFoundError) as e:
        if not _redeem_import_error_logged:
            _redeem_import_error_logged = True
            log(
                f"Auto-redeem: Python packages missing or broken ({type(e).__name__}: {e}). "
                "Install: pip install poly-web3 py-builder-relayer-client py-builder-signing-sdk"
            )
            audit("redeem_unconfigured", note="import_error", error=str(e))
        return None

    key = (os.getenv(Config.ENV_BUILDER_KEY) or "").strip()
    secret = (os.getenv(Config.ENV_BUILDER_SECRET) or "").strip()
    passphrase = (os.getenv(Config.ENV_BUILDER_PASSPHRASE) or "").strip()
    if not (key and secret and passphrase):
        if not _redeem_env_error_logged:
            _redeem_env_error_logged = True
            miss = [n for n, v in (
                (Config.ENV_BUILDER_KEY, key),
                (Config.ENV_BUILDER_SECRET, secret),
                (Config.ENV_BUILDER_PASSPHRASE, passphrase),
            ) if not v]
            log(
                f"Auto-redeem: set these in .env (exact names, no typos): {', '.join(miss)}. "
                "Required: BUILDER_KEY, BUILDER_SECRET, BUILDER_PASSPHRASE (from Polymarket Builder profile)."
            )
            audit("redeem_unconfigured", note="missing_env", missing=miss)
        return None

    private_key = (os.getenv(Config.ENV_PRIVATE_KEY) or "").strip()
    if not private_key:
        if not _redeem_env_error_logged:
            _redeem_env_error_logged = True
            log("Auto-redeem: POLY_PRIVATE_KEY must be set (same key used for CLOB trading).")
            audit("redeem_unconfigured", note="missing_private_key")
        return None

    try:
        builder_config = BuilderConfig(
            local_builder_creds=BuilderApiKeyCreds(key=key, secret=secret, passphrase=passphrase)
        )
        relayer_client = RelayClient(
            RELAYER_URL,
            Config.CHAIN_ID,
            private_key=private_key,
            builder_config=builder_config,
        )
        kw: dict = {}
        if Config.POLY_WEB3_RPC_URL:
            kw["rpc_url"] = Config.POLY_WEB3_RPC_URL
        _redeem_service_cache = PolyWeb3Service(
            clob_client=trader.client,
            relayer_client=relayer_client,
            **kw,
        )
        return _redeem_service_cache
    except Exception as e:
        if not _redeem_ctor_error_logged:
            _redeem_ctor_error_logged = True
            log(f"Auto-redeem: relayer / PolyWeb3Service init failed ({type(e).__name__}: {e})")
            audit("redeem_unconfigured", note="constructor_error", error=str(e))
        return None


def _norm_redeem_condition_id(cid: str) -> str:
    return str(cid).strip().lower()


def _redeem_outcome_ok(result: object, condition_id: str) -> bool:
    """
    poly-web3 >= 1.0 returns RedeemResult(success_list, error_list), not a list.
    Treat success when this condition_id is not in error_list and success_list is non-empty.
    """
    if result is None:
        return False
    want = _norm_redeem_condition_id(condition_id)
    err_list = getattr(result, "error_list", None)
    succ_list = getattr(result, "success_list", None)
    if isinstance(err_list, list) and isinstance(succ_list, list):
        for err in err_list:
            eid = err.get("condition_id") if isinstance(err, dict) else getattr(err, "condition_id", None)
            if eid is not None and _norm_redeem_condition_id(str(eid)) == want:
                return False
        return len(succ_list) > 0
    if isinstance(result, list):
        return bool(result) and all(r is not None for r in result)
    if isinstance(result, dict):
        if result.get("success") is True:
            return True
        st = str(result.get("status", "")).lower()
        return st in {"success", "confirmed", "mined"}
    return False


def _try_redeem_condition(trader: "Trader", condition_id: str, market_slug: str) -> bool:
    """
    Redeem settled outcome tokens for a condition (~$1 USDC per winning share after resolution).
    Uses PolyWeb3Service + Builder relayer. Returns True if relayer reports full success for this batch.
    """
    service = _get_redeem_service(trader)
    if service is None:
        return False
    try:
        result = service.redeem([condition_id], batch_size=5)
        if _redeem_outcome_ok(result, condition_id):
            log(f"Redeemed {market_slug} (condition={condition_id[:18]}...)")
            audit("redeem_success", market_slug=market_slug, condition_id=condition_id)
            return True
        err_list = getattr(result, "error_list", None) if result is not None else None
        if isinstance(err_list, list) and err_list:
            audit(
                "redeem_failed",
                market_slug=market_slug,
                condition_id=condition_id,
                errors=[
                    (e.get("error") if isinstance(e, dict) else getattr(e, "error", str(e)))
                    for e in err_list
                ],
            )
        else:
            audit("redeem_no_effect", market_slug=market_slug, condition_id=condition_id)
        return False
    except (AttributeError, RuntimeError, TypeError, ValueError) as e:
        audit("redeem_error", market_slug=market_slug, condition_id=condition_id, error=str(e))
        log(f"Redeem failed for {market_slug}: {e}")
        return False


def log_redeem_configuration(trader: "Trader") -> None:
    """One-time clarity: whether auto-redeem can run (Builder relay + poly-web3)."""
    if Config.DRY_RUN:
        log("Auto-redeem skipped (DRY_RUN).")
        return
    if not Config.REDEEM_ENABLED:
        log("Auto-redeem off (REDEEM_ENABLED=false). Redeem winning shares manually on Polymarket if needed.")
        return
    if _get_redeem_service(trader) is None:
        log(
            "REDEEM_ENABLED but auto-redeem did not start — scroll up for the exact reason "
            "(packages, BUILDER_* env names, POLY_PRIVATE_KEY, or relayer init error)."
        )
    else:
        log(
            "Auto-redeem on: resolved winning shares are redeemed via Builder relay (CTF); "
            f"Data API redeemable sweep every {Config.REDEEM_SWEEP_MIN_INTERVAL_SEC:.0f}s "
            f"(REDEEM_SWEEP_ENABLED={Config.REDEEM_SWEEP_ENABLED}). "
            "If PnL/redeem lookups miss, set POLY_DATA_API_USER to the Polymarket profile (proxy) address."
        )


def maybe_sweep_redeemable_positions(trader: "Trader") -> None:
    """Poll Data API for redeemable positions and redeem (e.g. bot had no state or prior redeem failed)."""
    global _last_redeem_sweep_ts
    if not Config.REDEEM_ENABLED or not Config.REDEEM_SWEEP_ENABLED or Config.DRY_RUN:
        return
    if _get_redeem_service(trader) is None:
        return
    addr = _polymarket_data_api_user_address()
    if not addr:
        return
    now = time.time()
    if _last_redeem_sweep_ts > 0 and (now - _last_redeem_sweep_ts) < Config.REDEEM_SWEEP_MIN_INTERVAL_SEC:
        return
    items = fetch_data_api_redeemable_positions(addr)
    _last_redeem_sweep_ts = now
    if not items:
        return
    audit("redeem_sweep_start", count=len(items))
    ok = 0
    for cid, label in items:
        if _try_redeem_condition(trader, cid, label):
            ok += 1
    if ok:
        log(f"Redeem sweep: claimed {ok}/{len(items)} redeemable position(s) from Data API.")
    audit("redeem_sweep_done", attempted=len(items), reported_ok=ok)


# ============================================================
# STATE / FILES
# ============================================================

_state_lock = threading.Lock()

def _save_state_unlocked(st: RuntimeState) -> None:
    """Caller must hold _state_lock."""
    Path(Config.STATE_FILE).write_text(json.dumps(asdict(st), indent=2), encoding="utf-8")

def default_state() -> RuntimeState:
    return RuntimeState(
        position=None,
        pending_order=None,
        traded_slugs=[],
        cooldown_until_iso=None,
        last_realized_pnl_day=today_utc_str(),
        realized_pnl_today=0.0,
        realized_pnl_total=0.0,
        consecutive_losses=0,
        halted=False,
        halt_reason=None,
    )


def load_state() -> RuntimeState:
    p = Path(Config.STATE_FILE)
    if not p.exists():
        return default_state()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        st = default_state()
        st.position = raw.get("position")
        st.pending_order = raw.get("pending_order")
        st.traded_slugs = raw.get("traded_slugs", [])
        st.cooldown_until_iso = raw.get("cooldown_until_iso")
        st.last_realized_pnl_day = raw.get("last_realized_pnl_day", today_utc_str())
        st.realized_pnl_today = float(raw.get("realized_pnl_today", 0.0))
        st.realized_pnl_total = float(raw.get("realized_pnl_total", 0.0))
        st.consecutive_losses = int(raw.get("consecutive_losses", 0))
        st.halted = bool(raw.get("halted", False))
        st.halt_reason = raw.get("halt_reason")
        rotate_pnl_day_if_needed(st)
        return st
    except Exception:
        return default_state()


def rotate_pnl_day_if_needed(st: RuntimeState) -> None:
    """Caller should hold _state_lock when modifying state."""
    day = today_utc_str()
    if st.last_realized_pnl_day != day:
        st.last_realized_pnl_day = day
        st.realized_pnl_today = 0.0

def get_position(st: RuntimeState) -> LivePosition | None:
    with _state_lock:
        return LivePosition(**st.position) if st.position else None

def set_position(st: RuntimeState, pos: LivePosition | None) -> None:
    with _state_lock:
        st.position = asdict(pos) if pos else None
        _save_state_unlocked(st)

def get_pending_order(st: RuntimeState) -> PendingOrder | None:
    with _state_lock:
        return PendingOrder(**st.pending_order) if st.pending_order else None

def set_pending_order(st: RuntimeState, po: PendingOrder | None) -> None:
    with _state_lock:
        st.pending_order = asdict(po) if po else None
        _save_state_unlocked(st)

def get_traded_slugs(st: RuntimeState) -> list:
    with _state_lock:
        return list(st.traded_slugs)

def add_traded_slug(st: RuntimeState, slug: str) -> None:
    with _state_lock:
        if slug not in st.traded_slugs:
            st.traded_slugs.append(slug)
            st.traded_slugs = st.traded_slugs[-500:]
            _save_state_unlocked(st)

def set_cooldown(st: RuntimeState, seconds: int) -> None:
    with _state_lock:
        st.cooldown_until_iso = dt_to_iso(utc_now() + timedelta(seconds=seconds))
        _save_state_unlocked(st)

def in_cooldown(st: RuntimeState) -> bool:
    with _state_lock:
        if not st.cooldown_until_iso:
            return False
        return utc_now() < parse_iso(st.cooldown_until_iso)

def _halt_bot_unlocked(st: RuntimeState, reason: str) -> None:
    """Caller must hold _state_lock."""
    st.halted = True
    st.halt_reason = reason
    _save_state_unlocked(st)

def halt_bot(st: RuntimeState, reason: str) -> None:
    with _state_lock:
        _halt_bot_unlocked(st, reason)
        pnl_today, pnl_total, losses = st.realized_pnl_today, st.realized_pnl_total, st.consecutive_losses
    audit("bot_halted", reason=reason, realized_pnl_today=pnl_today, realized_pnl_total=pnl_total, consecutive_losses=losses)
    log(f"{_strat_prefix()}BOT HALTED | {reason}")
    send_alert("halt", f"Bot halted: {reason}", pnl_today=pnl_today, pnl_total=pnl_total)


def _exc_text(exc: BaseException) -> str:
    parts = [str(exc)]
    em = getattr(exc, "error_msg", None)
    if em is not None:
        parts.append(str(em))
    return " ".join(parts)


def _is_transient_trade_error(exc: BaseException) -> bool:
    sc = getattr(exc, "status_code", None)
    if sc == 425:
        return True
    s = _exc_text(exc).upper()
    if "REQUEST EXCEPTION" in s or "STATUS_CODE=NONE" in s:
        return True
    if "SERVICE NOT READY" in s or "STATUS_CODE=425" in s:
        return True
    if "TIMEOUT" in s or "TIMED OUT" in s:
        return True
    if "ECONNRESET" in s or "CONNECTTIMEOUT" in s or "CONNECTION ABORTED" in s:
        return True
    return False


def _is_transient_http_error(exc: BaseException) -> bool:
    if isinstance(exc, (requests.Timeout, requests.ConnectTimeout, requests.ReadTimeout)):
        return True
    if isinstance(exc, requests.ConnectionError):
        return True
    return _is_transient_trade_error(exc)


def _is_balance_allowance_error(exc: BaseException) -> bool:
    s = _exc_text(exc).lower()
    return "not enough balance" in s or ("allowance" in s and "balance" in s)


def _entry_resp_fok_not_filled(resp: dict | None) -> bool:
    if not resp or bool(resp.get("success")):
        return False
    em = str(resp.get("errorMsg", "") or resp.get("error", "") or "").lower()
    if "fully filled" in em and "kill" in em:
        return True
    if "couldn't be fully filled" in em or "not fully filled" in em:
        return True
    return False


def _entry_exc_fok_not_filled(exc: BaseException) -> bool:
    em = _exc_text(exc).lower()
    if "fully filled" in em and "kill" in em:
        return True
    if "couldn't be fully filled" in em or "not fully filled" in em:
        return True
    if "fok_order_not_filled" in em or "not_filled" in em or "not filled" in em:
        return True
    return False


def _matched_shares_from_entry_resp(resp: dict | None) -> Optional[float]:
    if not resp:
        return None
    for k in (
        "takingAmount",
        "taking_amount",
        "size_matched",
        "matched_size",
        "filledSize",
        "filled_size",
        "matchedSize",
    ):
        v = resp.get(k)
        if v is not None and str(v).strip() != "":
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return None


def _wait_entry_token_balance(
    trader: "Trader", token_id: str, min_shares: float, timeout_sec: float, poll_sec: float
) -> bool:
    if timeout_sec <= 0:
        return True
    deadline = time.time() + timeout_sec
    need = max(min_shares, Config.MIN_EXIT_SHARES)
    while time.time() < deadline:
        bal, _ = trader.get_conditional_token_balance_allowance(token_id)
        if bal is not None and bal + 1e-6 >= need:
            return True
        time.sleep(max(0.05, poll_sec))
    return False


def _sell_with_balance_allowance_retries(
    trader: "Trader", token_id: str, shares: float, worst_price: float, order_type: OrderType
) -> dict:
    last_exc: BaseException | None = None
    n = max(1, Config.EXIT_BALANCE_ALLOWANCE_MAX_RETRIES)
    for i in range(n):
        try:
            return trader.sell_market(token_id, shares, worst_price, order_type)
        except Exception as e:
            last_exc = e
            if _is_balance_allowance_error(e) and i + 1 < n:
                delay = Config.EXIT_BALANCE_ALLOWANCE_RETRY_DELAY_SEC + random.uniform(0, 0.12)
                time.sleep(delay)
                audit("exit_balance_allowance_retry", attempt=i + 1, error=_exc_text(e))
                continue
            raise
    assert last_exc is not None
    raise last_exc


def startup_outcome_allowance_probe(trader: "Trader", st: RuntimeState) -> None:
    if Config.DRY_RUN:
        return
    pos = get_position(st)
    if not pos:
        return
    bal, allow = trader.get_conditional_token_balance_allowance(pos.token_id)
    audit("startup_outcome_token_probe", market_slug=pos.market_slug, balance=bal, allowance=allow)
    if allow is not None and float(allow) < 1e-6:
        log(
            "WARNING: CLOB reports near-zero conditional token allowance — outcome sells may fail until "
            "the Polymarket / proxy approval path is complete."
        )
    if bal is not None and (pos.filled_shares or 0) > 1e-6 and bal + 1e-5 < (pos.filled_shares or 0) * 0.45:
        log(
            f"WARNING: conditional token balance ({bal:.4f}) is well below recorded position "
            f"({pos.filled_shares:.4f}) — verify wallet and sync before relying on exits."
        )


CSV_HEADER = (
    "ts_utc",
    "action",
    "market_slug",
    "side",
    "token_id",
    "price",
    "shares",
    "usdc",
    "order_id",
    "status",
    "matched_shares",
    "pnl",
    "note",
)


def _write_csv_header(path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(CSV_HEADER)


def ensure_csv() -> None:
    p = Path(Config.LOG_CSV)
    want = list(CSV_HEADER)
    if not p.exists():
        _write_csv_header(p)
        return
    with p.open("r", encoding="utf-8", newline="") as f:
        first = f.readline()
    if not first.strip():
        _write_csv_header(p)
        return
    try:
        fields = next(csv.reader(io.StringIO(first)))
    except Exception:
        fields = []
    if fields == want:
        return
    if fields and fields[0] == "ts_utc" and len(fields) != len(want):
        bak = p.with_name(f"{p.stem}_pre_v2_{int(time.time())}.csv")
        p.rename(bak)
        log(f"Trading log CSV columns upgraded; previous log saved as {bak.name}")
        _write_csv_header(p)


def _csv_cell(v: Any) -> Any:
    if v is None:
        return ""
    return v


def append_csv(
    action,
    market_slug,
    side,
    token_id,
    price,
    shares,
    usdc,
    order_id,
    status,
    note,
    *,
    matched_shares: Any = None,
    pnl: Any = None,
):
    ensure_csv()
    with Path(Config.LOG_CSV).open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                dt_to_iso(utc_now()),
                action,
                market_slug,
                side,
                token_id,
                _csv_cell(price),
                _csv_cell(shares),
                _csv_cell(usdc),
                _csv_cell(order_id),
                _csv_cell(status),
                _csv_cell(matched_shares),
                _csv_cell(pnl),
                note,
            ]
        )


# ============================================================
# CLIENTS
# ============================================================

# 5-minute window in seconds. Polymarket slug `btc-updown-5m-{unix}` uses the **UTC** epoch second of the
# window **end** (multiples of 300), not America/New_York clock ticks — ET-based slug math misses the live market.
BTC_5M_WINDOW_SEC = 300


def _utc_5m_window_end_ts(now_ts: int | None = None) -> int:
    """Unix second at which the **current** 5m BTC-updown window ends (next multiple of 300 above now_ts)."""
    t = int(time.time() if now_ts is None else now_ts)
    return (t // BTC_5M_WINDOW_SEC + 1) * BTC_5M_WINDOW_SEC


class GammaClient:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json", "User-Agent": "Mozilla/5.0"})

    BTC_5M_SLUGS_TO_TRY = 5  # current + next 4; include one before in case of boundary skew

    def get_active_btc_5m_markets(self) -> list[dict]:
        """Fetch btc 5m markets. Slug = btc-updown-5m-{unix_end}; unix_end is UTC-aligned (multiples of 300s)."""
        now_ts = int(time.time())
        current_end = _utc_5m_window_end_ts(now_ts)
        out = []
        # One slug before current window end, then current_end + 0..(N-2)*300 (same span as before, UTC-correct).
        for i in range(-1, self.BTC_5M_SLUGS_TO_TRY - 1):
            end_ts = current_end + i * BTC_5M_WINDOW_SEC
            slug = f"{Config.MARKET_SLUG_PREFIX}-{end_ts}"
            for attempt in range(2):
                try:
                    r = self.s.get(
                        f"{Config.GAMMA_BASE}/markets",
                        params={"slug": slug},
                        timeout=Config.REQUEST_TIMEOUT,
                    )
                    r.raise_for_status()
                    data = r.json()
                    batch = data if isinstance(data, list) else data.get("data", [])
                    for m in batch:
                        if not str(m.get("slug", "")).startswith(Config.MARKET_SLUG_PREFIX):
                            continue
                        # Use market's own endDate for "still in future" check
                        try:
                            end_raw = m.get("endDate") or m.get("endDateIso")
                            end_dt = parse_iso(str(end_raw)) if end_raw else None
                            market_end_ts = int(end_dt.timestamp()) if end_dt else end_ts
                        except Exception:
                            market_end_ts = end_ts
                        if m.get("closed") and market_end_ts <= now_ts:
                            continue
                        out.append(m)
                    break
                except Exception:
                    if attempt < 1:
                        time.sleep(0.5)
                    continue
            time.sleep(0.1)
        dedup = {}
        for m in out:
            key = m.get("id") or m.get("conditionId") or m.get("slug")
            if key:
                dedup[key] = m
        return list(dedup.values())


class BinanceClient:
    MAX_CACHE_SIZE = 500

    def __init__(self):
        self.s = requests.Session()
        self.cache: dict[str, float] = {}
        self._cache_keys_order: list[str] = []
        self._live_price_cache_value: float | None = None
        self._live_price_cache_ts: float = 0.0
        self._live_price_cache_source: str = ""

    def get_live_price_with_source(self) -> tuple[float | None, str]:
        now_ts = time.time()
        if (
            self._live_price_cache_value is not None
            and (now_ts - self._live_price_cache_ts) <= Config.LIVE_PRICE_CACHE_SEC
        ):
            return self._live_price_cache_value, self._live_price_cache_source or "cache"

        prefer_book_mid = Config.LIVE_PRICE_SOURCE in {"binance_book_mid", "book_mid", "mid"}
        for attempt in range(3):
            try:
                if prefer_book_mid:
                    r = self.s.get(Config.BINANCE_BOOK_TICKER, params={"symbol": "BTCUSDT"}, timeout=10)
                    r.raise_for_status()
                    data = r.json()
                    bid = float(data["bidPrice"])
                    ask = float(data["askPrice"])
                    if bid > 0 and ask > 0:
                        px = (bid + ask) / 2.0
                        self._live_price_cache_value = px
                        self._live_price_cache_ts = now_ts
                        self._live_price_cache_source = "binance_book_mid"
                        return px, self._live_price_cache_source
                r = self.s.get(Config.BINANCE_TICKER, params={"symbol": "BTCUSDT"}, timeout=10)
                r.raise_for_status()
                px = float(r.json()["price"])
                self._live_price_cache_value = px
                self._live_price_cache_ts = now_ts
                self._live_price_cache_source = "binance_last_trade"
                return px, self._live_price_cache_source
            except Exception:
                if attempt < 2:
                    time.sleep(0.25 * (attempt + 1))
        return None, "unavailable"

    def get_price_at_minute_open(self, ts: datetime) -> float | None:
        minute_ts = ts.astimezone(timezone.utc).replace(second=0, microsecond=0)
        key = minute_ts.isoformat()
        if key in self.cache:
            return self.cache[key]
        for attempt in range(3):
            try:
                r = self.s.get(
                    Config.BINANCE_KLINES,
                    params={
                        "symbol": "BTCUSDT",
                        "interval": "1m",
                        "startTime": int(minute_ts.timestamp() * 1000),
                        "limit": 1,
                    },
                    timeout=10,
                )
                r.raise_for_status()
                data = r.json()
                if not data:
                    return None
                px = float(data[0][1])
                while len(self.cache) >= self.MAX_CACHE_SIZE and self._cache_keys_order:
                    old_key = self._cache_keys_order.pop(0)
                    self.cache.pop(old_key, None)
                self.cache[key] = px
                self._cache_keys_order.append(key)
                return px
            except Exception:
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
        return None


class MarketWsClient:
    def __init__(self):
        self.ws = None
        self.ws_thread = None
        self.heartbeat_thread = None
        self.stop_event = threading.Event()
        self.ws_lock = threading.Lock()

        self.subscribed_token_ids: set[str] = set()
        self.books: dict[str, LiveBook] = {}
        self.last_msg_ts: float = 0.0
        self.last_book_ts: float = 0.0
        self.last_stale_action_ts: float = 0.0
        self.stale_resubscribe_count: int = 0
        self._last_invalid_operation_log_ts: float = 0.0

    def start(self):
        self.ws_thread = threading.Thread(target=self._run_ws, daemon=True)
        self.ws_thread.start()

        self.heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self.heartbeat_thread.start()

    def stop(self):
        self.stop_event.set()
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass

    def get_live_book(self, token_id: str) -> LiveBook | None:
        with self.ws_lock:
            book = self.books.get(str(token_id))
            if book is None:
                return None
        return LiveBook(
            token_id=book.token_id,
            best_bid=book.best_bid,
            best_ask=book.best_ask,
            best_bid_size=book.best_bid_size,
            best_ask_size=book.best_ask_size,
            tick_size=book.tick_size,
            last_update_ts=book.last_update_ts,
            source_event=book.source_event,
        )

    def ensure_assets_subscribed(self, token_ids: list[str]):
        token_ids = [str(t) for t in token_ids if t]
        wanted = set(token_ids)
        if not wanted:
            return

        with self.ws_lock:
            if self.ws is None:
                self.subscribed_token_ids |= wanted
                return

            missing = sorted(wanted - self.subscribed_token_ids)
            if not missing:
                return

            payload = {
                "assets_ids": missing,
                "type": "market",
                "custom_feature_enabled": True,
            }
            try:
                self.ws.send(json.dumps(payload))
                self.subscribed_token_ids |= set(missing)
                audit("market_ws_subscribe", token_ids=missing)
            except Exception as e:
                audit("market_ws_subscribe_error", token_ids=missing, error=str(e))

    def _initial_payload(self):
        return {
            "assets_ids": sorted(self.subscribed_token_ids),
            "type": "market",
            "custom_feature_enabled": True,
        }

    def _run_ws(self):
        attempt = 0
        while not self.stop_event.is_set():
            try:
                payload = self._initial_payload()
                if not payload["assets_ids"]:
                    with self.ws_lock:
                        if self.ws:
                            try:
                                self.ws.close()
                            except Exception:
                                pass
                        self.ws = None
                    attempt = 0
                    time.sleep(1.0)
                    continue

                with self.ws_lock:
                    self.ws = websocket.create_connection(
                        Config.WS_URL_MARKET, timeout=Config.WS_RECV_TIMEOUT_SEC
                    )
                    self.ws.settimeout(Config.WS_RECV_TIMEOUT_SEC)
                    self.ws.send(json.dumps(payload))
                attempt = 0
                self.last_msg_ts = time.time()
                self.last_book_ts = 0.0
                self.last_stale_action_ts = 0.0
                self.stale_resubscribe_count = 0

                audit("market_ws_connected", token_ids=payload["assets_ids"])

                while not self.stop_event.is_set():
                    try:
                        raw = self.ws.recv()
                    except WebSocketTimeoutException:
                        self._watchdog_recover_if_stale()
                        continue
                    self.last_msg_ts = time.time()

                    if raw == "PONG":
                        continue
                    if raw == "PING":
                        try:
                            with self.ws_lock:
                                if self.ws:
                                    self.ws.send("PONG")
                        except Exception:
                            pass
                        continue

                    try:
                        msg = json.loads(raw)
                    except Exception:
                        raw_s = str(raw).strip()
                        if raw_s.upper() == "INVALID OPERATION":
                            now_ts = time.time()
                            if now_ts - self._last_invalid_operation_log_ts >= 20.0:
                                self._last_invalid_operation_log_ts = now_ts
                                audit("market_ws_invalid_operation", payload=raw_s)
                            continue
                        audit("market_ws_non_json", payload=str(raw)[:400])
                        continue

                    self._handle_msg(msg)

            except Exception as e:
                with self.ws_lock:
                    try:
                        if self.ws:
                            self.ws.close()
                    except Exception:
                        pass
                    self.ws = None
                attempt += 1
                delay = min(Config.WS_RECONNECT_INITIAL_SEC * (2 ** (attempt - 1)), Config.WS_RECONNECT_MAX_SEC)
                audit("market_ws_error", error=str(e), reconnect_attempt=attempt, delay_sec=delay)
                time.sleep(delay)

    def _heartbeat_loop(self):
        while not self.stop_event.is_set():
            time.sleep(Config.WS_PING_INTERVAL_SEC)
            try:
                with self.ws_lock:
                    if self.ws:
                        self.ws.send("PING")
            except Exception as e:
                audit("market_ws_ping_error", error=str(e))

    def _watchdog_recover_if_stale(self):
        if not self.subscribed_token_ids:
            return
        now_ts = time.time()
        anchor_ts = self.last_book_ts if self.last_book_ts > 0 else self.last_msg_ts
        if anchor_ts <= 0:
            return
        stale_for = now_ts - anchor_ts
        if stale_for < Config.MARKET_WS_STALE_BOOK_SEC:
            return
        if now_ts - self.last_stale_action_ts < Config.MARKET_WS_STALE_RESUBSCRIBE_SEC:
            return
        self.last_stale_action_ts = now_ts

        payload = self._initial_payload()
        try:
            with self.ws_lock:
                if self.ws:
                    self.ws.send(json.dumps(payload))
            self.stale_resubscribe_count += 1
            audit(
                "market_ws_stale_resubscribe",
                stale_for_sec=round(stale_for, 2),
                count=self.stale_resubscribe_count,
                token_count=len(payload.get("assets_ids", [])),
            )
        except Exception as e:
            audit("market_ws_stale_resubscribe_error", error=str(e))

        if self.stale_resubscribe_count >= Config.MARKET_WS_MAX_STALE_RESUBS:
            raise RuntimeError(
                f"market ws stale watchdog reconnect: stale_for={stale_for:.1f}s "
                f"resubs={self.stale_resubscribe_count}"
            )

    @staticmethod
    def _iter_events(msg):
        if isinstance(msg, list):
            return msg
        if isinstance(msg, dict) and isinstance(msg.get("data"), list):
            return msg["data"]
        if isinstance(msg, dict):
            return [msg]
        return []

    @staticmethod
    def _extract_book_targets(ev: dict) -> list[str]:
        out = []

        for k in ("asset_id", "assetId", "token_id", "tokenId"):
            v = ev.get(k)
            if v:
                out.append(str(v))

        assets_ids = ev.get("assets_ids")
        if isinstance(assets_ids, list):
            out.extend([str(x) for x in assets_ids if x is not None])

        return list(dict.fromkeys(out))

    def _upsert_book(
        self,
        token_id: str,
        best_bid,
        best_ask,
        tick_size,
        event_type: str,
        event_ts=None,
        best_bid_size=None,
        best_ask_size=None,
    ):
        token_id = str(token_id)
        with self.ws_lock:
            book = self.books.get(token_id)
            if book is None:
                book = LiveBook(token_id=token_id)
                self.books[token_id] = book
            bid_val = sf(best_bid, book.best_bid)
            ask_val = sf(best_ask, book.best_ask)
            tick_val = sf(tick_size, book.tick_size) or 0.01
            ts_val = ms_to_ts(event_ts) or time.time()
            book.best_bid = bid_val
            book.best_ask = ask_val
            book.tick_size = tick_val
            book.last_update_ts = ts_val
            self.last_book_ts = time.time()
            self.stale_resubscribe_count = 0
            book.source_event = event_type
            if best_bid_size is not None:
                book.best_bid_size = float(best_bid_size)
            if best_ask_size is not None:
                book.best_ask_size = float(best_ask_size)

    def _handle_msg(self, msg):
        for ev in self._iter_events(msg):
            event_type = str(ev.get("event_type") or ev.get("type") or "").lower()

            # best_bid_ask event
            if event_type == "best_bid_ask":
                token_ids = self._extract_book_targets(ev)
                if not token_ids:
                    continue

                best_bid = ev.get("best_bid")
                best_ask = ev.get("best_ask")
                tick_size = ev.get("tick_size")
                event_ts = ev.get("timestamp") or ev.get("ts")

                for token_id in token_ids:
                    self._upsert_book(token_id, best_bid, best_ask, tick_size, event_type, event_ts)
                continue

            # full book snapshot/update event
            if event_type == "book":
                token_ids = self._extract_book_targets(ev)
                bids = ev.get("bids") or []
                asks = ev.get("asks") or []

                best_bid = _best_bid_from_levels(bids)
                best_ask = _best_ask_from_levels(asks)
                bid_sz = _size_at_price(bids, best_bid)
                ask_sz = _size_at_price(asks, best_ask)
                tick_size = ev.get("tick_size")
                event_ts = ev.get("timestamp") or ev.get("ts")

                for token_id in token_ids:
                    self._upsert_book(
                        token_id, best_bid, best_ask, tick_size, event_type, event_ts, bid_sz, ask_sz
                    )
                continue

            # fallback: sometimes payloads contain direct best bid/ask fields without event_type
            if ("best_bid" in ev or "best_ask" in ev) and ("asset_id" in ev or "token_id" in ev):
                token_ids = self._extract_book_targets(ev)
                best_bid = ev.get("best_bid")
                best_ask = ev.get("best_ask")
                tick_size = ev.get("tick_size")
                event_ts = ev.get("timestamp") or ev.get("ts")

                for token_id in token_ids:
                    self._upsert_book(token_id, best_bid, best_ask, tick_size, "best_bid_ask_fallback", event_ts)


def _normalize_api_creds(raw) -> dict:
    """Normalize py_clob_client API creds to a single dict for user WS auth."""
    if isinstance(raw, dict):
        return {
            "api_key": raw.get("apiKey") or raw.get("api_key"),
            "secret": raw.get("secret"),
            "passphrase": raw.get("passphrase"),
        }
    return {
        "api_key": getattr(raw, "api_key", None) or getattr(raw, "apiKey", None),
        "secret": getattr(raw, "secret", None),
        "passphrase": getattr(raw, "passphrase", None),
    }

class Trader:
    def __init__(self):
        private_key = os.getenv(Config.ENV_PRIVATE_KEY, "").strip()
        funder = os.getenv(Config.ENV_FUNDER, "").strip()
        signature_type = int(os.getenv(Config.ENV_SIGNATURE_TYPE, "1").strip())

        if not private_key:
            raise RuntimeError(f"Missing {Config.ENV_PRIVATE_KEY}")
        if not funder:
            raise RuntimeError(f"Missing {Config.ENV_FUNDER}")

        self.client = ClobClient(
            Config.CLOB_HOST,
            key=private_key,
            chain_id=Config.CHAIN_ID,
            signature_type=signature_type,
            funder=funder,
        )
        raw_creds = self.client.create_or_derive_api_creds()
        self.client.set_api_creds(raw_creds)
        self.creds = _normalize_api_creds(raw_creds)

    def get_open_orders(self):
        return self.client.get_orders(OpenOrderParams())

    def cancel_all(self):
        return self.client.cancel_all()

    def cancel_order(self, order_id: str):
        return self.client.cancel(order_id=order_id)

    def get_order(self, order_id: str):
        get_order = getattr(self.client, "get_order", None)
        if get_order is None:
            return None
        return get_order(order_id)

    def get_user_trades(self, token_id: str | None = None, market: str | None = None, after_ms: int | None = None):
        get_trades = getattr(self.client, "get_trades", None)
        if get_trades is None or TradeParams is None:
            return None
        params = TradeParams(asset_id=token_id, market=market, after=after_ms)
        return get_trades(params)

    def get_conditional_token_balance_allowance(self, token_id: str) -> tuple[Optional[float], Optional[float]]:
        get_balance_allowance = getattr(self.client, "get_balance_allowance", None)
        if get_balance_allowance is None or BalanceAllowanceParams is None or AssetType is None:
            return None, None
        try:
            result = get_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=str(token_id))
            )
            if not isinstance(result, dict):
                return None, None
            raw_balance = result.get("balance")
            raw_allowance = result.get("allowance")

            def _to_units(v):
                if v in (None, ""):
                    return None
                try:
                    if isinstance(v, str) and v.startswith("0x"):
                        return int(v, 16) / 1_000_000.0
                    # Polymarket balance/allowance values are typically in 6-decimal base units.
                    # Always scale integer-like values down to token units; keep explicit decimals as-is.
                    if isinstance(v, str):
                        s = v.strip()
                        if "." in s:
                            return float(s)
                        return int(s) / 1_000_000.0
                    if isinstance(v, int):
                        return v / 1_000_000.0
                    fv = float(v)
                    if isinstance(v, float) and not fv.is_integer():
                        return fv
                    return int(fv) / 1_000_000.0
                except Exception:
                    return sf(v)

            return _to_units(raw_balance), _to_units(raw_allowance)
        except Exception:
            return None, None

    def get_live_book_rest(self, token_id: str) -> Optional[LiveBook]:
        """Fallback top-of-book via REST when market WS is missing or stale."""
        try:
            ob = self.client.get_order_book(token_id)
            if ob is None:
                return None
            bids = getattr(ob, "bids", None) or []
            asks = getattr(ob, "asks", None) or []
            best_bid = _best_bid_from_levels(bids)
            best_ask = _best_ask_from_levels(asks)
            bid_sz = _size_at_price(bids, best_bid)
            ask_sz = _size_at_price(asks, best_ask)
            tick_size = sf(getattr(ob, "tick_size", None), 0.01) or 0.01
            return LiveBook(
                token_id=str(token_id),
                best_bid=best_bid,
                best_ask=best_ask,
                best_bid_size=bid_sz,
                best_ask_size=ask_sz,
                tick_size=tick_size,
                last_update_ts=time.time(),
                source_event="rest_fallback",
            )
        except Exception:
            return None

    def get_live_book_synthetic(self, token_id: str) -> Optional[LiveBook]:
        """DRY_RUN-only fallback from last trade price when no usable book exists."""
        try:
            px = sf(self.client.get_last_trade_price(token_id))
            if px is None or not (0.0 < px < 1.0):
                return None
            tick_size = sf(self.client.get_tick_size(token_id), 0.01) or 0.01
            return LiveBook(
                token_id=str(token_id),
                best_bid=px,
                best_ask=px,
                tick_size=tick_size,
                last_update_ts=time.time(),
                source_event="synthetic_last_trade",
            )
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, OSError):
            return None

    def get_balance_usdc(self) -> Optional[float]:
        if BalanceAllowanceParams is not None and AssetType is not None:
            try:
                result = self.client.get_balance_allowance(
                    BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
                )
                if result and isinstance(result, dict):
                    raw = result.get("balance", result.get("usdc", 0)) or 0
                    return round(int(raw) / 1_000_000, 2)
            except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, OSError):
                pass
        funder = os.getenv(Config.ENV_FUNDER, "").strip()
        return _get_usdc_balance_polygon_rpc(funder)

    def buy_market(self, token_id: str, usdc_amount: float, worst_price: float, order_type: OrderType | None = None):
        ot = cast(OrderType, order_type if order_type is not None else Config.ENTRY_ORDER_TYPE)
        order = MarketOrderArgs(
            token_id=token_id,
            amount=usdc_amount,
            side=BUY,
            price=worst_price,
            order_type=ot,
        )
        signed = self.client.create_market_order(order)
        return self.client.post_order(signed, ot)

    def buy_fok(self, token_id: str, usdc_amount: float, worst_price: float):
        return self.buy_market(token_id, usdc_amount, worst_price, OrderType.FOK)

    def sell_market(
        self, token_id: str, shares: float, worst_price: float, order_type: OrderType = None
    ) -> dict:
        """Sell shares via market order. Uses FOK by default; pass OrderType.FAK for partial fills.
        Per Polymarket docs: FOK = fill entirely or cancel; FAK = fill what's available, cancel rest."""
        ot = cast(OrderType, order_type or Config.EXIT_ORDER_TYPE)
        order = MarketOrderArgs(
            token_id=token_id,
            amount=shares,
            side=SELL,
            price=worst_price,
            order_type=ot,
        )
        signed = self.client.create_market_order(order)  # auto-resolves tick_size, neg_risk
        return self.client.post_order(signed, ot)


# ============================================================
# MARKET PARSING
# ============================================================

def parse_maybe_json(value, default):
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return default
        try:
            return json.loads(s)
        except Exception:
            return default
    return default


def _extract_btc_5m_reference_price(raw_obj: dict) -> float | None:
    """Prefer the explicit BTC 5m reference/strike used by Polymarket for up/down markets."""
    for k in ("priceToBeat", "price_to_beat", "referencePrice", "reference_price", "targetPrice", "target_price"):
        v = raw_obj.get(k)
        if v in (None, "", 0, "0"):
            continue
        try:
            num = float(str(v).replace(",", ""))
            if 10_000 <= num <= 1_000_000:
                return num
        except Exception:
            pass
    event_meta = raw_obj.get("eventMetadata")
    if isinstance(event_meta, str):
        event_meta = parse_maybe_json(event_meta, {})
    if isinstance(event_meta, dict):
        for k in ("priceToBeat", "price_to_beat", "referencePrice", "targetPrice"):
            v = event_meta.get(k)
            if v in (None, "", 0, "0"):
                continue
            try:
                num = float(str(v).replace(",", ""))
                if 10_000 <= num <= 1_000_000:
                    return num
            except Exception:
                pass
    return None


def _extract_btc_5m_start_time(raw_obj: dict) -> datetime | None:
    """Prefer the actual 5m window start time, not the market creation/startDate metadata."""
    for k in ("eventStartTime", "startTime"):
        v = raw_obj.get(k)
        if not v:
            continue
        try:
            if isinstance(v, (int, float)):
                ts = float(v)
                if ts > 1e12:
                    ts /= 1000.0
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            if isinstance(v, str):
                s = v.strip()
                if not s:
                    continue
                try:
                    ts = float(s)
                    if ts > 1e12:
                        ts /= 1000.0
                    return datetime.fromtimestamp(ts, tz=timezone.utc)
                except Exception:
                    return parse_iso(s)
        except Exception:
            pass
    return None


def parse_market(raw: dict) -> dict | None:
    try:
        slug = str(raw.get("slug", ""))
        if not slug.startswith(Config.MARKET_SLUG_PREFIX):
            return None
        question = str(raw.get("question", ""))
        end_raw = raw.get("endDate") or raw.get("endDateIso")
        if not end_raw:
            return None
        end_time = parse_iso(str(end_raw))
        start_raw = raw.get("startDate") or raw.get("startDateIso")
        start_time = _extract_btc_5m_start_time(raw) or (
            parse_iso(str(start_raw)) if start_raw else end_time - timedelta(seconds=BTC_5M_WINDOW_SEC)
        )

        token_map = {}
        tokens_arr = raw.get("tokens") or []
        for t in tokens_arr:
            outcome = str(t.get("outcome", "")).strip().lower()
            tid = t.get("tokenId") or t.get("token_id") or t.get("clobTokenId") or t.get("id")
            if not tid:
                continue
            if outcome in {"yes", "up"}:
                token_map["yes"] = {"token_id": str(tid)}
            elif outcome in {"no", "down"}:
                token_map["no"] = {"token_id": str(tid)}

        clob_ids = parse_maybe_json(raw.get("clobTokenIds"), [])
        outcomes = parse_maybe_json(raw.get("outcomes"), [])
        if isinstance(clob_ids, list) and isinstance(outcomes, list):
            for i, out_name in enumerate(outcomes):
                out = str(out_name).strip().lower()
                if out == "up":
                    out = "yes"
                elif out == "down":
                    out = "no"
                if out in {"yes", "no"} and i < len(clob_ids) and out not in token_map:
                    token_map[out] = {"token_id": str(clob_ids[i])}

        return {
            "market_id": str(raw.get("id") or raw.get("conditionId") or ""),
            "condition_id": str(raw.get("conditionId") or ""),
            "slug": slug,
            "question": question,
            "start_time": start_time,
            "end_time": end_time,
            "target_price": _extract_btc_5m_reference_price(raw),
            "tokens": token_map,
        }
    except Exception:
        return None


# ============================================================
# BOOK / DECISION
# ============================================================

def live_book_to_dict(book: LiveBook | None) -> dict | None:
    if book is None:
        return None
    return {
        "bids": [{"price": book.best_bid}] if book.best_bid is not None else [],
        "asks": [{"price": book.best_ask}] if book.best_ask is not None else [],
        "tick_size": book.tick_size,
        "last_update_ts": book.last_update_ts,
        "source_event": book.source_event,
    }

def top_of_book(book: dict):
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    best_bid = _best_bid_from_levels(bids)
    best_ask = _best_ask_from_levels(asks)
    tick = sf(book.get("tick_size"), 0.01) or 0.01
    return best_bid, best_ask, tick


def format_bot_view(yes_book: LiveBook | None, no_book: LiveBook | None, chosen_side: str | None = None) -> str:
    yes_bid = yes_ask = no_bid = no_ask = None
    yes_src = getattr(yes_book, "source_event", None) or "na"
    no_src = getattr(no_book, "source_event", None) or "na"

    yes_dict = live_book_to_dict(yes_book)
    if yes_dict:
        yes_bid, yes_ask, _ = top_of_book(yes_dict)

    no_dict = live_book_to_dict(no_book)
    if no_dict:
        no_bid, no_ask, _ = top_of_book(no_dict)

    chosen = chosen_side or "na"
    return (
        f"Bot view: yes={_fmt_num(yes_bid)}/{_fmt_num(yes_ask)} src={yes_src} "
        f"no={_fmt_num(no_bid)}/{_fmt_num(no_ask)} src={no_src} chosen={chosen}"
    )


def midpoint(book: dict) -> float | None:
    bid, ask, _ = top_of_book(book)
    if bid is not None and ask is not None:
        return (bid + ask) / 2.0
    if Config.MIDPOINT_REQUIRE_BID_AND_ASK:
        return None
    if ask is not None:
        return float(ask)
    if bid is not None:
        return float(bid)
    return None


def spread(book: dict) -> float | None:
    bid, ask, _ = top_of_book(book)
    if bid is not None and ask is not None:
        return ask - bid
    if Config.MIDPOINT_REQUIRE_BID_AND_ASK:
        return None
    if bid is not None or ask is not None:
        return float(Config.ONE_SIDED_SYNTHETIC_SPREAD)
    return None


def _fmt_num(x, digits: int = 3) -> str:
    if x is None:
        return "na"
    try:
        return f"{float(x):.{digits}f}"
    except Exception:
        return "na"


def seconds_to_close(market: dict) -> float:
    return (market["end_time"] - utc_now()).total_seconds()


def poll_seconds_for_time_left(seconds_left: float | None, has_position: bool = False) -> float:
    if seconds_left is None:
        return Config.POLL_SECONDS
    if seconds_left <= Config.FINAL_POLL_WINDOW_SEC:
        return Config.FINAL_POLL_SECONDS
    if seconds_left <= Config.HOT_POLL_WINDOW_SEC:
        return Config.POSITION_HOT_POLL_SEC if has_position else Config.HOT_POLL_SECONDS
    return Config.POLL_SECONDS


def get_objective_price(market: dict, binance: BinanceClient) -> tuple[float | None, str]:
    target_price = market.get("target_price")
    minute_open = binance.get_price_at_minute_open(market["start_time"])
    if target_price is not None:
        if minute_open is None or abs(target_price - minute_open) <= 2000:
            return target_price, "polymarket_price_to_beat"
        return minute_open, "binance_minute_open_target_rejected"
    if minute_open is not None:
        return minute_open, "binance_minute_open"
    return None, "unavailable"


def in_entry_window(market: dict) -> bool:
    s = seconds_to_close(market)
    return Config.ENTRY_WINDOW_MIN_SEC <= s <= Config.ENTRY_WINDOW_MAX_SEC


def normalized_trading_strategy(raw: str | None = None) -> str | None:
    """Return momentum | target_follow | target_fade, or None if unknown (backtest pickSide returns null)."""
    s = (raw if raw is not None else Config.TRADING_STRATEGY).strip().lower()
    if s in {"momentum", "target_fade", "target_follow"}:
        return s
    return None


def pick_side_backtest(
    strategy: str,
    yes_mid: float,
    no_mid: float,
    btc_spot: float | None,
    btc_ref: float | None,
    _fail: Callable[[str], None],
) -> str | None:
    """Mirror backtest.js pickSide (shared engine for BacktestTab / OptimizerTab)."""
    if strategy == "momentum":
        return "yes" if yes_mid >= no_mid else "no"
    if strategy in {"target_follow", "target_fade"}:
        if btc_spot is None or btc_ref is None:
            _fail("btc spot or ref missing for target_follow/target_fade")
            return None
        follow_yes = btc_spot >= btc_ref
        if strategy == "target_follow":
            return "yes" if follow_yes else "no"
        return "no" if follow_yes else "yes"
    _fail(f"unknown strategy {strategy!r}")
    return None


def choose_market(markets: list[dict], traded_slugs: list[str]) -> dict | None:
    candidates = [m for m in markets if in_entry_window(m) and m["slug"] not in traded_slugs]
    if not candidates:
        return None
    # Backtest picks the snapshot closest to entryMid; approximate by time-to-close vs ENTRY_TARGET_SEC.
    target = float(Config.ENTRY_TARGET_SEC)
    return min(candidates, key=lambda m: abs(seconds_to_close(m) - target))


def get_btc_reference_snapshot(market: dict, binance: BinanceClient) -> dict:
    live_btc, live_source = binance.get_live_price_with_source()
    ref_btc, ref_source = get_objective_price(market, binance)
    diff = None
    signed_diff = None
    if live_btc is not None and ref_btc is not None:
        signed_diff = live_btc - ref_btc
        diff = abs(signed_diff)
    return {
        "live_btc": live_btc,
        "ref_btc": ref_btc,
        "btc_diff": diff,
        "signed_btc_diff": signed_diff,
        "live_source": live_source,
        "ref_source": ref_source,
    }


def build_decision(
    market: dict, yes_book: LiveBook, no_book: LiveBook, binance: BinanceClient,
    fail_reason: list | None = None,
) -> dict | None:
    def _fail(msg: str) -> None:
        if fail_reason is not None:
            fail_reason.append(msg)

    if not is_book_fresh(yes_book, Config.ENTRY_MAX_BOOK_AGE_SEC) or not is_book_fresh(no_book, Config.ENTRY_MAX_BOOK_AGE_SEC):
        yes_age = (time.time() - yes_book.last_update_ts) if (yes_book and getattr(yes_book, "last_update_ts", 0) > 0) else None
        no_age = (time.time() - no_book.last_update_ts) if (no_book and getattr(no_book, "last_update_ts", 0) > 0) else None
        _fail(
            f"book stale (yes={f'{yes_age:.1f}s' if yes_age is not None else 'none'} "
            f"no={f'{no_age:.1f}s' if no_age is not None else 'none'} max={Config.ENTRY_MAX_BOOK_AGE_SEC}s)"
        )
        return None

    yes_book_dict = live_book_to_dict(yes_book)
    no_book_dict = live_book_to_dict(no_book)
    if not yes_book_dict or not no_book_dict:
        _fail("book empty or no bid/ask")
        return None

    yes_mid = midpoint(yes_book_dict)
    no_mid = midpoint(no_book_dict)
    yes_bid, yes_ask, yes_tick = top_of_book(yes_book_dict)
    no_bid, no_ask, no_tick = top_of_book(no_book_dict)

    if yes_mid is None or no_mid is None:
        _fail("no midpoint")
        return None
    if yes_ask is None or no_ask is None:
        _fail("no ask")
        return None

    yes_spread = spread(yes_book_dict)
    no_spread = spread(no_book_dict)
    if yes_spread is None or no_spread is None:
        _fail("no spread")
        return None
    # simulateTrade: spread > 0.5 => dead book
    dbs = float(Config.ENTRY_DEAD_BOOK_SPREAD)
    if yes_spread > dbs or no_spread > dbs:
        _fail(f"dead book spread (yes={yes_spread:.3f} no={no_spread:.3f} > {dbs:.2f})")
        return None
    secs_left = seconds_to_close(market)
    spread_cap = (
        Config.MAX_SPREAD_LATE_ENTRY
        if secs_left <= Config.ENTRY_LATE_SPREAD_WINDOW_SEC
        else Config.MAX_SPREAD
    )
    if yes_spread > spread_cap or no_spread > spread_cap:
        _fail(
            f"spread too wide (yes={yes_spread:.3f} no={no_spread:.3f} max={spread_cap:.3f} "
            f"secs_left={secs_left:.0f})"
        )
        return None

    # simulateTrade: ym/nm must be positive; YES+NO mids ~ 1.0
    if yes_mid <= 0 or no_mid <= 0:
        _fail(f"invalid mids (yes_mid={yes_mid:.4f} no_mid={no_mid:.4f})")
        return None
    mid_sum = yes_mid + no_mid
    if mid_sum < 0.8 or mid_sum > 1.2:
        _fail(f"mid sum {mid_sum:.3f} outside [0.8, 1.2] (stale/broken book)")
        return None

    live_btc, live_source = binance.get_live_price_with_source()
    objective_price, ref_source = get_objective_price(market, binance)
    strat = normalized_trading_strategy()
    if strat is None:
        _fail(f"unknown TRADING_STRATEGY {Config.TRADING_STRATEGY!r} (use momentum|target_follow|target_fade)")
        return None
    side = pick_side_backtest(strat, yes_mid, no_mid, live_btc, objective_price, _fail)
    if side is None:
        return None

    if live_btc is None or objective_price is None:
        _fail("btc price missing (Binance or minute open)")
        return None

    btc_diff = abs(live_btc - objective_price)
    if btc_diff < Config.MIN_BTC_PRICE_DIFF:
        _fail(f"btc diff too small ({btc_diff:.1f} < {Config.MIN_BTC_PRICE_DIFF})")
        return None

    signed_btc_diff = live_btc - objective_price

    if side == "yes":
        token_id = market["tokens"]["yes"]["token_id"]
        ask = yes_ask
        bid = yes_bid
        tick = yes_tick
        chosen_mid = yes_mid
    else:
        token_id = market["tokens"]["no"]["token_id"]
        ask = no_ask
        bid = no_bid
        tick = no_tick
        chosen_mid = no_mid

    if ask is None:
        _fail("ask None")
        return None
    if bid is None:
        _fail("bid None")
        return None
    if chosen_mid <= 0 or chosen_mid >= 1:
        _fail(f"invalid entry mid {chosen_mid:.4f} (simulateTrade)")
        return None
    # simulateTrade: !relaxBounds && (entryMid < priceMin || entryMid > priceMax)
    # Live hardening: also gate on executable ask, so fills cannot exceed configured bounds
    # even when mid is still in-range.
    if not Config.RELAX_PRICE_BOUNDS:
        if not (Config.MIN_SHARE_PRICE <= chosen_mid <= Config.MAX_SHARE_PRICE):
            _fail(
                f"mid {chosen_mid:.3f} outside [{Config.MIN_SHARE_PRICE}, {Config.MAX_SHARE_PRICE}] "
                "(relax_bounds=false)"
            )
            return None
        if not (Config.MIN_SHARE_PRICE <= ask <= Config.MAX_SHARE_PRICE):
            _fail(
                f"ask {ask:.3f} outside [{Config.MIN_SHARE_PRICE}, {Config.MAX_SHARE_PRICE}] "
                "(relax_bounds=false)"
            )
            return None
    elif not (0.01 <= ask <= 0.99):
        _fail(f"ask {ask:.3f} outside [0.01, 0.99] (relax_bounds=true)")
        return None

    chosen_live = yes_book if side == "yes" else no_book
    if (
        Config.ENTRY_MIN_BEST_BID_SIZE_SHARES > 0
        and chosen_live is not None
        and getattr(chosen_live, "source_event", None) != "synthetic_last_trade"
    ):
        bs = chosen_live.best_bid_size
        if bs is None:
            _fail("best bid depth unknown (need L2/rest book with sizes)")
            return None
        if bs + 1e-9 < Config.ENTRY_MIN_BEST_BID_SIZE_SHARES:
            _fail(
                f"best bid size too small ({bs:.2f} < {Config.ENTRY_MIN_BEST_BID_SIZE_SHARES} shares)"
            )
            return None

    worst_buy = min(0.99, ask + Config.BUY_WORST_SLIPPAGE)
    worst_buy = round_tick(ceil_to_tick(worst_buy, tick), tick)

    est_shares = Config.STAKE_USDC / ask
    # Stored for logs/state only; in-position exits use STOP_LOSS_PCT vs entry (mid) only.
    stop_price = round_tick(floor_to_tick(Config.PRE_CLOSE_CUT_LOSS_THRESHOLD, tick), tick)
    if bid <= stop_price:
        _fail(f"entry bid {bid:.3f} at/below {stop_price:.3f} (weak odds vs resolution hold band)")
        return None

    return {
        "side": side,
        "token_id": token_id,
        "ask": ask,
        "bid": bid,
        "tick": tick,
        "worst_buy": worst_buy,
        "est_shares": est_shares,
        "ask_size": chosen_live.best_ask_size if chosen_live is not None else None,
        "bid_size": chosen_live.best_bid_size if chosen_live is not None else None,
        "stop_price": stop_price,
        "entry_strategy": strat,
        "btc_live": live_btc,
        "btc_ref": objective_price,
        "btc_diff": btc_diff,
        "signed_btc_diff": signed_btc_diff,
        "btc_live_source": live_source,
        "btc_ref_source": ref_source,
        "yes_mid": yes_mid,
        "no_mid": no_mid,
        "yes_book_age_sec": time.time() - yes_book.last_update_ts,
        "no_book_age_sec": time.time() - no_book.last_update_ts,
    }

# ============================================================
# RISK
# ============================================================

# Session start snapshot: cash + positions value; used for session_portfolio_pnl and optional portfolio fraction halt.
_portfolio_reference_total: float | None = None
_last_portfolio_halt_check_ts: float = 0.0
_last_portfolio_halt_check_pv: float | None = None


def _invalidate_portfolio_halt_cache() -> None:
    """Next portfolio halt check will refresh estimate (e.g. after exit / PnL change)."""
    global _last_portfolio_halt_check_ts, _last_portfolio_halt_check_pv
    _last_portfolio_halt_check_ts = 0.0
    _last_portfolio_halt_check_pv = None


def _portfolio_value_for_halt_throttled(trader: "Trader", st: RuntimeState) -> float | None:
    """Refresh portfolio estimate at most every PORTFOLIO_HALT_CHECK_MIN_INTERVAL_SEC."""
    global _last_portfolio_halt_check_ts, _last_portfolio_halt_check_pv
    now = time.time()
    interval = Config.PORTFOLIO_HALT_CHECK_MIN_INTERVAL_SEC
    if (
        _last_portfolio_halt_check_pv is not None
        and interval > 0
        and (now - _last_portfolio_halt_check_ts) < interval
    ):
        return _last_portfolio_halt_check_pv
    try:
        pv, _, _, _ = estimate_portfolio_usdc(trader, st)
    except Exception:
        pv = None
    _last_portfolio_halt_check_ts = now
    _last_portfolio_halt_check_pv = pv
    return pv


def rotate_and_check_limits(st: RuntimeState, trader: "Trader | None" = None) -> bool:
    portfolio_halt_msg: str | None = None
    if (
        Config.HALT_ON_PORTFOLIO_MIN_FRACTION
        and trader
        and _portfolio_reference_total is not None
        and _portfolio_reference_total > 0
        and Config.PORTFOLIO_MIN_FRACTION_OF_REF > 0
    ):
        pv = _portfolio_value_for_halt_throttled(trader, st)
        if pv is not None:
            floor = _portfolio_reference_total * Config.PORTFOLIO_MIN_FRACTION_OF_REF
            if pv <= floor:
                portfolio_halt_msg = (
                    f"portfolio {pv:.2f} <= {floor:.2f} "
                    f"(ref {_portfolio_reference_total:.2f} * {Config.PORTFOLIO_MIN_FRACTION_OF_REF})"
                )

    with _state_lock:
        rotate_pnl_day_if_needed(st)
        # All risk rotation off (no portfolio floor either): clear halt and continue.
        if not Config.HALT_ON_RISK_LIMITS and not Config.HALT_ON_PORTFOLIO_MIN_FRACTION:
            if st.halted:
                st.halted = False
                st.halt_reason = None
                _save_state_unlocked(st)
            return True
        # Portfolio floor only: no cash / book-PnL halts.
        if not Config.HALT_ON_RISK_LIMITS:
            if st.halted:
                return False
            if portfolio_halt_msg:
                _halt_bot_unlocked(st, f"portfolio fraction halt: {portfolio_halt_msg}")
                return False
            return True
        if st.halted:
            return False
        if portfolio_halt_msg:
            _halt_bot_unlocked(st, f"portfolio fraction halt: {portfolio_halt_msg}")
            return False
    return True

def record_exit_result(st: RuntimeState, pnl: float) -> None:
    with _state_lock:
        rotate_pnl_day_if_needed(st)
        st.realized_pnl_today += pnl
        st.realized_pnl_total += pnl
        if pnl < 0:
            st.consecutive_losses += 1
        else:
            st.consecutive_losses = 0
        _save_state_unlocked(st)
        pnl_today, pnl_total, losses = st.realized_pnl_today, st.realized_pnl_total, st.consecutive_losses
    _invalidate_portfolio_halt_cache()
    audit("pnl_recorded", pnl=pnl, realized_pnl_today=pnl_today, realized_pnl_total=pnl_total, consecutive_losses=losses)


# ============================================================
# USER WS RECONCILIATION
# ============================================================

class UserChannelReconciler:
    def __init__(self, trader: Trader, st: RuntimeState):
        self.trader = trader
        self.state = st
        self.ws = None
        self.ws_thread = None
        self.ws_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.subscribed_markets = set()
        self.heartbeat_thread = None
        self._last_invalid_operation_log_ts = 0.0

    def start(self):
        self.ws_thread = threading.Thread(target=self._run_ws, daemon=True)
        self.ws_thread.start()

        self.heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self.heartbeat_thread.start()

    def stop(self):
        self.stop_event.set()
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass

    def ensure_market_subscription(self, condition_id: str):
        with self.ws_lock:
            if not self.ws:
                return
            if condition_id in self.subscribed_markets:
                return
            msg = {"markets": [condition_id], "operation": "subscribe"}
            try:
                self.ws.send(json.dumps(msg))
                self.subscribed_markets.add(condition_id)
                audit("ws_subscribe_market", condition_id=condition_id)
            except Exception as e:
                audit("ws_subscribe_error", condition_id=condition_id, error=str(e))

    def _subscription_payload(self):
        markets = []
        pos = get_position(self.state)
        if pos:
            markets.append(pos.condition_id)
        po = get_pending_order(self.state)
        if po:
            markets.append(po.condition_id)
        markets = sorted(set(markets))
        self.subscribed_markets = set(markets)
        c = self.trader.creds
        return {
            "auth": {
                "apiKey": c.get("api_key") or c.get("apiKey"),
                "secret": c.get("secret"),
                "passphrase": c.get("passphrase"),
            },
            "markets": markets,
            "type": "user",
        }

    def _run_ws(self):
        attempt = 0
        while not self.stop_event.is_set():
            try:
                sub = self._subscription_payload()
                if not sub["markets"]:
                    with self.ws_lock:
                        if self.ws:
                            try:
                                self.ws.close()
                            except Exception:
                                pass
                        self.ws = None
                    attempt = 0
                    time.sleep(1.0)
                    continue

                with self.ws_lock:
                    self.ws = websocket.create_connection(
                        Config.WS_URL_USER, timeout=Config.WS_RECV_TIMEOUT_SEC
                    )
                    self.ws.settimeout(Config.WS_RECV_TIMEOUT_SEC)
                with self.ws_lock:
                    if self.ws:
                        self.ws.send(json.dumps(sub))
                attempt = 0
                audit("ws_connected", markets=sub["markets"])

                while not self.stop_event.is_set():
                    try:
                        raw = self.ws.recv()
                    except WebSocketTimeoutException:
                        continue
                    if raw == "PONG":
                        continue
                    if raw == "PING":
                        with self.ws_lock:
                            if self.ws:
                                self.ws.send("PONG")
                        continue

                    try:
                        msg = json.loads(raw)
                    except Exception:
                        raw_s = str(raw).strip()
                        if raw_s.upper() == "INVALID OPERATION":
                            now_ts = time.time()
                            if now_ts - self._last_invalid_operation_log_ts >= 20.0:
                                self._last_invalid_operation_log_ts = now_ts
                                audit("ws_invalid_operation", payload=raw_s)
                            continue
                        audit("ws_non_json", payload=str(raw)[:400])
                        continue

                    self._handle_msg(msg)

            except Exception as e:
                with self.ws_lock:
                    try:
                        if self.ws:
                            self.ws.close()
                    except Exception:
                        pass
                    self.ws = None
                attempt += 1
                delay = min(Config.WS_RECONNECT_INITIAL_SEC * (2 ** (attempt - 1)), Config.WS_RECONNECT_MAX_SEC)
                audit("ws_error", error=str(e), reconnect_attempt=attempt, delay_sec=delay)
                time.sleep(delay)

    def _heartbeat_loop(self):
        while not self.stop_event.is_set():
            time.sleep(Config.WS_PING_INTERVAL_SEC)
            with self.ws_lock:
                if self.ws:
                    try:
                        self.ws.send("PING")
                    except Exception as e:
                        audit("ws_ping_error", error=str(e))

    @staticmethod
    def _iter_events(msg):
        if isinstance(msg, list):
            return msg
        if isinstance(msg, dict) and isinstance(msg.get("data"), list):
            return msg["data"]
        if isinstance(msg, dict):
            return [msg]
        return []

    @staticmethod
    def _extract(event, *keys, default=None):
        for k in keys:
            if k in event:
                return event[k]
        return default

    def _handle_msg(self, msg):
        for ev in self._iter_events(msg):
            ev_type = str(self._extract(ev, "type", "event_type", "channel", default="")).lower()
            event_name = str(self._extract(ev, "event", "status", "state", default="")).lower()

            order_id = self._extract(ev, "order_id", "orderID", "id", "orderId")
            condition_id = self._extract(ev, "market", "condition_id", "conditionId")
            price = sf(self._extract(ev, "price", "match_price", "avgPrice"))
            size = sf(self._extract(ev, "size", "matched_size", "size_matched", "amount", "shares"), 0.0)
            usdc_raw = self._extract(ev, "usdc", "notional", "quote_amount", "cost")
            usdc = _to_usdc_dollars(usdc_raw) if usdc_raw is not None else None

            audit("ws_event", raw_type=ev_type, raw_event=event_name, order_id=order_id, condition_id=condition_id)

            po = get_pending_order(self.state)
            if not po:
                continue
            if order_id and po.order_id and str(order_id) != str(po.order_id):
                continue

            # update subscription if needed
            if condition_id and condition_id not in self.subscribed_markets:
                self.ensure_market_subscription(str(condition_id))

            # generic order event handling (Polymarket order type: PLACEMENT, UPDATE, CANCELLATION)
            if ev_type == "order" or ev_type == "cancellation" or event_name in {"live", "placed", "canceled", "cancelled", "cancellation", "confirmed", "failed"}:
                po.status = event_name or ev_type or po.status

                if event_name in {"canceled", "cancelled", "cancellation", "failed", "rejected"} or ev_type == "cancellation":
                    po.final = True
                    po.success = False
                    set_pending_order(self.state, po)
                    audit("order_final_fail", order_id=po.order_id, status=po.status)

                elif event_name in {"confirmed", "filled", "complete", "completed"}:
                    po.final = True
                    po.success = True
                    if price is not None:
                        po.avg_price = price
                    if size:
                        po.matched_shares = size
                    if usdc is not None:
                        po.matched_usdc = usdc
                    set_pending_order(self.state, po)
                    audit("order_final_success", order_id=po.order_id, status=po.status)

            # generic trade event handling
            if ev_type == "trade" or event_name in {"matched", "mined", "confirmed"}:
                if size:
                    po.matched_shares += size
                if usdc is not None:
                    po.matched_usdc += usdc

                if price is not None:
                    if po.avg_price is None or po.matched_shares <= 0:
                        po.avg_price = price
                    else:
                        # approximate weighted update
                        prior_shares = max(po.matched_shares - size, 0.0)
                        denom = prior_shares + size
                        if denom > 0:
                            prior_avg = po.avg_price if po.avg_price is not None else price
                            po.avg_price = ((prior_avg * prior_shares) + (price * size)) / denom

                if event_name == "confirmed":
                    po.final = True
                    po.success = True

                set_pending_order(self.state, po)
                audit(
                    "trade_reconciled",
                    order_id=po.order_id,
                    matched_shares=po.matched_shares,
                    matched_usdc=po.matched_usdc,
                    avg_price=po.avg_price,
                    final=po.final,
                    success=po.success,
                )


# ============================================================
# EXECUTION
# ============================================================

def startup_checks(trader: Trader, st: RuntimeState):
    audit("startup", dry_run=Config.DRY_RUN)

    if not Config.DRY_RUN and Config.MIN_BALANCE_USDC > 0:
        bal = trader.get_balance_usdc()
        if bal is not None and bal < Config.MIN_BALANCE_USDC:
            halt_bot(st, f"balance {bal:.2f} USDC below MIN_BALANCE_USDC {Config.MIN_BALANCE_USDC}")
            raise RuntimeError("Insufficient balance")
        if bal is not None:
            audit("startup_balance_usdc", balance=bal)

    try:
        open_orders = trader.get_open_orders()
        count = len(open_orders) if open_orders else 0
        audit("startup_open_orders", count=count)
        if Config.STARTUP_CANCEL_ALL and count > 0 and not Config.DRY_RUN:
            trader.cancel_all()
            audit("startup_cancel_all", count=count)
            time.sleep(1)
    except Exception as e:
        halt_bot(st, f"startup authenticated check failed: {e}")
        raise

    for attempt in range(max(1, Config.STARTUP_CLOB_OK_MAX_RETRIES)):
        try:
            r = requests.get(f"{Config.CLOB_HOST}/ok", timeout=8)
            r.raise_for_status()
            audit("startup_clob_ok", attempts=attempt + 1)
            break
        except Exception as e:
            if _is_transient_http_error(e) and attempt + 1 < Config.STARTUP_CLOB_OK_MAX_RETRIES:
                delay = min(
                    Config.STARTUP_CLOB_OK_BASE_SEC * (2**attempt),
                    Config.STARTUP_CLOB_OK_MAX_SEC,
                )
                time.sleep(delay + random.uniform(0, 0.12))
                audit("startup_clob_ok_retry", attempt=attempt + 1, error=str(e))
                continue
            halt_bot(st, f"startup clob check failed: {e}")
            raise


def _finalize_recovered_entry_pending(st: RuntimeState, po: PendingOrder, trader: "Trader | None" = None) -> bool:
    if po.action != "ENTRY" or not po.success:
        return False

    avg_price = po.avg_price if po.avg_price is not None else po.worst_price
    if avg_price is None or avg_price <= 0:
        return False

    filled_shares = po.matched_shares if po.matched_shares > 0 else (po.requested_amount / avg_price)
    filled_usdc = po.matched_usdc if po.matched_usdc > 0 else (filled_shares * avg_price)
    stop_price = po.stop_price
    if stop_price is None:
        stop_price = round_tick(floor_to_tick(Config.PRE_CLOSE_CUT_LOSS_THRESHOLD, 0.01), 0.01)

    market_end_iso = po.market_end_iso
    if not market_end_iso:
        return False

    pos = LivePosition(
        market_slug=po.market_slug,
        market_id=po.market_id or po.condition_id,
        condition_id=po.condition_id,
        token_id=po.token_id,
        side=po.side,
        entry_time_iso=po.created_at_iso,
        market_end_iso=market_end_iso,
        entry_price_est=avg_price,
        shares_requested_est=filled_shares,
        spent_usdc_requested=po.requested_amount,
        stop_price=stop_price,
        target_price=po.target_price,
        entry_strategy=normalized_trading_strategy(getattr(po, "entry_strategy", None)),
        entry_order_id=po.order_id,
        entry_status=po.status,
        filled_shares=filled_shares,
        filled_usdc=filled_usdc,
        avg_fill_price=avg_price,
        fill_confirmed=True,
    )
    set_position(st, pos)
    add_traded_slug(st, po.market_slug)
    set_pending_order(st, None)
    if trader is not None and not Config.DRY_RUN:
        need = max(float(filled_shares), Config.MIN_EXIT_SHARES)
        if not _wait_entry_token_balance(
            trader,
            po.token_id,
            need,
            Config.ENTRY_POST_FILL_BALANCE_WAIT_SEC,
            Config.ENTRY_POST_FILL_BALANCE_POLL_SEC,
        ):
            audit(
                "entry_post_fill_balance_wait_timeout",
                market_slug=po.market_slug,
                need_shares=need,
                source="recovered_entry",
            )
            log(
                f"Note: conditional balance not yet >= {need:.4f} after recovered entry "
                f"({po.market_slug}); exit path will retry on allowance errors."
            )
    audit(
        "entry_recovered_position",
        market_slug=po.market_slug,
        order_id=po.order_id,
        filled_shares=filled_shares,
        avg_fill_price=avg_price,
    )
    log(
        f"Recovered live position: {po.market_slug} | side={po.side} avg={avg_price:.3f} "
        f"shares={filled_shares:.4f}"
    )
    if trader is not None:
        _log_wallet_balance(trader)
        _log_portfolio_snapshot(trader, st, note="after_recovered_entry")
    return True


def _recover_entry_after_timeout(market: dict, d: dict, trader: Trader, st: RuntimeState) -> str:
    po = get_pending_order(st)
    if not po or po.action != "ENTRY" or not po.order_id:
        return "unknown"

    try:
        order = trader.get_order(po.order_id)
        if isinstance(order, dict):
            status = str(_pick(order, "status", "state", "order_status", "orderStatus", default="")).lower()
            matched_shares = sf(_pick(order, "size_matched", "matched_size", "filled_size", "filledSize", "matchedSize"), 0.0) or 0.0
            matched_usdc = _to_usdc_dollars(_pick(order, "matched_usdc", "filled_amount", "filledAmount", "notional", "usdc")) or 0.0
            avg_price = sf(_pick(order, "avg_price", "avgPrice", "price"), None)
            if avg_price is None and matched_shares > 0 and matched_usdc > 0:
                avg_price = matched_usdc / matched_shares

            if status in {"filled", "matched", "complete", "completed", "confirmed"} or matched_shares > 0:
                po.status = status or "recovered_filled"
                po.final = True
                po.success = True
                po.matched_shares = matched_shares if matched_shares > 0 else d["est_shares"]
                po.avg_price = avg_price if avg_price is not None else d["ask"]
                po.matched_usdc = matched_usdc if matched_usdc > 0 else (po.matched_shares * po.avg_price)
                set_pending_order(st, po)
                audit(
                    "entry_timeout_recovered_filled",
                    order_id=po.order_id,
                    status=po.status,
                    matched_shares=po.matched_shares,
                    avg_price=po.avg_price,
                    source="get_order",
                )
                log(
                    f"Recovered entry after timeout: {market['slug']} | shares={po.matched_shares:.4f} "
                    f"avg={po.avg_price:.3f} source=get_order"
                )
                return "filled" if _finalize_recovered_entry_pending(st, po, trader) else "unknown"

            if status in {"canceled", "cancelled", "rejected", "failed", "expired"}:
                set_pending_order(st, None)
                set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
                audit("entry_timeout_recovered_not_filled", order_id=po.order_id, status=status, source="get_order")
                return "cleared"
    except Exception as e:
        audit("entry_timeout_order_lookup_failed", order_id=po.order_id, error=str(e))

    try:
        created_at = parse_iso(po.created_at_iso)
        after_ms = int((created_at - timedelta(minutes=2)).timestamp() * 1000)
        trades = trader.get_user_trades(token_id=po.token_id, market=po.condition_id, after_ms=after_ms) or []
        total_shares = 0.0
        total_notional = 0.0
        for trade in trades:
            if not isinstance(trade, dict):
                continue
            trade_order_id = _pick(trade, "order_id", "orderID", "taker_order_id", "maker_order_id")
            if trade_order_id and str(trade_order_id) != str(po.order_id):
                continue
            shares = sf(_pick(trade, "size", "amount", "matched_size", "shares"), 0.0) or 0.0
            price = sf(_pick(trade, "price", "match_price", "avgPrice"), None)
            if shares <= 0 or price is None:
                continue
            total_shares += shares
            total_notional += shares * price

        if total_shares > 0:
            po.status = "recovered_from_trades"
            po.final = True
            po.success = True
            po.matched_shares = total_shares
            po.avg_price = total_notional / total_shares
            po.matched_usdc = total_notional
            set_pending_order(st, po)
            audit(
                "entry_timeout_recovered_filled",
                order_id=po.order_id,
                status=po.status,
                matched_shares=po.matched_shares,
                avg_price=po.avg_price,
                source="get_trades",
            )
            log(
                f"Recovered entry after timeout: {market['slug']} | shares={po.matched_shares:.4f} "
                f"avg={po.avg_price:.3f} source=get_trades"
            )
            return "filled" if _finalize_recovered_entry_pending(st, po, trader) else "unknown"
    except Exception as e:
        audit("entry_timeout_trade_lookup_failed", order_id=po.order_id, error=str(e))

    try:
        open_orders = trader.get_open_orders() or []
        still_open = any(
            str(_pick(order, "id", "orderID", "order_id", default="")) == str(po.order_id)
            for order in open_orders
            if isinstance(order, dict)
        )
        if still_open:
            try:
                trader.cancel_order(po.order_id)
                audit("entry_timeout_open_order_cancelled", order_id=po.order_id)
            except Exception as e:
                audit("entry_timeout_open_order_cancel_failed", order_id=po.order_id, error=str(e))
            set_pending_order(st, None)
            set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
            log(f"Entry timed out but remained open; cancelled {market['slug']} and continuing.")
            return "cleared"
    except Exception as e:
        audit("entry_timeout_open_orders_lookup_failed", order_id=po.order_id, error=str(e))

    return "unknown"


def _simulate_dry_entry_order(d: dict) -> tuple[bool, float, float, float | None, str, str]:
    """Simulate entry using FOK first, then optional FAK, from top-of-book ask size."""
    ask = sf(d.get("ask"))
    if ask is None or ask <= 0:
        return False, 0.0, 0.0, None, "dry_run_no_ask", "missing ask"
    wanted_shares = Config.STAKE_USDC / ask
    ask_size = sf(d.get("ask_size"), None)
    size_known = ask_size is not None and ask_size >= 0
    available_shares = max(0.0, ask_size) if size_known else 0.0

    if size_known and available_shares + 1e-9 >= wanted_shares:
        return True, wanted_shares, Config.STAKE_USDC, ask, "dry_run_fok_filled", ""

    if Config.ENTRY_FOK_THEN_FAK and size_known and available_shares > 0:
        filled_shares = min(wanted_shares, available_shares)
        filled_usdc = filled_shares * ask
        status = "dry_run_fak_partial" if filled_shares + 1e-9 < wanted_shares else "dry_run_fak_filled"
        return True, filled_shares, filled_usdc, ask, status, ""

    if not size_known:
        return False, 0.0, 0.0, None, "dry_run_fok_unfilled", "best ask size unknown"
    return False, 0.0, 0.0, None, "dry_run_fok_unfilled", "insufficient top ask liquidity"


def place_entry(market: dict, d: dict, trader: Trader, st: RuntimeState, reconciler: UserChannelReconciler) -> bool:
    if not Config.DRY_RUN and Config.MIN_BALANCE_USDC > 0:
        bal = trader.get_balance_usdc()
        if bal is not None and bal < Config.STAKE_USDC + Config.MIN_BALANCE_USDC:
            audit("entry_skipped_low_balance", market_slug=market["slug"], balance=bal, required=Config.STAKE_USDC + Config.MIN_BALANCE_USDC)
            return False

    audit(
        "entry_attempt",
        market_slug=market["slug"],
        side=d["side"],
        token_id=d["token_id"],
        ask=d["ask"],
        worst_buy=d["worst_buy"],
        btc_diff=d["btc_diff"],
    )

    if Config.DRY_RUN:
        ok, matched_shares, matched_usdc, avg_price, dry_status, dry_err = _simulate_dry_entry_order(d)
        if not ok:
            append_csv(
                "ENTRY_FAIL",
                market["slug"],
                d["side"],
                d["token_id"],
                d["ask"],
                None,
                Config.STAKE_USDC,
                None,
                dry_status,
                dry_err,
            )
            audit(
                "entry_rejected_dry_run_liquidity",
                market_slug=market["slug"],
                status=dry_status,
                reason=dry_err,
                ask=d.get("ask"),
                ask_size=d.get("ask_size"),
                wanted_shares=d.get("est_shares"),
            )
            set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
            return False
        fake_order_id = f"DRY-{int(time.time() * 1000)}"
        po = PendingOrder(
            order_id=fake_order_id,
            market_slug=market["slug"],
            market_id=market["market_id"],
            condition_id=market["condition_id"],
            token_id=d["token_id"],
            side=d["side"],
            action="ENTRY",
            created_at_iso=dt_to_iso(utc_now()),
            requested_amount=Config.STAKE_USDC,
            worst_price=d["worst_buy"],
            status=dry_status,
            matched_shares=matched_shares,
            matched_usdc=matched_usdc,
            avg_price=avg_price,
            market_end_iso=dt_to_iso(market["end_time"]),
            stop_price=d["stop_price"],
            target_price=d.get("btc_ref"),
            entry_strategy=d.get("entry_strategy"),
            final=True,
            success=True,
        )
        set_pending_order(st, po)
        reconciler.ensure_market_subscription(market["condition_id"])
        finalize_entry_from_pending(st, d, market, trader)
        return True

    resp: dict | None = None
    for attempt in range(max(1, Config.ENTRY_API_MAX_RETRIES)):
        try:
            resp = trader.buy_fok(d["token_id"], Config.STAKE_USDC, d["worst_buy"])
            break
        except Exception as e:
            if Config.ENTRY_FOK_THEN_FAK and _entry_exc_fok_not_filled(e):
                # Treat FOK not-filled exceptions like FOK reject responses and fall through to FAK retry block.
                resp = {"success": False, "errorMsg": str(e), "status": ""}
                audit("entry_fok_exception_trying_fak", market_slug=market["slug"], error=_exc_text(e))
                break
            if _is_transient_trade_error(e) and attempt + 1 < Config.ENTRY_API_MAX_RETRIES:
                delay = min(
                    Config.ENTRY_API_RETRY_BASE_SEC * (2**attempt),
                    Config.ENTRY_API_RETRY_MAX_SEC,
                )
                time.sleep(delay + random.uniform(0, 0.1))
                audit("entry_transient_retry", attempt=attempt + 1, error=_exc_text(e))
                continue
            append_csv(
                "ENTRY_FAIL",
                market["slug"],
                d["side"],
                d["token_id"],
                d["ask"],
                None,
                Config.STAKE_USDC,
                None,
                "error",
                str(e),
            )
            audit("entry_error", market_slug=market["slug"], error=str(e))
            set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
            return False

    if resp is None:
        return False

    if (
        Config.ENTRY_FOK_THEN_FAK
        and (not resp.get("success"))
        and _entry_resp_fok_not_filled(resp)
    ):
        audit("entry_fok_unfilled_trying_fak", error_msg=str(resp.get("errorMsg", "")))
        fak_resp: dict | None = None
        for attempt in range(max(1, Config.ENTRY_API_MAX_RETRIES)):
            try:
                fak_resp = trader.buy_market(d["token_id"], Config.STAKE_USDC, d["worst_buy"], OrderType.FAK)
                break
            except Exception as e:
                if _is_transient_trade_error(e) and attempt + 1 < Config.ENTRY_API_MAX_RETRIES:
                    delay = min(
                        Config.ENTRY_API_RETRY_BASE_SEC * (2**attempt),
                        Config.ENTRY_API_RETRY_MAX_SEC,
                    )
                    time.sleep(delay + random.uniform(0, 0.1))
                    audit("entry_fak_transient_retry", attempt=attempt + 1, error=_exc_text(e))
                    continue
                append_csv(
                    "ENTRY_FAIL",
                    market["slug"],
                    d["side"],
                    d["token_id"],
                    d["ask"],
                    None,
                    Config.STAKE_USDC,
                    None,
                    "error",
                    f"FOK:{json.dumps(resp, ensure_ascii=False)} | FAK_exc:{e}",
                )
                audit("entry_fak_error", market_slug=market["slug"], error=str(e))
                set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
                return False
        if fak_resp is None:
            return False
        resp = fak_resp

    success = bool(resp.get("success"))
    status = str(resp.get("status", ""))
    order_id = resp.get("orderID")
    ms = _matched_shares_from_entry_resp(resp)
    append_csv(
        "ENTRY",
        market["slug"],
        d["side"],
        d["token_id"],
        d["ask"],
        d["est_shares"],
        Config.STAKE_USDC,
        order_id,
        status,
        json.dumps(resp, ensure_ascii=False),
        matched_shares=ms,
    )

    if not success or not order_id:
        audit("entry_rejected", market_slug=market["slug"], response=resp)
        set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
        return False

    po = PendingOrder(
        order_id=str(order_id),
        market_slug=market["slug"],
        market_id=market["market_id"],
        condition_id=market["condition_id"],
        token_id=d["token_id"],
        side=d["side"],
        action="ENTRY",
        created_at_iso=dt_to_iso(utc_now()),
        requested_amount=Config.STAKE_USDC,
        worst_price=d["worst_buy"],
        status=status or "submitted",
        market_end_iso=dt_to_iso(market["end_time"]),
        stop_price=d["stop_price"],
        target_price=d.get("btc_ref"),
        entry_strategy=d.get("entry_strategy"),
    )
    set_pending_order(st, po)
    reconciler.ensure_market_subscription(market["condition_id"])

    if not wait_for_pending_final(st, timeout_sec=Config.ORDER_RECONCILE_TIMEOUT_SEC):
        po = get_pending_order(st)
        if po and po.order_id and not Config.DRY_RUN:
            recovery = _recover_entry_after_timeout(market, d, trader, st)
            if recovery == "filled":
                return True
            if recovery == "cleared":
                return False
            try:
                trader.cancel_order(po.order_id)
                audit("entry_reconcile_timeout_cancel", order_id=po.order_id)
            except Exception as e:
                audit("entry_reconcile_timeout_cancel_failed", order_id=po.order_id, error=str(e))
        send_alert("reconcile_timeout", "Entry order not reconciled in time")
        halt_bot(st, "entry order not reconciled in time")
        return False

    return finalize_entry_from_pending(st, d, market, trader)


def finalize_entry_from_pending(st: RuntimeState, d: dict, market: dict, trader: "Trader | None" = None) -> bool:
    po = get_pending_order(st)
    if not po or po.action != "ENTRY":
        return False
    if not po.success:
        set_pending_order(st, None)
        set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
        return False

    filled_shares = po.matched_shares if po.matched_shares > 0 else d["est_shares"]
    avg_price = po.avg_price if po.avg_price is not None else d["ask"]
    filled_usdc = po.matched_usdc if po.matched_usdc > 0 else Config.STAKE_USDC

    pos = LivePosition(
        market_slug=market["slug"],
        market_id=market["market_id"],
        condition_id=market["condition_id"],
        token_id=d["token_id"],
        side=d["side"],
        entry_time_iso=dt_to_iso(utc_now()),
        market_end_iso=dt_to_iso(market["end_time"]),
        entry_price_est=d["ask"],
        shares_requested_est=d["est_shares"],
        spent_usdc_requested=Config.STAKE_USDC,
        stop_price=d["stop_price"],
        target_price=d.get("btc_ref"),
        entry_strategy=normalized_trading_strategy(d.get("entry_strategy")),
        entry_order_id=po.order_id,
        entry_status=po.status,
        filled_shares=filled_shares,
        filled_usdc=filled_usdc,
        avg_fill_price=avg_price,
        fill_confirmed=True,
    )
    set_position(st, pos)
    add_traded_slug(st, market["slug"])
    set_pending_order(st, None)

    if trader is not None and not Config.DRY_RUN:
        need = max(float(filled_shares), Config.MIN_EXIT_SHARES)
        if not _wait_entry_token_balance(
            trader,
            d["token_id"],
            need,
            Config.ENTRY_POST_FILL_BALANCE_WAIT_SEC,
            Config.ENTRY_POST_FILL_BALANCE_POLL_SEC,
        ):
            audit(
                "entry_post_fill_balance_wait_timeout",
                market_slug=market["slug"],
                need_shares=need,
            )
            log(
                f"Note: conditional balance not yet >= {need:.4f} shares after entry "
                f"(waited {Config.ENTRY_POST_FILL_BALANCE_WAIT_SEC:.1f}s) — exit path will retry on allowance errors."
            )

    audit(
        "entry_finalized",
        market_slug=market["slug"],
        filled_shares=filled_shares,
        filled_usdc=filled_usdc,
        avg_fill_price=avg_price,
    )
    log(
        f"{_strat_prefix()}Trade executed: ENTRY {market['slug']} | strategy={Config.STRATEGY_LABEL or '(unset)'} | "
        f"side={d['side']} avg={avg_price:.3f} shares={filled_shares:.4f} usdc={filled_usdc:.2f} stop={pos.stop_price:.3f}"
    )
    if trader is not None:
        _log_wallet_balance(trader)
        _log_portfolio_snapshot(trader, st, note="after_entry")
    _invalidate_portfolio_halt_cache()
    send_alert(
        "entry",
        f"Entered {market['slug']} | strategy={Config.STRATEGY_LABEL or '(unset)'} | shares={filled_shares:.2f} usdc={filled_usdc:.2f}",
    )
    return True


def _clear_position_if_no_balance(st: RuntimeState, pos: LivePosition, trader: Trader, reason: str) -> bool:
    """If token balance is 0, clear position (e.g. closed manually or sold). Returns True if cleared."""
    if Config.DRY_RUN:
        return False
    bal, _ = trader.get_conditional_token_balance_allowance(pos.token_id)
    if bal is not None and bal < Config.MIN_EXIT_SHARES:
        filled_usdc = pos.filled_usdc or (pos.avg_fill_price or pos.entry_price_est or 0.5) * (pos.filled_shares or 0)
        if filled_usdc > 0 and (pos.filled_shares or 0) > 0:
            pnl = -filled_usdc
            with _state_lock:
                rotate_pnl_day_if_needed(st)
                st.realized_pnl_today += pnl
                st.realized_pnl_total += pnl
                st.consecutive_losses += 1
                _save_state_unlocked(st)
            audit("pnl_recorded_no_balance", market_slug=pos.market_slug, reason=reason, pnl=pnl)
            log(f"Position cleared (no balance): {pos.market_slug} — estimated loss recorded pnl={pnl:+.2f}")
        audit("position_cleared_no_balance", market_slug=pos.market_slug, reason=reason, token_balance=bal)
        log(f"Position cleared for {pos.market_slug}: no token balance (likely closed manually).")
        _clear_position_exit_state(pos.market_slug)
        set_position(st, None)
        return True
    return False


# Cut-loss / emergency exits: optional time-boxed FOK→FAK ladder with worsening limit.
_EXIT_LOSS_FLOOR_REASONS = frozenset({
    "stop_loss_entry_pct",
})


def place_exit(pos: LivePosition, exit_bid: float, tick: float, trader: Trader, st: RuntimeState, reconciler: UserChannelReconciler, reason: str) -> bool:
    if pos.filled_shares is None or pos.filled_shares < Config.MIN_EXIT_SHARES:
        audit("exit_skipped_zero_shares", market_slug=pos.market_slug, reason=reason, filled_shares=getattr(pos, "filled_shares", 0))
        _clear_position_exit_state(pos.market_slug)
        set_position(st, None)
        return False

    shares_to_sell = pos.filled_shares
    if not Config.DRY_RUN:
        token_balance, token_allowance = trader.get_conditional_token_balance_allowance(pos.token_id)
        if token_balance is not None:
            if token_balance < Config.MIN_EXIT_SHARES:
                audit(
                    "exit_cleared_no_token_balance",
                    market_slug=pos.market_slug,
                    reason=reason,
                    token_balance=token_balance,
                    token_allowance=token_allowance,
                )
                log(f"Position cleared for {pos.market_slug}: no token balance left in account.")
                _clear_position_exit_state(pos.market_slug)
                set_position(st, None)
                return False
            if token_balance + 1e-6 < shares_to_sell:
                shares_to_sell = max(token_balance - 1e-6, Config.MIN_EXIT_SHARES)
                audit(
                    "exit_size_adjusted_to_balance",
                    market_slug=pos.market_slug,
                    reason=reason,
                    requested_shares=pos.filled_shares,
                    adjusted_shares=shares_to_sell,
                    token_balance=token_balance,
                    token_allowance=token_allowance,
                )
                log(
                    f"Exit size adjusted for {pos.market_slug}: requested={pos.filled_shares:.4f} "
                    f"held={token_balance:.4f} allowance={_fmt_num(token_allowance, 4)}"
                )

    worst_sell = max(0.01, exit_bid - Config.SELL_WORST_SLIPPAGE)
    worst_sell = round_tick(floor_to_tick(worst_sell, tick), tick)

    audit(
        "exit_attempt",
        market_slug=pos.market_slug,
        reason=reason,
        exit_bid=exit_bid,
        worst_sell=worst_sell,
        filled_shares=shares_to_sell,
    )

    if Config.DRY_RUN:
        # Settlement in DRY_RUN is deterministic (binary 0/1 payout by outcome), so do not
        # depend on top-of-book liquidity to close; otherwise resolved markets can loop forever.
        if reason == "resolved":
            matched_shares = shares_to_sell
            fake_order_id = f"DRY-{int(time.time() * 1000)}"
            po = PendingOrder(
                order_id=fake_order_id,
                market_slug=pos.market_slug,
                condition_id=pos.condition_id,
                token_id=pos.token_id,
                side=pos.side,
                action="EXIT",
                created_at_iso=dt_to_iso(utc_now()),
                requested_amount=shares_to_sell,
                worst_price=worst_sell,
                status="dry_run_resolved_settlement",
                matched_shares=matched_shares,
                matched_usdc=matched_shares * exit_bid,
                avg_price=exit_bid,
                final=True,
                success=True,
            )
            set_pending_order(st, po)
            finalize_exit_from_pending(st, pos, exit_bid, reason, trader)
            return True

        live_book = trader.get_live_book_rest(pos.token_id)
        bid_size = sf(getattr(live_book, "best_bid_size", None), None) if live_book is not None else None
        size_known = bid_size is not None and bid_size >= 0
        available_shares = max(0.0, bid_size) if size_known else 0.0
        if size_known and available_shares + 1e-9 >= shares_to_sell:
            dry_status = "dry_run_fok_filled"
            matched_shares = shares_to_sell
        elif Config.ENTRY_FOK_THEN_FAK and size_known and available_shares > 0:
            dry_status = "dry_run_fak_partial" if available_shares + 1e-9 < shares_to_sell else "dry_run_fak_filled"
            matched_shares = min(shares_to_sell, available_shares)
        else:
            dry_reason = "best bid size unknown" if not size_known else "insufficient top bid liquidity"
            append_csv(
                "EXIT_FAIL",
                pos.market_slug,
                pos.side,
                pos.token_id,
                exit_bid,
                shares_to_sell,
                None,
                None,
                "dry_run_fok_unfilled",
                dry_reason,
            )
            audit(
                "exit_rejected_dry_run_liquidity",
                market_slug=pos.market_slug,
                reason=reason,
                status="dry_run_fok_unfilled",
                dry_reason=dry_reason,
                bid=exit_bid,
                bid_size=bid_size,
                requested_shares=shares_to_sell,
            )
            return False
        fake_order_id = f"DRY-{int(time.time() * 1000)}"
        po = PendingOrder(
            order_id=fake_order_id,
            market_slug=pos.market_slug,
            condition_id=pos.condition_id,
            token_id=pos.token_id,
            side=pos.side,
            action="EXIT",
            created_at_iso=dt_to_iso(utc_now()),
            requested_amount=shares_to_sell,
            worst_price=worst_sell,
            status=dry_status,
            matched_shares=matched_shares,
            matched_usdc=matched_shares * exit_bid,
            avg_price=exit_bid,
            final=True,
            success=True,
        )
        set_pending_order(st, po)
        finalize_exit_from_pending(st, pos, exit_bid, reason, trader)
        return True

    def _is_fok_not_filled(err) -> bool:
        s = ""
        if hasattr(err, "error_msg"):
            em = err.error_msg
            s = (em.get("error", em.get("errorMsg", "")) if isinstance(em, dict) else str(em)) or ""
        s = (s + " " + str(err)).upper()
        return "FOK" in s and ("NOT_FILLED" in s or "NOT FILLED" in s)

    resp: dict | None = None
    use_ladder = reason in _EXIT_LOSS_FLOOR_REASONS and Config.EXIT_LADDER_MAX_SEC > 0
    tix = tick if tick and tick > 0 else 0.01

    if use_ladder:
        audit("exit_ladder_start", market_slug=pos.market_slug, reason=reason, deadline_sec=Config.EXIT_LADDER_MAX_SEC)
        deadline = time.time() + Config.EXIT_LADDER_MAX_SEC
        wcur = worst_sell
        ladder_step = 0
        while time.time() < deadline:
            ladder_step += 1
            # 1) FOK at current limit
            try:
                resp_try = _sell_with_balance_allowance_retries(
                    trader, pos.token_id, shares_to_sell, wcur, OrderType.FOK
                )
            except Exception as e:
                if _is_fok_not_filled(e):
                    resp_try = {"success": False, "errorMsg": "FOK_ORDER_NOT_FILLED", "status": ""}
                else:
                    append_csv(
                        "EXIT_FAIL", pos.market_slug, pos.side, pos.token_id, exit_bid, shares_to_sell,
                        None, None, "error", f"{reason} ladder FOK | {e}",
                    )
                    audit("exit_error", market_slug=pos.market_slug, reason=reason, error=str(e))
                    if _clear_position_if_no_balance(st, pos, trader, f"exit_error_{reason}"):
                        set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)
                    else:
                        set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
                    return False
            if resp_try and resp_try.get("success") and resp_try.get("orderID"):
                resp = resp_try
                break
            err_try = str((resp_try or {}).get("errorMsg", "") or "").upper()
            if resp_try and not resp_try.get("success") and not (
                "FOK_ORDER_NOT_FILLED" in err_try or "NOT_FILLED" in err_try or "NOT FILLED" in err_try
            ):
                append_csv(
                    "EXIT_FAIL", pos.market_slug, pos.side, pos.token_id, exit_bid, shares_to_sell,
                    None, None, "error", f"{reason} ladder FOK reject | {json.dumps(resp_try, ensure_ascii=False)}",
                )
                audit("exit_error", market_slug=pos.market_slug, reason=reason, error=err_try or "fok_reject")
                if _clear_position_if_no_balance(st, pos, trader, f"exit_error_{reason}"):
                    set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)
                else:
                    set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
                return False
            # 2) FAK at same limit
            try:
                resp_try = _sell_with_balance_allowance_retries(
                    trader, pos.token_id, shares_to_sell, wcur, OrderType.FAK
                )
            except Exception as e2:
                append_csv(
                    "EXIT_FAIL", pos.market_slug, pos.side, pos.token_id, exit_bid, shares_to_sell,
                    None, None, "error", f"{reason} ladder FAK | {e2}",
                )
                audit("exit_error_fak", market_slug=pos.market_slug, reason=reason, error=str(e2))
                if _clear_position_if_no_balance(st, pos, trader, f"exit_error_fak_{reason}"):
                    set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)
                else:
                    set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
                return False
            if resp_try and resp_try.get("success") and resp_try.get("orderID"):
                resp = resp_try
                break
            # 3) worsen limit and continue within deadline
            wnext = round_tick(
                floor_to_tick(wcur - Config.EXIT_LADDER_TICK_STEPS * tix, tix),
                tix,
            )
            wnext = max(wnext, 0.01)
            if wnext >= wcur - 1e-9:
                break
            wcur = wnext
            audit(
                "exit_ladder_step",
                market_slug=pos.market_slug,
                reason=reason,
                step=ladder_step,
                worst_next=wcur,
            )
        if not resp or not resp.get("orderID"):
            audit(
                "exit_ladder_exhausted",
                market_slug=pos.market_slug,
                reason=reason,
                steps=ladder_step,
            )
            if _clear_position_if_no_balance(st, pos, trader, f"exit_ladder_{reason}"):
                set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)
            else:
                set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
            return False
    else:
        try:
            resp = _sell_with_balance_allowance_retries(
                trader, pos.token_id, shares_to_sell, worst_sell, OrderType.FOK
            )
        except Exception as e:
            if _is_fok_not_filled(e):
                log(f"FOK sell failed (insufficient liquidity), retrying with FAK: {pos.market_slug}")
                audit("exit_fok_exception_fallback_fak", market_slug=pos.market_slug, reason=reason, error=str(e))
                try:
                    resp = _sell_with_balance_allowance_retries(
                        trader, pos.token_id, shares_to_sell, worst_sell, OrderType.FAK
                    )
                except Exception as e2:
                    append_csv("EXIT_FAIL", pos.market_slug, pos.side, pos.token_id, exit_bid, shares_to_sell, None, None, "error", f"{reason} FAK | {e2}")
                    audit("exit_error_fak", market_slug=pos.market_slug, reason=reason, error=str(e2))
                    if _clear_position_if_no_balance(st, pos, trader, f"exit_error_fak_{reason}"):
                        set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)
                    else:
                        set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
                    return False
            else:
                append_csv("EXIT_FAIL", pos.market_slug, pos.side, pos.token_id, exit_bid, shares_to_sell, None, None, "error", f"{reason} | {e}")
                audit("exit_error", market_slug=pos.market_slug, reason=reason, error=str(e))
                if _clear_position_if_no_balance(st, pos, trader, f"exit_error_{reason}"):
                    set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)
                else:
                    set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
                return False

        success = bool((resp or {}).get("success"))
        error_msg = str((resp or {}).get("errorMsg", "") or (resp or {}).get("error", "") or "").upper()

        if not success and ("FOK_ORDER_NOT_FILLED" in error_msg or "NOT_FILLED" in error_msg):
            log(f"FOK sell failed (insufficient liquidity), retrying with FAK: {pos.market_slug}")
            audit("exit_fok_fallback_fak", market_slug=pos.market_slug, reason=reason, fok_error=error_msg)
            try:
                resp = _sell_with_balance_allowance_retries(
                    trader, pos.token_id, shares_to_sell, worst_sell, OrderType.FAK
                )
            except Exception as e:
                append_csv("EXIT_FAIL", pos.market_slug, pos.side, pos.token_id, exit_bid, shares_to_sell, None, None, "error", f"{reason} FAK | {e}")
                audit("exit_error_fak", market_slug=pos.market_slug, reason=reason, error=str(e))
                if _clear_position_if_no_balance(st, pos, trader, f"exit_error_fak_{reason}"):
                    set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)
                else:
                    set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
                return False

    success = bool((resp or {}).get("success"))
    status = str((resp or {}).get("status", ""))
    order_id = (resp or {}).get("orderID")

    if not success or not order_id:
        audit("exit_rejected", market_slug=pos.market_slug, reason=reason, response=resp)
        if _clear_position_if_no_balance(st, pos, trader, f"exit_rejected_{reason}"):
            set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)
        else:
            set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
        return False

    po = PendingOrder(
        order_id=str(order_id),
        market_slug=pos.market_slug,
        condition_id=pos.condition_id,
        token_id=pos.token_id,
        side=pos.side,
        action="EXIT",
        created_at_iso=dt_to_iso(utc_now()),
        requested_amount=shares_to_sell,
        worst_price=worst_sell,
        status=status or "submitted",
        exit_bid_at_place=exit_bid,
    )
    set_pending_order(st, po)
    reconciler.ensure_market_subscription(pos.condition_id)

    if not wait_for_pending_final(st, timeout_sec=Config.ORDER_RECONCILE_TIMEOUT_SEC):
        if _clear_position_if_no_balance(st, pos, trader, "reconcile_timeout"):
            set_pending_order(st, None)
            set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)
            log(f"Recovered from exit reconcile timeout: {pos.market_slug} — position already closed.")
            audit("exit_reconcile_timeout_recovered", market_slug=pos.market_slug, reason="no_balance")
            return False
        po = get_pending_order(st)
        if po and po.order_id and not Config.DRY_RUN:
            try:
                order = trader.get_order(po.order_id)
                if isinstance(order, dict):
                    status = str(_pick(order, "status", "state", "order_status", "orderStatus", default="")).lower()
                    if status in {"filled", "matched", "complete", "completed", "confirmed"}:
                        matched = sf(_pick(order, "size_matched", "matched_size", "filled_size", "filledSize"), 0.0) or 0.0
                        matched_usdc = _to_usdc_dollars(_pick(order, "matched_usdc", "filled_amount", "filledAmount", "notional", "usdc")) or 0.0
                        if matched > 0:
                            po.matched_shares = matched
                            if matched_usdc > 0:
                                po.matched_usdc = matched_usdc
                            po.avg_price = sf(_pick(order, "avg_price", "avgPrice", "price"), None)
                            if po.avg_price is None and matched > 0 and matched_usdc > 0:
                                po.avg_price = matched_usdc / matched
                            po.avg_price = po.avg_price or po.worst_price or exit_bid
                            po.final = True
                            po.success = True
                            set_pending_order(st, po)
                            finalize_exit_from_pending(st, pos, (po.exit_bid_at_place or exit_bid or po.avg_price), reason, trader)
                            log(f"Exit recovered via get_order (WS missed fill): {pos.market_slug}")
                            audit("exit_reconcile_recovered_get_order", market_slug=pos.market_slug, order_id=po.order_id)
                            return True
            except Exception as e:
                audit("exit_reconcile_get_order_check_error", market_slug=pos.market_slug, order_id=po.order_id, error=str(e))
            try:
                trader.cancel_order(po.order_id)
                audit("exit_reconcile_timeout_cancel", order_id=po.order_id)
            except Exception as e:
                audit("exit_reconcile_timeout_cancel_failed", order_id=po.order_id, error=str(e))
        send_alert("reconcile_timeout", "Exit order not reconciled in time")
        halt_bot(st, "exit order not reconciled in time")
        return False

    return finalize_exit_from_pending(st, pos, exit_bid, reason, trader)


def finalize_exit_from_pending(st: RuntimeState, pos: LivePosition, fallback_exit_bid: float, reason: str, trader: "Trader | None" = None) -> bool:
    po = get_pending_order(st)
    if not po or po.action != "EXIT":
        return False
    if not po.success:
        set_pending_order(st, None)
        set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
        return False

    # If we don't have actual USDC received, try to fetch from API (WS may send wrong units or omit it).
    if (not po.matched_usdc or po.matched_usdc <= 0) and trader and po.order_id and not Config.DRY_RUN:
        try:
            order = trader.get_order(po.order_id)
            raw_usdc = None
            if isinstance(order, dict):
                raw_usdc = _pick(order, "matched_usdc", "filled_amount", "filledAmount", "notional", "usdc")
            elif order is not None:
                raw_usdc = getattr(order, "matched_usdc", None) or getattr(order, "filled_amount", None)
                if raw_usdc is None:
                    try:
                        d = asdict(order)
                        raw_usdc = _pick(d, "matched_usdc", "filled_amount", "filledAmount", "notional", "usdc")
                    except Exception:
                        pass
            if raw_usdc is not None:
                normalized = _to_usdc_dollars(raw_usdc) or 0.0
                if normalized > 0:
                    po.matched_usdc = normalized
                    audit("exit_matched_usdc_from_api", order_id=po.order_id, raw=raw_usdc, normalized=normalized)
        except Exception as e:
            audit("exit_fetch_matched_usdc_error", order_id=po.order_id, error=str(e))

    exit_shares = po.matched_shares if po.matched_shares > 0 else pos.filled_shares
    entry_price = pos.avg_fill_price if pos.avg_fill_price is not None else pos.entry_price_est

    # Prefer cash-flow PnL when we have USDC received on exit (avoids bogus avg_price from API/WS).
    if pos.filled_shares > 0 and pos.filled_usdc > 0 and exit_shares > 0:
        entry_cost_for_exit = pos.filled_usdc * (exit_shares / pos.filled_shares)
    else:
        entry_cost_for_exit = entry_price * exit_shares

    bid_at_place = getattr(po, "exit_bid_at_place", None) or fallback_exit_bid
    if po.matched_usdc and po.matched_usdc > 0:
        implied_exit = po.matched_usdc / exit_shares
        if implied_exit >= 0.15:
            pnl = po.matched_usdc - entry_cost_for_exit
            exit_price = implied_exit
        else:
            exit_price = max(bid_at_place, fallback_exit_bid, 0.15)
            pnl = exit_shares * (exit_price - entry_price)
            audit("exit_matched_usdc_suspicious", matched_usdc=po.matched_usdc, implied=implied_exit, using_bid=exit_price)
    else:
        exit_price = po.avg_price if po.avg_price is not None else fallback_exit_bid
        if exit_price < 0.15 and (bid_at_place > 0.15 or fallback_exit_bid > 0.15):
            exit_price = max(bid_at_place, fallback_exit_bid)
            audit("exit_avg_price_low_using_bid", po_avg=po.avg_price, bid_at_place=bid_at_place, fallback=fallback_exit_bid)
        pnl = exit_shares * (exit_price - entry_price)

    record_exit_result(st, pnl)
    with _state_lock:
        snap_today = st.realized_pnl_today
        snap_total = st.realized_pnl_total
    exit_note = {
        "exit_price": exit_price,
        "exit_shares": exit_shares,
        "matched_usdc": po.matched_usdc,
        "realized_pnl_today": snap_today,
        "realized_pnl_total": snap_total,
    }
    append_csv(
        "EXIT",
        pos.market_slug,
        pos.side,
        pos.token_id,
        exit_price,
        pos.filled_shares,
        po.matched_usdc if po.matched_usdc else "",
        po.order_id,
        po.status or "finalized",
        f"{reason} | {json.dumps(exit_note, ensure_ascii=False)}",
        matched_shares=exit_shares,
        pnl=round(pnl, 8),
    )
    add_traded_slug(st, pos.market_slug)
    _clear_position_exit_state(pos.market_slug)
    set_position(st, None)
    set_pending_order(st, None)
    set_cooldown(st, Config.COOLDOWN_AFTER_EXIT_SEC)

    audit(
        "exit_finalized",
        market_slug=pos.market_slug,
        reason=reason,
        exit_price=exit_price,
        exit_shares=exit_shares,
        pnl=pnl,
    )
    log(
        f"{_strat_prefix()}Trade executed: EXIT {pos.market_slug} | strategy={Config.STRATEGY_LABEL or '(unset)'} | "
        f"side={pos.side} reason={reason} exit={exit_price:.3f} shares={exit_shares:.4f} pnl={pnl:+.2f}"
    )
    log(f"{_strat_prefix()}Trade complete: {pos.market_slug} closed. Ready for next.")
    if trader is not None:
        _log_wallet_balance(trader)
        _log_portfolio_snapshot(trader, st, note="after_exit")
    send_alert(
        "exit",
        f"Exited {pos.market_slug} | strategy={Config.STRATEGY_LABEL or '(unset)'} | reason={reason} pnl={pnl:+.2f}",
    )
    return True


def wait_for_pending_final(st: RuntimeState, timeout_sec: int) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        po = get_pending_order(st)
        if not po:
            return False
        if po.final:
            return True
        time.sleep(0.25)
    return False


# ============================================================
# POSITION MANAGEMENT
# ============================================================

def _get_dry_run_resolved_exit(pos: LivePosition, binance: BinanceClient) -> tuple[float | None, float | None, str]:
    if pos.target_price is None:
        return None, None, "missing_target_price"
    live_btc, live_source = binance.get_live_price_with_source()
    if live_btc is None:
        return None, None, "missing_live_price"
    if pos.side == "yes":
        return (1.0 if live_btc >= pos.target_price else 0.0), live_btc, live_source
    return (1.0 if live_btc < pos.target_price else 0.0), live_btc, live_source


def _infer_resolved_btc_5m_pnl(
    pos: LivePosition,
    binance: BinanceClient,
    filled_shares: float,
    filled_usdc: float,
) -> tuple[float | None, str]:
    """
    Same outcome rule as DRY_RUN resolution: YES wins if spot >= ref, NO wins if spot < ref.
    PnL = (shares - cost) if winning outcome ($1/share), else -cost. Returns (None, "") if cannot infer.
    """
    if pos.target_price is None:
        return None, ""
    live_btc, live_src = binance.get_live_price_with_source()
    if live_btc is None:
        return None, ""
    side = (pos.side or "").strip().lower()
    if side in ("yes", "up"):
        won = live_btc >= pos.target_price
    elif side in ("no", "down"):
        won = live_btc < pos.target_price
    else:
        return None, ""
    if won:
        return filled_shares - filled_usdc, f"btc_settlement_infer_win({live_src})"
    return -filled_usdc, f"btc_settlement_infer_loss({live_src})"


def manage_position(pos: LivePosition, market_ws: MarketWsClient, trader: Trader, st: RuntimeState, reconciler: UserChannelReconciler, binance: BinanceClient):
    now_dt = utc_now()
    market_end = parse_iso(pos.market_end_iso)
    seconds_to_close = (market_end - now_dt).total_seconds()
    slug = pos.market_slug
    # Clock-based: market's published end (+4s), not guaranteed on-chain resolution time.
    # Order books can go quiet before CTF redeem exists; relayer redeem may fail until Polymarket settles.
    is_resolved = now_dt >= market_end + timedelta(seconds=4)
    is_stale = now_dt >= market_end + timedelta(seconds=60)

    if (is_stale or is_resolved) and not Config.DRY_RUN:
        redeem_ok = _try_redeem_condition(trader, pos.condition_id, pos.market_slug)
        filled_shares = pos.filled_shares or 0.0
        filled_usdc = pos.filled_usdc or (pos.avg_fill_price or pos.entry_price_est or 0.5) * filled_shares
        if filled_shares > 0:
            api_pnl: float | None = None
            api_src = ""
            open_fallback_pnl: float | None = None
            data_addr = _polymarket_data_api_user_address() if Config.RESOLVED_PNL_USE_DATA_API else None
            inferred_pnl, inferred_src = _infer_resolved_btc_5m_pnl(pos, binance, filled_shares, filled_usdc)
            pnl_source = "redeem_fail_assumed_loss"
            if data_addr:
                api_pnl, api_src = fetch_resolved_pnl_from_data_api(
                    data_addr,
                    pos.condition_id,
                    pos.token_id,
                    allow_open_positions_fallback=False,
                )
            if api_pnl is not None:
                pnl = api_pnl
                pnl_source = api_src
            elif inferred_pnl is not None:
                pnl = inferred_pnl
                pnl_source = inferred_src
            elif redeem_ok:
                pnl = filled_shares - filled_usdc  # winning tokens: $1 per share minus entry cost
                pnl_source = "redeem_ok_assumed_win"
            else:
                if data_addr:
                    open_fallback_pnl = fetch_data_api_position_cash_pnl(data_addr, pos.condition_id, pos.token_id)
                if open_fallback_pnl is not None:
                    pnl = open_fallback_pnl
                    pnl_source = "data_api_open_positions_pnl_fallback"
                else:
                    pnl = -filled_usdc
                    pnl_source = "redeem_fail_assumed_loss"
            with _state_lock:
                rotate_pnl_day_if_needed(st)
                st.realized_pnl_today += pnl
                st.realized_pnl_total += pnl
                if pnl < 0:
                    st.consecutive_losses += 1
                else:
                    st.consecutive_losses = 0
                _save_state_unlocked(st)
            audit(
                "pnl_recorded_resolved",
                market_slug=pos.market_slug,
                pnl=pnl,
                redeem_ok=redeem_ok,
                pnl_source=pnl_source,
                data_api_pnl=api_pnl,
                data_api_src=api_src or None,
                data_api_open_fallback_pnl=open_fallback_pnl,
                inferred_settlement_pnl=inferred_pnl,
                inferred_settlement_src=inferred_src or None,
            )
            log(
                f"Resolved PnL recorded: {pos.market_slug} | pnl={pnl:+.2f} "
                f"(src={pnl_source} redeem={'ok' if redeem_ok else 'no'})"
            )
        add_traded_slug(st, pos.market_slug)
        _clear_position_exit_state(pos.market_slug)
        set_position(st, None)
        if redeem_ok:
            tail = " Proceeds should appear as USDC after redeem."
        elif Config.REDEEM_ENABLED and _get_redeem_service(trader) is None:
            tail = " Auto-redeem unavailable (configure Builder API) — claim on polymarket.com if you won."
        else:
            tail = " Redeem may be retried by the periodic sweep or on next run."
        log(f"Position cleared (market {'stale' if is_stale else 'resolved'}): {pos.market_slug} —{tail}")
        audit("position_cleared_resolved", market_slug=pos.market_slug, market_end_iso=pos.market_end_iso, redeem_ok=redeem_ok)
        return

    if Config.DRY_RUN and is_resolved:
        resolved_exit_price, live_btc, settle_source = _get_dry_run_resolved_exit(pos, binance)
        if resolved_exit_price is not None:
            log(
                f"Resolved settlement: {pos.market_slug} | side={pos.side} "
                f"btc_final={_fmt_num(live_btc, 2)} btc_ref={_fmt_num(pos.target_price, 2)} "
                f"src={settle_source} exit={resolved_exit_price:.3f}"
            )
            place_exit(pos, resolved_exit_price, 0.01, trader, st, reconciler, "resolved")
            return
        audit("resolved_settlement_unavailable", market_slug=pos.market_slug, reason=settle_source)

    live_book = market_ws.get_live_book(pos.token_id)
    used_rest_fallback = False
    if not is_book_fresh(live_book):
        audit("position_book_stale", market_slug=pos.market_slug, token_id=pos.token_id)
        rest_book = trader.get_live_book_rest(pos.token_id)
        if rest_book is not None:
            live_book = rest_book
            used_rest_fallback = True
        else:
            if not Config.DRY_RUN and seconds_to_close <= Config.PRE_CLOSE_EXIT_SEC and seconds_to_close > 0:
                audit(
                    "pre_close_no_book_hold",
                    market_slug=pos.market_slug,
                    secs_left=seconds_to_close,
                    reason="no_order_book_last_seconds",
                )
            return

    book = live_book_to_dict(live_book)
    if not book:
        audit("position_book_missing", market_slug=pos.market_slug, token_id=pos.token_id)
        rest_book = trader.get_live_book_rest(pos.token_id)
        if rest_book is not None:
            live_book = rest_book
            book = live_book_to_dict(live_book)
            used_rest_fallback = True
        if not book:
            if not Config.DRY_RUN and seconds_to_close <= Config.PRE_CLOSE_EXIT_SEC and seconds_to_close > 0:
                audit(
                    "pre_close_no_book_hold",
                    market_slug=pos.market_slug,
                    secs_left=seconds_to_close,
                    reason="no_order_book_last_seconds",
                )
            return

    bid, ask, tick = top_of_book(book)
    if used_rest_fallback and Config.VERBOSE:
        now_ts = time.time()
        last_ts = _position_fallback_log_ts.get(pos.market_slug, 0.0)
        if now_ts - last_ts >= Config.POSITION_FALLBACK_LOG_INTERVAL_SEC:
            _position_fallback_log_ts[pos.market_slug] = now_ts
            log(
                f"Position book fallback used for {pos.market_slug}: REST order book | "
                f"bid={_fmt_num(bid)} ask={_fmt_num(ask)}"
            )

    if bid is None:
        if is_resolved:
            bid = 0.01
            tick = tick or 0.01
            audit("position_resolved_no_bid", market_slug=pos.market_slug, fallback_bid=bid)
        elif not Config.DRY_RUN and seconds_to_close <= Config.PRE_CLOSE_EXIT_SEC and seconds_to_close > 0:
            audit(
                "position_pre_close_no_bid_hold",
                market_slug=pos.market_slug,
                secs_left=seconds_to_close,
            )
            return
        else:
            audit("position_bid_missing", market_slug=pos.market_slug, token_id=pos.token_id)
            return

    # Backtest-aligned exits: same order as simulateTrade (TP then SL). TP uses outcome mid like backtest.js (p vs tpTrigger).
    # Entry ref ~= entryFill in backtest; here we use actual avg fill when known.
    mid_px = midpoint(book)
    risk_px = mid_px if mid_px is not None else bid

    entry_price_ref = pos.avg_fill_price if pos.avg_fill_price is not None else pos.entry_price_est
    if (
        Config.TAKE_PROFIT_PCT_ENABLED
        and Config.TAKE_PROFIT_PCT > 0
        and entry_price_ref is not None
        and entry_price_ref > 0
    ):
        tp_pct_level = entry_price_ref * (1.0 + Config.TAKE_PROFIT_PCT / 100.0)
        # Match backtest: skip invalid mids (p null/<=0/>=1); no bid fallback for TP trigger.
        tp_mid_ok = (
            mid_px is not None and mid_px > 0 and mid_px < 1
        )
        if tp_mid_ok and mid_px >= tp_pct_level:
            gain_pct = ((mid_px - entry_price_ref) / entry_price_ref) * 100.0
            _clear_position_exit_state(slug)
            log(
                f"Take-profit ({Config.TAKE_PROFIT_PCT:.0f}% from entry): {slug} | "
                f"mid={mid_px:.3f} bid={bid:.3f} >= tp={tp_pct_level:.3f} entry_ref={entry_price_ref:.3f} gain={gain_pct:.1f}%"
            )
            audit(
                "take_profit_entry_pct_exit",
                market_slug=slug,
                bid=bid,
                mid=mid_px,
                entry_ref=entry_price_ref,
                tp_level=tp_pct_level,
                pct=Config.TAKE_PROFIT_PCT,
            )
            exit_ok = place_exit(pos, bid, tick, trader, st, reconciler, "take_profit_entry_pct")
            if not exit_ok:
                log(f"Take-profit-pct exit did not complete: {slug} (will retry).")
            return

    if (
        Config.STOP_LOSS_PCT_ENABLED
        and Config.STOP_LOSS_PCT > 0
        and entry_price_ref is not None
        and entry_price_ref > 0
    ):
        sl_pct_level = entry_price_ref * (1.0 - Config.STOP_LOSS_PCT / 100.0)
        if risk_px is not None and risk_px <= sl_pct_level:
            drawdown_pct = ((entry_price_ref - risk_px) / entry_price_ref) * 100.0
            _clear_position_exit_state(slug)
            log(
                f"Stop-loss ({Config.STOP_LOSS_PCT:.0f}% from entry): {slug} | "
                f"mid={_fmt_num(mid_px)} bid={bid:.3f} trigger_px={risk_px:.3f} "
                f"<= sl={sl_pct_level:.3f} entry_ref={entry_price_ref:.3f} drawdown={drawdown_pct:.1f}%"
            )
            audit(
                "stop_loss_entry_pct_exit",
                market_slug=slug,
                bid=bid,
                mid=mid_px,
                risk_px=risk_px,
                entry_ref=entry_price_ref,
                sl_level=sl_pct_level,
                pct=Config.STOP_LOSS_PCT,
            )
            exit_ok = place_exit(pos, bid, tick, trader, st, reconciler, "stop_loss_entry_pct")
            if not exit_ok:
                log(f"Stop-loss-pct exit did not complete: {slug} (will retry).")
            return

# ============================================================
# MAIN
# ============================================================

def _safe_worker_file_token(label: str) -> str:
    raw = str(label or "").strip()
    safe = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in raw)
    return (safe[:96] or "strategy").strip("._-") or "strategy"


def _multi_worker_env(suffix: str, label: str, overrides: dict[str, str]) -> dict[str, str]:
    """Build os.environ for a child worker: isolated files + strategy label + trading params."""
    miss = sorted(_SLOT_ENV_KEYS - overrides.keys())
    if miss:
        raise RuntimeError(
            f"Strategy slot {label!r} ({suffix}) is missing required keys {miss}. "
            "Include every entry in _SLOT_ENV_KEYS in that slot's env dict."
        )
    env = os.environ.copy()
    env["PM_MULTI_WORKER"] = "1"
    env["PM_DUAL_WORKER"] = "1"  # backward-compatible worker flag for __main__
    env["PM_STRATEGY_LABEL"] = label
    token = _safe_worker_file_token(label)
    env["STATE_FILE"] = f"pm_live_state_slot_{suffix}_{token}.json"
    env["LOG_CSV"] = f"pm_live_log_slot_{suffix}_{token}.csv"
    env["AUDIT_JSONL"] = f"pm_audit_slot_{suffix}_{token}.jsonl"
    env["CONSOLE_LOG_FILE"] = f"pm_console_slot_{suffix}_{token}.log"
    env["HEALTH_PORT"] = "0"
    for k in _SLOT_ENV_KEYS:
        env.pop(k, None)
    for k, v in overrides.items():
        env[k] = str(v)
    for k in _SLOT_ENV_KEYS:
        if not str(env.get(k, "")).strip():
            raise RuntimeError(f"Internal: slot {label!r} missing value for {k!r} after merge.")
    return env


def run_multi_launcher() -> None:
    """Spawn one subprocess per enabled row in `_STRATEGY_SLOTS`."""
    script = str(Path(__file__).resolve())
    suffixes = ("A", "B", "C", "D", "E", "F", "G", "H", "I", "J")
    if len(_STRATEGY_SLOTS) > len(suffixes):
        print(f"[multi-launcher] error: at most {len(suffixes)} slots supported (got {len(_STRATEGY_SLOTS)})", flush=True)
        sys.exit(1)
    plan: list[tuple[str, str, dict[str, str]]] = []
    for i, row in enumerate(_STRATEGY_SLOTS):
        enabled, label, ovr = row[0], row[1], row[2]
        if not enabled:
            continue
        plan.append((suffixes[i], label, ovr))
    if not plan:
        print("[multi-launcher] no enabled strategies in _STRATEGY_SLOTS — enable one or set PM_MULTI_LAUNCHER=0 for single-process mode.", flush=True)
        sys.exit(1)
    procs: list[subprocess.Popen] = []
    print(f"[multi-launcher] starting {len(plan)} worker(s); Ctrl+C stops all.", flush=True)
    try:
        for suffix, label, ovr in plan:
            env = _multi_worker_env(suffix, label, ovr)
            _tp_raw = (
                env.get("TAKE_PROFIT_PCT_ENABLED")
                or os.getenv("TAKE_PROFIT_PCT_ENABLED", "")
            ).strip().lower()
            _tp_on = _tp_raw in ("1", "true", "yes")
            _tp_pct = env.get("TAKE_PROFIT_PCT") or os.getenv("TAKE_PROFIT_PCT", "?")
            _tp_summary = f"TP@{_tp_pct}%" if _tp_on else "TP=off"
            _ew_lo = env.get("ENTRY_WINDOW_MIN_SEC") or os.getenv("ENTRY_WINDOW_MIN_SEC", "?")
            _ew_hi = env.get("ENTRY_WINDOW_MAX_SEC") or os.getenv("ENTRY_WINDOW_MAX_SEC", "?")
            _ew_tgt = env.get("ENTRY_TARGET_SEC") or os.getenv("ENTRY_TARGET_SEC", "?")
            print(
                f"[multi-launcher] worker [{label}] file={env.get('STATE_FILE')} "
                f"entry_sec [{_ew_lo},{_ew_hi}] tgt={_ew_tgt} "
                f"btc_diff≥{env.get('MIN_BTC_PRICE_DIFF', os.getenv('MIN_BTC_PRICE_DIFF', '?'))} "
                f"price [{env.get('MIN_SHARE_PRICE', os.getenv('MIN_SHARE_PRICE', '?'))},"
                f"{env.get('MAX_SHARE_PRICE', os.getenv('MAX_SHARE_PRICE', '?'))}] "
                f"SL%={env.get('STOP_LOSS_PCT', os.getenv('STOP_LOSS_PCT', '?'))} {_tp_summary}",
                flush=True,
            )
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-u", script],
                    env=env,
                    cwd=str(_project_root),
                )
            )
        while any(p.poll() is None for p in procs):
            time.sleep(0.35)
    except KeyboardInterrupt:
        print("[multi-launcher] interrupt — terminating workers...", flush=True)
    finally:
        for p in procs:
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        for p in procs:
            try:
                p.wait(timeout=15)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
    codes = [p.returncode for p in procs]
    print(f"[multi-launcher] all workers finished return_codes={codes}", flush=True)


_shutdown_requested = False
_position_fallback_log_ts: dict[str, float] = {}
_entry_rest_fallback_streak_by_slug: dict[str, int] = {}


def _clear_position_exit_state(slug: str) -> None:
    """No per-market exit state (legacy spike/pre-close trackers removed)."""
    pass


def _reset_run_log_files() -> None:
    """Start each run with fresh console/audit logs."""
    for path_str in (Config.CONSOLE_LOG_FILE, Config.AUDIT_JSONL):
        try:
            Path(path_str).write_text("", encoding="utf-8")
        except Exception:
            pass

def _recover_stale_position_on_start(st: RuntimeState, trader: "Trader | None" = None) -> None:
    """Clear position if market end is already past (stale from previous run). Tries redeem if enabled."""
    pos = get_position(st)
    if not pos:
        return
    try:
        market_end = parse_iso(pos.market_end_iso)
        if utc_now() >= market_end + timedelta(seconds=60):
            if trader is not None:
                _try_redeem_condition(trader, pos.condition_id, pos.market_slug)
            with _state_lock:
                if pos.market_slug not in st.traded_slugs:
                    st.traded_slugs.append(pos.market_slug)
                    st.traded_slugs = st.traded_slugs[-500:]
                st.position = None
                _save_state_unlocked(st)
            audit("stale_position_cleared", market_slug=pos.market_slug, market_end_iso=pos.market_end_iso)
    except Exception:
        pass


def _clear_stale_pending_exit_on_start(st: RuntimeState, trader: Trader) -> None:
    """Clear a stuck pending EXIT so we can retry via manage_position."""
    po = get_pending_order(st)
    if not po or po.action != "EXIT":
        return
    try:
        created = parse_iso(po.created_at_iso)
        age_sec = (utc_now() - created).total_seconds()
        if age_sec < 2 * Config.ORDER_RECONCILE_TIMEOUT_SEC:
            return
        order = trader.get_order(po.order_id) if po.order_id else None
        if isinstance(order, dict):
            status = str(_pick(order, "status", "state", "order_status", "orderStatus", default="")).lower()
            if status in {"filled", "matched", "complete", "completed", "confirmed"}:
                matched = sf(_pick(order, "size_matched", "matched_size", "filled_size", "filledSize"), 0.0) or 0.0
                matched_usdc = _to_usdc_dollars(_pick(order, "matched_usdc", "filled_amount", "filledAmount", "notional", "usdc")) or 0.0
                if matched > 0:
                    po.matched_shares = matched
                    if matched_usdc > 0:
                        po.matched_usdc = matched_usdc
                    po.avg_price = sf(_pick(order, "avg_price", "avgPrice", "price"), None)
                    if po.avg_price is None and matched > 0 and matched_usdc > 0:
                        po.avg_price = matched_usdc / matched
                    po.avg_price = po.avg_price or po.worst_price or 0.5
                    po.final = True
                    po.success = True
                    pos = get_position(st)
                    if pos:
                        set_pending_order(st, po)
                        finalize_exit_from_pending(st, pos, po.avg_price, "startup_recovered", trader)
                        if st.halted and st.halt_reason and "reconcile" in (st.halt_reason or "").lower():
                            with _state_lock:
                                st.halted = False
                                st.halt_reason = None
                                _save_state_unlocked(st)
                            log("Cleared halt: exit was recovered successfully.")
                    else:
                        set_pending_order(st, None)
                    return
        set_pending_order(st, None)
        audit("startup_pending_exit_cleared_stale", market_slug=po.market_slug, order_id=po.order_id, age_sec=age_sec)
        log(f"Cleared stale pending exit on startup: {po.market_slug} (age={age_sec:.0f}s)")
    except Exception as e:
        audit("startup_pending_exit_clear_error", market_slug=po.market_slug if po else "", error=str(e))


def _recover_pending_entry_on_start(st: RuntimeState, trader: Trader) -> None:
    pos = get_position(st)
    po = get_pending_order(st)
    if pos or not po or po.action != "ENTRY":
        return

    if po.final and po.success:
        if _finalize_recovered_entry_pending(st, po, trader):
            audit("startup_pending_entry_recovered", market_slug=po.market_slug, order_id=po.order_id, source="pending_final")
            return

    market_end_iso = po.market_end_iso
    if market_end_iso:
        try:
            if utc_now() >= parse_iso(market_end_iso) + timedelta(seconds=60):
                set_pending_order(st, None)
                audit("startup_pending_entry_cleared_expired", market_slug=po.market_slug, order_id=po.order_id)
                return
        except Exception:
            pass

    d = {
        "side": po.side,
        "token_id": po.token_id,
        "ask": po.avg_price if po.avg_price is not None else po.worst_price,
        "est_shares": po.matched_shares if po.matched_shares > 0 else ((po.requested_amount / po.worst_price) if po.worst_price else 0.0),
        "stop_price": po.stop_price if po.stop_price is not None else Config.PRE_CLOSE_CUT_LOSS_THRESHOLD,
        "btc_ref": po.target_price,
    }
    market = {
        "slug": po.market_slug,
    }
    recovery = _recover_entry_after_timeout(market, d, trader, st)
    if recovery == "unknown":
        set_pending_order(st, None)
        audit("startup_pending_entry_cleared_unknown", market_slug=po.market_slug, order_id=po.order_id)
        log(f"Cleared unrecoverable pending entry on startup: {po.market_slug}")


def _apply_startup_risk_config(st: RuntimeState) -> None:
    changed = False
    notes = []
    with _state_lock:
        rotate_pnl_day_if_needed(st)
        if Config.RESET_DAILY_RISK_ON_START:
            st.realized_pnl_today = 0.0
            st.consecutive_losses = 0
            st.cooldown_until_iso = None
            if st.halted and st.halt_reason and (
                "loss stop" in st.halt_reason.lower() or "portfolio fraction halt" in st.halt_reason.lower()
            ):
                st.halted = False
                st.halt_reason = None
            changed = True
            notes.append("daily risk reset applied")
        if Config.RESET_TOTAL_PNL_ON_START:
            st.realized_pnl_total = 0.0
            changed = True
            notes.append("total pnl reset applied")

        if not Config.HALT_ON_RISK_LIMITS and not Config.HALT_ON_PORTFOLIO_MIN_FRACTION and st.halted:
            st.halted = False
            st.halt_reason = None
            changed = True
            notes.append("risk halts disabled; cleared halted state")
        if st.halted and st.halt_reason and (
            "exit order not reconciled" in (st.halt_reason or "").lower()
            or "entry order not reconciled" in (st.halt_reason or "").lower()
        ):
            st.halted = False
            st.halt_reason = None
            changed = True
            notes.append("cleared reconcile-timeout halt (will retry recovery on startup)")
        if changed:
            _save_state_unlocked(st)
    for note in notes:
        log(note)
        audit("startup_risk_config", note=note)

def run():
    global _run_id, _shutdown_requested, _health_start_time, _portfolio_reference_total
    global _last_portfolio_halt_check_ts, _last_portfolio_halt_check_pv, _last_redeem_sweep_ts
    _run_id = str(uuid.uuid4())
    _shutdown_requested = False
    _health_start_time = time.time()
    _portfolio_reference_total = None
    _last_portfolio_halt_check_ts = 0.0
    _last_portfolio_halt_check_pv = None
    _reset_run_log_files()

    st = load_state()
    _apply_startup_risk_config(st)
    if st.halted:
        log(f"State is halted from previous run: {st.halt_reason or 'unknown'}. Edit {Config.STATE_FILE} and set \"halted\": false to resume.")
    trader = Trader()
    _recover_stale_position_on_start(st, trader)
    gamma = GammaClient()
    market_ws = MarketWsClient()
    binance = BinanceClient()

    startup_checks(trader, st)
    startup_outcome_allowance_probe(trader, st)
    log_redeem_configuration(trader)
    _last_redeem_sweep_ts = time.time() - Config.REDEEM_SWEEP_MIN_INTERVAL_SEC
    _clear_stale_pending_exit_on_start(st, trader)
    _recover_pending_entry_on_start(st, trader)
    pt, pc, pm, pm_src = estimate_portfolio_usdc(trader, st)
    if pt is not None:
        _portfolio_reference_total = pt
        audit(
            "portfolio_reference_set",
            portfolio_usdc=pt,
            cash_usdc=pc,
            position_mtm_usdc=pm,
            positions_value_source=pm_src,
        )
        log(
            f"Portfolio reference: {pt:.2f} USDC "
            f"(cash={pc:.2f} positions={pm:.2f} src={pm_src}). Heartbeats show session_portfolio_pnl vs this."
        )
        if Config.HALT_ON_PORTFOLIO_MIN_FRACTION:
            floor = pt * Config.PORTFOLIO_MIN_FRACTION_OF_REF
            log(
                f"Portfolio fraction halt ON: halt if portfolio <= {floor:.2f} USDC "
                f"(ref * {Config.PORTFOLIO_MIN_FRACTION_OF_REF}; check every {Config.PORTFOLIO_HALT_CHECK_MIN_INTERVAL_SEC}s max)"
            )
        if Config.HALT_ON_RISK_LIMITS and not Config.HALT_ON_PORTFOLIO_MIN_FRACTION:
            log(
                "HALT_ON_RISK_LIMITS=true but no portfolio fraction halt — rotate_and_check_limits only enforces portfolio floor when enabled."
            )
    start_health_server(Config.HEALTH_PORT)

    reconciler = UserChannelReconciler(trader, st)
    reconciler.start()

    market_ws.start()

    connectivity_failures = 0
    loop_exceptions = 0
    last_heartbeat_ts = time.time()
    last_markets_log_ts = 0.0

    log(f"{_strat_prefix()}Bot started. DRY_RUN={Config.DRY_RUN} run_id={_run_id}")
    audit("bot_started", dry_run=Config.DRY_RUN)
    send_alert(
        "start",
        f"Bot started | strategy={Config.STRATEGY_LABEL or '(single)'} | DRY_RUN={Config.DRY_RUN}",
    )
    log("Entering main loop (listening for markets).")

    while True:
        try:
            if _shutdown_requested:
                log("Shutdown requested, finishing current work and exiting.")
                break

            if not rotate_and_check_limits(st, trader):
                with _state_lock:
                    reason = st.halt_reason or "risk limits"
                log(f"Exiting main loop: {reason}")
                break

            if in_cooldown(st):
                time.sleep(Config.POLL_SECONDS)
                continue

            pos = get_position(st)
            maybe_sweep_redeemable_positions(trader)
            po = get_pending_order(st)

            if po is not None:
                if po.action == "EXIT":
                    try:
                        created = parse_iso(po.created_at_iso)
                        age_sec = (utc_now() - created).total_seconds()
                        if age_sec >= 2 * Config.ORDER_RECONCILE_TIMEOUT_SEC:
                            order = trader.get_order(po.order_id) if po.order_id else None
                            if isinstance(order, dict):
                                status = str(_pick(order, "status", "state", "order_status", "orderStatus", default="")).lower()
                                if status in {"filled", "matched", "complete", "completed", "confirmed"}:
                                    matched = sf(_pick(order, "size_matched", "matched_size", "filled_size", "filledSize"), 0.0) or 0.0
                                    matched_usdc = _to_usdc_dollars(_pick(order, "matched_usdc", "filled_amount", "filledAmount", "notional", "usdc")) or 0.0
                                    if matched > 0 and pos:
                                        po.matched_shares = matched
                                        if matched_usdc > 0:
                                            po.matched_usdc = matched_usdc
                                        po.avg_price = sf(_pick(order, "avg_price", "avgPrice", "price"), None)
                                        if po.avg_price is None and matched > 0 and matched_usdc > 0:
                                            po.avg_price = matched_usdc / matched
                                        po.avg_price = po.avg_price or po.worst_price or 0.5
                                        po.final = True
                                        po.success = True
                                        set_pending_order(st, po)
                                        finalize_exit_from_pending(st, pos, po.avg_price, "runtime_recovered", trader)
                                        continue
                            set_pending_order(st, None)
                            log(f"Cleared stuck pending exit: {po.market_slug} (age={age_sec:.0f}s), will retry.")
                            audit("runtime_pending_exit_cleared", market_slug=po.market_slug, order_id=po.order_id)
                            continue
                    except Exception as e:
                        audit("runtime_pending_exit_check_error", market_slug=po.market_slug if po else "", error=str(e))
                time.sleep(Config.POLL_SECONDS)
                continue

            if pos is not None:
                pos_secs_left = (parse_iso(pos.market_end_iso) - utc_now()).total_seconds()
                market_ws.ensure_assets_subscribed([pos.token_id])
                manage_position(pos, market_ws, trader, st, reconciler, binance)
                if not rotate_and_check_limits(st, trader):
                    break
                time.sleep(poll_seconds_for_time_left(pos_secs_left, has_position=True))
                continue

            if _shutdown_requested:
                break

            try:
                raw_markets = gamma.get_active_btc_5m_markets()
            except Exception as e:
                connectivity_failures += 1
                audit("gamma_error", error=str(e), connectivity_failures=connectivity_failures)
                if connectivity_failures >= Config.MAX_CONSECUTIVE_CONNECTIVITY_FAILURES:
                    halt_bot(st, f"too many connectivity failures ({connectivity_failures})")
                    break
                set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
                time.sleep(5)
                continue

            now_utc = utc_now()
            markets = []
            parse_failures = 0
            for x in raw_markets:
                m = parse_market(x)
                if not m:
                    parse_failures += 1
                    continue
                if (m["end_time"] - now_utc).total_seconds() <= 1:
                    continue
                markets.append(m)

            in_window = [m for m in markets if in_entry_window(m)]
            traded_slugs = get_traded_slugs(st)
            in_window_untraded = [m for m in in_window if m["slug"] not in traded_slugs]
            now_ts_log = time.time()
            closest_sec = min((seconds_to_close(m) for m in markets), default=None)
            closest_market = min(markets, key=lambda m: seconds_to_close(m), default=None) if markets else None
            closest_btc_snap = get_btc_reference_snapshot(closest_market, binance) if closest_market else None

            # When no btc 5m at all: back off to avoid hammering API and log spam
            if not raw_markets:
                audit("markets_empty", note="no btc 5m markets from Gamma")
                log(f"No btc 5m markets; next fetch in {Config.NO_MARKETS_BACKOFF_SEC}s")
                time.sleep(Config.NO_MARKETS_BACKOFF_SEC)
                continue

            # Log market stats at most every MARKETS_LOG_INTERVAL_SEC when nothing to trade
            if Config.VERBOSE and (now_ts_log - last_markets_log_ts >= Config.MARKETS_LOG_INTERVAL_SEC):
                closest = f"; closest in {int(closest_sec)}s" if closest_sec is not None else ""
                btc_hint = ""
                if closest_btc_snap:
                    btc_hint = (
                        f" | btc_live={_fmt_num(closest_btc_snap['live_btc'], 2)} "
                        f"live_src={closest_btc_snap['live_source']} "
                        f"btc_ref={_fmt_num(closest_btc_snap['ref_btc'], 2)} "
                        f"ref_src={closest_btc_snap['ref_source']} "
                        f"diff={_fmt_num(closest_btc_snap['btc_diff'], 2)} "
                        f"signed_diff={_fmt_num(closest_btc_snap['signed_btc_diff'], 2)}"
                    )
                log(
                    f"Markets: {len(raw_markets)} btc 5m, {len(markets)} not expired; "
                    f"{len(in_window)} in entry window ({Config.ENTRY_WINDOW_MIN_SEC}–{Config.ENTRY_WINDOW_MAX_SEC}s), "
                    f"{len(in_window_untraded)} untraded{closest}{btc_hint}"
                )
                last_markets_log_ts = now_ts_log

            if not markets:
                if raw_markets and parse_failures >= len(raw_markets):
                    audit("markets_empty", note="gamma rows present but parse_market failed for all (API shape?)")
                else:
                    audit("markets_empty", note="all markets expired or within 1s of end")
                time.sleep(poll_seconds_for_time_left(closest_sec))
                continue
            connectivity_failures = 0

            now_ts = time.time()
            if now_ts - last_heartbeat_ts >= Config.HEARTBEAT_INTERVAL_SEC:
                last_heartbeat_ts = now_ts
                with _state_lock:
                    pnl_today = st.realized_pnl_today
                    pnl_total = st.realized_pnl_total
                pv, cash_h, pos_v, pv_src = estimate_portfolio_usdc(trader, st)
                refp = _portfolio_reference_total
                sess = (pv - refp) if (refp is not None and pv is not None) else None
                port_part = ""
                if pv is not None:
                    if sess is not None:
                        port_part = (
                            f" | portfolio≈{pv:.2f} (cash={cash_h:.2f} positions={pos_v:.2f} src={pv_src}) "
                            f"session_portfolio_pnl={sess:+.2f}"
                        )
                    else:
                        port_part = f" | portfolio≈{pv:.2f} (cash={cash_h:.2f} positions={pos_v:.2f} src={pv_src})"
                log(
                    f"Heartbeat | book_pnl today={pnl_today:+.2f} total={pnl_total:+.2f}{port_part} "
                    f"DRY_RUN={Config.DRY_RUN}"
                )
                if pv is not None and sess is not None:
                    hb_msg = f"Alive | book pnl {pnl_today:+.2f} / {pnl_total:+.2f} | est_port {pv:.2f} sess {sess:+.2f}"
                elif pv is not None:
                    hb_msg = f"Alive | book pnl {pnl_today:+.2f} / {pnl_total:+.2f} | est_port {pv:.2f}"
                else:
                    hb_msg = f"Alive | book pnl {pnl_today:+.2f} / {pnl_total:+.2f}"
                send_alert("heartbeat", hb_msg)
                if pv is not None:
                    audit(
                        "heartbeat",
                        realized_pnl_today=pnl_today,
                        realized_pnl_total=pnl_total,
                        portfolio_usdc=pv,
                        cash_usdc=cash_h,
                        position_mtm_usdc=pos_v,
                        positions_value_source=pv_src,
                        session_portfolio_pnl=sess,
                        portfolio_ref_usdc=refp,
                        dry_run=Config.DRY_RUN,
                    )

            market = choose_market(markets, traded_slugs)
            connectivity_failures = 0

            if market is None:
                if Config.VERBOSE and (now_ts_log - last_markets_log_ts >= Config.MARKETS_LOG_INTERVAL_SEC):
                    if in_window_untraded:
                        log("No market chosen: all in window were already traded this run.")
                    else:
                        btc_hint = ""
                        if closest_btc_snap:
                            btc_hint = (
                                f" | btc_live={_fmt_num(closest_btc_snap['live_btc'], 2)} "
                                f"live_src={closest_btc_snap['live_source']} "
                                f"btc_ref={_fmt_num(closest_btc_snap['ref_btc'], 2)} "
                                f"ref_src={closest_btc_snap['ref_source']} "
                                f"diff={_fmt_num(closest_btc_snap['btc_diff'], 2)} "
                                f"signed_diff={_fmt_num(closest_btc_snap['signed_btc_diff'], 2)}"
                            )
                        log(
                            f"No market chosen: none in {Config.ENTRY_WINDOW_MIN_SEC}–{Config.ENTRY_WINDOW_MAX_SEC}s-to-close window"
                            + (f" (closest in {int(closest_sec)}s)." if closest_sec is not None else ".")
                            + btc_hint
                        )
                    last_markets_log_ts = now_ts_log
                time.sleep(poll_seconds_for_time_left(closest_sec))
                continue

            yes_token = market["tokens"].get("yes", {}).get("token_id")
            no_token = market["tokens"].get("no", {}).get("token_id")
            if not yes_token or not no_token:
                audit("skip_missing_tokens", market_slug=market["slug"])
                time.sleep(poll_seconds_for_time_left(seconds_to_close(market)))
                continue

            market_ws.ensure_assets_subscribed([yes_token, no_token])

            yes_book = None
            no_book = None
            for _ in range(Config.BOOK_WAIT_RETRIES):
                yes_book = market_ws.get_live_book(yes_token)
                no_book = market_ws.get_live_book(no_token)
                if yes_book is not None and no_book is not None:
                    break
                time.sleep(Config.BOOK_WAIT_SLEEP_SEC)

            # Fallback to REST order book if WS has not produced both books yet, or if a book is stale.
            # Keep a separate flag for "price path degraded" so fallback streak is not polluted by
            # optional metadata refreshes (e.g., best_bid_size enrichment).
            yes_ws_fresh = yes_book is not None and is_book_fresh(yes_book, Config.ENTRY_MAX_BOOK_AGE_SEC)
            no_ws_fresh = no_book is not None and is_book_fresh(no_book, Config.ENTRY_MAX_BOOK_AGE_SEC)
            used_rest_fallback = False
            used_rest_price_fallback = False
            if not yes_ws_fresh:
                rest_book = trader.get_live_book_rest(yes_token)
                if rest_book is not None:
                    yes_book = rest_book
                    used_rest_fallback = True
                    used_rest_price_fallback = True
            if not no_ws_fresh:
                rest_book = trader.get_live_book_rest(no_token)
                if rest_book is not None:
                    no_book = rest_book
                    used_rest_fallback = True
                    used_rest_price_fallback = True

            used_synth_fallback = False
            if Config.DRY_RUN and Config.ALLOW_SYNTHETIC_ENTRY_DRY_RUN:
                if yes_book is None or not is_book_fresh(yes_book, Config.ENTRY_MAX_BOOK_AGE_SEC):
                    synth_book = trader.get_live_book_synthetic(yes_token)
                    if synth_book is not None:
                        yes_book = synth_book
                        used_synth_fallback = True
                if no_book is None or not is_book_fresh(no_book, Config.ENTRY_MAX_BOOK_AGE_SEC):
                    synth_book = trader.get_live_book_synthetic(no_token)
                    if synth_book is not None:
                        no_book = synth_book
                        used_synth_fallback = True

            if Config.ENTRY_MIN_BEST_BID_SIZE_SHARES > 0:
                if yes_book is not None and yes_book.best_bid_size is None:
                    rb = trader.get_live_book_rest(yes_token)
                    if rb is not None:
                        yes_book = rb
                        used_rest_fallback = True
                if no_book is not None and no_book.best_bid_size is None:
                    rb = trader.get_live_book_rest(no_token)
                    if rb is not None:
                        no_book = rb
                        used_rest_fallback = True

            global _entry_rest_fallback_streak_by_slug
            market_slug = str(market["slug"])
            cur_streak = int(_entry_rest_fallback_streak_by_slug.get(market_slug, 0))
            # Only count fallback streak when WS price-book is degraded.
            if used_rest_price_fallback:
                cur_streak += 1
            else:
                cur_streak = 0
            _entry_rest_fallback_streak_by_slug[market_slug] = cur_streak

            enforce_fallback_streak = (
                (not Config.DRY_RUN) or Config.ENTRY_ENFORCE_REST_FALLBACK_STREAK_IN_DRY_RUN
            )
            if (
                enforce_fallback_streak
                and
                Config.ENTRY_MAX_REST_FALLBACK_STREAK > 0
                and cur_streak >= Config.ENTRY_MAX_REST_FALLBACK_STREAK
            ):
                if Config.VERBOSE:
                    log(
                        f"Entry skipped for {market['slug']}: REST book fallback streak "
                        f"({cur_streak} >= {Config.ENTRY_MAX_REST_FALLBACK_STREAK})"
                    )
                audit("decision_skip", market_slug=market["slug"], note="rest_fallback_streak")
                time.sleep(poll_seconds_for_time_left(seconds_to_close(market)))
                continue

            btc_snap = get_btc_reference_snapshot(market, binance)
            btc_log = (
                f"btc_live={_fmt_num(btc_snap['live_btc'], 2)} "
                f"live_src={btc_snap['live_source']} "
                f"btc_ref={_fmt_num(btc_snap['ref_btc'], 2)} "
                f"ref_src={btc_snap['ref_source']} "
                f"diff={_fmt_num(btc_snap['btc_diff'], 2)} "
                f"signed_diff={_fmt_num(btc_snap['signed_btc_diff'], 2)}"
            )

            fail_reason: list = []
            d = build_decision(market, yes_book, no_book, binance, fail_reason=fail_reason) if (yes_book or no_book) else None
            bot_view_log = format_bot_view(yes_book, no_book, d["side"] if d else None)
            if yes_book is None or no_book is None:
                fail_reason.append("missing yes or no book after WS/REST fallback")
            if d is None:
                reason = fail_reason[0] if fail_reason else "filters or stale/missing book"
                if Config.VERBOSE:
                    log(f"Entry skipped for {market['slug']}: {reason} | {btc_log} | {bot_view_log}")
                audit(
                    "decision_skip",
                    market_slug=market["slug"],
                    note=reason
                )
                time.sleep(poll_seconds_for_time_left(seconds_to_close(market)))
                continue

            if used_rest_fallback and Config.VERBOSE:
                log(f"Entry book fallback used for {market['slug']}: REST order book")
            if used_synth_fallback and Config.VERBOSE:
                log(f"Entry book fallback used for {market['slug']}: synthetic last-trade price (DRY_RUN)")
            log(
                f"{_strat_prefix()}Entry attempt: {market['slug']} | strategy={Config.STRATEGY_LABEL or '(unset)'} | "
                f"side={d['side']} bid={d['bid']:.3f} ask={d['ask']:.3f} spread={(d['ask'] - d['bid']):.3f} "
                f"stop={d['stop_price']:.3f} DRY_RUN={Config.DRY_RUN} | {btc_log} | {bot_view_log}"
            )
            reconciler.ensure_market_subscription(market["condition_id"])
            place_entry(market, d, trader, st, reconciler)

            if not rotate_and_check_limits(st, trader):
                break

            pos = get_position(st)
            if pos is not None:
                pos_secs_left = (parse_iso(pos.market_end_iso) - utc_now()).total_seconds()
                market_ws.ensure_assets_subscribed([pos.token_id])
                manage_position(pos, market_ws, trader, st, reconciler, binance)
                if not rotate_and_check_limits(st, trader):
                    break
                time.sleep(poll_seconds_for_time_left(pos_secs_left, has_position=True))
            else:
                time.sleep(poll_seconds_for_time_left(seconds_to_close(market)))

        except KeyboardInterrupt:
            _shutdown_requested = True
            audit("bot_stopped", reason="keyboard_interrupt")
            send_alert("stop", "Bot stopped (keyboard/signal)")
            break
        except requests.RequestException as e:
            connectivity_failures += 1
            audit("connectivity_error", error=str(e), connectivity_failures=connectivity_failures)
            if connectivity_failures >= Config.MAX_CONSECUTIVE_CONNECTIVITY_FAILURES:
                halt_bot(st, f"too many connectivity exceptions ({connectivity_failures})")
                break
            set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
            time.sleep(5)
        except Exception as e:
            loop_exceptions += 1
            audit("main_loop_exception", error=str(e), loop_exceptions=loop_exceptions)
            if loop_exceptions >= Config.MAX_MAIN_LOOP_EXCEPTIONS:
                halt_bot(st, f"too many main loop exceptions ({loop_exceptions})")
                break
            set_cooldown(st, Config.COOLDOWN_AFTER_FAILURE_SEC)
            time.sleep(5)

    try:
        reconciler.stop()
    except Exception:
        pass

    try:
        market_ws.stop()
    except Exception:
        pass

    # Session results summary
    with _state_lock:
        pnl_today = st.realized_pnl_today
        pnl_total = st.realized_pnl_total
        consec = st.consecutive_losses
        halted = st.halted
        halt_reason = st.halt_reason
    run_sec = time.time() - _health_start_time
    run_m, run_s = int(run_sec // 60), int(run_sec % 60)
    log("--- Session summary ---")
    log(f"  Run duration: {run_m}m {run_s}s  |  PnL today: {pnl_today:+.2f}  |  PnL total: {pnl_total:+.2f}")
    log(f"  Consecutive losses: {consec}  |  Halted: {halted}" + (f" ({halt_reason})" if halt_reason else ""))
    log("------------------------")
    log("Shutdown complete.")
    send_alert("stop", f"Bot shutdown complete. Run {run_m}m {run_s}s | PnL today: {pnl_today:+.2f} | PnL total: {pnl_total:+.2f}")

def _handle_signal(signum, frame):
    global _shutdown_requested
    _shutdown_requested = True
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)
    _mw = os.getenv("PM_MULTI_WORKER", "").strip().lower()
    _dw = os.getenv("PM_DUAL_WORKER", "").strip().lower()
    if _mw in ("1", "true", "yes") or _dw in ("1", "true", "yes"):
        run()
    else:
        _single = os.getenv("PM_MULTI_LAUNCHER", os.getenv("PM_DUAL_LAUNCHER", "1")).strip().lower()
        if _single in ("0", "false", "off", "single"):
            run()
        else:
            run_multi_launcher()
