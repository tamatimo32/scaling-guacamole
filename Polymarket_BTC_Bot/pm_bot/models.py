from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


@dataclass
class LiveBook:
    token_id: str
    best_bid: Optional[float] = None
    best_ask: Optional[float] = None
    best_bid_size: Optional[float] = None
    best_ask_size: Optional[float] = None
    tick_size: float = 0.01
    last_update_ts: float = 0.0
    source_event: str = ""
    # Microstructure tracking for quantitative models
    ofi_accum: float = 0.0
    prev_bid: Optional[float] = None
    prev_ask: Optional[float] = None
    prev_bid_size: Optional[float] = None
    prev_ask_size: Optional[float] = None

    @property
    def is_crossed(self) -> bool:
        return (
            self.best_bid is not None
            and self.best_ask is not None
            and self.best_ask < self.best_bid - 1e-9
        )

    @property
    def midpoint(self) -> Optional[float]:
        if self.best_bid is not None and self.best_ask is not None and not self.is_crossed:
            return 0.5 * (self.best_bid + self.best_ask)
        return None

    @property
    def spread(self) -> Optional[float]:
        if self.best_bid is not None and self.best_ask is not None and not self.is_crossed:
            return max(0.0, self.best_ask - self.best_bid)
        return None

    @property
    def micro_price(self) -> Optional[float]:
        if (
            self.best_bid is not None
            and self.best_ask is not None
            and self.best_bid_size is not None
            and self.best_ask_size is not None
            and (self.best_bid_size + self.best_ask_size) > 0
        ):
            return (
                self.best_bid * self.best_ask_size + self.best_ask * self.best_bid_size
            ) / (self.best_bid_size + self.best_ask_size)
        return self.midpoint


@dataclass
class BtcSnapshot:
    ts_utc: float
    spot_price: Optional[float] = None
    twap_60s: Optional[float] = None
    target_price: Optional[float] = None
    rv_60s_annualized: Optional[float] = None
    rv_60s_per_sqrt_sec: Optional[float] = None
    spot_source: str = "unavailable"
    target_source: str = "unavailable"

    @property
    def signed_diff(self) -> Optional[float]:
        if self.spot_price is not None and self.target_price is not None:
            return self.spot_price - self.target_price
        return None

    @property
    def abs_diff(self) -> Optional[float]:
        sd = self.signed_diff
        return abs(sd) if sd is not None else None


@dataclass
class TradeDecision:
    side: str  # "yes" or "no"
    token_id: str
    bid: float
    ask: float
    tick: float
    worst_buy: float
    stake_usdc: float
    est_shares: float
    stop_price: float
    strategy_name: str
    secs_to_close: float
    yes_mid: float
    no_mid: float
    yes_spread: float
    no_spread: float
    ask_size: Optional[float] = None
    bid_size: Optional[float] = None
    micro_price: Optional[float] = None
    ofi: float = 0.0
    btc_live: Optional[float] = None
    btc_twap_60s: Optional[float] = None
    btc_ref: Optional[float] = None
    btc_diff: Optional[float] = None
    signed_btc_diff: Optional[float] = None
    rv_per_sqrt_sec: Optional[float] = None
    model_prob: Optional[float] = None
    net_edge: Optional[float] = None
    meta_prob: Optional[float] = None
    est_fee_usdc: float = 0.0
    btc_live_source: str = ""
    btc_ref_source: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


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
    target_price: Optional[float] = None
    entry_strategy: str = "classic"
    entry_order_id: Optional[str] = None
    entry_status: str = "unknown"
    filled_shares: float = 0.0
    filled_usdc: float = 0.0
    avg_fill_price: Optional[float] = None
    fill_confirmed: bool = False
    # Snapshot of analytics at entry so CSV EXIT/RESOLVED rows carry complete context
    entry_secs_to_close: Optional[float] = None
    entry_btc_spot: Optional[float] = None
    entry_btc_twap_60s: Optional[float] = None
    entry_rv_per_sqrt_sec: Optional[float] = None
    entry_spread: Optional[float] = None
    entry_micro_price: Optional[float] = None
    entry_ofi: Optional[float] = None
    entry_model_prob: Optional[float] = None
    entry_meta_prob: Optional[float] = None
    entry_fee_est_usdc: float = 0.0
    entry_extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class PendingOrder:
    order_id: str
    market_slug: str
    condition_id: str
    token_id: str
    side: str
    action: str  # "ENTRY" | "EXIT"
    created_at_iso: str
    requested_amount: float
    worst_price: float
    market_id: str = ""
    status: str = "submitted"
    matched_shares: float = 0.0
    matched_usdc: float = 0.0
    avg_price: Optional[float] = None
    market_end_iso: Optional[str] = None
    stop_price: Optional[float] = None
    target_price: Optional[float] = None
    entry_strategy: Optional[str] = None
    exit_bid_at_place: Optional[float] = None
    final: bool = False
    success: bool = False


@dataclass
class RuntimeState:
    day_utc: str
    mode: str = "DRY_RUN"
    strategy: str = ""
    realized_pnl_today: float = 0.0
    realized_pnl_total: float = 0.0
    consecutive_losses: int = 0
    cooldown_until_ts: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    traded_slugs: list[str] = field(default_factory=list)
    position: Optional[dict[str, Any]] = None
    pending_order: Optional[dict[str, Any]] = None
    pending_redeems: list[dict[str, Any]] = field(default_factory=list)
