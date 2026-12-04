"""#The one that was used for claude to do polymarket btc
# with dashboard and reference-mode fixes
╔══════════════════════════════════════════════════════════════════════╗
║     POLYMARKET BTC 5-MIN BOT — BACKTESTER v18                       ║
╠══════════════════════════════════════════════════════════════════════╣
║  Fixes in this version:                                             ║
║  • Dashboard actually writes HTML output                            ║
║  • Added missing pathlib.Path import                                ║
║  • Added missing Config.OUTPUT_HTML                                 ║
║  • Hardened trade timestamp parsing                                 ║
║  • Safer summary stats when sample is sparse                        ║
║  • Diagnostic no longer relies on undocumented slug_contains        ║
╚══════════════════════════════════════════════════════════════════════╝

Install:
    pip install py-clob-client requests pandas python-dateutil colorama tqdm

Run:
    python polymarket_backtest.py
"""

import requests
import pandas as pd
import time
import re
import json
from pathlib import Path
from datetime import datetime, timezone, timedelta
from dateutil import parser as dateparser
from colorama import Fore, Style, init
from tqdm import tqdm

# py-clob-client — official Polymarket package
from py_clob_client.client import ClobClient

init(autoreset=True)

SCRIPT_VERSION = "v18-fixed"


def is_updown_market(market: dict) -> bool:
    slug = str(market.get("slug", "")).lower()
    q = str(market.get("question", "")).lower()
    return "updown" in slug or ("up" in q and "down" in q and "5" in q)


# ══════════════════════════════════════════════════════════════════════
#  CONFIG — ALL PARAMETERS HERE
# ══════════════════════════════════════════════════════════════════════

class Config:
    # ── ENTRY WINDOW ────────────────────────────────────────────────
    ENTRY_WINDOW_MIN_SEC = 90      # enter no earlier than 45s left
    ENTRY_WINDOW_MAX_SEC = 300       # enter no later than 60s left
    ENTRY_MIDPOINT_SEC = 52         # midpoint used for price lookup

    # ── SHARE PRICE GATE ────────────────────────────────────────────
    MIN_SHARE_PRICE = 0.20          # 55c
    MAX_SHARE_PRICE = 0.40          # 91c

    # ── BTC SPOT DIFF GATE ──────────────────────────────────────────
    MIN_BTC_PRICE_DIFF = 40         # $ diff between BTC spot and market target

    # ── POSITION MANAGEMENT ─────────────────────────────────────────
    STAKE_EUR = 100
    STOP_LOSS_PCT = 0.40            # set to None for no stop-loss
    MAX_TRADE_PAGES = 4             # Data API starts erroring around offset=4000
    MAX_TRADE_OFFSET = 3000         # hard cap to avoid bad offsets

    # ── FEES (Polymarket: ~p*(1-p)*c, approx 1.3% at 70c) ──────────
    FEE_RATE = 0.013

    # ── BACKTEST RANGE ──────────────────────────────────────────────
    BACKTEST_DAYS = 1

    # ── POLYMARKET ──────────────────────────────────────────────────
    CLOB_HOST = "https://clob.polymarket.com"
    GAMMA_BASE = "https://gamma-api.polymarket.com"

    # BTC 5-min market slug prefix — confirmed from Polymarket URLs:
    # https://polymarket.com/event/btc-updown-5m-<timestamp>
    MARKET_SLUG_PREFIX = "btc-updown-5m"

    # ── OUTPUT ──────────────────────────────────────────────────────
    OUTPUT_CSV = "backtest_results.csv"
    OUTPUT_HTML = "backtest_dashboard.html"
    VERBOSE = True
    REQUIRE_BTC_TARGET = False
    REFERENCE_SOURCE = "chainlink"  # chainlink|binance|none


# ══════════════════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════════════════

def safe_trade_ts(t: dict) -> float:
    raw = (
        t.get("match_time")
        or t.get("timestamp")
        or t.get("ts")
        or t.get("created_at")
        or t.get("last_update")
        or 0
    )

    try:
        if isinstance(raw, str):
            s = raw.strip()
            if not s:
                return 0.0
            try:
                val = float(s)
                return val / 1000.0 if val > 1e12 else val
            except Exception:
                dt = dateparser.parse(s)
                if dt is None:
                    return 0.0
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
                return dt.timestamp()

        val = float(raw)
        return val / 1000.0 if val > 1e12 else val
    except Exception:
        return 0.0


# ══════════════════════════════════════════════════════════════════════
#  GAMMA CLIENT  (market discovery — no auth needed)
# ══════════════════════════════════════════════════════════════════════

class GammaClient:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
        })

    def _get(self, url, params=None, retries=3):
        for i in range(retries):
            try:
                r = self.s.get(url, params=params, timeout=20)
                r.raise_for_status()
                return r.json()
            except requests.HTTPError:
                print(f"{Fore.RED}  HTTP {r.status_code} — {url}{Style.RESET_ALL}")
                return None
            except requests.RequestException as e:
                wait = 2 ** i
                print(f"{Fore.YELLOW}  Request error ({e}), retrying in {wait}s...{Style.RESET_ALL}")
                time.sleep(wait)
        return None

    def get_btc_5m_markets(self, end_after: datetime, end_before: datetime):
        """
        Fetch closed BTC 5-min markets in a date window.
        Uses documented filters, then filters client-side.
        """
        results = []
        offset = 0

        after_str = end_after.strftime("%Y-%m-%dT%H:%M:%SZ")
        before_str = end_before.strftime("%Y-%m-%dT%H:%M:%SZ")

        while True:
            data = self._get(
                f"{Config.GAMMA_BASE}/markets",
                params={
                    "closed": "true",
                    "active": "false",
                    "end_date_min": after_str,
                    "end_date_max": before_str,
                    "limit": 500,
                    "offset": offset,
                },
            )

            if not data:
                break

            batch = data if isinstance(data, list) else data.get("data", [])
            if not batch:
                break

            filtered = [
                m for m in batch
                if str(m.get("slug", "")).startswith(Config.MARKET_SLUG_PREFIX)
                or "BTC" in str(m.get("question", "")).upper()
            ]
            results.extend(filtered)

            if len(batch) < 500:
                break
            offset += 500
            time.sleep(0.25)

        deduped = {}
        for m in results:
            key = m.get("id") or m.get("conditionId") or m.get("slug")
            if key:
                deduped[key] = m
        return list(deduped.values())

    def search_events(self, slug_prefix: str, limit: int = 5):
        return self._get(
            f"{Config.GAMMA_BASE}/public-search",
            params={"q": slug_prefix, "limit_per_type": limit},
        )


