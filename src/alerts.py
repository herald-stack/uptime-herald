# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
alerts.py - Sends email and push alerts when a monitor changes state.
"""

import asyncio
import base64
import logging
import re
import socket
import ssl
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.headerregistry import Address
from email.message import EmailMessage
from urllib.parse import urlencode

import aiosmtplib
import httpx

from src import db, warning_log
from src.config import email_recipient_config, entry_applies_to_monitor
from src.i18n import get_translations
from src.log_safety import scrub, scrubbed_email_error, scrubbed_error
from src.monitors.base import is_up
from src.state import MonitorState

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------------------
def _t(config: dict):
    """Get the gettext translation function for the configured language."""
    lang = config.get("global", {}).get("language", "en")
    return get_translations(lang)


# --------------------------------------------------------------------------------------
def _fence_safe(text: str) -> str:
    """Make text safe to put inside a code fence. A backtick in it would close
    the fence early, and everything after it would be shown as ordinary
    message text, with links and mentions active. Each backtick becomes an
    apostrophe."""
    return text.replace("`", "'")


# --------------------------------------------------------------------------------------
def slack_escape(text: str) -> str:
    """Text for a Slack message. Slack reads `<...>` in message text as a link, a
    mention of a person, or `<!channel>` and `<!here>`, even inside a code box,
    and reads `&` as the start of an entity, so those three characters are
    replaced with the entities Slack asks for. Slack shows them as written."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# Telegram's Markdown mode treats these characters as the start of formatting.
_TELEGRAM_SPECIAL = "_*`["


# --------------------------------------------------------------------------------------
def _bold_run(run: str) -> str:
    """A run of text in Telegram bold, with any space at either end left outside
    the markers, and nothing at all for an empty run or one that is only spaces."""
    core = run.strip()
    if not core:
        return run
    start = len(run) - len(run.lstrip())
    return f"{run[:start]}*{core}*{run[start + len(core):]}"


# --------------------------------------------------------------------------------------
def _telegram_bold(text: str) -> str:
    """The text in bold, for Telegram's Markdown mode. A character that starts
    formatting is escaped with a backslash, and Telegram does not allow that
    inside bold, so the bold is closed before it and opened again after it
    (*my*\\_*site*). A message Telegram cannot parse is refused as a whole, so
    one underscore in a monitor name would otherwise lose the alert. A
    backslash cannot be escaped reliably, so it is shown as a look-alike."""
    out: list[str] = []
    run: list[str] = []
    for char in text.replace("\\", "\u29f5"):
        if char in _TELEGRAM_SPECIAL:
            out.append(_bold_run("".join(run)))
            run = []
            out.append("\\" + char)
        else:
            run.append(char)
    out.append(_bold_run("".join(run)))
    return "".join(out)


# --------------------------------------------------------------------------------------
def _build_markdown_alert_text(
    monitor_name: str,
    status: str,
    error: str | None,
    response_ms: float,
    t,
    bold: str,
    multiline_fence: bool,
    expected_status: int | None = None,
    telegram: bool = False,
    slack: bool = False,
) -> str:
    """Build the up/down message body shared by discord, mattermost,
    rocketchat, slack, and telegram. They differ only in bold-marker style
    (`**` vs `*`) and code-fence formatting, which are parameters here, so all
    five channels stay in sync. Telegram also needs the name escaped for its
    own Markdown rules, and Slack needs `&`, `<`, and `>` written as entities.
    The error is plain text inside a code block, where Telegram's Markdown mode
    takes everything as written."""
    if telegram:
        shown = _telegram_bold(monitor_name)
    elif slack:
        shown = f"{bold}{slack_escape(monitor_name)}{bold}"
    else:
        shown = f"{bold}{monitor_name}{bold}"
    if is_up(status, expected_status):
        # Guarded the same way the DOWN path below already guards it: a
        # None response_ms here would raise TypeError from inside
        # dispatch_alerts, which run_check catches and logs -- so the
        # recovery alert would be silently dropped rather than sent.
        text = f"✅ {shown} {bold}{t.gettext('is UP')}{bold}"
        if response_ms is not None:
            text += f" — {response_ms:.0f}ms"
        return text

    text = f"🔴 {shown} {bold}{t.gettext('is DOWN')}{bold}"
    if error:
        snippet = _fence_safe(error[:500])
        if slack:
            snippet = slack_escape(snippet)
        text += f"\n```\n{snippet}\n```" if multiline_fence else f"\n```{snippet}```"
    if response_ms is not None:
        text += f"\n{t.gettext('Latency:')} {response_ms:.0f}ms"
    return text


