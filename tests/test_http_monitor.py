# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_http_monitor.py - Tests for the HTTP monitor check.
"""

import asyncio
import base64
import ssl
import time
from unittest.mock import patch

import httpx
import pytest

from src.monitors.base import is_up
from src.monitors.http import _shown_error, check_http


def _answer(outcome, seen: list | None = None):
    """Patch httpx so a check's request gets `outcome`, a status code or an exception,
    with no network I/O. The requests are added to `seen`."""
    def handler(request):
        if seen is not None:
            seen.append(request)
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome):
            return outcome(request)
        return httpx.Response(outcome, text="ok")

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    return patch("httpx.AsyncClient", client)


@pytest.mark.asyncio
async def test_http_up():
    url = "http://httpbin.org/get"
    with _answer(200):
        result = await check_http(
            url=url,
            timeout=10,
        )
    assert result.status == "200"
    assert is_up(result.status) is True
    assert result.response_ms > 0
    assert result.details.get("status_code") == 200


@pytest.mark.asyncio
async def test_http_wrong_status():
    url = "http://httpbin.org/status/404"
    with _answer(404):
        result = await check_http(
            url=url,
            timeout=10,
        )
    assert result.status == "404"
    assert is_up(result.status) is False
    assert result.details.get("status_code") == 404


@pytest.mark.asyncio
async def test_http_timeout():
    url = "http://192.0.2.1:9999/"
    with _answer(httpx.TimeoutException("timed out")):
        result = await check_http(
            url=url,
            timeout=2,
        )
    assert result.status == "timeout"
    assert is_up(result.status) is False
    assert result.error is not None


@pytest.mark.asyncio
async def test_https_valid_cert():
    url = "https://httpbin.org/get"
    with _answer(200):
        result = await check_http(
            url=url,
            timeout=10,
        )
    assert result.status == "200"
    assert is_up(result.status) is True


@pytest.mark.asyncio
async def test_http_connect_error():
    """A refused/unreachable connection is a distinct failure mode from a
    timeout -- check_http has a specific handler for it."""
    url = "http://192.0.2.1:9999/"
    with _answer(httpx.ConnectError("connection refused")):
        result = await check_http(url=url, timeout=2)
    assert result.status == "failed"
    assert is_up(result.status) is False
    assert "refused" in result.error


@pytest.mark.asyncio
async def test_http_5xx_is_down():
    url = "http://example.com/"
    with _answer(503):
        result = await check_http(url=url, timeout=10)
    assert result.status == "503"
    assert is_up(result.status) is False


class _RecordingAsyncClient:
    """Stand-in for httpx.AsyncClient that records constructor kwargs and
    the request's headers, so verify_ssl and the User-Agent contents
    can be asserted without depending on real network I/O."""

    last_init_kwargs = None
    last_get_headers = None

    def __init__(self, **kwargs):
        type(self).last_init_kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def build_request(self, method, url, headers=None):
        type(self).last_get_headers = headers
        return httpx.Request(method, url)

    async def send(self, request, auth=None, stream=False):
        return httpx.Response(200, request=request, text="ok")


# check_http passes a shared, cached ssl.SSLContext rather than the raw
# verify_ssl bool (building one per check cost ~80ms of blocking CPU work
# on the event loop). These assert the setting's actual effect on the
# context handed to httpx, which is a stronger check than asserting the bool
# was passed through: it would catch a context built with the wrong verify
# mode, where asserting `verify is False` would only check the argument's shape.
@pytest.mark.asyncio
async def test_http_verify_ssl_false_disables_verification():
    with patch("httpx.AsyncClient", _RecordingAsyncClient):
        await check_http(url="https://example.com", timeout=10, verify_ssl=False)
    ctx = _RecordingAsyncClient.last_init_kwargs["verify"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.check_hostname is False
    assert ctx.verify_mode is ssl.CERT_NONE


@pytest.mark.asyncio
async def test_http_verify_ssl_defaults_to_verifying():
    with patch("httpx.AsyncClient", _RecordingAsyncClient):
        await check_http(url="https://example.com", timeout=10)
    ctx = _RecordingAsyncClient.last_init_kwargs["verify"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.check_hostname is True
    assert ctx.verify_mode is ssl.CERT_REQUIRED


@pytest.mark.asyncio
async def test_http_ssl_context_is_reused_across_checks():
    """The whole point of the cache -- two checks with the same
    verify_ssl setting must not each build a fresh context."""
    with patch("httpx.AsyncClient", _RecordingAsyncClient):
        await check_http(url="https://example.com", timeout=10)
        first = _RecordingAsyncClient.last_init_kwargs["verify"]
        await check_http(url="https://example.com", timeout=10)
        second = _RecordingAsyncClient.last_init_kwargs["verify"]
    assert first is second


@pytest.mark.asyncio
async def test_http_contact_email_appended_to_user_agent():
    with patch("httpx.AsyncClient", _RecordingAsyncClient):
        await check_http(
            url="https://example.com", timeout=10,
            contact_email="ops@example.com",
        )
    ua = _RecordingAsyncClient.last_get_headers["User-Agent"]
    assert "mailto:ops@example.com" in ua


@pytest.mark.asyncio
async def test_http_unexpected_exception_falls_back_to_failed():
    """Any exception besides TimeoutException/ConnectError (e.g. a DNS
    resolution error) is still caught by the broad handler and reported
    as a 'failed' check rather than crashing the monitoring loop."""
    url = "http://does-not-resolve.invalid/"
    with _answer(ValueError("unexpected httpx internal error")):
        result = await check_http(url=url, timeout=2)
    assert result.status == "failed"
    assert is_up(result.status) is False
    assert "unexpected" in result.error


@pytest.mark.asyncio
async def test_http_no_contact_email_omits_mailto():
    with patch("httpx.AsyncClient", _RecordingAsyncClient):
        await check_http(url="https://example.com", timeout=10)
    ua = _RecordingAsyncClient.last_get_headers["User-Agent"]
    assert "mailto:" not in ua


@pytest.mark.asyncio
async def test_http_sends_the_credential_when_given_one():
    url = "http://example.com/admin"
    seen = []
    with _answer(200, seen):
        result = await check_http(url=url, timeout=10, auth=("monitor", "p@ss:w0rd"))
    login = base64.b64encode(b"monitor:p@ss:w0rd").decode()
    assert seen[0].headers["Authorization"] == f"Basic {login}"
    assert result.details["url"] == url  # the stored url never carries the credential


@pytest.mark.asyncio
async def test_http_sends_no_credential_by_default():
    url = "http://example.com/"
    seen = []
    with _answer(200, seen):
        await check_http(url=url, timeout=10)
    assert "Authorization" not in seen[0].headers


@pytest.mark.asyncio
async def test_http_check_keeps_its_credential_out_of_the_logs(caplog):
    """A check that sends a login writes neither the password nor the encoded login
    to the logs, whether the page answers, refuses the login, or can't be reached."""
    import logging

    import src.main  # noqa: F401  (sets the httpx log level)

    password = "x-monitor-password"
    encoded = base64.b64encode(f"monitor:{password}".encode()).decode()
    real_client = httpx.AsyncClient

    def unreachable(request):
        raise httpx.ConnectError("connection refused", request=request)

    handlers = {
        "answers": lambda request: httpx.Response(200, text="ok"),
        "refuses the login": lambda request: httpx.Response(401, text="no"),
        "unreachable": unreachable,
    }
    for outcome, handler in handlers.items():
        transport = httpx.MockTransport(handler)

        def client(*args, transport=transport, **kwargs):
            return real_client(*args, transport=transport, **kwargs)

        caplog.clear()
        with caplog.at_level(logging.DEBUG), patch("httpx.AsyncClient", client):
            await check_http(
                url="http://example.test/admin", timeout=2,
                auth=("monitor", password),
            )
        assert password not in caplog.text, f"the password was logged ({outcome})"
        assert encoded not in caplog.text, f"the encoded login was logged ({outcome})"