# ══════════════════════════════════════════════════════════════════════
#  CLOB CLIENT  (price data — no auth for read operations)
# ══════════════════════════════════════════════════════════════════════

class PriceClient:
    """
    Wraps py-clob-client for read-only price queries.
    No private key needed for historical data.
    """

    def __init__(self):
        self.clob = ClobClient(Config.CLOB_HOST)

    def get_trades_for_market(self, condition_id: str, limit: int = 500, offset: int = 0):
        try:
            r = requests.get(
                "https://data-api.polymarket.com/trades",
                params={
                    "market": condition_id,
                    "limit": min(limit, 1000),
                    "offset": offset,
                    "takerOnly": "false",
                },
                timeout=20,
            )
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, list) else data.get("data", [])
        except requests.HTTPError as e:
            status = e.response.status_code if getattr(e, "response", None) is not None else None
            if status == 400:
                return []
            if Config.VERBOSE:
                print(f"{Fore.YELLOW}  trade API error for {condition_id}: {e}{Style.RESET_ALL}")
            return []
        except Exception as e:
            if Config.VERBOSE:
                print(f"{Fore.YELLOW}  trade API error for {condition_id}: {e}{Style.RESET_ALL}")
            return []

    def get_trades_until(self, condition_id: str, entry_ts: datetime, page_size: int = 1000, max_pages: int | None = None):
        target = entry_ts.timestamp()

        if max_pages is None:
            max_pages = Config.MAX_TRADE_PAGES

        all_trades = []
        offset = 0

        for _ in range(max_pages):
            page = self.get_trades_for_market(condition_id, limit=page_size, offset=offset)
            if not page:
                break

            all_trades.extend(page)
            oldest = min(safe_trade_ts(t) for t in page) if page else 0.0
            if oldest <= target or len(page) < page_size:
                break

            offset += page_size
            if offset > Config.MAX_TRADE_OFFSET:
                break
            time.sleep(0.05)

        return all_trades

    def get_prices_history(self, token_id: str, fidelity: int = 1):
        try:
            r = requests.get(
                f"{Config.CLOB_HOST}/prices-history",
                params={"market": token_id, "interval": "max", "fidelity": fidelity},
                timeout=15,
            )
            r.raise_for_status()
            return r.json().get("history", [])
        except Exception:
            return []

    def get_last_trade_price(self, token_id: str):
        try:
            r = requests.get(
                f"{Config.CLOB_HOST}/last-trade-price",
                params={"token_id": token_id},
                timeout=10,
            )
            r.raise_for_status()
            return float(r.json().get("price", 0)) or None
        except Exception:
            return None


# ══════════════════════════════════════════════════════════════════════
#  BINANCE BTC SPOT  (1-min candles, free, no key)
# ══════════════════════════════════════════════════════════════════════

class BinanceBtcClient:
    def __init__(self):
        self.s = requests.Session()
        self.cache = {}

    def get_price_at(self, ts: datetime) -> float | None:
        key = ts.replace(second=0, microsecond=0).isoformat()
        if key in self.cache:
            return self.cache[key]

        start_ms = int(ts.replace(second=0, microsecond=0).timestamp() * 1000)
        try:
            r = self.s.get(
                "https://api.binance.com/api/v3/klines",
                params={
                    "symbol": "BTCUSDT",
                    "interval": "1m",
                    "startTime": start_ms,
                    "limit": 1,
                },
                timeout=10,
            )
            r.raise_for_status()
            candles = r.json()
            if candles:
                price = float(candles[0][4])
                self.cache[key] = price
                time.sleep(0.08)
                return price
        except Exception as e:
            print(f"{Fore.YELLOW}  Binance err: {e}{Style.RESET_ALL}")
        return None


# ══════════════════════════════════════════════════════════════════════
#  PARSING / STRATEGY
# ══════════════════════════════════════════════════════════════════════

