from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional
import pandas as pd

from pm_bot.config import Config
from pm_bot.models import BtcSnapshot, LiveBook, LivePosition, TradeDecision
from pm_bot.utils import floor_to_tick, round_tick


class BaseStrategy(ABC):
    """
    Unified strategy interface shared by `run_live_bot.py` and `evaluate_strategy.py`.
    Allows swapping `ClassicLateEntryStrategy` -> `QuantPdfStrategy` without touching
    execution, WebSocket, or CSV logging code.
    """

    name: str = "base"

    @abstractmethod
    def in_entry_window(self, secs_to_close: float) -> bool:
        ...

    @abstractmethod
    def evaluate_entry(
        self,
        market: dict[str, Any],
        yes_book: LiveBook,
        no_book: LiveBook,
        btc: BtcSnapshot,
        secs_to_close: float,
        *,
        btc_1s_history: Optional[pd.DataFrame] = None,
        fail_reasons: Optional[list[str]] = None,
    ) -> Optional[TradeDecision]:
        ...

    def evaluate_exit(
        self,
        pos: LivePosition,
        book: LiveBook,
        btc: BtcSnapshot,
        secs_to_close: float,
    ) -> Optional[tuple[str, float]]:
        """
        Check in-position Take-Profit and Stop-Loss rules.
        Returns `(reason, executable_bid)` when an exit should trigger, else `None`.
        """
        bid = book.best_bid
        mid = book.midpoint
        if bid is None or bid <= 0:
            return None

        entry_ref = pos.avg_fill_price if pos.avg_fill_price is not None else pos.entry_price_est
        if entry_ref is None or entry_ref <= 0:
            return None

        if Config.TAKE_PROFIT_PCT_ENABLED and Config.TAKE_PROFIT_PCT > 0:
            tp_level = entry_ref * (1.0 + Config.TAKE_PROFIT_PCT / 100.0)
            if mid is not None and 0.0 < mid < 1.0 and mid >= tp_level:
                return "take_profit_pct", bid

        if Config.STOP_LOSS_PCT_ENABLED and Config.STOP_LOSS_PCT > 0:
            sl_level = entry_ref * (1.0 - Config.STOP_LOSS_PCT / 100.0)
            risk_px = mid if mid is not None else bid
            if risk_px <= sl_level:
                return "stop_loss_pct", bid

        return None

    @staticmethod
    def default_stop_floor(tick: float) -> float:
        return round_tick(floor_to_tick(Config.PRE_CLOSE_CUT_LOSS_THRESHOLD, tick), tick)


def create_strategy(name: Optional[str] = None) -> BaseStrategy:
    key = (name or Config.ACTIVE_STRATEGY).strip().lower()
    if key in {"meta_ens", "s5", "s5_meta_ens", "meta", "ensemble"}:
        from pm_bot.strategies.meta_ens_strategy import MetaEnsStrategy

        return MetaEnsStrategy()
    if key in {"bb_adx", "indicators", "dmi_bb"}:
        from pm_bot.strategies.bb_adx_strategy import BbAdxStrategy

        return BbAdxStrategy()
    if key in {"quant", "pdf", "quant_pdf"}:
        from pm_bot.strategies.quant_pdf_strategy import QuantPdfStrategy

        return QuantPdfStrategy()
    if key in {"classic", "momentum", "classic_late_entry"}:
        from pm_bot.strategies.classic_late_entry import ClassicLateEntryStrategy

        return ClassicLateEntryStrategy()
    raise ValueError(
        f"Unknown strategy {key!r}. Valid choices: 'meta_ens', 'bb_adx', 'quant', or 'classic'."
    )
