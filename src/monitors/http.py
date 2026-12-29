# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
http.py - The HTTP monitor check.
"""

import asyncio
import base64
import logging
import re
import ssl
import time
from urllib.parse import urlsplit

import httpx

from src.log_safety import (
    hidden,
    mask_address,
    mask_url,
    mask_urls,
    scrub,
)
from src.monitors.base import CheckResult, check_topic, elapsed_ms

logger = logging.getLogger(__name__)

# SSL contexts, cached by the verify_ssl setting they were built for.
#
# Building one means reading and parsing the system CA bundle, which
# measured ~80ms on an ARM SBC -- and it is synchronous CPU work, so
# constructing a client per check stalled the whole event loop (every
# other monitor, and every in-flight dashboard request) for that long on
# every single HTTP check. The context depends on nothing but verify_ssl,
# so there are at most two of them for the life of the process.
#
# Only the context is shared, not the AsyncClient: a client is still
# created per check so connection reuse, cookies and redirect state stay
# per-check.
_SSL_CONTEXTS: dict[bool, ssl.SSLContext] = {}


# --------------------------------------------------------------------------------------
def _ssl_context(verify_ssl: bool):
    """Return the shared SSL context for this verify_ssl setting."""
    if verify_ssl not in _SSL_CONTEXTS:
        _SSL_CONTEXTS[verify_ssl] = httpx.create_ssl_context(verify=verify_ssl)
    return _SSL_CONTEXTS[verify_ssl]


# The most of a page a check reads, in bytes. The answer is known from the status, so
# the page is only read to time it, and it is not kept.
_MAX_BODY_BYTES = 2 * 1024 * 1024

# The most redirects a check follows before it fails.
_MAX_REDIRECTS = 20


# --------------------------------------------------------------------------------------
async def _read_body(response: httpx.Response, deadline: float) -> None:
    """Read and discard the page, until `deadline` or _MAX_BODY_BYTES of it.

    The status has already arrived, so running out of time here does not fail the check.
    """
    loop = asyncio.get_running_loop()
    size = 0
    try:
        async with asyncio.timeout_at(deadline):
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size >= _MAX_BODY_BYTES or loop.time() >= deadline:
                    break
    except (TimeoutError, httpx.TimeoutException):
        pass


# --------------------------------------------------------------------------------------
async def _send(
    client: httpx.AsyncClient, request: httpx.Request, auth, timeout: float
) -> httpx.Response:
    """Send one request and read its page, with `timeout` seconds for both together.

    The timeout httpx applies itself starts over at each step, such as each wait for
    more data, so it does not limit how long a whole request takes.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    async with asyncio.timeout_at(deadline):
        response = await client.send(request, auth=auth, stream=True)
    try:
        await _read_body(response, deadline)
    finally:
        await response.aclose()
    return response


# --------------------------------------------------------------------------------------
async def _get(
    client: httpx.AsyncClient, url: str, headers: dict, auth, timeout: float
) -> httpx.Response:
    """Request the url and follow its redirects, each with its own timeout.

    httpx can follow redirects itself, but it reads each redirect's page to the end.
    """
    request = client.build_request("GET", url, headers=headers)
    response = await _send(client, request, auth, timeout)
    for followed in range(_MAX_REDIRECTS + 1):
        # httpx builds the next request, and leaves the login off it when the
        # redirect goes to another server.
        next_request = response.next_request
        if next_request is None:
            break
        if followed == _MAX_REDIRECTS:
            raise httpx.TooManyRedirects(
                "Exceeded maximum allowed redirects.", request=next_request
            )
        # An Auth that does nothing, so a login written in the redirect address is
        # not sent. The headers httpx put on the request stay as they are.
        response = await _send(client, next_request, httpx.Auth(), timeout)
    return response