# --- A server that never finishes its answer ------------------------------------------


class _Endless(httpx.AsyncByteStream):
    """A page that keeps arriving, one piece at a time."""

    def __init__(self, piece: bytes, pause: float):
        self.piece, self.pause, self.sent = piece, pause, 0

    async def __aiter__(self):
        while True:
            await asyncio.sleep(self.pause)
            self.sent += len(self.piece)
            yield self.piece


@pytest.mark.parametrize("piece, pause", [
    (b"x" * 1024 * 1024, 0), (b"x", 0.01),
], ids=["fast", "slow"])
@pytest.mark.asyncio
async def test_http_check_ends_when_the_page_never_does(piece, pause):
    """The status is the result, and only a limited part of the page is read."""
    page = _Endless(piece, pause)
    start = time.monotonic()
    with _answer(lambda request: httpx.Response(200, stream=page)):
        result = await asyncio.wait_for(
            check_http(url="http://example.test/", timeout=0.3), timeout=10,
        )
    assert result.status == "200"
    assert page.sent <= 11 * 1024 * 1024
    assert time.monotonic() - start < 5


@pytest.mark.asyncio
async def test_a_redirect_whose_page_never_ends_is_still_followed():
    """The status and the address to go to have arrived, so the check goes on."""
    def answer(request):
        if request.url.path == "/next":
            return httpx.Response(200, text="ok")
        return httpx.Response(
            302, headers={"Location": "/next"}, stream=_Endless(b"x", 0.01)
        )

    with _answer(answer):
        result = await asyncio.wait_for(
            check_http(url="http://example.test/", timeout=0.3), timeout=10,
        )
    assert result.status == "200"