def parse_market(raw: dict) -> dict | None:
    """Parse a Gamma market dict into our internal format."""
    try:
        question = raw.get("question", "")
        slug = raw.get("slug", "")
        if "BTC" not in question.upper() and not str(slug).startswith(Config.MARKET_SLUG_PREFIX):
            return None

        end_time = dateparser.parse(raw["endDate"])
        start_time = dateparser.parse(raw["startDate"])

        if end_time.tzinfo is None:
            end_time = end_time.replace(tzinfo=timezone.utc)
        else:
            end_time = end_time.astimezone(timezone.utc)

        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=timezone.utc)
        else:
            start_time = start_time.astimezone(timezone.utc)

        def extract_target_price(raw: dict, question: str) -> float | None:
            numeric_keys = [
                "targetPrice", "target_price", "strikePrice", "strike_price",
                "price", "btcPrice", "btc_price", "referencePrice", "reference_price",
                "initialValue", "initial_value", "threshold", "thresholdPrice",
            ]
            for key in numeric_keys:
                val = raw.get(key)
                if val in (None, "", 0, "0"):
                    continue
                try:
                    num = float(str(val).replace(",", ""))
                    if 1000 <= num <= 1000000:
                        return num
                except Exception:
                    pass

            def iter_texts(obj):
                if isinstance(obj, dict):
                    for v in obj.values():
                        yield from iter_texts(v)
                elif isinstance(obj, list):
                    for v in obj:
                        yield from iter_texts(v)
                elif isinstance(obj, str):
                    txt = obj.strip()
                    if txt:
                        yield txt

            text_candidates = [question] + list(iter_texts({
                "title": raw.get("title", ""),
                "subtitle": raw.get("subtitle", ""),
                "description": raw.get("description", ""),
                "groupItemTitle": raw.get("groupItemTitle", ""),
                "resolutionSource": raw.get("resolutionSource", ""),
                "rules": raw.get("rules", ""),
                "group": raw.get("groupItemTitle", ""),
                "raw": raw,
            }))

            seen = set()
            patterns = [
                r"(?:above|over|greater than|more than|below|under|less than|at or above|at or below|reach|touch|hits?|ends? above|ends? below|greater than or equal to|less than or equal to)\s*\$?\s*([0-9]{2,3}(?:,[0-9]{3})*(?:\.[0-9]+)?)",
                r"\$\s*([0-9]{2,3}(?:,[0-9]{3})*(?:\.[0-9]+)?)",
                r"(?:btc|bitcoin)[^0-9$]{0,20}\$?\s*([0-9]{2,3}(?:,[0-9]{3})*(?:\.[0-9]+)?)",
                r"\b([0-9]{5,6}(?:\.[0-9]+)?)\b",
            ]

            for txt in text_candidates:
                if txt in seen:
                    continue
                seen.add(txt)
                for pat in patterns:
                    for m in re.finditer(pat, str(txt), flags=re.IGNORECASE):
                        try:
                            num = float(m.group(1).replace(",", ""))
                            if 10000 <= num <= 1000000:
                                return num
                        except Exception:
                            pass
            return None

        target_price = extract_target_price(raw, question)

        def parse_maybe_json(value, default):
            if value is None:
                return default
            if isinstance(value, (list, dict)):
                return value
            if isinstance(value, str):
                s = value.strip()
                if not s:
                    return default
                try:
                    return json.loads(s)
                except Exception:
                    return default
            return default

        token_map = {}

        tokens_arr = raw.get("tokens") or []
        for t in tokens_arr:
            outcome = str(t.get("outcome", "")).strip().lower()
            tid = t.get("tokenId") or t.get("token_id") or t.get("clobTokenId") or t.get("id")
            try:
                price = float(t.get("price") or 0)
            except Exception:
                price = None

            if outcome in {"yes", "up"} and tid:
                token_map["yes"] = {"token_id": str(tid), "price": price}
            elif outcome in {"no", "down"} and tid:
                token_map["no"] = {"token_id": str(tid), "price": price}
            elif outcome and tid:
                token_map[outcome] = {"token_id": str(tid), "price": price}

        clob_ids = parse_maybe_json(raw.get("clobTokenIds"), [])
        outcomes = parse_maybe_json(raw.get("outcomes"), [])
        outcome_prices = parse_maybe_json(raw.get("outcomePrices"), [])

        if isinstance(clob_ids, list) and isinstance(outcomes, list) and clob_ids and outcomes:
            for i, outcome_name in enumerate(outcomes):
                outcome = str(outcome_name).strip().lower()
                if outcome == "up":
                    outcome = "yes"
                elif outcome == "down":
                    outcome = "no"

                tid = str(clob_ids[i]) if i < len(clob_ids) else None
                price = None
                if isinstance(outcome_prices, list) and i < len(outcome_prices):
                    try:
                        price = float(outcome_prices[i])
                    except Exception:
                        price = None

                if outcome in {"yes", "no"} and tid and outcome not in token_map:
                    token_map[outcome] = {"token_id": tid, "price": price}

        winning = str(raw.get("winningOutcome") or raw.get("resolvedOutcome") or "").strip().lower()
        if winning == "up":
            winning = "yes"
        elif winning == "down":
            winning = "no"

        if winning not in {"yes", "no"}:
            resolved_yes = token_map.get("yes", {}).get("price")
            resolved_no = token_map.get("no", {}).get("price")
            try:
                if resolved_yes is not None and float(resolved_yes) >= 0.99:
                    winning = "yes"
                elif resolved_no is not None and float(resolved_no) >= 0.99:
                    winning = "no"
            except Exception:
                pass

        if winning not in {"yes", "no"}:
            try:
                for i, outcome_name in enumerate(outcomes if isinstance(outcomes, list) else []):
                    if not (isinstance(outcome_prices, list) and i < len(outcome_prices)):
                        continue
                    px = float(outcome_prices[i])
                    out = str(outcome_name).strip().lower()
                    if out == "up":
                        out = "yes"
                    elif out == "down":
                        out = "no"
                    if out in {"yes", "no"} and px >= 0.99:
                        winning = out
                        break
            except Exception:
                pass

        return {
            "market_id": raw.get("id") or raw.get("conditionId"),
            "condition_id": raw.get("conditionId"),
            "slug": slug,
            "question": question,
            "start_time": start_time,
            "end_time": end_time,
            "target_price": target_price,
            "tokens": token_map,
            "winning": winning,
            "resolution_source": str(raw.get("resolutionSource") or "").strip(),
        }
    except Exception:
        return None


