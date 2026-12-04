from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional
import numpy as np
import pandas as pd


@dataclass
class IndicatorApproval:
    """
    Result returned by technical indicator & regime filter (`evaluate_indicators`).

    - `approved`: False blocks the trade completely (Meta-Labelling rejection).
    - `meta_prob`: Estimated probability [0, 1] that the primary trade overcomes spread + fees.
    - `log_lr_adjustment`: Additive log-odds adjustment (`ln(LR)`) applied in posterior pooling.
    - `notes`: Diagnostic values saved into logs/CSV for offline verification.
    """

    approved: bool = True
    meta_prob: float = 0.60
    log_lr_adjustment: float = 0.0
    notes: dict[str, Any] = field(default_factory=dict)


def compute_wilder_dmi_and_bb_bars(
    btc_sec_df: pd.DataFrame,
    bar_sec: int,
    *,
    adx_len: int = 14,
    bb_len: int = 20,
    prefix: str = "",
) -> pd.DataFrame:
    """
    Aggregate 1-second BTC ticks (`ts_utc_sec`, `btc_close` or `close`) into causal completed
    bars of `bar_sec` seconds (`avail_ts = ts_open + bar_sec`) and compute:
      - Exact Wilder (1978) Directional Movement Index (`+DI`, `-DI`, `ADX`, `adx_slope`, `di_norm`)
      - Bollinger Band (`bb_len`, 2 sigma) mean & population std (`bb_mid`, `bb_std`)
    Zero look-ahead: a bar covering `[t0, t0 + bar_sec - 1]` only becomes visible at `t0 + bar_sec`.
    """
    if btc_sec_df is None or btc_sec_df.empty:
        return pd.DataFrame(columns=["avail_ts"])

    price_col = "btc_close" if "btc_close" in btc_sec_df.columns else "close"
    if price_col not in btc_sec_df.columns or "ts_utc_sec" not in btc_sec_df.columns:
        return pd.DataFrame(columns=["avail_ts"])

    b = (
        btc_sec_df[["ts_utc_sec", price_col]]
        .dropna()
        .drop_duplicates("ts_utc_sec")
        .sort_values("ts_utc_sec")
        .copy()
    )
    b["bar_id"] = b["ts_utc_sec"].astype(np.int64) // int(bar_sec)
    bars = b.groupby("bar_id", as_index=False).agg(
        ts_open=("ts_utc_sec", "min"),
        high=(price_col, "max"),
        low=(price_col, "min"),
        close=(price_col, "last"),
        cnt=(price_col, "count"),
    )
    bars = bars[bars["cnt"] >= max(1, int(bar_sec * 0.8))].reset_index(drop=True)
    if bars.empty:
        return pd.DataFrame(columns=["avail_ts"])

    bars["avail_ts"] = (bars["bar_id"].astype(np.int64) + 1) * int(bar_sec)
    n = len(bars)
    high = bars["high"].to_numpy(float, copy=True)
    low = bars["low"].to_numpy(float, copy=True)
    close = bars["close"].to_numpy(float, copy=True)

    tr = np.zeros(n)
    pdm = np.zeros(n)
    mdm = np.zeros(n)
    for i in range(1, n):
        up = high[i] - high[i - 1]
        dn = low[i - 1] - low[i]
        pdm[i] = up if (up > dn and up > 0.0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0.0) else 0.0
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))

    pdi = np.full(n, np.nan)
    mdi = np.full(n, np.nan)
    dx = np.full(n, np.nan)
    adx = np.full(n, np.nan)

    if n > adx_len * 2 + 1:
        tr_s = float(np.sum(tr[1 : adx_len + 1]))
        p_s = float(np.sum(pdm[1 : adx_len + 1]))
        m_s = float(np.sum(mdm[1 : adx_len + 1]))
        for i in range(adx_len + 1, n):
            tr_s = tr_s - (tr_s / adx_len) + tr[i]
            p_s = p_s - (p_s / adx_len) + pdm[i]
            m_s = m_s - (m_s / adx_len) + mdm[i]
            pdi[i] = 100.0 * (p_s / tr_s) if tr_s > 0.0 else 0.0
            mdi[i] = 100.0 * (m_s / tr_s) if tr_s > 0.0 else 0.0
            denom = pdi[i] + mdi[i]
            dx[i] = 100.0 * abs(pdi[i] - mdi[i]) / denom if denom > 0.0 else 0.0
        s_idx = 2 * adx_len
        adx[s_idx] = float(np.nanmean(dx[adx_len + 1 : s_idx + 1]))
        for i in range(s_idx + 1, n):
            adx[i] = ((adx[i - 1] * (adx_len - 1)) + dx[i]) / adx_len

    s_close = pd.Series(close)
    bb_mid = s_close.rolling(bb_len, min_periods=max(5, bb_len // 2)).mean().to_numpy(float, copy=True)
    bb_std = s_close.rolling(bb_len, min_periods=max(5, bb_len // 2)).std(ddof=0).to_numpy(float, copy=True)

    return pd.DataFrame(
        {
            "avail_ts": bars["avail_ts"].astype(np.int64),
            f"{prefix}bb_mid": bb_mid,
            f"{prefix}bb_std": bb_std,
            f"{prefix}pdi": pdi,
            f"{prefix}mdi": mdi,
            f"{prefix}adx": adx,
            f"{prefix}adx_slope": pd.Series(adx).diff(2).to_numpy(float, copy=True),
            f"{prefix}di_norm": (pdi - mdi) / np.maximum(pdi + mdi, 1.0),
        }
    )


def enrich_panel_with_multi_tf_indicators(panel_df: pd.DataFrame) -> pd.DataFrame:
    """
    Attach causal `15s` (ADX-10, BB-20), `1m` (ADX-14, BB-20), and `5m` (ADX-10, BB-12)
    Bollinger Band + Wilder DMI features onto a 1-second panel via backward `merge_asof`.
    """
    if panel_df.empty or "tf1m_adx" in panel_df.columns:
        return panel_df

    out = panel_df.sort_values("ts_utc_sec").reset_index(drop=True).copy()
    out["ts_utc_sec"] = out["ts_utc_sec"].astype(np.int64)
    specs = (
        (15, 10, 20, "tf15s_"),
        (60, 14, 20, "tf1m_"),
        (300, 10, 12, "tf5m_"),
    )
    for bar_sec, adx_l, bb_l, pref in specs:
        ft = compute_wilder_dmi_and_bb_bars(out, bar_sec, adx_len=adx_l, bb_len=bb_l, prefix=pref)
        if not ft.empty:
            out = pd.merge_asof(
                out,
                ft.sort_values("avail_ts"),
                left_on="ts_utc_sec",
                right_on="avail_ts",
                direction="backward",
            ).drop(columns=["avail_ts"])
            out[f"{pref}bb_z"] = (out["btc_close"] - out[f"{pref}bb_mid"]) / np.maximum(out[f"{pref}bb_std"], 0.5)
        else:
            for col in ("bb_mid", "bb_std", "pdi", "mdi", "adx", "adx_slope", "di_norm", "bb_z"):
                out[f"{pref}{col}"] = np.nan

    return out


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
    ofi_vol_10s: float = 100.0,
    btc_1s_history: Optional[pd.DataFrame] = None,
) -> IndicatorApproval:
    """
    Meta-Labelling & microstructure gate for `QuantPdfStrategy` (Study 1: Pure Math / No Indicators):
    - Rejects final 15s binary Gamma danger zone.
    - Rejects extreme jump-volatility + wide-spread regime.
    - Applies empirically calibrated CONTRARIAN Polymarket 10s taker OFI adjustment
      (`beta_ofi < 0`: aggressive retail Polymarket taker sweeps mean-revert once normalized by volume).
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

    # `ofi` passed from `book.ofi_accum` is signed in `proposed_side` direction (+ means retail bought our side).
    # Empirical cluster-robust regression shows aggressive 10s Polymarket taker OFI is contrarian (`beta = -0.33..-0.66`):
    # fading retail taker sweeps on the opposite side (`ofi < 0` on our side) increases edge!
    ofi_norm = max(-1.0, min(1.0, float(ofi) / max(100.0, 100.0 + float(ofi_vol_10s))))
    contrarian_ofi_lr = -0.32 * ofi_norm
    meta_p = 0.58 + max(-0.08, min(0.12, -0.10 * ofi_norm))

    return IndicatorApproval(
        approved=True,
        meta_prob=round(meta_p, 4),
        log_lr_adjustment=round(contrarian_ofi_lr, 5),
        notes={"side_ofi_norm": round(ofi_norm, 4)},
    )
