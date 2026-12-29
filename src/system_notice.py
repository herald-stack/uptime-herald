# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
system_notice.py - Delivers system notices through the alert channels.

Deliver system notices -- messages about Uptime Herald itself (such as a
database approaching end of support) rather than about a monitor.

They go out through the same channels as monitor alerts. Which ones:

  * every enabled channel (each entry in the email block's recipients, and
    each entry in push_alerts), except one that says `system: false` in
    alerts.yaml.

A notice about a failing alert also leaves out the alerts it is about.

`system` is true when it is left out, so a channel has to say no. If every
enabled channel says `system: false`, a notice is only written to the log.

alerts.py's senders are built around a monitor name, status and latency,
so this module has its own small senders using the same wire formats.
"""

import asyncio
import base64
import logging
import time
from datetime import datetime, timezone
from email.message import EmailMessage

import aiosmtplib
import httpx

from src import warning_log
from src.alerts import (
    email_topic,
    push_topic,
    _safe_format,
    _t,
    alert_name,
    callmebot_accepted,
    callmebot_url,
    from_header,
    header_text,
    log_push_refused,
    push_limit,
    slack_escape,
)
from src.config import email_recipient_config
from src.log_safety import scrubbed_email_error, scrubbed_error

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------
def system_targets(config: dict) -> list[tuple[str, dict]]:
    """The ("email" | "push", channel config) pairs a notice should go to.

    Every enabled channel, except one with `system: false`. Possibly empty.
    """
    alerts_cfg = config.get("alerts", {}) or {}
    candidates: list[tuple[str, dict]] = []
    email_cfg = alerts_cfg.get("email") or {}
    for recipient in email_cfg.get("recipients") or []:
        if recipient.get("enabled", True):
            candidates.append(("email", email_recipient_config(email_cfg, recipient)))
    for channel in alerts_cfg.get("push_alerts") or []:
        if channel.get("enabled", True):
            candidates.append(("push", channel))
    # `system` is true unless the channel says false.
    return [c for c in candidates if c[1].get("system", True)]


# --------------------------------------------------------------------------------------
async def send_system_notice(
    config: dict, title: str, body: str, skip: set[str] | None = None,
    quiet: bool = False, topic: str | None = None,
) -> int:
    """Send a notice to its targets; returns how many accepted it. A channel whose
    /api/warnings topic is in `skip` is left out. `quiet` is for a notice already
    logged as not accepted. With `topic`, the warning that it wasn't accepted stays on
    /api/warnings until that topic is resolved.

    Each target is isolated: one broken channel can't stop the others. They are sent
    at the same time, because the monitoring loop waits for this, and the timeouts of
    several channels that don't answer would add up.
    """
    # Notices use their own subject prefix, not the email alert's
    # subject_prefix, which belongs to monitor alerts. It is not configurable.
    subject_prefix = _t(config).gettext("[Uptime Herald Notice]")

    async def send(kind: str, channel: dict) -> bool:
        try:
            if kind == "email":
                return await _send_email(channel, subject_prefix, title, body)
            async with push_limit():
                return await _send_push(channel, title, body)
        except Exception as e:
            if kind == "email":
                logger.error(
                    "System notice failed on the email alert: %s",
                    scrubbed_email_error(e, channel),
                    extra={
                        "topic": email_topic(channel), "answer": type(e).__name__,
                    },
                )
            else:
                logger.error(
                    "System notice failed on push alert '%s' (%s): %s",
                    alert_name(channel), channel.get("type", "generic"),
                    scrubbed_error(e, channel),
                    extra={"topic": push_topic(channel), "answer": type(e).__name__},
                )
            return False

    targets = [
        (kind, channel) for kind, channel in system_targets(config)
        if (email_topic if kind == "email" else push_topic)(channel)
        not in (skip or set())
    ]
    sent = sum(await asyncio.gather(*(send(*target) for target in targets)))
    if not sent and targets and not quiet:
        logger.warning(
            "No channel accepted the system notice %r", title,
            extra={"topic": topic},
        )
    return sent


# The failing alerts that the other alerts have been told about, and how many times
# each had recovered by then.
_told: dict[str, int] = {}
# When to try again to tell about an alert whose notice no channel accepted.
_retry_at: dict[str, tuple[float, int]] = {}
_RETRY_SECONDS = 300
# The /api/warnings topic of a notice about a failing alert that no channel accepted.
_UNTOLD = "untold"


# --------------------------------------------------------------------------------------
def _failing_text(tell: tuple[str, dict], config: dict) -> str:
    """The text of the notice about one failing alert, in the configured language."""
    template, values = tell
    t = _t(config)
    values = dict(values)
    if "reason" in values:
        # Bound first, so that the extraction of translatable text skips this.
        reason = values["reason"]
        values["reason"] = t.gettext(reason)
    return _safe_format(t.gettext(template), **values)


# --------------------------------------------------------------------------------------
def _forget_recovered() -> None:
    """Forget what was told about the alerts that have worked since."""
    # An alert that works again has no entry left.
    current = warning_log.recent.topics()
    for topic in list(_told):
        if topic not in current or warning_log.recent.recoveries(topic) != _told[topic]:
            del _told[topic]
    for topic, (_when, recovered) in list(_retry_at.items()):
        if topic not in current or warning_log.recent.recoveries(topic) != recovered:
            del _retry_at[topic]


# --------------------------------------------------------------------------------------
def _still_failing(topics: list[str], text: str, config: dict) -> list[str]:
    """The topics that `text` is still true of. One may have worked again while the
    notices before this one were being sent."""
    current = warning_log.recent.to_tell()
    return [
        topic for topic in topics
        if topic in current and _failing_text(current[topic], config) == text
    ]


# --------------------------------------------------------------------------------------
def _record_outcome(topics: list[str], sent: int, text: str) -> None:
    """Keep what was told, or set when to try again."""
    if sent:
        for topic in topics:
            _retry_at.pop(topic, None)
        return
    if not any(topic in _retry_at for topic in topics):
        logger.info("The system notice was not delivered: %s", text)
    for topic in topics:
        # The count from before sending, so that working again during the send is seen.
        _retry_at[topic] = (time.monotonic() + _RETRY_SECONDS, _told.pop(topic))


# --------------------------------------------------------------------------------------
async def notify_failing_alerts(config: dict) -> None:
    """Tell the other alerts about each alert that has started to fail.

    A failing alert is told about once, until it works again. When no channel accepts
    the notice, it is tried again after _RETRY_SECONDS.
    """
    _forget_recovered()
    failing = warning_log.recent.to_tell()
    # Alerts that read the same, such as email entries that share a mail server, are
    # told about in one notice.
    notices: dict[str, list[str]] = {}
    for topic, tell in failing.items():
        if topic not in _told and time.monotonic() >= _retry_at.get(topic, (0, 0))[0]:
            notices.setdefault(_failing_text(tell, config), []).append(topic)
    for text, listed in notices.items():
        topics = _still_failing(listed, text, config)
        if not topics:
            continue
        # Claimed before sending, so it isn't sent twice.
        for topic in topics:
            _told[topic] = warning_log.recent.recoveries(topic)
        sent = await send_system_notice(
            config,
            _t(config).gettext("An alert channel is failing"),
            text,
            # Only the channels this notice is about. Another may have failed once
            # and work again, which nothing shows until something is sent to it.
            skip=set(topics),
            quiet=any(topic in _retry_at for topic in topics),
            topic=_UNTOLD,
        )
        _record_outcome(topics, sent, text)
    # Nothing is waiting to be told any more.
    if not _retry_at:
        warning_log.recent.resolve(_UNTOLD)


# --------------------------------------------------------------------------------------
async def _send_email(
    email_cfg: dict, subject_prefix: str, title: str, body: str,
) -> bool:
    message = EmailMessage()
    message["From"] = from_header(email_cfg)
    message["To"] = ", ".join(email_cfg["to"])
    message["Subject"] = f"{subject_prefix} {title}"
    message.set_content(body)
    await aiosmtplib.send(
        message,
        hostname=email_cfg["smtp_host"],
        port=email_cfg["smtp_port"],
        username=email_cfg.get("smtp_user"),
        password=email_cfg.get("smtp_password"),
        start_tls=True,
        timeout=30,
    )
    warning_log.recent.notice_sent(email_topic(email_cfg))
    return True


# Webhook channels that take a single text field: type -> (field, bold mark).
_TEXT_WEBHOOKS = {
    "discord": ("content", "**"),
    "mattermost": ("text", "**"),
    "rocketchat": ("text", "**"),
    "rocket.chat": ("text", "**"),
    "slack": ("text", "*"),
}


# --------------------------------------------------------------------------------------
def _ntfy_request(channel: dict, title: str, body: str) -> tuple[str, str, dict]:
    headers = {
        "Title": header_text(title),
        "Priority": channel.get("priority", "default"),
    }
    if channel.get("username") is not None:
        creds = base64.b64encode(
            f"{channel['username']}:{channel.get('password') or ''}".encode()
        ).decode()
        headers["Authorization"] = f"Basic {creds}"
    elif channel.get("token") is not None:
        headers["Authorization"] = f"Bearer {channel['token']}"
    return "POST", channel["url"], {
        "content": body.encode("utf-8"), "headers": headers,
    }


# --------------------------------------------------------------------------------------
def _callmebot_request(
    channel: dict, title: str, body: str,
) -> tuple[str, str, dict]:
    return "GET", callmebot_url(channel, f"{title}\n{body}"), {}


# --------------------------------------------------------------------------------------
def _build_push_request(
    channel: dict, title: str, body: str,
) -> tuple[str, str, dict]:
    """(method, url, httpx kwargs) for one push channel."""
    ctype = channel.get("type", "generic")
    if ctype in _TEXT_WEBHOOKS:
        field, mark = _TEXT_WEBHOOKS[ctype]
        if ctype == "slack":
            title, body = slack_escape(title), slack_escape(body)
        payload: dict[str, object] = {field: f"{mark}{title}{mark}\n{body}"}
        if ctype == "discord":
            # An empty `parse` list switches off every ping the text could cause.
            payload["allowed_mentions"] = {"parse": []}
        return "POST", channel["url"], {"json": payload}
    if ctype == "telegram":
        url = f"https://api.telegram.org/bot{channel['bot_token']}/sendMessage"
        # No parse_mode: the text is plain, and Markdown parsing would choke
        # on underscores or brackets in a version string or URL.
        return "POST", url, {
            "json": {"chat_id": channel["chat_id"], "text": f"{title}\n{body}"},
        }
    if ctype == "ntfy":
        return _ntfy_request(channel, title, body)
    if ctype == "callmebot":
        return _callmebot_request(channel, title, body)
    return "POST", channel["url"], {
        "json": {
            "type": "system_notice",
            "title": title,
            "message": body,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    }


# --------------------------------------------------------------------------------------
async def _send_push(channel: dict, title: str, body: str) -> bool:
    method, url, kwargs = _build_push_request(channel, title, body)
    async with httpx.AsyncClient(timeout=httpx.Timeout(10)) as client:
        if method == "GET":
            response = await client.get(url)
        else:
            response = await client.post(url, **kwargs)
    if channel.get("type") == "callmebot":
        accepted = callmebot_accepted(response.status_code, response.text)
    else:
        accepted = response.status_code < 400
    if not accepted:
        # The URL is deliberately not logged: webhook and ntfy URLs carry
        # a secret in the path, and the answer is logged without it.
        log_push_refused(
            channel, response.status_code, response.text, url, tell=False
        )
        return False
    warning_log.recent.notice_sent(push_topic(channel))
    return True