def get_entry_price(trades: list, entry_ts: datetime, token_id: str | None = None, no_token_id: str | None = None) -> float | None:
    """
    Reconstruct the YES price at or before entry_ts.

    Priority:
    1) latest market trade before entry, regardless of side
    2) explicit YES-token trades
    3) explicit NO-token trades converted to YES
    """
    if not trades:
        return None

    entry_unix = entry_ts.timestamp()

    def asset_id(t: dict) -> str:
        return str(t.get("asset") or t.get("asset_id") or t.get("token_id") or t.get("tokenId") or "")

    def outcome_name(t: dict) -> str:
        return str(t.get("outcome") or "").strip().lower()

    before = [t for t in trades if safe_trade_ts(t) <= entry_unix]
    if not before:
        return None

    latest_any = max(before, key=safe_trade_ts)
    out = outcome_name(latest_any)

    try:
        px = float(latest_any["price"])
    except Exception:
        px = None

    if px is not None:
        if out in {"yes", "up"}:
            return px
        if out in {"no", "down"}:
            return 1.0 - px

    if token_id:
        yes_before = [t for t in before if asset_id(t) == str(token_id)]
        if yes_before:
            try:
                return float(max(yes_before, key=safe_trade_ts)["price"])
            except Exception:
                pass

    if no_token_id:
        no_before = [t for t in before if asset_id(t) == str(no_token_id)]
        if no_before:
            try:
                return 1.0 - float(max(no_before, key=safe_trade_ts)["price"])
            except Exception:
                pass

    return None


def simulate(market: dict, entry_price: float, reference_spot: float | None) -> dict:
    """
    Apply entry conditions + simulate P&L.

    `entry_price` is the YES price at entry time. The strategy bets the leading side,
    so the price gate must be applied to the chosen side, not blindly to YES.
    """
    target_price = market["target_price"]
    winning = market["winning"]

    if entry_price >= 0.5:
        bet_outcome, bet_price = "yes", entry_price
    else:
        bet_outcome, bet_price = "no", 1.0 - entry_price

    if not (Config.MIN_SHARE_PRICE <= bet_price <= Config.MAX_SHARE_PRICE):
        return {
            "skipped": True,
            "reason": (
                f"{bet_outcome} price {bet_price:.2f} not in "
                f"[{Config.MIN_SHARE_PRICE},{Config.MAX_SHARE_PRICE}] (yes={entry_price:.2f})"
            ),
        }

    reference_diff = None
    reference_note = None
    if is_updown_market(market):
        reference_note = "n/a for up/down market"
    else:
        if target_price is None:
            if getattr(Config, "REQUIRE_BTC_TARGET", False):
                return {"skipped": True, "reason": "missing BTC target"}
            reference_note = "missing target"
        elif Config.REFERENCE_SOURCE == "none":
            reference_note = "disabled"
        else:
            if reference_spot is None:
                return {"skipped": True, "reason": f"missing {Config.REFERENCE_SOURCE} spot"}
            reference_diff = abs(reference_spot - target_price)
            if reference_diff < Config.MIN_BTC_PRICE_DIFF:
                return {"skipped": True, "reason": f"BTC diff ${reference_diff:.0f} < ${Config.MIN_BTC_PRICE_DIFF}"}

    shares = Config.STAKE_EUR / bet_price

    if winning not in {"yes", "no"}:
        return {"skipped": True, "reason": f"unknown winner ({winning or 'missing'})"}

    won = (bet_outcome == winning)

    if won:
        gross = shares * (1.0 - bet_price)
        fee = Config.STAKE_EUR * Config.FEE_RATE
        net_pnl = gross - fee
        exit_p = 1.0
        reason = "win"
    else:
        fee = Config.STAKE_EUR * Config.FEE_RATE
        if Config.STOP_LOSS_PCT is None:
            exit_p = 0.0
            gross = shares * (exit_p - bet_price)
            net_pnl = gross - fee
            reason = "expiry_loss"
        else:
            stop_p = bet_price * (1 - Config.STOP_LOSS_PCT)
            gross = shares * (stop_p - bet_price)
            net_pnl = gross - fee
            exit_p = stop_p
            reason = "stop_loss"

    return {
        "skipped": False,
        "market_id": market["market_id"],
        "slug": market["slug"],
        "question": market["question"][:70],
        "end_time": market["end_time"].isoformat(),
        "bet": bet_outcome,
        "bet_price": round(bet_price, 4),
        "target_btc": target_price,
        "reference_source": Config.REFERENCE_SOURCE,
        "reference_spot": round(reference_spot, 0) if reference_spot is not None else None,
        "reference_diff": round(reference_diff, 0) if reference_diff is not None else None,
        "reference_note": reference_note,
        "stake_eur": Config.STAKE_EUR,
        "shares": round(shares, 2),
        "won": won,
        "exit_price": round(exit_p, 4),
        "exit_reason": reason,
        "gross_pnl": round(gross, 2),
        "fee_eur": round(Config.STAKE_EUR * Config.FEE_RATE, 2),
        "net_pnl": round(net_pnl, 2),
    }


# ══════════════════════════════════════════════════════════════════════
#  DIAGNOSTIC
# ══════════════════════════════════════════════════════════════════════

def diagnose():
    print(f"\n{Fore.CYAN}Running diagnostics...{Style.RESET_ALL}\n")
    gamma = GammaClient()

    print("[1] Testing Gamma API...")
    resp = gamma._get(f"{Config.GAMMA_BASE}/markets", {"limit": 1})
    if resp is None:
        print(f"  {Fore.RED}✗ Gamma API unreachable. Check your internet / VPN.{Style.RESET_ALL}")
        return
    print(f"  {Fore.GREEN}✓ Gamma API reachable{Style.RESET_ALL}")

    print("[2] Testing CLOB API...")
    try:
        clob = ClobClient(Config.CLOB_HOST)
        ok = clob.get_ok()
        print(f"  {Fore.GREEN}✓ CLOB API: {ok}{Style.RESET_ALL}")
    except Exception as e:
        print(f"  {Fore.RED}✗ CLOB error: {e}{Style.RESET_ALL}")

    print("[3] Searching for BTC 5-min event slugs...")
    events = gamma.search_events("btc-updown-5m", limit=3)
    if events:
        payload = events if isinstance(events, dict) else {"events": events}
        for e in payload.get("events", [])[:3]:
            print(f"  slug: {e.get('slug')}  title: {e.get('title', '')[:50]}")
        for m in payload.get("markets", [])[:3]:
            print(f"  market slug: {m.get('slug')}  question: {m.get('question', '')[:50]}")
    else:
        print(f"  {Fore.YELLOW}No search hits found — trying broader search...{Style.RESET_ALL}")
        events2 = gamma.search_events("btc", limit=5)
        payload2 = events2 if isinstance(events2, dict) else {"events": events2}
        for e in payload2.get("events", [])[:5]:
            print(f"  slug: {e.get('slug')}  title: {e.get('title', '')[:50]}")
        for m in payload2.get("markets", [])[:5]:
            print(f"  market slug: {m.get('slug')}  question: {m.get('question', '')[:50]}")

    print("[4] Fetching one sample closed market via documented filters...")
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=2)
    sample_batch = gamma.get_btc_5m_markets(end_after=cutoff, end_before=now)

    if sample_batch:
        item = sample_batch[0]
        print(f"  {Fore.GREEN}✓ Sample market: {item.get('slug')} | winning: {item.get('winningOutcome')}{Style.RESET_ALL}")
        print(f"  tokens: {[t.get('outcome') for t in item.get('tokens', [])]}")
    else:
        print(f"  {Fore.RED}✗ No markets returned — API data window may be empty or prefix may be wrong.{Style.RESET_ALL}")
    print()


