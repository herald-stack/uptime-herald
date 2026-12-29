# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_alerts.py - Tests for src/alerts.py.
"""

import asyncio
import email.header
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src import alerts as alerts_module
from src.alerts import (
    dispatch_alerts,
    reminder_due,
    send_email_alert,
    send_push_alert,
)
from src.state import MonitorState


def test_reminder_due_when_no_alert_was_sent_yet():
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = None
    assert reminder_due(state, cooldown=300) is True


def test_reminder_not_due_within_cooldown():
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = datetime.now(timezone.utc).isoformat()
    assert reminder_due(state, cooldown=300) is False


def test_reminder_due_after_cooldown():
    state = MonitorState(name="test", type="http")
    past = datetime.now(timezone.utc) - timedelta(seconds=301)
    state.last_alert_sent = past.isoformat()
    assert reminder_due(state, cooldown=300) is True


def test_reminder_due_with_zero_cooldown():
    """alert_cooldown_minutes: 0 means no wait between repeat alerts."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = datetime.now(timezone.utc).isoformat()
    assert reminder_due(state, cooldown=0) is True


def test_reminder_due_unparseable_last_alert_sent_sends():
    """A corrupted/unparseable last_alert_sent timestamp should fail open
    (send) rather than silently suppress every future alert forever."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = "not-a-timestamp"
    assert reminder_due(state, cooldown=300) is True


@pytest.mark.asyncio
async def test_send_push_alert_generic():
    """Generic push alert should POST JSON to the configured URL."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={"type": "generic", "url": "http://example.com/hook"},
            monitor_name="test-monitor",
            status="down",
            error="Connection refused",
            response_ms=1500.0,
            config={"global": {"language": "en"}},
        )

        mock_post.assert_called_once()
        call_args = mock_post.call_args
        payload = call_args[1]["json"]
        assert payload["monitor"] == "test-monitor"
        assert payload["status"] == "down"
        assert payload["error"] == "Connection refused"


@pytest.mark.asyncio
async def test_send_push_alert_telegram():
    """Telegram push alert should POST to the Telegram Bot API."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={
                "type": "telegram",
                "bot_token": "123:ABC",
                "chat_id": "456",
            },
            monitor_name="test-monitor",
            status="down",
            error="Connection refused",
            response_ms=1500.0,
            config={"global": {"language": "en"}},
        )

        mock_post.assert_called_once()
        call_args = mock_post.call_args
        url = call_args[0][0] if call_args[0] else call_args[1]["url"]
        assert "api.telegram.org" in url
        assert "123:ABC" in url
        payload = call_args[1]["json"]
        assert payload["chat_id"] == "456"
        assert "test-monitor" in payload["text"]
        assert payload["parse_mode"] == "Markdown"


@pytest.mark.asyncio
async def test_send_push_alert_ntfy_basic_auth():
    """ntfy push alert should POST plain text with Basic auth header."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={
                "type": "ntfy",
                "url": "https://ntfy.example.lan/test-topic",
                "username": "example",
                "password": "secret",
                "priority": "high",
            },
            monitor_name="test-monitor",
            status="down",
            error="Connection refused",
            response_ms=1500.0,
            config={"global": {"language": "en"}},
        )

        mock_post.assert_called_once()
        call_args = mock_post.call_args
        url = call_args[0][0] if call_args[0] else call_args[1]["url"]
        assert "ntfy.example.lan/test-topic" in url
        headers = call_args[1]["headers"]
        assert headers["Priority"] == "high"
        assert "test-monitor" in headers["Title"]
        assert headers["Authorization"].startswith("Basic ")
        body = call_args[1]["content"]
        assert "Connection refused" in body.decode("utf-8")


@pytest.mark.asyncio
async def test_send_push_alert_ntfy_token_auth():
    """ntfy push alert with token should use Bearer auth."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={
                "type": "ntfy",
                "url": "https://ntfy.sh/my-topic",
                "token": "tk_abc123",
            },
            monitor_name="test-monitor",
            status="up",
            error=None,
            response_ms=50.0,
            config={"global": {"language": "en"}},
        )

        mock_post.assert_called_once()
        call_args = mock_post.call_args
        headers = call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer tk_abc123"
        assert "test-monitor" in headers["Title"]


@pytest.mark.asyncio
async def test_send_push_alert_ntfy_no_auth():
    """ntfy push alert with no username/token should send no Authorization
    header at all (public topic)."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={
                "type": "ntfy",
                "url": "https://ntfy.sh/public-topic",
            },
            monitor_name="test-monitor",
            status="up",
            error=None,
            response_ms=20.0,
            config={"global": {"language": "en"}},
        )

        mock_post.assert_called_once()
        headers = mock_post.call_args[1]["headers"]
        assert "Authorization" not in headers


@pytest.mark.asyncio
async def test_send_push_alert_callmebot():
    """CallMeBot push alert should GET the API URL with phone, text, and apikey params."""
    with patch("src.alerts.httpx.AsyncClient.get") as mock_get:
        mock_get.return_value.status_code = 200

        await send_push_alert(
            channel={
                "type": "callmebot",
                "phone": "+123****7890",
                "api_key": "1234567890",
                "channel": "signal",
            },
            monitor_name="test-monitor",
            status="down",
            error="Connection refused",
            response_ms=1500.0,
            config={"global": {"language": "en"}},
        )

        mock_get.assert_called_once()
        url = mock_get.call_args[0][0]
        assert url.startswith("https://signal.callmebot.com/signal/send.php?")
        # urlencode encodes special chars: + → %2B, * → %2A
        assert "phone=%2B123" in url
        assert "apikey=1234567890" in url
        assert "test-monitor" in url


@pytest.mark.asyncio
async def test_send_push_alert_discord_down():
    """Discord alerts should POST {content: ...} with **bold** markers and
    a single-line code fence (multiline_fence=False)."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={"type": "discord", "url": "http://example.com/discordhook"},
            monitor_name="test-monitor",
            status="down",
            error="Connection refused",
            response_ms=1500.0,
            config={"global": {"language": "en"}},
        )

        mock_post.assert_called_once()
        call_args = mock_post.call_args
        url = call_args[0][0] if call_args[0] else call_args[1]["url"]
        assert url == "http://example.com/discordhook"
        payload = call_args[1]["json"]
        assert "content" in payload
        content = payload["content"]
        assert "**test-monitor**" in content
        assert "**is DOWN**" in content
        assert "```Connection refused```" in content
        assert "Latency:" in content and "1500ms" in content


@pytest.mark.asyncio
async def test_send_push_alert_discord_up():
    """Discord recovery alerts should use the UP wording and no error fence."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={"type": "discord", "url": "http://example.com/discordhook"},
            monitor_name="test-monitor",
            status="up",
            error=None,
            response_ms=42.0,
            config={"global": {"language": "en"}},
        )

        payload = mock_post.call_args[1]["json"]
        assert "**is UP**" in payload["content"]
        assert "42ms" in payload["content"]


@pytest.mark.asyncio
async def test_send_push_alert_mattermost():
    """Mattermost alerts should POST {text: ...} with **bold** markers and
    a multi-line code fence (multiline_fence=True)."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={"type": "mattermost", "url": "http://example.com/mmhook"},
            monitor_name="test-monitor",
            status="down",
            error="Connection refused",
            response_ms=1500.0,
            config={"global": {"language": "en"}},
        )

        payload = mock_post.call_args[1]["json"]
        assert "text" in payload
        text = payload["text"]
        assert "**test-monitor**" in text
        assert "```\nConnection refused\n```" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_type", ["rocketchat", "rocket.chat"])
async def test_send_push_alert_rocket_chat(channel_type):
    """Rocket.Chat shares Mattermost's payload shape and formatting. Both
    spellings of the type work."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={"type": channel_type, "url": "http://example.com/rchook"},
            monitor_name="test-monitor",
            status="down",
            error="Connection refused",
            response_ms=1500.0,
            config={"global": {"language": "en"}},
        )

        payload = mock_post.call_args[1]["json"]
        text = payload["text"]
        assert "**test-monitor**" in text
        assert "```\nConnection refused\n```" in text


