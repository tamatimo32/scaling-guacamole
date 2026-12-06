from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Optional
import websocket

try:
    from websocket import WebSocketTimeoutException
except ImportError:
    WebSocketTimeoutException = getattr(websocket, "WebSocketTimeoutException", TimeoutError)

from pm_bot.config import Config
from pm_bot.models import LiveBook, PendingOrder
from pm_bot.utils import audit, normalize_epoch_sec, sf


def _level_price(level: Any) -> Optional[float]:
    if isinstance(level, dict):
        return sf(level.get("price") or level.get("p"))
    if isinstance(level, (list, tuple)) and level:
        return sf(level[0])
    return sf(getattr(level, "price", None))


def _level_size(level: Any) -> float:
    if isinstance(level, dict):
        return sf(level.get("size") or level.get("s"), 0.0) or 0.0
    if isinstance(level, (list, tuple)) and len(level) >= 2:
        return sf(level[1], 0.0) or 0.0
    return sf(getattr(level, "size", None), 0.0) or 0.0


def best_bid_and_size(levels: list[Any]) -> tuple[Optional[float], Optional[float]]:
    prices = [p for p in (_level_price(x) for x in levels) if p is not None]
    if not prices:
        return None, None
    best = max(prices)
    total_sz = sum(_level_size(x) for x in levels if _level_price(x) is not None and abs(_level_price(x) - best) < 1e-9)
    return best, total_sz


def best_ask_and_size(levels: list[Any]) -> tuple[Optional[float], Optional[float]]:
    prices = [p for p in (_level_price(x) for x in levels) if p is not None]
    if not prices:
        return None, None
    best = min(prices)
    total_sz = sum(_level_size(x) for x in levels if _level_price(x) is not None and abs(_level_price(x) - best) < 1e-9)
    return best, total_sz


def sweep_asks_for_usdc(
    levels: list[Any],
    usdc_budget: float,
    worst_price: float,
) -> tuple[float, float, float, float]:
    """
    Walk L2 ask levels in ascending price order up to `worst_price` to fill `usdc_budget`
    (exact Polymarket CLOB FOK/FAK market-buy matching semantics).
    Returns `(filled_shares, filled_usdc, avg_fill_price, total_avail_usdc_to_limit)`.
    """
    parsed: list[tuple[float, float]] = []
    for lv in levels or []:
        px = _level_price(lv)
        sz = _level_size(lv)
        if px is not None and px > 0.0 and sz > 0.0 and px <= worst_price + 1e-9:
            parsed.append((px, sz))
    if not parsed:
        return 0.0, 0.0, 0.0, 0.0

    parsed.sort(key=lambda item: item[0])
    total_avail_usdc = sum(px * sz for px, sz in parsed)
    rem_usdc = max(0.0, float(usdc_budget))
    filled_sh = 0.0
    spent_usdc = 0.0
    for px, sz in parsed:
        if rem_usdc <= 1e-9:
            break
        lvl_usdc = px * sz
        take_usdc = min(rem_usdc, lvl_usdc)
        filled_sh += take_usdc / px
        spent_usdc += take_usdc
        rem_usdc -= take_usdc

    avg_px = (spent_usdc / filled_sh) if filled_sh > 0.0 else 0.0
    return filled_sh, spent_usdc, avg_px, total_avail_usdc


