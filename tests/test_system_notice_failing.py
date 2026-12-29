# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_system_notice_failing.py - The other alerts are told when an alert fails.
"""

import logging
import socket
import ssl

import aiosmtplib
import httpx
import pytest

from src import system_notice, warning_log
from src.alerts import push_topic, log_push_failed, log_push_refused

SLACK = {"name": "Slack", "type": "slack", "url": "https://s.test/x-token"}
OTHER = {"name": "Other", "type": "discord", "url": "https://d.test/y"}
CONFIG = {"global": {}, "alerts": {"push_alerts": [SLACK, OTHER]}}


@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def send(channel, title, body):
        calls.append((channel["name"], title, body))
        return True

    monkeypatch.setattr(system_notice, "_send_push", send)
    system_notice._told.clear()
    system_notice._retry_at.clear()
    monkeypatch.setattr(system_notice, "_RETRY_SECONDS", 0)
    warning_log.install()
    warning_log.recent.clear()
    yield calls
    warning_log.recent.clear()
    system_notice._told.clear()


@pytest.mark.asyncio
async def test_the_other_alerts_are_told_once_until_it_works_again(sent):
    for _ in range(2):
        log_push_refused(SLACK, 401, "invalid_token", SLACK["url"])
        await system_notice.notify_failing_alerts(CONFIG)
    assert sent == [(
        "Other", "An alert channel is failing",
        "Push alert 'Slack' (slack) was refused with status code 401. "
        "The error message from the service is invalid_token.",
    )]
    warning_log.recent.resolve("push:Slack")
    await system_notice.notify_failing_alerts(CONFIG)
    log_push_refused(SLACK, 401, "invalid_token", SLACK["url"])
    await system_notice.notify_failing_alerts(CONFIG)
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_one_that_works_again_during_the_round_is_not_told_about(
    sent, monkeypatch,
):
    async def send(channel, title, body):
        sent.append((channel["name"], title, body))
        warning_log.recent.resolve("push:Other")
        return True

    monkeypatch.setattr(system_notice, "_send_push", send)
    log_push_refused(SLACK, 401, "x", SLACK["url"])
    log_push_refused(OTHER, 500, "y", OTHER["url"])
    await system_notice.notify_failing_alerts(CONFIG)
    assert [call[0] for call in sent] == ["Other"]


@pytest.mark.asyncio
async def test_working_again_during_a_refused_notice_is_seen(sent, monkeypatch):
    monkeypatch.setattr(system_notice, "_RETRY_SECONDS", 300)

    async def send(channel, title, body):
        warning_log.recent.resolve("push:Slack")
        return False

    monkeypatch.setattr(system_notice, "_send_push", send)
    log_push_refused(SLACK, 401, "x", SLACK["url"])
    await system_notice.notify_failing_alerts(CONFIG)
    system_notice._forget_recovered()
    assert system_notice._retry_at == {}


@pytest.mark.asyncio
async def test_the_undelivered_warning_goes_once_it_is_delivered(sent, monkeypatch):
    accept = False

    async def send(channel, title, body):
        return accept

    monkeypatch.setattr(system_notice, "_send_push", send)

    def listed():
        return [e for e in warning_log.recent.entries()
                if e["message"].startswith("No channel accepted")]

    log_push_refused(SLACK, 401, "x", SLACK["url"])
    await system_notice.notify_failing_alerts(CONFIG)
    await system_notice.notify_failing_alerts(CONFIG)
    assert len(listed()) == 1
    accept = True
    await system_notice.notify_failing_alerts(CONFIG)
    assert listed() == []


def _refused_connection():
    try:
        try:
            raise ConnectionRefusedError("https://s.test/x-token")
        except OSError as cause:
            raise httpx.ConnectError("all attempts failed") from cause
    except httpx.ConnectError as error:
        return error


@pytest.mark.parametrize("error, why", [
    (_refused_connection(), "the connection was refused"),
    (httpx.ReadTimeout("x-token"), "it did not answer in time"),
    (socket.gaierror(socket.EAI_NONAME, "x-token"), "its address could not be found"),
    (ssl.SSLCertVerificationError("x-token"), "its certificate was not accepted"),
    (aiosmtplib.SMTPAuthenticationError(535, "x-token"),
     "the server refused the login"),
    (ValueError("x-token"), "see the container logs"),
    (httpx.RemoteProtocolError("x-token"), "see the container logs"),
    (aiosmtplib.SMTPServerDisconnected("x-token"), "see the container logs"),
])
@pytest.mark.asyncio
async def test_the_notice_says_why_without_the_error_text(sent, error, why):
    log_push_failed(SLACK, "Shop", error)
    await system_notice.notify_failing_alerts(CONFIG)
    assert sent[0][2] == f"Push alert 'Slack' (slack) could not be sent: {why}"


@pytest.mark.asyncio
async def test_a_failed_notice_is_not_told_about(sent):
    log_push_refused(SLACK, 401, "x", SLACK["url"], tell=False)
    await system_notice.notify_failing_alerts(CONFIG)
    assert sent == []


@pytest.mark.asyncio
async def test_it_is_tried_again_when_no_alert_took_the_notice(sent, monkeypatch):
    log_push_refused(SLACK, 401, "x", SLACK["url"])
    await system_notice.notify_failing_alerts({"global": {}, "alerts": {}})
    await system_notice.notify_failing_alerts(CONFIG)
    assert [call[0] for call in sent] == ["Other"]


@pytest.mark.asyncio
async def test_a_channel_that_failed_only_a_notice_is_tried_again(sent):
    log_push_refused(SLACK, 401, "x", SLACK["url"])
    log_push_refused(OTHER, 500, "y", OTHER["url"], tell=False)
    await system_notice.notify_failing_alerts(CONFIG)
    assert [call[0] for call in sent] == ["Other"]


@pytest.mark.asyncio
async def test_a_later_failure_does_not_drop_what_is_to_be_told(sent):
    log_push_refused(SLACK, 401, "x", SLACK["url"])
    log_push_refused(SLACK, 500, "notice failed", SLACK["url"], tell=False)
    await system_notice.notify_failing_alerts(CONFIG)
    assert sent[0][2].startswith(
        "Push alert 'Slack' (slack) was refused with status code 401."
    )


@pytest.mark.asyncio
async def test_alerts_that_read_the_same_are_told_about_once(sent):
    warning_log.recent.clear()
    tell = ("The email alert could not be sent: {reason}", {"reason": "x"})
    for group in ("a", "b"):
        logging.getLogger("src.alerts").error(
            "failed %s", group, extra={"topic": f"email:{group}", "tell": tell}
        )
    await system_notice.notify_failing_alerts(CONFIG)
    assert [call[2] for call in sent] == [
        "The email alert could not be sent: x"] * 2  # one to each push alert


@pytest.mark.asyncio
async def test_a_channel_with_an_old_failure_is_still_told(sent):
    log_push_refused(OTHER, 500, "y", OTHER["url"])
    await system_notice.notify_failing_alerts(CONFIG)
    sent.clear()
    log_push_refused(SLACK, 401, "x", SLACK["url"])
    await system_notice.notify_failing_alerts(CONFIG)
    assert [call[0] for call in sent] == ["Other"]


@pytest.mark.asyncio
async def test_a_new_failure_between_two_rounds_is_told_about(sent):
    log_push_refused(SLACK, 401, "x", SLACK["url"])
    await system_notice.notify_failing_alerts(CONFIG)
    warning_log.recent.resolve(push_topic(SLACK))
    log_push_refused(SLACK, 401, "x", SLACK["url"])
    await system_notice.notify_failing_alerts(CONFIG)
    assert len(sent) == 2


def test_a_notice_that_gets_through_does_not_clear_a_failed_alert():
    topic = push_topic(SLACK)
    log_push_refused(SLACK, 400, "no monitor", SLACK["url"])
    log_push_refused(SLACK, 500, "busy", SLACK["url"], tell=False)
    assert len(warning_log.recent.entries()) == 2
    warning_log.recent.notice_sent(topic)
    (entry,) = warning_log.recent.entries()
    assert "status code 400." in entry["message"]
    assert topic in warning_log.recent.to_tell()
    warning_log.recent.resolve(topic)
    assert warning_log.recent.entries() == []


def test_a_notice_that_gets_through_clears_a_failed_notice():
    log_push_refused(SLACK, 500, "busy", SLACK["url"], tell=False)
    warning_log.recent.notice_sent(push_topic(SLACK))
    assert warning_log.recent.entries() == []


@pytest.mark.parametrize("kind, answer, shown", [
    ("slack", "invalid_token", "is invalid_token."),
    ("telegram", '{"description":"Bad Request: chat not found"}',
     "is chat not found."),
    ("discord", '{"message": "unknown webhook", "echo": "x-token"}',
     "is Unknown Webhook."),
    ("slack", "bad text x-token Shop", "available in the Uptime Herald container"),
    ("generic", "invalid_token x-token", "available in the Uptime Herald container"),
])
@pytest.mark.asyncio
async def test_only_a_known_error_message_leaves_the_logs(sent, kind, answer, shown):
    channel = {**SLACK, "type": kind}
    log_push_refused(channel, 403, answer, channel["url"])
    await system_notice.notify_failing_alerts(CONFIG)
    listed = warning_log.recent.entries()[0]["message"]
    for text in (sent[0][2], listed):
        assert "was refused with status code 403." in text and shown in text
        assert "x-token" not in text and "Shop" not in text
