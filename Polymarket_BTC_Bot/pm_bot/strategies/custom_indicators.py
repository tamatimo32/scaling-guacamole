from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
from typing import Any, Optional
import numpy as np
import pandas as pd

from pm_bot.config import Config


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


def enrich_panel_with_meta_ens_features(
    panel_df: pd.DataFrame,
    *,
    btc_1s_df: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """
    Attach all causal Study 3 (`MetaEnsStrategy`) features onto a 1-second panel:
      - Multi-TF Wilder DMI + BB (`tf15s_*`, `tf1m_*`, `tf5m_*`)
      - 5s Lee-Mykland Realized Bipower Variation & Jump stats (`rbv_300s_per_sqrt_sec`, `lm_jump_15s`, `lm_jump_60s`)
      - Completed 5m-bar 20-period Bollinger bandwidth (`b5m_bb_bw_bps`)
      - Signed Binance spot 30s TFI (`btc_tfi_30s`) & 1m abnormal volume z-score (`vol_z_1m`)
        when 1s BTC volume/taker-buy columns are available (in `panel_df`, `btc_1s_df`, or `HIST_BTC_1S_CSV`).
    """
    if panel_df.empty:
        return panel_df

    out = enrich_panel_with_multi_tf_indicators(panel_df)
    needed = ("rbv_300s_per_sqrt_sec", "lm_jump_15s", "lm_jump_60s", "b5m_bb_bw_bps", "btc_tfi_30s", "vol_z_1m")
    if all(col in out.columns for col in needed):
        return out

    out = out.sort_values("ts_utc_sec").reset_index(drop=True).copy()
    out["ts_utc_sec"] = out["ts_utc_sec"].astype(np.int64)
    min_ts, max_ts = int(out["ts_utc_sec"].min()), int(out["ts_utc_sec"].max())

    # Prefer explicit `btc_1s_df` or companion `HIST_BTC_1S_CSV` when timestamps overlap so volume/TFI are exact
    src_btc: Optional[pd.DataFrame] = None
    if btc_1s_df is not None and not btc_1s_df.empty:
        src_btc = btc_1s_df
    elif "volume" not in out.columns:
        p_btc = Path(Config.HIST_BTC_1S_CSV)
        if p_btc.exists() and p_btc.stat().st_size > 0:
            try:
                cand = pd.read_csv(p_btc)
                if "ts_utc_sec" in cand.columns and not cand.empty:
                    c_min, c_max = int(cand["ts_utc_sec"].min()), int(cand["ts_utc_sec"].max())
                    if c_min <= max_ts and c_max >= min_ts:
                        src_btc = cand[(cand["ts_utc_sec"] >= min_ts - 3700) & (cand["ts_utc_sec"] <= max_ts + 5)]
            except Exception:
                src_btc = None

    if src_btc is not None and not src_btc.empty:
        px_col = "close" if "close" in src_btc.columns else "btc_close"
        cols = ["ts_utc_sec", px_col] + [c for c in ("volume", "taker_buy_volume") if c in src_btc.columns]
        tl = src_btc[cols].dropna(subset=["ts_utc_sec", px_col]).drop_duplicates("ts_utc_sec").sort_values("ts_utc_sec").copy()
        tl = tl.rename(columns={px_col: "px"})
    else:
        cols = ["ts_utc_sec", "btc_close"] + [c for c in ("volume", "taker_buy_volume") if c in out.columns]
        tl = out[cols].dropna(subset=["ts_utc_sec", "btc_close"]).drop_duplicates("ts_utc_sec").sort_values("ts_utc_sec").copy()
        tl = tl.rename(columns={"btc_close": "px"})

    tl["ts_utc_sec"] = tl["ts_utc_sec"].astype(np.int64)
    px_arr = tl["px"].to_numpy(dtype=float, copy=True)
    log_p = np.log(np.maximum(px_arr, 1e-9))
    n = len(log_p)

    r5 = np.zeros(n, dtype=float)
    if n > 5:
        r5[5:] = log_p[5:] - log_p[:-5]
    r15 = np.zeros(n, dtype=float)
    if n > 15:
        r15[15:] = log_p[15:] - log_p[:-15]
    r60 = np.zeros(n, dtype=float)
    if n > 60:
        r60[60:] = log_p[60:] - log_p[:-60]

    bp5 = np.zeros(n, dtype=float)
    if n > 10:
        abs_r5 = np.abs(r5)
        bp5[5:] = (math.pi / 2.0) * abs_r5[5:] * abs_r5[:-5]
    rbv_var = pd.Series(bp5).rolling(window=300, min_periods=20).mean().to_numpy() / 5.0
    rbv_sig = np.sqrt(np.maximum(np.nan_to_num(rbv_var, nan=1.44e-8), 1e-12))

    tl["rbv_300s_per_sqrt_sec"] = rbv_sig
    tl["lm_jump_15s"] = r15 / np.maximum(rbv_sig * math.sqrt(15.0), 1e-6)
    tl["lm_jump_60s"] = r60 / np.maximum(rbv_sig * math.sqrt(60.0), 1e-6)

    if "volume" in tl.columns and "taker_buy_volume" in tl.columns:
        vol = tl["volume"].to_numpy(dtype=float, copy=True)
        tbuy = tl["taker_buy_volume"].to_numpy(dtype=float, copy=True)
        sv30 = pd.Series(2.0 * tbuy - vol).rolling(window=30, min_periods=1).sum().to_numpy()
        tv30 = pd.Series(vol).rolling(window=30, min_periods=1).sum().to_numpy()
        tl["btc_tfi_30s"] = sv30 / np.maximum(tv30, 0.05)

        v60 = pd.Series(vol).rolling(window=60, min_periods=10).sum()
        vm1h = v60.rolling(window=3600, min_periods=300).mean()
        vs1h = v60.rolling(window=3600, min_periods=300).std(ddof=0)
        tl["vol_z_1m"] = ((v60 - vm1h) / np.maximum(vs1h, 1e-6)).fillna(0.0).to_numpy()
    else:
        tl["btc_tfi_30s"] = 0.0
        tl["vol_z_1m"] = 0.0

    # Causal 5m-bar 20-period Bollinger Bandwidth (`b5m_bb_bw_bps`)
    tl["bar5_id"] = tl["ts_utc_sec"] // 300
    bars5 = tl.groupby("bar5_id", as_index=False).agg(close=("px", "last"), cnt=("px", "count"))
    bars5 = bars5[bars5["cnt"] >= 60].reset_index(drop=True)
    if not bars5.empty:
        bars5["avail_ts"] = (bars5["bar5_id"].astype(np.int64) + 1) * 300
        sma20 = bars5["close"].rolling(20, min_periods=5).mean()
        std20 = bars5["close"].rolling(20, min_periods=5).std(ddof=0)
        bars5["b5m_bb_bw_bps"] = ((4.0 * std20) / np.maximum(sma20, 1.0)) * 1e4

    merge_1s_cols = [
        c for c in ("rbv_300s_per_sqrt_sec", "lm_jump_15s", "lm_jump_60s", "btc_tfi_30s", "vol_z_1m")
        if c not in out.columns
    ]
    if merge_1s_cols:
        out = pd.merge_asof(
            out,
            tl[["ts_utc_sec"] + merge_1s_cols].sort_values("ts_utc_sec"),
            on="ts_utc_sec",
            direction="backward",
        )
    if "b5m_bb_bw_bps" not in out.columns:
        if not bars5.empty:
            out = pd.merge_asof(
                out,
                bars5[["avail_ts", "b5m_bb_bw_bps"]].sort_values("avail_ts"),
                left_on="ts_utc_sec",
                right_on="avail_ts",
                direction="backward",
            ).drop(columns=["avail_ts"])
        else:
            out["b5m_bb_bw_bps"] = 140.0

    sort_cols = ["slug", "ts_utc_sec"] if "slug" in out.columns else ["ts_utc_sec"]
    return out.sort_values(sort_cols).reset_index(drop=True)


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

    ofi_norm = max(-1.0, min(1.0, float(ofi) / max(100.0, 100.0 + float(ofi_vol_10s))))
    contrarian_ofi_lr = -0.32 * ofi_norm
    meta_p = 0.58 + max(-0.08, min(0.12, -0.10 * ofi_norm))

    return IndicatorApproval(
        approved=True,
        meta_prob=round(meta_p, 4),
        log_lr_adjustment=round(contrarian_ofi_lr, 5),
        notes={"side_ofi_norm": round(ofi_norm, 4)},
    )