@pytest.mark.asyncio
async def test_send_push_alert_slack():
    """Slack alerts should POST {text: ...} with *single-asterisk* bold
    markers (Slack markup), not Discord/Mattermost's **double**."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={"type": "slack", "url": "http://example.com/slackhook"},
            monitor_name="test-monitor",
            status="down",
            error="Connection refused",
            response_ms=1500.0,
            config={"global": {"language": "en"}},
        )

        payload = mock_post.call_args[1]["json"]
        text = payload["text"]
        assert "*test-monitor*" in text
        assert "**test-monitor**" not in text
        assert "```\nConnection refused\n```" in text


@pytest.mark.asyncio
async def test_send_push_alert_telegram_non_2xx_returns_false():
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 401
        mock_post.return_value.text = "Unauthorized"

        result = await send_push_alert(
            channel={"type": "telegram", "bot_token": "bad", "chat_id": "456"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is False


@pytest.mark.asyncio
async def test_send_push_alert_telegram_network_error_returns_false():
    with patch(
        "src.alerts.httpx.AsyncClient.post",
        side_effect=OSError("network down"),
    ):
        result = await send_push_alert(
            channel={"type": "telegram", "bot_token": "t", "chat_id": "456"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is False


@pytest.mark.asyncio
async def test_send_push_alert_ntfy_non_2xx_returns_false():
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 403
        mock_post.return_value.text = "Forbidden"

        result = await send_push_alert(
            channel={"type": "ntfy", "url": "https://ntfy.example.lan/t"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is False


@pytest.mark.asyncio
async def test_send_push_alert_ntfy_network_error_returns_false():
    with patch(
        "src.alerts.httpx.AsyncClient.post",
        side_effect=OSError("network down"),
    ):
        result = await send_push_alert(
            channel={"type": "ntfy", "url": "https://ntfy.example.lan/t"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is False


@pytest.mark.asyncio
async def test_send_push_alert_ntfy_up_status_body():
    """The recovery-message branch (is_up(status) True) is otherwise
    never exercised -- every other ntfy test above uses status='down'."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200

        await send_push_alert(
            channel={"type": "ntfy", "url": "https://ntfy.example.lan/t"},
            monitor_name="test-monitor", status="up", error=None,
            response_ms=42.0, config={"global": {"language": "en"}},
        )

        body = mock_post.call_args[1]["content"].decode("utf-8")
        assert "Recovered" in body
        headers = mock_post.call_args[1]["headers"]
        assert "is UP" in headers["Title"]


@pytest.mark.parametrize("channel,prefix,expected,absent", [
    ({"channel": "whatsapp", "phone": "+1555", "api_key": "k"},
     "https://api.callmebot.com/whatsapp.php?",
     ["phone=%2B1555", "apikey=k"], []),
    ({"channel": "signal", "phone": "+1555", "api_key": "k"},
     "https://signal.callmebot.com/signal/send.php?",
     ["phone=%2B1555", "apikey=k"], []),
    ({"channel": "facebook", "api_key": "k"},
     "https://api.callmebot.com/facebook/send.php?",
     ["apikey=k"], ["phone="]),
])
def test_callmebot_url_for_each_delivery_method(channel, prefix, expected, absent):
    """Each CallMeBot delivery method has its own address and parameters."""
    from src.alerts import callmebot_url
    url = callmebot_url({"type": "callmebot", **channel}, "hello")
    assert url.startswith(prefix)
    assert "text=hello" in url
    for part in expected:
        assert part in url
    for part in absent:
        assert part not in url


@pytest.mark.asyncio
async def test_send_push_alert_callmebot_up_status_text():
    """Every other CallMeBot test uses status='down' -- cover the
    recovery-message branch too."""
    with patch("src.alerts.httpx.AsyncClient.get") as mock_get:
        mock_get.return_value.status_code = 200

        await send_push_alert(
            channel={"type": "callmebot", "phone": "+1555", "api_key": "k",
                     "channel": "whatsapp"},
            monitor_name="test-monitor", status="up", error=None,
            response_ms=42.0, config={"global": {"language": "en"}},
        )

        url = mock_get.call_args[0][0]
        assert "is+UP" in url or "is%20UP" in url


