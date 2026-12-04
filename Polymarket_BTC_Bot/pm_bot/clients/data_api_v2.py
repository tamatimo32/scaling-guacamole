from __future__ import annotations

import time
from typing import Any, Iterator, Optional
import requests

from pm_bot.config import Config
from pm_bot.utils import normalize_epoch_sec, sf


class PolymarketDataApiV2Client:
    """
    Polymarket Data API v2 client (https://data-api.polymarket.com/v2).

    Replaces retired Data API v1 routes (/trades?offset=, /closed-positions, etc.):
    - Cursor-paginated `/v2/trades` (`{ data, pagination: { has_more, next_cursor } }`)
    - Unified `/v2/positions` (`status=OPEN|CLOSED|REDEEMABLE`, `snake_case` fields)
    - Portfolio mark-to-market `/v2/value`
    - Market open interest `/v2/oi` & top holders `/v2/holders`
    """

    def __init__(self, base_url: Optional[str] = None) -> None:
        self.base_url = (base_url or Config.DATA_API_V2_BASE).rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "User-Agent": "PolymarketBTCBot/2.0"})

    def _get(self, path: str, params: Optional[dict[str, Any]] = None, retries: int = 4) -> Optional[dict[str, Any] | list[Any]]:
        url = f"{self.base_url}{path}"
        for attempt in range(retries):
            try:
                r = self.session.get(url, params=params, timeout=Config.REQUEST_TIMEOUT)
                if r.status_code == 429:
                    retry_after = sf(r.headers.get("Retry-After"), 1.5 * (attempt + 1)) or 2.0
                    time.sleep(min(retry_after, 15.0))
                    continue
                if r.status_code == 400:
                    return None
                r.raise_for_status()
                return r.json()
            except requests.RequestException:
                if attempt + 1 >= retries:
                    return None
                time.sleep(0.6 * (2 ** attempt))
        return None

    @staticmethod
    def _unwrap_data_and_cursor(payload: Any) -> tuple[list[dict[str, Any]], Optional[str]]:
        if isinstance(payload, dict):
            rows = payload.get("data")
            rows_list = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
            pag = payload.get("pagination") or {}
            next_cursor = pag.get("next_cursor") if isinstance(pag, dict) else payload.get("next_cursor")
            has_more = pag.get("has_more", bool(next_cursor)) if isinstance(pag, dict) else bool(next_cursor)
            if not has_more or not next_cursor:
                return rows_list, None
            return rows_list, str(next_cursor)
        if isinstance(payload, list):
            return [r for r in payload if isinstance(r, dict)], None
        return [], None

    def iter_market_trades(
        self,
        condition_id: str,
        *,
        min_ts_sec: Optional[float] = None,
        taker_only: bool = True,
        page_size: int = 1000,
        max_pages: int = 25,
    ) -> Iterator[dict[str, Any]]:
        """
        Stream trades for a market (`condition`) from `/v2/trades` (newest first),
        resending stable filters with each opaque `cursor` until `next_cursor` is null
        or timestamps pass `min_ts_sec`.
        """
        if not condition_id:
            return

        cursor: Optional[str] = None
        base_params: dict[str, Any] = {
            "condition": condition_id,
            "taker_only": "true" if taker_only else "false",
        }

        for page_idx in range(max_pages):
            params = dict(base_params)
            if cursor is None:
                params["limit"] = min(max(1, page_size), 1000)
            else:
                params["cursor"] = cursor

            payload = self._get("/trades", params=params)
            if payload is None:
                break

            rows, next_cursor = self._unwrap_data_and_cursor(payload)
            if not rows:
                break

            oldest_on_page = float("inf")
            for row in rows:
                ts = normalize_epoch_sec(
                    row.get("timestamp")
                    or row.get("block_timestamp")
                    or row.get("match_time")
                    or row.get("created_at")
                )
                if ts > 0:
                    oldest_on_page = min(oldest_on_page, ts)
                if min_ts_sec is not None and ts > 0 and ts < min_ts_sec:
                    continue
                yield row

            if min_ts_sec is not None and oldest_on_page < min_ts_sec:
                break
            if not next_cursor:
                break
            cursor = next_cursor
            if page_idx > 0:
                time.sleep(0.04)

    def fetch_market_trades(
        self,
        condition_id: str,
        *,
        min_ts_sec: Optional[float] = None,
        max_ts_sec: Optional[float] = None,
        taker_only: bool = True,
        max_pages: int = 25,
    ) -> list[dict[str, Any]]:
        """Return trades sorted chronologically (oldest -> newest) for clean tick replay."""
        out: list[dict[str, Any]] = []
        for row in self.iter_market_trades(
            condition_id,
            min_ts_sec=min_ts_sec,
            taker_only=taker_only,
            max_pages=max_pages,
        ):
            ts = normalize_epoch_sec(
                row.get("timestamp")
                or row.get("block_timestamp")
                or row.get("match_time")
            )
            if max_ts_sec is not None and ts > max_ts_sec:
                continue
            out.append(row)
        out.sort(
            key=lambda r: normalize_epoch_sec(
                r.get("timestamp") or r.get("block_timestamp") or r.get("match_time")
            )
        )
        return out

    def fetch_positions(
        self,
        user_address: str,
        *,
        status: str = "OPEN",
        condition_id: Optional[str] = None,
        max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        if not user_address:
            return []
        out: list[dict[str, Any]] = []
        cursor: Optional[str] = None
        base_params: dict[str, Any] = {
            "user": user_address,
            "status": status.upper(),
        }
        if condition_id:
            base_params["condition"] = condition_id

        for _ in range(max_pages):
            params = dict(base_params)
            if cursor is None:
                params["limit"] = 200
            else:
                params["cursor"] = cursor
            payload = self._get("/positions", params=params)
            if payload is None:
                break
            rows, next_cursor = self._unwrap_data_and_cursor(payload)
            out.extend(rows)
            if not next_cursor:
                break
            cursor = next_cursor
        return out

    def fetch_redeemable_positions(self, user_address: str) -> list[tuple[str, str]]:
        """Return deduplicated `(condition_id, label)` pairs ready for CTF redemption."""
        rows = self.fetch_positions(user_address, status="REDEEMABLE")
        seen: set[str] = set()
        out: list[tuple[str, str]] = []
        for row in rows:
            cid = str(row.get("condition_id") or row.get("conditionId") or "").strip()
            if not cid or cid.lower() in seen:
                continue
            seen.add(cid.lower())
            label = str(row.get("slug") or row.get("event_slug") or row.get("title") or cid[:16])
            out.append((cid, label[:120]))
        return out

    def fetch_closed_realized_pnl(
        self,
        user_address: str,
        condition_id: str,
        token_id: str,
    ) -> Optional[float]:
        rows = self.fetch_positions(user_address, status="CLOSED", condition_id=condition_id, max_pages=2)
        want_cid = condition_id.strip().lower()
        want_tid = str(token_id).strip()
        matches = [
            r for r in rows
            if str(r.get("condition_id") or r.get("conditionId") or "").strip().lower() == want_cid
        ]
        if not matches:
            return None
        chosen = next(
            (
                r for r in matches
                if str(r.get("token_id") or r.get("asset") or r.get("asset_id") or "") == want_tid
            ),
            matches[0] if len(matches) == 1 else None,
        )
        if not chosen:
            return None
        for key in ("realized_pnl", "realizedPnl", "cash_pnl", "cashPnl"):
            val = sf(chosen.get(key))
            if val is not None:
                return val
        return None

    def fetch_portfolio_value_usdc(self, user_address: str) -> Optional[float]:
        if not user_address:
            return None
        payload = self._get("/value", params={"user": user_address})
        if payload is None:
            return None
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if isinstance(rows, dict):
            return sf(rows.get("value"), 0.0)
        if not isinstance(rows, list):
            return None
        total = 0.0
        found = False
        for row in rows:
            if isinstance(row, dict):
                v = sf(row.get("value"))
                if v is not None:
                    total += v
                    found = True
        return total if found else 0.0

    def fetch_open_interest(self, condition_ids: list[str]) -> dict[str, float]:
        if not condition_ids:
            return {}
        joined = ",".join(condition_ids[:20])
        payload = self._get("/oi", params={"condition": joined})
        rows = payload.get("data") if isinstance(payload, dict) else payload
        out: dict[str, float] = {}
        if isinstance(rows, list):
            for r in rows:
                if isinstance(r, dict):
                    cid = str(r.get("condition_id") or r.get("conditionId") or "")
                    val = sf(r.get("value"))
                    if cid and val is not None:
                        out[cid] = val
        return out
