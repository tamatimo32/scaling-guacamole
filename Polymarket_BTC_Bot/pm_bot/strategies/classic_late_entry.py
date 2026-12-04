from __future__ import annotations

import time
from typing import Any, Optional
import pandas as pd

from pm_bot.config import Config
from pm_bot.models import BtcSnapshot, LiveBook, TradeDecision
from pm_bot.strategies.base import BaseStrategy
from pm_bot.strategies.quant_math import polymarket_taker_fee_usdc, twap_binary_up_probability
from pm_bot.utils import ceil_to_tick, round_tick


class ClassicLateEntryStrategy(BaseStrategy):
    """
    Cleaned classic end-of-market buying strategy (all `target_follow`, `target_fade`,
    and 10-slot subprocess bloat removed).

    Rules:
    - Enters only in the late window `[ENTRY_WINDOW_MIN_SEC, ENTRY_WINDOW_MAX_SEC]` before close.
    - Buys the leading outcome (`yes` if `yes_mid >= no_mid` else `no`).
    - Requires fresh YES/NO books, valid probability sum (`0.80 <= yes_mid + no_mid <= 1.20`),
      tight spread (`<= MAX_SPREAD` or `MAX_SPREAD_LATE_ENTRY`), minimum best-bid depth,
      share price inside `[MIN_SHARE_PRICE, MAX_SHARE_PRICE]`, and `|BTC_spot - BTC_target| >= MIN_BTC_PRICE_DIFF`.
    - Still computes and attaches `model_prob` (`N(d2)` TWAP vol reference) and exact Polymarket
      taker fees on the `TradeDecision` purely as passive analytical telemetry for `live_trades.csv`!
    """

    name = "classic"

    def in_entry_window(self, secs_to_close: float) -> bool:
        return Config.ENTRY_WINDOW_MIN_SEC <= secs_to_close <= Config.ENTRY_WINDOW_MAX_SEC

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
        def _reject(msg: str) -> None:
            if fail_reasons is not None:
                fail_reasons.append(msg)

        if not self.in_entry_window(secs_to_close):
            _reject(f"outside entry window ({secs_to_close:.1f}s not in [{Config.ENTRY_WINDOW_MIN_SEC}, {Config.ENTRY_WINDOW_MAX_SEC}])")
            return None

        now_ts = time.time()
        if (now_ts - yes_book.last_update_ts) > Config.ENTRY_MAX_BOOK_AGE_SEC or (
            now_ts - no_book.last_update_ts
        ) > Config.ENTRY_MAX_BOOK_AGE_SEC:
            _reject("order book stale")
            return None

        yes_mid, no_mid = yes_book.midpoint, no_book.midpoint
        yes_spread, no_spread = yes_book.spread, no_book.spread
        if yes_mid is None or no_mid is None or yes_spread is None or no_spread is None:
            _reject("missing bid/ask midpoint or spread")
            return None

        if yes_spread > Config.ENTRY_DEAD_BOOK_SPREAD or no_spread > Config.ENTRY_DEAD_BOOK_SPREAD:
            _reject(f"dead book spread (yes={yes_spread:.3f}, no={no_spread:.3f})")
            return None

        spread_cap = (
            Config.MAX_SPREAD_LATE_ENTRY
            if secs_to_close <= Config.ENTRY_LATE_SPREAD_WINDOW_SEC
            else Config.MAX_SPREAD
        )
        if yes_spread > spread_cap or no_spread > spread_cap:
            _reject(f"spread too wide (yes={yes_spread:.3f}, no={no_spread:.3f} > {spread_cap:.3f})")
            return None

        mid_sum = yes_mid + no_mid
        if not (0.80 <= mid_sum <= 1.20):
            _reject(f"mid sum {mid_sum:.3f} outside [0.80, 1.20]")
            return None

        if btc.spot_price is None or btc.target_price is None:
            _reject("BTC spot or target reference missing")
            return None

        btc_diff = abs(btc.spot_price - btc.target_price)
        if btc_diff < Config.MIN_BTC_PRICE_DIFF:
            _reject(f"BTC diff too small (${btc_diff:.2f} < ${Config.MIN_BTC_PRICE_DIFF:.2f})")
            return None

        # Classic rule ONLY: buy leading outcome near market close
        side = "yes" if yes_mid >= no_mid else "no"
        chosen_book = yes_book if side == "yes" else no_book
        token_id = str(market["tokens"][side]["token_id"])
        bid = chosen_book.best_bid
        ask = chosen_book.best_ask
        chosen_mid = chosen_book.midpoint
        tick = chosen_book.tick_size or 0.01

        if bid is None or ask is None or chosen_mid is None:
            _reject("chosen book missing bid/ask")
            return None

        if not Config.RELAX_PRICE_BOUNDS:
            if not (Config.MIN_SHARE_PRICE <= chosen_mid <= Config.MAX_SHARE_PRICE):
                _reject(f"mid {chosen_mid:.3f} outside [{Config.MIN_SHARE_PRICE}, {Config.MAX_SHARE_PRICE}]")
                return None
            if not (Config.MIN_SHARE_PRICE <= ask <= Config.MAX_SHARE_PRICE):
                _reject(f"ask {ask:.3f} outside [{Config.MIN_SHARE_PRICE}, {Config.MAX_SHARE_PRICE}]")
                return None
        elif not (0.01 <= ask <= 0.99):
            _reject(f"ask {ask:.3f} outside [0.01, 0.99]")
            return None

        if (
            Config.ENTRY_MIN_BEST_BID_SIZE_SHARES > 0
            and chosen_book.source_event != "synthetic_last_trade"
        ):
            if chosen_book.best_bid_size is None or chosen_book.best_bid_size < Config.ENTRY_MIN_BEST_BID_SIZE_SHARES:
                _reject(f"best bid depth {chosen_book.best_bid_size} < {Config.ENTRY_MIN_BEST_BID_SIZE_SHARES}")
                return None

        stop_floor = self.default_stop_floor(tick)
        if bid <= stop_floor:
            _reject(f"entry bid {bid:.3f} <= stop floor {stop_floor:.3f}")
            return None

        worst_buy = round_tick(ceil_to_tick(min(0.99, ask + Config.BUY_WORST_SLIPPAGE), tick), tick)
        stake = Config.STAKE_USDC
        est_shares = stake / ask
        est_fee = polymarket_taker_fee_usdc(est_shares, ask, Config.TAKER_FEE_COEFF_BTC_SHORT)

        # Attach passive TWAP-volatility probability telemetry for CSV analysis
        model_prob: Optional[float] = None
        net_edge: Optional[float] = None
        if btc.rv_60s_per_sqrt_sec is not None and btc.rv_60s_per_sqrt_sec > 0:
            p_up = twap_binary_up_probability(
                btc.spot_price,
                btc.target_price,
                btc.rv_60s_per_sqrt_sec,
                secs_to_close,
                locked_twap_mean=btc.twap_60s if secs_to_close <= 60.0 else None,
            )
            model_prob = p_up if side == "yes" else (1.0 - p_up)
            net_edge = model_prob - ask - (est_fee / max(1e-9, est_shares))

        return TradeDecision(
            side=side,
            token_id=token_id,
            bid=bid,
            ask=ask,
            tick=tick,
            worst_buy=worst_buy,
            stake_usdc=stake,
            est_shares=est_shares,
            stop_price=stop_floor,
            strategy_name=self.name,
            secs_to_close=secs_to_close,
            yes_mid=yes_mid,
            no_mid=no_mid,
            yes_spread=yes_spread,
            no_spread=no_spread,
            ask_size=chosen_book.best_ask_size,
            bid_size=chosen_book.best_bid_size,
            micro_price=chosen_book.micro_price,
            ofi=chosen_book.ofi_accum,
            btc_live=btc.spot_price,
            btc_twap_60s=btc.twap_60s,
            btc_ref=btc.target_price,
            btc_diff=btc_diff,
            signed_btc_diff=btc.signed_diff,
            rv_per_sqrt_sec=btc.rv_60s_per_sqrt_sec,
            model_prob=model_prob,
            net_edge=net_edge,
            meta_prob=None,
            est_fee_usdc=est_fee,
            btc_live_source=btc.spot_source,
            btc_ref_source=btc.target_source,
        )