@pytest.mark.asyncio
async def test_send_push_alert_callmebot_non_2xx_returns_false():
    with patch("src.alerts.httpx.AsyncClient.get") as mock_get:
        mock_get.return_value.status_code = 400
        mock_get.return_value.text = "bad request"

        result = await send_push_alert(
            channel={"type": "callmebot", "phone": "+1555", "api_key": "k",
                     "channel": "whatsapp"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is False


@pytest.mark.asyncio
async def test_send_push_alert_callmebot_queued_message_returns_true():
    """CallMeBot answers a message it queued with HTTP 200."""
    with patch("src.alerts.httpx.AsyncClient.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.text = "Message queued."

        result = await send_push_alert(
            channel={"type": "callmebot", "phone": "+1555", "api_key": "k",
                     "channel": "whatsapp"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is True


@pytest.mark.asyncio
async def test_send_push_alert_callmebot_invalid_api_key_returns_false():
    """CallMeBot answers a wrong API key with HTTP 203 and "APIKey is
    invalid". That is below 400, but nothing was sent, so it is a failure."""
    with patch("src.alerts.httpx.AsyncClient.get") as mock_get:
        mock_get.return_value.status_code = 203
        mock_get.return_value.text = "APIKey is invalid."

        result = await send_push_alert(
            channel={"type": "callmebot", "phone": "+1555", "api_key": "k",
                     "channel": "whatsapp"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is False


@pytest.mark.asyncio
async def test_send_push_alert_callmebot_facebook_invalid_api_key_returns_false():
    """For Facebook, CallMeBot answers a wrong API key with HTTP 200 and the
    same "APIKey is invalid" page, so the reply text has to be checked too."""
    with patch("src.alerts.httpx.AsyncClient.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.text = (
            '<p style="color:red"><b>APIKey is invalid.</b><br>Please ensure '
            "that the apikey is correct or request a new one."
        )

        result = await send_push_alert(
            channel={"type": "callmebot", "api_key": "k", "channel": "facebook"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is False


@pytest.mark.asyncio
async def test_send_push_alert_callmebot_signal_error_page_returns_false():
    """For Signal, CallMeBot answers a wrong API key with HTTP 200 and an
    error page that does not say the key is invalid."""
    with patch("src.alerts.httpx.AsyncClient.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.text = (
            "<p>There was an ERROR!!!<p><u>Error Num:</u>2<p><u>Error Text:</u>"
            "Trying to access array offset on value of type null"
        )

        result = await send_push_alert(
            channel={"type": "callmebot", "phone": "+1555", "api_key": "k",
                     "channel": "signal"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is False


@pytest.mark.asyncio
@pytest.mark.parametrize("channel, reply", [
    ("whatsapp", "<p><b>Message queued.</b> You will receive it in a few seconds."),
    ("signal", "Apikey Correct.<br> <p><b><br>Message sent to 25a7d32b!</b>"),
    ("facebook", "<b><br>Message sent!</b>"),
    ("signal", "Apikey Correct.<br> <p>\u25b6\ufe0f \U0001f44d"),
])
async def test_send_push_alert_callmebot_each_methods_success_reply_is_sent(
    channel, reply,
):
    """The replies CallMeBot gave to real messages on each delivery method."""
    with patch("src.alerts.httpx.AsyncClient.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.text = reply

        result = await send_push_alert(
            channel={"type": "callmebot", "phone": "+1555", "api_key": "k",
                     "channel": channel},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code, text, expected", [
    (200, "Message queued.", True),
    (203, "APIKey is invalid.", False),
    (200, "APIKey is invalid.", False),
    (200, "There was an ERROR!!!", False),
])
async def test_system_notice_callmebot_judges_the_reply_like_an_alert(
    status_code, text, expected,
):
    """A system notice judges CallMeBot's reply the same way an alert does."""
    from src.system_notice import _send_push

    with patch("src.system_notice.httpx.AsyncClient.get") as mock_get:
        mock_get.return_value.status_code = status_code
        mock_get.return_value.text = text

        result = await _send_push(
            {"type": "callmebot", "phone": "+1555", "api_key": "k",
             "channel": "whatsapp"},
            "Title", "Body",
        )
        assert result is expected


@pytest.mark.asyncio
async def test_send_push_alert_callmebot_network_error_returns_false():
    with patch(
        "src.alerts.httpx.AsyncClient.get",
        side_effect=OSError("network down"),
    ):
        result = await send_push_alert(
            channel={"type": "callmebot", "phone": "+1555", "api_key": "k",
                     "channel": "whatsapp"},
            monitor_name="test-monitor", status="down", error="x",
            response_ms=10.0, config={"global": {"language": "en"}},
        )
        assert result is False


@pytest.mark.asyncio
async def test_send_push_alert_non_2xx_does_not_raise():
    """A webhook returning an error status should be logged, not raised."""
    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 500
        mock_post.return_value.text = "Internal Server Error"

        await send_push_alert(
            channel={"type": "generic", "url": "http://example.com/hook"},
            monitor_name="test-monitor",
            status="down",
            error="x",
            response_ms=10.0,
            config={"global": {"language": "en"}},
        )
        # No exception raised is the assertion.


@pytest.mark.asyncio
async def test_send_push_alert_network_error_does_not_raise():
    """A network-level failure (connection refused, DNS failure, etc.)
    should be caught and logged, never propagate out of send_push_alert."""
    with patch(
        "src.alerts.httpx.AsyncClient.post", side_effect=OSError("network down")
    ):
        await send_push_alert(
            channel={"type": "generic", "url": "http://example.com/hook"},
            monitor_name="test-monitor",
            status="down",
            error="x",
            response_ms=10.0,
            config={"global": {"language": "en"}},
        )
        # No exception raised is the assertion.


def _email_config(**overrides):
    cfg = {
        "smtp_host": "smtp.example.com",
        "smtp_port": 587,
        "from": "alerts@example.com",
        "to": ["me@example.com"],
    }
    cfg.update(overrides)
    return {"global": {"language": "en"}, "alerts": {"email": cfg}}


@pytest.mark.asyncio
async def test_send_email_alert_down_sends_via_smtp():
    with patch(
        "src.alerts.aiosmtplib.send", new_callable=AsyncMock
    ) as mock_send:
        result = await send_email_alert(
            config=_email_config(),
            monitor_name="test-monitor",
            status="down",
            error="Connection refused",
            response_ms=1500.0,
        )

        assert result is True
        mock_send.assert_called_once()
        message = mock_send.call_args[0][0]
        assert message["To"] == "me@example.com"
        assert "test-monitor" in message["Subject"]
        assert "DOWN" in message["Subject"]
        body = message.get_content()
        assert "Connection refused" in body

        kwargs = mock_send.call_args[1]
        assert kwargs["hostname"] == "smtp.example.com"
        assert kwargs["port"] == 587


@pytest.mark.asyncio
async def test_send_email_alert_up_recovery():
    with patch(
        "src.alerts.aiosmtplib.send", new_callable=AsyncMock
    ) as mock_send:
        result = await send_email_alert(
            config=_email_config(),
            monitor_name="test-monitor",
            status="up",
            error=None,
            response_ms=42.0,
        )

        assert result is True
        message = mock_send.call_args[0][0]
        assert "UP" in message["Subject"]


@pytest.mark.asyncio
async def test_dispatch_email_alert_skips_an_entry_that_is_off(monkeypatch):
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    result = await alerts_module._dispatch_email_alert(
        config={"alerts": {"email": {"recipients": [
            {"to": ["off@example.com"], "monitors": "all", "enabled": False},
            {"to": ["on@example.com"], "monitors": "all"},
        ]}}},
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
    )
    assert result is True
    send.assert_awaited_once()
    assert send.await_args.kwargs["recipient"]["to"] == ["on@example.com"]


@pytest.mark.asyncio
async def test_send_email_alert_smtp_failure_does_not_raise():
    """An SMTP-level failure should be caught and logged, not propagate."""
    with patch(
        "src.alerts.aiosmtplib.send",
        new_callable=AsyncMock,
        side_effect=OSError("connection refused"),
    ):
        result = await send_email_alert(
            config=_email_config(),
            monitor_name="test-monitor",
            status="down",
            error="x",
            response_ms=10.0,
        )
        # No exception raised, and the failure is reported via return value.
        assert result is False


def _push_config():
    return {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [
                {"type": "generic", "url": "http://example.com/hook", "enabled": True, "monitors": "all"},
            ],
        },
        "monitors": [{"name": "test", "type": "http"}],
        "tags": [],
    }


@pytest.mark.asyncio
async def test_dispatch_alerts_skips_a_repeat_alert_inside_the_cooldown():
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = datetime.now(timezone.utc).isoformat()

    with patch("src.alerts.send_push_alert") as mock_push:
        await dispatch_alerts(
            config=_push_config(),
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
            repeat_after=300,
        )
        mock_push.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_alerts_sends_a_repeat_alert_after_the_cooldown():
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = (
        datetime.now(timezone.utc) - timedelta(seconds=301)
    ).isoformat()

    with patch("src.alerts.send_push_alert", new=AsyncMock(return_value=True)) as mock_push, \
         patch("src.alerts.db.save_state", new=AsyncMock()):
        await dispatch_alerts(
            config=_push_config(),
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
            repeat_after=300,
        )
        mock_push.assert_called_once()


@pytest.mark.asyncio
async def test_dispatch_alerts_always_sends_a_status_change():
    """A status change is never held back by an alert sent a moment ago --
    e.g. a monitor that goes down again right after recovering."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = datetime.now(timezone.utc).isoformat()

    with patch("src.alerts.send_push_alert", new=AsyncMock(return_value=True)) as mock_push, \
         patch("src.alerts.db.save_state", new=AsyncMock()):
        await dispatch_alerts(
            config=_push_config(),
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
        )
        mock_push.assert_called_once()


@pytest.mark.asyncio
async def test_dispatch_alerts_tag_match():
    """Channel with tags should fire when monitor has matching tag."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = None

    config = {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [
                {"type": "generic", "url": "http://example.com/hook", "tags": ["critical"]},
            ],
        },
        "monitors": [{"name": "test", "type": "http", "tags": ["critical"]}],
        "tags": ["critical"],
    }

    with patch("src.alerts.send_push_alert") as mock_push, \
         patch("src.alerts.db.save_state", new_callable=AsyncMock):
        await dispatch_alerts(
            config=config,
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
        )
        mock_push.assert_called_once()


@pytest.mark.asyncio
async def test_dispatch_alerts_tag_no_match():
    """Channel with tags should NOT fire when monitor has no matching tag."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = None

    config = {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [
                {"type": "generic", "url": "http://example.com/hook", "tags": ["critical"]},
            ],
        },
        "monitors": [{"name": "test", "type": "http", "tags": ["internal"]}],
        "tags": ["critical", "internal"],
    }

    with patch("src.alerts.send_push_alert") as mock_push, \
         patch("src.alerts.db.save_state", new_callable=AsyncMock):
        await dispatch_alerts(
            config=config,
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
        )
        mock_push.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("targets, monitor_tags, sent", [
    ({}, ["internal"], False),                              # neither setting: no monitor
    ({"monitors": "all"}, [], True),
    ({"monitors": "all"}, ["internal"], True),
    ({"monitors": ["test"]}, [], True),
    ({"monitors": ["other"]}, ["internal"], False),
    ({"tags": ["internal"]}, ["internal"], True),
    ({"tags": ["critical"]}, ["internal"], False),
    ({"tags": ["critical"]}, [], False),
    ({"tags": "all"}, ["internal"], True),
    ({"tags": "all"}, [], False),                           # all = monitors that have a tag
    ({"monitors": ["test"], "tags": ["critical"]}, [], True),   # either one is enough
    ({"monitors": ["other"], "tags": ["internal"]}, ["internal"], True),
    ({"monitors": ["other"], "tags": ["critical"]}, ["internal"], False),
])
async def test_dispatch_alerts_chooses_monitors_by_monitors_and_tags(
    targets, monitor_tags, sent,
):
    """A push alert is for the monitors named in `monitors` and for the
    monitors that have one of its `tags`; "all" is every monitor for
    `monitors` and every monitor that has a tag for `tags`; a setting that is
    left out matches nothing."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = None

    monitor = {"name": "test", "type": "http"}
    if monitor_tags:
        monitor["tags"] = monitor_tags
    config = {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [
                {"type": "generic", "url": "http://example.com/hook", **targets},
            ],
        },
        "monitors": [monitor],
        "tags": ["internal", "critical"],
    }

    with patch("src.alerts.send_push_alert") as mock_push, \
         patch("src.alerts.db.save_state", new_callable=AsyncMock):
        await dispatch_alerts(
            config=config,
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
        )
        assert mock_push.called is sent


@pytest.mark.asyncio
async def test_dispatch_alerts_sends_channels_concurrently():
    """Channels must be dispatched concurrently, not one after another.

    Each channel is an independent request to a different service with its own
    timeout, so sequential dispatch would stack them: eight channels at the
    default 10s timeout could occupy one alert for ~80s, and a single
    unreachable webhook would delay every other channel's alert. Uses a barrier
    rather than wall-clock timing so it can't flake on a slow machine: all
    eight must be in flight at once for the barrier to release, which
    sequential dispatch can never do.
    """
    n_channels = 8
    barrier = asyncio.Barrier(n_channels)

    async def all_must_be_in_flight(*_args, **_kwargs):
        # Times out (and fails the test) unless every channel gets here
        # before any of them returns.
        async with asyncio.timeout(5):
            await barrier.wait()
        return True

    state = MonitorState(name="test", type="http")
    config = {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [
                {"type": "generic", "url": f"http://example.com/hook-{i}", "monitors": "all"}
                for i in range(n_channels)
            ],
        },
        "monitors": [{"name": "test", "type": "http"}],
        "tags": [],
    }

    with patch("src.alerts._dispatch_push_alert_channel", all_must_be_in_flight), \
         patch("src.alerts.db.save_state", new_callable=AsyncMock):
        await dispatch_alerts(
            config=config, state=state, new_status="down", error=None,
            response_ms=1.0,
        )

    assert state.last_alert_sent is not None


@pytest.mark.asyncio
async def test_dispatch_alerts_one_channel_raising_does_not_stop_the_others():
    """gather(return_exceptions=True): a channel raising must not cancel
    its siblings, and must still count as attempted so the cooldown
    advances rather than retrying every check cycle."""
    calls = []

    async def third_one_explodes(channel, *_args, **_kwargs):
        calls.append(channel["url"])
        if channel["url"].endswith("boom"):
            raise RuntimeError("channel exploded")
        return True

    state = MonitorState(name="test", type="http")
    config = {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [
                {"type": "generic", "url": "http://example.com/a", "monitors": "all"},
                {"type": "generic", "url": "http://example.com/boom", "monitors": "all"},
                {"type": "generic", "url": "http://example.com/c", "monitors": "all"},
            ],
        },
        "monitors": [{"name": "test", "type": "http"}],
        "tags": [],
    }

    with patch("src.alerts._dispatch_push_alert_channel", third_one_explodes), \
         patch("src.alerts.db.save_state", new_callable=AsyncMock):
        await dispatch_alerts(
            config=config, state=state, new_status="down", error=None,
            response_ms=1.0,
        )

    # All three ran despite the middle one raising.
    assert len(calls) == 3
    assert state.last_alert_sent is not None


@pytest.mark.asyncio
async def test_dispatch_alerts_all_channels_fail_still_advances_cooldown():
    """If every attempted channel fails, last_alert_sent still advances —
    a failed dispatch waits out the normal cooldown before retrying, same
    as a successful one, rather than hammering every check cycle."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = None

    config = {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [
                {"type": "generic", "url": "http://example.com/hook-a", "monitors": "all"},
                {"type": "generic", "url": "http://example.com/hook-b", "monitors": "all"},
            ],
        },
        "monitors": [{"name": "test", "type": "http"}],
        "tags": [],
    }

    with patch("src.alerts.send_push_alert", new_callable=AsyncMock) as mock_push, \
         patch("src.alerts.db.save_state", new_callable=AsyncMock) as mock_save:
        mock_push.return_value = False
        await dispatch_alerts(
            config=config,
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
        )
        assert mock_push.call_count == 2
        assert state.last_alert_sent is not None
        mock_save.assert_called_once()


@pytest.mark.asyncio
async def test_dispatch_alerts_partial_success_advances_cooldown():
    """If at least one channel succeeds, cooldown should advance even
    though another configured channel failed."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = None

    config = {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [
                {"type": "generic", "url": "http://example.com/hook-a", "monitors": "all"},
                {"type": "generic", "url": "http://example.com/hook-b", "monitors": "all"},
            ],
        },
        "monitors": [{"name": "test", "type": "http"}],
        "tags": [],
    }

    with patch("src.alerts.send_push_alert", new_callable=AsyncMock) as mock_push, \
         patch("src.alerts.db.save_state", new_callable=AsyncMock) as mock_save:
        mock_push.side_effect = [False, True]
        await dispatch_alerts(
            config=config,
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
        )
        assert state.last_alert_sent is not None
        mock_save.assert_called_once()


@pytest.mark.asyncio
async def test_dispatch_alerts_nothing_configured_does_not_advance_cooldown():
    """No email, no push channels: nothing attempted, cooldown shouldn't
    advance (there's nothing wrong, just nothing to send)."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = None

    config = {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [],
        },
        "monitors": [{"name": "test", "type": "http"}],
        "tags": [],
    }

    with patch("src.alerts.db.save_state", new_callable=AsyncMock) as mock_save:
        await dispatch_alerts(
            config=config,
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
        )
        assert state.last_alert_sent is None
        mock_save.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_alerts_monitor_no_tags_skips_tagged_channel():
    """Monitor with no tags field should not fire channels that have tags."""
    state = MonitorState(name="test", type="http")
    state.last_alert_sent = None

    config = {
        "global": {"language": "en"},
        "alerts": {
            "email": {"enabled": False},
            "push_alerts": [
                {"type": "generic", "url": "http://example.com/hook", "tags": ["critical"]},
            ],
        },
        "monitors": [{"name": "test", "type": "http"}],
        "tags": ["critical"],
    }

    with patch("src.alerts.send_push_alert") as mock_push, \
         patch("src.alerts.db.save_state", new_callable=AsyncMock):
        await dispatch_alerts(
            config=config,
            state=state,
            new_status="down",
            error="test error",
            response_ms=100.0,
        )
        mock_push.assert_not_called()


# --- _safe_format ---------------------------------------------------------------------


def test_safe_format_bad_placeholder_falls_back_to_raw_template():
    """A translation string with a typo'd/missing placeholder must not
    crash alert dispatch -- fall back to the raw (untranslated-looking
    but still informative) template instead."""
    result = alerts_module._safe_format("Monitor '{typo}' is down", name="m1")
    assert result == "Monitor '{typo}' is down"


def test_safe_format_valid_placeholder_substitutes():
    result = alerts_module._safe_format("Monitor '{name}' is down", name="m1")
    assert result == "Monitor 'm1' is down"


# --- _find_monitor_config -------------------------------------------------------------


def test_find_monitor_config_not_found_returns_none():
    config = {"monitors": [{"name": "other", "type": "http"}]}
    assert alerts_module._find_monitor_config(config, "missing") is None


def test_find_monitor_config_found():
    config = {"monitors": [{"name": "m1", "type": "http", "url": "x"}]}
    result = alerts_module._find_monitor_config(config, "m1")
    assert result["name"] == "m1"


# --- _dispatch_email_alert / _dispatch_push_alert_channel: isolation ------------------


@pytest.mark.asyncio
async def test_dispatch_email_alert_with_every_entry_off_returns_none():
    result = await alerts_module._dispatch_email_alert(
        config={"alerts": {"email": {"recipients": [
            {"to": ["me@example.com"], "monitors": "all", "enabled": False},
        ]}}},
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
    )
    assert result is None


def _email_tag_config(tags=None, monitors=None):
    """An email alert with one recipients entry that has the given targets."""
    recipient = {"to": ["me@example.com"]}
    if tags is not None:
        recipient["tags"] = tags
    if monitors is not None:
        recipient["monitors"] = monitors
    return {"alerts": {"email": {"recipients": [recipient]}}}


@pytest.mark.asyncio
async def test_dispatch_email_alert_tag_match_sends(monkeypatch):
    """An email alert with tags is sent for a monitor that has one of them."""
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    result = await alerts_module._dispatch_email_alert(
        config=_email_tag_config(["critical", "internal"]),
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags={"internal", "testing"},
    )
    assert result is True
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_email_alert_tag_no_match_skips(monkeypatch):
    """An email alert with tags is not sent for a monitor with none of them."""
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    result = await alerts_module._dispatch_email_alert(
        config=_email_tag_config(["critical"]),
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags={"testing"},
    )
    assert result is None
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_email_alert_tagged_email_skips_untagged_monitor(monkeypatch):
    """A monitor with no tags never triggers an email alert that has tags."""
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    result = await alerts_module._dispatch_email_alert(
        config=_email_tag_config(["critical"]),
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags=set(),
    )
    assert result is None
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("monitor_tags", [set(), {"testing"}])
async def test_dispatch_email_alert_monitors_all_sends_for_every_monitor(
    monkeypatch, monitor_tags,
):
    """An email alert with monitors: "all" is sent for every monitor."""
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    result = await alerts_module._dispatch_email_alert(
        config=_email_tag_config(monitors="all"),
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags=monitor_tags,
    )
    assert result is True
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_email_alert_monitors_list_sends_only_for_those(monkeypatch):
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    sent = await alerts_module._dispatch_email_alert(
        config=_email_tag_config(monitors=["m1"]),
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
    )
    skipped = await alerts_module._dispatch_email_alert(
        config=_email_tag_config(monitors=["m1"]),
        monitor_name="m2", new_status="down", error="x", response_ms=10.0,
    )
    assert sent is True and skipped is None
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_email_alert_tags_all_needs_a_tagged_monitor(monkeypatch):
    """tags: "all" is every monitor that has at least one tag."""
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    tagged = await alerts_module._dispatch_email_alert(
        config=_email_tag_config("all"),
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags={"testing"},
    )
    untagged = await alerts_module._dispatch_email_alert(
        config=_email_tag_config("all"),
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags=set(),
    )
    assert tagged is True and untagged is None
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_email_alert_without_monitors_or_tags_sends_for_none(
    monkeypatch,
):
    """Leaving both out matches no monitor (the config check rejects such an
    alert, so this is only the matching rule)."""
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    result = await alerts_module._dispatch_email_alert(
        config=_email_tag_config(),
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags={"testing"},
    )
    assert result is None
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_email_alert_isolates_unexpected_failure(monkeypatch):
    """Even a failure raised outside send_email_alert's own try/except
    (e.g. a malformed config causing a KeyError before SMTP is even
    touched) must not propagate out of the wrapper."""
    monkeypatch.setattr(
        alerts_module, "send_email_alert",
        AsyncMock(side_effect=KeyError("from")),
    )
    result = await alerts_module._dispatch_email_alert(
        config=_email_tag_config(monitors="all"),
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
    )
    assert result is False


def _two_recipient_config():
    return {"alerts": {"email": {"recipients": [
        {"to": ["db@example.com"], "tags": ["database"]},
        {"to": ["ops@example.com", "boss@example.com"], "monitors": "all"},
    ]}}}


@pytest.mark.asyncio
async def test_dispatch_email_alert_sends_one_email_per_matching_recipients_entry(
    monkeypatch,
):
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    result = await alerts_module._dispatch_email_alert(
        config=_two_recipient_config(),
        monitor_name="db1", new_status="down", error="x", response_ms=10.0,
        monitor_tags={"database"},
    )
    assert result is True
    assert [c.kwargs["recipient"]["to"] for c in send.await_args_list] == [
        ["db@example.com"], ["ops@example.com", "boss@example.com"],
    ]


@pytest.mark.asyncio
async def test_dispatch_email_alert_skips_recipients_entries_that_do_not_match(
    monkeypatch,
):
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    await alerts_module._dispatch_email_alert(
        config=_two_recipient_config(),
        monitor_name="web1", new_status="down", error="x", response_ms=10.0,
        monitor_tags={"web"},
    )
    send.assert_awaited_once()
    assert send.await_args.kwargs["recipient"]["to"] == [
        "ops@example.com", "boss@example.com",
    ]


@pytest.mark.asyncio
async def test_dispatch_email_alert_is_false_if_any_recipients_entry_fails(
    monkeypatch,
):
    send = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(alerts_module, "send_email_alert", send)
    result = await alerts_module._dispatch_email_alert(
        config=_two_recipient_config(),
        monitor_name="db1", new_status="down", error="x", response_ms=10.0,
        monitor_tags={"database"},
    )
    assert result is False
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_send_email_alert_sends_to_the_recipients_entry_it_is_given():
    config = _email_config()
    recipient = {"to": ["team@example.com", "lead@example.com"], "monitors": "all"}
    with patch("src.alerts.aiosmtplib.send", new_callable=AsyncMock) as mock_send:
        result = await send_email_alert(
            config=config, monitor_name="m1", status="down", error="x",
            response_ms=10.0, recipient=recipient,
        )
    assert result is True
    message = mock_send.call_args[0][0]
    assert message["To"] == "team@example.com, lead@example.com"
    assert message["From"] == "Uptime Herald <alerts@example.com>"


@pytest.mark.asyncio
async def test_dispatch_push_alert_channel_disabled_returns_none():
    result = await alerts_module._dispatch_push_alert_channel(
        channel={"type": "generic", "url": "http://x", "enabled": False},
        config={"global": {"language": "en"}},
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags=set(),
    )
    assert result is None


@pytest.mark.asyncio
async def test_dispatch_push_alert_channel_tag_mismatch_returns_none():
    result = await alerts_module._dispatch_push_alert_channel(
        channel={"type": "generic", "url": "http://x", "tags": ["prod"]},
        config={"global": {"language": "en"}},
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags={"staging"},
    )
    assert result is None


@pytest.mark.asyncio
async def test_dispatch_push_alert_channel_isolates_unexpected_failure(
    monkeypatch,
):
    """A malformed channel (e.g. missing a required key for its type)
    raising before send_push_alert's own try/except must not stop other
    channels from being attempted by the caller."""
    monkeypatch.setattr(
        alerts_module, "send_push_alert",
        AsyncMock(side_effect=KeyError("url")),
    )
    result = await alerts_module._dispatch_push_alert_channel(
        channel={"type": "discord", "monitors": "all"},  # missing required 'url'
        config={"global": {"language": "en"}},
        monitor_name="m1", new_status="down", error="x", response_ms=10.0,
        monitor_tags=set(),
    )
    assert result is False


@pytest.mark.parametrize("status_code, text, expected", [
    (200, "Apikey Correct.<br> <p>\u25b6\ufe0f \U0001f44d", True),
    (200, "Apikey Correct.<br> <p><b><br>Message sent to 25a7d32b!</b>", True),
    (200, "<p><b>Message queued.</b> You will receive it in a few seconds.", True),
    (200, "<b><br>Message sent!</b>", True),
    (200, "Apikey Correct.<br><p>There was an ERROR!!!", False),
    (200, "<p>There was an ERROR!!!<p><u>Error Num:</u>2", False),
    (200, "APIKey is invalid.", False),
    (203, "APIKey is invalid.", False),
    (203, "Apikey Correct.", False),
    (200, "", False),
])
def test_callmebot_accepted_judges_the_reply_text(status_code, text, expected):
    """A reply counts as accepted when it says so, whatever its status code is."""
    from src.alerts import callmebot_accepted

    assert callmebot_accepted(status_code, text) is expected


@pytest.mark.asyncio
async def test_sent_push_alert_log_names_the_monitor_status(caplog):
    """The log line says the word after the comma is the monitor's status, so
    a down monitor does not read like a failed send."""
    import logging

    with patch("src.alerts.httpx.AsyncClient.post") as mock_post:
        mock_post.return_value.status_code = 200
        with caplog.at_level(logging.INFO, logger="src.alerts"):
            result = await send_push_alert(
                channel={"type": "generic", "url": "https://example.com/hook"},
                monitor_name="test-monitor", status="503", error="x",
                response_ms=10.0, config={"global": {"language": "en"}},
            )

    assert result is True
    assert "Push alert sent for 'test-monitor' (generic), monitor status: 503" in (
        caplog.text
    )


# --- the alert log ------------------------------------------------------------------


async def _dispatch_and_collect_log(new_status, repeat_after=None, push_result=True,
                                    config=None, expected_status=None):
    state = MonitorState(name="test", type="http")
    if repeat_after is not None:
        state.last_alert_sent = (
            datetime.now(timezone.utc) - timedelta(seconds=repeat_after + 1)
        ).isoformat()
    config = config or _push_config()
    if expected_status is not None:
        config["monitors"] = [
            {"name": "test", "type": "http", "expected_status": expected_status}
        ]
    with patch("src.alerts.send_push_alert", new=AsyncMock(return_value=push_result)), \
         patch("src.alerts.db.save_state", new=AsyncMock()), \
         patch("src.alerts.db.insert_alert_log", new=AsyncMock()) as mock_log:
        await dispatch_alerts(
            config=config, state=state, new_status=new_status, error="x",
            response_ms=1.0, repeat_after=repeat_after,
        )
    return mock_log


@pytest.mark.asyncio
async def test_a_down_alert_is_recorded_with_its_channel_and_result():
    mock_log = await _dispatch_and_collect_log("503")

    mock_log.assert_awaited_once_with("test", "down", [("generic", True)])


@pytest.mark.asyncio
async def test_a_recovery_alert_is_recorded_as_a_recovery():
    mock_log = await _dispatch_and_collect_log("200")

    mock_log.assert_awaited_once_with("test", "recovery", [("generic", True)])


@pytest.mark.asyncio
async def test_a_repeat_down_alert_is_recorded_as_a_reminder():
    mock_log = await _dispatch_and_collect_log("503", repeat_after=300)

    mock_log.assert_awaited_once_with("test", "reminder", [("generic", True)])


@pytest.mark.asyncio
async def test_a_refused_alert_is_recorded_as_not_accepted():
    mock_log = await _dispatch_and_collect_log("503", push_result=False)

    mock_log.assert_awaited_once_with("test", "down", [("generic", False)])


@pytest.mark.asyncio
async def test_a_channel_that_was_not_tried_is_not_recorded():
    config = _push_config()
    config["alerts"]["push_alerts"][0]["enabled"] = False

    mock_log = await _dispatch_and_collect_log("503", config=config)

    mock_log.assert_not_awaited()


@pytest.mark.asyncio
async def test_each_channel_tried_gets_its_own_entry_in_order():
    config = _push_config()
    config["alerts"]["push_alerts"] = [
        {"type": "ntfy", "url": "http://example.com/a", "monitors": "all"},
        {"type": "discord", "url": "http://example.com/b", "monitors": "all"},
    ]

    mock_log = await _dispatch_and_collect_log("503", config=config)

    mock_log.assert_awaited_once_with(
        "test", "down", [("ntfy", True), ("discord", True)]
    )


@pytest.mark.asyncio
async def test_a_failure_to_record_the_alert_does_not_stop_the_alert(caplog):
    import logging

    state = MonitorState(name="test", type="http")
    with patch("src.alerts.send_push_alert", new=AsyncMock(return_value=True)), \
         patch("src.alerts.db.save_state", new=AsyncMock()) as mock_save, \
         patch(
             "src.alerts.db.insert_alert_log",
             new=AsyncMock(side_effect=RuntimeError("database is down")),
         ), caplog.at_level(logging.WARNING, logger="src.alerts"):
        await dispatch_alerts(
            config=_push_config(), state=state, new_status="503", error="x",
            response_ms=1.0,
        )

    assert "Could not record the alert for 'test'" in caplog.text
    # The cooldown is still saved: the alert itself went out.
    mock_save.assert_awaited_once()


# --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_push_alert_secret_not_in_logs(caplog):
    """A push alert never writes its secret to the logs, on success or failure."""
    import httpx

    import src.main  # noqa: F401  (sets the httpx log level)

    token = "123:not-a-real-bot-token"
    real_client = httpx.AsyncClient

    for code in (200, 401):
        transport = httpx.MockTransport(
            lambda request, code=code: httpx.Response(code, json={"ok": code == 200})
        )

        def client(*args, transport=transport, **kwargs):
            return real_client(*args, transport=transport, **kwargs)

        caplog.clear()
        with caplog.at_level(logging.DEBUG), patch(
            "src.alerts.httpx.AsyncClient", client
        ):
            await send_push_alert(
                channel={"type": "telegram", "bot_token": token, "chat_id": "-100"},
                monitor_name="test-monitor",
                status="down",
                error="Connection refused",
                response_ms=1500.0,
                config={"global": {"language": "en"}},
            )
        assert caplog.records, "the alert should have logged its result"
        assert token not in caplog.text


# Each channel type that carries a secret, with every secret it carries. The webhook
# types and ntfy hold it in the URL, ntfy also in a token or a login, and CallMeBot
# in the API key that goes into the request URL.
_SECRET_CHANNELS = {
    "discord": (
        {"type": "discord",
         "url": "https://discord.example.test/api/webhooks/1/x-discord"},
        ["x-discord"],
    ),
    "mattermost": (
        {"type": "mattermost", "url": "https://chat.example.test/hooks/x-mattermost"},
        ["x-mattermost"],
    ),
    "rocketchat": (
        {"type": "rocketchat", "url": "https://chat.example.test/hooks/x-rocketchat"},
        ["x-rocketchat"],
    ),
    "slack": (
        {"type": "slack", "url": "https://hooks.example.test/services/x-slack"},
        ["x-slack"],
    ),
    "generic": (
        {"type": "generic", "url": "https://hooks.example.test/in?key=x-generic"},
        ["x-generic"],
    ),
    "ntfy-token": (
        {"type": "ntfy", "url": "https://ntfy.example.test/x-topic",
         "token": "x-token"},
        ["x-topic", "x-token"],
    ),
    "ntfy-login": (
        {"type": "ntfy", "url": "https://ntfy.example.test/x-topic",
         "username": "x-user", "password": "x-password"},
        ["x-topic", "x-password"],
    ),
    "callmebot": (
        {"type": "callmebot", "channel": "whatsapp", "phone": "+15550100",
         "api_key": "x-apikey"},
        ["x-apikey"],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_SECRET_CHANNELS))
async def test_every_push_alert_type_keeps_its_secrets_out_of_the_logs(caplog, name):
    """No push alert type writes a secret to the logs, whether the channel accepts
    the message, refuses it, or can't be reached."""
    import httpx

    import src.main  # noqa: F401  (sets the httpx log level)

    channel, secrets = _SECRET_CHANNELS[name]
    real_client = httpx.AsyncClient

    def unreachable(request):
        raise httpx.ConnectError("connection refused", request=request)

    handlers = {
        "accepted": lambda request: httpx.Response(200, text="Message queued"),
        "refused": lambda request: httpx.Response(401, text="Unauthorized"),
        "unreachable": unreachable,
    }
    for outcome, handler in handlers.items():
        transport = httpx.MockTransport(handler)

        def client(*args, transport=transport, **kwargs):
            return real_client(*args, transport=transport, **kwargs)

        caplog.clear()
        with caplog.at_level(logging.DEBUG), patch(
            "src.alerts.httpx.AsyncClient", client
        ):
            await send_push_alert(
                channel=channel,
                monitor_name="test-monitor",
                status="down",
                error="Connection refused",
                response_ms=1500.0,
                config={"global": {"language": "en"}},
            )
        assert caplog.records, f"the alert should have logged its result ({outcome})"
        for secret in secrets:
            assert secret not in caplog.text, f"{secret} was logged ({outcome})"



# ======================================================================================
# What the alert messages are made of: a monitor name and an error text can hold
# anything, so each channel gets them in a form it cannot misread.
# ======================================================================================
_EN = {"global": {"language": "en"}}
_BREAKOUT = "boom ``` @everyone [click](http://evil.example)"


async def _sent_through_real_httpx(channel, monitor_name, error):
    """Send one alert through httpx's real request building, with a stand-in
    server, and return the request that would have gone out."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="ok")

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        return real_client(transport=httpx.MockTransport(handler))

    with patch("src.alerts.httpx.AsyncClient", client):
        ok = await send_push_alert(channel, monitor_name, "down", error, 5.0, _EN)
    return ok, seen


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_type", ["discord", "mattermost", "slack", "telegram"])
async def test_chat_alert_error_cannot_close_the_code_fence(channel_type):
    """A backtick in the error text would end the code fence, so the rest of
    the text would be shown as ordinary message text with links and mentions
    active. The fence is opened and closed exactly once."""
    channel = {"type": channel_type, "url": "https://chat.example.lan/hook",
               "bot_token": "1:abc", "chat_id": "2"}
    ok, seen = await _sent_through_real_httpx(channel, "web", _BREAKOUT)
    assert ok is True
    body = json.loads(seen[0].content)
    text = body.get("content") or body["text"]
    assert text.count("```") == 2
    assert "boom ''' @everyone" in text


@pytest.mark.asyncio
async def test_discord_alert_switches_off_every_ping():
    """The message carries allowed_mentions with nothing allowed, so no text in
    it can notify a person, a role, or the whole channel."""
    ok, seen = await _sent_through_real_httpx(
        {"type": "discord", "url": "https://discord.example/hook"},
        "@everyone <@&123456>", "down",
    )
    assert ok is True
    assert json.loads(seen[0].content)["allowed_mentions"] == {"parse": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_type", ["mattermost", "slack", "generic"])
async def test_other_webhook_alerts_have_no_discord_field(channel_type):
    ok, seen = await _sent_through_real_httpx(
        {"type": channel_type, "url": "https://chat.example.lan/hook"}, "web", "x",
    )
    assert ok is True
    assert "allowed_mentions" not in json.loads(seen[0].content)


@pytest.mark.parametrize(
    "name, expected",
    [
        ("plain", "*plain*"),
        ("my_site", "*my*\\_*site*"),
        ("a*b*c", "*a*\\**b*\\**c*"),
        ("x[y", "*x*\\[*y*"),
        ("_", "\\_"),
        ("a`b", "*a*\\`*b*"),
        ("a\\b", "*a\u29f5b*"),
        ("café_x", "*café*\\_*x*"),
        ("My Site", "*My Site*"),
        ("a _ b", "*a* \\_ *b*"),
        ("_ _", "\\_ \\_"),
        ("a_ b", "*a*\\_ *b*"),
        ("a _b", "*a* \\_*b*"),
    ],
)
def test_telegram_bold_escapes_what_starts_formatting(name, expected):
    """Telegram refuses a whole message it cannot parse, so one underscore in
    a name would lose the alert. Escaping is not allowed inside bold, so the
    bold is closed and opened again around each escaped character."""
    assert alerts_module._telegram_bold(name) == expected


@pytest.mark.asyncio
async def test_telegram_alert_escapes_the_name_and_the_error():
    ok, seen = await _sent_through_real_httpx(
        {"type": "telegram", "bot_token": "1:abc", "chat_id": "2"},
        "my_site", "path C:\\x ``` end",
    )
    assert ok is True
    text = json.loads(seen[0].content)["text"]
    assert text.startswith("🔴 *my*\\_*site* *is DOWN*")
    assert "C:\\x ''' end" in text
    assert "C:\\\\x" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["café", "web 😀", "a\u202eb", "日本語"])
async def test_ntfy_alert_with_non_ascii_name_is_sent(name):
    """An HTTP header can only carry ASCII. Sent as it was, the request failed
    inside httpx and the alert never left. The title is RFC 2047 encoded, which
    ntfy decodes."""
    ok, seen = await _sent_through_real_httpx(
        {"type": "ntfy", "url": "https://ntfy.example.lan/t"}, name, "boom",
    )
    assert ok is True
    title = seen[0].headers["title"]
    assert title.startswith("=?UTF-8?B?") and title.endswith("?=")
    decoded = email.header.decode_header(title)[0]
    assert decoded[0].decode("utf-8") == f"{name} is DOWN"


@pytest.mark.asyncio
async def test_ntfy_alert_with_ascii_name_keeps_a_plain_title():
    ok, seen = await _sent_through_real_httpx(
        {"type": "ntfy", "url": "https://ntfy.example.lan/t"}, "web", "boom",
    )
    assert ok is True
    assert seen[0].headers["title"] == "web is DOWN"


@pytest.mark.asyncio
async def test_email_alert_keeps_hostile_text_out_of_the_headers():
    """A name or error with a header line in it stays in the subject or body.
    The message has no header it did not set itself."""
    sent = []

    async def fake_send(message, **kwargs):
        sent.append(message)

    config = {
        "global": {"language": "en"},
        "alerts": {"email": {
            "from": "a@example.com", "from_name": "UH", "smtp_host": "smtp.example.lan",
            "smtp_port": 25, "to": ["b@example.com"], "subject_prefix": "[UH]",
        }},
    }
    with patch("src.alerts.aiosmtplib.send", fake_send):
        await send_email_alert(
            config, "web\u202e @here", "down", "err\nBcc: evil@example.com", 5.0,
        )
    message = sent[0]
    assert sorted(message.keys()) == [
        "Content-Transfer-Encoding", "Content-Type", "From", "MIME-Version",
        "Subject", "To",
    ]
    assert message["Bcc"] is None


def test_system_notice_to_discord_switches_off_every_ping():
    """A notice names things from the configuration (a credential file name,
    for one), so its text could hold a mention like any alert."""
    from src.system_notice import _build_push_request

    _, _, kwargs = _build_push_request(
        {"type": "discord", "url": "https://discord.example/hook"},
        "The configuration has an error", "credentials.d/@everyone.ini is not valid",
    )
    assert kwargs["json"]["allowed_mentions"] == {"parse": []}


def test_system_notice_to_ntfy_encodes_a_non_ascii_title():
    from src.system_notice import _build_push_request

    request = httpx.Request(
        "POST", "https://ntfy.example.lan/t",
        headers=_build_push_request(
            {"type": "ntfy", "url": "https://ntfy.example.lan/t"}, "Étude ok", "body",
        )[2]["headers"],
        content=b"x",
    )
    assert email.header.decode_header(request.headers["title"])[0][0].decode() == "Étude ok"


def test_header_text_encodes_a_line_break_too():
    """A line break in a header would be a second header, or an error."""
    encoded = alerts_module.header_text("web\r\nX-Evil: 1")
    assert "\n" not in encoded and encoded.startswith("=?UTF-8?B?")


# --- Slack reads <...> and & as control characters -----------------------------------


@pytest.mark.asyncio
async def test_slack_alert_writes_control_characters_as_entities():
    """Slack turns `<!channel>`, `<@U123>`, and `<https://x|y>` in message text into
    a mention or a link, even inside a code box, and reads `&` as an entity."""
    ok, seen = await _sent_through_real_httpx(
        {"type": "slack", "url": "https://hooks.example.test/services/T/B/x"},
        "a<b & c", "<!channel> <@U123> <https://evil.example|click> & done",
    )
    assert ok is True
    text = json.loads(seen[0].content)["text"]
    assert "<" not in text and ">" not in text
    assert text.startswith("🔴 *a&lt;b &amp; c* *is DOWN*")
    assert "&lt;!channel&gt; &lt;@U123&gt; &lt;https://evil.example|click&gt; &amp; done" in text


@pytest.mark.parametrize("channel_type", ["discord", "mattermost", "rocketchat"])
@pytest.mark.asyncio
async def test_other_text_webhooks_keep_angle_brackets_as_written(channel_type):
    ok, seen = await _sent_through_real_httpx(
        {"type": channel_type, "url": "https://hooks.example.test/x-hook"},
        "a<b", "<!channel> & done",
    )
    assert ok is True
    key = "content" if channel_type == "discord" else "text"
    text = json.loads(seen[0].content)[key]
    assert "<!channel> & done" in text and "&amp;" not in text


def test_system_notice_to_slack_writes_control_characters_as_entities():
    from src.system_notice import _build_push_request

    _, _, kwargs = _build_push_request(
        {"type": "slack", "url": "https://hooks.example.test/services/T/B/x"},
        "The configuration has an error", "credentials.d/<!channel>.ini & more",
    )
    assert kwargs["json"]["text"] == (
        "*The configuration has an error*\ncredentials.d/&lt;!channel&gt;.ini &amp; more"
    )


@pytest.mark.parametrize("name", [
    "Uptime Herald", "Acme, Inc.", "Ops (night)", "a <b>", "me@example.org",
    'The "Herald"', "Größe, Ltd",
])
@pytest.mark.asyncio
async def test_from_name_never_changes_the_sender_address(name):
    from src.system_notice import _send_email

    sent = []

    async def fake_send(message, **kwargs):
        sent.append(message)

    email_cfg = {
        "from": "herald@example.com", "from_name": name, "to": ["b@example.com"],
        "smtp_host": "smtp.example.lan", "smtp_port": 25,
    }
    config = {"global": {"language": "en"}, "alerts": {"email": email_cfg}}
    with patch("src.alerts.aiosmtplib.send", fake_send):
        await send_email_alert(config, "web", "down", "err", 5.0)
        await _send_email(email_cfg, "[Notice]", "Title", "Body")

    assert len(sent) == 2
    for message in sent:
        (address,) = message["From"].addresses
        assert (address.display_name, address.addr_spec) == (name, "herald@example.com")


@pytest.mark.asyncio
async def test_system_notice_is_sent_to_every_channel_at_the_same_time(monkeypatch):
    """The monitoring loop waits for a notice, so slow channels must not add up."""
    import asyncio

    from src import system_notice

    both = asyncio.Barrier(2)

    async def fake_push(channel, title, body):
        await asyncio.wait_for(both.wait(), timeout=2)
        return True

    monkeypatch.setattr(system_notice, "_send_push", fake_push)
    config = {"global": {"language": "en"}, "alerts": {"push_alerts": [
        {"name": "a", "type": "discord"}, {"name": "b", "type": "slack"},
    ]}}
    assert await system_notice.send_system_notice(config, "Title", "Body") == 2


@pytest.mark.asyncio
async def test_a_push_alert_ends_when_the_answer_never_does(monkeypatch, caplog):
    """An answer that keeps arriving never reaches the timeout of the request. The
    alert has to end anyway, because the monitor is not checked while it is sent."""
    import asyncio

    from src import system_notice

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.01)
                yield b"x"

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=Endless()))
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    monkeypatch.setattr(alerts_module, "PUSH_LIMIT_SECONDS", 0.1)
    channel = {
        "name": "Team", "type": "generic", "url": "https://hooks.example.com/x",
        "monitors": "all",
    }
    config = {"global": {"language": "en"}, "alerts": {"push_alerts": [channel]}}

    accepted = await asyncio.wait_for(alerts_module._dispatch_push_alert_channel(
        channel, config, "web", "down", "err", 5.0, set(),
    ), timeout=5)
    sent = await asyncio.wait_for(
        system_notice.send_system_notice(config, "Title", "Body"), timeout=5,
    )

    assert accepted is False and sent == 0
    assert caplog.text.count("no complete answer within 0.1 seconds") == 2