# --------------------------------------------------------------------------------------
def header_text(text: str) -> str:
    """Text for an HTTP header value. A header can only carry printable ASCII,
    so text with other characters (an accent, an emoji, a translated word, a
    line break) is sent encoded as RFC 2047, which ntfy decodes. Sent as it
    is, the request would fail and the alert would never leave."""
    if text.isascii() and text.isprintable():
        return text
    return "=?UTF-8?B?" + base64.b64encode(text.encode("utf-8")).decode() + "?="


# --------------------------------------------------------------------------------------
def from_header(email_config: dict) -> Address:
    """The From header of an email. Address quotes a name that has a comma, a
    parenthesis, an @, or another character with a meaning in the header, which would
    otherwise change the sender address."""
    return Address(
        display_name=email_config.get("from_name", "Uptime Herald"),
        addr_spec=email_config["from"],
    )


# --------------------------------------------------------------------------------------
def _safe_format(template: str, **kwargs) -> str:
    """Format a translated string, tolerating a translation with a typo'd
    or missing placeholder rather than crashing the whole alert dispatch."""
    try:
        return template.format(**kwargs)
    except (KeyError, IndexError) as e:
        logger.warning("Translation string format failed (%s): %r", e, template)
        return template


# --------------------------------------------------------------------------------------
def reminder_due(state: MonitorState, cooldown: int) -> bool:
    """True when a monitor that is still down is due another down alert.

    A status change (down or up) is always alerted; this decides only the
    repeat alerts sent while a monitor stays down. One is due once
    `cooldown` seconds have passed since the last alert for this monitor
    (of either kind), or if none has been sent yet.
    """
    if state.last_alert_sent is None:
        return True

    try:
        last = datetime.fromisoformat(state.last_alert_sent)
    except (ValueError, TypeError):
        return True

    elapsed = datetime.now(timezone.utc) - last
    return elapsed.total_seconds() >= cooldown


# --------------------------------------------------------------------------------------
async def send_email_alert(
    config: dict,
    monitor_name: str,
    status: str,
    error: str | None,
    response_ms: float,
    expected_status: int | None = None,
    recipient: dict | None = None,
) -> bool:
    """Send an email alert via SMTP, to one `recipients` entry of the email
    alert (its `to` addresses).

    Returns True if the SMTP server accepted the message for delivery, False if
    it was rejected or the send failed. Acceptance is transport-level only: it
    doesn't mean the email reached an inbox (it could still be spam-filtered
    downstream with no bounce).
    """
    email_config = config["alerts"]["email"]
    if recipient is not None:
        email_config = email_recipient_config(email_config, recipient)

    subject_prefix = email_config.get("subject_prefix", "[Uptime Herald]")
    t = _t(config)
    # Same None guard as _build_markdown_alert_text: formatting None with
    # :.1f raises, and the resulting alert is swallowed by the caller.
    latency = "—" if response_ms is None else f"{response_ms:.1f}ms"
    if is_up(status, expected_status):
        subject = f"{subject_prefix} {monitor_name} {t.gettext('is UP')}"
        body = (
            _safe_format(
                t.gettext("Monitor '{name}' has recovered."), name=monitor_name
            )
            + "\n" + t.gettext("Latency:") + f" {latency}"
        )
    else:
        subject = f"{subject_prefix} {monitor_name} {t.gettext('is DOWN')}"
        body = (
            _safe_format(t.gettext("Monitor '{name}' is DOWN."), name=monitor_name)
            + "\n"
            + t.gettext("Error:") + f" {error or t.gettext('Unknown')}\n"
            + t.gettext("Latency:") + f" {latency}"
        )

    message = EmailMessage()
    message["From"] = from_header(email_config)
    message["To"] = ", ".join(email_config["to"])
    message["Subject"] = subject
    message.set_content(body)

    try:
        await aiosmtplib.send(
            message,
            hostname=email_config["smtp_host"],
            port=email_config["smtp_port"],
            username=email_config.get("smtp_user"),
            password=email_config.get("smtp_password"),
            start_tls=True,
            timeout=30,
        )
        logger.info(
            "Email alert sent for '%s', monitor status: %s", monitor_name, status
        )
        warning_log.recent.resolve(email_topic(email_config))
        return True
    except Exception as e:
        logger.error(
            "Failed to send email alert for '%s': %s", monitor_name,
            scrubbed_email_error(e, email_config),
            extra={
                "topic": email_topic(email_config), "tell": _email_failed(e),
                "answer": type(e).__name__,
            },
        )
        return False


