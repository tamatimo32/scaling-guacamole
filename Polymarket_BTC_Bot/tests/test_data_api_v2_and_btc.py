from __future__ import annotations

from pm_bot.clients.btc_price_client import BtcPriceClient
from pm_bot.clients.data_api_v2 import PolymarketDataApiV2Client
from pm_bot.utils import normalize_epoch_sec


def test_microsecond_and_millisecond_timestamp_normalization():
    # Post-Jan-2025 Binance Vision microsecond timestamp
    assert int(normalize_epoch_sec(1735689600000000)) == 1735689600
    # Classic REST millisecond timestamp
    assert int(normalize_epoch_sec(1735689600000)) == 1735689600
    # Polymarket v2 epoch second timestamp
    assert int(normalize_epoch_sec(1735689600)) == 1735689600


def test_binance_1s_kline_parser_and_twap_rv():
    rows = []
    base_us = 1764800000 * 1_000_000
    for i in range(120):
        px = 85000.0 + (i * 0.5)
        rows.append([
            base_us + i * 1_000_000,
            str(px), str(px + 1), str(px - 1), str(px),
            "0.5", base_us + i * 1_000_000 + 999999, "42500", "12", "0.25", "21250", "0",
        ])
    df = BtcPriceClient.parse_kline_rows_to_df(rows, symbol="BTCUSDC")
    enriched = BtcPriceClient.enrich_1s_features(df)
    assert len(enriched) == 120
    assert "twap_60s" in enriched.columns
    assert "rv_60s_per_sqrt_sec" in enriched.columns
    # Last 60 closes are 85000 + 0.5 * [60..119] => mean = 85000 + 0.5 * 89.5 = 85044.75
    assert abs(float(enriched.iloc[-1]["twap_60s"]) - 85044.75) < 1e-6
    assert float(enriched.iloc[-1]["rv_60s_per_sqrt_sec"]) > 0.0


def test_data_api_v2_cursor_pagination(monkeypatch):
    client = PolymarketDataApiV2Client()
    pages = {
        None: {
            "data": [
                {"condition_id": "0xabc", "token_id": "1", "side": "BUY", "price": 0.62, "size": 25, "timestamp": 1764800250},
                {"condition_id": "0xabc", "token_id": "1", "side": "BUY", "price": 0.58, "size": 10, "timestamp": 1764800200},
            ],
            "pagination": {"has_more": True, "next_cursor": "CUR_PAGE_2"},
        },
        "CUR_PAGE_2": {
            "data": [
                {"condition_id": "0xabc", "token_id": "2", "side": "SELL", "price": 0.45, "size": 15, "timestamp": 1764800100},
            ],
            "pagination": {"has_more": False, "next_cursor": None},
        },
    }

    seen_params = []

    def fake_get(path, params=None, retries=4):
        assert path == "/trades"
        assert "offset" not in (params or {})  # Retired v1 offset must never be sent!
        assert params["condition"] == "0xabc"
        seen_params.append(dict(params))
        return pages[params.get("cursor")]

    monkeypatch.setattr(client, "_get", fake_get)
    trades = client.fetch_market_trades("0xabc", min_ts_sec=1764800050)
    assert len(trades) == 3
    # Sorted oldest -> newest for chronological tick replay
    assert [t["timestamp"] for t in trades] == [1764800100, 1764800200, 1764800250]
    assert seen_params[1]["cursor"] == "CUR_PAGE_2"
    assert "limit" not in seen_params[1]  # v2 cursor carries its own page size


def test_gamma_deterministic_closed_slug_discovery_and_24h_start_date_guard(monkeypatch):
    from datetime import datetime, timezone
    from pm_bot.clients.gamma_client import GammaClient

    gamma = GammaClient()
    # Real Polymarket shape: slug uses window START (1775181000), endDate is +300s (1775181300),
    # while startDate is 24h earlier when the market object was created.
    mock_markets = {
        "/markets/slug/btc-updown-5m-1775181000": {
            "id": "9991",
            "conditionId": "0xcond9991",
            "slug": "btc-updown-5m-1775181000",
            "question": "Bitcoin Up or Down - April 2, 9:50PM-9:55PM ET",
            "startDate": "2026-04-02T01:58:12Z",
            "endDate": "2026-04-03T01:55:00Z",
            "closed": True,
            "outcomes": '["Up", "Down"]',
            "outcomePrices": '["1", "0"]',
            "clobTokenIds": '["tok_up", "tok_down"]',
        }
    }

    def fake_get(path, params=None, retries=3, allow_404=False):
        return mock_markets.get(path)

    monkeypatch.setattr(gamma, "_get", fake_get)
    found = gamma.get_closed_btc_5m_markets(
        end_after=datetime.fromtimestamp(1775181000, tz=timezone.utc),
        end_before=datetime.fromtimestamp(1775181600, tz=timezone.utc),
        show_progress=False,
    )
    assert len(found) == 1
    m = found[0]
    assert int(m["end_time"].timestamp()) == 1775181300
    assert int(m["start_time"].timestamp()) == 1775181000  # Exact 300s window, NOT 24h-early startDate!
    assert m["winning"] == "yes"


def test_btc_self_healing_rv_and_out_of_order_kline_merge(monkeypatch):
    import time
    import pandas as pd

    btc = BtcPriceClient(symbol="BTCUSDC", use_polybolt=False)
    now_sec = int(time.time())
    # Simulate a sparse buffer (only 2 samples 20s apart, which previously yielded rv_60s=None)
    btc._sec_buffer.append((now_sec - 25, 51000.0))
    btc._sec_buffer.append((now_sec - 1, 51015.0))

    calls = []

    def fake_fetch_klines(start_dt, end_dt, symbol=None):
        calls.append((start_dt, end_dt))
        pts = [
            {"ts_utc_sec": now_sec - 40 + i, "close": 51000.0 + (i % 5) * 2.5}
            for i in range(40)
        ]
        return pd.DataFrame(pts)

    monkeypatch.setattr(btc, "fetch_klines_1s_rest", fake_fetch_klines)
    twap, rv = btc.get_rolling_twap_and_rv(window_sec=60)
    assert len(calls) == 1
    assert twap is not None and twap > 50990.0
    assert rv is not None and rv > 0.0
    # Ensure out-of-order merge healed the gap cleanly in strictly ascending timestamp order
    secs = [t for (t, _) in btc._sec_buffer]
    assert secs == sorted(set(secs))
    assert len(secs) >= 40


