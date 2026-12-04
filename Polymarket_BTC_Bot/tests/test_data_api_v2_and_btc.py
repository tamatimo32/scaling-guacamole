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

