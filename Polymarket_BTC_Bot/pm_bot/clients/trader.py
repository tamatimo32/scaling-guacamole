from __future__ import annotations

import os
import threading
import time
from typing import Any, Optional, cast
import requests

from py_clob_client.client import ClobClient
from py_clob_client.clob_types import MarketOrderArgs, OpenOrderParams, OrderType
from py_clob_client.order_builder.constants import BUY, SELL

try:
    from py_clob_client.clob_types import AssetType, BalanceAllowanceParams, TradeParams
except ImportError:
    AssetType = None
    BalanceAllowanceParams = None
    TradeParams = None

from pm_bot.clients.clob_ws import best_ask_and_size, best_bid_and_size, sweep_asks_for_usdc
from pm_bot.clients.data_api_v2 import PolymarketDataApiV2Client
from pm_bot.config import Config
from pm_bot.models import LiveBook
from pm_bot.utils import audit, log, sf

_USDC_E_POLYGON = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
_POLYGON_PUBLIC_RPC = "https://polygon-rpc.com"


def _normalize_creds(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return {
            "api_key": raw.get("apiKey") or raw.get("api_key"),
            "secret": raw.get("secret"),
            "passphrase": raw.get("passphrase"),
        }
    return {
        "api_key": getattr(raw, "api_key", None) or getattr(raw, "apiKey", None),
        "secret": getattr(raw, "secret", None),
        "passphrase": getattr(raw, "passphrase", None),
    }


class Trader:
    """
    Polymarket CLOB execution client.
    - In `--live` (`DRY_RUN=False`), requires `POLY_PRIVATE_KEY` and `POLY_FUNDER` and signs L1/L2 orders.
    - In `--dry-run` (`DRY_RUN=True`), initializes authenticated client if keys exist, OR falls back
      cleanly to an unauthenticated read-only `ClobClient` so dry-runs work out-of-the-box in PyCharm!
    """

    def __init__(self, require_auth: Optional[bool] = None) -> None:
        must_auth = (not Config.DRY_RUN) if require_auth is None else require_auth
        private_key = os.getenv(Config.ENV_PRIVATE_KEY, "").strip()
        funder = os.getenv(Config.ENV_FUNDER, "").strip()
        sig_type = int(os.getenv(Config.ENV_SIGNATURE_TYPE, "1").strip() or "1")

        self.authenticated = False
        self.funder = funder
        self.creds: dict[str, Any] = {}
        self.last_rest_book: dict[str, LiveBook] = {}
        self._balance_lock = threading.Lock()
        self._cached_balance_usdc: Optional[float] = None
        self._cached_balance_ts: float = 0.0

        if private_key and funder:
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
        elif must_auth:
            raise RuntimeError(
                f"LIVE mode requires `{Config.ENV_PRIVATE_KEY}` and `{Config.ENV_FUNDER}` in `.env`. "
                "Use `--dry-run` to test without wallet keys."
            )
        else:
            self.client = ClobClient(Config.CLOB_HOST)

    @property
    def data_api_user_address(self) -> Optional[str]:
        override = os.getenv(Config.ENV_DATA_API_USER, "").strip()
        addr = override or self.funder
        if addr and addr.startswith("0x") and len(addr) == 42:
            return addr
        return None

    def get_live_book_rest(self, token_id: str) -> Optional[LiveBook]:
        try:
            ob = self.client.get_order_book(str(token_id))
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
    ) -> tuple[bool, float, float, float, str]:
        """
        Simulate a Polymarket FOK/FAK market buy against the live L2 REST order book
        across `[best_ask .. worst_price]`.
        Returns `(filled_ok, filled_shares, filled_usdc, avg_fill_price, note)`.
        """
        try:
            ob = self.client.get_order_book(str(token_id))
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
                sh, spent, avg_px, avail_usdc = sweep_asks_for_usdc(asks, stake_usdc, worst_price)
                if spent + 1e-6 >= stake_usdc and sh > 0.0:
                    return True, sh, spent, avg_px, f"simulated_l2_fill(vwap={avg_px:.4f})"
                if allow_fak and sh > 0.0:
                    return True, sh, spent, avg_px, f"simulated_l2_fak_partial(vwap={avg_px:.4f})"
                ba_str = f"{cur_ba:.3f}" if cur_ba is not None else "None"
                return (
                    False,
                    0.0,
                    0.0,
                    fallback_ask,
                    f"insufficient L2 ask depth <={worst_price:.3f} ({avail_usdc:.2f}/{stake_usdc:.2f} USDC; live_ask={ba_str})",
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
        return True, filled_sh, filled_sh * fallback_ask, fallback_ask, "simulated_fill"

    def get_live_book_synthetic(self, token_id: str) -> Optional[LiveBook]:
        """DRY_RUN-only fallback from last trade price when an order book is empty."""
        try:
            raw = self.client.get_last_trade_price(str(token_id))
            px = sf(raw.get("price") if isinstance(raw, dict) else raw)
            if px is None or not (0.0 < px < 1.0):
                return None
            return LiveBook(
                token_id=str(token_id),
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
        if not self.authenticated:
            return None
        ttl = max(0.0, float(getattr(Config, "BALANCE_CACHE_TTL_SEC", 30.0)))
        if not force_refresh and ttl > 0.0:
            with self._balance_lock:
                if self._cached_balance_usdc is not None and (time.time() - self._cached_balance_ts) <= ttl:
                    return self._cached_balance_usdc

        if BalanceAllowanceParams is not None and AssetType is not None:
            try:
                res = self.client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
                if isinstance(res, dict):
                    raw = res.get("balance", res.get("usdc", 0)) or 0
                    return self._store_cached_balance(int(float(raw)) / 1_000_000.0)
            except Exception:
                pass
        if not self.funder:
            return None
        try:
            addr = self.funder.lower().replace("0x", "").zfill(64)
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": _USDC_E_POLYGON, "data": "0x70a08231" + addr}, "latest"],
            }
            r = requests.post(_POLYGON_PUBLIC_RPC, json=payload, timeout=8)
            r.raise_for_status()
            hex_res = r.json().get("result")
            if hex_res and hex_res != "0x":
                return self._store_cached_balance(int(hex_res, 16) / 1_000_000.0)
        except Exception:
            pass
        with self._balance_lock:
            return self._cached_balance_usdc

    def get_conditional_token_balance_allowance(self, token_id: str) -> tuple[Optional[float], Optional[float]]:
        if not self.authenticated or BalanceAllowanceParams is None or AssetType is None:
            return None, None
        try:
            res = self.client.get_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=str(token_id))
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
        return self.client.get_orders(OpenOrderParams()) or []

    def cancel_all(self) -> Any:
        if not self.authenticated:
            return None
        return self.client.cancel_all()

    def cancel_order(self, order_id: str) -> Any:
        if not self.authenticated:
            return None
        return self.client.cancel(order_id=order_id)

    def get_order(self, order_id: str) -> Any:
        if not self.authenticated:
            return None
        fn = getattr(self.client, "get_order", None)
        return fn(order_id) if fn else None

    def buy_market(self, token_id: str, usdc_amount: float, worst_price: float, order_type: Optional[OrderType] = None) -> dict[str, Any]:
        ot = cast(OrderType, order_type or OrderType.FOK)
        args = MarketOrderArgs(token_id=token_id, amount=usdc_amount, side=BUY, price=worst_price, order_type=ot)
        signed = self.client.create_market_order(args)
        return self.client.post_order(signed, ot)

    def sell_market(self, token_id: str, shares: float, worst_price: float, order_type: Optional[OrderType] = None) -> dict[str, Any]:
        ot = cast(OrderType, order_type or OrderType.FOK)
        args = MarketOrderArgs(token_id=token_id, amount=shares, side=SELL, price=worst_price, order_type=ot)
        signed = self.client.create_market_order(args)
        return self.client.post_order(signed, ot)


