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


class MetaEnsStrategy(BaseStrategy):
    """
    Study 3 (`S5: META-ENS`) Causal Regime-Gated Multi-Strategy Ensemble
    (7/7 Purged-CV Unanimous Winner across 2,016 BTC 5-Min Markets, PBO = 12.9%):

    Solves `bb_adx`'s sideways chop bleed by classifying every second causally into:
    1. `R1_flat` (Sideways / Low-Vol Chop: `rv_300s < 0.000115`, `5m_bb_bw < 165 bps`,
       `|lm_jump_60s| < 2.5`, `vol_z_1m < 1.85`):
       - Routes to `S4` Basis-TWAP Underdog Dislocation (`ask in [0.24, 0.49]`, `|z_r1| >= 0.35`,
         `sigma_oracle = $6.0`, low-ADX `1m` Bollinger mean-reversion adjustment, `net_edge >= 5.5c`)
         plus Final-48s High-Z TWAP Lock-In Pin (`tau <= 48s`, `|z_r1| >= 0.90`, `ask <= 0.54`).
       - Refuses to overpay `$0.55-$0.75` for favorites in choppy sideways markets!
    2. `R2_trend` / `R3_jump` (Moderate Trend & Jump/Cascade Regimes):
       - Routes to `Study 2 BB+ADX` + `S2 Lee-Mykland 15s RBV Jump` + `30s Binance Spot TFI`
         (`tau in [45, 95]s`, `ask in [0.28, 0.72]`, `|z_tr| >= 0.55`, `sigma_oracle = $3.0`,
         anti-band-walk guard, `net_edge >= 5.0c`).
    3. Holds binary TWAP positions to settlement (`evaluate_exit -> None`) and enforces live
       L1 top-of-book depth, 10:1 ask-wall, and pre-TWAP opposing-TWAP wick protections.
    """

    name = "meta_ens"

    def in_entry_window(self, secs_to_close: float) -> bool:
        lo = max(
            18.0,
            min(
                float(getattr(Config, "META_ENS_R1_MIN_SEC", 22.0)),
                float(getattr(Config, "META_ENS_TR_MIN_SEC", 45.0)),
            ),
        )
        hi = max(
            float(getattr(Config, "META_ENS_R1_MAX_SEC", 110.0)),
            float(getattr(Config, "META_ENS_TR_MAX_SEC", 95.0)),
        )
        return lo <= secs_to_close <= hi

    @staticmethod
    def _structural_twap_prob_and_z(
        spot: float,
        strike: float,
        vol_sec: float,
        tau: float,
        locked_twap: Optional[float],
        *,
        c_sig: float,
        sigma_oracle_usd: float,
    ) -> tuple[float, float, float]:
        sig = float(c_sig) * max(1e-6, float(vol_sec))
        if tau <= 60.0 and locked_twap is not None:
            exp_twap = ((60.0 - tau) / 60.0) * float(locked_twap) + (tau / 60.0) * float(spot)
            tau_eff = (max(tau, 0.5) ** 3) / 10800.0
        else:
            exp_twap = float(spot)
            tau_eff = max(tau - 40.0, 1.0)
        std_usd = math.sqrt((float(spot) * sig) ** 2 * tau_eff + float(sigma_oracle_usd) ** 2)
        z_twap = (exp_twap - float(strike)) / max(std_usd, 0.25)
        return clamp_prob(norm_cdf(z_twap), 1e-5), z_twap, std_usd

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
            _reject(f"outside meta_ens window ({secs_to_close:.1f}s)")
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
            missing = []
            if btc.spot_price is None:
                missing.append("spot")
            if btc.target_price is None:
                missing.append("target")
            if not btc.rv_60s_per_sqrt_sec:
                missing.append("rv60")
            _reject(f"missing BTC {', '.join(missing)}")
            return None

        rv300 = max(1e-6, float(btc.rv_60s_per_sqrt_sec))
        rbv300 = rv300
        bw5m_bps = 140.0
        lm_j15 = 0.0
        lm_j60 = 0.0
        vol_z1m = 0.0
        tfi30 = 0.0
        adx_1m, bbz_1m = 25.0, 0.0
        adx_5m, slope_5m, di_5m = 25.0, 0.0, 0.0
        adx_15s, bbz_15s = 25.0, 0.0
        has_pm_vol_col = False
        vol_10s = 100.0

        if btc_1s_history is not None and not btc_1s_history.empty:
            last = btc_1s_history.iloc[-1]

            def _val(col: str, default: float) -> float:
                if col in btc_1s_history.columns and not pd.isna(last[col]):
                    return float(last[col])
                return default

            rv300 = max(1e-6, _val("rv_300s_per_sqrt_sec", rv300))
            rbv300 = max(1e-6, _val("rbv_300s_per_sqrt_sec", rv300))
            bw5m_bps = _val("b5m_bb_bw_bps", 140.0)
            lm_j15 = _val("lm_jump_15s", 0.0)
            lm_j60 = _val("lm_jump_60s", 0.0)
            vol_z1m = _val("vol_z_1m", 0.0)
            tfi30 = max(-1.0, min(1.0, _val("btc_tfi_30s", 0.0)))
            adx_1m = _val("tf1m_adx", 25.0)
            bbz_1m = _val("tf1m_bb_z", 0.0)
            adx_5m = _val("tf5m_adx", 25.0)
            slope_5m = _val("tf5m_adx_slope", 0.0)
            di_5m = _val("tf5m_di_norm", 0.0)
            adx_15s = _val("tf15s_adx", 25.0)
            bbz_15s = _val("tf15s_bb_z", 0.0)
            if "pm_vol_10s" in btc_1s_history.columns and not pd.isna(last["pm_vol_10s"]):
                has_pm_vol_col = True
                vol_10s = float(last["pm_vol_10s"])

        # Causal per-second regime classification (exact Study 3 `S5: META-ENS` parity)
        rv_gate = float(getattr(Config, "META_ENS_RV_GATE", 0.000115))
        bw_gate = float(getattr(Config, "META_ENS_BW_GATE_BPS", 165.0))
        is_flat_r1 = (
            rv300 < rv_gate
            and bw5m_bps < bw_gate
            and abs(lm_j60) < 2.5
            and vol_z1m < 1.85
        )
        is_jump_r3 = (
            (not is_flat_r1)
            and (
                rv300 >= 0.00020
                or bw5m_bps >= 240.0
                or abs(lm_j60) >= 2.5
                or vol_z1m >= 1.85
            )
        )
        regime_lbl = "R1_flat" if is_flat_r1 else ("R3_jump" if is_jump_r3 else "R2_trend")

        # Check regime-specific entry window & historical trade volume floor
        if is_flat_r1:
            r1_lo = max(18.0, float(getattr(Config, "META_ENS_R1_MIN_SEC", 22.0)))
            r1_hi = float(getattr(Config, "META_ENS_R1_MAX_SEC", 110.0))
            if not (r1_lo <= secs_to_close <= r1_hi):
                _reject(f"outside R1_flat window ({secs_to_close:.1f}s not in [{r1_lo:.0f}, {r1_hi:.0f}]s)")
                return None
            if has_pm_vol_col and vol_10s < 10.0:
                _reject("insufficient R1 10s Polymarket volume (<10 shares)")
                return None
        else:
            tr_lo = max(18.0, float(getattr(Config, "META_ENS_TR_MIN_SEC", 45.0)))
            tr_hi = float(getattr(Config, "META_ENS_TR_MAX_SEC", 95.0))
            if not (tr_lo <= secs_to_close <= tr_hi):
                _reject(f"outside {regime_lbl} window ({secs_to_close:.1f}s not in [{tr_lo:.0f}, {tr_hi:.0f}]s)")
                return None
            if has_pm_vol_col and vol_10s < 15.0:
                _reject("insufficient R2/R3 10s Polymarket volume (<15 shares)")
                return None

        locked_ref = btc.twap_60s if secs_to_close <= 60.0 else None
        l_mkt = logit(clamp_prob(yes_mid, 1e-4))
        pm_ofi_norm = (
            max(-1.0, min(1.0, float(yes_book.ofi_accum) / (100.0 + max(0.0, vol_10s))))
            if yes_book.source_event == "historical_1s"
            else 0.0
        )
        ind_1m_rev = -max(-3.5, min(3.5, bbz_1m)) * max(0.0, min(1.0, (24.0 - adx_1m) / 24.0))
        ind_5m_trd = di_5m * max(0.0, min(1.5, (adx_5m - 22.0) / 25.0)) * (1.0 if slope_5m >= 0.0 else 0.0)
        ind_15s_mm = max(-3.5, min(3.5, bbz_15s)) * max(0.0, min(1.5, (adx_15s - 25.0) / 25.0))

        if is_flat_r1:
            p_struct, z_twap, std_usd = self._structural_twap_prob_and_z(
                btc.spot_price,
                btc.target_price,
                rbv300,
                secs_to_close,
                locked_ref,
                c_sig=0.90,
                sigma_oracle_usd=6.0,
            )
            z_min = float(getattr(Config, "META_ENS_R1_MIN_Z", 0.35))
            if abs(z_twap) < z_min:
                _reject(f"R1_flat |z_twap|={abs(z_twap):.2f} < {z_min:.2f}")
                return None
            logit_r1 = 0.42 * logit(p_struct) + 0.58 * l_mkt - 0.35 * pm_ofi_norm + 0.40 * ind_1m_rev
            p_yes_mod = 0.60 * sigmoid(logit_r1) + 0.40 * p_struct
            px_lo = float(getattr(Config, "META_ENS_R1_MIN_PRICE", 0.24))
            base_px_hi = float(getattr(Config, "META_ENS_R1_MAX_PRICE", 0.49))
            pin_max_sec = float(getattr(Config, "META_ENS_R1_PIN_MAX_SEC", 48.0))
            pin_min_z = float(getattr(Config, "META_ENS_R1_PIN_MIN_Z", 0.90))
            pin_px_hi = float(getattr(Config, "META_ENS_R1_PIN_MAX_PRICE", 0.54))
            min_edge = float(getattr(Config, "META_ENS_R1_MIN_NET_EDGE", 0.055))
            meta_conf = 0.68
        else:
            p_struct, z_twap, std_usd = self._structural_twap_prob_and_z(
                btc.spot_price,
                btc.target_price,
                rv300,
                secs_to_close,
                locked_ref,
                c_sig=0.85,
                sigma_oracle_usd=3.0,
            )
            z_min = float(getattr(Config, "META_ENS_TR_MIN_Z", 0.55))
            if abs(z_twap) < z_min:
                _reject(f"{regime_lbl} |z_twap|={abs(z_twap):.2f} < {z_min:.2f}")
                return None
            w_jump = float(getattr(Config, "META_ENS_TR_JUMP_WEIGHT", 0.30))
            jump_term = w_jump * max(-1.5, min(1.5, lm_j15 / 2.5))
            logit_tr = (
                0.3608 * logit(p_struct)
                + 0.6562 * l_mkt
                - 0.3114 * pm_ofi_norm
                + 0.6291 * ind_1m_rev
                + 0.3958 * ind_5m_trd
                + 0.4323 * ind_15s_mm
                + jump_term
                + 0.12 * tfi30
            )
            p_yes_mod = 0.65 * sigmoid(logit_tr) + 0.35 * p_struct
            px_lo = float(getattr(Config, "META_ENS_TR_MIN_PRICE", 0.28))
            base_px_hi = float(getattr(Config, "META_ENS_TR_MAX_PRICE", 0.72))
            pin_max_sec = 0.0
            pin_min_z = 99.0
            pin_px_hi = base_px_hi
            min_edge = float(getattr(Config, "META_ENS_TR_MIN_NET_EDGE", 0.050))
            meta_conf = 0.72

        min_bid_sh = float(getattr(Config, "ENTRY_MIN_BEST_BID_SIZE_SHARES", 8.0))
        min_bid_usdc = float(getattr(Config, "ENTRY_MIN_TOP_BID_USDC", 4.0))
        min_bid_ratio = float(getattr(Config, "ENTRY_MIN_BID_DEPTH_RATIO", 0.10))

        best_candidate: Optional[TradeDecision] = None
        last_gate_reject = ""

        for side, book, p_side, book_spread in (
            ("yes", yes_book, p_yes_mod, yes_spread),
            ("no", no_book, 1.0 - p_yes_mod, no_spread),
        ):
            if side == "yes" and z_twap < z_min:
                continue
            if side == "no" and z_twap > -z_min:
                continue

            # Pre-TWAP opposing 60s TWAP wick filter (live safety when `secs_to_close > 60s` and `|z| < 0.85`)
            if yes_book.source_event != "historical_1s" and secs_to_close > 60.0 and btc.twap_60s is not None and abs(z_twap) < 0.85:
                twap_gap = float(btc.twap_60s) - float(btc.target_price)
                if side == "yes" and twap_gap < -0.50 * std_usd:
                    last_gate_reject = f"pre-TWAP wick rejected (twap_gap=${twap_gap:+.1f})"
                    continue
                if side == "no" and twap_gap > 0.50 * std_usd:
                    last_gate_reject = f"pre-TWAP wick rejected (twap_gap=${twap_gap:+.1f})"
                    continue

            # Anti-band-walk / opposing-cascade guard on R2_trend / R3_jump
            if not is_flat_r1:
                if side == "yes" and ((adx_5m >= 24.0 and di_5m < -0.12 and bbz_1m < -0.5) or (adx_15s >= 28.0 and bbz_15s < -1.2)):
                    last_gate_reject = "anti-band-walk opposing cascade"
                    continue
                if side == "no" and ((adx_5m >= 24.0 and di_5m > 0.12 and bbz_1m > 0.5) or (adx_15s >= 28.0 and bbz_15s > 1.2)):
                    last_gate_reject = "anti-band-walk opposing cascade"
                    continue

            bid, ask = book.best_bid, book.best_ask
            if bid is None or ask is None:
                continue

            is_r1_pin = is_flat_r1 and (secs_to_close <= pin_max_sec) and (abs(z_twap) >= pin_min_z)
            side_px_hi = max(base_px_hi, pin_px_hi) if is_r1_pin else base_px_hi
            branch_lbl = "r1_pin" if is_r1_pin else ("r1_underdog" if is_flat_r1 else "tr_jbc")

            if not (px_lo <= ask <= side_px_hi):
                last_gate_reject = f"{regime_lbl} ask {ask:.3f} outside [{px_lo:.2f}, {side_px_hi:.2f}]"
                continue
            if book_spread > Config.MAX_SPREAD_LATE_ENTRY:
                last_gate_reject = f"spread {book_spread:.3f} > {Config.MAX_SPREAD_LATE_ENTRY:.3f}"
                continue

            # Live L1 ghost-book & 10:1 ask-wall crash guards
            if book.source_event != "synthetic_last_trade" and book.best_bid_size is not None:
                if book.best_bid_size < min_bid_sh or (bid * book.best_bid_size) < min_bid_usdc:
                    last_gate_reject = f"thin L1 bid ({book.best_bid_size:.1f} sh / ${bid * book.best_bid_size:.2f})"
                    continue
                if book.best_ask_size is not None and book.best_ask_size >= 100.0:
                    bid_ratio = book.best_bid_size / max(1e-6, book.best_bid_size + book.best_ask_size)
                    if bid_ratio < min_bid_ratio:
                        last_gate_reject = f"severe L1 ask wall (bid_ratio={bid_ratio:.1%})"
                        continue

            fee_per_share = polymarket_taker_fee_usdc(1.0, ask, Config.TAKER_FEE_COEFF_BTC_SHORT)
            net_edge = p_side - ask - fee_per_share
            if net_edge < min_edge:
                last_gate_reject = f"{regime_lbl} net_edge {net_edge:+.3f} < {min_edge:.3f}"
                continue

            if Config.QUANT_USE_KELLY_SIZING:
                kelly_f = brier_tiered_kelly_fraction(p_side, ask, rolling_brier=0.14)
                bankroll = max(20.0, float(getattr(Config, "QUANT_BANKROLL_USDC", 100.0)))
                stake = max(2.0, min(Config.QUANT_MAX_STAKE_USDC, round(bankroll * 0.25 * (kelly_f / 0.40), 2)))
            else:
                stake = max(1.0, float(Config.STAKE_USDC))

            tick = book.tick_size or 0.01
            max_slip = max(Config.BUY_WORST_SLIPPAGE, float(getattr(Config, "META_ENS_MAX_SLIPPAGE", 0.04)))
            fee_at_cap = polymarket_taker_fee_usdc(1.0, min(0.98, ask + max_slip), Config.TAKER_FEE_COEFF_BTC_SHORT)
            edge_floor = min(
                float(getattr(Config, "META_ENS_R1_MIN_NET_EDGE", 0.055)),
                float(getattr(Config, "META_ENS_TR_MIN_NET_EDGE", 0.050)),
            )
            edge_cap_px = p_side - 0.5 * edge_floor - fee_at_cap
            raw_worst = max(ask, min(0.98, ask + max_slip, edge_cap_px))
            worst_buy = round_tick(ceil_to_tick(min(0.98, raw_worst), tick), tick)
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
                meta_prob=meta_conf,
                est_fee_usdc=est_fee,
                btc_live_source=btc.spot_source,
                btc_ref_source=btc.target_source,
                extra={
                    "regime": regime_lbl,
                    "branch": branch_lbl,
                    "z_twap": round(z_twap, 3),
                    "bw5m_bps": round(bw5m_bps, 1),
                    "lm_j15": round(lm_j15, 2),
                    "tfi30": round(tfi30, 3),
                    "adx_1m": round(adx_1m, 1),
                    "adx_5m": round(adx_5m, 1),
                },
            )
            if best_candidate is None or (cand.net_edge or 0.0) > (best_candidate.net_edge or 0.0):
                best_candidate = cand

        if best_candidate is None:
            _reject(last_gate_reject or f"no side met meta_ens ({regime_lbl}) criteria")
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
