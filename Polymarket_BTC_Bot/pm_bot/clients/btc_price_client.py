from __future__ import annotations

import csv
import io
import json
import math
import threading
import time
import zipfile
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import numpy as np
import pandas as pd
import requests
import websocket

from pm_bot.config import Config
from pm_bot.models import BtcSnapshot
from pm_bot.utils import audit, normalize_epoch_sec, sf


class BtcPriceClient:
    """
    Unified BTC reference price engine for both Live Trading and 1-Second Historical Research.

    1. Live / Dry-Run:
       - Maintains a rolling 1-second BTC price buffer (up to 600s) pre-seeded on startup
         from Binance `interval=1s` klines so 60s TWAP and 1s realised volatility (`rv_60s`)
         are available immediately without warm-up lag.
       - Optionally connects to Polymarket PolyBolt (`wss://ws-live-v2.polymarket.com/ws`)
         for live `btcusd` and `price.crypto.twap` (60s) when CLOB API credentials are provided.
       - Falls back seamlessly to free Binance Spot (`data-api.binance.vision` / `api.binance.com`)
         `bookTicker` mid-price (`BTCUSDC` or `BTCUSDT`).

    2. Historical 1-Second Free Downloader:
       - Uses `data.binance.vision` daily 1s `.zip` archives (86,400 1s candles per file, free,
         handles post-2025 microsecond timestamps automatically) for completed UTC days, and
         tops up partial/current-day windows via `GET /api/v3/klines?interval=1s&limit=1000`.
    """

    def __init__(
        self,
        symbol: Optional[str] = None,
        polybolt_creds: Optional[dict[str, str]] = None,
        use_polybolt: Optional[bool] = None,
    ) -> None:
        self.symbol = (symbol or Config.BTC_SYMBOL).upper()
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "User-Agent": "PolymarketBTCBot/2.0"})

        self._lock = threading.Lock()
        # Rolling (epoch_sec_int, price) buffer for 60s/300s RV, 60s TWAP, and 15s bars
        self._sec_buffer: deque[tuple[int, float]] = deque(maxlen=1800)
        self._minute_open_cache: dict[int, float] = {}
        self._tf_cache_minute: int = -1
        self._tf_cached_row: dict[str, float] = {}
        self._last_spot: Optional[float] = None
        self._last_spot_ts: float = 0.0
        self._last_spot_src: str = "uninitialized"
        self._polybolt_twap_60s: Optional[float] = None
        self._polybolt_twap_ts: float = 0.0

        self._polybolt_creds = polybolt_creds
        self._use_polybolt = bool(use_polybolt if use_polybolt is not None else Config.USE_POLYBOLT_WS)
        self._stop_event = threading.Event()
        self._ws_thread: Optional[threading.Thread] = None
        self._poller_thread: Optional[threading.Thread] = None
        self._last_topup_ts: float = 0.0
        self._hot_until_ts: float = 0.0
        self._ws: Any = None

    def touch_hot_window(self, duration_sec: float = 12.0) -> None:
        """Speed up background BTC spot polling (~0.38s cadence) during active entry windows."""
        with self._lock:
            self._hot_until_ts = max(self._hot_until_ts, time.time() + max(1.0, float(duration_sec)))

    # ------------------------------------------------------------------
    # Live lifecycle
    # ------------------------------------------------------------------

    def start(self, seed_history_sec: int = 900, start_background_poller: bool = True) -> None:
        """
        Seed recent 1s BTC history (15m for 15s ADX/BB + 300s RV), start the continuous 1-second
        background BTC sampler/gap-healer, and optionally start PolyBolt WebSocket.
        """
        self._stop_event.clear()
        try:
            now_dt = datetime.now(timezone.utc)
            df = self.fetch_klines_1s_rest(now_dt - timedelta(seconds=seed_history_sec), now_dt)
            if not df.empty:
                with self._lock:
                    self._merge_kline_df_unlocked(df)
                    self._last_spot = float(df.iloc[-1]["close"])
                    self._last_spot_ts = float(df.iloc[-1]["ts_utc_sec"])
                    self._last_spot_src = f"binance_1s_seed({self.symbol})"
                    self._last_topup_ts = time.time()
        except Exception as e:
            audit("btc_seed_warning", error=str(e))

        if self._use_polybolt and self._polybolt_creds and self._polybolt_creds.get("api_key"):
            self._ws_thread = threading.Thread(target=self._run_polybolt_ws, name="polybolt-btc-ws", daemon=True)
            self._ws_thread.start()

        if start_background_poller and (self._poller_thread is None or not self._poller_thread.is_alive()):
            self._poller_thread = threading.Thread(
                target=self._run_binance_1s_poller,
                name="binance-1s-btc-poller",
                daemon=True,
            )
            self._poller_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass
        if self._poller_thread is not None and self._poller_thread.is_alive():
            self._poller_thread.join(timeout=2.0)

    def _run_binance_1s_poller(self) -> None:
        """
        Dedicated 1-second background thread keeping `_sec_buffer` continuously populated
        for `rv_60s`, `rv_300s`, 60s TWAP, and `15s` BB/ADX bars even when the main loop
        is sleeping between market windows or running in unauthenticated Dry-Run mode.
        Uses its own `requests.Session` for full thread safety.
        """
        poll_session = requests.Session()
        poll_session.headers.update({"Accept": "application/json", "User-Agent": "PolymarketBTCBot/2.0-Poller"})

        def _poll_get(path: str, params: dict[str, Any], timeout: float = 3.5) -> Any:
            for base in Config.BINANCE_API_BASES:
                try:
                    r = poll_session.get(f"{base}{path}", params=params, timeout=timeout)
                    if r.status_code in (451, 403):
                        continue
                    r.raise_for_status()
                    return r.json()
                except requests.RequestException:
                    continue
            return None

        try:
            while True:
                with self._lock:
                    wait_sec = 0.38 if time.time() < self._hot_until_ts else 1.0
                if self._stop_event.wait(wait_sec):
                    break
                now_ts = time.time()
                now_sec = int(now_ts)
                with self._lock:
                    pb_fresh = (
                        self._last_spot_src == "polybolt_btcusd"
                        and (now_ts - self._last_spot_ts) <= 2.5
                    )
                    last_buf_sec = self._sec_buffer[-1][0] if self._sec_buffer else 0

                if pb_fresh:
                    continue

                gap_sec = (now_sec - last_buf_sec) if last_buf_sec > 0 else 120
                if gap_sec >= 5:
                    limit = min(1000, max(60, gap_sec + 5))
                    for sym in dict.fromkeys([self.symbol, "BTCUSDT"]):
                        rows = _poll_get(
                            "/api/v3/klines",
                            {"symbol": sym, "interval": "1s", "limit": limit},
                            timeout=5.0,
                        )
                        if isinstance(rows, list) and rows:
                            df = self.parse_kline_rows_to_df(rows, symbol=sym)
                            if not df.empty:
                                with self._lock:
                                    self._merge_kline_df_unlocked(df)
                                    self._last_spot = float(df.iloc[-1]["close"])
                                    self._last_spot_ts = time.time()
                                    self._last_spot_src = f"binance_1s_kline({sym})"
                                    self._last_topup_ts = self._last_spot_ts
                                break

                # Always sample current top-of-book mid for the live second
                for sym in dict.fromkeys([self.symbol, "BTCUSDT"]):
                    data = _poll_get("/api/v3/ticker/bookTicker", {"symbol": sym}, timeout=3.0)
                    if isinstance(data, dict):
                        bid = sf(data.get("bidPrice"))
                        ask = sf(data.get("askPrice"))
                        if bid and ask and bid > 0 and ask >= bid:
                            mid = 0.5 * (bid + ask)
                            ts_now = time.time()
                            with self._lock:
                                self._last_spot = mid
                                self._last_spot_ts = ts_now
                                self._last_spot_src = f"binance_book_mid({sym})"
                                self._append_sec_sample_unlocked(int(ts_now), mid)
                            break
        finally:
            poll_session.close()

    def _run_polybolt_ws(self) -> None:
        """Connect to Polymarket PolyBolt v2 (`wss://ws-live-v2.polymarket.com/ws`) for `btcusd` + 60s TWAP."""
        attempt = 0
        while not self._stop_event.is_set():
            try:
                ws = websocket.create_connection(Config.WS_URL_POLYBOLT, timeout=35.0)
                ws.settimeout(35.0)
                self._ws = ws

                c = self._polybolt_creds or {}
                auth_frame = {
                    "op": "auth",
                    "apiKey": c.get("api_key") or c.get("apiKey"),
                    "secret": c.get("secret"),
                    "passphrase": c.get("passphrase"),
                }
                ws.send(json.dumps(auth_frame))
                _ = ws.recv()  # Wait for auth confirmation before subscribing

                sub_frame = {
                    "op": "subscribe",
                    "subscriptions": [
                        {"channel": "price.crypto", "filter": {"symbol": "btcusd"}},
                        {"channel": "price.crypto.twap", "filter": {"symbol": "btcusd", "window_seconds": 60}},
                    ],
                }
                ws.send(json.dumps(sub_frame))
                attempt = 0
                audit("polybolt_connected")

                while not self._stop_event.is_set():
                    raw = ws.recv()
                    if not raw:
                        continue
                    if raw == "PING":
                        ws.send("PONG")
                        continue
                    msg = json.loads(raw)
                    self._handle_polybolt_msg(msg)
            except Exception as e:
                attempt += 1
                delay = min(3 * (2 ** min(attempt - 1, 4)), 60)
                audit("polybolt_ws_error", error=str(e), delay_sec=delay)
                time.sleep(delay)

    def _handle_polybolt_msg(self, msg: Any) -> None:
        items = msg if isinstance(msg, list) else [msg]
        now_ts = time.time()
        for item in items:
            if not isinstance(item, dict):
                continue
            ch = str(item.get("channel") or "")
            data = item.get("data") or item
            rows = data if isinstance(data, list) else [data]
            for r in rows:
                if not isinstance(r, dict):
                    continue
                px = sf(r.get("price") or r.get("value") or r.get("twap"))
                ts = normalize_epoch_sec(r.get("timestamp") or r.get("ts")) or now_ts
                if px is None or px <= 0:
                    continue
                with self._lock:
                    if "twap" in ch:
                        self._polybolt_twap_60s = px
                        self._polybolt_twap_ts = ts
                    elif "price.crypto" in ch:
                        self._last_spot = px
                        self._last_spot_ts = ts
                        self._last_spot_src = "polybolt_btcusd"
                        self._append_sec_sample_unlocked(int(ts), px)

    def _append_sec_sample_unlocked(self, ts_sec: int, price: float) -> None:
        if self._sec_buffer and self._sec_buffer[-1][0] == ts_sec:
            self._sec_buffer[-1] = (ts_sec, price)
        elif not self._sec_buffer or ts_sec > self._sec_buffer[-1][0]:
            self._sec_buffer.append((ts_sec, price))

    def _merge_kline_df_unlocked(self, df: pd.DataFrame) -> None:
        """Merge backfilled 1s klines into `_sec_buffer` in sorted timestamp order (healing any gaps)."""
        merged = {t: p for (t, p) in self._sec_buffer}
        for r in df.itertuples(index=False):
            merged[int(r.ts_utc_sec)] = float(r.close)
        maxlen = self._sec_buffer.maxlen or 1800
        ordered = sorted(merged.items())[-maxlen:]
        self._sec_buffer.clear()
        self._sec_buffer.extend(ordered)

    # ------------------------------------------------------------------
    # Live spot, TWAP & Realised Volatility queries
    # ------------------------------------------------------------------

    def _binance_get(self, path: str, params: dict[str, Any], timeout: float = 6.0) -> Any:
        for base in Config.BINANCE_API_BASES:
            try:
                r = self.session.get(f"{base}{path}", params=params, timeout=timeout)
                if r.status_code in (451, 403):
                    continue
                r.raise_for_status()
                return r.json()
            except requests.RequestException:
                continue
        return None

    def get_live_spot(self, max_cache_age_sec: float = 0.75) -> tuple[Optional[float], str]:
        now_ts = time.time()
        with self._lock:
            if self._last_spot is not None and (now_ts - self._last_spot_ts) <= max_cache_age_sec:
                return self._last_spot, self._last_spot_src

        # Query Binance bookTicker mid-price
        for sym in (self.symbol, "BTCUSDT"):
            data = self._binance_get("/api/v3/ticker/bookTicker", {"symbol": sym}, timeout=4.0)
            if isinstance(data, dict):
                bid = sf(data.get("bidPrice"))
                ask = sf(data.get("askPrice"))
                if bid and ask and bid > 0 and ask >= bid:
                    mid = 0.5 * (bid + ask)
                    with self._lock:
                        self._last_spot = mid
                        self._last_spot_ts = time.time()
                        self._last_spot_src = f"binance_book_mid({sym})"
                        self._append_sec_sample_unlocked(int(self._last_spot_ts), mid)
                    return mid, f"binance_book_mid({sym})"

            tick = self._binance_get("/api/v3/ticker/price", {"symbol": sym}, timeout=4.0)
            if isinstance(tick, dict):
                px = sf(tick.get("price"))
                if px and px > 0:
                    with self._lock:
                        self._last_spot = px
                        self._last_spot_ts = time.time()
                        self._last_spot_src = f"binance_last({sym})"
                        self._append_sec_sample_unlocked(int(self._last_spot_ts), px)
                    return px, f"binance_last({sym})"

        with self._lock:
            return self._last_spot, self._last_spot_src

    @staticmethod
    def _calc_twap_and_rv(
        recent: list[tuple[int, float]],
        pb_twap: Optional[float],
    ) -> tuple[Optional[float], Optional[float]]:
        twap = pb_twap
        if twap is None and recent:
            twap = sum(p for _, p in recent) / len(recent)

        rv_per_sqrt_sec: Optional[float] = None
        if len(recent) >= 10:
            sq_sum = 0.0
            dt_count = 0
            for i in range(1, len(recent)):
                dt = max(1, recent[i][0] - recent[i - 1][0])
                if dt <= 10:
                    r = math.log(recent[i][1] / recent[i - 1][1])
                    sq_sum += (r * r) / dt
                    dt_count += 1
            if dt_count >= 5:
                rv_per_sqrt_sec = math.sqrt(sq_sum / dt_count)
        return twap, rv_per_sqrt_sec

    def get_rolling_twap_and_rv(
        self,
        window_sec: int = 60,
        *,
        allow_rest_topup: bool = True,
    ) -> tuple[Optional[float], Optional[float]]:
        """
        Compute rolling `window_sec` TWAP and 1-second realised volatility (per sqrt-second)
        from the live 1s buffer (preferring PolyBolt 60s TWAP if fresh, and self-healing via
        REST 1s klines if the local buffer is sparse).
        """
        now_ts = time.time()
        with self._lock:
            pb_twap = (
                self._polybolt_twap_60s
                if (window_sec == 60 and self._polybolt_twap_60s and (now_ts - self._polybolt_twap_ts) <= 5.0)
                else None
            )
            cutoff = int(now_ts) - window_sec
            recent = [(t, p) for (t, p) in self._sec_buffer if t >= cutoff and p > 0]
            can_topup = allow_rest_topup and (now_ts - self._last_topup_ts) >= 5.0

        twap, rv_per_sqrt_sec = self._calc_twap_and_rv(recent, pb_twap)
        if rv_per_sqrt_sec is None and can_topup:
            with self._lock:
                self._last_topup_ts = now_ts
            try:
                now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
                span = max(window_sec + 15, 120)
                df = self.fetch_klines_1s_rest(now_dt - timedelta(seconds=span), now_dt)
                if not df.empty:
                    with self._lock:
                        self._merge_kline_df_unlocked(df)
                        cutoff_retry = int(time.time()) - window_sec
                        recent = [(t, p) for (t, p) in self._sec_buffer if t >= cutoff_retry and p > 0]
                    twap, rv_per_sqrt_sec = self._calc_twap_and_rv(recent, pb_twap)
            except Exception:
                pass

        return twap, rv_per_sqrt_sec

    def get_opening_twap_reference(self, start_time: datetime) -> Optional[float]:
        """
        Approximate Polymarket's opening 'price-to-beat' (60s TWAP over [start_time - 60s, start_time]).
        Cached per market start epoch.
        """
        start_epoch = int(start_time.timestamp())
        with self._lock:
            if start_epoch in self._minute_open_cache:
                return self._minute_open_cache[start_epoch]

        # Check local 1s buffer first
        with self._lock:
            buf_pts = [p for (t, p) in self._sec_buffer if (start_epoch - 60) <= t <= start_epoch]
        if len(buf_pts) >= 30:
            val = sum(buf_pts) / len(buf_pts)
            with self._lock:
                self._minute_open_cache[start_epoch] = val
            return val

        # Fetch exact 60 x 1s klines over [start_time - 60s, start_time]
        df = self.fetch_klines_1s_rest(
            datetime.fromtimestamp(start_epoch - 60, tz=timezone.utc),
            datetime.fromtimestamp(start_epoch, tz=timezone.utc),
        )
        if not df.empty:
            val = float(df["close"].mean())
            with self._lock:
                self._minute_open_cache[start_epoch] = val
            return val
        return None

    def get_locked_settlement_twap(self, end_dt: Optional[datetime]) -> Optional[float]:
        """
        During the final 60s before `end_dt`, return the exact mean of 1-second samples
        recorded inside `[end_epoch - 60, now]` (the already-locked slice of Chainlink's 60s TWAP).
        """
        if end_dt is None:
            return None
        end_epoch = int(end_dt.timestamp())
        now_sec = int(time.time())
        if now_sec < (end_epoch - 60):
            return None
        start_lock = end_epoch - 60
        with self._lock:
            vals = [px for ts, px in self._sec_buffer if start_lock <= ts <= min(now_sec, end_epoch)]
        return float(np.mean(vals)) if vals else None

    @staticmethod
    def _dmi_bb_from_ohlc(
        high: np.ndarray,
        low: np.ndarray,
        close: np.ndarray,
        *,
        adx_len: int,
        bb_len: int,
    ) -> dict[str, float]:
        """Compute latest completed-bar Wilder ADX/+DI/-DI/slope and Bollinger mid/std from OHLC arrays."""
        n = len(close)
        if n < max(bb_len, 2 * adx_len + 3):
            return {}
        tr = np.zeros(n)
        pdm = np.zeros(n)
        mdm = np.zeros(n)
        for i in range(1, n):
            up = high[i] - high[i - 1]
            dn = low[i - 1] - low[i]
            pdm[i] = up if (up > dn and up > 0.0) else 0.0
            mdm[i] = dn if (dn > up and dn > 0.0) else 0.0
            tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))

        pdi = np.zeros(n)
        mdi = np.zeros(n)
        dx = np.zeros(n)
        adx = np.full(n, np.nan)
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
        adx[s_idx] = float(np.mean(dx[adx_len + 1 : s_idx + 1]))
        for i in range(s_idx + 1, n):
            adx[i] = ((adx[i - 1] * (adx_len - 1)) + dx[i]) / adx_len

        bb_slice = close[-bb_len:]
        bb_mid = float(np.mean(bb_slice))
        bb_std = float(np.std(bb_slice, ddof=0))
        di_norm = float((pdi[-1] - mdi[-1]) / max(pdi[-1] + mdi[-1], 1.0))
        slope = float(adx[-1] - adx[-3]) if not np.isnan(adx[-3]) else 0.0
        return {
            "bb_mid": bb_mid,
            "bb_std": max(bb_std, 0.5),
            "adx": float(adx[-1]),
            "adx_slope": slope,
            "di_norm": di_norm,
        }

    def get_live_indicator_frame(self, spot_price: Optional[float] = None) -> pd.DataFrame:
        """
        Build a 1-row causal feature DataFrame (`rv_300s_per_sqrt_sec`, `tf15s_*`, `tf1m_*`, `tf5m_*`)
        for live `BbAdxStrategy` / `QuantPdfStrategy` evaluation:
        - `1m` (ADX-14, BB-20) & `5m` (ADX-10, BB-12) completed bars are refreshed once per UTC minute via REST klines.
        - `15s` (ADX-10, BB-20) completed bars & `rv_300s_per_sqrt_sec` are computed directly from `_sec_buffer`.
        """
        now_sec = int(time.time())
        cur_minute = now_sec // 60
        _, rv_300 = self.get_rolling_twap_and_rv(window_sec=300)

        # Refresh completed 1m and 5m bar stats once per UTC minute boundary
        if cur_minute != self._tf_cache_minute:
            cached: dict[str, float] = {}
            for interval, limit, adx_l, bb_l, pref in (
                ("1m", 60, 14, 20, "tf1m_"),
                ("5m", 45, 10, 12, "tf5m_"),
            ):
                for sym in dict.fromkeys([self.symbol, "BTCUSDT"]):
                    raw = self._binance_get("/api/v3/klines", {"symbol": sym, "interval": interval, "limit": limit}, timeout=4.0)
                    if isinstance(raw, list) and len(raw) >= 35:
                        # Drop the still-forming last bar (`raw[:-1]`) to stay 100% causal!
                        closed = raw[:-1]
                        h = np.array([float(r[2]) for r in closed], dtype=float)
                        l = np.array([float(r[3]) for r in closed], dtype=float)
                        c = np.array([float(r[4]) for r in closed], dtype=float)
                        stats = self._dmi_bb_from_ohlc(h, l, c, adx_len=adx_l, bb_len=bb_l)
                        for k, v in stats.items():
                            cached[f"{pref}{k}"] = v
                        break
            if cached:
                with self._lock:
                    self._tf_cached_row = cached
                    self._tf_cache_minute = cur_minute

        with self._lock:
            row_dict: dict[str, Any] = dict(self._tf_cached_row)
            sec_pts = list(self._sec_buffer)

        # Compute causal completed 15s bars from `_sec_buffer`
        cur_15s_id = now_sec // 15
        if len(sec_pts) >= 350:
            sec_df = pd.DataFrame(sec_pts, columns=["ts_utc_sec", "btc_close"])
            sec_df["bar_id"] = sec_df["ts_utc_sec"] // 15
            sec_df = sec_df[sec_df["bar_id"] < cur_15s_id]
            bars15 = sec_df.groupby("bar_id", as_index=False).agg(
                high=("btc_close", "max"),
                low=("btc_close", "min"),
                close=("btc_close", "last"),
            )
            if len(bars15) >= 25:
                st15 = self._dmi_bb_from_ohlc(
                    bars15["high"].to_numpy(dtype=float, copy=True),
                    bars15["low"].to_numpy(dtype=float, copy=True),
                    bars15["close"].to_numpy(dtype=float, copy=True),
                    adx_len=10,
                    bb_len=20,
                )
                for k, v in st15.items():
                    row_dict[f"tf15s_{k}"] = v

        px = spot_price if spot_price is not None else self._last_spot
        if px is not None:
            for pref in ("tf15s_", "tf1m_", "tf5m_"):
                if f"{pref}bb_mid" in row_dict and f"{pref}bb_std" in row_dict:
                    row_dict[f"{pref}bb_z"] = (float(px) - row_dict[f"{pref}bb_mid"]) / max(row_dict[f"{pref}bb_std"], 0.5)

        if rv_300 is not None:
            row_dict["rv_300s_per_sqrt_sec"] = rv_300

        return pd.DataFrame([row_dict]) if row_dict else pd.DataFrame()

    def get_market_btc_snapshot(self, market: dict[str, Any], prefer_open_twap: bool = False) -> BtcSnapshot:
        spot, spot_src = self.get_live_spot()
        twap_60s, rv_sec = self.get_rolling_twap_and_rv(window_sec=60)
        locked_twap = self.get_locked_settlement_twap(market.get("end_time"))

        target = sf(market.get("target_price"))
        target_src = "polymarket_target"
        open_twap = self.get_opening_twap_reference(market["start_time"])
        if prefer_open_twap and open_twap is not None:
            target = open_twap
            target_src = "computed_open_twap_60s"
        elif target is None or (open_twap is not None and abs(target - open_twap) > 2500):
            if open_twap is not None:
                target = open_twap
                target_src = "computed_open_twap_60s"
            else:
                target_src = "unavailable"

        rv_ann = rv_sec * math.sqrt(365.25 * 86400) if rv_sec is not None else None
        effective_twap = locked_twap if locked_twap is not None else (twap_60s if twap_60s is not None else spot)
        return BtcSnapshot(
            ts_utc=time.time(),
            spot_price=spot,
            twap_60s=effective_twap,
            target_price=target,
            rv_60s_annualized=rv_ann,
            rv_60s_per_sqrt_sec=rv_sec,
            spot_source=spot_src,
            target_source=target_src,
        )

    # ------------------------------------------------------------------
    # Free 1-Second Historical BTC Klines (Binance Vision ZIP + REST)
    # ------------------------------------------------------------------

    @staticmethod
    def parse_kline_rows_to_df(rows: list[list[Any]], symbol: str) -> pd.DataFrame:
        """
        Convert raw Binance kline arrays (handling both ms and post-2025 microsecond timestamps)
        into a clean 1-second DataFrame.
        """
        if not rows:
            return pd.DataFrame(
                columns=[
                    "ts_utc_sec",
                    "symbol",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "quote_volume",
                    "trade_count",
                    "taker_buy_volume",
                ]
            )
        parsed = []
        for r in rows:
            if len(r) < 10:
                continue
            ts_sec = int(round(normalize_epoch_sec(r[0])))
            parsed.append(
                {
                    "ts_utc_sec": ts_sec,
                    "symbol": symbol,
                    "open": float(r[1]),
                    "high": float(r[2]),
                    "low": float(r[3]),
                    "close": float(r[4]),
                    "volume": float(r[5]),
                    "quote_volume": float(r[7]),
                    "trade_count": int(float(r[8])),
                    "taker_buy_volume": float(r[9]),
                }
            )
        df = pd.DataFrame(parsed)
        if df.empty:
            return df
        df = df.drop_duplicates(subset=["ts_utc_sec"], keep="last").sort_values("ts_utc_sec").reset_index(drop=True)
        return df

    def fetch_klines_1s_rest(self, start_dt: datetime, end_dt: datetime, symbol: Optional[str] = None) -> pd.DataFrame:
        """Paginate free `GET /api/v3/klines?interval=1s&limit=1000` across `[start_dt, end_dt]`."""
        sym = (symbol or self.symbol).upper()
        cur_ms = int(start_dt.astimezone(timezone.utc).timestamp() * 1000)
        end_ms = int(end_dt.astimezone(timezone.utc).timestamp() * 1000)
        all_rows: list[list[Any]] = []

        while cur_ms <= end_ms:
            batch = self._binance_get(
                "/api/v3/klines",
                params={
                    "symbol": sym,
                    "interval": "1s",
                    "startTime": cur_ms,
                    "endTime": end_ms,
                    "limit": 1000,
                },
                timeout=12.0,
            )
            if not batch and sym != "BTCUSDT":
                sym = "BTCUSDT"
                continue
            if not isinstance(batch, list) or not batch:
                break
            all_rows.extend(batch)
            last_open_sec = normalize_epoch_sec(batch[-1][0])
            next_ms = int((last_open_sec + 1.0) * 1000)
            if next_ms <= cur_ms or len(batch) < 1000:
                break
            cur_ms = next_ms
            time.sleep(0.05)

        return self.parse_kline_rows_to_df(all_rows, symbol=sym)

    def fetch_daily_archive_1s(self, day_utc: datetime, symbol: Optional[str] = None) -> Optional[pd.DataFrame]:
        """
        Download a full day (86,400 rows) of free 1s BTC klines in one HTTP call from
        `data.binance.vision/data/spot/daily/klines/{SYMBOL}/1s/{SYMBOL}-1s-YYYY-MM-DD.zip`.
        Returns None if the daily archive is not yet published (e.g., today UTC).
        """
        date_str = day_utc.strftime("%Y-%m-%d")
        for sym in dict.fromkeys([(symbol or self.symbol).upper(), "BTCUSDT"]):
            url = f"{Config.BINANCE_VISION_ARCHIVE_BASE}/{sym}/1s/{sym}-1s-{date_str}.zip"
            try:
                r = self.session.get(url, timeout=30.0)
                if r.status_code == 404:
                    continue
                r.raise_for_status()
                with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                    csv_names = [n for n in zf.namelist() if n.endswith(".csv")]
                    if not csv_names:
                        continue
                    with zf.open(csv_names[0]) as fh:
                        reader = csv.reader(io.TextIOWrapper(fh, encoding="utf-8"))
                        rows = [row for row in reader if row and row[0][:1].isdigit()]
                return self.parse_kline_rows_to_df(rows, symbol=sym)
            except Exception:
                continue
        return None

    def fetch_1s_series(self, start_dt: datetime, end_dt: datetime, symbol: Optional[str] = None) -> pd.DataFrame:
        """
        Hybrid 1-second historical downloader:
        - Uses bulk daily ZIP archives for completed past UTC days (fast, 1 request/day)
        - Uses REST `/api/v3/klines?interval=1s` for today or small (<2h) windows
        - Appends rolling `twap_60s` and `rv_60s_per_sqrt_sec` columns ready for quant math.
        """
        s_utc = start_dt.astimezone(timezone.utc)
        e_utc = end_dt.astimezone(timezone.utc)
        span_sec = (e_utc - s_utc).total_seconds()

        frames: list[pd.DataFrame] = []
        if span_sec <= 7200:
            frames.append(self.fetch_klines_1s_rest(s_utc, e_utc, symbol=symbol))
        else:
            today_midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            cur_day = s_utc.replace(hour=0, minute=0, second=0, microsecond=0)
            while cur_day <= e_utc:
                day_end = cur_day + timedelta(days=1) - timedelta(seconds=1)
                win_start = max(s_utc, cur_day)
                win_end = min(e_utc, day_end)
                if cur_day < today_midnight:
                    df_day = self.fetch_daily_archive_1s(cur_day, symbol=symbol)
                    if df_day is not None and not df_day.empty:
                        mask = (df_day["ts_utc_sec"] >= int(win_start.timestamp())) & (
                            df_day["ts_utc_sec"] <= int(win_end.timestamp())
                        )
                        frames.append(df_day.loc[mask].copy())
                    else:
                        frames.append(self.fetch_klines_1s_rest(win_start, win_end, symbol=symbol))
                else:
                    frames.append(self.fetch_klines_1s_rest(win_start, win_end, symbol=symbol))
                cur_day += timedelta(days=1)

        non_empty = [f for f in frames if f is not None and not f.empty]
        if not non_empty:
            return self.parse_kline_rows_to_df([], symbol=(symbol or self.symbol).upper())

        df = (
            pd.concat(non_empty, ignore_index=True)
            .drop_duplicates(subset=["ts_utc_sec"], keep="last")
            .sort_values("ts_utc_sec")
            .reset_index(drop=True)
        )
        return self.enrich_1s_features(df)

    @staticmethod
    def enrich_1s_features(df: pd.DataFrame) -> pd.DataFrame:
        """Compute rolling 60s TWAP and 60s/300s 1-second realised volatility without look-ahead."""
        if df.empty:
            return df
        out = df.sort_values("ts_utc_sec").reset_index(drop=True).copy()
        out["twap_60s"] = out["close"].rolling(window=60, min_periods=1).mean()
        log_ret = out["close"].pipe(lambda s: (s / s.shift(1)).apply(lambda x: math.log(x) if x and x > 0 else 0.0))
        log_ret.iloc[0] = 0.0
        out["rv_60s_per_sqrt_sec"] = (
            (log_ret ** 2).rolling(window=60, min_periods=10).mean().pow(0.5)
        )
        out["rv_300s_per_sqrt_sec"] = (
            (log_ret ** 2).rolling(window=300, min_periods=30).mean().pow(0.5)
        )
        return out
