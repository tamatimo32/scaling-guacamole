from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import time
from datetime import datetime, timezone
from typing import Any, Optional
import requests
from requests.adapters import HTTPAdapter
from tqdm import tqdm

from pm_bot.config import Config
from pm_bot.utils import parse_gamma_btc_market, parse_iso


def utc_5m_window_end_ts(now_ts: Optional[int] = None) -> int:
    """UTC epoch second at which the current 5-minute BTC window closes (multiple of 300)."""
    t = int(time.time() if now_ts is None else now_ts)
    return (t // Config.BTC_5M_WINDOW_SEC + 1) * Config.BTC_5M_WINDOW_SEC


class GammaClient:
    """
    Unauthenticated Polymarket Gamma API client for live & historical BTC 5m market discovery.

    Note on Polymarket recurring 5m/15m markets:
    - Recurring `btc-updown-5m-{unix_ts}` markets are frequently omitted from generic
      `/markets` or `/events` list pagination, and `GET /markets?slug=...` defaults to
      `closed=false` (hiding resolved markets unless `closed=true` is passed).
    - Direct slug path lookup (`GET /markets/slug/{slug}` and `/events/slug/{slug}`) plus
      `GET /markets?slug={slug}&closed=true` reliably retrieves both open and resolved windows.
    """

    def __init__(self, base_url: Optional[str] = None, pool_maxsize: int = 20) -> None:
        self.base_url = (base_url or Config.GAMMA_BASE).rstrip("/")
        self.session = requests.Session()
        adapter = HTTPAdapter(pool_connections=pool_maxsize, pool_maxsize=pool_maxsize)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
        self._active_cache: list[tuple[int, dict[str, Any]]] = []
        self._active_cache_ts: float = 0.0
        self._active_cache_window_end: int = 0

    def _get(
        self,
        path: str,
        params: Optional[dict[str, Any]] = None,
        retries: int = 3,
        allow_404: bool = False,
    ) -> Any:
        url = f"{self.base_url}{path}"
        for attempt in range(retries):
            try:
                r = self.session.get(url, params=params, timeout=Config.REQUEST_TIMEOUT)
                if allow_404 and r.status_code == 404:
                    return None
                if r.status_code == 429:
                    wait = float(r.headers.get("Retry-After", 1.5 * (attempt + 1)))
                    time.sleep(min(wait, 15.0))
                    continue
                r.raise_for_status()
                return r.json()
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else None
                if code == 404 or attempt + 1 >= retries:
                    return None
                time.sleep(0.8 * (attempt + 1))
            except requests.RequestException:
                if attempt + 1 >= retries:
                    return None
                time.sleep(1.2 ** attempt)
        return None

    def get_market_by_slug(self, slug: str, *, include_closed: bool = True) -> Optional[dict[str, Any]]:
        """Fetch a single market by exact slug across open AND closed states."""
        # 1. Direct path endpoint `/markets/slug/{slug}` returns both active & resolved markets
        direct = self._get(f"/markets/slug/{slug}", retries=2, allow_404=True)
        if isinstance(direct, dict) and (direct.get("conditionId") or direct.get("id")):
            return direct

        # 2. Event path endpoint `/events/slug/{slug}` (extracts nested `markets[0]`)
        ev = self._get(f"/events/slug/{slug}", retries=2, allow_404=True)
        if isinstance(ev, dict):
            mkts = ev.get("markets")
            if isinstance(mkts, list) and mkts and isinstance(mkts[0], dict):
                return mkts[0]

        # 3. Query-param `/markets?slug=...` (explicitly checking both open and closed=true)
        states = ("false", "true") if include_closed else ("false",)
        for closed_flag in states:
            data = self._get("/markets", params={"slug": slug, "closed": closed_flag}, retries=2, allow_404=True)
            if not data:
                continue
            batch = data if isinstance(data, list) else data.get("data", [])
            for raw in batch:
                if isinstance(raw, dict) and str(raw.get("slug") or "") == slug:
                    return raw
            if batch and isinstance(batch[0], dict):
                return batch[0]
        return None

    def get_active_btc_5m_markets(
        self,
        *,
        cache_ttl_sec: float = 20.0,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Discover currently open + upcoming BTC 5m markets via deterministic UTC 300s slugs.
        Caches discovered open markets for `cache_ttl_sec` (auto-invalidating on 5m window
        rollovers) so hot-window order-book evaluations run in 0ms without Gamma HTTP lag.
        """
        now_f = time.time()
        now_ts = int(now_f)
        current_end = utc_5m_window_end_ts(now_ts)

        if (
            not force_refresh
            and cache_ttl_sec > 0
            and self._active_cache
            and current_end == self._active_cache_window_end
            and (now_f - self._active_cache_ts) < cache_ttl_sec
        ):
            still_open = [m for (end_ts, m) in self._active_cache if end_ts > now_ts]
            if still_open:
                return still_open

        dedup: dict[str, tuple[int, dict[str, Any]]] = {}
        for i in range(-1, 5):
            boundary_ts = current_end + i * Config.BTC_5M_WINDOW_SEC
            slug = f"{Config.MARKET_SLUG_PREFIX}-{boundary_ts}"
            m = self.get_market_by_slug(slug, include_closed=False)
            if not isinstance(m, dict):
                continue
            if not str(m.get("slug", "")).startswith(Config.MARKET_SLUG_PREFIX):
                continue
            try:
                end_raw = m.get("endDate") or m.get("endDateIso")
                market_end_ts = int(parse_iso(str(end_raw)).timestamp()) if end_raw else (boundary_ts + 300)
            except Exception:
                market_end_ts = boundary_ts + 300
            if m.get("closed") or market_end_ts <= now_ts:
                continue
            key = str(m.get("id") or m.get("conditionId") or m.get("slug") or "")
            if key:
                dedup[key] = (market_end_ts, m)
            time.sleep(0.02)

        self._active_cache = list(dedup.values())
        self._active_cache_ts = time.time()
        self._active_cache_window_end = current_end
        return [m for (_, m) in self._active_cache]

    def get_closed_btc_5m_markets(
        self,
        end_after: datetime,
        end_before: datetime,
        slug_prefix: Optional[str] = None,
        max_workers: int = 12,
        show_progress: bool = True,
    ) -> list[dict[str, Any]]:
        """
        Fetch closed BTC 5m markets whose close timestamp falls in `[end_after, end_before]`.

        Uses concurrent deterministic 300-second UTC slug resolution as the primary engine
        (since Gamma `/markets` list pagination routinely drops recurring 5m micro-markets),
        plus a `/markets?closed=true` list query supplement.
        """
        prefix = slug_prefix or Config.MARKET_SLUG_PREFIX
        after_utc = end_after.astimezone(timezone.utc)
        before_utc = end_before.astimezone(timezone.utc)
        now_utc = datetime.now(timezone.utc)
        if before_utc > now_utc:
            before_utc = now_utc
        if after_utc >= before_utc:
            return []

        dedup: dict[str, dict[str, Any]] = {}

        # 1. Primary deterministic 300-second UTC slug sweep (covers both start-ts and end-ts slugs)
        if prefix == "btc-updown-5m":
            first_ts = ((int(after_utc.timestamp()) // 300) - 1) * 300
            last_ts = (int(before_utc.timestamp()) // 300) * 300
            candidate_slugs = [f"{prefix}-{ts}" for ts in range(first_ts, last_ts + 1, 300)]

            def _fetch_one(s: str) -> Optional[dict[str, Any]]:
                raw_m = self.get_market_by_slug(s, include_closed=True)
                if not raw_m:
                    return None
                return parse_gamma_btc_market(raw_m, slug_prefix=prefix)

            with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
                futures = [pool.submit(_fetch_one, s) for s in candidate_slugs]
                iterator = (
                    tqdm(as_completed(futures), total=len(futures), desc="Gamma 5m slugs", unit="slug")
                    if show_progress and len(futures) > 10
                    else as_completed(futures)
                )
                for fut in iterator:
                    parsed = fut.result()
                    if not parsed:
                        continue
                    end_t = parsed["end_time"]
                    if after_utc <= end_t <= before_utc and (parsed.get("closed") or end_t < now_utc):
                        key = parsed["condition_id"] or parsed["market_id"] or parsed["slug"]
                        dedup[key] = parsed

        # 2. Supplemental `/markets?closed=true` list query (for custom prefixes or non-epoch slugs)
        if not dedup:
            after_str = after_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            before_str = before_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            offset = 0
            limit = 500
            for _ in range(20):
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
                        if parsed and after_utc <= parsed["end_time"] <= before_utc:
                            key = parsed["condition_id"] or parsed["market_id"] or parsed["slug"]
                            dedup[key] = parsed
                if len(batch) < limit:
                    break
                offset += limit
                time.sleep(0.15)

        return sorted(dedup.values(), key=lambda m: m["end_time"])