# --------------------------------------------------------------------------------------
def _errors_behind(error: BaseException) -> list[BaseException]:
    """The error, those that caused it, and those grouped in any of them."""
    found: list[BaseException] = []
    waiting = [error]
    while waiting and len(found) < 20:
        current = waiting.pop(0)
        found.append(current)
        behind = current.__cause__ or current.__context__
        waiting.extend([behind] if behind is not None else [])
        waiting.extend(getattr(current, "exceptions", ()))
    return found


# A name that can't be looked up, as socket.getaddrinfo() numbers it.
_LOOKUP_ERRORS = {socket.EAI_NONAME, socket.EAI_AGAIN, socket.EAI_FAIL}


def N_(text: str) -> str:
    """Mark text for translation where it is used later (see system_notice)."""
    return text


# What kind of error means what. The first that matches is used.
_REASONS: tuple[tuple[tuple[type[BaseException], ...], str], ...] = (
    ((aiosmtplib.SMTPAuthenticationError,), N_("the server refused the login")),
    ((aiosmtplib.SMTPRecipientsRefused,), N_("the server refused the recipients")),
    ((TimeoutError, httpx.TimeoutException), N_("it did not answer in time")),
    ((ssl.SSLCertVerificationError,), N_("its certificate was not accepted")),
    ((ssl.SSLError,), N_("the secure connection failed")),
    ((socket.gaierror,), N_("its address could not be found")),
    ((ConnectionRefusedError,), N_("the connection was refused")),
)


# The connection was made and then lost, or the answer could not be read, so the
# service can't be said to be unreachable.
_REACHED = (
    aiosmtplib.SMTPServerDisconnected, httpx.ReadError, httpx.RemoteProtocolError,
    httpx.WriteError,
)


def _why(error: BaseException) -> str:
    """Why an alert could not be sent, in words that repeat none of the error's own
    text, which can hold a secret."""
    behind = _errors_behind(error)
    if any(isinstance(e, OSError) and e.errno in _LOOKUP_ERRORS for e in behind):
        return N_("its address could not be found")
    for kinds, reason in _REASONS:
        if any(isinstance(e, kinds) for e in behind):
            return reason
    for e in behind:
        if isinstance(e, aiosmtplib.SMTPResponseException):
            return N_("the server refused it")
    if any(isinstance(e, _REACHED) for e in behind):
        return N_("see the container logs")
    if any(isinstance(e, (OSError, httpx.TransportError)) for e in behind):
        return N_("it could not be reached")
    return N_("see the container logs")


# What the other alerts are told is kept as a text and its values, so that the notice
# can be written in the configured language.
def _email_failed(error: BaseException) -> tuple[str, dict]:
    return N_("The email alert could not be sent: {reason}"), {"reason": _why(error)}


# --------------------------------------------------------------------------------------
def alert_name(channel: dict) -> str:
    return str(channel.get("name", "?"))


def push_topic(channel: dict) -> str:
    """The /api/warnings topic of a push alert's failures."""
    return f"push:{alert_name(channel)}"


def email_topic(recipient: dict) -> str:
    """The /api/warnings topic of the failures of one email recipients entry. Two
    entries can have the same addresses for different monitors."""
    return "email:" + repr([recipient.get(k) for k in ("to", "monitors", "tags")])


def _push_values(channel: dict, **values: object) -> dict:
    return {
        "name": alert_name(channel), "type": channel.get("type", "generic"), **values,
    }


# The error messages that push alert services are known to send. Only these are shown
# outside the container logs. Anything else a service sends back can repeat what it was
# sent, including a secret or a monitor name, in a form that can't be recognized.
_KNOWN_ERRORS: dict[str, tuple[str, ...]] = {
    "slack": (
        "action_prohibited", "channel_is_archived", "channel_not_found",
        "invalid_payload", "invalid_token", "no_service", "no_service_id", "no_team",
        "no_text", "posting_to_general_channel_denied", "too_many_attachments",
        "user_not_found",
    ),
    "discord": (
        "Invalid Webhook Token", "Unknown Channel", "Unknown Webhook",
        "You are being rate limited",
    ),
    "telegram": (
        "bot was blocked by the user", "bot was kicked", "chat not found",
        "message is too long", "not enough rights", "Too Many Requests",
        "Unauthorized",
    ),
    "ntfy": ("forbidden", "limit reached", "unauthorized"),
}

# Each is one literal, which the extraction of translatable text needs.
_REFUSED_KNOWN = N_(
    "Push alert '{name}' ({type}) was refused with status code {status}. "
    "The error message from the service is {error}."
)
_REFUSED_OTHER = N_(
    "Push alert '{name}' ({type}) was refused with status code {status}. "
    "The error message from the service is available in the Uptime Herald "
    "container logs."
)


