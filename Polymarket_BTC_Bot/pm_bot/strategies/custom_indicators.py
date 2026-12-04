from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional
import pandas as pd


@dataclass
class IndicatorApproval:
    """
    Result returned by your custom technical indicator & regime filter (`evaluate_indicators`).

    - `approved`: False blocks the trade completely (Meta-Labelling rejection).
    - `meta_prob`: Estimated probability [0, 1] that the primary trade overcomes spread + fees.
    - `log_lr_adjustment`: Optional additive log-odds bump (`ln(LR)`) applied to `p_vol`
      in `QuantPdfStrategy` (leave `0.0` if indicators act purely as an approval/sizing gate!).
    - `notes`: Diagnostic values saved into logs/CSV for offline verification.
    """

    approved: bool = True
    meta_prob: float = 0.60
    log_lr_adjustment: float = 0.0
    notes: dict[str, Any] = field(default_factory=dict)


def evaluate_indicators(
    *,
    proposed_side: str,
    secs_to_close: float,
    btc_spot: Optional[float],
    btc_twap_60s: Optional[float],
    btc_target: Optional[float],
    rv_per_sqrt_sec: Optional[float],
    spread: float,
    ofi: float = 0.0,
    btc_1s_history: Optional[pd.DataFrame] = None,
) -> IndicatorApproval:
    """
    PLUG YOUR CUSTOM TECHNICAL INDICATORS HERE (Studybook Ch. 16 & Ch. 18 Meta-Labelling).

    Why structured this way:
    1. `QuantPdfStrategy` computes the primary mathematical edge (`p_vol - ask - fee > 0`).
    2. Then it calls `evaluate_indicators(...)` to check your volatility regime, momentum/exhaustion
       indicators, or ML meta-classifier on `btc_1s_history` (columns: `ts_utc_sec`, `open`, `high`,
       `low`, `close`, `volume`, `twap_60s`, `rv_60s_per_sqrt_sec`).

    Default guards active out of the box:
    - Rejects entries in the final 15s where binary Gamma explodes & 250ms taker latency dominates.
    - Rejects extreme volatility spikes (`rv_per_sqrt_sec > 0.0025`, ~140%+ annualized jump shock)
      unless spread is tight.
    """
    if secs_to_close < 15.0:
        return IndicatorApproval(
            approved=False,
            meta_prob=0.0,
            notes={"reject": "inside_15s_gamma_danger_zone"},
        )

    if rv_per_sqrt_sec is not None and rv_per_sqrt_sec > 0.0025 and spread > 0.04:
        return IndicatorApproval(
            approved=False,
            meta_prob=0.35,
            notes={"reject": "extreme_vol_wide_spread_regime", "rv_sec": round(rv_per_sqrt_sec, 6)},
        )

    # Slight confidence lift when Polymarket Order Flow Imbalance aligns with our proposed side
    directional_ofi = ofi if proposed_side == "yes" else -ofi
    meta_p = 0.58 + max(-0.08, min(0.12, directional_ofi * 0.001))

    # ------------------------------------------------------------------
    # ADD YOUR OWN INDICATORS BELOW (using `btc_1s_history` if provided)
    # Example template:
    # if btc_1s_history is not None and len(btc_1s_history) >= 60:
    #     closes = btc_1s_history["close"]
    #     ... compute RSI / ATR / Bollinger / Kalman Z-score ...
    #     if not my_condition:
    #         return IndicatorApproval(approved=False, meta_prob=0.40, notes={"reject": "my_indicator"})
    # ------------------------------------------------------------------

    return IndicatorApproval(
        approved=True,
        meta_prob=round(meta_p, 4),
        log_lr_adjustment=0.0,
        notes={"directional_ofi": round(directional_ofi, 2)},
    )
