from __future__ import annotations

import os
import queue
import threading
from typing import Any, Optional
import requests

from pm_bot.config import Config
from pm_bot.utils import audit, log


class TelegramNotifier:
    """
    Non-blocking Telegram Bot API notifier for live & dry-run trading events.

    - Reads `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` from `.env` / environment.
    - Uses a background daemon worker thread + bounded queue so HTTP latency or
      Telegram API outages add 0ms to the hot trading loop and never interrupt orders.
    """

    def __init__(
        self,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> None:
        self.bot_token = (bot_token if bot_token is not None else os.getenv(Config.ENV_TELEGRAM_BOT_TOKEN, "")).strip()
        self.chat_id = (chat_id if chat_id is not None else os.getenv(Config.ENV_TELEGRAM_CHAT_ID, "")).strip()
        self.thread_id = (thread_id if thread_id is not None else os.getenv(Config.ENV_TELEGRAM_THREAD_ID, "")).strip()

        cfg_enabled = Config.TELEGRAM_ENABLED if enabled is None else bool(enabled)
        self.enabled = bool(cfg_enabled and self.bot_token and self.chat_id)

        self._queue: queue.Queue[Optional[str]] = queue.Queue(maxsize=200)
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._session = requests.Session()

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def start(self) -> None:
        if not self.enabled:
            return
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._worker = threading.Thread(target=self._run_worker, name="TelegramNotifier", daemon=True)
        self._worker.start()

    def stop(self, flush_timeout: float = 3.0) -> None:
        if self._worker is None or not self._worker.is_alive():
            return
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._worker.join(timeout=max(0.2, flush_timeout))

    def send_sync(self, text: str) -> tuple[bool, str]:
        """Send a single message synchronously (used by `--test-telegram` diagnostics)."""
        if not self.bot_token or not self.chat_id:
            return False, "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in .env"

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if self.thread_id and self.thread_id.isdigit():
            payload["message_thread_id"] = int(self.thread_id)

        try:
            resp = self._session.post(url, json=payload, timeout=8.0)
            if resp.status_code == 200:
                return True, "ok"
            return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            return False, str(e)

    def notify(self, text: str) -> None:
        """Enqueue a notification without blocking the trading loop."""
        if not self.enabled:
            return
        if Config.DRY_RUN and not Config.TELEGRAM_NOTIFY_DRY_RUN:
            return
        try:
            self._queue.put_nowait(text)
        except queue.Full:
            audit("telegram_queue_full")

    def _run_worker(self) -> None:
        while True:
            try:
                msg = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop_event.is_set():
                    break
                continue

            if msg is None:
                break

            ok, detail = self.send_sync(msg)
            if not ok:
                audit("telegram_send_failed", error=detail)

    # ------------------------------------------------------------------
    # Structured Event Formatters
    # ------------------------------------------------------------------

    def notify_startup(
        self,
        *,
        mode: str,
        strategy: str,
        stake_desc: str,
        csv_path: str,
        extra_info: Optional[str] = None,
    ) -> None:
        extra_block = f"{extra_info}\n" if extra_info else ""
        self.notify(
            f"🟢 Polymarket BTC Bot Started\n"
            f"Mode: {mode}\n"
            f"Strategy: {strategy}\n"
            f"Stake: {stake_desc}\n"
            f"{extra_block}"
            f"CSV: {csv_path}"
        )

    def notify_entry(
        self,
        *,
        mode: str,
        slug: str,
        strategy: str,
        side: str,
        price: float,
        shares: float,
        usdc_spent: float,
        secs_left: float,
        btc_spot: Optional[float],
        btc_target: Optional[float],
        model_prob: Optional[float],
        net_edge: Optional[float],
    ) -> None:
        btc_line = (
            f"BTC: ${btc_spot:,.2f} (strike ${btc_target:,.2f})\n"
            if (btc_spot is not None and btc_target is not None)
            else ""
        )
        prob_line = (
            f"Model P: {model_prob:.1%} | Net Edge: {net_edge:+.2%}\n"
            if (model_prob is not None and net_edge is not None)
            else ""
        )
        self.notify(
            f"📈 [{mode}] ENTRY {side.upper()} ({strategy})\n"
            f"Market: {slug} ({secs_left:.0f}s left)\n"
            f"Fill: ${price:.3f} x {shares:.2f} sh (${usdc_spent:.2f})\n"
            f"{btc_line}{prob_line}".rstrip()
        )

    def notify_exit(
        self,
        *,
        mode: str,
        slug: str,
        side: str,
        exit_px: float,
        reason: str,
        net_pnl: float,
        cum_today: float,
        strategy: Optional[str] = None,
    ) -> None:
        icon = "✅" if net_pnl >= 0 else "⚠️"
        tag = f"{mode} · {strategy}" if strategy else mode
        self.notify(
            f"{icon} [{tag}] EXIT {side.upper()} ({reason})\n"
            f"Market: {slug}\n"
            f"Exit Price: ${exit_px:.3f}\n"
            f"Trade PnL: {net_pnl:+.2f} USDC | Today: {cum_today:+.2f} USDC"
        )

    def notify_resolved(
        self,
        *,
        mode: str,
        slug: str,
        side: str,
        won: bool,
        net_pnl: float,
        cum_today: float,
        cum_total: float,
        redeemed: bool = False,
        strategy: Optional[str] = None,
    ) -> None:
        icon = "🏆" if won else "❌"
        outcome_lbl = "WIN" if won else "LOSS"
        tag = f"{mode} · {strategy}" if strategy else mode
        redeem_str = f" | Auto-Redeemed: {'Yes' if redeemed else 'Queued'}" if (mode == "LIVE" and won) else ""
        self.notify(
            f"{icon} [{tag}] SETTLED {outcome_lbl} ({side.upper()})\n"
            f"Market: {slug}\n"
            f"PnL: {net_pnl:+.2f} USDC\n"
            f"Today: {cum_today:+.2f} USDC | Total: {cum_total:+.2f} USDC{redeem_str}"
        )

    def notify_alert(
        self,
        *,
        mode: str,
        title: str,
        detail: str,
        strategy: Optional[str] = None,
    ) -> None:
        tag = f"{mode} · {strategy}" if strategy else mode
        self.notify(f"🚨 [{tag}] {title}\n{detail}")

    def notify_shutdown(
        self,
        *,
        mode: str,
        pnl_today: float,
        pnl_total: float,
        strategy: Optional[str] = None,
    ) -> None:
        tag = f"{mode} · {strategy}" if strategy else mode
        self.notify(
            f"🛑 [{tag}] Polymarket BTC Bot Stopped\n"
            f"PnL Today: {pnl_today:+.2f} USDC | Total: {pnl_total:+.2f} USDC"
        )