def _known_error(channel: dict, answer: str) -> str | None:
    """The known error message that a service's answer holds, if it holds one."""
    for known in _KNOWN_ERRORS.get(channel.get("type", "generic"), ()):
        if re.search(rf"(?<!\w){re.escape(known)}(?!\w)", answer, re.IGNORECASE):
            return known
    return None


def _without_name(answer: str, monitor_name: str) -> str:
    """The answer with the monitor's name cut where it stands as a word."""
    if not monitor_name:
        return answer
    return re.sub(rf"(?<!\w){re.escape(monitor_name)}(?!\w)", "", answer)


# --------------------------------------------------------------------------------------
def log_push_refused(
    channel: dict, status_code: int, answer: str, *urls: str, tell: bool = True,
    monitor_name: str = "",
) -> None:
    """Log that a push alert service refused a message.

    The container logs get the service's answer, with the secrets that were sent to
    the service replaced, and cut to 1000 characters after that, so a secret is never
    cut in half and left behind. /api/warnings and the notice to the other alerts hold
    only an error message from _KNOWN_ERRORS. With `tell`, the other alerts are told
    that this one is failing.
    """
    shown = scrub(answer, channel, *urls)[:1000]
    known = _known_error(channel, answer[:4000])
    template = _REFUSED_KNOWN if known else _REFUSED_OTHER
    values = _push_values(channel, status=status_code, error=known)
    logger.warning(
        "Push alert '%s' (%s) returned %s: %s",
        alert_name(channel), channel.get("type", "generic"), status_code, shown,
        extra={
            "topic": push_topic(channel),
            "public": _safe_format(template, **values),
            "tell": (template, values) if tell else "",
            # A different answer is written to the container logs again.
            # A service can send the monitor's name back, which would make every
            # monitor's refusal read as a new answer.
            "answer": known or _without_name(shown, monitor_name),
            "notice": not tell,
        },
    )


def log_push_failed(channel: dict, monitor_name: str, error: Exception) -> None:
    """Log that a push alert could not be sent at all."""
    logger.error(
        "Push alert '%s' (%s) could not be sent for '%s': %s",
        alert_name(channel), channel.get("type", "generic"), monitor_name,
        scrubbed_error(error, channel),
        extra={
            "topic": push_topic(channel),
            # A different kind of error is written to the container logs again.
            "answer": type(error).__name__,
            "tell": (
                N_("Push alert '{name}' ({type}) could not be sent: {reason}"),
                _push_values(channel, reason=_why(error)),
            ),
        },
    )


def push_accepted(channel: dict) -> None:
    """A send to the alert succeeded, so its failure is no longer a warning."""
    warning_log.recent.resolve(push_topic(channel))


# A push alert ends after this many seconds, whatever the service does. The timeout of
# a request applies to each step of it, so an answer that keeps arriving a little at a
# time never reaches that one, and the monitor would not be checked again.
PUSH_LIMIT_SECONDS = 60


@asynccontextmanager
async def push_limit():
    """Stop a push alert that takes longer than PUSH_LIMIT_SECONDS."""
    try:
        async with asyncio.timeout(PUSH_LIMIT_SECONDS):
            yield
    except TimeoutError:
        raise TimeoutError(
            f"no complete answer within {PUSH_LIMIT_SECONDS} seconds"
        ) from None