def test_gamma_active_markets_ttl_cache(monkeypatch):
    import time
    from datetime import datetime, timezone
    from pm_bot.clients.gamma_client import GammaClient, utc_5m_window_end_ts

    gamma = GammaClient()
    end_ts = utc_5m_window_end_ts(int(time.time()))
    start_ts = end_ts - 300
    end_iso = datetime.fromtimestamp(end_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    http_hits = 0

    def fake_get_by_slug(slug, *, include_closed=True):
        nonlocal http_hits
        http_hits += 1
        if slug.endswith(str(start_ts)):
            return {
                "id": "m1",
                "conditionId": "0xc1",
                "slug": slug,
                "endDate": end_iso,
                "closed": False,
            }
        return None

    monkeypatch.setattr(gamma, "get_market_by_slug", fake_get_by_slug)
    first = gamma.get_active_btc_5m_markets(cache_ttl_sec=20.0)
    hits_after_first = http_hits
    second = gamma.get_active_btc_5m_markets(cache_ttl_sec=20.0)
    assert len(first) == 1 and len(second) == 1
    assert http_hits == hits_after_first  # 0 extra HTTP calls on hot-window cache hit!


def test_market_ws_price_change_and_tick_size_change_guard():
    from pm_bot.clients.clob_ws import MarketWsClient

    ws = MarketWsClient()
    # 1. `tick_size_change` on an uninitialized token must NOT mark `last_update_ts` fresh
    ws._handle_msg({
        "event_type": "tick_size_change",
        "asset_id": "tok_yes",
        "new_tick_size": "0.001",
        "timestamp": "1796396935",
    })
    b0 = ws.get_live_book("tok_yes")
    assert b0 is not None
    assert b0.midpoint is None
    assert b0.tick_size == 0.001
    assert b0.last_update_ts == 0.0  # Ensures REST fallback is NOT skipped!

    # 2. Polymarket `price_change` nested `price_changes` list updates top-of-book & timestamp
    ws._handle_msg({
        "event_type": "price_change",
        "market": "0xcond",
        "price_changes": [
            {"asset_id": "tok_yes", "best_bid": "0.48", "best_ask": "0.51", "side": "BUY"},
        ],
        "timestamp": "1796396936",
    })
    b1 = ws.get_live_book("tok_yes")
    assert b1 is not None
    assert b1.best_bid == 0.48 and b1.best_ask == 0.51
    assert abs((b1.midpoint or 0.0) - 0.495) < 1e-9
    assert b1.last_update_ts > 0.0


def test_stale_opening_ask_size_cleared_on_price_level_move_and_l2_sweep():
    from pm_bot.clients.clob_ws import MarketWsClient, sweep_asks_for_usdc

    ws = MarketWsClient()
    # Initial opening book 5 minutes early has tiny 5-share quote at $0.99
    ws._handle_msg({
        "event_type": "book",
        "asset_id": "tok_yes",
        "bids": [{"price": "0.01", "size": "5"}],
        "asks": [{"price": "0.99", "size": "5"}],
        "timestamp": "1796405100",
    })
    assert ws.get_live_book("tok_yes").best_ask_size == 5.0

    # Later `price_change` moves best_ask to $0.48 without explicit level size:
    # stale 5.0 size from $0.99 must NOT carry over to $0.48!
    ws._handle_msg({
        "event_type": "price_change",
        "price_changes": [{"asset_id": "tok_yes", "best_bid": "0.47", "best_ask": "0.48"}],
        "timestamp": "1796405310",
    })
    b = ws.get_live_book("tok_yes")
    assert b.best_ask == 0.48
    assert b.best_ask_size is None

    # Multi-level L2 FOK sweep up to worst_price=0.50 fills $10 cleanly even when level-1 ($0.48) only has 10 shares ($4.80)
    asks = [
        {"price": "0.48", "size": "10"},
        {"price": "0.49", "size": "150"},
        {"price": "0.52", "size": "500"},
    ]
    sh, spent, avg_px, avail = sweep_asks_for_usdc(asks, usdc_budget=10.0, worst_price=0.50)
    assert abs(spent - 10.0) < 1e-9
    assert sh > 20.5  # 10 sh @ 0.48 ($4.80) + 10.6122 sh @ 0.49 ($5.20)
    assert 0.48 < avg_px < 0.49
    assert abs(avail - (10 * 0.48 + 150 * 0.49)) < 1e-6


def test_dynamic_ws_subscribe_unsubscribe_and_watchdog(tmp_path, monkeypatch):
    import json
    import time
    import pytest
    from pm_bot.clients.clob_ws import MarketWsClient
    from pm_bot.config import Config

    monkeypatch.setattr(Config, "AUDIT_JSONL", str(tmp_path / "ws_wd_audit.jsonl"))
    monkeypatch.setattr(Config, "CONSOLE_LOG_FILE", str(tmp_path / "ws_wd_console.log"))
    sent_payloads = []

    class DummySock:
        def __init__(self):
            self.closed = False

        def send(self, data: str):
            sent_payloads.append(json.loads(data))

        def close(self):
            self.closed = True

    ws = MarketWsClient()
    sock = DummySock()
    ws.ws = sock
    ws.subscribed_token_ids = {"tok_init_1", "tok_init_2"}

    # 1. Dynamic rollover subscription must use `"operation": "subscribe"` (NOT `"type": "market"`)
    assert ws.ensure_assets_subscribed(["tok_init_1", "tok_new_3"]) is True
    assert sent_payloads[-1] == {
        "assets_ids": ["tok_new_3"],
        "operation": "subscribe",
        "custom_feature_enabled": True,
    }
    # Repeat call on already-subscribed tokens returns False and sends nothing
    assert ws.ensure_assets_subscribed(["tok_new_3"]) is False
    assert len(sent_payloads) == 1

    # 2. Pruning stale tokens sends `"operation": "unsubscribe"`
    ws.prune_stale_tokens({"tok_new_3"}, max_cached_tokens=1)
    assert sent_payloads[-1] == {
        "assets_ids": ["tok_init_1", "tok_init_2"],
        "operation": "unsubscribe",
    }
    assert ws.subscribed_token_ids == {"tok_new_3"}

    # 3. Stale-book watchdog triggers even when PONG keeps `last_msg_ts` fresh
    ws.last_msg_ts = time.time()
    ws.last_book_ts = time.time() - (Config.MARKET_WS_STALE_BOOK_SEC + 5.0)
    ws.last_stale_action_ts = 0.0
    ws._watchdog_recover_if_stale()
    assert ws.stale_resubscribe_count == 1
    assert sent_payloads[-1]["operation"] == "subscribe"

    ws.stale_resubscribe_count = Config.MARKET_WS_MAX_STALE_RESUBS - 1
    ws.last_stale_action_ts = 0.0
    with pytest.raises(RuntimeError, match="watchdog triggered reconnect"):
        ws._watchdog_recover_if_stale()


def test_bb_adx_edge_preserving_worst_buy():
    import time
    from pm_bot.models import BtcSnapshot, LiveBook
    from pm_bot.strategies.bb_adx_strategy import BbAdxStrategy

    strat = BbAdxStrategy()
    now_ts = time.time()
    mkt = {
        "slug": "btc-updown-5m-1796409900",
        "tokens": {"yes": {"token_id": "t_yes"}, "no": {"token_id": "t_no"}},
    }
    yb = LiveBook(token_id="t_yes", best_bid=0.58, best_ask=0.60, tick_size=0.01, last_update_ts=now_ts, source_event="book")
    nb = LiveBook(token_id="t_no", best_bid=0.39, best_ask=0.41, tick_size=0.01, last_update_ts=now_ts, source_event="book")
    # Strong structural lead (+110 USD with moderate rv) -> high YES model_prob (~0.82+) and >15c net edge
    btc = BtcSnapshot(
        ts_utc="2026-12-05T00:00:00Z",
        spot_price=50110.0,
        twap_60s=50105.0,
        target_price=50000.0,
        rv_60s_per_sqrt_sec=0.00018,
    )
    d = strat.evaluate_entry(mkt, yb, nb, btc, secs_to_close=70.0)
    assert d is not None
    assert d.side == "yes"
    # High-edge trade allows up to +6c slippage (0.66) instead of dying at 0.62 on a 3c live tick!
    assert d.worst_buy >= 0.65
    assert d.worst_buy <= 0.78


def test_crossed_book_invalidation_and_rest_sync():
    import time
    from pm_bot.clients.clob_ws import MarketWsClient
    from pm_bot.models import LiveBook

    # 1. Direct LiveBook crossed guard: best_bid=0.84 > best_ask=0.66 must NOT report spread=0.0!
    crossed = LiveBook(token_id="t1", best_bid=0.84, best_ask=0.66, last_update_ts=time.time())
    assert crossed.is_crossed is True
    assert crossed.midpoint is None
    assert crossed.spread is None

    # 2. One-sided WS delta jumping bid past cached ask invalidates stale ask immediately
    ws = MarketWsClient()
    ws._handle_msg({
        "event_type": "book",
        "asset_id": "tok_yes",
        "bids": [{"price": "0.64", "size": "50"}],
        "asks": [{"price": "0.66", "size": "50"}],
        "timestamp": "1796480000",
    })
    ws.books["tok_yes"].ofi_accum = 12.5
    ws._handle_msg({
        "event_type": "price_change",
        "price_changes": [{"asset_id": "tok_yes", "best_bid": "0.83"}],
        "timestamp": "1796480002",
    })
    b1 = ws.get_live_book("tok_yes")
    assert b1.best_bid == 0.83
    assert b1.best_ask is None  # Stale 0.66 ask invalidated!

    # 3. Explicit empty ask (`""`) in price_change clears ask instead of preserving old quote
    ws._handle_msg({
        "event_type": "price_change",
        "price_changes": [{"asset_id": "tok_yes", "best_bid": "0.70", "best_ask": "0.72"}],
    })
    assert ws.get_live_book("tok_yes").best_ask == 0.72
    ws._handle_msg({
        "event_type": "price_change",
        "price_changes": [{"asset_id": "tok_yes", "best_bid": "0.70", "best_ask": ""}],
    })
    assert ws.get_live_book("tok_yes").best_ask is None

    # 4. Syncing from fresh REST L2 book updates quotes while preserving rolling OFI
    prev_ofi = ws.get_live_book("tok_yes").ofi_accum
    ws.sync_from_rest_book(
        LiveBook(token_id="tok_yes", best_bid=0.83, best_ask=0.85, best_bid_size=100.0, best_ask_size=120.0, last_update_ts=time.time())
    )
    b2 = ws.get_live_book("tok_yes")
    assert b2.best_bid == 0.83 and b2.best_ask == 0.85
    assert abs(b2.ofi_accum - prev_ofi) < 1e-9


def test_fetch_market_books_binary_desync_and_quiet_refresh():
    import time
    from pm_bot.execution.live_engine import LiveBotEngine
    from pm_bot.models import LiveBook

    eng = LiveBotEngine.__new__(LiveBotEngine)
    from pm_bot.clients.clob_ws import MarketWsClient

    eng.market_ws = MarketWsClient()

    class StubTrader:
        def __init__(self):
            self.calls = []

        def get_live_book_rest(self, tid):
            self.calls.append(tid)
            if tid == "ty":
                return LiveBook(token_id="ty", best_bid=0.82, best_ask=0.84, last_update_ts=time.time(), source_event="rest_fallback")
            return LiveBook(token_id="tn", best_bid=0.16, best_ask=0.18, last_update_ts=time.time(), source_event="rest_fallback")

    eng.trader = StubTrader()
    mkt = {"tokens": {"yes": {"token_id": "ty"}, "no": {"token_id": "tn"}}}

    # Case A: Fresh WS books (<2s old), EXCEPT YES ask lagged at 0.66 while NO is already 0.16/0.18 -> binary_desync!
    now_ts = time.time()
    eng.market_ws.books["ty"] = LiveBook(token_id="ty", best_bid=0.64, best_ask=0.66, ofi_accum=5.0, last_update_ts=now_ts, source_event="price_change")
    eng.market_ws.books["tn"] = LiveBook(token_id="tn", best_bid=0.16, best_ask=0.18, ofi_accum=-3.0, last_update_ts=now_ts, source_event="price_change")

    yb, nb, ws_degraded = eng.fetch_market_books(mkt)
    assert ws_degraded is True
    assert yb.best_ask == 0.84 and nb.best_ask == 0.18
    assert yb.ofi_accum == 5.0
    # And WS cache was immediately healed from REST!
    assert eng.market_ws.get_live_book("ty").best_ask == 0.84

    # Case B: Calm market where WS quotes are valid (0.83 + 0.17 = 1.00) and simply >2.0s quiet -> refreshes REST WITHOUT ws_degraded!
    eng.trader.calls.clear()
    eng.market_ws.books["ty"].last_update_ts = now_ts - 3.0
    eng.market_ws.books["tn"].last_update_ts = now_ts - 3.0
    yb2, nb2, ws_degraded2 = eng.fetch_market_books(mkt)
    assert len(eng.trader.calls) == 2
    assert ws_degraded2 is False


def test_mode_and_strategy_file_isolation_and_balance_cache(tmp_path, monkeypatch):
    import json
    from pm_bot.clients.trader import RedeemManager, Trader
    from pm_bot.config import Config
    from pm_bot.execution.live_engine import LiveBotEngine
    from pm_bot.strategies.base import create_strategy

    try:
        # 1. Mode + Strategy path separation: every (DRY_RUN|LIVE, strategy) pair has isolated files
        Config.bind_runtime_files(True, "meta_ens")
        assert Config.STATE_FILE.endswith("dry_run_meta_ens_state.json")
        assert Config.LIVE_TRADES_CSV.endswith("dry_run_meta_ens_trades.csv")
        assert Config.AUDIT_JSONL.endswith("dry_run_meta_ens_audit.jsonl")
        assert Config.CONSOLE_LOG_FILE.endswith("dry_run_console.log") is False
        assert Config.CONSOLE_LOG_FILE.endswith("dry_run_meta_ens_console.log")

        Config.set_strategy("bb_adx")
        assert Config.STATE_FILE.endswith("dry_run_bb_adx_state.json")
        assert Config.LIVE_TRADES_CSV.endswith("dry_run_bb_adx_trades.csv")
        assert Config.CONSOLE_LOG_FILE.endswith("dry_run_bb_adx_console.log")

        Config.set_dry_run(False)
        assert Config.STATE_FILE.endswith("real_live_bb_adx_state.json")
        assert Config.LIVE_TRADES_CSV.endswith("real_live_bb_adx_trades.csv")
        assert Config.CONSOLE_LOG_FILE.endswith("real_live_bb_adx_console.log")

        Config.set_strategy("meta_ens")
        assert Config.STATE_FILE.endswith("real_live_meta_ens_state.json")
        assert Config.LIVE_TRADES_CSV.endswith("real_live_meta_ens_trades.csv")

        # 2. Cross-mode AND cross-strategy state guards
        Config.CONSOLE_LOG_FILE = str(tmp_path / "test_console.log")
        Config.AUDIT_JSONL = str(tmp_path / "test_audit.jsonl")
        fake_state = tmp_path / "contaminated_state.json"
        fake_state.write_text(
            json.dumps(
                {
                    "day_utc": "2026-12-05",
                    "mode": "DRY_RUN",
                    "strategy": "meta_ens",
                    "realized_pnl_today": 12.07,
                    "realized_pnl_total": 50.0,
                    "traded_slugs": ["s1"],
                }
            ),
            encoding="utf-8",
        )
        Config.STATE_FILE = str(fake_state)
        eng = LiveBotEngine.__new__(LiveBotEngine)
        eng.strategy = create_strategy("meta_ens")
        st_live = eng._load_state()
        assert st_live.mode == "LIVE"
        assert st_live.strategy == "meta_ens"
        assert st_live.realized_pnl_total == 0.0
        assert st_live.traded_slugs == []

        # Same mode (LIVE), wrong strategy (bb_adx state read by meta_ens engine) -> also rejected!
        fake_state.write_text(
            json.dumps(
                {
                    "day_utc": "2026-12-05",
                    "mode": "LIVE",
                    "strategy": "bb_adx",
                    "realized_pnl_today": -9.98,
                    "realized_pnl_total": -9.98,
                    "traded_slugs": ["s_bb"],
                }
            ),
            encoding="utf-8",
        )
        st_strat_isolated = eng._load_state()
        assert st_strat_isolated.strategy == "meta_ens"
        assert st_strat_isolated.realized_pnl_total == 0.0
        assert st_strat_isolated.traded_slugs == []

        # 3. Trader in-memory USDC balance cache (0ms hit, adjust on spend, invalidate on redeem)
        tr = Trader(require_auth=False)
        tr.authenticated = True
        rpc_calls = []

        class StubClob:
            def get_balance_allowance(self, params):
                rpc_calls.append(1)
                return {"balance": "31000000"}  # $31.00 USDC.e

        tr.client = StubClob()
        assert tr.get_balance_usdc(force_refresh=True) == 31.00
        assert len(rpc_calls) == 1
        assert tr.get_balance_usdc() == 31.00
        assert len(rpc_calls) == 1  # Served from 0ms memory cache!

        tr.adjust_cached_balance(-5.00)
        assert tr.get_balance_usdc() == 26.00
        assert len(rpc_calls) == 1

        tr.invalidate_balance_cache()
        assert tr.get_balance_usdc() == 31.00
        assert len(rpc_calls) == 2

        # 4. Builder key env alias resolution
        monkeypatch.delenv("BUILDER_KEY", raising=False)
        monkeypatch.setenv("POLY_BUILDER_API_KEY", "bk_test")
        monkeypatch.setenv("POLY_BUILDER_SECRET", "bs_test")
        monkeypatch.setenv("POLY_BUILDER_PASSPHRASE", "bp_test")
        assert RedeemManager._resolve_builder_creds() == ("bk_test", "bs_test", "bp_test")
    finally:
        Config.bind_runtime_files(True, "meta_ens")


def test_live_fok_instant_fill_and_risk_breakers(tmp_path):
    import threading
    import time
    from datetime import datetime, timedelta, timezone
    from pm_bot.clients.clob_ws import MarketWsClient
    from pm_bot.config import Config
    from pm_bot.execution.live_engine import LiveBotEngine
    from pm_bot.models import LiveBook, RuntimeState, TradeDecision

    orig_state = Config.STATE_FILE
    orig_csv = Config.LIVE_TRADES_CSV
    orig_log = Config.CONSOLE_LOG_FILE
    orig_audit = Config.AUDIT_JSONL
    orig_consec = Config.MAX_CONSECUTIVE_LOSSES
    orig_daily = Config.MAX_DAILY_LOSS_USDC
    try:
        Config.set_dry_run(False)
        Config.STATE_FILE = str(tmp_path / "real_live_state.json")
        Config.LIVE_TRADES_CSV = str(tmp_path / "real_live_trades.csv")
        Config.CONSOLE_LOG_FILE = str(tmp_path / "real_live_console.log")
        Config.AUDIT_JSONL = str(tmp_path / "real_live_audit.jsonl")
        Config.MAX_CONSECUTIVE_LOSSES = 2
        Config.MAX_DAILY_LOSS_USDC = 10.0

        eng = LiveBotEngine.__new__(LiveBotEngine)
        eng._state_lock = threading.Lock()
        eng.state = RuntimeState(day_utc="2026-12-05", mode="LIVE")
        eng._portfolio_ref_usdc = 31.0
        eng._last_portfolio_check_ts = 0.0
        eng._unredeemed_win_until_ts = 0.0
        eng.market_ws = MarketWsClient()

        class DummyTelegram:
            enabled = False
            def notify_entry(self, **kw): pass
            def notify_alert(self, **kw): pass

        class DummyReconciler:
            def ensure_market_subscription(self, cid): pass

        class StubLiveTrader:
            authenticated = True
            def __init__(self):
                self.bal = 31.0
                self.mode = "instant_match"
            def get_balance_usdc(self, *, force_refresh=False):
                return self.bal
            def adjust_cached_balance(self, delta):
                self.bal = round(self.bal + delta, 2)
            def buy_market(self, token_id, usdc_amount, worst_price, order_type):
                if self.mode == "instant_match":
                    return {"success": True, "orderID": "0xfill1", "status": "matched", "takingAmount": "7812500", "makingAmount": "5000000"}
                return {"success": True, "orderID": "0xunm1", "status": "delayed"}
            def get_order(self, oid):
                return {"status": "canceled", "size_matched": "0"}
            def get_live_book_rest(self, tid):
                return LiveBook(token_id=tid, best_bid=0.79, best_ask=0.81, last_update_ts=time.time(), source_event="rest_fallback")

        eng.telegram = DummyTelegram()
        eng.reconciler = DummyReconciler()
        eng.trader = StubLiveTrader()

        mkt = {
            "slug": "btc-updown-5m-1796510000",
            "market_id": "m1",
            "condition_id": "0xcond1",
            "end_time": datetime.now(timezone.utc) + timedelta(seconds=70),
        }
        dec = TradeDecision(
            side="yes", token_id="ty1", bid=0.63, ask=0.64, tick=0.01, worst_buy=0.68,
            stake_usdc=5.0, est_shares=7.8125, stop_price=0.0, strategy_name="bb_adx",
            secs_to_close=70.0, yes_mid=0.635, no_mid=0.365, yes_spread=0.01, no_spread=0.01,
            model_prob=0.76, net_edge=0.11,
        )

        # A. Synchronous FOK match confirms in <0.1s (no 20s wait!) and updates $31 -> $26 balance cache
        t0 = time.time()
        assert eng.place_entry(mkt, dec) is True
        assert (time.time() - t0) < 0.25
        assert eng.trader.bal == 26.0
        assert eng.get_position().filled_shares == 7.8125

        # B. Unmatched delayed order polls REST at 0.5s, exits in <0.9s (not 20s!), and syncs fresh 0.81 REST book into WS
        eng.set_position(None)
        eng.trader.mode = "delayed_cancel"
        mkt2 = dict(mkt, slug="btc-updown-5m-1796510300")
        t1 = time.time()
        assert eng.place_entry(mkt2, dec) is False
        assert (time.time() - t1) < 1.2
        assert eng.market_ws.get_live_book("ty1").best_ask == 0.81

        # C. 2 consecutive $5 losses halt LIVE mode cleanly at -$10.00
        assert eng.check_risk_limits() is True
        eng.record_pnl(-5.0)
        assert eng.check_risk_limits() is True
        eng.record_pnl(-5.0)
        assert eng.check_risk_limits() is False
        assert eng.state.halted is True
    finally:
        Config.set_dry_run(True)
        Config.STATE_FILE = orig_state
        Config.LIVE_TRADES_CSV = orig_csv
        Config.CONSOLE_LOG_FILE = orig_log
        Config.AUDIT_JSONL = orig_audit
        Config.MAX_CONSECUTIVE_LOSSES = orig_consec
        Config.MAX_DAILY_LOSS_USDC = orig_daily


def test_polymarket_2026_unified_sdk_relayer_and_builder(tmp_path, monkeypatch):
    from decimal import Decimal
    from types import SimpleNamespace
    from pm_bot.clients.data_api_v2 import PolymarketDataApiV2Client
    from pm_bot.clients.trader import (
        RedeemManager,
        Trader,
        _normalize_creds,
        resolve_builder_code,
        resolve_relayer_api_key_creds,
    )
    from pm_bot.config import Config

    monkeypatch.setattr(Config, "CONSOLE_LOG_FILE", str(tmp_path / "sdk_console.log"))
    monkeypatch.setattr(Config, "AUDIT_JSONL", str(tmp_path / "sdk_audit.jsonl"))

    # 1. ApiKeyCreds (.key) normalization for UserChannelReconciler & PolyBolt
    creds_obj = SimpleNamespace(key="clob-uuid-key", secret="sec123", passphrase="pass123")
    assert _normalize_creds(creds_obj) == {
        "api_key": "clob-uuid-key",
        "secret": "sec123",
        "passphrase": "pass123",
    }

    # 2. Relayer API Key auto-resolution via GET /relayer/api/keys
    test_pk = "0x" + ("11" * 32)
    funder_addr = "0x2222222222222222222222222222222222222222"
    monkeypatch.setenv("RELAYER_API_KEY", "01967c03-b8c8-7000-8f68-8b8eaec6fd3d")
    monkeypatch.delenv("RELAYER_API_KEY_ADDRESS", raising=False)

    seen_headers = []

    class FakeRelayerSession:
        def get(self, url, headers=None, timeout=4):
            seen_headers.append((url, dict(headers or {})))
            cand = (headers or {}).get("RELAYER_API_KEY_ADDRESS", "")
            if cand.lower() == funder_addr.lower():
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: [{"apiKey": "01967c03-b8c8-7000-8f68-8b8eaec6fd3d", "address": funder_addr}],
                )
            return SimpleNamespace(status_code=401, json=lambda: {"error": "invalid authorization"})

    r_key, r_addr = resolve_relayer_api_key_creds(
        private_key=test_pk,
        funder_address=funder_addr,
        verify_remote=True,
        session=FakeRelayerSession(),  # type: ignore[arg-type]
    )
    assert r_key == "01967c03-b8c8-7000-8f68-8b8eaec6fd3d"
    assert r_addr == funder_addr
    assert len(seen_headers) == 2  # probed signer first (401), then matched funder (200)!

    # 3. 2026 Builder Code validation (`0x` + 64 hex chars)
    valid_bcode = "0x" + ("ab" * 32)
    monkeypatch.setenv("BUILDER_CODE", valid_bcode)
    assert resolve_builder_code() == valid_bcode
    monkeypatch.setenv("BUILDER_CODE", "not-a-valid-hex-builder-code")
    assert resolve_builder_code() is None

    # 4. Unified SecureClient execution, balance, order lookup & gasless redemption
    placed_orders = []
    redeemed_cids = []

    class StubUnifiedSecureClient:
        _is_unified_polymarket_client = True
        _is_secure_polymarket_client = True

        def get_balance_allowance(self, *, asset_type, asset_id=None, token_id=None):
            return SimpleNamespace(balance=31_000_000, allowances={"0xrouter": 100_000_000})

        def place_market_order(
            self,
            *,
            asset_id=None,
            token_id=None,
            side,
            amount=None,
            shares=None,
            max_price=None,
            min_price=None,
            order_type="FAK",
            builder_code=None,
        ):
            placed_orders.append(
                {
                    "asset_id": asset_id,
                    "side": side,
                    "amount": amount,
                    "max_price": max_price,
                    "order_type": order_type,
                    "builder_code": builder_code,
                }
            )
            if asset_id == "tok_reject":
                return SimpleNamespace(ok=False, code="fok_not_filled", message="FOK killed")
            return SimpleNamespace(
                ok=True,
                order_id="0xord_v2",
                status="matched",
                making_amount=Decimal("5.00"),
                taking_amount=Decimal("8.00"),
                trade_ids=("t1",),
                transactions_hashes=("0xtx1",),
            )

        def get_order(self, *, order_id):
            return SimpleNamespace(
                id=order_id,
                status="matched",
                price=Decimal("0.625"),
                original_size=Decimal("8.0"),
                size_matched=Decimal("8.0"),
                associate_trades=("t1",),
            )

        def redeem_positions(self, *, condition_id=None, market_id=None, position_id=None, metadata=None):
            redeemed_cids.append(condition_id)
            return SimpleNamespace(
                transaction_hash="0xredeemtx123",
                wait=lambda: SimpleNamespace(transaction_hash="0xredeemtx123", transaction_id="relayer-1"),
            )

    tr = Trader(require_auth=False)
    tr.authenticated = True
    tr.client = StubUnifiedSecureClient()
    tr.wallet_type = "DEPOSIT_WALLET"
    tr.relayer_auth_mode = "relayer_api_key(0x222222...)"
    tr.builder_code = valid_bcode

    assert tr.get_balance_usdc(force_refresh=True) == 31.00

    ok_resp = tr.buy_market("tok_v2_up", 5.0, 0.65)
    assert ok_resp["success"] is True
    assert ok_resp["orderID"] == "0xord_v2"
    assert ok_resp["takingAmount"] == "8.00"
    assert placed_orders[-1]["builder_code"] == valid_bcode
    assert placed_orders[-1]["order_type"] == "FOK"

    rej_resp = tr.buy_market("tok_reject", 5.0, 0.65)
    assert rej_resp["success"] is False
    assert rej_resp["code"] == "fok_not_filled"

    oinfo = tr.get_order("0xord_v2")
    assert oinfo["size_matched"] == "8.0"

    try:
        Config.set_dry_run(False)
        Config.CONSOLE_LOG_FILE = str(tmp_path / "sdk_console.log")
        Config.AUDIT_JSONL = str(tmp_path / "sdk_audit.jsonl")
        tr.adjust_cached_balance(-5.0)
        assert tr.get_balance_usdc() == 26.0
        rm = RedeemManager(tr, PolymarketDataApiV2Client())
        assert "READY (Unified SDK" in rm.status_summary()
        assert rm.try_redeem("0xcond1234567890abcdef", "btc-updown-5m-test") is True
        assert redeemed_cids == ["0xcond1234567890abcdef"]
        assert tr.get_balance_usdc() == 31.0  # Cache invalidated by redemption -> refreshed!
    finally:
        Config.set_dry_run(True)


