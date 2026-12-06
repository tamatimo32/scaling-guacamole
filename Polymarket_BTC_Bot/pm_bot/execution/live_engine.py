from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
import json
from pathlib import Path
import random
import threading
import time
from typing import Any, Optional
import requests

from pm_bot.clients.btc_price_client import BtcPriceClient
from pm_bot.clients.clob_ws import MarketWsClient, UserChannelReconciler
from pm_bot.clients.data_api_v2 import PolymarketDataApiV2Client
from pm_bot.clients.gamma_client import GammaClient
from pm_bot.clients.telegram_notifier import TelegramNotifier
from pm_bot.clients.trader import OrderType, RedeemManager, Trader
from pm_bot.config import Config, _strategy_data_path, normalize_strategy_name
from pm_bot.models import LiveBook, LivePosition, PendingOrder, RuntimeState, TradeDecision
from pm_bot.strategies.base import BaseStrategy, create_strategy
from pm_bot.strategies.quant_math import polymarket_taker_fee_usdc
from pm_bot.utils import (
    append_live_csv,
    audit,
    dt_to_iso,
    ensure_live_csv,
    floor_to_tick,
    log,
    parse_gamma_btc_market,
    parse_iso,
    round_tick,
    sf,
    today_utc_str,
    utc_now,
)


