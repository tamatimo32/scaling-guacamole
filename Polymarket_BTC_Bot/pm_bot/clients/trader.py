from __future__ import annotations

from enum import Enum
import os
import threading
import time
from typing import Any, Optional, cast
import requests

try:
    from polymarket import BuilderApiKey, PublicClient, RelayerApiKey, SecureClient

    _HAS_UNIFIED_SDK = True
except ImportError:
    BuilderApiKey = None  # type: ignore[assignment]
    PublicClient = None  # type: ignore[assignment]
    RelayerApiKey = None  # type: ignore[assignment]
    SecureClient = None  # type: ignore[assignment]
    _HAS_UNIFIED_SDK = False

try:
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import MarketOrderArgs, OpenOrderParams, OrderType as _ClobOrderType
    from py_clob_client.order_builder.constants import BUY, SELL

    _HAS_LEGACY_CLOB = True
except ImportError:
    ClobClient = None  # type: ignore[assignment]
    MarketOrderArgs = None  # type: ignore[assignment]
    OpenOrderParams = None  # type: ignore[assignment]
    _ClobOrderType = None  # type: ignore[assignment]
    BUY = "BUY"
    SELL = "SELL"
    _HAS_LEGACY_CLOB = False

try:
    from py_clob_client.clob_types import AssetType, BalanceAllowanceParams, TradeParams
except ImportError:
    AssetType = None  # type: ignore[assignment]
    BalanceAllowanceParams = None  # type: ignore[assignment]
    TradeParams = None  # type: ignore[assignment]

try:
    from eth_account import Account as _EthAccount
except ImportError:
    _EthAccount = None  # type: ignore[assignment]


class _FallbackOrderType(str, Enum):
    GTC = "GTC"
    FOK = "FOK"
    GTD = "GTD"
    FAK = "FAK"


OrderType = _ClobOrderType if _ClobOrderType is not None else _FallbackOrderType

from pm_bot.clients.clob_ws import best_ask_and_size, best_bid_and_size, sweep_asks_for_usdc
from pm_bot.clients.data_api_v2 import PolymarketDataApiV2Client
from pm_bot.config import Config
from pm_bot.models import LiveBook
from pm_bot.utils import audit, log, sf

# Polymarket collateral contracts on Polygon (chain_id=137):
# - pUSD (2026 Polymarket Protocol V2 & unified CTF collateral, 6 decimals)
# - USDC.e (legacy bridged USDC, 6 decimals)
_PUSD_POLYGON = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
_USDC_E_POLYGON = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
_POLYGON_PUBLIC_RPC = "https://polygon-rpc.com"


def _first_env(*names: str) -> str:
    for n in names:
        v = os.getenv(n, "").strip()
        if v:
            return v
    return ""


def _derive_signer_address(private_key: str) -> str:
    if not private_key or _EthAccount is None:
        return ""
    try:
        return str(_EthAccount.from_key(private_key).address)
    except Exception:
        return ""