# ══════════════════════════════════════════════════════════════════════
#  DASHBOARD HELPERS
# ══════════════════════════════════════════════════════════════════════

def _fmt_pct(x):
    return "—" if pd.isna(x) else f"{x:.1%}"


def _fmt_eur(x):
    return "—" if pd.isna(x) else f"{x:+.2f}€"


def _metric_card(title: str, value: str, tone: str = "") -> str:
    cls = f"metric {tone}".strip()
    return f'<div class="{cls}"><div class="metric-title">{title}</div><div class="metric-value">{value}</div></div>'


def summarize_bucket(df: pd.DataFrame, group_col: str) -> pd.DataFrame:
    if group_col not in df.columns or df.empty:
        return pd.DataFrame()
    out = (
        df.groupby(group_col, dropna=False)
        .agg(
            trades=("won", "size"),
            wins=("won", "sum"),
            win_rate=("won", "mean"),
            avg_pnl=("net_pnl", "mean"),
            total_pnl=("net_pnl", "sum"),
            median_price=("bet_price", "median"),
        )
        .reset_index()
        .sort_values(["avg_pnl", "win_rate", "trades"], ascending=[False, False, False])
    )
    return out


def make_strategy_notes(df: pd.DataFrame) -> list[str]:
    notes = []
    min_samples = max(3, int(getattr(Config, "MIN_ANALYSIS_SAMPLES", 5)))

    price_summary = summarize_bucket(df, "price_band")
    price_summary = price_summary[price_summary["trades"] >= min_samples]
    if not price_summary.empty:
        best = price_summary.iloc[0]
        notes.append(
            f"Best entry-price band so far: {best['price_band']} with {int(best['trades'])} trades, "
            f"{best['win_rate']:.1%} win rate, and {_fmt_eur(best['avg_pnl'])} average P&L per trade."
        )
        weak = price_summary.sort_values(
            ["avg_pnl", "win_rate", "trades"], ascending=[True, True, False]
        ).iloc[0]
        if weak["avg_pnl"] < 0:
            notes.append(
                f"Weakest price band: {weak['price_band']} at {_fmt_eur(weak['avg_pnl'])} average P&L; "
                f"consider excluding it unless you have another confirming signal."
            )

    side_summary = summarize_bucket(df, "bet")
    side_summary = side_summary[side_summary["trades"] >= min_samples]
    if len(side_summary) >= 2:
        best_side = side_summary.iloc[0]
        worst_side = side_summary.iloc[-1]
        if best_side["avg_pnl"] > worst_side["avg_pnl"] + 1e-9:
            notes.append(
                f"The {best_side['bet'].upper()} side is outperforming {worst_side['bet'].upper()} "
                f"({_fmt_eur(best_side['avg_pnl'])} vs {_fmt_eur(worst_side['avg_pnl'])} average P&L)."
            )

    hour_summary = summarize_bucket(df, "entry_hour")
    hour_summary = hour_summary[hour_summary["trades"] >= min_samples]
    if not hour_summary.empty:
        best_hour = hour_summary.iloc[0]
        notes.append(
            f"Best UTC hour in this sample: {int(best_hour['entry_hour']):02d}:00 with {_fmt_pct(best_hour['win_rate'])} win rate "
            f"and {_fmt_eur(best_hour['avg_pnl'])} average P&L."
        )

    if not notes:
        notes.append(
            "Not enough executed trades yet for a strong recommendation. Increase the backtest range or relax the filters to gather a larger sample."
        )
    return notes


