from __future__ import annotations

from pm_bot.clients.telegram_notifier import TelegramNotifier
from pm_bot.config import Config


def test_telegram_disabled_when_missing_credentials():
    tg = TelegramNotifier(bot_token="", chat_id="", enabled=True)
    assert tg.enabled is False
    ok, msg = tg.send_sync("hello")
    assert ok is False
    assert "Missing" in msg


def test_telegram_async_worker_delivers_payloads(monkeypatch):
    monkeypatch.setattr(Config, "DRY_RUN", True)
    monkeypatch.setattr(Config, "TELEGRAM_NOTIFY_DRY_RUN", True)

    sent_payloads: list[dict] = []

    class DummyResp:
        status_code = 200
        text = '{"ok":true}'

    tg = TelegramNotifier(bot_token="123456:TEST_TOKEN", chat_id="-100987654", thread_id="42", enabled=True)
    monkeypatch.setattr(
        tg._session,
        "post",
        lambda url, json, timeout: (sent_payloads.append({"url": url, "json": json}) or DummyResp()),
    )

    tg.start()
    tg.notify_entry(
        mode="DRY_RUN",
        slug="btc-updown-5m-1764800300",
        strategy="bb_adx",
        side="yes",
        price=0.62,
        shares=16.13,
        usdc_spent=10.0,
        secs_left=72.0,
        btc_spot=55_050.0,
        btc_target=55_000.0,
        model_prob=0.71,
        net_edge=0.078,
    )
    tg.notify_resolved(
        mode="DRY_RUN",
        slug="btc-updown-5m-1764800300",
        side="yes",
        won=True,
        net_pnl=5.94,
        cum_today=5.94,
        cum_total=5.94,
    )
    tg.stop(flush_timeout=3.0)

    assert len(sent_payloads) == 2
    assert "123456:TEST_TOKEN" in sent_payloads[0]["url"]
    assert sent_payloads[0]["json"]["chat_id"] == "-100987654"
    assert sent_payloads[0]["json"]["message_thread_id"] == 42
    assert "ENTRY YES (bb_adx)" in sent_payloads[0]["json"]["text"]
    assert "SETTLED WIN (YES)" in sent_payloads[1]["json"]["text"]