# --------------------------------------------------------------------------------------
async def send_push_alert(
    channel: dict,
    monitor_name: str,
    status: str,
    error: str | None,
    response_ms: float,
    config: dict,
    expected_status: int | None = None,
) -> bool:
    """Send a push alert to a notification channel.

    Each channel dict has a 'type' field that determines the delivery method:
    - discord: Discord webhook (content field)
    - mattermost: Mattermost webhook (text field, markdown)
    - rocketchat (or rocket.chat): Rocket.Chat webhook (text field, markdown)
    - slack: Slack webhook (text field, Slack markup)
    - telegram: Telegram Bot API (chat_id + text)
    - ntfy: ntfy notification service (self-hosted or ntfy.sh)
    - callmebot: CallMeBot API (WhatsApp, Signal, Facebook Messenger)
    - generic: raw JSON POST to a webhook URL

    Returns True if the channel's API/webhook confirmed acceptance (HTTP
    status < 400), False otherwise.
    """
    channel_type = channel.get("type", "generic")
    timestamp = datetime.now(timezone.utc).isoformat()
    t = _t(config)

    if channel_type == "telegram":
        return await _send_telegram(
            channel, monitor_name, status, error, response_ms, t, expected_status
        )

    if channel_type == "ntfy":
        return await _send_ntfy(
            channel, monitor_name, status, error, response_ms, t, expected_status
        )

    if channel_type == "callmebot":
        return await _send_callmebot(
            channel, monitor_name, status, error, response_ms, t, expected_status
        )

    # Webhook-based channels (discord, mattermost, rocketchat, slack, generic)
    url = channel["url"]

    # Declared up front: the per-channel branches below build different
    # shapes -- most a plain {"text": str}, the generic webhook one a
    # mix of float and str | None -- so the union has to be stated once
    # here rather than inferred from whichever branch comes first.
    payload: dict[str, object]
    if channel_type == "discord":
        content = _build_markdown_alert_text(
            monitor_name, status, error, response_ms, t,
            bold="**", multiline_fence=False, expected_status=expected_status,
        )
        # An empty `parse` list switches off every ping the text could cause.
        payload = {"content": content, "allowed_mentions": {"parse": []}}
    elif channel_type in ("mattermost", "rocketchat", "rocket.chat"):
        text = _build_markdown_alert_text(
            monitor_name, status, error, response_ms, t,
            bold="**", multiline_fence=True, expected_status=expected_status,
        )
        payload = {"text": text}
    elif channel_type == "slack":
        text = _build_markdown_alert_text(
            monitor_name, status, error, response_ms, t,
            bold="*", multiline_fence=True, expected_status=expected_status,
            slack=True,
        )
        payload = {"text": text}
    else:
        payload = {
            "monitor": monitor_name,
            "status": status,
            "response_ms": response_ms,
            "error": error,
            "timestamp": timestamp,
        }

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10)) as client:
            response = await client.post(url, json=payload)
            if response.status_code >= 400:
                log_push_refused(
                    channel, response.status_code, response.text, url,
                    monitor_name=monitor_name,
                )
                return False
            push_accepted(channel)
            logger.info(
                "Push alert sent for '%s' (%s), monitor status: %s",
                monitor_name, channel_type, status,
            )
            return True
    except Exception as e:
        # Don't log `url` — webhook URLs for discord/slack/mattermost embed
        # a bearer-equivalent secret token directly in the path.
        log_push_failed(channel, monitor_name, e)
        return False


# --------------------------------------------------------------------------------------
async def _send_telegram(
    channel: dict,
    monitor_name: str,
    status: str,
    error: str | None,
    response_ms: float,
    t,
    expected_status: int | None = None,
) -> bool:
    """Send an alert via the Telegram Bot API.

    Returns True if the Bot API confirmed acceptance, False otherwise.
    """
    bot_token = channel["bot_token"]
    chat_id = channel["chat_id"]

    text = _build_markdown_alert_text(
        monitor_name, status, error, response_ms, t,
        bold="*", multiline_fence=True, expected_status=expected_status,
        telegram=True,
    )

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
    }

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10)) as client:
            response = await client.post(url, json=payload)
            if response.status_code >= 400:
                log_push_refused(
                    channel, response.status_code, response.text, url,
                    monitor_name=monitor_name,
                )
                return False
            push_accepted(channel)
            logger.info(
                "Telegram push alert sent for '%s', monitor status: %s",
                monitor_name, status,
            )
            return True
    except Exception as e:
        log_push_failed(channel, monitor_name, e)
        return False


# --------------------------------------------------------------------------------------
async def _send_ntfy(
    channel: dict,
    monitor_name: str,
    status: str,
    error: str | None,
    response_ms: float,
    t,
    expected_status: int | None = None,
) -> bool:
    """Send an alert via ntfy notification service.

    Supports self-hosted ntfy instances or the public ntfy.sh service.
    Authentication is optional:
    - username + password: HTTP Basic auth
    - token: Bearer token auth
    - neither: no auth (public topics)

    Returns True if the ntfy server accepted the message into the topic, False
    otherwise.
    """
    url = channel["url"]
    priority = channel.get("priority", "default")
    token = channel.get("token")
    username = channel.get("username")
    password = channel.get("password")

    if is_up(status, expected_status):
        title = f"{monitor_name} {t.gettext('is UP')}"
        body = f"✅ {t.gettext('Recovered')}"
        # Guarded like the DOWN branch below -- see
        # _build_markdown_alert_text for why a None here loses the alert.
        if response_ms is not None:
            body += f" — {response_ms:.0f}ms"
    else:
        title = f"{monitor_name} {t.gettext('is DOWN')}"
        body = f"🔴 {t.gettext('Error:')} {error or t.gettext('Unknown')}"
        if response_ms is not None:
            body += f"\n{t.gettext('Latency:')} {response_ms:.0f}ms"

    headers = {
        "Title": header_text(title),
        "Priority": priority,
    }

    if username is not None:
        creds = base64.b64encode(f"{username}:{password or ''}".encode()).decode()
        headers["Authorization"] = f"Basic {creds}"
    elif token is not None:
        headers["Authorization"] = f"Bearer {token}"

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10)) as client:
            response = await client.post(
                url,
                content=body.encode("utf-8"),
                headers=headers,
            )
            if response.status_code >= 400:
                log_push_refused(
                    channel, response.status_code, response.text, url,
                    monitor_name=monitor_name,
                )
                return False
            push_accepted(channel)
            logger.info(
                "ntfy push alert sent for '%s', monitor status: %s",
                monitor_name, status,
            )
            return True
    except Exception as e:
        # Don't log `url` — ntfy topic URLs act as an unlisted-secret auth
        # mechanism on the public ntfy.sh service.
        log_push_failed(channel, monitor_name, e)
        return False