class MarketWsClient:
    """
    Polymarket CLOB Market WebSocket (`wss://ws-subscriptions-clob.polymarket.com/ws/market`).
    Maintains real-time top-of-book, sizes, micro-price, and decaying Order Flow Imbalance (OFI).
    """

    def __init__(self, on_book_callback: Optional[Callable[[LiveBook], None]] = None) -> None:
        self.ws: Any = None
        self.ws_thread: Optional[threading.Thread] = None
        self.heartbeat_thread: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        self.ws_lock = threading.Lock()

        self.subscribed_token_ids: set[str] = set()
        self.books: dict[str, LiveBook] = {}
        self.last_msg_ts: float = 0.0
        self.last_book_ts: float = 0.0
        self.last_stale_action_ts: float = 0.0
        self.last_reconnect_ts: float = 0.0
        self.stale_resubscribe_count: int = 0
        self._clock_offset_sec: Optional[float] = None
        self.on_book_callback = on_book_callback

    def start(self) -> None:
        self.ws_thread = threading.Thread(target=self._run_ws, daemon=True)
        self.ws_thread.start()
        self.heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self.heartbeat_thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass

    def get_live_book(self, token_id: str) -> Optional[LiveBook]:
        with self.ws_lock:
            b = self.books.get(str(token_id))
            if b is None:
                return None
            return LiveBook(
                token_id=b.token_id,
                best_bid=b.best_bid,
                best_ask=b.best_ask,
                best_bid_size=b.best_bid_size,
                best_ask_size=b.best_ask_size,
                tick_size=b.tick_size,
                last_update_ts=b.last_update_ts,
                source_event=b.source_event,
                ofi_accum=b.ofi_accum,
                prev_bid=b.prev_bid,
                prev_ask=b.prev_ask,
                prev_bid_size=b.prev_bid_size,
                prev_ask_size=b.prev_ask_size,
            )

    def ensure_assets_subscribed(self, token_ids: list[str]) -> bool:
        """
        Ensure `token_ids` are subscribed on the Market WebSocket.
        Returns `True` only when newly-discovered token IDs were added/sent.
        Uses `"operation": "subscribe"` when sending dynamically over an already-open socket.
        """
        wanted = {str(t) for t in token_ids if t}
        if not wanted:
            return False
        with self.ws_lock:
            if self.ws is None:
                before = len(self.subscribed_token_ids)
                self.subscribed_token_ids |= wanted
                return len(self.subscribed_token_ids) > before
            missing = sorted(wanted - self.subscribed_token_ids)
            if not missing:
                return False
            payload = {
                "assets_ids": missing,
                "operation": "subscribe",
                "custom_feature_enabled": True,
            }
            try:
                self.ws.send(json.dumps(payload))
                self.subscribed_token_ids |= set(missing)
                audit("market_ws_subscribe", token_ids=missing)
                return True
            except Exception as e:
                audit("market_ws_subscribe_error", token_ids=missing, error=str(e))
                return False

    def prune_stale_tokens(self, keep_token_ids: set[str], max_cached_tokens: int = 6) -> None:
        """Bound memory, unsubscribe expired tokens on the live WS, and keep reconnect payloads compact."""
        with self.ws_lock:
            if len(self.subscribed_token_ids) <= max_cached_tokens:
                return
            keep = {str(t) for t in keep_token_ids if t}
            stale = sorted(self.subscribed_token_ids - keep)
            if not stale:
                return
            for tid in stale:
                self.books.pop(tid, None)
            self.subscribed_token_ids &= keep
            if self.ws is not None:
                try:
                    self.ws.send(
                        json.dumps(
                            {
                                "assets_ids": stale,
                                "operation": "unsubscribe",
                            }
                        )
                    )
                except Exception:
                    pass

    def force_reconnect(self, reason: str = "manual", min_interval_sec: float = 20.0) -> bool:
        """Close the active socket (throttled) so `_run_ws` immediately opens a fresh initial handshake."""
        now_ts = time.time()
        with self.ws_lock:
            if (now_ts - self.last_reconnect_ts) < min_interval_sec:
                return False
            self.last_reconnect_ts = now_ts
            sock = self.ws
            self.ws = None
        if sock is not None:
            audit("market_ws_force_reconnect", reason=reason)
            try:
                sock.close()
            except Exception:
                pass
            return True
        return False

    def _initial_payload(self) -> dict[str, Any]:
        return {
            "assets_ids": sorted(self.subscribed_token_ids),
            "type": "market",
            "custom_feature_enabled": True,
        }

    def _run_ws(self) -> None:
        attempt = 0
        while not self.stop_event.is_set():
            try:
                payload = self._initial_payload()
                if not payload["assets_ids"]:
                    time.sleep(0.5)
                    continue
                with self.ws_lock:
                    self.ws = websocket.create_connection(
                        Config.WS_URL_MARKET, timeout=Config.WS_RECV_TIMEOUT_SEC
                    )
                    self.ws.settimeout(Config.WS_RECV_TIMEOUT_SEC)
                    self.ws.send(json.dumps(payload))
                attempt = 0
                self.last_msg_ts = time.time()
                self.last_book_ts = 0.0
                self.stale_resubscribe_count = 0
                self._clock_offset_sec = None
                audit("market_ws_connected", token_ids=payload["assets_ids"])

                while not self.stop_event.is_set():
                    sock = self.ws
                    if sock is None:
                        break
                    try:
                        raw = sock.recv()
                    except WebSocketTimeoutException:
                        self._watchdog_recover_if_stale()
                        continue
                    self.last_msg_ts = time.time()
                    if raw == "PONG":
                        # Check book staleness on every PONG too (otherwise 10s PING/PONG prevents recv timeout!)
                        self._watchdog_recover_if_stale()
                        continue
                    if raw == "PING":
                        with self.ws_lock:
                            if self.ws:
                                self.ws.send("PONG")
                        self._watchdog_recover_if_stale()
                        continue
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    self._handle_msg(msg)
            except Exception as e:
                with self.ws_lock:
                    try:
                        if self.ws:
                            self.ws.close()
                    except Exception:
                        pass
                    self.ws = None
                attempt += 1
                delay = min(Config.WS_RECONNECT_INITIAL_SEC * (2 ** min(attempt - 1, 5)), Config.WS_RECONNECT_MAX_SEC)
                audit("market_ws_error", error=str(e), delay_sec=delay)
                time.sleep(delay)

    def _heartbeat_loop(self) -> None:
        while not self.stop_event.is_set():
            time.sleep(Config.WS_PING_INTERVAL_SEC)
            try:
                with self.ws_lock:
                    if self.ws:
                        self.ws.send("PING")
            except Exception:
                pass

    def _watchdog_recover_if_stale(self) -> None:
        if not self.subscribed_token_ids:
            return
        now_ts = time.time()
        anchor = self.last_book_ts if self.last_book_ts > 0 else self.last_msg_ts
        if anchor <= 0 or (now_ts - anchor) < Config.MARKET_WS_STALE_BOOK_SEC:
            return
        if (now_ts - self.last_stale_action_ts) < Config.MARKET_WS_STALE_RESUBSCRIBE_SEC:
            return
        self.last_stale_action_ts = now_ts
        self.stale_resubscribe_count += 1
        if self.stale_resubscribe_count >= Config.MARKET_WS_MAX_STALE_RESUBS:
            raise RuntimeError("Market WS stale watchdog triggered reconnect")
        with self.ws_lock:
            if self.ws:
                self.ws.send(
                    json.dumps(
                        {
                            "assets_ids": sorted(self.subscribed_token_ids),
                            "operation": "subscribe",
                            "custom_feature_enabled": True,
                        }
                    )
                )

    @staticmethod
    def _extract_targets(ev: dict[str, Any]) -> list[str]:
        out: list[str] = []
        for k in ("asset_id", "assetId", "token_id", "tokenId"):
            v = ev.get(k)
            if v:
                out.append(str(v))
        aids = ev.get("assets_ids")
        if isinstance(aids, list):
            out.extend(str(x) for x in aids if x is not None)
        return list(dict.fromkeys(out))

    def sync_from_rest_book(self, rb: Optional[LiveBook]) -> None:
        """Write a fresh REST L2 snapshot back into the WS cache (preserving rolling OFI)."""
        if rb is None or not rb.token_id:
            return
        tid = str(rb.token_id)
        with self.ws_lock:
            cur = self.books.get(tid)
            ofi_keep = cur.ofi_accum if cur is not None else rb.ofi_accum
            self.books[tid] = LiveBook(
                token_id=tid,
                best_bid=rb.best_bid,
                best_ask=rb.best_ask,
                best_bid_size=rb.best_bid_size,
                best_ask_size=rb.best_ask_size,
                tick_size=rb.tick_size or (cur.tick_size if cur is not None else 0.01),
                last_update_ts=rb.last_update_ts or time.time(),
                source_event=rb.source_event or "rest_fallback",
                ofi_accum=ofi_keep,
                prev_bid=rb.best_bid,
                prev_ask=rb.best_ask,
                prev_bid_size=rb.best_bid_size,
                prev_ask_size=rb.best_ask_size,
            )

    def _upsert_book(
        self,
        token_id: str,
        best_bid: Any,
        best_ask: Any,
        tick_size: Any,
        event_type: str,
        event_ts: Any = None,
        best_bid_size: Optional[float] = None,
        best_ask_size: Optional[float] = None,
        *,
        bid_present: Optional[bool] = None,
        ask_present: Optional[bool] = None,
    ) -> None:
        tid = str(token_id)
        snap: Optional[LiveBook] = None
        trigger_lag_reconnect: str = ""
        has_bid_key = (best_bid is not None) if bid_present is None else bid_present
        has_ask_key = (best_ask is not None) if ask_present is None else ask_present
        has_quote_update = has_bid_key or has_ask_key or (event_type == "book")
        with self.ws_lock:
            now_wall = time.time()
            if has_quote_update:
                ev_sec = normalize_epoch_sec(event_ts)
                excess_lag = 0.0
                if ev_sec > 0.0 and abs(now_wall - ev_sec) <= 300.0:
                    raw_diff = now_wall - ev_sec
                    if self._clock_offset_sec is None or raw_diff < self._clock_offset_sec:
                        self._clock_offset_sec = raw_diff
                    else:
                        self._clock_offset_sec = 0.995 * self._clock_offset_sec + 0.005 * raw_diff
                    excess_lag = max(0.0, raw_diff - self._clock_offset_sec)
                max_excess = float(getattr(Config, "WS_MAX_EXCESS_EVENT_LAG_SEC", 1.0))
                if excess_lag > max_excess:
                    # Drop buffered/stalled server quote so it never overwrites a fresher book,
                    # and trigger a fresh WS handshake outside `ws_lock`!
                    existing = self.books.get(tid)
                    if existing is not None and existing.source_event != "rest_fallback":
                        existing.last_update_ts = min(existing.last_update_ts, now_wall - excess_lag)
                    trigger_lag_reconnect = f"ws_server_lag:{excess_lag:.2f}s"

            if not trigger_lag_reconnect:
                book = self.books.get(tid)
                if book is None:
                    book = LiveBook(token_id=tid)
                    self.books[tid] = book

                if event_type == "book":
                    # Full L2 snapshot: empty side genuinely means None (do not carry over stale quote)
                    parsed_bid = sf(best_bid)
                    parsed_ask = sf(best_ask)
                    new_bid = parsed_bid if (parsed_bid is not None and parsed_bid > 0.0) else None
                    new_ask = parsed_ask if (parsed_ask is not None and parsed_ask > 0.0) else None
                    new_bid_sz = best_bid_size if new_bid is not None else None
                    new_ask_sz = best_ask_size if new_ask is not None else None
                else:
                    parsed_bid = sf(best_bid)
                    parsed_ask = sf(best_ask)
                    if has_bid_key:
                        new_bid = parsed_bid if (parsed_bid is not None and parsed_bid > 0.0) else None
                    else:
                        new_bid = book.best_bid
                    if has_ask_key:
                        new_ask = parsed_ask if (parsed_ask is not None and parsed_ask > 0.0) else None
                    else:
                        new_ask = book.best_ask

                    # Crossed-book invalidation on one-sided deltas:
                    # if a fresh bid swept at/above the cached ask, the old ask was lifted and is no longer resting!
                    if has_bid_key and not has_ask_key and new_bid is not None and new_ask is not None and new_bid >= new_ask - 1e-9:
                        new_ask = None
                    elif has_ask_key and not has_bid_key and new_ask is not None and new_bid is not None and new_ask <= new_bid + 1e-9:
                        new_bid = None
                    elif new_bid is not None and new_ask is not None and new_ask < new_bid - 1e-9:
                        # Both present yet crossed -> invalidate stale side
                        new_bid = None
                        new_ask = None

                    # Only carry over top-of-book size across delta events when the quote stayed on the SAME price level;
                    # if best_bid/best_ask moved to a new price without explicit size, clear stale size from the old level.
                    if new_bid is None:
                        new_bid_sz = None
                    elif best_bid_size is not None:
                        new_bid_sz = best_bid_size
                    elif book.best_bid is not None and abs(new_bid - book.best_bid) < 1e-9:
                        new_bid_sz = book.best_bid_size
                    else:
                        new_bid_sz = None

                    if new_ask is None:
                        new_ask_sz = None
                    elif best_ask_size is not None:
                        new_ask_sz = best_ask_size
                    elif book.best_ask is not None and abs(new_ask - book.best_ask) < 1e-9:
                        new_ask_sz = book.best_ask_size
                    else:
                        new_ask_sz = None

                # Cont, Stoikov & Talreja Level-1 Order Flow Imbalance (OFI) step with decay
                ofi_delta = 0.0
                if book.prev_bid is not None and new_bid is not None and new_bid_sz is not None and book.prev_bid_size is not None:
                    if new_bid > book.prev_bid:
                        ofi_delta += new_bid_sz
                    elif new_bid == book.prev_bid:
                        ofi_delta += new_bid_sz - book.prev_bid_size
                    else:
                        ofi_delta -= book.prev_bid_size
                if book.prev_ask is not None and new_ask is not None and new_ask_sz is not None and book.prev_ask_size is not None:
                    if new_ask < book.prev_ask:
                        ofi_delta -= new_ask_sz
                    elif new_ask == book.prev_ask:
                        ofi_delta -= (new_ask_sz - book.prev_ask_size)
                    else:
                        ofi_delta += book.prev_ask_size

                book.ofi_accum = 0.90 * book.ofi_accum + ofi_delta
                book.prev_bid = new_bid
                book.prev_ask = new_ask
                book.prev_bid_size = new_bid_sz
                book.prev_ask_size = new_ask_sz

                book.best_bid = new_bid
                book.best_ask = new_ask
                book.best_bid_size = new_bid_sz
                book.best_ask_size = new_ask_sz
                book.tick_size = sf(tick_size, book.tick_size) or 0.01
                # Only mark the book fresh when an actual quote update arrived (`book`, `price_change`, `best_bid_ask`);
                # metadata-only frames (`tick_size_change`) must never refresh `last_update_ts` or disguise `rest_fallback`.
                if has_quote_update:
                    book.last_update_ts = now_wall
                    book.source_event = event_type
                    self.last_book_ts = now_wall
                    self.stale_resubscribe_count = 0

                if self.on_book_callback is not None:
                    snap = LiveBook(
                        token_id=book.token_id,
                        best_bid=book.best_bid,
                        best_ask=book.best_ask,
                        best_bid_size=book.best_bid_size,
                        best_ask_size=book.best_ask_size,
                        tick_size=book.tick_size,
                        last_update_ts=book.last_update_ts,
                        source_event=book.source_event,
                        ofi_accum=book.ofi_accum,
                    )

        if trigger_lag_reconnect:
            self.force_reconnect(reason=trigger_lag_reconnect)
            return

        if snap is not None and self.on_book_callback is not None:
            try:
                self.on_book_callback(snap)
            except Exception:
                pass

    def _handle_msg(self, msg: Any) -> None:
        events = msg if isinstance(msg, list) else (msg.get("data") if isinstance(msg, dict) and isinstance(msg.get("data"), list) else [msg])
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_type = str(ev.get("event_type") or ev.get("type") or "").lower()
            if ev_type == "book":
                targets = self._extract_targets(ev)
                bb, bsz = best_bid_and_size(ev.get("bids") or [])
                ba, asz = best_ask_and_size(ev.get("asks") or [])
                for tid in targets:
                    self._upsert_book(
                        tid, bb, ba, ev.get("tick_size"), "book",
                        ev.get("timestamp") or ev.get("ts"), bsz, asz,
                        bid_present=True, ask_present=True,
                    )
            elif ev_type == "price_change" or isinstance(ev.get("price_changes") or ev.get("changes"), list):
                fallback_targets = self._extract_targets(ev)
                ev_ts = ev.get("timestamp") or ev.get("ts")
                for pc in (ev.get("price_changes") or ev.get("changes") or []):
                    if not isinstance(pc, dict):
                        continue
                    has_b = "best_bid" in pc
                    has_a = "best_ask" in pc
                    if not has_b and not has_a:
                        continue
                    pc_targets = self._extract_targets(pc) or fallback_targets
                    pc_bid = pc.get("best_bid")
                    pc_ask = pc.get("best_ask")
                    pc_side = str(pc.get("side") or "").upper()
                    pc_px = sf(pc.get("price"))
                    pc_sz = sf(pc.get("size"))
                    pc_bid_sz = pc_sz if (pc_side == "BUY" and pc_px is not None and sf(pc_bid) == pc_px and (pc_sz or 0) > 0) else None
                    pc_ask_sz = pc_sz if (pc_side == "SELL" and pc_px is not None and sf(pc_ask) == pc_px and (pc_sz or 0) > 0) else None
                    for tid in pc_targets:
                        self._upsert_book(
                            tid,
                            pc_bid,
                            pc_ask,
                            pc.get("tick_size") or ev.get("tick_size"),
                            "price_change",
                            pc.get("timestamp") or ev_ts,
                            best_bid_size=pc_bid_sz,
                            best_ask_size=pc_ask_sz,
                            bid_present=has_b,
                            ask_present=has_a,
                        )
            elif ev_type in {"best_bid_ask", "tick_size_change"} or ("best_bid" in ev or "best_ask" in ev):
                targets = self._extract_targets(ev)
                has_b = "best_bid" in ev
                has_a = "best_ask" in ev
                for tid in targets:
                    self._upsert_book(
                        tid,
                        ev.get("best_bid"),
                        ev.get("best_ask"),
                        ev.get("tick_size") or ev.get("new_tick_size"),
                        ev_type or "best_bid_ask",
                        ev.get("timestamp") or ev.get("ts"),
                        bid_present=has_b,
                        ask_present=has_a,
                    )