def test_prewarm_ws_preflight_and_fak_min_depth_guard(tmp_path):
    import threading
    import time
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from pm_bot.clients.clob_ws import MarketWsClient
    from pm_bot.clients.trader import OrderType, Trader
    from pm_bot.config import Config
    from pm_bot.execution.live_engine import LiveBotEngine
    from pm_bot.models import LiveBook, TradeDecision

    # 1. Fix #1: Trader.prewarm_market warms SecureClient metadata + secure_clob socket once per slug
    meta_calls = []
    ok_pings = []

    class FakeMetaCache:
        def resolve_market(self, ctx, *, token_id):
            meta_calls.append(("market", token_id))

        def resolve_builder_taker_fee_rate(self, ctx, *, builder_code):
            meta_calls.append(("builder", builder_code))

    class FakeSecClob:
        def get_json(self, path):
            ok_pings.append(path)
            return {"ok": "OK"}

    class FakeSecureClient:
        _is_unified_polymarket_client = True
        _is_secure_polymarket_client = True

        def __init__(self):
            self._ctx = SimpleNamespace(order_metadata=FakeMetaCache(), secure_clob=FakeSecClob())

    tr = Trader(require_auth=False)
    tr.authenticated = True
    tr.builder_code = "0x" + ("cd" * 32)
    tr.client = FakeSecureClient()

    sample_mkt = {
        "slug": "btc-updown-5m-1796520000",
        "market_id": "m_pw",
        "condition_id": "0xcond_pw",
        "tokens": {"yes": {"token_id": "ty_pw"}, "no": {"token_id": "tn_pw"}},
        "end_time": datetime.now(timezone.utc) + timedelta(seconds=80),
    }
    assert tr.prewarm_market(sample_mkt) is True
    assert len(meta_calls) == 2
    assert ok_pings == ["/ok"]
    # Second call for the same 5-minute slug is a 0ms cache hit with zero extra network calls
    assert tr.prewarm_market(sample_mkt) is True
    assert len(meta_calls) == 2
    assert len(ok_pings) == 1

    # 2. Fix #2 & Fix #3: Pre-flight WS ask jump guard, $2.00 FAK min-depth guard, and partial FAK fill accounting
    orig_state = Config.STATE_FILE
    orig_csv = Config.LIVE_TRADES_CSV
    orig_log = Config.CONSOLE_LOG_FILE
    orig_audit = Config.AUDIT_JSONL
    try:
        Config.set_dry_run(False)
        Config.STATE_FILE = str(tmp_path / "real_live_state.json")
        Config.LIVE_TRADES_CSV = str(tmp_path / "real_live_trades.csv")
        Config.CONSOLE_LOG_FILE = str(tmp_path / "real_live_console.log")
        Config.AUDIT_JSONL = str(tmp_path / "real_live_audit.jsonl")

        eng = LiveBotEngine.__new__(LiveBotEngine)
        eng._state_lock = threading.Lock()
        eng.state = eng._load_state()
        eng.market_ws = MarketWsClient()
        eng.telegram = SimpleNamespace(notify_entry=lambda **kw: None, notify_alert=lambda **kw: None)
        eng.reconciler = SimpleNamespace(ensure_market_subscription=lambda cid: None)

        sent_orders = []

        class StubFakTrader:
            authenticated = True

            def __init__(self):
                self.bal = 31.0

            def get_balance_usdc(self, *, force_refresh=False):
                return self.bal

            def adjust_cached_balance(self, delta):
                self.bal = round(self.bal + delta, 2)

            def buy_market(self, token_id, usdc_amount, worst_price, order_type):
                sent_orders.append((token_id, usdc_amount, worst_price, order_type))
                # Partial FAK fill: 6.0 shares @ $0.64 = $3.84 spent out of $5.00 requested
                return {
                    "success": True,
                    "orderID": "0xfak_partial",
                    "status": "matched",
                    "takingAmount": "6.0",
                    "makingAmount": "3.84",
                }

        eng.trader = StubFakTrader()

        dec = TradeDecision(
            side="no",
            token_id="tn_pw",
            bid=0.61,
            ask=0.62,
            tick=0.01,
            worst_buy=0.64,
            stake_usdc=5.0,
            est_shares=8.0645,
            stop_price=0.0,
            strategy_name="bb_adx",
            secs_to_close=72.0,
            yes_mid=0.38,
            no_mid=0.62,
            yes_spread=0.01,
            no_spread=0.01,
            model_prob=0.71,
            net_edge=0.078,
        )

        # Case A: WS already jumped ask to 0.76 (> worst_buy 0.64) -> aborts in 0ms without sending HTTP POST
        eng.market_ws.sync_from_rest_book(
            LiveBook(token_id="tn_pw", best_bid=0.74, best_ask=0.76, best_ask_size=25.0, last_update_ts=time.time())
        )
        assert eng.place_entry(sample_mkt, dec) is False
        assert len(sent_orders) == 0

        # Case B: Ask is right at cap 0.64 with only 1.0 share ($0.64 < $2.00 min) -> blocks dust fill
        eng.market_ws.sync_from_rest_book(
            LiveBook(token_id="tn_pw", best_bid=0.62, best_ask=0.64, best_ask_size=1.0, last_update_ts=time.time())
        )
        assert eng.place_entry(sample_mkt, dec) is False
        assert len(sent_orders) == 0

        # Case C: Healthy depth ($6.40 >= $2.00) -> fires OrderType.FAK and records exact $3.84 partial fill!
        eng.market_ws.sync_from_rest_book(
            LiveBook(token_id="tn_pw", best_bid=0.62, best_ask=0.63, best_ask_size=10.0, last_update_ts=time.time())
        )
        assert eng.place_entry(sample_mkt, dec) is True
        assert len(sent_orders) == 1
        assert sent_orders[0][3] == OrderType.FAK
        assert eng.trader.bal == 27.16  # 31.00 - 3.84 exact partial spend
        assert eng.get_position().filled_shares == 6.0
    finally:
        Config.set_dry_run(True)
        Config.STATE_FILE = orig_state
        Config.LIVE_TRADES_CSV = orig_csv
        Config.CONSOLE_LOG_FILE = orig_log
        Config.AUDIT_JSONL = orig_audit