# --------------------------------------------------------------------------------------
def callmebot_url(channel: dict, text: str) -> str:
    """The request URL for one CallMeBot message. Each delivery method has its
    own address and its own parameters (see the CallMeBot API pages):

    - whatsapp: phone, text, apikey
    - signal: phone, text, apikey (a different host from the others)
    - facebook: text, apikey (Messenger has no phone number)

    The URL carries the API key, so it is never logged.
    """
    method = channel["channel"]
    if method == "signal":
        base = "https://signal.callmebot.com/signal/send.php"
        params = {"phone": channel["phone"], "text": text,
                  "apikey": channel["api_key"]}
    elif method == "facebook":
        base = "https://api.callmebot.com/facebook/send.php"
        params = {"text": text, "apikey": channel["api_key"]}
    else:
        base = "https://api.callmebot.com/whatsapp.php"
        params = {"phone": channel["phone"], "text": text,
                  "apikey": channel["api_key"]}
    return f"{base}?{urlencode(params)}"


# --------------------------------------------------------------------------------------
def callmebot_accepted(status_code: int, text: str) -> bool:
    """Whether CallMeBot's reply means it accepted the message.

    CallMeBot says so in the reply, with HTTP 200: "Message queued"
    (WhatsApp) or "Message sent" (Signal and Facebook). Signal sometimes
    answers only "Apikey Correct." and two emoji for a message it did
    deliver, so that counts too. A wrong API key gets an error page instead,
    and its status code is no guide: HTTP 203 for WhatsApp, HTTP 200 for
    Facebook and for Signal. Counting only status codes of 400 and up as
    failures would report all of them as sent, although nothing was
    delivered. A reply that contains "ERROR" is never accepted.
    """
    if status_code != 200 or "ERROR" in text:
        return False
    return (
        "Message queued" in text
        or "Message sent" in text
        or "Apikey Correct" in text
    )


# --------------------------------------------------------------------------------------
async def _send_callmebot(
    channel: dict,
    monitor_name: str,
    status: str,
    error: str | None,
    response_ms: float,
    t,
    expected_status: int | None = None,
) -> bool:
    """Send an alert via CallMeBot API.

    Supports WhatsApp, Signal, and Facebook Messenger through one API. The
    channel field determines the delivery method:
    - whatsapp: WhatsApp message
    - signal: Signal message
    - facebook: Facebook Messenger message

    Returns True if CallMeBot's API accepted the request, False otherwise.
    CallMeBot is an unofficial third-party bridge, so True doesn't mean
    WhatsApp, Signal, or Messenger delivered the message.
    """
    channel_type = channel["channel"]

    if is_up(status, expected_status):
        text = f"✅ {monitor_name} {t.gettext('is UP')}"
        # Guarded like the DOWN branch below -- see
        # _build_markdown_alert_text for why a None here loses the alert.
        if response_ms is not None:
            text += f" — {response_ms:.0f}ms"
    else:
        text = f"🔴 {monitor_name} {t.gettext('is DOWN')}"
        if error:
            text += f"\n{t.gettext('Error:')} {error[:200]}"
        if response_ms is not None:
            text += f"\n{t.gettext('Latency:')} {response_ms:.0f}ms"

    url = callmebot_url(channel, text)

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10)) as client:
            response = await client.get(url)
            if not callmebot_accepted(response.status_code, response.text):
                log_push_refused(
                    channel, response.status_code, response.text, url,
                    monitor_name=monitor_name,
                )
                return False
            push_accepted(channel)
            logger.info(
                "CallMeBot push alert sent for '%s' (%s), monitor status: %s",
                monitor_name, channel_type, status,
            )
            return True
    except Exception as e:
        log_push_failed(channel, monitor_name, e)
        return False


# --------------------------------------------------------------------------------------
def _find_monitor_config(config: dict, monitor_name: str) -> dict | None:
    """Find a monitor's config entry by name (used for tag-based routing)."""
    for m in config.get("monitors", []):
        if m["name"] == monitor_name:
            return m
    return None


