from __future__ import annotations

import math
import time
from typing import Any, Optional
import pandas as pd

from pm_bot.config import Config
from pm_bot.models import BtcSnapshot, LiveBook, LivePosition, TradeDecision
from pm_bot.strategies.base import BaseStrategy
from pm_bot.strategies.quant_math import (
    brier_tiered_kelly_fraction,
    clamp_prob,
    logit,
    norm_cdf,
    polymarket_taker_fee_usdc,
    sigmoid,
)
from pm_bot.utils import ceil_to_tick, round_tick


class BbAdxStrategy(BaseStrategy):
    """
    Study 2 Multi-Timeframe Bollinger Band + Wilder DMI (`ADX`, `+DI`, `-DI`) + Structural TWAP Strategy:

    Combines:
    1. Basis-matched TWAP structural probability `p_struct` (`0.80 * rv_300s`, `sigma_oracle = $2.0`,
       cubic `tau^3 / 10800` variance decay inside the final 60s Chainlink TWAP window).
    2. Symmetric zero-intercept log-odds pool (`Model B` calibrated via 4-fold purged CV):
         L_post = 0.3608 * L_struct + 0.6562 * L_mkt - 0.3114 * ofi_norm
                  + 0.6291 * ind_1m_rev + 0.3958 * ind_5m_trend + 0.4323 * ind_15s_mom
       where:
         - `ind_1m_rev`: 1m Bollinger Band mean reversion gated by low `1m ADX < 24`
         - `ind_5m_trend`: 5m `(+DI - -DI)/(+DI + -DI)` trend continuation gated by `5m ADX > 22` & non-falling slope
         - `ind_15s_mom`: 15s high-ADX (`> 25`) momentum carry across binary settlement
    3. Pre-TWAP transition window (`tau in [50, 95]s` default, liquid interior quotes `[0.25, 0.75]`),
       anti-band-walk guard, and hold-to-settlement execution to avoid double spread + double parabolic taker fees.
    """

    name = "bb_adx"

    def in_entry_window(self, secs_to_close: float) -> bool:
        lo = max(18.0, float(getattr(Config, "BB_ADX_MIN_SEC", 50.0)))
        hi = float(getattr(Config, "BB_ADX_MAX_SEC", 95.0))
        return lo <= secs_to_close <= hi

    @staticmethod
    def _structural_twap_prob_and_z(
        spot: float,
        strike: float,
        rv_sec: float,
        tau: float,
        locked_twap: Optional[float],
    ) -> tuple[float, float]:
        sig = 0.80 * max(1e-6, float(rv_sec))
        if tau <= 60.0 and locked_twap is not None:
            exp_twap = ((60.0 - tau) / 60.0) * float(locked_twap) + (tau / 60.0) * float(spot)
            tau_eff = (max(tau, 0.5) ** 3) / 10800.0
        else:
            exp_twap = float(spot)
            tau_eff = max(tau - 40.0, 1.0)
        std_usd = math.sqrt((float(spot) * sig) ** 2 * tau_eff + 4.0)
        z_twap = (exp_twap - float(strike)) / max(std_usd, 0.25)
        return clamp_prob(norm_cdf(z_twap), 1e-5), z_twap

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
            _reject(f"outside bb_adx window ({secs_to_close:.1f}s)")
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
            _reject(
                f"one-sided/empty book (YES {yes_book.best_bid}/{yes_book.best_ask}, "
                f"NO {no_book.best_bid}/{no_book.best_ask})"
            )
            return None

        if btc.spot_price is None or btc.target_price is None or not btc.rv_60s_per_sqrt_sec:
            missing_parts = []
            if btc.spot_price is None:
                missing_parts.append("spot")
            if btc.target_price is None:
                missing_parts.append("target")
            if not btc.rv_60s_per_sqrt_sec:
                missing_parts.append("rv60")
            _reject(f"missing BTC {', '.join(missing_parts)}")
            return None

        # Extract precomputed or rolling causal multi-timeframe BB + ADX/DI values
        rv300 = float(btc.rv_60s_per_sqrt_sec)
        adx_1m, bbz_1m = 25.0, 0.0
        adx_5m, slope_5m, di_5m = 25.0, 0.0, 0.0
        adx_15s, bbz_15s = 25.0, 0.0
        vol_10s = 100.0

        if btc_1s_history is not None and not btc_1s_history.empty:
            last = btc_1s_history.iloc[-1]
            if "rv_300s_per_sqrt_sec" in btc_1s_history.columns and not pd.isna(last["rv_300s_per_sqrt_sec"]):
                rv300 = float(last["rv_300s_per_sqrt_sec"])
            if "pm_vol_10s" in btc_1s_history.columns and not pd.isna(last["pm_vol_10s"]):
                vol_10s = float(last["pm_vol_10s"])
            if vol_10s < 15.0 and "pm_vol_10s" in btc_1s_history.columns:
                _reject("insufficient 10s Polymarket trade volume (<15 shares)")
                return None

            def _val(col: str, default: float) -> float:
                if col in btc_1s_history.columns and not pd.isna(last[col]):
                    return float(last[col])
                return default

            adx_1m = _val("tf1m_adx", 25.0)
            bbz_1m = _val("tf1m_bb_z", 0.0)
            adx_5m = _val("tf5m_adx", 25.0)
            slope_5m = _val("tf5m_adx_slope", 0.0)
            di_5m = _val("tf5m_di_norm", 0.0)
            adx_15s = _val("tf15s_adx", 25.0)
            bbz_15s = _val("tf15s_bb_z", 0.0)

        p_struct, z_twap = self._structural_twap_prob_and_z(
            btc.spot_price,
            btc.target_price,
            rv300,
            secs_to_close,
            btc.twap_60s if secs_to_close <= 60.0 else None,
        )
        if abs(z_twap) < 0.50:
            _reject("|z_twap| < 0.50")
            return None

        l_struct = logit(p_struct)
        l_mkt = logit(clamp_prob(yes_mid, 1e-4))
        ofi_norm = max(-1.0, min(1.0, float(yes_book.ofi_accum) / (100.0 + max(0.0, vol_10s))))

        ind_1m_rev = -max(-3.5, min(3.5, bbz_1m)) * max(0.0, min(1.0, (24.0 - adx_1m) / 24.0))
        ind_5m_trend = di_5m * max(0.0, min(1.5, (adx_5m - 22.0) / 25.0)) * (1.0 if slope_5m >= 0.0 else 0.0)
        ind_15s_mom = max(-3.5, min(3.5, bbz_15s)) * max(0.0, min(1.5, (adx_15s - 25.0) / 25.0))

        logit_b = (
            0.3608 * l_struct
            + 0.6562 * l_mkt
            - 0.3114 * ofi_norm
            + 0.6291 * ind_1m_rev
            + 0.3958 * ind_5m_trend
            + 0.4323 * ind_15s_mom
        )
        p_b = sigmoid(logit_b)
        p_yes_mod = 0.65 * p_b + 0.35 * p_struct

        px_lo = float(getattr(Config, "BB_ADX_MIN_PRICE", 0.25))
        px_hi = float(getattr(Config, "BB_ADX_MAX_PRICE", 0.75))
        min_edge = float(getattr(Config, "BB_ADX_MIN_NET_EDGE", 0.05))

        best_candidate: Optional[TradeDecision] = None
        for side, book, p_side, book_spread in (
            ("yes", yes_book, p_yes_mod, yes_spread),
            ("no", no_book, 1.0 - p_yes_mod, no_spread),
        ):
            # Structural TWAP directional alignment (`follow` mode)
            if side == "yes" and z_twap < 0.50:
                continue
            if side == "no" and z_twap > -0.50:
                continue

            # Anti-band-walk guard: never buy into an opposing high-ADX 5m/15s cascade
            if side == "yes" and ((adx_5m >= 24.0 and di_5m < -0.12 and bbz_1m < -0.5) or (adx_15s >= 28.0 and bbz_15s < -1.2)):
                continue
            if side == "no" and ((adx_5m >= 24.0 and di_5m > 0.12 and bbz_1m > 0.5) or (adx_15s >= 28.0 and bbz_15s > 1.2)):
                continue

            bid, ask = book.best_bid, book.best_ask
            if bid is None or ask is None or not (px_lo <= ask <= px_hi):
                continue
            if book_spread > Config.MAX_SPREAD_LATE_ENTRY:
                continue

            fee_per_share = polymarket_taker_fee_usdc(1.0, ask, Config.TAKER_FEE_COEFF_BTC_SHORT)
            net_edge = p_side - ask - fee_per_share
            if net_edge < min_edge:
                continue

            if Config.QUANT_USE_KELLY_SIZING:
                kelly_f = brier_tiered_kelly_fraction(p_side, ask, rolling_brier=0.15)
                stake = max(8.0, min(Config.QUANT_MAX_STAKE_USDC, round(500.0 * 0.25 * (kelly_f / 0.40), 2)))
            else:
                stake = max(1.0, float(Config.STAKE_USDC))

            tick = book.tick_size or 0.01
            max_slip = max(Config.BUY_WORST_SLIPPAGE, float(getattr(Config, "BB_ADX_MAX_SLIPPAGE", 0.06)))
            fee_at_cap = polymarket_taker_fee_usdc(1.0, min(0.98, ask + max_slip), Config.TAKER_FEE_COEFF_BTC_SHORT)
            edge_cap_px = p_side - min_edge - fee_at_cap
            raw_worst = max(ask + Config.BUY_WORST_SLIPPAGE, min(ask + max_slip, edge_cap_px))
            worst_buy = round_tick(ceil_to_tick(min(0.98, px_hi + 0.03, raw_worst), tick), tick)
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
                stop_price=0.01,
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
                rv_per_sqrt_sec=rv300,
                model_prob=p_side,
                net_edge=net_edge,
                meta_prob=0.65,
                est_fee_usdc=est_fee,
                btc_live_source=btc.spot_source,
                btc_ref_source=btc.target_source,
                extra={
                    "z_twap": round(z_twap, 3),
                    "adx_1m": round(adx_1m, 2),
                    "bbz_1m": round(bbz_1m, 2),
                    "adx_5m": round(adx_5m, 2),
                    "di_5m": round(di_5m, 3),
                },
            )
            if best_candidate is None or (cand.net_edge or 0.0) > (best_candidate.net_edge or 0.0):
                best_candidate = cand

        if best_candidate is None:
            _reject(f"no side met bb_adx net_edge >= {min_edge:.3f}")
        return best_candidate

    def evaluate_exit(
        self,
        pos: LivePosition,
        book: LiveBook,
        btc: BtcSnapshot,
        secs_to_close: float,
    ) -> Optional[tuple[str, float]]:
        """Hold binary TWAP positions to settlement to avoid double spread + double parabolic taker fees."""
        return None