def _normalize_creds(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return {
            "api_key": raw.get("apiKey") or raw.get("api_key") or raw.get("key"),
            "secret": raw.get("secret"),
            "passphrase": raw.get("passphrase"),
        }
    return {
        "api_key": (
            getattr(raw, "api_key", None)
            or getattr(raw, "apiKey", None)
            or getattr(raw, "key", None)
        ),
        "secret": getattr(raw, "secret", None),
        "passphrase": getattr(raw, "passphrase", None),
    }


def _is_unified_client(client: Any) -> bool:
    if getattr(client, "_is_unified_polymarket_client", False):
        return True
    if _HAS_UNIFIED_SDK and PublicClient is not None and SecureClient is not None:
        return isinstance(client, (PublicClient, SecureClient))
    return False


def _is_secure_unified_client(client: Any) -> bool:
    if getattr(client, "_is_secure_polymarket_client", False):
        return True
    if _HAS_UNIFIED_SDK and SecureClient is not None:
        return isinstance(client, SecureClient)
    return False


def resolve_relayer_api_key_creds(
    *,
    private_key: str = "",
    funder_address: str = "",
    verify_remote: bool = True,
    session: Optional[requests.Session] = None,
) -> tuple[str, str]:
    """
    Resolve Polymarket 2026 Relayer API Key (`RELAYER_API_KEY` + `RELAYER_API_KEY_ADDRESS`).

    Per `GET https://relayer-v2.polymarket.com/relayer/api/keys`:
    - Requests authenticate with headers `RELAYER_API_KEY` and `RELAYER_API_KEY_ADDRESS`.
    - When `RELAYER_API_KEY_ADDRESS` is omitted in `.env`, we derive `<signer_address>` from
      `POLY_PRIVATE_KEY` and (when online) probe `/relayer/api/keys` across
      `[signer_address, funder_address]` so whichever address owns the key is auto-matched.
    """
    key = _first_env(
        Config.ENV_RELAYER_API_KEY,
        "POLYMARKET_RELAYER_API_KEY",
        "POLY_RELAYER_API_KEY",
    )
    if not key:
        return "", ""

    explicit_addr = _first_env(
        Config.ENV_RELAYER_API_KEY_ADDRESS,
        "POLYMARKET_RELAYER_API_KEY_ADDRESS",
        "POLY_RELAYER_API_KEY_ADDRESS",
    )
    if explicit_addr:
        return key, explicit_addr

    signer_addr = _derive_signer_address(private_key)
    candidates: list[str] = []
    for cand in (signer_addr, funder_address):
        if cand and cand.startswith("0x") and len(cand) == 42 and cand.lower() not in {c.lower() for c in candidates}:
            candidates.append(cand)

    if verify_remote and candidates:
        url = f"{Config.RELAYER_V2_URL}/relayer/api/keys"
        http = session or requests
        for cand in candidates:
            try:
                r = http.get(
                    url,
                    headers={
                        "RELAYER_API_KEY": key,
                        "RELAYER_API_KEY_ADDRESS": cand,
                        "Accept": "application/json",
                    },
                    timeout=4,
                )
                if r.status_code == 200:
                    body = r.json()
                    if isinstance(body, list):
                        for entry in body:
                            if isinstance(entry, dict) and str(entry.get("apiKey") or "") == key:
                                matched_addr = str(entry.get("address") or cand).strip()
                                if matched_addr.startswith("0x") and len(matched_addr) == 42:
                                    return key, matched_addr
                    return key, cand
            except Exception:
                break

    return key, (signer_addr or funder_address)


def resolve_builder_creds() -> tuple[str, str, str]:
    """Resolve 3-part Polymarket Builder API Key credentials (`BuilderApiKey`)."""
    key = _first_env(
        Config.ENV_BUILDER_KEY,
        "POLYMARKET_BUILDER_API_KEY",
        "POLY_BUILDER_API_KEY",
        "POLY_BUILDER_KEY",
        "BUILDER_API_KEY",
    )
    secret = _first_env(
        Config.ENV_BUILDER_SECRET,
        "POLYMARKET_BUILDER_SECRET",
        "POLY_BUILDER_SECRET",
        "POLY_BUILDER_API_SECRET",
        "BUILDER_API_SECRET",
    )
    passphrase = _first_env(
        Config.ENV_BUILDER_PASSPHRASE,
        "POLYMARKET_BUILDER_PASSPHRASE",
        "POLY_BUILDER_PASSPHRASE",
        "POLY_BUILDER_API_PASSPHRASE",
        "BUILDER_API_PASSPHRASE",
    )
    return key, secret, passphrase


def resolve_builder_code() -> Optional[str]:
    """
    Resolve Polymarket's 2026 order-level Builder Code (`Settings -> Builders`).
    Must be a 32-byte `0x`-prefixed hex string (66 chars). Invalid strings are ignored safely.
    """
    raw = _first_env(
        Config.ENV_BUILDER_CODE,
        "POLYMARKET_BUILDER_CODE",
        "POLY_BUILDER_CODE",
    )
    if not raw:
        return None
    if len(raw) == 66 and raw.startswith("0x"):
        try:
            int(raw[2:], 16)
            return raw
        except ValueError:
            pass
    log(
        f"Warning: Ignoring invalid BUILDER_CODE ({raw[:12]}...): expected 66-char 0x-prefixed hex code "
        "from polymarket.com -> Settings -> Builders."
    )
    return None


class _StaticRelayerKeyConfig:
    """Adapter allowing legacy `py-builder-relayer-client` to authenticate with 2026 `RELAYER_API_KEY`."""

    def __init__(self, api_key: str, address: str) -> None:
        self.api_key = api_key
        self.address = address

    def is_valid(self) -> bool:
        return bool(self.api_key and self.address)

    def generate_builder_headers(self, method: str, path: str, body: Optional[str] = None) -> dict[str, str]:
        return {
            "RELAYER_API_KEY": self.api_key,
            "RELAYER_API_KEY_ADDRESS": self.address,
        }


class Trader:
    """
    Polymarket execution client (2026 Unified `polymarket-client` SDK + legacy `py-clob-client` fallback).
    - Supports Polymarket's unified `SecureClient` (auto-detects `DEPOSIT_WALLET`, `POLY_PROXY`,
      `GNOSIS_SAFE`, and `EOA` without needing `POLY_SIGNATURE_TYPE`; supports Protocol V2 & CTF v1).
    - Supports `RELAYER_API_KEY` (`Settings -> API Keys -> Relayer API Keys`), `BuilderApiKey`
      (3-part Builder credentials), and `BUILDER_CODE` (`Settings -> Builders` order attribution).
    - In `--dry-run` (`DRY_RUN=True`), falls back cleanly to read-only `PublicClient` / `ClobClient`
      when no keys are present or offline.
    """

    def __init__(self, require_auth: Optional[bool] = None) -> None:
        must_auth = (not Config.DRY_RUN) if require_auth is None else require_auth
        private_key = _first_env(Config.ENV_PRIVATE_KEY, "POLYMARKET_PRIVATE_KEY", "SIGNER_PRIVATE_KEY")
        funder = _first_env(Config.ENV_FUNDER, "POLYMARKET_WALLET_ADDRESS", "POLYMARKET_DEPOSIT_WALLET")
        sig_type = int(os.getenv(Config.ENV_SIGNATURE_TYPE, "1").strip() or "1")

        self.authenticated = False
        self.funder = funder
        self.wallet_type: str = "UNKNOWN"
        self.sdk_backend: str = "uninitialized"
        self.relayer_auth_mode: str = "none"
        self.builder_code: Optional[str] = resolve_builder_code()
        self.creds: dict[str, Any] = {}
        self.last_rest_book: dict[str, LiveBook] = {}
        self._balance_lock = threading.Lock()
        self._cached_balance_usdc: Optional[float] = None
        self._cached_balance_ts: float = 0.0
        self._prewarm_lock = threading.Lock()
        self._prewarmed_slugs: set[str] = set()
        self._last_keepalive_ts: float = 0.0
        self._keepalive_inflight: bool = False

        # Build optional Relayer / Builder API key object for unified `SecureClient`
        relayer_key, relayer_addr = resolve_relayer_api_key_creds(
            private_key=private_key,
            funder_address=funder,
            verify_remote=bool(private_key and (must_auth or not Config.DRY_RUN)),
        )
        b_key, b_sec, b_pass = resolve_builder_creds()

        api_key_obj: Any = None
        if _HAS_UNIFIED_SDK:
            if relayer_key and relayer_addr and RelayerApiKey is not None:
                try:
                    api_key_obj = RelayerApiKey(key=relayer_key, address=relayer_addr)
                    self.relayer_auth_mode = f"relayer_api_key({relayer_addr[:8]}...)"
                except Exception as exc:
                    log(f"Warning: Invalid RELAYER_API_KEY / RELAYER_API_KEY_ADDRESS ({exc}); continuing without relayer key.")
            elif b_key and b_sec and b_pass and BuilderApiKey is not None:
                try:
                    api_key_obj = BuilderApiKey(key=b_key, secret=b_sec, passphrase=b_pass)
                    self.relayer_auth_mode = "builder_api_key"
                except Exception as exc:
                    log(f"Warning: Invalid Builder API Key credentials ({exc}); continuing without builder key.")

        # 1. Authenticated initialization (always attempted in --live; optional in --dry-run if keys exist)
        if private_key and (must_auth or funder):
            if _HAS_UNIFIED_SDK and SecureClient is not None:
                try:
                    self.client = SecureClient.create(
                        private_key=private_key,
                        wallet=(funder or None),
                        api_key=api_key_obj,
                    )
                    self.funder = str(self.client.wallet)
                    self.wallet_type = str(self.client.wallet_type)
                    self.creds = _normalize_creds(self.client.credentials)
                    self.authenticated = True
                    self.sdk_backend = "polymarket-client"
                    return
                except Exception as exc:
                    if must_auth and not (_HAS_LEGACY_CLOB and funder):
                        raise RuntimeError(
                            f"Polymarket SecureClient authentication failed: {exc}"
                        ) from exc
                    if must_auth:
                        log(f"SecureClient init warning ({exc}); falling back to py-clob-client...")

            if _HAS_LEGACY_CLOB and ClobClient is not None and funder:
                try:
                    self.client = ClobClient(
                        Config.CLOB_HOST,
                        key=private_key,
                        chain_id=Config.CHAIN_ID,
                        signature_type=sig_type,
                        funder=funder,
                    )
                    raw_creds = self.client.create_or_derive_api_creds()
                    self.client.set_api_creds(raw_creds)
                    self.creds = _normalize_creds(raw_creds)
                    self.authenticated = True
                    self.wallet_type = {0: "EOA", 1: "POLY_PROXY", 2: "GNOSIS_SAFE", 3: "DEPOSIT_WALLET"}.get(
                        sig_type, f"SIG_{sig_type}"
                    )
                    self.sdk_backend = "py-clob-client"
                    if relayer_key and relayer_addr:
                        self.relayer_auth_mode = f"relayer_api_key({relayer_addr[:8]}...)"
                    elif b_key and b_sec and b_pass:
                        self.relayer_auth_mode = "builder_api_key"
                    return
                except Exception as exc:
                    if must_auth:
                        raise RuntimeError(f"Polymarket CLOB authentication failed: {exc}") from exc

        if must_auth:
            hint = (
                f"`{Config.ENV_PRIVATE_KEY}` (and optional `{Config.ENV_FUNDER}` / `{Config.ENV_RELAYER_API_KEY}`)"
                if _HAS_UNIFIED_SDK
                else f"`{Config.ENV_PRIVATE_KEY}` and `{Config.ENV_FUNDER}`"
            )
            raise RuntimeError(
                f"LIVE mode requires {hint} in `.env`. Use `--dry-run` to test without wallet keys."
            )

        # 2. Read-only DRY_RUN initialization (zero keys required)
        if _HAS_UNIFIED_SDK and PublicClient is not None:
            self.client = PublicClient()
            self.sdk_backend = "polymarket-client(public)"
        elif _HAS_LEGACY_CLOB and ClobClient is not None:
            self.client = ClobClient(Config.CLOB_HOST)
            self.sdk_backend = "py-clob-client(public)"
        else:
            raise RuntimeError("Neither `polymarket-client` nor `py-clob-client` is installed.")

    @property
    def data_api_user_address(self) -> Optional[str]:
        override = os.getenv(Config.ENV_DATA_API_USER, "").strip()
        addr = override or self.funder
        if addr and addr.startswith("0x") and len(addr) == 42:
            return addr
        return None

    def prewarm_market(self, market: dict[str, Any]) -> bool:
        """
        Pre-warm CLOB market metadata (`tick_size`, `neg_risk`, `fee_info`, `condition_id`)
        and the authenticated `secure_clob` keep-alive socket BEFORE the 50..95s entry window
        so `place_market_order` fires 1 single instant `POST /order` without extra GET round-trips.
        """
        if not self.authenticated:
            return False
        slug = str(market.get("slug") or "")
        if not slug:
            return False
        with self._prewarm_lock:
            if slug in self._prewarmed_slugs:
                return True

        tokens = market.get("tokens") or {}
        ytid = str((tokens.get("yes") or {}).get("token_id") or "")
        ntid = str((tokens.get("no") or {}).get("token_id") or "")
        cond_id = str(market.get("condition_id") or "")
        if not ytid and not ntid:
            return False

        ok = False
        try:
            if _is_secure_unified_client(self.client):
                ctx = getattr(self.client, "_ctx", None)
                meta_cache = getattr(ctx, "order_metadata", None) if ctx is not None else None
                if ctx is not None and meta_cache is not None:
                    # Resolving 1 token loads `/clob-markets/{condition_id}` and caches BOTH outcome tokens
                    seed_tid = ytid or ntid
                    meta_cache.resolve_market(ctx, token_id=cast(Any, seed_tid))
                    if self.builder_code:
                        meta_cache.resolve_builder_taker_fee_rate(ctx, builder_code=cast(Any, self.builder_code))
                    sec_clob = getattr(ctx, "secure_clob", None)
                    if sec_clob is not None and hasattr(sec_clob, "get_json"):
                        sec_clob.get_json("/ok")
                    self._last_keepalive_ts = time.time()
                    ok = True
            else:
                # Legacy py-clob-client metadata cache warm-up
                for tid in (ytid, ntid):
                    if not tid:
                        continue
                    for fn_name in ("get_tick_size", "get_neg_risk", "get_fee_rate_bps"):
                        fn = getattr(self.client, fn_name, None)
                        if callable(fn):
                            fn(tid)
                ok = True
        except Exception as exc:
            audit("market_prewarm_warning", market_slug=slug, condition_id=cond_id, error=str(exc))
            return False

        if ok:
            with self._prewarm_lock:
                if len(self._prewarmed_slugs) > 64:
                    self._prewarmed_slugs.clear()
                self._prewarmed_slugs.add(slug)
        return ok

    def keepalive_clob_async(self) -> None:
        """
        Keep the authenticated `secure_clob` TLS/HTTP2 socket warm in a non-blocking background
        daemon thread (0ms main-loop cost) so idle NAT/Cloudflare timeouts never add handshake
        latency right when an entry signal triggers.
        """
        if not self.authenticated:
            return
        interval = max(5.0, float(getattr(Config, "CLOB_KEEPALIVE_INTERVAL_SEC", 20.0)))
        now = time.time()
        with self._prewarm_lock:
            if self._keepalive_inflight or (now - self._last_keepalive_ts) < interval:
                return
            self._keepalive_inflight = True
            self._last_keepalive_ts = now

        def _ping() -> None:
            try:
                ctx = getattr(self.client, "_ctx", None)
                sec_clob = getattr(ctx, "secure_clob", None) if ctx is not None else None
                if sec_clob is not None and hasattr(sec_clob, "get_json"):
                    sec_clob.get_json("/ok")
                elif hasattr(self.client, "get_ok"):
                    self.client.get_ok()
            except Exception:
                pass
            finally:
                with self._prewarm_lock:
                    self._keepalive_inflight = False

        threading.Thread(target=_ping, name="clob-keepalive", daemon=True).start()

    def _fetch_order_book_raw(self, token_id: str) -> Any:
        tid = str(token_id)
        if _is_unified_client(self.client):
            return self.client.get_order_book(asset_id=tid)
        return self.client.get_order_book(tid)

    def get_live_book_rest(self, token_id: str) -> Optional[LiveBook]:
        try:
            ob = self._fetch_order_book_raw(token_id)
            if ob is None:
                return None
            bids = getattr(ob, "bids", None) or []
            asks = getattr(ob, "asks", None) or []
            bb, bsz = best_bid_and_size(bids)
            ba, asz = best_ask_and_size(asks)
            tick = sf(getattr(ob, "tick_size", None), 0.01) or 0.01
            lb = LiveBook(
                token_id=str(token_id),
                best_bid=bb,
                best_ask=ba,
                best_bid_size=bsz,
                best_ask_size=asz,
                tick_size=tick,
                last_update_ts=time.time(),
                source_event="rest_fallback",
            )
            self.last_rest_book[str(token_id)] = lb
            return lb
        except Exception:
            return None

    def simulate_fok_buy_rest(
        self,
        token_id: str,
        stake_usdc: float,
        worst_price: float,
        *,
        fallback_ask: float,
        fallback_ask_size: Optional[float] = None,
        allow_fak: bool = False,
        min_fill_usdc: float = 0.0,
    ) -> tuple[bool, float, float, float, str]:
        """
        Simulate a Polymarket FOK/FAK market buy against the live L2 REST order book
        across `[best_ask .. worst_price]`.
        Returns `(filled_ok, filled_shares, filled_usdc, avg_fill_price, note)`.
        """
        min_req_usdc = min(float(stake_usdc), max(0.0, float(min_fill_usdc)))
        max_crash_drop = float(getattr(Config, "ENTRY_MAX_FAVORABLE_DROP", 0.03))
        min_bid_ratio = float(getattr(Config, "ENTRY_MIN_BID_DEPTH_RATIO", 0.10))
        try:
            ob = self._fetch_order_book_raw(token_id)
            asks = getattr(ob, "asks", None) if ob is not None else None
            if asks is not None:
                bids = getattr(ob, "bids", None) or []
                cur_bb, cur_bsz = best_bid_and_size(bids)
                cur_ba, cur_asz = best_ask_and_size(asks)
                tick = sf(getattr(ob, "tick_size", None), 0.01) or 0.01
                self.last_rest_book[str(token_id)] = LiveBook(
                    token_id=str(token_id),
                    best_bid=cur_bb,
                    best_ask=cur_ba,
                    best_bid_size=cur_bsz,
                    best_ask_size=cur_asz,
                    tick_size=tick,
                    last_update_ts=time.time(),
                    source_event="rest_fallback",
                )
                if cur_ba is not None and max_crash_drop > 0.0 and cur_ba < (fallback_ask - max_crash_drop - 1e-9):
                    return (
                        False,
                        0.0,
                        0.0,
                        cur_ba,
                        f"aborted_adverse_ask_crash (signal_ask={fallback_ask:.3f} -> live_ask={cur_ba:.3f})",
                    )
                if cur_bsz is not None and cur_asz is not None and cur_asz >= 100.0:
                    bid_ratio = cur_bsz / max(1e-6, cur_bsz + cur_asz)
                    if bid_ratio < min_bid_ratio:
                        return (
                            False,
                            0.0,
                            0.0,
                            cur_ba or fallback_ask,
                            f"aborted_l1_ask_wall (bid_ratio={bid_ratio:.1%}, bid_sz={cur_bsz:.1f}, ask_sz={cur_asz:.1f})",
                        )
                sh, spent, avg_px, avail_usdc = sweep_asks_for_usdc(asks, stake_usdc, worst_price)
                if spent + 1e-6 >= stake_usdc and sh > 0.0:
                    return True, sh, spent, avg_px, f"simulated_l2_fill(vwap={avg_px:.4f})"
                if allow_fak and sh > 0.0 and spent + 1e-6 >= min_req_usdc:
                    return True, sh, spent, avg_px, f"simulated_l2_fak_partial(vwap={avg_px:.4f})"
                ba_str = f"{cur_ba:.3f}" if cur_ba is not None else "None"
                req_lbl = min_req_usdc if allow_fak else stake_usdc
                return (
                    False,
                    0.0,
                    0.0,
                    fallback_ask,
                    f"insufficient L2 ask depth <={worst_price:.3f} ({avail_usdc:.2f}/{req_lbl:.2f} USDC; live_ask={ba_str})",
                )
        except Exception:
            pass

        # Fallback if REST L2 book call is unavailable (e.g. offline test)
        est_shares = stake_usdc / max(fallback_ask, 1e-6)
        avail = fallback_ask_size if (fallback_ask_size is not None and fallback_ask_size > 0.0) else est_shares
        if avail + 1e-9 < est_shares and not allow_fak:
            return (
                False,
                0.0,
                0.0,
                fallback_ask,
                f"insufficient top ask size ({avail:.2f}/{est_shares:.2f} shares)",
            )
        filled_sh = min(est_shares, avail) if allow_fak else est_shares
        filled_usdc = filled_sh * fallback_ask
        if allow_fak and filled_usdc + 1e-6 < min_req_usdc:
            return (
                False,
                0.0,
                0.0,
                fallback_ask,
                f"insufficient FAK ask depth ({filled_usdc:.2f}/{min_req_usdc:.2f} USDC)",
            )
        return True, filled_sh, filled_usdc, fallback_ask, "simulated_fill"

    def get_live_book_synthetic(self, token_id: str) -> Optional[LiveBook]:
        """DRY_RUN-only fallback from last trade price when an order book is empty."""
        try:
            tid = str(token_id)
            if _is_unified_client(self.client):
                raw = self.client.get_last_trade_price(asset_id=tid)
                px = sf(getattr(raw, "price", None)) if raw is not None else None
            else:
                raw = self.client.get_last_trade_price(tid)
                px = sf(raw.get("price") if isinstance(raw, dict) else raw)
            if px is None or not (0.0 < px < 1.0):
                return None
            return LiveBook(
                token_id=tid,
                best_bid=px,
                best_ask=px,
                best_bid_size=100.0,
                best_ask_size=100.0,
                tick_size=0.01,
                last_update_ts=time.time(),
                source_event="synthetic_last_trade",
            )
        except Exception:
            return None

    @property
    def balance_cache_age_sec(self) -> float:
        with self._balance_lock:
            if self._cached_balance_usdc is None or self._cached_balance_ts <= 0.0:
                return float("inf")
            return max(0.0, time.time() - self._cached_balance_ts)

    def adjust_cached_balance(self, delta_usdc: float) -> None:
        with self._balance_lock:
            if self._cached_balance_usdc is not None:
                self._cached_balance_usdc = round(max(0.0, self._cached_balance_usdc + float(delta_usdc)), 2)
                self._cached_balance_ts = time.time()

    def invalidate_balance_cache(self) -> None:
        with self._balance_lock:
            self._cached_balance_ts = 0.0

    def _store_cached_balance(self, bal: float) -> float:
        val = round(float(bal), 2)
        with self._balance_lock:
            self._cached_balance_usdc = val
            self._cached_balance_ts = time.time()
        return val

    def get_balance_usdc(self, *, force_refresh: bool = False) -> Optional[float]:
        """
        Fetch collateral balance in USD (pUSD / USDC.e, 6 decimals), cached for `BALANCE_CACHE_TTL_SEC`.
        """
        if not self.authenticated:
            return None
        ttl = max(0.0, float(getattr(Config, "BALANCE_CACHE_TTL_SEC", 30.0)))
        if not force_refresh and ttl > 0.0:
            with self._balance_lock:
                if self._cached_balance_usdc is not None and (time.time() - self._cached_balance_ts) <= ttl:
                    return self._cached_balance_usdc

        if _is_unified_client(self.client):
            try:
                res = self.client.get_balance_allowance(asset_type="COLLATERAL")
                raw_bal = getattr(res, "balance", None)
                if raw_bal is not None:
                    return self._store_cached_balance(int(raw_bal) / 1_000_000.0)
            except Exception:
                pass
        elif BalanceAllowanceParams is not None and AssetType is not None:
            try:
                res = self.client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
                if isinstance(res, dict):
                    raw = res.get("balance", res.get("usdc", 0)) or 0
                    return self._store_cached_balance(int(float(raw)) / 1_000_000.0)
            except Exception:
                pass

        if not self.funder:
            with self._balance_lock:
                return self._cached_balance_usdc

        # On-chain Polygon ERC-20 fallback: check 2026 pUSD + legacy USDC.e
        rpc_url = Config.POLY_WEB3_RPC_URL or _POLYGON_PUBLIC_RPC
        addr = self.funder.lower().replace("0x", "").zfill(64)
        total_erc20 = 0.0
        any_rpc_ok = False
        for token_contract in (_PUSD_POLYGON, _USDC_E_POLYGON):
            try:
                payload = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "eth_call",
                    "params": [{"to": token_contract, "data": "0x70a08231" + addr}, "latest"],
                }
                r = requests.post(rpc_url, json=payload, timeout=6)
                r.raise_for_status()
                hex_res = r.json().get("result")
                if hex_res and hex_res != "0x":
                    total_erc20 += int(hex_res, 16) / 1_000_000.0
                    any_rpc_ok = True
            except Exception:
                continue
        if any_rpc_ok:
            return self._store_cached_balance(total_erc20)

        with self._balance_lock:
            return self._cached_balance_usdc

    def get_conditional_token_balance_allowance(self, token_id: str) -> tuple[Optional[float], Optional[float]]:
        if not self.authenticated:
            return None, None
        tid = str(token_id)

        if _is_unified_client(self.client):
            for atype in ("CONDITIONAL-V2", "CONDITIONAL"):
                try:
                    res = self.client.get_balance_allowance(asset_type=atype, asset_id=tid)
                    bal = int(getattr(res, "balance", 0)) / 1_000_000.0
                    allowances = getattr(res, "allowances", None) or {}
                    max_allow = (max(int(v) for v in allowances.values()) / 1_000_000.0) if allowances else None
                    if bal > 0.0 or atype == "CONDITIONAL":
                        return bal, max_allow
                except Exception:
                    continue
            return None, None

        if BalanceAllowanceParams is None or AssetType is None:
            return None, None
        try:
            res = self.client.get_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=tid)
            )
            if not isinstance(res, dict):
                return None, None

            def _scale(v: Any) -> Optional[float]:
                if v in (None, ""):
                    return None
                if isinstance(v, str) and "." in v:
                    return sf(v)
                fv = sf(v)
                return (fv / 1_000_000.0) if (fv is not None and fv.is_integer()) else fv

            return _scale(res.get("balance")), _scale(res.get("allowance"))
        except Exception:
            return None, None

    def get_open_orders(self) -> list[Any]:
        if not self.authenticated:
            return []
        if _is_unified_client(self.client):
            return list(self.client.list_open_orders().first_page().items)
        return self.client.get_orders(OpenOrderParams()) or []

    def cancel_all(self) -> Any:
        if not self.authenticated:
            return None
        return self.client.cancel_all()

    def cancel_order(self, order_id: str) -> Any:
        if not self.authenticated:
            return None
        if _is_unified_client(self.client):
            return self.client.cancel_order(order_id=str(order_id))
        return self.client.cancel(order_id=order_id)

    def get_order(self, order_id: str) -> Any:
        if not self.authenticated:
            return None
        if _is_unified_client(self.client):
            try:
                o = self.client.get_order(order_id=str(order_id))
                return {
                    "id": str(o.id),
                    "status": str(o.status),
                    "price": str(o.price),
                    "original_size": str(o.original_size),
                    "size_matched": str(o.size_matched),
                    "associate_trades": list(o.associate_trades),
                }
            except Exception:
                return None
        fn = getattr(self.client, "get_order", None)
        return fn(order_id) if fn else None

    @staticmethod
    def _normalize_unified_order_response(res: Any) -> dict[str, Any]:
        if isinstance(res, dict):
            return res
        if getattr(res, "ok", None) is True:
            return {
                "success": True,
                "orderID": str(res.order_id),
                "status": str(res.status),
                "makingAmount": str(res.making_amount),
                "takingAmount": str(res.taking_amount),
                "tradeIDs": list(getattr(res, "trade_ids", ()) or ()),
                "transactionsHashes": list(getattr(res, "transactions_hashes", ()) or ()),
                "errorMsg": "",
            }
        code = str(getattr(res, "code", "rejected") or "rejected")
        msg = str(getattr(res, "message", "Order rejected") or "Order rejected")
        return {
            "success": False,
            "orderID": "",
            "status": code,
            "code": code,
            "errorMsg": msg,
        }

    def buy_market(
        self,
        token_id: str,
        usdc_amount: float,
        worst_price: float,
        order_type: Optional[Any] = None,
    ) -> dict[str, Any]:
        if _is_unified_client(self.client):
            ot_str = "FAK" if str(getattr(order_type, "value", order_type or "FOK")).upper() == "FAK" else "FOK"
            res = self.client.place_market_order(
                asset_id=str(token_id),
                side="BUY",
                amount=str(round(float(usdc_amount), 4)),
                max_price=str(round(float(worst_price), 4)),
                order_type=cast(Any, ot_str),
                builder_code=self.builder_code,
            )
            return self._normalize_unified_order_response(res)

        ot = cast(Any, order_type or OrderType.FOK)
        args = MarketOrderArgs(token_id=token_id, amount=usdc_amount, side=BUY, price=worst_price, order_type=ot)
        signed = self.client.create_market_order(args)
        return self.client.post_order(signed, ot)

    def sell_market(
        self,
        token_id: str,
        shares: float,
        worst_price: float,
        order_type: Optional[Any] = None,
    ) -> dict[str, Any]:
        if _is_unified_client(self.client):
            ot_str = "FAK" if str(getattr(order_type, "value", order_type or "FOK")).upper() == "FAK" else "FOK"
            res = self.client.place_market_order(
                asset_id=str(token_id),
                side="SELL",
                shares=str(round(float(shares), 6)),
                min_price=str(round(float(worst_price), 4)),
                order_type=cast(Any, ot_str),
                builder_code=self.builder_code,
            )
            return self._normalize_unified_order_response(res)

        ot = cast(Any, order_type or OrderType.FOK)
        args = MarketOrderArgs(token_id=token_id, amount=shares, side=SELL, price=worst_price, order_type=ot)
        signed = self.client.create_market_order(args)
        return self.client.post_order(signed, ot)