def test_ws_excess_server_lag_clock_skew_safe_and_quote_only_freshness(tmp_path, monkeypatch):
    import json
    import time
    from pm_bot.clients.clob_ws import MarketWsClient
    from pm_bot.config import Config
    from pm_bot.models import LiveBook

    monkeypatch.setattr(Config, "CONSOLE_LOG_FILE", str(tmp_path / "ws_console.log"))
    monkeypatch.setattr(Config, "AUDIT_JSONL", str(tmp_path / "ws_audit.jsonl"))
    monkeypatch.setattr(Config, "WS_MAX_EXCESS_EVENT_LAG_SEC", 1.0)

    ws = MarketWsClient()
    reconnected_reasons = []
    ws.force_reconnect = lambda reason="": reconnected_reasons.append(reason)  # type: ignore[method-assign]

    # Host local clock is +5.0s ahead of server clock (normal NTP skew): should calibrate cleanly with 0 disconnects
    now_local = time.time()
    server_now_ms = int((now_local - 5.0) * 1000)
    ws._handle_msg(
        {
            "event_type": "book",
            "asset_id": "tok_lag",
            "timestamp": str(server_now_ms),
            "bids": [{"price": "0.52", "size": "40"}],
            "asks": [{"price": "0.54", "size": "40"}],
        }
    )
    assert reconnected_reasons == []
    b0 = ws.get_live_book("tok_lag")
    assert b0 is not None and b0.best_ask == 0.54

    # Simulate a genuine 1.85s server-side buffered frame (`server_now - 1.85s` -> excess_lag > 1.0s):
    # stale quote must be rejected and force_reconnect triggered!
    delayed_ms = int((now_local - 5.0 - 1.85) * 1000)
    ws._handle_msg(
        {
            "event_type": "price_change",
            "timestamp": str(delayed_ms),
            "price_changes": [{"asset_id": "tok_lag", "best_bid": "0.61", "best_ask": "0.63"}],
        }
    )
    assert len(reconnected_reasons) == 1
    assert reconnected_reasons[0].startswith("ws_server_lag:")
    assert ws.get_live_book("tok_lag").best_ask == 0.54  # Delayed 0.63 quote was NOT applied!

    # `tick_size_change` must update tick_size WITHOUT refreshing stale last_update_ts or overwriting rest_fallback
    stale_ts = now_local - 4.0
    ws.sync_from_rest_book(
        LiveBook(
            token_id="tok_tick",
            best_bid=0.48,
            best_ask=0.50,
            tick_size=0.01,
            last_update_ts=stale_ts,
            source_event="rest_fallback",
        )
    )
    ws._handle_msg({"event_type": "tick_size_change", "asset_id": "tok_tick", "new_tick_size": "0.001"})
    bt = ws.get_live_book("tok_tick")
    assert bt.tick_size == 0.001
    assert bt.last_update_ts == stale_ts
    assert bt.source_event == "rest_fallback"


