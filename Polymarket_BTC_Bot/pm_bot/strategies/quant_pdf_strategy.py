from __future__ import annotations

import math
import time
from typing import Any, Optional
import pandas as pd

from pm_bot.config import Config
from pm_bot.models import BtcSnapshot, LiveBook, LivePosition, TradeDecision
from pm_bot.strategies.base import BaseStrategy
from pm_bot.strategies.custom_indicators import evaluate_indicators
from pm_bot.strategies.quant_math import (
    bayesian_logit_update,
    brier_tiered_kelly_fraction,
    logit,
    polymarket_taker_fee_usdc,
    twap_binary_up_probability,
)
from pm_bot.utils import ceil_to_tick, round_tick


class QuantPdfStrategy(BaseStrategy):
    """
    Next-generation quantitative strategy derived from the three research PDFs:
    1. Computes TWAP-aware volatility probability `p_vol = N(d2)` (accounting for locked-in
       60s TWAP inside the final minute).
    2. Applies a bounded Bayesian log-odds update from Polymarket Micro-Price & OFI pressure.
    3. Evaluates BOTH sides (`yes` and `no` — including contrarian fades when retail overpays
       after a BTC spike!) for positive net edge after ask spread + exact Nov-2026 taker fee:
           net_edge = p_post - ask - fee_per_share >= QUANT_MIN_NET_EDGE
    4. Runs your custom indicators (`pm_bot/strategies/custom_indicators.py`) as a
       Lopez de Prado Meta-Labelling approval & confidence gate.
    5. Sizes positions via Brier-Score-Tiered Kelly (`alpha(B) * f*`) capped at `QUANT_MAX_STAKE_USDC`,
       and exits dynamically when posterior edge flips negative (`p_post < bid - fee`).
    """

    name = "quant"

    def in_entry_window(self, secs_to_close: float) -> bool:
        return max(15.0, Config.ENTRY_WINDOW_MIN_SEC) <= secs_to_close <= Config.ENTRY_WINDOW_MAX_SEC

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
            _reject(f"outside quant window ({secs_to_close:.1f}s)")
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
            _reject("missing midpoint/spread")
            return None

        if btc.spot_price is None or btc.target_price is None or not btc.rv_60s_per_sqrt_sec:
            _reject("missing BTC spot, target, or 1s realised volatility")
            return None

        p_up_vol = twap_binary_up_probability(
            btc.spot_price,
            btc.target_price,
            btc.rv_60s_per_sqrt_sec,
            secs_to_close,
            locked_twap_mean=btc.twap_60s if secs_to_close <= 60.0 else None,
        )

        # Micro-price skew in log-odds (bounded +/- 0.15 logits so microstructure nudges, never overrides, vol)
        micro_lr = 0.0
        if yes_book.micro_price is not None and 0.02 < yes_mid < 0.98 and 0.02 < yes_book.micro_price < 0.98:
            micro_lr = max(-0.15, min(0.15, 0.5 * (logit(yes_book.micro_price) - logit(yes_mid))))

        p_yes_base = bayesian_logit_update(p_up_vol, [micro_lr])

        # Evaluate both YES and NO (enables contrarian fades when crowd price overshoots N(d2)!)
        best_candidate: Optional[TradeDecision] = None
        for side, book, p_side_base, book_spread in (
            ("yes", yes_book, p_yes_base, yes_spread),
            ("no", no_book, 1.0 - p_yes_base, no_spread),
        ):
            bid, ask = book.best_bid, book.best_ask
            if bid is None or ask is None or not (0.04 <= ask <= 0.94):
                continue
            if book_spread > Config.MAX_SPREAD_LATE_ENTRY:
                continue
            if (
                Config.ENTRY_MIN_BEST_BID_SIZE_SHARES > 0
                and book.source_event != "synthetic_last_trade"
                and (book.best_bid_size is None or book.best_bid_size < Config.ENTRY_MIN_BEST_BID_SIZE_SHARES)
            ):
                continue

            approval = evaluate_indicators(
                proposed_side=side,
                secs_to_close=secs_to_close,
                btc_spot=btc.spot_price,
                btc_twap_60s=btc.twap_60s,
                btc_target=btc.target_price,
                rv_per_sqrt_sec=btc.rv_60s_per_sqrt_sec,
                spread=book_spread,
                ofi=book.ofi_accum,
                btc_1s_history=btc_1s_history,
            )
            if not approval.approved or approval.meta_prob < Config.QUANT_META_THRESHOLD:
                continue

            p_post = (
                bayesian_logit_update(p_side_base, [approval.log_lr_adjustment])
                if approval.log_lr_adjustment != 0.0
                else p_side_base
            )
            fee_per_share = polymarket_taker_fee_usdc(1.0, ask, Config.TAKER_FEE_COEFF_BTC_SHORT)
            net_edge = p_post - ask - fee_per_share
            if net_edge < Config.QUANT_MIN_NET_EDGE:
                continue

            if Config.QUANT_USE_KELLY_SIZING:
                kelly_f = brier_tiered_kelly_fraction(p_post, ask, Config.QUANT_ROLLING_BRIER)
                # Scale relative to QUANT_MAX_STAKE_USDC with floor at $1
                stake = max(1.0, min(Config.QUANT_MAX_STAKE_USDC, round(Config.QUANT_MAX_STAKE_USDC * (kelly_f / 0.15), 2)))
            else:
                stake = Config.STAKE_USDC

            tick = book.tick_size or 0.01
            # Never cross above fair posterior minus fee!
            fair_ceiling = max(ask, p_post - fee_per_share - 0.005)
            worst_buy = round_tick(
                ceil_to_tick(min(0.98, ask + Config.BUY_WORST_SLIPPAGE, fair_ceiling), tick),
                tick,
            )
            est_shares = stake / ask
            est_fee = est_shares * fee_per_share

            cand = TradeDecision(
                side=side,
                token_id=str(market["tokens"][side]["token_id"]),
                bid=bid,
                ask=ask,
                tick=tick,
                worst_buy=worst_buy,
                stake_usdc=stake,
                est_shares=est_shares,
                stop_price=self.default_stop_floor(tick),
                strategy_name=self.name,
                secs_to_close=secs_to_close,
                yes_mid=yes_mid,
                no_mid=no_mid,
                yes_spread=yes_spread,
                no_spread=no_spread,
                ask_size=book.best_ask_size,
                bid_size=book.best_bid_size,
                micro_price=book.micro_price,
                ofi=book.ofi_accum,
                btc_live=btc.spot_price,
                btc_twap_60s=btc.twap_60s,
                btc_ref=btc.target_price,
                btc_diff=btc.abs_diff,
                signed_btc_diff=btc.signed_diff,
                rv_per_sqrt_sec=btc.rv_60s_per_sqrt_sec,
                model_prob=p_post,
                net_edge=net_edge,
                meta_prob=approval.meta_prob,
                est_fee_usdc=est_fee,
                btc_live_source=btc.spot_source,
                btc_ref_source=btc.target_source,
                extra=approval.notes,
            )
            if best_candidate is None or (cand.net_edge or 0.0) > (best_candidate.net_edge or 0.0):
                best_candidate = cand

        if best_candidate is None:
            _reject(f"no side met quant net_edge >= {Config.QUANT_MIN_NET_EDGE:.3f} + indicator approval")
        return best_candidate

    def evaluate_exit(
        self,
        pos: LivePosition,
        book: LiveBook,
        btc: BtcSnapshot,
        secs_to_close: float,
    ) -> Optional[tuple[str, float]]:
        """
        Probability-driven exit: if updated `p_vol` drops significantly below executable `bid - exit_fee`
        (either taking early profit when crowd overbids our contract, or cutting risk when thesis breaks!),
        sell into the bid instead of holding blindly to binary expiry.
        """
        bid = book.best_bid
        if bid is not None and bid > 0.03 and secs_to_close > 8.0:
            if btc.spot_price and btc.target_price and btc.rv_60s_per_sqrt_sec:
                p_up = twap_binary_up_probability(
                    btc.spot_price,
                    btc.target_price,
                    btc.rv_60s_per_sqrt_sec,
                    secs_to_close,
                    locked_twap_mean=btc.twap_60s if secs_to_close <= 60.0 else None,
                )
                p_hold = p_up if pos.side == "yes" else (1.0 - p_up)
                exit_fee_per_sh = polymarket_taker_fee_usdc(1.0, bid, Config.TAKER_FEE_COEFF_BTC_SHORT)
                net_exit_proceeds = bid - exit_fee_per_sh
                # Exit if selling right now yields >= +3.5c higher expected value than holding to settlement!
                if (net_exit_proceeds - p_hold) >= 0.035 and not math.isnan(p_hold):
                    entry_ref = pos.avg_fill_price or pos.entry_price_est or 0.5
                    reason = "quant_ev_take_profit" if bid >= entry_ref else "quant_ev_thesis_cut"
                    return reason, bid

        return super().evaluate_exit(pos, book, btc, secs_to_close)
