# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_api_inputs_integration.py - the read-only API endpoints on a real
database, given awkward input.

Every number and text in a URL that an endpoint takes is sent with extreme
values (huge, negative, fractional, empty, very long, control characters,
non-ASCII digits). A value the endpoint can't use must be refused with a 4xx
status. A 5xx is a bug: it means the value reached the database, or the code,
and broke there. The mocked tests in test_dashboard.py can't see that, because
the failures come from the database itself (an integer too large for a
BIGINT offset, a NUL byte in PostgreSQL text), so this file runs against a
real MariaDB or PostgreSQL server.

It runs when the integration environment is set for the backend in use:
DB_INTEGRATION_TEST=1 for MariaDB, or DB_POSTGRES_INTEGRATION_TEST=1 with
DB_BACKEND=postgresql for PostgreSQL. CI sets these. Add every new endpoint
parameter to the lists below.
"""

import os
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio

from src import db
from src.main import app

_BACKEND = os.environ.get("DB_BACKEND", "mariadb").strip().lower()
_RUN = (
    (os.environ.get("DB_INTEGRATION_TEST") == "1" and _BACKEND == "mariadb")
    or (
        os.environ.get("DB_POSTGRES_INTEGRATION_TEST") == "1"
        and _BACKEND in ("postgres", "postgresql")
    )
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not _RUN,
        reason="needs the real-database integration environment for the "
               "backend in use (see this file's docstring)",
    ),
]

_CONFIG = {
    "global": {},
    "monitors": [{"name": "itest-web", "type": "http", "url": "http://example.com"}],
}

# Numbers: huge and tiny, signs, fractions, exponents, empty, letters, a NUL
# byte, and an Arabic-Indic digit (which Python's int() would accept).
NUMBERS = [
    "0", "1", "-1", "1.5", "abc", "", "99999999999999999999",
    "-99999999999999999999", "1e309", "%00", "%D9%A3", "1000000", "1000001",
]
# Text: empty, very long, control characters, quotes, path tricks, emoji,
# invalid UTF-8, and markup.
TEXTS = [
    "", "x" * 5000, "%00", "a%00b", "%01", "%0A", "'", "%22",
    "../../etc/passwd", "%F0%9F%98%80", "%ff%fe", "<script>", "NaN",
]
BOOLEANS = ["true", "false", "1", "0", "yes", "maybe", "", "2", "tRuE"]


@pytest_asyncio.fixture(autouse=True)
async def _real_pool():
    await db.init_pool()
    await db.init_schema()
    yield
    await db.close_pool()


def _requests() -> list[str]:
    urls = []
    for n in NUMBERS:
        for endpoint in (
            "api/checks", "api/monitor/itest-web/checks", "api/alerts",
            "api/monitor/itest-web/alerts",
        ):
            urls.append(f"{endpoint}?page={n}")
            urls.append(f"{endpoint}?per_page={n}")
        urls.append(f"api/monitor/itest-web/response-times?hours={n}")
    for t in TEXTS:
        urls += [
            f"api/status?tag={t}", f"api/status?type={t}", f"api/status?health={t}",
            f"api/monitor/{t}/alerts",
            f"api/monitor/{t}/status", f"api/monitor/{t}/checks",
            f"api/monitor/{t}/response-times",
        ]
    for b in BOOLEANS:
        urls += [
            f"api/status?bars={b}", f"api/checks?view_all_checks={b}",
            f"api/monitor/itest-web/checks?view_all_checks={b}",
            f"api/monitor/itest-web/status?bars={b}",
        ]
    urls += [
        "api/status", "api/status?bars=true", "api/monitor/itest-web/status",
        "api/monitors", "api/maintenance", "api/info", "health",
    ]
    return urls


async def test_no_endpoint_fails_with_a_server_error_on_awkward_input():
    failures = []
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    with patch("src.dashboard.load_config", return_value=_CONFIG):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for url in _requests():
                try:
                    response = await client.get("/" + url)
                except Exception as e:  # a request the client itself cannot form
                    if "Invalid" in type(e).__name__ or "InvalidURL" in type(e).__name__:
                        continue
                    failures.append((type(e).__name__, url[:100]))
                    continue
                if response.status_code >= 500:
                    failures.append((response.status_code, url[:100]))
    assert not failures, "\n".join(f"{code}  {url}" for code, url in failures)
