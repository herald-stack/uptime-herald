# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_no_outside_requests.py - nothing Uptime Herald serves makes a browser contact
another server.

The dashboard, the kiosk, the monitor page, and the pages the web framework adds
by itself must not load a script, a stylesheet, a font, an image, or a frame
from outside. A link a person clicks (<a href>) is not a request the page makes,
so links are allowed.
"""

import re
from pathlib import Path

from fastapi.testclient import TestClient

from src.main import app

ROOT = Path(__file__).resolve().parent.parent
# A tag that makes the browser fetch something, with an address on another server.
_FETCHES = re.compile(
    r"""<(?:script|link|img|iframe|source|video|audio|embed|object)\b[^>]*?
        \b(?:src|href|data)\s*=\s*["']\s*(?:https?:)?//""",
    re.IGNORECASE | re.VERBOSE | re.DOTALL,
)
_CSS_URL = re.compile(r"""(?:@import|url\()\s*["']?\s*(?:https?:)?//""", re.IGNORECASE)
_JS_FETCH = re.compile(
    r"""(?:fetch|import|XMLHttpRequest\.open|new\s+WebSocket)\s*\([^)]*["']\s*(?:https?:|wss?:)?//""",
    re.IGNORECASE,
)


def _sources():
    for folder in ("src/templates", "src/static"):
        for path in (ROOT / folder).rglob("*"):
            if path.is_file() and path.suffix in {".html", ".css", ".js", ".svg"}:
                yield path


def test_no_template_or_static_file_loads_anything_from_outside():
    found = []
    for path in _sources():
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern in (_FETCHES, _CSS_URL, _JS_FETCH):
            for match in pattern.finditer(text):
                found.append(f"{path.relative_to(ROOT)}: {match.group(0)[:80]!r}")
    assert not found, "\n".join(found)


def test_the_framework_documentation_pages_are_off():
    client = TestClient(app)
    for url in ("/docs", "/redoc", "/docs/oauth2-redirect"):
        assert client.get(url).status_code == 404, url


def test_the_api_description_is_kept_and_names_the_product():
    from src.config import VERSION

    client = TestClient(app)
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.json()["info"] == {"title": "Uptime Herald", "version": VERSION}