# --------------------------------------------------------------------------------------
async def _dispatch_email_alert(
    config: dict,
    monitor_name: str,
    new_status: str,
    error: str | None,
    response_ms: float,
    expected_status: int | None = None,
    monitor_tags: set | None = None,
    accepted: list | None = None,
) -> bool | None:
    """Send the email alert to each of its recipients entries that is on and
    for this monitor, isolating failures.

    Isolated so a malformed email config (or an SMTP-unrelated exception
    raised while building the message, e.g. a missing 'from' key) can't
    prevent push-alert channels from being attempted. Each recipients entry
    is also isolated from the others.

    Returns None if no entry is on and for this monitor (not attempted),
    otherwise True if every attempted send was accepted and False if any was
    not. The result of each entry is also added to `accepted`.
    """
    email_config = config.get("alerts", {}).get("email", {})
    results = []
    for index, recipient in enumerate(email_config.get("recipients") or []):
        if not recipient.get("enabled", True):
            continue
        if not _channel_applies(
            recipient, monitor_name, monitor_tags or set(),
            label=f"email recipients[{index}]",
        ):
            continue
        try:
            results.append(await send_email_alert(
                config, monitor_name, new_status, error, response_ms,
                expected_status, recipient=recipient,
            ))
        except Exception as e:
            logger.error(
                "Email alert dispatch failed for '%s' (recipients[%d]): %s",
                monitor_name, index,
                scrubbed_email_error(e, config["alerts"]["email"]),
                extra={
                    "topic": email_topic(recipient), "tell": _email_failed(e),
                    "answer": type(e).__name__,
                },
            )
            results.append(False)
    if accepted is not None:
        accepted.extend(results)
    if not results:
        return None
    return all(results)


# --------------------------------------------------------------------------------------
def _channel_applies(
    channel: dict,
    monitor_name: str,
    monitor_tags: set,
    label: str | None = None,
) -> bool:
    """Check whether an alert channel is for this monitor, by the channel's
    `monitors` and `tags` settings (see entry_applies_to_monitor). Logs and
    returns False when it isn't. `label` names the channel in the log line;
    push channels default to their type.
    """
    if entry_applies_to_monitor(channel, monitor_name, monitor_tags):
        return True
    logger.info(
        "Skipping alert for '%s' on %s channel — it isn't one of the "
        "channel's monitors (%s) and the monitor's tags %s don't match the "
        "channel's tags (%s)",
        monitor_name, label or channel.get("type", "generic"),
        channel.get("monitors"), monitor_tags or {}, channel.get("tags"),
    )
    return False


# --------------------------------------------------------------------------------------
async def _dispatch_push_alert_channel(
    channel: dict,
    config: dict,
    monitor_name: str,
    new_status: str,
    error: str | None,
    response_ms: float,
    monitor_tags: set,
    expected_status: int | None = None,
) -> bool | None:
    """Send one push-alert channel, respecting its monitors, tags and enable flag.

    Isolated per-channel: a malformed channel config (e.g. a discord entry
    missing 'url') must not stop remaining channels from being tried.

    Returns None if the channel is disabled or isn't for this monitor (not
    attempted), True/False for whether an attempted send was accepted.
    """
    if not channel.get("enabled", True):
        return None
    if not _channel_applies(channel, monitor_name, monitor_tags):
        return None
    try:
        async with push_limit():
            return await send_push_alert(
                channel=channel,
                monitor_name=monitor_name,
                status=new_status,
                error=error,
                response_ms=response_ms,
                config=config,
                expected_status=expected_status,
            )
    except Exception as e:
        log_push_failed(channel, monitor_name, e)
        return False


# --------------------------------------------------------------------------------------
def _report_delivery(
    monitor_name: str, attempted: list, email_accepted: bool, recovered: bool
) -> None:
    """Log that no channel accepted an alert.

    This stays out of /api/warnings. Why a channel fails is listed there once for each
    push alert and email entry, however many monitors it affects.
    """
    # `attempted` has the email channel as failed when any recipients entry failed,
    # so `email_accepted` says whether one of them took the alert.
    if any(attempted) or email_accepted:
        return
    # A recovery alert is sent once. A down alert is repeated while the monitor is down.
    then = (
        "the recovery alert is not sent again" if recovered
        else "will retry on the normal cooldown schedule"
    )
    # Not a warning: the warning of each channel that failed says why.
    logger.debug(
        "All %d attempted alert channel(s) failed for '%s' — %s",
        len(attempted), monitor_name, then,
    )