class LiveBotEngine:
    """
    Production single-process Polymarket BTC 5-minute bot engine.
    Keeps live/dry-run trading cleanly isolated from strategy math & historical CSV scripts.
    """

    def __init__(self, strategy: Optional[BaseStrategy] = None) -> None:
        self.strategy: BaseStrategy = strategy or create_strategy(Config.ACTIVE_STRATEGY)
        # If caller injected an explicit strategy object without overriding STATE_FILE (e.g. in custom scripts),
        # bind runtime files to `(Config.DRY_RUN, self.strategy.name)` so strategies never share files.
        default_bound_state = _strategy_data_path(Config.DRY_RUN, Config.ACTIVE_STRATEGY, "state.json")
        if normalize_strategy_name(self.strategy.name) != normalize_strategy_name(Config.ACTIVE_STRATEGY):
            if Path(Config.STATE_FILE).resolve() == Path(default_bound_state).resolve():
                Config.set_strategy(self.strategy.name)

        self._state_lock = threading.Lock()
        self.state: RuntimeState = self._load_state()
        self.shutdown_requested: bool = False

        self.trader = Trader(require_auth=not Config.DRY_RUN)
        self.gamma = GammaClient()
        self.data_api = PolymarketDataApiV2Client()
        self.redeem_mgr = RedeemManager(self.trader, self.data_api)
        self.telegram = TelegramNotifier()
        self.market_ws = MarketWsClient()
        self.btc_client = BtcPriceClient(
            polybolt_creds=self.trader.creds if self.trader.authenticated else None
        )
        self.reconciler = UserChannelReconciler(
            creds=self.trader.creds,
            get_pending_fn=self.get_pending_order,
            set_pending_fn=self.set_pending_order,
            get_active_condition_fn=lambda: (p.condition_id if (p := self.get_position()) else None),
        )

        self._portfolio_ref_usdc: Optional[float] = None
        self._last_portfolio_check_ts: float = 0.0
        self._unredeemed_win_until_ts: float = 0.0
        self._last_pending_redeem_try_ts: float = 0.0
        self._rest_fallback_streak: dict[str, int] = {}
        self._order_attempts_by_slug: dict[str, int] = {}

    def _strategy_key(self) -> str:
        strat_obj = getattr(self, "strategy", None)
        raw = getattr(strat_obj, "name", None) or Config.ACTIVE_STRATEGY
        return normalize_strategy_name(raw)

    @staticmethod
    def _uses_quant_twap(strategy_name: Optional[str]) -> bool:
        return normalize_strategy_name(strategy_name) in {"quant", "bb_adx", "meta_ens"}

    # ------------------------------------------------------------------
    # State Persistence
    # ------------------------------------------------------------------

    def _load_state(self) -> RuntimeState:
        want_mode = "DRY_RUN" if Config.DRY_RUN else "LIVE"
        want_strat = self._strategy_key()
        p = Path(Config.STATE_FILE)
        raw: Optional[dict[str, Any]] = None

        if p.exists():
            try:
                cand = json.loads(p.read_text(encoding="utf-8"))
                file_mode = str(cand.get("mode") or "").strip().upper()
                file_strat_raw = str(cand.get("strategy") or "").strip()
                file_strat = normalize_strategy_name(file_strat_raw) if file_strat_raw else ""
                # Strictly refuse cross-mode or cross-strategy state loading so modes & strategies never intermingle
                if file_mode and file_mode != want_mode:
                    log(f"Ignoring {file_mode} state in {p}; initializing clean {want_mode} ({want_strat}) state.")
                elif file_strat and file_strat != want_strat:
                    log(f"Ignoring strategy={file_strat} state in {p}; initializing clean {want_strat} state.")
                else:
                    raw = cand
            except Exception:
                raw = None

        if raw is None:
            st = RuntimeState(day_utc=today_utc_str(), mode=want_mode, strategy=want_strat)
            self._save_state_unlocked(st)
            return st
        try:
            st = RuntimeState(
                day_utc=raw.get("day_utc", today_utc_str()),
                mode=want_mode,
                strategy=want_strat,
                realized_pnl_today=float(raw.get("realized_pnl_today", 0.0)),
                realized_pnl_total=float(raw.get("realized_pnl_total", 0.0)),
                consecutive_losses=int(raw.get("consecutive_losses", 0)),
                cooldown_until_ts=float(raw.get("cooldown_until_ts", 0.0)),
                halted=bool(raw.get("halted", False)),
                halt_reason=str(raw.get("halt_reason", "")),
                traded_slugs=list(raw.get("traded_slugs", [])),
                pending_redeems=list(raw.get("pending_redeems", [])),
                position=raw.get("position"),
                pending_order=raw.get("pending_order"),
            )
            if Config.RESET_DAILY_RISK_ON_START:
                st.day_utc = today_utc_str()
                st.realized_pnl_today = 0.0
                st.consecutive_losses = 0
                st.cooldown_until_ts = 0.0
            if Config.RESET_TOTAL_PNL_ON_START:
                st.realized_pnl_total = 0.0
            self._save_state_unlocked(st)
            return st
        except Exception:
            return RuntimeState(day_utc=today_utc_str(), mode=want_mode, strategy=want_strat)

    def _save_state_unlocked(self, st: RuntimeState) -> None:
        p = Path(Config.STATE_FILE)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(st), indent=2), encoding="utf-8")
        tmp.replace(p)

    def get_position(self) -> Optional[LivePosition]:
        with self._state_lock:
            return LivePosition(**self.state.position) if self.state.position else None

    def set_position(self, pos: Optional[LivePosition]) -> None:
        with self._state_lock:
            self.state.position = asdict(pos) if pos else None
            self._save_state_unlocked(self.state)

    def get_pending_order(self) -> Optional[PendingOrder]:
        with self._state_lock:
            return PendingOrder(**self.state.pending_order) if self.state.pending_order else None

    def set_pending_order(self, po: Optional[PendingOrder]) -> None:
        with self._state_lock:
            self.state.pending_order = asdict(po) if po else None
            self._save_state_unlocked(self.state)

    def add_traded_slug(self, slug: str) -> None:
        with self._state_lock:
            if slug not in self.state.traded_slugs:
                self.state.traded_slugs.append(slug)
                self.state.traded_slugs = self.state.traded_slugs[-300:]
                self._save_state_unlocked(self.state)

    def set_cooldown(self, seconds: float) -> None:
        with self._state_lock:
            self.state.cooldown_until_ts = max(self.state.cooldown_until_ts, time.time() + seconds)
            self._save_state_unlocked(self.state)

    def record_pnl(self, pnl_usdc: float) -> float:
        with self._state_lock:
            today = today_utc_str()
            if self.state.day_utc != today:
                self.state.day_utc = today
                self.state.realized_pnl_today = 0.0
                self.state.consecutive_losses = 0
            self.state.realized_pnl_today += pnl_usdc
            self.state.realized_pnl_total += pnl_usdc
            self.state.consecutive_losses = (self.state.consecutive_losses + 1) if pnl_usdc < 0 else 0
            self._save_state_unlocked(self.state)
            return self.state.realized_pnl_today

    def halt(self, reason: str) -> None:
        with self._state_lock:
            self.state.halted = True
            self.state.halt_reason = reason
            self._save_state_unlocked(self.state)
        log(f"HALTED [{self._strategy_key()}]: {reason}")
        audit("bot_halted", strategy=self._strategy_key(), reason=reason)
        self.telegram.notify_alert(
            mode=self._mode_label(),
            title="BOT HALTED",
            detail=reason,
            strategy=self._strategy_key(),
        )

    def enqueue_pending_redeem(self, condition_id: str, market_slug: str) -> None:
        if not condition_id:
            return
        with self._state_lock:
            existing = {str(item.get("condition_id") or "").lower() for item in self.state.pending_redeems}
            if condition_id.lower() in existing:
                return
            self.state.pending_redeems.append(
                {
                    "condition_id": condition_id,
                    "market_slug": market_slug,
                    "queued_ts": round(time.time(), 2),
                    "attempts": 0,
                }
            )
            self.state.pending_redeems = self.state.pending_redeems[-50:]
            self._save_state_unlocked(self.state)

    def drain_pending_redeems(self, *, min_interval_sec: float = 15.0) -> None:
        if Config.DRY_RUN:
            return
        now_ts = time.time()
        last_try = getattr(self, "_last_pending_redeem_try_ts", 0.0)
        if (now_ts - last_try) < min_interval_sec:
            return
        with self._state_lock:
            queue = list(self.state.pending_redeems)
        if not queue:
            return
        self._last_pending_redeem_try_ts = now_ts
        remaining: list[dict[str, Any]] = []
        any_redeemed = False
        for item in queue:
            cid = str(item.get("condition_id") or "").strip()
            slug = str(item.get("market_slug") or cid[:16])
            queued_ts = float(item.get("queued_ts") or now_ts)
            attempts = int(item.get("attempts") or 0) + 1
            if not cid or (now_ts - queued_ts) > 21_600.0 or attempts > 60:
                continue
            if self.redeem_mgr.try_redeem(cid, slug):
                any_redeemed = True
                log(f"[LIVE] Deferred auto-redeem succeeded for {slug} ({cid[:14]}...)")
            else:
                remaining.append(
                    {
                        "condition_id": cid,
                        "market_slug": slug,
                        "queued_ts": queued_ts,
                        "attempts": attempts,
                    }
                )
        with self._state_lock:
            self.state.pending_redeems = remaining
            self._save_state_unlocked(self.state)
        if any_redeemed:
            self.trader.invalidate_balance_cache()
            if not remaining:
                self._unredeemed_win_until_ts = 0.0

    # ------------------------------------------------------------------
    # Portfolio & Risk Checks
    # ------------------------------------------------------------------

    def estimate_portfolio_usdc(self) -> Optional[float]:
        if Config.DRY_RUN or not self.trader.authenticated:
            return None
        cash = self.trader.get_balance_usdc(force_refresh=True)
        if cash is None:
            return None
        addr = self.trader.data_api_user_address
        mtm = self.data_api.fetch_portfolio_value_usdc(addr) if addr else None
        if mtm is None:
            return None
        pos = self.get_position()
        pos_floor = pos.filled_usdc if pos is not None else 0.0
        return round(cash + max(float(mtm), pos_floor), 2)

    def check_risk_limits(self) -> bool:
        with self._state_lock:
            if self.state.halted:
                return False
            consec_losses = self.state.consecutive_losses
            pnl_today = self.state.realized_pnl_today

        enforce_realized = (not Config.DRY_RUN) or bool(getattr(Config, "ENFORCE_RISK_LIMITS_DRY_RUN", False))
        if enforce_realized:
            max_consec = int(getattr(Config, "MAX_CONSECUTIVE_LOSSES", 0) or 0)
            if max_consec > 0 and consec_losses >= max_consec:
                self.halt(f"reached max consecutive losses ({consec_losses} >= {max_consec})")
                return False
            max_daily_loss = float(getattr(Config, "MAX_DAILY_LOSS_USDC", 0.0) or 0.0)
            if max_daily_loss > 0.0 and pnl_today <= -abs(max_daily_loss) + 1e-9:
                self.halt(f"daily realized loss {pnl_today:+.2f} USDC reached limit (-{abs(max_daily_loss):.2f} USDC)")
                return False

        if (
            not Config.DRY_RUN
            and Config.HALT_ON_PORTFOLIO_MIN_FRACTION
            and self._portfolio_ref_usdc is not None
            and self._portfolio_ref_usdc > 0
            and self.get_position() is None
            and self.get_pending_order() is None
            and time.time() >= self._unredeemed_win_until_ts
            and (time.time() - self._last_portfolio_check_ts) >= Config.PORTFOLIO_HALT_CHECK_MIN_INTERVAL_SEC
        ):
            self._last_portfolio_check_ts = time.time()
            cur = self.estimate_portfolio_usdc()
            loss_allowance = max(float(getattr(Config, "MAX_DAILY_LOSS_USDC", 10.0)), 2.0 * float(Config.STAKE_USDC))
            floor = min(
                self._portfolio_ref_usdc * Config.PORTFOLIO_MIN_FRACTION_OF_REF,
                max(0.0, self._portfolio_ref_usdc - loss_allowance),
            )
            if cur is not None and cur <= floor:
                self.halt(f"portfolio {cur:.2f} USDC <= floor {floor:.2f} USDC")
                return False
        return True

    # ------------------------------------------------------------------
    # Startup & Order Book Helpers
    # ------------------------------------------------------------------

    def startup_checks(self) -> None:
        ensure_live_csv()
        r = requests.get(f"{Config.CLOB_HOST}/ok", timeout=10)
        r.raise_for_status()

        if not Config.DRY_RUN:
            bal = self.trader.get_balance_usdc(force_refresh=True)
            funder_short = f"{self.trader.funder[:10]}..." if self.trader.funder else "auto"
            bcode_lbl = "active" if self.trader.builder_code else "none"
            log(
                f"SDK={self.trader.sdk_backend} | Wallet={funder_short} ({self.trader.wallet_type}) | "
                f"Collateral={bal if bal is not None else 'unknown'} USD | "
                f"BuilderCode={bcode_lbl} | Auto-redeem: {self.redeem_mgr.status_summary()}"
            )
            if bal is not None and bal < Config.MIN_BALANCE_USDC:
                raise RuntimeError(f"Balance {bal:.2f} USDC < MIN_BALANCE_USDC ({Config.MIN_BALANCE_USDC:.2f})")
            if Config.STARTUP_CANCEL_ALL:
                open_orders = self.trader.get_open_orders()
                if open_orders:
                    self.trader.cancel_all()
                    log(f"Cancelled {len(open_orders)} stale open order(s) on startup.")
            if Config.HALT_ON_PORTFOLIO_MIN_FRACTION:
                self._portfolio_ref_usdc = self.estimate_portfolio_usdc()
                if self._portfolio_ref_usdc is not None:
                    log(f"Session portfolio reference: {self._portfolio_ref_usdc:.2f} USDC")

        # Clear expired stale positions on startup
        pos = self.get_position()
        if pos is not None:
            if utc_now() >= parse_iso(pos.market_end_iso) + timedelta(seconds=60):
                log(f"Clearing expired startup position: {pos.market_slug}")
                self.set_position(None)

    def fetch_market_books(self, market: dict[str, Any]) -> tuple[Optional[LiveBook], Optional[LiveBook], bool]:
        ytid = str(market["tokens"]["yes"]["token_id"])
        ntid = str(market["tokens"]["no"]["token_id"])
        newly_subbed = self.market_ws.ensure_assets_subscribed([ytid, ntid])

        yb = self.market_ws.get_live_book(ytid)
        nb = self.market_ws.get_live_book(ntid)
        # Only wait briefly when tokens were JUST subscribed on this exact call;
        # never block 1.6s per loop on already-subscribed tokens or legitimate one-sided ($0.99/$0.01) WS books.
        if newly_subbed and (yb is None or nb is None):
            for _ in range(min(2, Config.BOOK_WAIT_RETRIES)):
                time.sleep(Config.BOOK_WAIT_SLEEP_SEC)
                yb = self.market_ws.get_live_book(ytid)
                nb = self.market_ws.get_live_book(ntid)
                if yb is not None and nb is not None:
                    break

        now_ts = time.time()
        ws_missing = (yb is None) or (nb is None)

        # Binary complement no-arbitrage sanity check (`YES + NO = $1.00`):
        # if one token's WS delta lagged behind the other (`|mid_y + mid_n - 1| > 0.06` or `ask_y + ask_n < 0.97`),
        # refresh both sides via REST immediately so strategy never evaluates a stale/desynced quote.
        binary_desync = False
        if yb is not None and nb is not None:
            if yb.is_crossed or nb.is_crossed:
                binary_desync = True
            elif yb.midpoint is not None and nb.midpoint is not None:
                if abs((yb.midpoint + nb.midpoint) - 1.0) > 0.06:
                    binary_desync = True
            elif yb.best_ask is not None and nb.best_ask is not None:
                if (yb.best_ask + nb.best_ask) < 0.97 or (yb.best_ask + nb.best_ask) > 1.12:
                    binary_desync = True

        rest_max_age = min(
            float(Config.ENTRY_MAX_BOOK_AGE_SEC),
            max(0.20, float(getattr(Config, "REST_FALLBACK_MAX_AGE_SEC", 0.50))),
        )
        yb_max_age = rest_max_age if (yb is not None and yb.source_event == "rest_fallback") else Config.ENTRY_MAX_BOOK_AGE_SEC
        nb_max_age = rest_max_age if (nb is not None and nb.source_event == "rest_fallback") else Config.ENTRY_MAX_BOOK_AGE_SEC

        need_yes_rest = (
            binary_desync
            or yb is None
            or yb.is_crossed
            or (now_ts - yb.last_update_ts) > yb_max_age
            or (yb.midpoint is None and yb.source_event not in {"book", "rest_fallback"})
        )
        need_no_rest = (
            binary_desync
            or nb is None
            or nb.is_crossed
            or (now_ts - nb.last_update_ts) > nb_max_age
            or (nb.midpoint is None and nb.source_event not in {"book", "rest_fallback"})
        )
        ws_degraded = False
        if need_yes_rest and need_no_rest:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=2) as pool:
                fy = pool.submit(self.trader.get_live_book_rest, ytid)
                fn = pool.submit(self.trader.get_live_book_rest, ntid)
                rby, rbn = fy.result(), fn.result()
            if rby is not None:
                if yb is not None:
                    rby.ofi_accum = yb.ofi_accum
                yb = rby
                self.market_ws.sync_from_rest_book(rby)
                ws_degraded = ws_missing or binary_desync
            if rbn is not None:
                if nb is not None:
                    rbn.ofi_accum = nb.ofi_accum
                nb = rbn
                self.market_ws.sync_from_rest_book(rbn)
                ws_degraded = ws_missing or binary_desync
        else:
            if need_yes_rest:
                rb = self.trader.get_live_book_rest(ytid)
                if rb is not None:
                    if yb is not None:
                        rb.ofi_accum = yb.ofi_accum
                    yb = rb
                    self.market_ws.sync_from_rest_book(rb)
                    ws_degraded = ws_missing or binary_desync
            if need_no_rest:
                rb = self.trader.get_live_book_rest(ntid)
                if rb is not None:
                    if nb is not None:
                        rb.ofi_accum = nb.ofi_accum
                    nb = rb
                    self.market_ws.sync_from_rest_book(rb)
                    ws_degraded = ws_missing or binary_desync

        if Config.DRY_RUN and Config.ALLOW_SYNTHETIC_ENTRY_DRY_RUN:
            if yb is None:
                yb = self.trader.get_live_book_synthetic(ytid)
            if nb is None:
                nb = self.trader.get_live_book_synthetic(ntid)

        return yb, nb, ws_degraded

    # ------------------------------------------------------------------
    # Entry, Exit & Resolution Execution (with Complete Analytical CSV)
    # ------------------------------------------------------------------

    @staticmethod
    def _mode_label() -> str:
        return "DRY_RUN" if Config.DRY_RUN else "LIVE"

    def place_entry(self, market: dict[str, Any], d: TradeDecision) -> bool:
        slug = market["slug"]
        cond_id = market["condition_id"]
        max_mkt_attempts = int(getattr(Config, "ENTRY_MAX_ATTEMPTS_PER_MARKET", 1) or 0)
        attempts_map = getattr(self, "_order_attempts_by_slug", None)
        if attempts_map is None:
            attempts_map = {}
            self._order_attempts_by_slug = attempts_map
        if max_mkt_attempts > 0 and attempts_map.get(slug, 0) >= max_mkt_attempts:
            return False

        if not Config.DRY_RUN and Config.MIN_BALANCE_USDC > 0:
            bal = self.trader.get_balance_usdc()
            if bal is not None and bal < (d.stake_usdc + Config.MIN_BALANCE_USDC):
                log(f"Skipping entry on {slug}: insufficient USDC ({bal:.2f})")
                return False

        # Pre-flight 0ms WS check + crash-through abort + $2.00 minimum depth guard right before network send
        use_fak = bool(getattr(Config, "ENTRY_USE_FAK", True) or Config.ENTRY_FOK_THEN_FAK)
        min_fak_usdc = min(float(d.stake_usdc), max(0.0, float(getattr(Config, "ENTRY_MIN_FAK_DEPTH_USDC", 2.0))))
        max_crash_drop = float(getattr(Config, "ENTRY_MAX_FAVORABLE_DROP", 0.03))
        min_bid_ratio = float(getattr(Config, "ENTRY_MIN_BID_DEPTH_RATIO", 0.10))
        ws_mgr = getattr(self, "market_ws", None)
        latest_ws = ws_mgr.get_live_book(d.token_id) if ws_mgr is not None else None
        cur_ask = latest_ws.best_ask if (latest_ws is not None and latest_ws.best_ask is not None) else d.ask
        cur_asz = latest_ws.best_ask_size if (latest_ws is not None and latest_ws.best_ask_size is not None) else d.ask_size

        if cur_ask > d.worst_buy + 1e-9:
            log(
                f"[{self._mode_label()}] Skip {slug}: live WS ask jumped {d.ask:.3f} -> {cur_ask:.3f} "
                f"(> worst={d.worst_buy:.3f}) before order send"
            )
            self.set_cooldown(0.20)
            return False

        if max_crash_drop > 0.0 and cur_ask < (d.ask - max_crash_drop - 1e-9):
            log(
                f"[{self._mode_label()}] Skip {slug}: adverse ask crash {d.ask:.3f} -> {cur_ask:.3f} "
                f"(>{max_crash_drop:.3f} drop) before order send"
            )
            self.set_cooldown(0.35)
            return False

        if (
            latest_ws is not None
            and latest_ws.best_bid_size is not None
            and latest_ws.best_ask_size is not None
            and latest_ws.best_ask_size >= 100.0
        ):
            bid_ratio = latest_ws.best_bid_size / max(1e-6, latest_ws.best_bid_size + latest_ws.best_ask_size)
            if bid_ratio < min_bid_ratio:
                log(
                    f"[{self._mode_label()}] Skip {slug}: severe L1 ask wall right before send "
                    f"(bid_ratio={bid_ratio:.1%}, bid_sz={latest_ws.best_bid_size:.1f}, ask_sz={latest_ws.best_ask_size:.1f})"
                )
                self.set_cooldown(0.35)
                return False

        if (
            use_fak
            and min_fak_usdc > 0.0
            and cur_asz is not None
            and cur_asz > 0.0
            and (d.worst_buy - cur_ask) < ((d.tick or 0.01) - 1e-9)
            and (cur_asz * cur_ask) + 1e-6 < min_fak_usdc
        ):
            log(
                f"[{self._mode_label()}] Skip {slug}: thin ask depth ${cur_asz * cur_ask:.2f} "
                f"< ${min_fak_usdc:.2f} min at cap {cur_ask:.3f}"
            )
            self.set_cooldown(0.35)
            return False

        if Config.DRY_RUN:
            ok_fill, filled_sh, filled_usdc, avg_px, fill_note = self.trader.simulate_fok_buy_rest(
                d.token_id,
                d.stake_usdc,
                d.worst_buy,
                fallback_ask=cur_ask,
                fallback_ask_size=cur_asz,
                allow_fak=use_fak,
                min_fill_usdc=(min_fak_usdc if use_fak else 0.0),
            )
            if not ok_fill:
                attempts_map[slug] = attempts_map.get(slug, 0) + 1
                # Immediately update cached WS book with the live L2 REST book observed during FOK/FAK check
                if ws_mgr is not None:
                    ws_mgr.sync_from_rest_book(self.trader.last_rest_book.get(str(d.token_id)))
                fail_st = "dry_run_fak_unfilled" if use_fak else "dry_run_fok_unfilled"
                log(
                    f"[DRY_RUN] ENTRY_FAIL {slug} | strat={d.strategy_name} side={d.side.upper()} "
                    f"ask={d.ask:.3f} worst={d.worst_buy:.3f}: {fill_note}"
                )
                self._write_decision_csv("ENTRY_FAIL", market, d, status=fail_st, note=fill_note)
                self.set_cooldown(min(0.35, float(Config.COOLDOWN_AFTER_FAILURE_SEC)))
                return False
            oid = f"DRY-{int(time.time() * 1000)}"
            pos = self._build_position_from_fill(market, d, oid, "dry_run_filled", filled_sh, filled_usdc, avg_px)
            self.set_position(pos)
            self.add_traded_slug(slug)
            self._write_decision_csv(
                "ENTRY", market, d, order_id=oid, matched_shares=filled_sh, usdc_amount=filled_usdc,
                status="dry_run_filled", note=fill_note
            )
            log(
                f"[DRY_RUN] ENTERED {slug} | strat={d.strategy_name} side={d.side.upper()} "
                f"@ {avg_px:.3f} (ask={d.ask:.3f}) shares={filled_sh:.2f} (${filled_usdc:.2f}) edge={d.net_edge or 0:+.3f}"
            )
            self.telegram.notify_entry(
                mode="DRY_RUN",
                slug=slug,
                strategy=d.strategy_name,
                side=d.side,
                price=avg_px,
                shares=filled_sh,
                usdc_spent=filled_usdc,
                secs_left=d.secs_to_close,
                btc_spot=d.btc_live,
                btc_target=d.btc_ref,
                model_prob=d.model_prob,
                net_edge=d.net_edge,
            )
            return True

        # LIVE execution: price-capped FAK (default) or FOK + instant fill extraction + 0.5s REST fallback
        def _scale_amt(v: Any) -> float:
            val = sf(v, 0.0) or 0.0
            return (val / 1_000_000.0) if val > 10_000.0 else val

        primary_use_fak = bool(getattr(Config, "ENTRY_USE_FAK", True))
        primary_ot = OrderType.FAK if primary_use_fak else OrderType.FOK
        resp: Optional[dict[str, Any]] = None
        unfilled_tokens = (
            "FOK",
            "FAK",
            "FULLY FILLED",
            "KILLED",
            "COULD NOT",
            "COULDN'T",
            "UNMATCHED",
            "NO MATCH",
            "NO ORDERS FOUND",
            "INSUFFICIENT LIQUIDITY",
        )
        for attempt in range(max(1, Config.ENTRY_API_MAX_RETRIES)):
            try:
                resp = self.trader.buy_market(d.token_id, d.stake_usdc, d.worst_buy, primary_ot)
                break
            except Exception as e:
                err_s = str(e).upper()
                if any(tok in err_s for tok in unfilled_tokens):
                    if (not primary_use_fak) and Config.ENTRY_FOK_THEN_FAK:
                        resp = {"success": False, "errorMsg": str(e)}
                        break
                    rb = self.trader.get_live_book_rest(d.token_id)
                    if ws_mgr is not None:
                        ws_mgr.sync_from_rest_book(rb)
                    attempts_map[slug] = attempts_map.get(slug, 0) + 1
                    live_ask_s = f"{rb.best_ask:.3f}" if (rb and rb.best_ask is not None) else "None"
                    fail_lbl = "fak_unfilled" if primary_use_fak else "fok_unfilled"
                    log(
                        f"[LIVE] ENTRY_FAIL {slug} | side={d.side.upper()} ask={d.ask:.3f} "
                        f"worst={d.worst_buy:.3f} (live_ask={live_ask_s}): {e}"
                    )
                    self._write_decision_csv("ENTRY_FAIL", market, d, status=fail_lbl, note=f"{e} (live_ask={live_ask_s})")
                    self.set_cooldown(min(0.35, float(Config.COOLDOWN_AFTER_FAILURE_SEC)))
                    return False
                if attempt + 1 < Config.ENTRY_API_MAX_RETRIES:
                    time.sleep(min(Config.ENTRY_API_RETRY_BASE_SEC * (2 ** attempt), Config.ENTRY_API_RETRY_MAX_SEC))
                    continue
                log(f"[LIVE] ENTRY_FAIL {slug} | side={d.side.upper()} error: {e}")
                self._write_decision_csv("ENTRY_FAIL", market, d, status="error", note=str(e))
                self.set_cooldown(Config.COOLDOWN_AFTER_FAILURE_SEC)
                return False

        if resp and not resp.get("success") and (not primary_use_fak) and Config.ENTRY_FOK_THEN_FAK:
            try:
                resp = self.trader.buy_market(d.token_id, d.stake_usdc, d.worst_buy, OrderType.FAK)
            except Exception as e:
                log(f"[LIVE] ENTRY_FAIL {slug} | side={d.side.upper()} FAK error: {e}")
                self._write_decision_csv("ENTRY_FAIL", market, d, status="fak_error", note=str(e))
                self.set_cooldown(Config.COOLDOWN_AFTER_FAILURE_SEC)
                return False

        if not resp or not resp.get("success") or not resp.get("orderID"):
            attempts_map[slug] = attempts_map.get(slug, 0) + 1
            rb = self.trader.get_live_book_rest(d.token_id)
            if ws_mgr is not None:
                ws_mgr.sync_from_rest_book(rb)
            rej_code = str((resp or {}).get("code") or "rejected")
            log(f"[LIVE] ENTRY_FAIL {slug} | side={d.side.upper()} rejected ({rej_code}): {resp}")
            self._write_decision_csv("ENTRY_FAIL", market, d, status=rej_code, note=json.dumps(resp or {}))
            self.set_cooldown(min(0.35, float(Config.COOLDOWN_AFTER_FAILURE_SEC)))
            return False

        oid = str(resp["orderID"])
        resp_status = str(resp.get("status") or "").strip().lower()
        taking_sh = _scale_amt(resp.get("takingAmount") or resp.get("taking_amount") or resp.get("size_matched") or resp.get("matched_size"))
        making_usdc = _scale_amt(resp.get("makingAmount") or resp.get("making_amount") or resp.get("usdc_amount"))

        # Fast-path #1: `post_order()` already returned a synchronous FOK match with valid fill amounts
        if resp_status in {"matched", "confirmed", "filled", "completed"} and taking_sh > 0:
            if making_usdc > 0 and 0.01 <= (making_usdc / taking_sh) <= 0.999:
                avg_px = making_usdc / taking_sh
                usdc_spent = making_usdc
            else:
                avg_px = sf(resp.get("avg_price") or resp.get("price"), d.ask) or d.ask
                usdc_spent = taking_sh * avg_px
            sh = taking_sh
            fill_status = resp_status
        else:
            # Fast-path #2: Keep UserChannelReconciler active AND poll REST `get_order` starting at 0.5s
            # so an unmatched/cancelled order never wastes 20s of the entry window.
            po = PendingOrder(
                order_id=oid,
                market_slug=slug,
                market_id=market["market_id"],
                condition_id=cond_id,
                token_id=d.token_id,
                side=d.side,
                action="ENTRY",
                created_at_iso=dt_to_iso(utc_now()),
                requested_amount=d.stake_usdc,
                worst_price=d.worst_buy,
                market_end_iso=dt_to_iso(market["end_time"]),
                stop_price=d.stop_price,
                target_price=d.btc_ref,
                entry_strategy=d.strategy_name,
            )
            self.set_pending_order(po)
            self.reconciler.ensure_market_subscription(cond_id)

            start_wait = time.time()
            deadline = start_wait + Config.ORDER_RECONCILE_TIMEOUT_SEC
            next_rest_poll = start_wait + 0.50
            terminal_fail_states = {"canceled", "cancelled", "unmatched", "failed", "rejected", "expired", "killed"}

            while time.time() < deadline:
                cur_po = self.get_pending_order()
                if cur_po and cur_po.final:
                    break
                now_w = time.time()
                if now_w >= next_rest_poll:
                    next_rest_poll = now_w + 1.0
                    order_info = self.trader.get_order(oid)
                    if isinstance(order_info, dict) and cur_po is not None:
                        matched = _scale_amt(order_info.get("size_matched") or order_info.get("matched_size"))
                        ost = str(order_info.get("status") or order_info.get("state") or "").strip().lower()
                        if matched > 0:
                            cur_po.matched_shares = matched
                            cur_po.avg_price = sf(order_info.get("avg_price") or order_info.get("price"), d.ask)
                            cur_po.matched_usdc = matched * (cur_po.avg_price or d.ask)
                            cur_po.status = ost or "matched"
                            cur_po.final = True
                            cur_po.success = True
                            self.set_pending_order(cur_po)
                            break
                        if ost in terminal_fail_states:
                            cur_po.status = ost
                            cur_po.final = True
                            cur_po.success = False
                            self.set_pending_order(cur_po)
                            break
                time.sleep(0.25)

            cur_po = self.get_pending_order()
            if cur_po and not cur_po.final:
                order_info = self.trader.get_order(oid)
                if isinstance(order_info, dict):
                    matched = _scale_amt(order_info.get("size_matched") or order_info.get("matched_size"))
                    if matched > 0:
                        cur_po.matched_shares = matched
                        cur_po.avg_price = sf(order_info.get("avg_price") or order_info.get("price"), d.ask)
                        cur_po.matched_usdc = matched * (cur_po.avg_price or d.ask)
                        cur_po.final = True
                        cur_po.success = True
                if not cur_po.final:
                    self.trader.cancel_order(oid)
                    self.set_pending_order(None)
                    self._write_decision_csv("ENTRY_FAIL", market, d, order_id=oid, status="reconcile_timeout", note="cancelled")
                    return False

            if not cur_po or not cur_po.success:
                attempts_map[slug] = attempts_map.get(slug, 0) + 1
                self.set_pending_order(None)
                rb = self.trader.get_live_book_rest(d.token_id)
                self.market_ws.sync_from_rest_book(rb)
                self._write_decision_csv(
                    "ENTRY_FAIL", market, d, order_id=oid, status=cur_po.status if cur_po else "unmatched", note="live_unmatched"
                )
                self.set_cooldown(min(0.5, float(Config.COOLDOWN_AFTER_FAILURE_SEC)))
                return False

            avg_px = cur_po.avg_price or d.ask
            sh = cur_po.matched_shares if cur_po.matched_shares > 0 else (d.stake_usdc / avg_px)
            usdc_spent = cur_po.matched_usdc if cur_po.matched_usdc > 0 else (sh * avg_px)
            fill_status = cur_po.status
            self.set_pending_order(None)

        self.trader.adjust_cached_balance(-usdc_spent)
        pos = self._build_position_from_fill(market, d, oid, fill_status, sh, usdc_spent, avg_px)
        self.set_position(pos)
        self.add_traded_slug(slug)
        self._write_decision_csv(
            "ENTRY", market, d, order_id=oid, matched_shares=sh, usdc_amount=usdc_spent,
            status=fill_status, note="live_fill"
        )
        log(
            f"[LIVE] ENTERED {slug} | strat={d.strategy_name} side={d.side.upper()} "
            f"@ {avg_px:.3f} shares={sh:.4f} (${usdc_spent:.2f})"
        )
        self.telegram.notify_entry(
            mode="LIVE",
            slug=slug,
            strategy=d.strategy_name,
            side=d.side,
            price=avg_px,
            shares=sh,
            usdc_spent=usdc_spent,
            secs_left=d.secs_to_close,
            btc_spot=d.btc_live,
            btc_target=d.btc_ref,
            model_prob=d.model_prob,
            net_edge=d.net_edge,
        )
        return True

    @staticmethod
    def _build_position_from_fill(
        market: dict[str, Any],
        d: TradeDecision,
        order_id: str,
        status: str,
        shares: float,
        usdc_spent: float,
        avg_px: float,
    ) -> LivePosition:
        fee_est = polymarket_taker_fee_usdc(shares, avg_px, Config.TAKER_FEE_COEFF_BTC_SHORT)
        return LivePosition(
            market_slug=market["slug"],
            market_id=market["market_id"],
            condition_id=market["condition_id"],
            token_id=d.token_id,
            side=d.side,
            entry_time_iso=dt_to_iso(utc_now()),
            market_end_iso=dt_to_iso(market["end_time"]),
            entry_price_est=d.ask,
            shares_requested_est=d.est_shares,
            spent_usdc_requested=d.stake_usdc,
            stop_price=d.stop_price,
            target_price=d.btc_ref,
            entry_strategy=d.strategy_name,
            entry_order_id=order_id,
            entry_status=status,
            filled_shares=shares,
            filled_usdc=usdc_spent,
            avg_fill_price=avg_px,
            fill_confirmed=True,
            entry_secs_to_close=round(d.secs_to_close, 2),
            entry_btc_spot=d.btc_live,
            entry_btc_twap_60s=d.btc_twap_60s,
            entry_rv_per_sqrt_sec=d.rv_per_sqrt_sec,
            entry_spread=d.yes_spread if d.side == "yes" else d.no_spread,
            entry_micro_price=d.micro_price,
            entry_ofi=d.ofi,
            entry_model_prob=d.model_prob,
            entry_meta_prob=d.meta_prob,
            entry_fee_est_usdc=fee_est,
            entry_extra=dict(d.extra or {}),
        )

    def place_exit(self, pos: LivePosition, exit_bid: float, tick: float, reason: str, book: Optional[LiveBook] = None) -> bool:
        shares = pos.filled_shares
        if shares < Config.MIN_EXIT_SHARES:
            self.set_position(None)
            return False

        if not Config.DRY_RUN:
            bal_sh, _ = self.trader.get_conditional_token_balance_allowance(pos.token_id)
            if bal_sh is not None:
                if bal_sh < Config.MIN_EXIT_SHARES:
                    self.set_position(None)
                    return False
                if bal_sh + 1e-6 < shares:
                    shares = max(Config.MIN_EXIT_SHARES, bal_sh - 1e-6)

        worst_sell = round_tick(floor_to_tick(max(0.01, exit_bid - Config.SELL_WORST_SLIPPAGE), tick), tick)
        end_dt = parse_iso(pos.market_end_iso)
        btc_snap = self.btc_client.get_market_btc_snapshot(
            {"start_time": end_dt - timedelta(seconds=300), "end_time": end_dt, "target_price": pos.target_price}
        )
        secs_left = (end_dt - utc_now()).total_seconds()

        if Config.DRY_RUN:
            exit_fee = polymarket_taker_fee_usdc(shares, exit_bid, Config.TAKER_FEE_COEFF_BTC_SHORT)
            proceeds = shares * exit_bid - exit_fee
            net_pnl = proceeds - pos.filled_usdc - pos.entry_fee_est_usdc
            cum_today = self.record_pnl(net_pnl)
            self._write_position_close_csv(
                "EXIT", pos, exit_bid, shares, proceeds, exit_fee, net_pnl, cum_today,
                f"DRY-EXIT-{int(time.time() * 1000)}", "dry_run_exited", reason, secs_left, book, btc_snap
            )
            self.set_position(None)
            self.set_cooldown(Config.COOLDOWN_AFTER_EXIT_SEC)
            log(f"[DRY_RUN] EXITED {pos.market_slug} | reason={reason} @ {exit_bid:.3f} net_pnl={net_pnl:+.2f} USDC")
            self.telegram.notify_exit(
                mode="DRY_RUN",
                slug=pos.market_slug,
                side=pos.side,
                exit_px=exit_bid,
                reason=reason,
                net_pnl=net_pnl,
                cum_today=cum_today,
                strategy=pos.entry_strategy,
            )
            return True

        # Live sell with stop-loss FOK->FAK ladder + balance/allowance retry
        resp: Optional[dict[str, Any]] = None
        wcur = worst_sell
        deadline = time.time() + max(0.5, Config.EXIT_LADDER_MAX_SEC)
        while time.time() < deadline:
            for ot in (OrderType.FOK, OrderType.FAK):
                try:
                    resp = self._sell_with_allowance_retries(pos.token_id, shares, wcur, ot)
                    if resp and resp.get("success") and resp.get("orderID"):
                        break
                except Exception:
                    continue
            if resp and resp.get("success") and resp.get("orderID"):
                break
            wcur = max(0.01, round_tick(wcur - Config.EXIT_LADDER_TICK_STEPS * (tick or 0.01), tick or 0.01))
            time.sleep(0.1)

        if not resp or not resp.get("success"):
            append_live_csv(
                {
                    "mode": self._mode_label(),
                    "action": "EXIT_FAIL",
                    "strategy": pos.entry_strategy,
                    "market_slug": pos.market_slug,
                    "condition_id": pos.condition_id,
                    "side": pos.side,
                    "token_id": pos.token_id,
                    "secs_to_close": round(secs_left, 2),
                    "price": exit_bid,
                    "shares_requested": shares,
                    "status": "exit_failed",
                    "reason_or_note": reason,
                }
            )
            self.telegram.notify_alert(
                mode=self._mode_label(),
                title=f"EXIT FAILED ({pos.market_slug})",
                detail=f"Side: {pos.side.upper()} | Reason: {reason} | Target Bid: {exit_bid:.3f}",
                strategy=pos.entry_strategy,
            )
            return False

        oid = str(resp.get("orderID", ""))
        self.trader.invalidate_balance_cache()
        exit_fee = polymarket_taker_fee_usdc(shares, exit_bid, Config.TAKER_FEE_COEFF_BTC_SHORT)
        proceeds = shares * exit_bid
        net_pnl = proceeds - pos.filled_usdc
        cum_today = self.record_pnl(net_pnl)
        self._write_position_close_csv(
            "EXIT", pos, exit_bid, shares, proceeds, exit_fee, net_pnl, cum_today,
            oid, "live_exited", reason, secs_left, book, btc_snap
        )
        self.set_position(None)
        self.set_cooldown(Config.COOLDOWN_AFTER_EXIT_SEC)
        log(f"[LIVE] EXITED {pos.market_slug} | reason={reason} @ {exit_bid:.3f} pnl={net_pnl:+.2f} USDC")
        self.telegram.notify_exit(
            mode="LIVE",
            slug=pos.market_slug,
            side=pos.side,
            exit_px=exit_bid,
            reason=reason,
            net_pnl=net_pnl,
            cum_today=cum_today,
            strategy=pos.entry_strategy,
        )
        return True

    def _sell_with_allowance_retries(self, token_id: str, shares: float, worst_px: float, ot: OrderType) -> dict[str, Any]:
        last_exc: Optional[Exception] = None
        for i in range(max(1, Config.EXIT_BALANCE_ALLOWANCE_MAX_RETRIES)):
            try:
                return self.trader.sell_market(token_id, shares, worst_px, ot)
            except Exception as e:
                last_exc = e
                txt = str(e).lower()
                if ("allowance" in txt or "balance" in txt) and i + 1 < Config.EXIT_BALANCE_ALLOWANCE_MAX_RETRIES:
                    time.sleep(Config.EXIT_BALANCE_ALLOWANCE_RETRY_DELAY_SEC)
                    continue
                raise
        if last_exc:
            raise last_exc
        return {}

    def handle_resolved_position(self, pos: LivePosition) -> None:
        """
        Resolve settled positions safely after Chainlink/UMA grace window:
        1. Official Gamma market `winningOutcome` (with short retry if still finalizing)
        2. Exact 60-second BTC settlement TWAP (`btc.twap_60s >= pos.target_price`) fallback
        3. Polymarket Data API v2 `/v2/positions?status=CLOSED` (`realized_pnl`) ONLY when its sign
           agrees with binary payout (never accepting pre-redemption `-initialValue` on a WIN!)
        4. Persistent `pending_redeems` queue so delayed CTF redemptions complete across rollovers.
        """
        raw_mkt = self.gamma.get_market_by_slug(pos.market_slug)
        parsed = parse_gamma_btc_market(raw_mkt) if raw_mkt else None
        winning = parsed["winning"] if (parsed and parsed.get("winning") in {"yes", "no"}) else ""

        end_dt = parse_iso(pos.market_end_iso)
        if not Config.DRY_RUN and winning not in {"yes", "no"}:
            secs_past_end = (utc_now() - end_dt).total_seconds()
            if secs_past_end < 25.0:
                for _ in range(2):
                    time.sleep(2.0)
                    raw_mkt = self.gamma.get_market_by_slug(pos.market_slug)
                    parsed = parse_gamma_btc_market(raw_mkt) if raw_mkt else None
                    winning = parsed["winning"] if (parsed and parsed.get("winning") in {"yes", "no"}) else ""
                    if winning in {"yes", "no"}:
                        break

        btc_snap = self.btc_client.get_market_btc_snapshot(
            {"start_time": end_dt - timedelta(seconds=300), "end_time": end_dt, "target_price": pos.target_price},
            prefer_open_twap=self._uses_quant_twap(pos.entry_strategy),
        )
        target_px = pos.target_price if pos.target_price is not None else btc_snap.target_price
        settle_btc = btc_snap.twap_60s if btc_snap.twap_60s is not None else btc_snap.spot_price
        pnl_src = "gamma_winner"

        if winning not in {"yes", "no"} and settle_btc is not None and target_px is not None:
            winning = "yes" if settle_btc >= target_px else "no"
            pnl_src = "twap_60s_inference"

        redeem_ok = False
        api_pnl: Optional[float] = None
        if not Config.DRY_RUN:
            if winning == pos.side or winning not in {"yes", "no"}:
                redeem_ok = self.redeem_mgr.try_redeem(pos.condition_id, pos.market_slug)
            addr = self.trader.data_api_user_address
            if addr:
                api_pnl = self.data_api.fetch_closed_realized_pnl(addr, pos.condition_id, pos.token_id)

        won = (pos.side == winning) if winning in {"yes", "no"} else bool(redeem_ok)
        payout_px = 1.0 if won else 0.0
        payout_usdc = pos.filled_shares * payout_px

        if not Config.DRY_RUN:
            self.trader.invalidate_balance_cache()
            if won and not redeem_ok:
                self._unredeemed_win_until_ts = time.time() + 300.0
                self.enqueue_pending_redeem(pos.condition_id, pos.market_slug)
            elif redeem_ok:
                self._unredeemed_win_until_ts = 0.0

        # Guard against unredeemed Data API rows reporting `-initialValue` on a winning contract
        if api_pnl is not None and ((won and api_pnl > 0.0) or ((not won) and api_pnl <= 0.0)):
            net_pnl = api_pnl
            pnl_src = "data_api_v2_closed_pnl"
        else:
            fee_drag = pos.entry_fee_est_usdc if Config.DRY_RUN else 0.0
            net_pnl = payout_usdc - pos.filled_usdc - fee_drag

        extra_sfx = f"|{json.dumps(pos.entry_extra, separators=(',', ':'))}" if pos.entry_extra else ""
        cum_today = self.record_pnl(net_pnl)
        self._write_position_close_csv(
            "RESOLVED",
            pos,
            payout_px,
            pos.filled_shares,
            payout_usdc,
            0.0,
            net_pnl,
            cum_today,
            pos.entry_order_id or "",
            "settled_win" if won else "settled_loss",
            f"{pnl_src}|redeem={redeem_ok}{extra_sfx}",
            0.0,
            None,
            btc_snap,
        )
        self.add_traded_slug(pos.market_slug)
        self.set_position(None)
        log(
            f"[{self._mode_label()}] RESOLVED {pos.market_slug} | strat={pos.entry_strategy} "
            f"side={pos.side.upper()} won={won} pnl={net_pnl:+.2f} USDC ({pnl_src})"
        )
        with self._state_lock:
            cum_total = self.state.realized_pnl_total
        self.telegram.notify_resolved(
            mode=self._mode_label(),
            slug=pos.market_slug,
            side=pos.side,
            won=won,
            net_pnl=net_pnl,
            cum_today=cum_today,
            cum_total=cum_total,
            redeemed=redeem_ok,
            strategy=pos.entry_strategy,
        )

    def _write_decision_csv(
        self,
        action: str,
        market: dict[str, Any],
        d: TradeDecision,
        *,
        order_id: str = "",
        matched_shares: Optional[float] = None,
        usdc_amount: Optional[float] = None,
        status: str = "",
        note: str = "",
    ) -> None:
        with self._state_lock:
            cum_today = self.state.realized_pnl_today
        note_full = f"{note}|{json.dumps(d.extra, separators=(',', ':'))}" if d.extra else note
        append_live_csv(
            {
                "mode": self._mode_label(),
                "action": action,
                "strategy": d.strategy_name,
                "market_slug": market["slug"],
                "condition_id": market["condition_id"],
                "side": d.side,
                "token_id": d.token_id,
                "secs_to_close": round(d.secs_to_close, 2),
                "price": round(d.ask, 4),
                "bid": round(d.bid, 4),
                "ask": round(d.ask, 4),
                "spread": round(d.yes_spread if d.side == "yes" else d.no_spread, 4),
                "bid_size": d.bid_size,
                "ask_size": d.ask_size,
                "micro_price": round(d.micro_price, 5) if d.micro_price is not None else "",
                "ofi": round(d.ofi, 3),
                "btc_spot": round(d.btc_live, 2) if d.btc_live is not None else "",
                "btc_twap_60s": round(d.btc_twap_60s, 2) if d.btc_twap_60s is not None else "",
                "btc_target": round(d.btc_ref, 2) if d.btc_ref is not None else "",
                "btc_signed_diff": round(d.signed_btc_diff, 2) if d.signed_btc_diff is not None else "",
                "rv_per_sqrt_sec": round(d.rv_per_sqrt_sec, 7) if d.rv_per_sqrt_sec is not None else "",
                "model_prob": round(d.model_prob, 4) if d.model_prob is not None else "",
                "meta_prob": round(d.meta_prob, 4) if d.meta_prob is not None else "",
                "net_edge": round(d.net_edge, 4) if d.net_edge is not None else "",
                "shares_requested": round(d.est_shares, 4),
                "matched_shares": round(matched_shares, 4) if matched_shares is not None else "",
                "usdc_amount": round(usdc_amount if usdc_amount is not None else d.stake_usdc, 4),
                "est_fee_usdc": round(d.est_fee_usdc, 4),
                "pnl_usdc": "",
                "cum_pnl_today_usdc": round(cum_today, 4),
                "order_id": order_id,
                "status": status,
                "reason_or_note": note_full,
            }
        )

    def _write_position_close_csv(
        self,
        action: str,
        pos: LivePosition,
        exit_px: float,
        shares: float,
        proceeds_usdc: float,
        exit_fee_usdc: float,
        net_pnl: float,
        cum_today: float,
        order_id: str,
        status: str,
        note: str,
        secs_to_close: float,
        book: Optional[LiveBook],
        btc_snap: Any,
    ) -> None:
        append_live_csv(
            {
                "mode": self._mode_label(),
                "action": action,
                "strategy": pos.entry_strategy,
                "market_slug": pos.market_slug,
                "condition_id": pos.condition_id,
                "side": pos.side,
                "token_id": pos.token_id,
                "secs_to_close": round(max(0.0, secs_to_close), 2),
                "price": round(exit_px, 4),
                "bid": round(book.best_bid, 4) if (book and book.best_bid is not None) else "",
                "ask": round(book.best_ask, 4) if (book and book.best_ask is not None) else "",
                "spread": round(book.spread, 4) if (book and book.spread is not None) else (pos.entry_spread or ""),
                "bid_size": book.best_bid_size if book else "",
                "ask_size": book.best_ask_size if book else "",
                "micro_price": round(book.micro_price, 5) if (book and book.micro_price is not None) else (pos.entry_micro_price or ""),
                "ofi": round(book.ofi_accum, 3) if book else (pos.entry_ofi or ""),
                "btc_spot": round(btc_snap.spot_price, 2) if (btc_snap and btc_snap.spot_price) else (pos.entry_btc_spot or ""),
                "btc_twap_60s": round(btc_snap.twap_60s, 2) if (btc_snap and btc_snap.twap_60s) else (pos.entry_btc_twap_60s or ""),
                "btc_target": round(pos.target_price, 2) if pos.target_price else "",
                "btc_signed_diff": round(btc_snap.signed_diff, 2) if (btc_snap and btc_snap.signed_diff is not None) else "",
                "rv_per_sqrt_sec": round(btc_snap.rv_60s_per_sqrt_sec, 7) if (btc_snap and btc_snap.rv_60s_per_sqrt_sec) else (pos.entry_rv_per_sqrt_sec or ""),
                "model_prob": round(pos.entry_model_prob, 4) if pos.entry_model_prob is not None else "",
                "meta_prob": round(pos.entry_meta_prob, 4) if pos.entry_meta_prob is not None else "",
                "net_edge": "",
                "shares_requested": round(pos.filled_shares, 4),
                "matched_shares": round(shares, 4),
                "usdc_amount": round(proceeds_usdc, 4),
                "est_fee_usdc": round(exit_fee_usdc, 4),
                "pnl_usdc": round(net_pnl, 4),
                "cum_pnl_today_usdc": round(cum_today, 4),
                "order_id": order_id,
                "status": status,
                "reason_or_note": note,
            }
        )

    # ------------------------------------------------------------------
    # Main Loop
    # ------------------------------------------------------------------

    @staticmethod
    def _poll_interval(secs_left: Optional[float], has_pos: bool = False, in_window: bool = False) -> float:
        if secs_left is None:
            return Config.POLL_SECONDS
        if secs_left <= Config.FINAL_POLL_WINDOW_SEC:
            return Config.POSITION_HOT_POLL_SEC if has_pos else Config.FINAL_POLL_SECONDS
        if in_window or secs_left <= Config.HOT_POLL_WINDOW_SEC:
            return Config.POSITION_HOT_POLL_SEC if has_pos else Config.HOT_POLL_SECONDS
        return Config.POLL_SECONDS

    def run(self, *, duration_minutes: Optional[float] = None, max_cycles: Optional[int] = None) -> None:
        self.startup_checks()
        self.telegram.start()
        self.btc_client.start(seed_history_sec=900)
        self.market_ws.start()
        self.reconciler.start()

        deadline = (time.time() + duration_minutes * 60.0) if duration_minutes else None
        cycles = 0
        last_status_log = 0.0
        conn_errors = 0
        loop_errors = 0

        stake_desc = (
            f"Quarter-Kelly (cap ${Config.QUANT_MAX_STAKE_USDC:.2f})"
            if (self._uses_quant_twap(self.strategy.name) and Config.QUANT_USE_KELLY_SIZING)
            else f"${Config.STAKE_USDC:.2f} fixed"
        )
        startup_extra: Optional[str] = None
        if not Config.DRY_RUN:
            bal_now = self.trader.get_balance_usdc()
            bal_str = f"${bal_now:.2f}" if bal_now is not None else "unknown"
            startup_extra = (
                f"Wallet: {bal_str} USDC | Auto-Redeem: {self.redeem_mgr.status_summary()}\n"
                f"Limits: max_consec_losses={Config.MAX_CONSECUTIVE_LOSSES} | "
                f"max_daily_loss=${Config.MAX_DAILY_LOSS_USDC:.2f}"
            )
        log(
            f"Bot started | mode={self._mode_label()} | strategy={self.strategy.name} | "
            f"stake={stake_desc} | telegram={'on' if self.telegram.enabled else 'off'} | "
            f"state={Config.STATE_FILE} | csv={Config.LIVE_TRADES_CSV} | log={Config.CONSOLE_LOG_FILE}"
        )
        self.telegram.notify_startup(
            mode=self._mode_label(),
            strategy=self.strategy.name,
            stake_desc=stake_desc,
            csv_path=Config.LIVE_TRADES_CSV,
            extra_info=startup_extra,
        )
        try:
            while not self.shutdown_requested:
                if deadline is not None and time.time() >= deadline:
                    log("Reached configured run duration; stopping cleanly.")
                    break
                if max_cycles is not None and cycles >= max_cycles:
                    break
                cycles += 1

                if not self.check_risk_limits():
                    break

                with self._state_lock:
                    in_cd = time.time() < self.state.cooldown_until_ts
                if in_cd:
                    time.sleep(Config.POLL_SECONDS)
                    continue

                self.drain_pending_redeems()
                self.redeem_mgr.maybe_sweep()
                pos = self.get_position()

                if pos is not None:
                    end_dt = parse_iso(pos.market_end_iso)
                    secs_left = (end_dt - utc_now()).total_seconds()
                    if 0.0 <= secs_left <= 65.0:
                        self.btc_client.touch_hot_window(12.0)
                    grace_sec = max(4.0, float(getattr(Config, "RESOLUTION_GRACE_SEC", 12.0)))
                    if secs_left <= -grace_sec:
                        self.handle_resolved_position(pos)
                        continue

                    self.market_ws.ensure_assets_subscribed([pos.token_id])
                    book = self.market_ws.get_live_book(pos.token_id)
                    if book is None or (time.time() - book.last_update_ts) > Config.MAX_BOOK_AGE_SEC:
                        book = self.trader.get_live_book_rest(pos.token_id)
                    if book is not None:
                        btc_snap = self.btc_client.get_market_btc_snapshot(
                            {"start_time": end_dt - timedelta(seconds=300), "end_time": end_dt, "target_price": pos.target_price}
                        )
                        sig = self.strategy.evaluate_exit(pos, book, btc_snap, secs_left)
                        if sig is not None:
                            reason, exit_bid = sig
                            self.place_exit(pos, exit_bid, book.tick_size or 0.01, reason, book=book)
                    time.sleep(self._poll_interval(secs_left, has_pos=True))
                    continue

                # Discover active BTC 5m markets (20s TTL cached inside GammaClient)
                raw_markets = self.gamma.get_active_btc_5m_markets()
                conn_errors = 0
                now_dt = utc_now()
                markets = [
                    m for m in (parse_gamma_btc_market(r) for r in raw_markets)
                    if m and (m["end_time"] - now_dt).total_seconds() > 1.0
                ]
                if not markets:
                    time.sleep(Config.NO_MARKETS_BACKOFF_SEC)
                    continue

                # Pre-subscribe nearest active & next market tokens early (~5m ahead) so L1 quotes & OFI warm up
                sorted_mkts = sorted(markets, key=lambda m: (m["end_time"] - now_dt).total_seconds())
                warm_tids: list[str] = []
                all_active_tids: set[str] = set()
                for idx, m in enumerate(sorted_mkts):
                    yt = str(m.get("tokens", {}).get("yes", {}).get("token_id") or "")
                    nt = str(m.get("tokens", {}).get("no", {}).get("token_id") or "")
                    if yt:
                        all_active_tids.add(yt)
                    if nt:
                        all_active_tids.add(nt)
                    if idx < 2:
                        if yt:
                            warm_tids.append(yt)
                        if nt:
                            warm_tids.append(nt)
                if warm_tids:
                    self.market_ws.ensure_assets_subscribed(warm_tids)
                    self.market_ws.prune_stale_tokens(all_active_tids)

                with self._state_lock:
                    traded = set(self.state.traded_slugs)
                max_mkt_attempts = int(getattr(Config, "ENTRY_MAX_ATTEMPTS_PER_MARKET", 1) or 0)
                if max_mkt_attempts > 0:
                    traded |= {s for s, cnt in self._order_attempts_by_slug.items() if cnt >= max_mkt_attempts}
                if len(self._order_attempts_by_slug) > 200:
                    for k in list(self._order_attempts_by_slug.keys())[:-100]:
                        self._order_attempts_by_slug.pop(k, None)

                use_quant_twap = self._uses_quant_twap(self.strategy.name)
                candidates = [
                    m for m in sorted_mkts
                    if m["slug"] not in traded and self.strategy.in_entry_window((m["end_time"] - now_dt).total_seconds())
                ]
                closest = sorted_mkts[0]
                closest_secs = (closest["end_time"] - now_dt).total_seconds()
                if closest_secs <= 115.0:
                    self.btc_client.touch_hot_window(12.0)

                if not candidates:
                    if not Config.DRY_RUN and 45.0 <= closest_secs <= 135.0:
                        # Fix #1: Pre-warm SecureClient market metadata + keep secure_clob HTTP/2 socket warm
                        prewarm_fn = getattr(self.trader, "prewarm_market", None)
                        if callable(prewarm_fn):
                            prewarm_fn(closest)
                        keepalive_fn = getattr(self.trader, "keepalive_clob_async", None)
                        if callable(keepalive_fn):
                            keepalive_fn()
                        if 96.0 <= closest_secs <= 135.0 and self.trader.balance_cache_age_sec > 12.0:
                            self.trader.get_balance_usdc(force_refresh=True)
                    if Config.VERBOSE and (time.time() - last_status_log) >= Config.MARKETS_LOG_INTERVAL_SEC:
                        btc_s = self.btc_client.get_market_btc_snapshot(closest, prefer_open_twap=use_quant_twap)
                        log(
                            f"Scanning {len(markets)} active BTC 5m market(s) | next={closest['slug']} "
                            f"closes_in={closest_secs:.0f}s | btc={btc_s.spot_price or 0:.2f} "
                            f"twap60={btc_s.twap_60s or 0:.2f} target={btc_s.target_price or 0:.2f}"
                        )
                        last_status_log = time.time()
                    time.sleep(self._poll_interval(closest_secs))
                    continue

                target_mkt = min(
                    candidates,
                    key=lambda m: abs((m["end_time"] - now_dt).total_seconds() - Config.ENTRY_TARGET_SEC),
                )
                slug = target_mkt["slug"]
                self.btc_client.touch_hot_window(12.0)

                # Fix #1 safety net: ensure metadata + keep-alive socket are warm even if bot booted mid-window
                if not Config.DRY_RUN:
                    prewarm_fn = getattr(self.trader, "prewarm_market", None)
                    if callable(prewarm_fn):
                        prewarm_fn(target_mkt)
                    keepalive_fn = getattr(self.trader, "keepalive_clob_async", None)
                    if callable(keepalive_fn):
                        keepalive_fn()

                # Fix #2: Compute BTC spot + multi-TF BB/ADX indicators FIRST, then read fresh WS books LAST
                # (<1ms before `evaluate_entry` & `place_entry`) to eliminate stale-quote mismatch!
                btc_snap = self.btc_client.get_market_btc_snapshot(target_mkt, prefer_open_twap=use_quant_twap)
                btc_hist = (
                    self.btc_client.get_live_indicator_frame(btc_snap.spot_price)
                    if use_quant_twap
                    else None
                )

                secs_left = (target_mkt["end_time"] - utc_now()).total_seconds()
                yb, nb, used_rest = self.fetch_market_books(target_mkt)

                self._rest_fallback_streak[slug] = (self._rest_fallback_streak.get(slug, 0) + 1) if used_rest else 0
                if self._rest_fallback_streak[slug] == 3:
                    # Self-heal if Polymarket dropped a dynamic rollover subscription
                    self.market_ws.force_reconnect(reason=f"rest_fallback_streak:{slug}")
                if (
                    not Config.DRY_RUN
                    and Config.ENTRY_MAX_REST_FALLBACK_STREAK > 0
                    and self._rest_fallback_streak[slug] >= Config.ENTRY_MAX_REST_FALLBACK_STREAK
                ):
                    log(f"Skipping {slug}: WebSocket book degraded ({self._rest_fallback_streak[slug]} REST fallbacks)")
                    time.sleep(self._poll_interval(secs_left, in_window=True))
                    continue

                if yb is None or nb is None:
                    time.sleep(self._poll_interval(secs_left, in_window=True))
                    continue

                reasons: list[str] = []
                decision = self.strategy.evaluate_entry(
                    target_mkt,
                    yb,
                    nb,
                    btc_snap,
                    secs_left,
                    btc_1s_history=btc_hist,
                    fail_reasons=reasons,
                )
                if decision is None:
                    if Config.VERBOSE:
                        why = reasons[0] if reasons else "filtered"
                        now_log = time.time()
                        prev_skip = getattr(self, "_last_skip_sig", ("", "", 0.0))
                        if (slug, why) != (prev_skip[0], prev_skip[1]) or (now_log - prev_skip[2]) >= 5.0:
                            log(f"Skip {slug} ({secs_left:.0f}s left): {why}")
                            self._last_skip_sig = (slug, why, now_log)
                    time.sleep(self._poll_interval(secs_left, in_window=True))
                    continue

                self.place_entry(target_mkt, decision)
                time.sleep(self._poll_interval(secs_left, has_pos=True, in_window=True))

        except KeyboardInterrupt:
            log("Interrupted by user; shutting down cleanly.")
        except requests.RequestException as e:
            conn_errors += 1
            audit("network_exception", error=str(e), count=conn_errors)
            if conn_errors >= Config.MAX_CONSECUTIVE_CONNECTIVITY_FAILURES:
                self.halt(f"connectivity failures ({conn_errors})")
        except Exception as e:
            loop_errors += 1
            audit("loop_exception", error=str(e), count=loop_errors)
            if loop_errors >= Config.MAX_MAIN_LOOP_EXCEPTIONS:
                self.halt(f"unexpected exceptions ({loop_errors}): {e}")
        finally:
            self.reconciler.stop()
            self.market_ws.stop()
            self.btc_client.stop()
            with self._state_lock:
                pnl_today = self.state.realized_pnl_today
                pnl_total = self.state.realized_pnl_total
            log(
                f"Shutdown summary | PnL today: {pnl_today:+.2f} USDC | "
                f"PnL total: {pnl_total:+.2f} USDC | CSV: {Config.LIVE_TRADES_CSV}"
            )
            self.telegram.notify_shutdown(
                mode=self._mode_label(),
                pnl_today=pnl_today,
                pnl_total=pnl_total,
                strategy=self._strategy_key(),
            )
            self.telegram.stop()