class UserChannelReconciler:
    """
    Polymarket CLOB User WebSocket (`wss://ws-subscriptions-clob.polymarket.com/ws/user`).
    Tracks exact live order fills & cancellations in real time. No-op when `DRY_RUN=True` or unauthenticated.
    """

    def __init__(
        self,
        creds: Optional[dict[str, Any]],
        get_pending_fn: Callable[[], Optional[PendingOrder]],
        set_pending_fn: Callable[[Optional[PendingOrder]], None],
        get_active_condition_fn: Callable[[], Optional[str]],
    ) -> None:
        self.creds = creds or {}
        self.get_pending = get_pending_fn
        self.set_pending = set_pending_fn
        self.get_active_condition = get_active_condition_fn

        self.ws: Any = None
        self.ws_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.subscribed_markets: set[str] = set()
        self.ws_thread: Optional[threading.Thread] = None
        self.heartbeat_thread: Optional[threading.Thread] = None

    @property
    def enabled(self) -> bool:
        return bool(not Config.DRY_RUN and (self.creds.get("api_key") or self.creds.get("apiKey")))

    def start(self) -> None:
        if not self.enabled:
            return
        self.ws_thread = threading.Thread(target=self._run_ws, daemon=True)
        self.ws_thread.start()
        self.heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self.heartbeat_thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass

    def ensure_market_subscription(self, condition_id: str) -> None:
        if not self.enabled or not condition_id:
            return
        with self.ws_lock:
            if not self.ws or condition_id in self.subscribed_markets:
                return
            try:
                self.ws.send(json.dumps({"markets": [condition_id], "operation": "subscribe"}))
                self.subscribed_markets.add(condition_id)
            except Exception as e:
                audit("user_ws_subscribe_error", error=str(e))

    def _run_ws(self) -> None:
        attempt = 0
        while not self.stop_event.is_set():
            try:
                markets = set()
                po = self.get_pending()
                if po and po.condition_id:
                    markets.add(po.condition_id)
                ac = self.get_active_condition()
                if ac:
                    markets.add(ac)
                if not markets:
                    time.sleep(0.5)
                    continue

                sub = {
                    "auth": {
                        "apiKey": self.creds.get("api_key") or self.creds.get("apiKey"),
                        "secret": self.creds.get("secret"),
                        "passphrase": self.creds.get("passphrase"),
                    },
                    "markets": sorted(markets),
                    "type": "user",
                }
                with self.ws_lock:
                    self.ws = websocket.create_connection(Config.WS_URL_USER, timeout=Config.WS_RECV_TIMEOUT_SEC)
                    self.ws.settimeout(Config.WS_RECV_TIMEOUT_SEC)
                    self.ws.send(json.dumps(sub))
                    self.subscribed_markets = set(markets)
                attempt = 0

                while not self.stop_event.is_set():
                    try:
                        raw = self.ws.recv()
                    except WebSocketTimeoutException:
                        continue
                    if raw == "PONG":
                        continue
                    if raw == "PING":
                        with self.ws_lock:
                            if self.ws:
                                self.ws.send("PONG")
                        continue
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    self._handle_msg(msg)
            except Exception as e:
                with self.ws_lock:
                    try:
                        if self.ws:
                            self.ws.close()
                    except Exception:
                        pass
                    self.ws = None
                attempt += 1
                time.sleep(min(Config.WS_RECONNECT_INITIAL_SEC * (2 ** min(attempt - 1, 5)), Config.WS_RECONNECT_MAX_SEC))
                audit("user_ws_error", error=str(e))

    def _heartbeat_loop(self) -> None:
        while not self.stop_event.is_set():
            time.sleep(Config.WS_PING_INTERVAL_SEC)
            with self.ws_lock:
                if self.ws:
                    try:
                        self.ws.send("PING")
                    except Exception:
                        pass

    def _handle_msg(self, msg: Any) -> None:
        events = msg if isinstance(msg, list) else (msg.get("data") if isinstance(msg, dict) and isinstance(msg.get("data"), list) else [msg])
        for ev in events:
            if not isinstance(ev, dict):
                continue
            po = self.get_pending()
            if not po:
                continue
            oid = ev.get("order_id") or ev.get("orderID") or ev.get("id") or ev.get("orderId")
            if oid and po.order_id and str(oid) != str(po.order_id):
                continue

            ev_type = str(ev.get("type") or ev.get("event_type") or "").lower()
            ev_name = str(ev.get("event") or ev.get("status") or ev.get("state") or "").lower()
            price = sf(ev.get("price") or ev.get("match_price") or ev.get("avgPrice"))
            size = sf(ev.get("size") or ev.get("matched_size") or ev.get("size_matched") or ev.get("shares"), 0.0) or 0.0
            usdc_raw = sf(ev.get("usdc") or ev.get("notional") or ev.get("quote_amount") or ev.get("cost"))
            usdc = (usdc_raw / 1_000_000.0 if (usdc_raw and usdc_raw > 10_000) else usdc_raw) if usdc_raw is not None else None

            if ev_type in {"order", "cancellation"} or ev_name in {"canceled", "cancelled", "failed", "rejected", "confirmed", "filled", "completed"}:
                po.status = ev_name or ev_type or po.status
                if ev_name in {"canceled", "cancelled", "failed", "rejected"} or ev_type == "cancellation":
                    po.final = True
                    po.success = False
                    self.set_pending(po)
                elif ev_name in {"confirmed", "filled", "complete", "completed"}:
                    po.final = True
                    po.success = True
                    if price is not None:
                        po.avg_price = price
                    if size > 0:
                        po.matched_shares = size
                    if usdc is not None:
                        po.matched_usdc = usdc
                    self.set_pending(po)

            if ev_type == "trade" or ev_name in {"matched", "mined", "confirmed"}:
                if size > 0:
                    prior_sh = max(po.matched_shares, 0.0)
                    po.matched_shares += size
                    if price is not None:
                        prior_avg = po.avg_price if po.avg_price is not None else price
                        po.avg_price = (prior_avg * prior_sh + price * size) / po.matched_shares
                if usdc is not None:
                    po.matched_usdc += usdc
                if ev_name == "confirmed":
                    po.final = True
                    po.success = True
                self.set_pending(po)