# --------------------------------------------------------------------------------------
async def dispatch_alerts(
    config: dict,
    state: MonitorState,
    new_status: str,
    error: str | None,
    response_ms: float,
    repeat_after: int | None = None,
) -> None:
    """Dispatch alerts for a status change, or a repeat down alert.

    A status change (repeat_after=None) is always sent. For a monitor that
    is still down, pass repeat_after (seconds): the alert is then sent only
    once that long has passed since the last alert -- see reminder_due().

    Attempts email and every configured push channel, collecting each
    one's transport-level result: None if it wasn't attempted (disabled
    or not for this monitor), True if the receiving service confirmed
    acceptance, False if it was attempted and rejected/failed. This only
    confirms the message left our hands successfully — not that a human
    ever saw it, which isn't observable from here for any channel.

    state.last_alert_sent (the repeat-alert timestamp) advances whenever at
    least one channel was attempted, whether or not it succeeded: a failed
    dispatch still waits out the normal cooldown instead of retrying on every
    check cycle. It isn't advanced when nothing was attempted (no channels
    configured or enabled for this monitor), since there is nothing to send.
    """
    monitor_name = state.name

    # An http monitor's expected_status changes what "up"/"down" mean for
    # every is_up() call downstream, not just tag-based push routing.
    monitor_config = _find_monitor_config(config, monitor_name)
    expected_status = monitor_config.get("expected_status") if monitor_config else None

    if repeat_after is not None and not reminder_due(state, repeat_after):
        return

    # Push alerts (discord, mattermost, rocketchat, slack, telegram, ntfy,
    # callmebot, generic)
    monitor_tags = set(monitor_config.get("tags", [])) if monitor_config else set()

    # Every channel is an independent outbound request to a different service,
    # so they run concurrently. Sequentially, each channel's own timeout would
    # stack: eight channels at the default 10s timeout could occupy a single
    # alert dispatch for ~80s, and because this is awaited from run_check()
    # inside the monitoring loop's task, one unreachable webhook would delay
    # every other channel's alert behind it.
    #
    # return_exceptions=True so one channel raising can't cancel the others
    # mid-flight; an exception counts as an attempted-and-failed channel, like
    # the per-channel False result. The individual dispatchers already catch
    # and log their own transport errors, so anything arriving here is
    # unexpected and worth its own log line.
    email_accepted: list = []
    coros = [
        _dispatch_email_alert(
            config, monitor_name, new_status, error, response_ms, expected_status,
            monitor_tags, email_accepted,
        )
    ]
    coros += [
        _dispatch_push_alert_channel(
            channel, config, monitor_name, new_status, error, response_ms,
            monitor_tags, expected_status,
        )
        for channel in config["alerts"].get("push_alerts", [])
    ]

    raw_results = await asyncio.gather(*coros, return_exceptions=True)

    # None means "not attempted" (channel disabled or not for this monitor),
    # which is distinct from False ("attempted and failed") -- the
    # cooldown only advances when something was actually attempted.
    results: list[bool | None] = []
    for r in raw_results:
        if isinstance(r, BaseException):
            logger.error(
                "Alert channel raised unexpectedly for '%s': %s", monitor_name, r,
            )
            results.append(False)  # attempted, did not succeed
        else:
            results.append(r)

    # The channels that were tried, in the same order as the requests above:
    # email first, then each push alert in the order it is listed.
    channel_names = ["email"] + [
        channel.get("type", "generic")
        for channel in config["alerts"].get("push_alerts", [])
    ]
    if repeat_after is not None:
        kind = "reminder"
    elif is_up(new_status, expected_status):
        kind = "recovery"
    else:
        kind = "down"
    tried = [
        (name, result)
        for name, result in zip(channel_names, results)
        if result is not None
    ]
    if tried:
        try:
            await db.insert_alert_log(monitor_name, kind, tried)
        except Exception as e:
            logger.warning(
                "Could not record the alert for '%s' in the alert log: %s",
                monitor_name, e,
            )

    attempted = [r for r in results if r is not None]
    if not attempted:
        logger.debug(
            "No alert channels configured/enabled for '%s' — nothing to send",
            monitor_name,
        )
        return
    _report_delivery(
        monitor_name, attempted, any(email_accepted),
        recovered=is_up(new_status, expected_status),
    )

    state.last_alert_sent = datetime.now(timezone.utc).isoformat()
    # Persist immediately — callers save `state` before dispatch_alerts()
    # runs (so alert failures don't block the state-change write), which
    # means this mutation is the only place the cooldown timestamp is ever
    # written. Without this, last_alert_sent lives only in memory and is
    # lost on the next db.load_state() reload or process restart, breaking
    # cooldown enforcement.
    await db.save_state(state)