def build_dashboard(df: pd.DataFrame, markets_checked: int, skipped_count: int, skip_reasons: dict) -> str:
    if df.empty:
        html = f"""<!doctype html><html><head><meta charset='utf-8'><title>Polymarket Dashboard</title></head>
<body><h1>Polymarket Backtest Dashboard {SCRIPT_VERSION}</h1><p>No executed trades.</p></body></html>"""
        Path(Config.OUTPUT_HTML).write_text(html, encoding="utf-8")
        return Config.OUTPUT_HTML

    report = df.copy()
    report["end_time"] = pd.to_datetime(report["end_time"], utc=True, errors="coerce")
    report["entry_time"] = report["end_time"] - pd.to_timedelta(Config.ENTRY_MIDPOINT_SEC, unit="s")
    report["entry_hour"] = report["entry_time"].dt.hour
    report["cum_pnl"] = report["net_pnl"].cumsum()
    report["price_band"] = pd.cut(
        report["bet_price"],
        bins=[0, 0.56, 0.64, 0.72, 0.80, 0.88, 0.95, 1.01],
        include_lowest=True,
        right=True,
        labels=["≤0.56", "0.57–0.64", "0.65–0.72", "0.73–0.80", "0.81–0.88", "0.89–0.95", "0.96+"],
    ).astype(str)

    wins = int(report["won"].sum())
    losses = int((~report["won"]).sum())
    total = float(report["net_pnl"].sum())
    wr = float(report["won"].mean())
    avg_pnl = float(report["net_pnl"].mean())
    max_dd = float((report["cum_pnl"] - report["cum_pnl"].cummax()).min())

    price_summary = summarize_bucket(report, "price_band")
    side_summary = summarize_bucket(report, "bet")
    hour_summary = summarize_bucket(report, "entry_hour")
    reason_df = pd.DataFrame(
        sorted(skip_reasons.items(), key=lambda kv: kv[1], reverse=True),
        columns=["reason", "count"],
    )

    for table in [price_summary, side_summary, hour_summary]:
        if not table.empty:
            for col in ["win_rate"]:
                if col in table.columns:
                    table[col] = table[col].map(_fmt_pct)
            for col in ["avg_pnl", "total_pnl"]:
                if col in table.columns:
                    table[col] = table[col].map(_fmt_eur)

    recent_cols = [
        "entry_time", "slug", "bet", "bet_price", "won", "net_pnl",
        "reference_source", "reference_diff", "exit_reason",
    ]
    recent = report[recent_cols].sort_values("entry_time", ascending=False).head(25).copy()
    recent["entry_time"] = recent["entry_time"].dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    recent["won"] = recent["won"].map(lambda x: "WIN" if x else "LOSS")
    recent["net_pnl"] = recent["net_pnl"].map(_fmt_eur)

    notes = make_strategy_notes(report)

    css = """
    <style>
    body{font-family:Arial,Helvetica,sans-serif;background:#0f172a;color:#e2e8f0;margin:0;padding:24px;}
    .wrap{max-width:1200px;margin:0 auto;}
    h1,h2{margin:0 0 12px;}
    .sub{color:#94a3b8;margin-bottom:18px;}
    .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:16px 0 24px;}
    .metric{background:#111827;border:1px solid #1f2937;border-radius:14px;padding:16px;}
    .metric-title{font-size:12px;color:#94a3b8;text-transform:uppercase;letter-spacing:.05em;}
    .metric-value{font-size:28px;font-weight:700;margin-top:8px;}
    .positive .metric-value{color:#22c55e;}
    .negative .metric-value{color:#ef4444;}
    .panel{background:#111827;border:1px solid #1f2937;border-radius:16px;padding:18px;margin:0 0 18px;}
    table{width:100%;border-collapse:collapse;font-size:14px;}
    th,td{padding:10px;border-bottom:1px solid #1f2937;text-align:left;}
    th{color:#94a3b8;font-size:12px;text-transform:uppercase;letter-spacing:.05em;}
    .notes li{margin:10px 0;}
    .small{font-size:12px;color:#94a3b8;}
    </style>
    """

    html = f"""<!doctype html>
<html><head><meta charset='utf-8'><title>Polymarket Backtest Dashboard {SCRIPT_VERSION}</title>{css}</head>
<body><div class='wrap'>
<h1>Polymarket BTC 5-Min Backtest Dashboard {SCRIPT_VERSION}</h1>
<div class='sub'>Generated from the latest backtest run. Use this to spot which entry-price bands and trade directions have positive expectancy.</div>
<div class='grid'>
{_metric_card('Markets checked', str(markets_checked))}
{_metric_card('Skipped', str(skipped_count))}
{_metric_card('Trades executed', str(len(report)))}
{_metric_card('Win rate', _fmt_pct(wr), 'positive' if wr >= 0.5 else 'negative')}
{_metric_card('Total P&L', _fmt_eur(total), 'positive' if total >= 0 else 'negative')}
{_metric_card('Avg P&L / trade', _fmt_eur(avg_pnl), 'positive' if avg_pnl >= 0 else 'negative')}
{_metric_card('Wins / Losses', f'{wins} / {losses}')}
{_metric_card('Max drawdown', _fmt_eur(max_dd), 'negative')}
</div>

<div class='panel'><h2>Suggested strategy tweaks</h2><ul class='notes'>
{''.join(f'<li>{n}</li>' for n in notes)}
</ul><div class='small'>These suggestions are descriptive, not predictive. Buckets with tiny sample sizes should be treated cautiously.</div></div>

<div class='panel'><h2>Performance by entry-price band</h2>{price_summary.to_html(index=False, classes='table', border=0)}</div>
<div class='panel'><h2>Performance by side</h2>{side_summary.to_html(index=False, classes='table', border=0)}</div>
<div class='panel'><h2>Performance by entry hour (UTC)</h2>{hour_summary.to_html(index=False, classes='table', border=0)}</div>
<div class='panel'><h2>Top skip reasons</h2>{reason_df.to_html(index=False, classes='table', border=0) if not reason_df.empty else '<p>No skipped markets.</p>'}</div>
<div class='panel'><h2>Recent executed trades</h2>{recent.to_html(index=False, classes='table', border=0)}</div>
</div></body></html>"""

    Path(Config.OUTPUT_HTML).write_text(html, encoding="utf-8")
    return Config.OUTPUT_HTML


# ══════════════════════════════════════════════════════════════════════
#  MAIN BACKTEST
# ══════════════════════════════════════════════════════════════════════