class RedeemManager:
    """
    Gasless winning-position redemption via Polymarket Relayer v2 (`RelayerApiKey` or `BuilderApiKey`)
    across both Polymarket Protocol V2 (`Router`) and CTF v1 (`CtfCollateralAdapter` / NegRisk).
    """

    def __init__(self, trader: Trader, data_api: PolymarketDataApiV2Client) -> None:
        self.trader = trader
        self.data_api = data_api
        self._service: Any = None
        self._init_attempted = False
        self._last_sweep_ts = 0.0

    @staticmethod
    def _resolve_builder_creds() -> tuple[str, str, str]:
        return resolve_builder_creds()

    @staticmethod
    def _resolve_relayer_creds() -> tuple[str, str]:
        pk = _first_env(Config.ENV_PRIVATE_KEY, "POLYMARKET_PRIVATE_KEY", "SIGNER_PRIVATE_KEY")
        funder = _first_env(Config.ENV_FUNDER, "POLYMARKET_WALLET_ADDRESS", "POLYMARKET_DEPOSIT_WALLET")
        return resolve_relayer_api_key_creds(private_key=pk, funder_address=funder, verify_remote=False)

    def _can_use_unified_redeem(self) -> bool:
        if not _is_secure_unified_client(self.trader.client):
            return False
        if self.trader.wallet_type == "EOA":
            return True
        return self.trader.relayer_auth_mode != "none"

    def status_summary(self) -> str:
        if Config.DRY_RUN:
            return "DRY_RUN (simulated)"
        if not Config.REDEEM_ENABLED:
            return "DISABLED (REDEEM_ENABLED=false)"
        if self._can_use_unified_redeem():
            return f"READY (Unified SDK · wallet={self.trader.wallet_type} · auth={self.trader.relayer_auth_mode})"
        r_key, r_addr = self._resolve_relayer_creds()
        b_key, b_sec, b_pass = self._resolve_builder_creds()
        if not ((r_key and r_addr) or (b_key and b_sec and b_pass)):
            return "DISABLED (set RELAYER_API_KEY in .env for gasless auto-redeem, or claim wins in Polymarket UI)"
        svc = self._get_legacy_service()
        return "READY (Legacy Relayer active)" if svc is not None else "UNAVAILABLE (install `polymarket-client>=0.21.0`)"

    def _get_legacy_service(self) -> Any:
        if Config.DRY_RUN or not Config.REDEEM_ENABLED or not self.trader.authenticated:
            return None
        if self._init_attempted:
            return self._service
        self._init_attempted = True

        pk = _first_env(Config.ENV_PRIVATE_KEY, "POLYMARKET_PRIVATE_KEY", "SIGNER_PRIVATE_KEY")
        r_key, r_addr = resolve_relayer_api_key_creds(
            private_key=pk,
            funder_address=self.trader.funder,
            verify_remote=True,
        )
        b_key, b_sec, b_pass = self._resolve_builder_creds()
        if not pk or not ((r_key and r_addr) or (b_key and b_sec and b_pass)):
            return None
        try:
            from poly_web3 import PolyWeb3Service, RELAYER_URL
            from py_builder_relayer_client.client import RelayClient

            if r_key and r_addr:
                bcfg: Any = _StaticRelayerKeyConfig(api_key=r_key, address=r_addr)
            else:
                from py_builder_signing_sdk.config import BuilderConfig
                from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds

                bcfg = BuilderConfig(local_builder_creds=BuilderApiKeyCreds(key=b_key, secret=b_sec, passphrase=b_pass))

            relayer = RelayClient(RELAYER_URL, Config.CHAIN_ID, private_key=pk, builder_config=bcfg)
            kw = {"rpc_url": Config.POLY_WEB3_RPC_URL} if Config.POLY_WEB3_RPC_URL else {}
            self._service = PolyWeb3Service(clob_client=self.trader.client, relayer_client=relayer, **kw)
            log("Auto-redeem active via Polymarket Relayer + Data API v2.")
        except Exception as e:
            audit("redeem_init_skipped", reason=str(e))
            self._service = None
        return self._service

    def try_redeem(self, condition_id: str, slug: str) -> bool:
        if Config.DRY_RUN or not Config.REDEEM_ENABLED or not condition_id:
            return False

        # 1. Unified 2026 SDK (`SecureClient.redeem_positions` -> supports Protocol V2 + CTF v1 + RelayerApiKey)
        if self._can_use_unified_redeem():
            try:
                handle = self.trader.client.redeem_positions(condition_id=condition_id)
                outcome = handle.wait()
                tx_hash = str(getattr(outcome, "transaction_hash", "") or getattr(handle, "transaction_hash", "") or "")
                self.trader.invalidate_balance_cache()
                log(
                    f"Redeemed settled position: {slug} ({condition_id[:16]}...) "
                    f"tx={tx_hash[:18] or 'confirmed'}"
                )
                audit("redeem_success", market_slug=slug, condition_id=condition_id, tx_hash=tx_hash)
                return True
            except Exception as e:
                audit("redeem_error", market_slug=slug, error=str(e))
                return False

        # 2. Legacy `poly_web3` fallback
        svc = self._get_legacy_service()
        if svc is None:
            return False
        try:
            res = svc.redeem([condition_id], batch_size=5)
            succ = getattr(res, "success_list", None)
            errs = getattr(res, "error_list", None)
            if isinstance(succ, list) and isinstance(errs, list):
                want = condition_id.strip().lower()
                failed = any(
                    str(e.get("condition_id") if isinstance(e, dict) else getattr(e, "condition_id", "")).lower() == want
                    for e in errs
                )
                ok = (not failed) and len(succ) > 0
            else:
                ok = bool(res)
            if ok:
                self.trader.invalidate_balance_cache()
                log(f"Redeemed settled position: {slug} ({condition_id[:16]}...)")
                audit("redeem_success", market_slug=slug, condition_id=condition_id)
            return ok
        except Exception as e:
            audit("redeem_error", market_slug=slug, error=str(e))
            return False

    def maybe_sweep(self) -> None:
        if Config.DRY_RUN or not Config.REDEEM_SWEEP_ENABLED:
            return
        if not self._can_use_unified_redeem() and self._get_legacy_service() is None:
            return
        now = time.time()
        if (now - self._last_sweep_ts) < Config.REDEEM_SWEEP_MIN_INTERVAL_SEC:
            return
        self._last_sweep_ts = now
        addr = self.trader.data_api_user_address
        if not addr:
            return
        for cid, label in self.data_api.fetch_redeemable_positions(addr):
            self.try_redeem(cid, label)