def _slow(delays: dict):
    """Patch httpx so each path answers after its delay. "/0" redirects to "/1", and
    so on, and the last path answers 200."""
    async def handler(request):
        step = int(request.url.path.strip("/"))
        await asyncio.sleep(delays[step])
        if step + 1 in delays:
            return httpx.Response(302, headers={"Location": f"/{step + 1}"})
        return httpx.Response(200, text="ok")

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    return patch("httpx.AsyncClient", client)


@pytest.mark.asyncio
async def test_each_redirect_starts_the_timeout_over():
    """Together the requests take longer than the timeout, and none does alone."""
    with _slow({0: 0.2, 1: 0.2, 2: 0.2}):
        result = await check_http(url="http://example.test/0", timeout=0.5)
    assert result.status == "200"
    assert result.response_ms >= 500


@pytest.mark.parametrize("delays", [{0: 5}, {0: 0, 1: 5}], ids=["first", "redirect"])
@pytest.mark.asyncio
async def test_a_request_that_takes_longer_than_the_timeout_is_a_timeout(delays):
    with _slow(delays):
        result = await asyncio.wait_for(
            check_http(url="http://example.test/0", timeout=0.1), timeout=4,
        )
    assert result.status == "timeout"
    assert result.error == "Request timed out"


@pytest.mark.asyncio
async def test_a_redirect_is_followed_and_its_page_is_read_only_to_the_limit(
    monkeypatch,
):
    sent = []

    async def pages():
        for _ in range(100):
            sent.append(1)
            yield b"x" * 1024

    def answer(request):
        if request.url.path == "/old":
            return httpx.Response(302, headers={"Location": "/new"}, content=pages())
        return httpx.Response(200, text="ok")

    monkeypatch.setattr("src.monitors.http._MAX_BODY_BYTES", 4096)
    with _answer(answer):
        result = await check_http("http://example.com/old", timeout=10)

    assert result.status == "200"
    assert result.details["url"] == "http://example.com/new"
    assert len(sent) <= 5


@pytest.mark.asyncio
async def test_too_many_redirects_fail_the_check():
    def answer(request):
        return httpx.Response(302, headers={"Location": "/again"})

    with _answer(answer):
        result = await check_http("http://example.com/", timeout=10)

    assert result.status == "failed"
    assert "redirects" in result.error


@pytest.mark.asyncio
async def test_a_login_is_not_sent_to_another_server_after_a_redirect():
    seen: list = []

    def answer(request):
        if request.url.host == "example.com":
            return httpx.Response(302, headers={"Location": "http://other.test/"})
        return httpx.Response(200)

    with _answer(answer, seen):
        await check_http("http://example.com/", timeout=10, auth=("user", "pass"))

    assert "authorization" in seen[0].headers
    assert "authorization" not in seen[1].headers


@pytest.mark.asyncio
async def test_a_token_in_the_url_is_sent_but_not_kept():
    seen: list = []
    with _answer(200, seen):
        result = await check_http("http://example.com/h?token=abc123def", timeout=10)

    assert seen[0].url.query == b"token=abc123def"
    assert result.details["url"] == "http://example.com/h?[hidden]"