def run_backtest():
    print(f"\n{Fore.YELLOW}{'═' * 66}")
    print(f"  POLYMARKET BTC 5-MIN BOT — BACKTESTER {SCRIPT_VERSION}")
    print(f"  ─────────────────────────────────────────────────────")
    print(f"  Slug prefix  : {Config.MARKET_SLUG_PREFIX}")
    print(f"  Entry window : {Config.ENTRY_WINDOW_MIN_SEC}–{Config.ENTRY_WINDOW_MAX_SEC}s before close")
    print(f"  Price gate   : {Config.MIN_SHARE_PRICE:.0%} – {Config.MAX_SHARE_PRICE:.0%}")

    if Config.REFERENCE_SOURCE == "chainlink":
        btc_filter_label = "Chainlink reference (auto-disabled for btc-updown-5m)"
    elif Config.REFERENCE_SOURCE == "binance":
        btc_filter_label = f">= ${Config.MIN_BTC_PRICE_DIFF} via Binance 1m"
    else:
        btc_filter_label = "disabled"

    print(f"  BTC diff     : {btc_filter_label}")
    stop_loss_label = "none" if Config.STOP_LOSS_PCT is None else f"-{Config.STOP_LOSS_PCT:.0%}"
    print(f"  Stop-loss    : {stop_loss_label}")
    print(f"  Stake        : €{Config.STAKE_EUR}")
    print(f"  Range        : last {Config.BACKTEST_DAYS} days")
    if Config.REFERENCE_SOURCE == "chainlink":
        print("  Note         : btc-updown-5m resolves on Chainlink BTC/USD begin vs end; target-diff gate is skipped for these markets")
    print(f"{'═' * 66}{Style.RESET_ALL}\n")

    gamma = GammaClient()
    prices = PriceClient()
    binance = BinanceBtcClient() if Config.REFERENCE_SOURCE == "binance" else None

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=Config.BACKTEST_DAYS)

    print(f"{Fore.CYAN}[1/4] Fetching closed BTC 5-min markets...{Style.RESET_ALL}")
    raw_markets = gamma.get_btc_5m_markets(end_after=cutoff, end_before=now)
    print(f"  → {len(raw_markets)} raw markets fetched")

    if not raw_markets:
        print(f"\n{Fore.RED}  No markets found!")
        print("  Run:  python polymarket_backtest.py --diagnose")
        print(f"  to check API connectivity and confirm the slug prefix.{Style.RESET_ALL}\n")
        return

    print(f"{Fore.CYAN}[2/4] Parsing market data...{Style.RESET_ALL}")
    markets = [m for m in (parse_market(r) for r in raw_markets) if m]
    print(f"  → {len(markets)} valid BTC markets parsed")

    print(f"{Fore.CYAN}[3/4] Reconstructing prices and evaluating strategy...{Style.RESET_ALL}\n")
    results, skipped_count = [], 0
    skip_reasons = {}

    for market in tqdm(markets, desc="Markets", colour="green"):
        end_ts = market["end_time"]
        entry_ts = end_ts - timedelta(seconds=Config.ENTRY_MIDPOINT_SEC)

        tokens = market.get("tokens", {})
        yes_info = tokens.get("yes") or tokens.get("up") or {}
        no_info = tokens.get("no") or tokens.get("down") or {}
        token_id = yes_info.get("token_id")

        if not token_id:
            skipped_count += 1
            skip_reasons["missing yes token id"] = skip_reasons.get("missing yes token id", 0) + 1
            if Config.VERBOSE:
                print(f"  {Fore.WHITE}SKIP  missing yes token id; parsed tokens={tokens}{Style.RESET_ALL}")
            continue

        condition_id = market.get("condition_id")
        trades = prices.get_trades_until(condition_id, entry_ts, page_size=1000, max_pages=8) if condition_id else []
        entry_price = get_entry_price(
            trades,
            entry_ts,
            token_id=token_id,
            no_token_id=no_info.get("token_id"),
        )

        if entry_price is None:
            snap = yes_info.get("price")
            if snap is not None:
                try:
                    snap = float(snap)
                    if 0.01 < snap < 0.99:
                        entry_price = snap
                except Exception:
                    pass

        if entry_price is None:
            skipped_count += 1
            skip_reasons["missing entry price"] = skip_reasons.get("missing entry price", 0) + 1
            if Config.VERBOSE:
                sample_assets = []
                sample_outcomes = []
                if trades:
                    sample_assets = list({
                        str(
                            t.get("asset")
                            or t.get("asset_id")
                            or t.get("token_id")
                            or t.get("tokenId")
                            or ""
                        )
                        for t in trades[:10]
                    })
                    sample_outcomes = list({str(t.get("outcome") or "") for t in trades[:10]})
                print(
                    f"  {Fore.WHITE}SKIP  no entry price "
                    f"(trades={len(trades)}, yes_token={token_id}, no_token={no_info.get('token_id')}, "
                    f"sample_assets={sample_assets[:4]}, sample_outcomes={sample_outcomes[:4]}){Style.RESET_ALL}"
                )
            continue

        reference_spot = binance.get_price_at(entry_ts) if binance is not None else None

        try:
            result = simulate(market, entry_price, reference_spot)
        except AssertionError as e:
            raise RuntimeError(f"{e} for {market['slug']} at {entry_ts.isoformat()}") from e

        if result.get("skipped"):
            skipped_count += 1
            skip_reasons[result["reason"]] = skip_reasons.get(result["reason"], 0) + 1
            if Config.VERBOSE:
                print(f"  {Fore.WHITE}SKIP  {result['reason']}{Style.RESET_ALL}")
            continue

        results.append(result)
        if Config.VERBOSE:
            c = Fore.GREEN if result["won"] else Fore.RED
            s = "WIN " if result["won"] else "LOSS"
            diff_label = (
                "$" + str(result["reference_diff"])
                if result["reference_diff"] is not None
                else result.get("reference_note", "missing")
            )
            print(
                f"  {c}{s}  price={result['bet_price']:.2f}  "
                f"pnl={result['net_pnl']:+.2f}€  "
                f"diff={diff_label}  "
                f"{result['slug']}{Style.RESET_ALL}"
            )

        time.sleep(0.12)

    print(f"\n{Fore.CYAN}[4/4] Results{Style.RESET_ALL}\n")

    if not results:
        print(f"{Fore.RED}  No trades matched conditions.")
        if skipped_count:
            print(f"  All {skipped_count} markets were skipped by filters or missing entry data.")
        print("  Suggestions:")
        if Config.REFERENCE_SOURCE == "binance":
            print(f"    • Lower MIN_BTC_PRICE_DIFF (currently ${Config.MIN_BTC_PRICE_DIFF})")
        elif Config.REFERENCE_SOURCE == "chainlink":
            print("    • For btc-updown-5m, the old target-diff filter is not applied because these are direction markets")
        else:
            print("    • Run with --reference-source binance if you want an external BTC reference-price filter")
        print(f"    • Widen price gate (currently {Config.MIN_SHARE_PRICE:.0%}–{Config.MAX_SHARE_PRICE:.0%})")
        print(f"    • Increase BACKTEST_DAYS (currently {Config.BACKTEST_DAYS})")
        if skip_reasons:
            top_reasons = sorted(skip_reasons.items(), key=lambda kv: kv[1], reverse=True)[:5]
            print("  Top skip reasons:")
            for reason, count in top_reasons:
                print(f"    • {count} × {reason}")
        print("    • Run with --verbose to see per-market skip reasons")
        print(f"    • Run --diagnose to verify API is returning data{Style.RESET_ALL}")
        return

    df = pd.DataFrame(results)
    wins = int(df["won"].sum())
    losses = int((~df["won"]).sum())
    wr = wins / len(df)
    total = df["net_pnl"].sum()

    std = df["net_pnl"].std()
    sharpe = 0.0 if pd.isna(std) or std == 0 else df["net_pnl"].mean() / std

    max_dd = (df["net_pnl"].cumsum() - df["net_pnl"].cumsum().cummax()).min()

    avg_win = df.loc[df["won"], "net_pnl"].mean()
    avg_loss = df.loc[~df["won"], "net_pnl"].mean()
    avg_win = 0.0 if pd.isna(avg_win) else avg_win
    avg_loss = 0.0 if pd.isna(avg_loss) else avg_loss

    print(f"{Fore.YELLOW}{'═' * 66}")
    print(f"  RESULTS — {len(df)} trades over {Config.BACKTEST_DAYS} days")
    print(f"{'═' * 66}{Style.RESET_ALL}")
    print(f"  {'Markets checked:':<30} {len(markets)}")
    print(f"  {'Skipped / no data:':<30} {skipped_count}")
    print(f"  {'Trades executed:':<30} {len(df)}")
    print(f"  {'Wins:':<30} {Fore.GREEN}{wins}{Style.RESET_ALL}")
    print(f"  {'Losses:':<30} {Fore.RED}{losses}{Style.RESET_ALL}")
    print(f"  {'Win rate:':<30} {Fore.CYAN}{wr:.1%}{Style.RESET_ALL}")
    print(f"  {'Avg win:':<30} {Fore.GREEN}+{avg_win:.2f}€{Style.RESET_ALL}")
    print(f"  {'Avg loss:':<30} {Fore.RED}{avg_loss:.2f}€{Style.RESET_ALL}")
    print(f"  {'Total P&L:':<30} {Fore.GREEN if total > 0 else Fore.RED}{total:+.2f}€{Style.RESET_ALL}")
    print(f"  {'Avg P&L / day:':<30} {total / Config.BACKTEST_DAYS:+.2f}€")
    print(f"  {'Max drawdown:':<30} {Fore.RED}{max_dd:.2f}€{Style.RESET_ALL}")
    print(f"  {'Sharpe (naive):':<30} {sharpe:.2f}")
    print(f"{'═' * 66}\n")

    df.to_csv(Config.OUTPUT_CSV, index=False)
    print(f"{Fore.GREEN}✓ Full trade log → {Config.OUTPUT_CSV}{Style.RESET_ALL}")

    dashboard_path = build_dashboard(df, len(markets), skipped_count, skip_reasons)
    print(f"{Fore.GREEN}✓ Dashboard → {dashboard_path}{Style.RESET_ALL}\n")