class RedeemManager:
    """CTF winning-token redemption via Polymarket Builder Relayer + Data API v2."""

    def __init__(self, trader: Trader, data_api: PolymarketDataApiV2Client) -> None:
        self.trader = trader
        self.data_api = data_api
        self._service: Any = None
        self._init_attempted = False
        self._last_sweep_ts = 0.0

    @staticmethod
    def _resolve_builder_creds() -> tuple[str, str, str]:
        def _first_env(*names: str) -> str:
            for n in names:
                v = os.getenv(n, "").strip()
                if v:
                    return v
            return ""

        key = _first_env(Config.ENV_BUILDER_KEY, "POLY_BUILDER_API_KEY", "POLY_BUILDER_KEY", "BUILDER_API_KEY")
        secret = _first_env(Config.ENV_BUILDER_SECRET, "POLY_BUILDER_SECRET", "POLY_BUILDER_API_SECRET", "BUILDER_API_SECRET")
        passphrase = _first_env(
            Config.ENV_BUILDER_PASSPHRASE,
            "POLY_BUILDER_PASSPHRASE",
            "POLY_BUILDER_API_PASSPHRASE",
            "BUILDER_API_PASSPHRASE",
        )
        return key, secret, passphrase

    def status_summary(self) -> str:
        if Config.DRY_RUN:
            return "DRY_RUN (simulated)"
        if not Config.REDEEM_ENABLED:
            return "DISABLED (REDEEM_ENABLED=false)"
        key, secret, passphrase = self._resolve_builder_creds()
        if not (key and secret and passphrase):
            return "DISABLED (no Builder Relayer keys in .env — claim wins in Polymarket UI)"
        svc = self._get_service()
        return "READY (Builder Relayer active)" if svc is not None else "UNAVAILABLE (poly_web3/builder SDK not initialized)"

    def _get_service(self) -> Any:
        if Config.DRY_RUN or not Config.REDEEM_ENABLED or not self.trader.authenticated:
            return None
        if self._init_attempted:
            return self._service
        self._init_attempted = True

        key, secret, passphrase = self._resolve_builder_creds()
        pk = os.getenv(Config.ENV_PRIVATE_KEY, "").strip()
        if not (key and secret and passphrase and pk):
            return None
        try:
            from poly_web3 import PolyWeb3Service, RELAYER_URL
            from py_builder_relayer_client.client import RelayClient
            from py_builder_signing_sdk.config import BuilderConfig
            from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds

            bcfg = BuilderConfig(local_builder_creds=BuilderApiKeyCreds(key=key, secret=secret, passphrase=passphrase))
            relayer = RelayClient(RELAYER_URL, Config.CHAIN_ID, private_key=pk, builder_config=bcfg)
            kw = {"rpc_url": Config.POLY_WEB3_RPC_URL} if Config.POLY_WEB3_RPC_URL else {}
            self._service = PolyWeb3Service(clob_client=self.trader.client, relayer_client=relayer, **kw)
            log("Auto-redeem active via Polymarket Builder Relayer + Data API v2.")
        except Exception as e:
            audit("redeem_init_skipped", reason=str(e))
            self._service = None
        return self._service

    def try_redeem(self, condition_id: str, slug: str) -> bool:
        svc = self._get_service()
        if svc is None or not condition_id:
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
        if self._get_service() is None:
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