@pytest.mark.asyncio
async def test_a_login_written_in_a_redirect_address_is_not_used():
    seen: list = []

    def answer(request):
        if request.url.path == "/":
            return httpx.Response(
                302, headers={"Location": "http://other:pw@example.com/x"}
            )
        return httpx.Response(200)

    with _answer(answer, seen):
        await check_http("http://example.com/", timeout=10, auth=("user", "pass"))

    login = base64.b64encode(b"user:pass").decode()
    assert seen[1].headers.get("authorization") in (None, f"Basic {login}")


@pytest.mark.parametrize("outcome", [200, "error"])
@pytest.mark.asyncio
async def test_a_secret_url_is_never_kept_or_logged(outcome, caplog):
    url = "https://status.example.test/check/x-secret-token?k=x-secret-value"

    def answer(request):
        if outcome == "error":
            raise RuntimeError(f"could not read {request.url} at check/x-secret-token")
        return httpx.Response(200, text="ok")

    with _answer(answer):
        result = await check_http(url=url, timeout=5, secret_url=True)
    assert "x-secret" not in f"{result.details} {result.error} {caplog.text}"
    if outcome == 200:
        assert result.details["url"] == "https://status.example.test/[hidden]"


def test_a_short_path_does_not_garble_an_error():
    error = RuntimeError("Server disconnected from status.example.test/status")
    shown = _shown_error(error, "https://status.example.test/status", True)
    assert shown == "Server disconnected from status.example.test[hidden]"
    error = RuntimeError("Server disconnected")
    assert _shown_error(error, "https://a.test/s", True) == "Server disconnected"


def test_a_host_name_inside_a_token_does_not_leave_it_showing():
    shown = _shown_error(
        Exception("bad piece Xq7haT9 from ha"), "http://ha/api/webhook/Xq7haT9", True
    )
    assert "Xq7" not in shown and shown.endswith("from ha")


@pytest.mark.parametrize("url, named", [
    ("https://status.example.test:8443/status", "status.example.test"),
    ("https://status.example.test:8443/status", "status.example.test:8443"),
    ("https://Status.Example.test/status", "status.example.test"),
    ("https://[2001:db8::1]:8443/db8", "[2001:db8::1]:8443"),
])
def test_the_host_is_left_whole_however_the_error_writes_it(url, named):
    error = RuntimeError(f"certificate is not valid for {named}")
    assert _shown_error(error, url, True).endswith(f"for {named}")


@pytest.mark.parametrize("url, secret_url, sent_back", [
    ("http://localhost/cb?user=SECRETname@localhost", True,
     "/cb?user=SECRETname@localhost"),
    ("http://ha/hook/abc123.ha.SECRETxyz", True, "/hook/abc123.ha.SECRETxyz"),
    ("http://h.test/h?token=SECRETabc", False, "/h?token=SECRETabc"),
    ("http://h.test/h?SECRETabc", False, "/h?SECRETabc"),
])
def test_a_request_sent_back_shows_no_secret(url, secret_url, sent_back):
    error = RuntimeError(f"illegal status line: bytearray(b'GET {sent_back} HTTP/1.1')")
    assert "SECRET" not in _shown_error(error, url, secret_url)


def test_the_query_of_a_redirect_that_is_sent_back_is_hidden():
    request = httpx.Request("GET", "http://other.test/x?token=SECRETabc")
    error = httpx.RemoteProtocolError("GET /x?token=SECRETabc", request=request)
    assert "SECRET" not in _shown_error(error, "http://h.test/h", False)


def test_a_path_that_begins_like_the_host_leaves_the_host_whole():
    error = RuntimeError("bad http://ha.local/ha now")
    shown = _shown_error(error, "http://ha.local/ha", True)
    assert shown.startswith("bad http://ha.local/")


def test_a_query_value_elsewhere_in_an_error_is_left_alone():
    error = RuntimeError("certificate is not valid for 'shop.example.test', a service")
    url = "https://shop.example.test/h?site=shop.example.test&check=service"
    assert _shown_error(error, url, False) == str(error)


@pytest.mark.parametrize("secret_url", [True, False])
def test_a_login_that_is_sent_back_is_hidden(secret_url):
    sent = base64.b64encode(b"u:SECRETp").decode()
    error = RuntimeError(f"illegal header line: Authorization : Basic {sent}")
    shown = _shown_error(error, "http://h.test/x", secret_url, ("u", "SECRETp"))
    assert shown.endswith("Basic [hidden]")