def test_btc_background_htf_cache_and_live_meta_ens_features():
    import time
    from pm_bot.clients.btc_price_client import BtcPriceClient

    btc = BtcPriceClient()
    now_sec = int(time.time())
    base_ts = now_sec - 1700  # 1700s of recent 1-second BTC + volume history
    with btc._lock:
        for i in range(1700):
            t = base_ts + i
            px = 68_000.0 + 12.0 * ((i // 60) % 10) + (2.5 if (i % 5 == 0) else -0.5)
            btc._sec_buffer.append((t, px))
            btc._vol_buffer[t] = (1.8, 1.15)

    def _fake_bg_binance_get(path, params=None, timeout=5):
        interval = (params or {}).get("interval", "1m")
        step_ms = 60_000 if interval == "1m" else 300_000
        end_open_ms = ((now_sec * 1000) // step_ms - 85) * step_ms
        bars = []
        for idx in range(86):
            o_ms = end_open_ms + idx * step_ms
            c_px = 68_000.0 + 4.0 * idx
            bars.append([o_ms, str(c_px - 5.0), str(c_px + 8.0), str(c_px - 9.0), str(c_px), str(22.0 + (idx % 7))])
        return bars

    cached_htf = btc._compute_htf_bar_cache(_fake_bg_binance_get)
    with btc._lock:
        btc._tf_cached_row = cached_htf
        btc._tf_cache_minute = now_sec // 60
        btc._tf_cache_wall_ts = time.time()

    # Forbid any synchronous HTTP inside get_live_indicator_frame() on the hot entry path!
    btc.session.get = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Unexpected sync HTTP in hot path!"))  # type: ignore[method-assign]

    t0 = time.perf_counter()
    df = btc.get_live_indicator_frame(spot_price=68_095.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 25.0
    assert not df.empty
    row = df.iloc[-1]
    for col in (
        "rv_300s_per_sqrt_sec",
        "rbv_300s_per_sqrt_sec",
        "lm_jump_15s",
        "lm_jump_60s",
        "btc_tfi_30s",
        "vol_z_1m",
        "b5m_bb_bw_bps",
        "tf15s_adx",
        "tf1m_adx",
        "tf5m_adx",
    ):
        assert col in df.columns
        assert row[col] == row[col]
    assert float(row["btc_tfi_30s"]) > 0.0
    assert float(row["b5m_bb_bw_bps"]) > 0.0


def test_crash_through_abort_rest_expiry_and_settlement_safety(tmp_path, monkeypatch):
    import threading
    import time
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from pm_bot.clients.clob_ws import MarketWsClient
    from pm_bot.clients.data_api_v2 import PolymarketDataApiV2Client
    from pm_bot.clients.trader import Trader
    from pm_bot.config import Config
    from pm_bot.execution.live_engine import LiveBotEngine
    from pm_bot.models import BtcSnapshot, LiveBook, LivePosition, TradeDecision
    from pm_bot.strategies.base import create_strategy

    monkeypatch.setattr(Config, "DRY_RUN", False)
    monkeypatch.setattr(Config, "STATE_FILE", str(tmp_path / "settle_state.json"))
    monkeypatch.setattr(Config, "LIVE_TRADES_CSV", str(tmp_path / "settle_trades.csv"))
    monkeypatch.setattr(Config, "CONSOLE_LOG_FILE", str(tmp_path / "settle_console.log"))
    monkeypatch.setattr(Config, "AUDIT_JSONL", str(tmp_path / "settle_audit.jsonl"))

    # 1. Dry-run REST simulation aborts when live ask crashed >3c below signal ask (`0.62 -> 0.45`)
    tr_sim = Trader(require_auth=False)
    tr_sim._fetch_order_book_raw = lambda tid: SimpleNamespace(  # type: ignore[method-assign]
        bids=[SimpleNamespace(price="0.43", size="50")],
        asks=[SimpleNamespace(price="0.45", size="50")],
        tick_size="0.01",
    )
    ok_sim, sh_sim, _, px_sim, note_sim = tr_sim.simulate_fok_buy_rest(
        "tok_crash", 5.0, 0.65, fallback_ask=0.62, allow_fak=True, min_fill_usdc=2.0
    )
    assert ok_sim is False
    assert sh_sim == 0.0
    assert px_sim == 0.45
    assert "aborted_adverse_ask_crash" in note_sim

    # 2. Live engine pre-flight aborts on >3c downside crash AND on 10:1 L1 ask wall
    eng = LiveBotEngine.__new__(LiveBotEngine)
    eng.strategy = create_strategy("meta_ens")
    eng._state_lock = threading.Lock()
    eng.state = eng._load_state()
    eng._unredeemed_win_until_ts = 0.0
    eng._last_pending_redeem_try_ts = 0.0
    eng.market_ws = MarketWsClient()
    eng.telegram = SimpleNamespace(
        notify_entry=lambda **kw: None,
        notify_resolved=lambda **kw: None,
        notify_alert=lambda **kw: None,
    )
    sent = []
    eng.trader = SimpleNamespace(
        authenticated=True,
        data_api_user_address="0xuser",
        get_balance_usdc=lambda force_refresh=False: 31.0,
        invalidate_balance_cache=lambda: None,
        buy_market=lambda *a, **kw: sent.append(a),
        get_live_book_rest=lambda tid: LiveBook(
            token_id=tid, best_bid=0.50, best_ask=0.52, last_update_ts=time.time(), source_event="rest_fallback"
        ),
    )
    mkt = {
        "slug": "btc-updown-5m-crash",
        "market_id": "m_c",
        "condition_id": "0xcond_win",
        "tokens": {"yes": {"token_id": "ty_c"}, "no": {"token_id": "tn_c"}},
        "end_time": datetime.now(timezone.utc) + timedelta(seconds=60),
    }
    dec = TradeDecision(
        side="no",
        token_id="tn_c",
        bid=0.60,
        ask=0.62,
        tick=0.01,
        worst_buy=0.65,
        stake_usdc=5.0,
        est_shares=8.06,
        stop_price=0.01,
        strategy_name="meta_ens",
        secs_to_close=60.0,
        yes_mid=0.39,
        no_mid=0.61,
        yes_spread=0.02,
        no_spread=0.02,
    )
    eng.market_ws.books["tn_c"] = LiveBook(
        token_id="tn_c", best_bid=0.43, best_ask=0.45, best_bid_size=30.0, best_ask_size=30.0, last_update_ts=time.time()
    )
    assert eng.place_entry(mkt, dec) is False
    assert sent == []

    # 10:1 L1 ask wall (`9.98` bid sh vs `577` ask sh -> 1.7% < 10%) -> also aborted!
    eng.market_ws.books["tn_c"] = LiveBook(
        token_id="tn_c", best_bid=0.60, best_ask=0.62, best_bid_size=9.98, best_ask_size=577.0, last_update_ts=time.time()
    )
    assert eng.place_entry(mkt, dec) is False
    assert sent == []

    # 3. `rest_fallback` book expires after 0.50s (not 2.0s)
    old_rest_ts = time.time() - 0.65
    eng.market_ws.books["ty_c"] = LiveBook(
        token_id="ty_c", best_bid=0.48, best_ask=0.50, last_update_ts=old_rest_ts, source_event="rest_fallback"
    )
    eng.market_ws.books["tn_c"] = LiveBook(
        token_id="tn_c", best_bid=0.50, best_ask=0.52, last_update_ts=old_rest_ts, source_event="rest_fallback"
    )
    yb_ref, _, degraded = eng.fetch_market_books(mkt)
    assert degraded is False
    assert yb_ref.best_ask == 0.52

    # 4. Settlement guard: pre-redemption negative `api_pnl = -5.00` NEVER turns a settled WIN into a LOSS,
    #    and failed initial auto-redeem queues into `pending_redeems` until drained!
    redeem_calls = []
    redeem_succeeds = [False]
    eng.gamma = SimpleNamespace(
        get_market_by_slug=lambda s: {
            "slug": s,
            "conditionId": "0xcond_win",
            "outcomes": '["Up", "Down"]',
            "outcomePrices": '["1", "0"]',
            "clobTokenIds": '["ty_c", "tn_c"]',
            "endDate": datetime.now(timezone.utc).isoformat(),
        }
    )
    eng.btc_client = SimpleNamespace(
        get_market_btc_snapshot=lambda m, prefer_open_twap=False: BtcSnapshot(
            ts_utc=time.time(), spot_price=68_100.0, twap_60s=68_095.0, target_price=68_050.0
        )
    )
    eng.redeem_mgr = SimpleNamespace(
        try_redeem=lambda cid, slug: (redeem_calls.append(cid) or redeem_succeeds[0])
    )
    eng.data_api = SimpleNamespace(fetch_closed_realized_pnl=lambda addr, cid, tid: -5.00)

    win_pos = LivePosition(
        market_slug="btc-updown-5m-win",
        market_id="mw",
        condition_id="0xcond_win",
        token_id="ty_c",
        side="yes",
        entry_time_iso=datetime.now(timezone.utc).isoformat(),
        market_end_iso=(datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(),
        entry_price_est=0.45,
        shares_requested_est=11.11,
        spent_usdc_requested=5.0,
        stop_price=0.01,
        target_price=68_050.0,
        entry_strategy="meta_ens",
        filled_shares=11.11,
        filled_usdc=5.0,
        avg_fill_price=0.45,
        fill_confirmed=True,
        entry_extra={"regime": "R1_flat", "branch": "r1_underdog"},
    )
    eng.handle_resolved_position(win_pos)
    assert abs(eng.state.realized_pnl_today - 6.11) < 1e-6
    assert eng.state.consecutive_losses == 0
    assert len(eng.state.pending_redeems) == 1

    redeem_succeeds[0] = True
    eng.drain_pending_redeems(min_interval_sec=0.0)
    assert eng.state.pending_redeems == []

    # 5. Dual `/v2/positions` + legacy `/positions?redeemable=true` fallback
    dapi = PolymarketDataApiV2Client()
    dapi._get_url = lambda url, params=None, retries=3: (  # type: ignore[method-assign]
        (200, {"data": []})
        if "/v2/positions" in url
        else (200, [{"conditionId": "0xlegacy_redeem", "slug": "btc-updown-5m-legacy"}])
    )
    assert dapi.fetch_redeemable_positions("0xuser") == [("0xlegacy_redeem", "btc-updown-5m-legacy")]


def test_live_bot_engine_full_init_and_single_cycle(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    import requests
    from pm_bot.config import Config
    from pm_bot.execution.live_engine import LiveBotEngine
    from pm_bot.models import BtcSnapshot, LiveBook
    from pm_bot.strategies.base import create_strategy

    # Route DRY_RUN_* env paths into tmp_path so full LiveBotEngine() __init__ + run(max_cycles=1) never touches data/
    monkeypatch.setenv("DRY_RUN_STATE_FILE", str(tmp_path / "dry_{strategy}_state.json"))
    monkeypatch.setenv("DRY_RUN_TRADES_CSV", str(tmp_path / "dry_{strategy}_trades.csv"))
    monkeypatch.setenv("DRY_RUN_AUDIT_JSONL", str(tmp_path / "dry_{strategy}_audit.jsonl"))
    monkeypatch.setenv("DRY_RUN_CONSOLE_LOG_FILE", str(tmp_path / "dry_{strategy}_console.log"))
    monkeypatch.setattr(Config, "TELEGRAM_ENABLED", False)
    monkeypatch.setattr(Config, "FINAL_POLL_SECONDS", 0.01)
    monkeypatch.setattr(Config, "HOT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(Config, "POLL_SECONDS", 0.01)

    try:
        # 1. Full LiveBotEngine() __init__ with default meta_ens
        Config.bind_runtime_files(True, "meta_ens")
        eng_meta = LiveBotEngine(strategy=create_strategy("meta_ens"))
        assert eng_meta.strategy.name == "meta_ens"
        assert eng_meta.state.strategy == "meta_ens"
        assert Config.STATE_FILE.endswith("dry_meta_ens_state.json")

        # 2. Passing explicit bb_adx strategy auto-rebinds files cleanly without TypeError
        eng_bb = LiveBotEngine(strategy=create_strategy("bb_adx"))
        assert eng_bb.strategy.name == "bb_adx"
        assert eng_bb.state.strategy == "bb_adx"
        assert Config.STATE_FILE.endswith("dry_bb_adx_state.json")

        # 3. Full 1-cycle dry-run execution of LiveBotEngine.run(max_cycles=1)
        monkeypatch.setattr(requests, "get", lambda url, timeout=10: SimpleNamespace(raise_for_status=lambda: None))
        eng_meta.btc_client.start = lambda seed_history_sec=900: None  # type: ignore[method-assign]
        eng_meta.btc_client.stop = lambda: None  # type: ignore[method-assign]
        eng_meta.market_ws.start = lambda: None  # type: ignore[method-assign]
        eng_meta.market_ws.stop = lambda: None  # type: ignore[method-assign]
        eng_meta.reconciler.start = lambda: None  # type: ignore[method-assign]
        eng_meta.reconciler.stop = lambda: None  # type: ignore[method-assign]

        now_dt = datetime.now(timezone.utc)
        end_dt = now_dt + timedelta(seconds=70)
        eng_meta.gamma.get_active_btc_5m_markets = lambda: [  # type: ignore[method-assign]
            {
                "id": "m_e2e",
                "slug": "btc-updown-5m-e2e",
                "conditionId": "0xcond_e2e",
                "outcomes": '["Up", "Down"]',
                "outcomePrices": '["0.50", "0.50"]',
                "clobTokenIds": '["ty_e2e", "tn_e2e"]',
                "startDate": (end_dt - timedelta(seconds=300)).isoformat(),
                "endDate": end_dt.isoformat(),
            }
        ]
        eng_meta.market_ws.ensure_assets_subscribed = lambda tids: False  # type: ignore[method-assign]
        eng_meta.market_ws.books["ty_e2e"] = LiveBook(
            "ty_e2e", best_bid=0.49, best_ask=0.51, best_bid_size=50.0, best_ask_size=50.0
        )
        eng_meta.market_ws.books["tn_e2e"] = LiveBook(
            "tn_e2e", best_bid=0.49, best_ask=0.51, best_bid_size=50.0, best_ask_size=50.0
        )
        eng_meta.btc_client.get_market_btc_snapshot = lambda m, prefer_open_twap=False: BtcSnapshot(  # type: ignore[method-assign]
            ts_utc=now_dt.timestamp(),
            spot_price=68_002.0,
            twap_60s=68_001.0,
            target_price=68_000.0,
            rv_60s_per_sqrt_sec=0.00010,
        )
        Config.bind_runtime_files(True, "meta_ens")
        eng_meta.run(max_cycles=1)
    finally:
        monkeypatch.delenv("DRY_RUN_STATE_FILE", raising=False)
        monkeypatch.delenv("DRY_RUN_TRADES_CSV", raising=False)
        monkeypatch.delenv("DRY_RUN_AUDIT_JSONL", raising=False)
        monkeypatch.delenv("DRY_RUN_CONSOLE_LOG_FILE", raising=False)
        Config.bind_runtime_files(True, "meta_ens")