# --------------------------------------------------------------------------------------
def _shown_error(
    error: Exception, url: str, secret_url: bool,
    auth: tuple[str, str] | None = None,
) -> str:
    """The text of an error, with what a url or the login could give away
    replaced."""
    urls = [url]
    try:
        # A redirect's address, when the error is from following one.
        urls.append(str(error.request.url))  # type: ignore[attr-defined]
    except (AttributeError, RuntimeError):
        pass
    # The login as it is sent, which a server can send back.
    logins = [base64.b64encode(":".join(auth).encode()).decode()] if auth else []
    if not secret_url:
        # A server can send back a request, which names the query without the host.
        # Only the query where it follows its `?` is replaced, so that a value which is
        # also an ordinary word, or the host name, is left alone elsewhere.
        queries = [urlsplit(address).query for address in urls]
        secrets = [f"?{query}" for query in queries if query]
        return scrub(mask_urls(str(error)), {}, *secrets, *logins)
    text = mask_urls(str(error), mask_address)
    # The path, its parts, and the query values can be named without the rest of the
    # url. The host is left as it is, even where one of them is also part of its name.
    address = urlsplit(mask_address(url))
    if not address.hostname:
        return scrub(text, {}, *urls, *logins)
    # An error can write the host with or without its port, and in either case of
    # letters.
    host = re.escape(address.hostname)
    length = len(address.hostname)
    if address.port is not None:
        host += rf"(?:\]?:{address.port})?"
    # Only where the host stands alone. Its letters inside a token don't count.
    # The `//` before it is kept with it, so that a path that begins the same way as
    # the host does not match there.
    keep = rf"(?:(?i:https?)://)?(?<![\w-])(?i:{host})(?![\w-])"
    return scrub(text, {}, *urls, *logins, keep=(keep, length))


# --------------------------------------------------------------------------------------
async def check_http(
    url: str,
    timeout: float = 10.0,
    verify_ssl: bool = True,
    contact_email: str | None = None,
    auth: tuple[str, str] | None = None,
    secret_url: bool = False,
) -> CheckResult:
    """Check an HTTP endpoint and return the actual status code.

    Returns a CheckResult where status is the HTTP status code as a
    string (e.g. "200", "503") or one of the fixed error values
    "timeout" or "failed" for failures. The is_up() helper in base.py
    determines health from this value. The timeout is for one request, and each
    redirect starts it over. A page that is very large, or that is still arriving when
    the time runs out, is not read to its end, and the status it came with is used. With
    `secret_url`, only the scheme, host, and port of an
    address are kept or logged.
    """
    start = time.monotonic()

    # Build a User-Agent that identifies Uptime Herald so analytics
    # tools can filter it. If contact_email is configured, append it
    # for site owners to reach you.
    user_agent = "UptimeHerald/1.0 (uptime monitor)"
    if contact_email:
        user_agent = f"UptimeHerald/1.0 (uptime monitor; +mailto:{contact_email})"

    headers = {"User-Agent": user_agent}
    shown = mask_address if secret_url else mask_url

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
            verify=_ssl_context(verify_ssl),
        ) as client:
            response = await _get(client, url, headers, auth, timeout)
            return CheckResult(
                status=str(response.status_code),
                response_ms=elapsed_ms(start),
                details={
                    "status_code": response.status_code,
                    "url": shown(str(response.url)),
                },
            )
    except (httpx.TimeoutException, TimeoutError):
        return CheckResult(
            status="timeout",
            response_ms=elapsed_ms(start),
            error="Request timed out",
        )
    except httpx.ConnectError as e:
        return CheckResult(
            status="failed",
            response_ms=elapsed_ms(start),
            error=_shown_error(e, url, secret_url, auth),
        )
    except Exception as e:
        logger.warning(
            "HTTP check error for %s: %s", shown(url),
            # Some errors have no text, and then the type says what happened.
            hidden(_shown_error(e, url, secret_url, auth) or type(e).__name__),
            extra={"topic": check_topic()},
        )
        return CheckResult(
            status="failed",
            response_ms=elapsed_ms(start),
            error=_shown_error(e, url, secret_url, auth),
        )
