from __future__ import annotations

import csv
import io
import json
import math
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from dateutil import parser as dateparser

from pm_bot.config import Config

_log_lock = threading.Lock()
_csv_lock = threading.Lock()

# Comprehensive analytical CSV schema for live & dry-run trading
LIVE_CSV_HEADER: tuple[str, ...] = (
    "ts_utc",
    "mode",
    "action",
    "strategy",
    "market_slug",
    "condition_id",
    "side",
    "token_id",
    "secs_to_close",
    "price",
    "bid",
    "ask",
    "spread",
    "bid_size",
    "ask_size",
    "micro_price",
    "ofi",
    "btc_spot",
    "btc_twap_60s",
    "btc_target",
    "btc_signed_diff",
    "rv_per_sqrt_sec",
    "model_prob",
    "meta_prob",
    "net_edge",
    "shares_requested",
    "matched_shares",
    "usdc_amount",
    "est_fee_usdc",
    "pnl_usdc",
    "cum_pnl_today_usdc",
    "order_id",
    "status",
    "reason_or_note",
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def dt_to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def parse_iso(s: str) -> datetime:
    dt = dateparser.parse(str(s))
    if dt is None:
        raise ValueError(f"Cannot parse timestamp: {s!r}")
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def today_utc_str() -> str:
    return utc_now().strftime("%Y-%m-%d")


def sf(x: Any, default: Optional[float] = None) -> Optional[float]:
    if x in (None, ""):
        return default
    try:
        v = float(x)
        if math.isnan(v) or math.isinf(v):
            return default
        return v
    except (TypeError, ValueError):
        return default


def normalize_epoch_sec(raw_ts: Any) -> float:
    """Convert epoch seconds, milliseconds (>1e12), microseconds (>1e15), or ISO string to float UTC seconds."""
    if raw_ts in (None, ""):
        return 0.0
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if val > 1e15:
            return val / 1_000_000.0
        if val > 1e12:
            return val / 1_000.0
        return val
    s = str(raw_ts).strip()
    if not s:
        return 0.0
    try:
        val = float(s)
        if val > 1e15:
            return val / 1_000_000.0
        if val > 1e12:
            return val / 1_000.0
        return val
    except ValueError:
        try:
            return parse_iso(s).timestamp()
        except Exception:
            return 0.0


def parse_maybe_json(value: Any, default: Any) -> Any:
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


def floor_to_tick(price: float, tick: float) -> float:
    t = tick if tick and tick > 0 else 0.01
    return math.floor((price + 1e-12) / t) * t


def ceil_to_tick(price: float, tick: float) -> float:
    t = tick if tick and tick > 0 else 0.01
    return math.ceil((price - 1e-12) / t) * t


def round_tick(price: float, tick: float) -> float:
    t = tick if tick and tick > 0 else 0.01
    decimals = max(0, int(round(-math.log10(t)))) if t < 1 else 2
    return round(round(price / t) * t, max(decimals, 4))


def parse_gamma_btc_market(raw: dict[str, Any], slug_prefix: str | None = None) -> Optional[dict[str, Any]]:
    """Normalize a Polymarket Gamma market dict into consistent fields."""
    try:
        prefix = slug_prefix or Config.MARKET_SLUG_PREFIX
        slug = str(raw.get("slug") or "")
        question = str(raw.get("question") or "")
        if not slug.startswith(prefix) and "BTC" not in question.upper():
            return None

        end_raw = raw.get("endDate") or raw.get("endDateIso")
        end_time: Optional[datetime] = parse_iso(str(end_raw)) if end_raw else None

        # On Polymarket `btc-updown-5m-{unix_ts}`, `endDate` is the authoritative close timestamp
        # (`slug_ts + 300`), while `startDate` is often market-creation time (~24h earlier).
        if end_time is not None and slug.startswith("btc-updown-5m-"):
            start_time = end_time - timedelta(seconds=Config.BTC_5M_WINDOW_SEC)
        elif end_time is None and slug.startswith(f"{prefix}-"):
            slug_epoch = int(slug.split("-")[-1])
            start_time = datetime.fromtimestamp(slug_epoch, tz=timezone.utc)
            end_time = start_time + timedelta(seconds=Config.BTC_5M_WINDOW_SEC)
        elif end_time is not None:
            ev_start = raw.get("eventStartTime") or raw.get("startTime")
            if ev_start:
                cand = parse_iso(str(ev_start))
                # Guard against 24h-early creation timestamps on 5-minute markets
                if 60 <= (end_time - cand).total_seconds() <= 900:
                    start_time = cand
                else:
                    start_time = end_time - timedelta(seconds=Config.BTC_5M_WINDOW_SEC)
            else:
                start_time = end_time - timedelta(seconds=Config.BTC_5M_WINDOW_SEC)
        else:
            return None

        target_price = extract_btc_target_price(raw, question)

        token_map: dict[str, dict[str, Any]] = {}
        for t in raw.get("tokens") or []:
            if not isinstance(t, dict):
                continue
            outcome = str(t.get("outcome") or "").strip().lower()
            tid = (
                t.get("positionId")
                or t.get("position_id")
                or t.get("tokenId")
                or t.get("token_id")
                or t.get("clobTokenId")
                or t.get("id")
            )
            px = sf(t.get("price"))
            if outcome in {"yes", "up"} and tid:
                token_map["yes"] = {"token_id": str(tid), "price": px}
            elif outcome in {"no", "down"} and tid:
                token_map["no"] = {"token_id": str(tid), "price": px}

        # Polymarket Protocol v2 uses `positionIds` when `version` is 2/"v2"; CTF v1 uses `clobTokenIds`
        ver = str(raw.get("version") or "").strip().lower()
        if ver in {"2", "v2"}:
            token_ids = parse_maybe_json(raw.get("positionIds"), []) or parse_maybe_json(raw.get("clobTokenIds"), [])
        else:
            token_ids = parse_maybe_json(raw.get("clobTokenIds"), []) or parse_maybe_json(raw.get("positionIds"), [])
        outcomes = parse_maybe_json(raw.get("outcomes"), [])
        outcome_prices = parse_maybe_json(raw.get("outcomePrices"), [])

        if isinstance(token_ids, list) and isinstance(outcomes, list):
            for idx, name in enumerate(outcomes):
                norm = str(name).strip().lower()
                if norm == "up":
                    norm = "yes"
                elif norm == "down":
                    norm = "no"
                tid = str(token_ids[idx]) if idx < len(token_ids) else None
                px = sf(outcome_prices[idx]) if isinstance(outcome_prices, list) and idx < len(outcome_prices) else None
                if norm in {"yes", "no"} and tid and norm not in token_map:
                    token_map[norm] = {"token_id": tid, "price": px}

        winning = str(raw.get("winningOutcome") or raw.get("resolvedOutcome") or "").strip().lower()
        if winning == "up":
            winning = "yes"
        elif winning == "down":
            winning = "no"
        if winning not in {"yes", "no"}:
            yes_px = sf(token_map.get("yes", {}).get("price"))
            no_px = sf(token_map.get("no", {}).get("price"))
            if yes_px is not None and yes_px >= 0.99:
                winning = "yes"
            elif no_px is not None and no_px >= 0.99:
                winning = "no"

        return {
            "market_id": str(raw.get("id") or raw.get("conditionId") or ""),
            "condition_id": str(raw.get("conditionId") or raw.get("condition_id") or ""),
            "slug": slug,
            "question": question,
            "start_time": start_time,
            "end_time": end_time,
            "target_price": target_price,
            "tokens": token_map,
            "winning": winning if winning in {"yes", "no"} else "",
            "volume_usdc": sf(raw.get("volumeNum") or raw.get("volume"), 0.0) or 0.0,
            "liquidity_usdc": sf(raw.get("liquidityNum") or raw.get("liquidity"), 0.0) or 0.0,
            "resolution_source": str(raw.get("resolutionSource") or "").strip(),
            "closed": bool(raw.get("closed", False)),
        }
    except Exception:
        return None


def extract_btc_target_price(raw: dict[str, Any], question: str = "") -> Optional[float]:
    numeric_keys = (
        "targetPrice",
        "target_price",
        "priceToBeat",
        "price_to_beat",
        "strikePrice",
        "strike_price",
        "referencePrice",
        "reference_price",
        "initialValue",
        "initial_value",
    )
    for k in numeric_keys:
        v = raw.get(k)
        if v not in (None, "", 0, "0"):
            num = sf(str(v).replace(",", ""))
            if num is not None and 5_000 <= num <= 1_000_000:
                return num

    events = raw.get("events")
    if isinstance(events, list):
        for ev in events:
            if isinstance(ev, dict):
                meta = ev.get("eventMetadata") or ev.get("metadata") or {}
                if isinstance(meta, dict):
                    for k in numeric_keys:
                        num = sf(str(meta.get(k, "")).replace(",", ""))
                        if num is not None and 5_000 <= num <= 1_000_000:
                            return num

    texts = [
        question,
        str(raw.get("title") or ""),
        str(raw.get("subtitle") or ""),
        str(raw.get("description") or ""),
        str(raw.get("groupItemTitle") or ""),
    ]
    patterns = (
        r"(?:price to beat|target|above|below|over|under)\s*[:$]?\s*\$?\s*([0-9]{2,3}(?:,[0-9]{3})+(?:\.[0-9]+)?)",
        r"\$\s*([0-9]{2,3}(?:,[0-9]{3})+(?:\.[0-9]+)?)",
    )
    for txt in texts:
        for pat in patterns:
            m = re.search(pat, txt, flags=re.IGNORECASE)
            if m:
                num = sf(m.group(1).replace(",", ""))
                if num is not None and 10_000 <= num <= 1_000_000:
                    return num
    return None


def log(msg: str) -> None:
    ts = utc_now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts} UTC] {msg}"
    with _log_lock:
        print(line, flush=True)
        try:
            p = Path(Config.CONSOLE_LOG_FILE)
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def audit(event: str, **fields: Any) -> None:
    payload = {"ts_utc": dt_to_iso(utc_now()), "event": event, **fields}
    try:
        p = Path(Config.AUDIT_JSONL)
        p.parent.mkdir(parents=True, exist_ok=True)
        with _log_lock:
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(payload, default=str, ensure_ascii=False) + "\n")
    except Exception:
        pass


def ensure_live_csv(csv_path: Optional[str] = None) -> Path:
    path = Path(csv_path or Config.LIVE_TRADES_CSV)
    path.parent.mkdir(parents=True, exist_ok=True)
    want = list(LIVE_CSV_HEADER)
    if not path.exists() or path.stat().st_size == 0:
        with path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(want)
        return path

    with path.open("r", encoding="utf-8", newline="") as f:
        first = f.readline()
    try:
        existing = next(csv.reader(io.StringIO(first)))
    except Exception:
        existing = []
    if existing != want:
        bak = path.with_name(f"{path.stem}_backup_{int(time.time())}.csv")
        path.rename(bak)
        with path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(want)
    return path


def append_live_csv(row_fields: dict[str, Any], csv_path: Optional[str] = None) -> None:
    with _csv_lock:
        path = ensure_live_csv(csv_path)
        row = []
        for col in LIVE_CSV_HEADER:
            if col == "ts_utc" and col not in row_fields:
                val = dt_to_iso(utc_now())
            else:
                val = row_fields.get(col, "")
            row.append("" if val is None else val)
        with path.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(row)
