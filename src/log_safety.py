# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
log_safety.py - Marks a value in a log message as one that /api/warnings must not show.

The container logs show every value in a message they write, though a line that repeats
may not be written (see warning_log.py). /api/warnings answers anyone who can
reach the dashboard, so it shows a message without the values that are marked here, and
without any exception text other than a configuration error's. A value is marked when
it can hold a secret or a credential label.

The text a push alert service answered with is written to the container logs, with the
secrets that Uptime Herald sent replaced by HIDDEN_TEXT, using scrub(). Only a known
error message found in it is shown anywhere else. See _KNOWN_ERRORS in alerts.py.
"""

import base64
import json
import re
from urllib.parse import quote, unquote, urlsplit

HIDDEN_TEXT = "[hidden]"

# The settings of a push alert that can carry a secret.
_SECRET_SETTINGS = ("url", "bot_token", "api_key", "username", "password", "token")


class Hidden(str):
    """A string that is written to the container logs and left out of /api/warnings."""

    __slots__ = ()


def hidden(value: object) -> Hidden:
    """Mark a value for the container logs only."""
    return Hidden(value)


# A part of a URL, such as a path segment, is replaced only when it is at least this
# long. A shorter one, such as "v1" or "a", is not a secret, and replacing it would
# break up ordinary words in the answer.
_MIN_PART_LENGTH = 4


def _secret_forms(value: object) -> set[str]:
    """A secret as a service could repeat it back: as written, percent-encoded, escaped
    as JSON text (a service that answers in JSON escapes quotes, backslashes, slashes,
    and non-ASCII characters), and for a URL also its path, each part of its path, its
    query values, and its username and password."""
    if not isinstance(value, str) or not value:
        return set()
    forms = {
        value,
        quote(value, safe=""),
        unquote(value),
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
    }
    # JSON allows a slash to be written as \/ as well.
    forms |= {form.replace("/", "\\/") for form in forms}
    if value.startswith(("http://", "https://")):
        parts = urlsplit(value)
        rest = parts.path + (f"?{parts.query}" if parts.query else "")
        if rest.strip("/"):
            forms.add(rest)
        pieces = [segment for segment in parts.path.split("/") if segment]
        pieces += [pair.split("=", 1)[-1] for pair in parts.query.split("&") if pair]
        pieces += [part for part in (parts.username, parts.password) if part]
        for piece in pieces:
            if len(piece) >= _MIN_PART_LENGTH:
                forms.update({piece, quote(piece, safe=""), unquote(piece)})
    return {form for form in forms if form}


def _escaped(form: str) -> set[str]:
    """A secret as an error shows it inside a request a server sent back, which is
    written as Python writes bytes."""
    slashed = form.replace("\\", "\\\\")
    return {slashed, slashed.replace("'", "\\'")}


def _login_forms(username: object, password: object) -> set[str]:
    """A login as it is sent in a Basic Authorization header."""
    if username is None:
        return set()
    login = f"{username}:{password or ''}".encode()
    return _secret_forms(base64.b64encode(login).decode())


def _url_login_forms(value: object) -> set[str]:
    """The same for a login written in a url, which is sent that way too."""
    if not isinstance(value, str) or not value.startswith(("http://", "https://")):
        return set()
    parts = urlsplit(value)
    if parts.username is None:
        return set()
    return _login_forms(unquote(parts.username), unquote(parts.password or ""))


def scrub(
    text: object, channel: dict, *more: object, keep: tuple[str, int] | None = None,
) -> str:
    """The text with every secret of a push alert replaced by HIDDEN_TEXT.

    The secrets are the settings of the channel that can carry one, and any value in
    `more`, such as the URL that was built from them. The text is searched once for all
    of them, the longest first, so a URL is replaced whole before its parts and a
    replacement is never searched again.

    `keep` is a pattern that is left as it is, such as a host name, and the length of
    what it matches. A secret that starts before it or is longer is still replaced.
    """
    secrets: set[str] = set()
    for setting in _SECRET_SETTINGS:
        secrets |= _secret_forms(channel.get(setting))
    for value in more:
        secrets |= _secret_forms(value)
    secrets |= _login_forms(channel.get("username"), channel.get("password"))
    for value in (channel.get("url"), *more):
        secrets |= _url_login_forms(value)
    secrets |= {escaped for form in secrets for escaped in _escaped(form)}
    shown = str(text)
    if not secrets:
        return shown
    # The longest first. At the same length, what is kept comes first.
    found = [(len(secret), 1, re.escape(secret)) for secret in secrets]
    if keep:
        found.append((keep[1], 0, f"(?P<keep>{keep[0]})"))
    pattern = "|".join(part for _, _, part in sorted(
        found, key=lambda item: (-item[0], item[1])
    ))
    return re.sub(
        pattern,
        lambda match: match[0] if match.lastgroup == "keep" else HIDDEN_TEXT,
        shown,
    )


_URL_IN_TEXT = re.compile(r"https?://[^\s\"<>]+", re.IGNORECASE)
# A quote that closes the url in a message, with any punctuation after it. A quote
# anywhere else is part of the url.
_CLOSING_QUOTE = re.compile(r"'[:;,.)\]]*$")


# --------------------------------------------------------------------------------------
def mask_url(url: str) -> str:
    """The url with everything after the `?` replaced, for showing a monitor's address.
    A login before the host, which a redirect can add, is replaced too.

    A token is often sent that way, and which parts are secret can't be known, so all
    of it is replaced, and so is a fragment.
    """
    scheme, separator, after = url.partition("://")
    host = re.split(r"[/?#]", after, maxsplit=1)[0]
    if "@" in host:
        login_end = host.rindex("@")
        url = f"{scheme}{separator}{HIDDEN_TEXT}{after[login_end:]}"
    rest, hashed, fragment = url.partition("#")
    base, asked, query = rest.partition("?")
    masked = base + asked + (HIDDEN_TEXT if query else "")
    if hashed:
        masked += hashed + (HIDDEN_TEXT if fragment else "")
    return masked


# --------------------------------------------------------------------------------------
def mask_address(url: str) -> str:
    """The scheme, host, and port of a url that is a secret, with the rest replaced."""
    scheme, separator, after = url.partition("://")
    host = re.split(r"[/?#]", after, maxsplit=1)[0]
    rest = after[len(host):]
    shown = host.rpartition("@")[2]
    if shown != host:
        shown = f"{HIDDEN_TEXT}@{shown}"
    if rest not in ("", "/"):
        rest = f"/{HIDDEN_TEXT}"
    return f"{scheme}{separator}{shown}{rest}"


# --------------------------------------------------------------------------------------
def mask_urls(text: str, mask=mask_url) -> str:
    """The text with `mask` applied to every url in it."""
    def found_url(found: re.Match) -> str:
        url = found.group()
        quote = _CLOSING_QUOTE.search(url)
        end = quote.start() if quote else len(url)
        return mask(url[:end]) + url[end:]

    return _URL_IN_TEXT.sub(found_url, text)


def scrubbed_error(error: Exception, channel: dict) -> object:
    """An alert's error as the logs may write it. An error can repeat the request,
    and the url in it. One that does is replaced by its text with the secrets hidden,
    which /api/warnings leaves out, as it does an exception. An error with no text is
    replaced by the name of its type, so that the logs still say what happened."""
    text = str(error)
    if not text:
        return Hidden(type(error).__name__)
    shown = scrub(text, channel)
    return error if shown == text else Hidden(shown)


def scrubbed_email_error(error: Exception, email_cfg: dict) -> object:
    """The same for the email alert. A server can repeat the login it was sent, as it
    is or in the form SMTP sends it."""
    text = str(error)
    if not text:
        return Hidden(type(error).__name__)
    password = email_cfg.get("smtp_password")
    if not password:
        return error
    login = f"\0{email_cfg.get('smtp_user')}\0{password}"
    secrets = _secret_forms(str(password))
    secrets |= {
        base64.b64encode(text.encode()).decode() for text in (str(password), login)
    }
    # The text of some SMTP errors is written as Python writes text.
    secrets |= {escaped for form in secrets for escaped in _escaped(form)}
    shown = text
    for secret in sorted(secrets, key=len, reverse=True):
        shown = shown.replace(secret, HIDDEN_TEXT)
    return error if shown == text else Hidden(shown)