# ══════════════════════════════════════════════════════════════════════
#  ENTRY POINT
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--backtest-days", type=float, dest="backtest_days")
    parser.add_argument("--stop-loss-pct", type=float, dest="stop_loss_pct", help="Example: 0.40 for 40%%")
    parser.add_argument("--no-stop-loss", action="store_true", help="Disable stop-loss and hold losers to expiry")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--require-btc-target", action="store_true", help="Skip markets where the BTC target price cannot be parsed")
    parser.add_argument("--allow-missing-btc-target", action="store_true", help="Do not skip markets just because the BTC target price is missing")
    parser.add_argument("--reference-source", choices=["chainlink", "binance", "none"], default=None, help="Source for the underlying BTC reference price used by the diff filter")
    parser.add_argument("--use-binance-spot", action="store_true", help="Compatibility alias for --reference-source binance")
    parser.add_argument("--no-binance-spot", action="store_true", help="Compatibility alias for --reference-source none")
    args = parser.parse_args()

    if args.backtest_days is not None:
        Config.BACKTEST_DAYS = args.backtest_days

    if args.stop_loss_pct is not None:
        if not (0 < args.stop_loss_pct < 1):
            raise SystemExit("--stop-loss-pct must be between 0 and 1, e.g. 0.40")
        Config.STOP_LOSS_PCT = args.stop_loss_pct

    if args.no_stop_loss:
        Config.STOP_LOSS_PCT = None

    if args.require_btc_target:
        Config.REQUIRE_BTC_TARGET = True
    if args.allow_missing_btc_target:
        Config.REQUIRE_BTC_TARGET = False

    if args.reference_source is not None:
        Config.REFERENCE_SOURCE = args.reference_source
    if args.use_binance_spot:
        Config.REFERENCE_SOURCE = "binance"
    if args.no_binance_spot:
        Config.REFERENCE_SOURCE = "none"

    if args.verbose:
        Config.VERBOSE = True
    if args.quiet:
        Config.VERBOSE = False

    if args.diagnose:
        diagnose()
    else:
        run_backtest()