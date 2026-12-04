from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Optional
import requests

from pm_bot.config import Config
from pm_bot.utils import parse_gamma_btc_market, parse_iso


def utc_5m_window_end_ts(now_ts: Optional[int] = None) -> int:
    """UTC epoch second at which the current 5-minute BTC window closes (multiple of 300)."""
    t = int(time.time() if now_ts is None else now_ts)
    return (t // Config.BTC_5M_WINDOW_SEC + 1) * Config.BTC_5M_WINDOW_SEC


class GammaClient:
    """Unauthenticated Polymarket Gamma API client for live & historical BTC 5m market discovery."""

    BTC_5M_SLUGS_TO_TRY = 5

    def __init__(self, base_url: Optional[str] = None) -> None:
        self.base_url = (base_url or Config.GAMMA_BASE).rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "User-Agent": "PolymarketBTCBot/2.0"})

    def _get(self, path: str, params: Optional[dict[str, Any]] = None, retries: int = 3) -> Any:
        url = f"{self.base_url}{path}"
        for attempt in range(retries):
            try:
                r = self.session.get(url, params=params, timeout=Config.REQUEST_TIMEOUT)
                if r.status_code == 429:
                    wait = float(r.headers.get("Retry-After", 2 ** attempt))
                    time.sleep(min(wait, 15.0))
                    continue
                r.raise_for_status()
                return r.json()
            except requests.HTTPError:
                if attempt + 1 >= retries:
                    return None
                time.sleep(1.0 * (attempt + 1))
            except requests.RequestException:
                if attempt + 1 >= retries:
                    return None
                time.sleep(1.5 ** attempt)
        return None

    def get_market_by_slug(self, slug: str) -> Optional[dict[str, Any]]:
        data = self._get("/markets", params={"slug": slug})
        if not data:
            return None
        batch = data if isinstance(data, list) else data.get("data", [])
        for raw in batch:
            if isinstance(raw, dict) and str(raw.get("slug") or "") == slug:
                return raw
        return batch[0] if batch and isinstance(batch[0], dict) else None

    def get_active_btc_5m_markets(self) -> list[dict[str, Any]]:
        """Discover currently open + upcoming BTC 5m markets via deterministic UTC 300s slugs."""
        now_ts = int(time.time())
        current_end = utc_5m_window_end_ts(now_ts)
        out: list[dict[str, Any]] = []

        for i in range(-1, self.BTC_5M_SLUGS_TO_TRY - 1):
            end_ts = current_end + i * Config.BTC_5M_WINDOW_SEC
            slug = f"{Config.MARKET_SLUG_PREFIX}-{end_ts}"
            data = self._get("/markets", params={"slug": slug}, retries=2)
            if not data:
                continue
            batch = data if isinstance(data, list) else data.get("data", [])
            for m in batch:
                if not isinstance(m, dict):
                    continue
                if not str(m.get("slug", "")).startswith(Config.MARKET_SLUG_PREFIX):
                    continue
                try:
                    end_raw = m.get("endDate") or m.get("endDateIso")
                    market_end_ts = int(parse_iso(str(end_raw)).timestamp()) if end_raw else end_ts
                except Exception:
                    market_end_ts = end_ts
                if m.get("closed") and market_end_ts <= now_ts:
                    continue
                out.append(m)
            time.sleep(0.06)

        dedup: dict[str, dict[str, Any]] = {}
        for m in out:
            key = str(m.get("id") or m.get("conditionId") or m.get("slug") or "")
            if key:
                dedup[key] = m
        return list(dedup.values())

    def get_closed_btc_5m_markets(
        self,
        end_after: datetime,
        end_before: datetime,
        slug_prefix: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """
        Fetch closed BTC 5m markets in [end_after, end_before].
        Scans Gamma /markets pagination (both v1 and v2 market listings) and deduplicates.
        """
        prefix = slug_prefix or Config.MARKET_SLUG_PREFIX
        after_utc = end_after.astimezone(timezone.utc)
        before_utc = end_before.astimezone(timezone.utc)
        after_str = after_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        before_str = before_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

        dedup: dict[str, dict[str, Any]] = {}
        offset = 0
        limit = 500

        while True:
            data = self._get(
                "/markets",
                params={
                    "closed": "true",
                    "end_date_min": after_str,
                    "end_date_max": before_str,
                    "limit": limit,
                    "offset": offset,
                },
            )
            if not data:
                break
            batch = data if isinstance(data, list) else data.get("data", [])
            if not batch:
                break

            for raw in batch:
                if not isinstance(raw, dict):
                    continue
                slug = str(raw.get("slug") or "")
                if slug.startswith(prefix):
                    parsed = parse_gamma_btc_market(raw, slug_prefix=prefix)
                    if parsed:
                        key = parsed["condition_id"] or parsed["market_id"] or parsed["slug"]
                        dedup[key] = parsed

            if len(batch) < limit:
                break
            offset += limit
            time.sleep(0.15)

        # Fallback deterministic slug sweep if window is compact (<= 3 days) and Gamma filter missed slugs
        span_sec = (before_utc - after_utc).total_seconds()
        if not dedup and 0 < span_sec <= 3 * 86400 and prefix == "btc-updown-5m":
            start_end_ts = ((int(after_utc.timestamp()) // 300) + 1) * 300
            stop_end_ts = (int(before_utc.timestamp()) // 300) * 300
            for end_ts in range(start_end_ts, stop_end_ts + 1, 300):
                raw = self.get_market_by_slug(f"{prefix}-{end_ts}")
                if raw:
                    parsed = parse_gamma_btc_market(raw, slug_prefix=prefix)
                    if parsed and parsed.get("closed"):
                        key = parsed["condition_id"] or parsed["market_id"] or parsed["slug"]
                        dedup[key] = parsed
                time.sleep(0.05)

        return sorted(dedup.values(), key=lambda m: m["end_time"])
