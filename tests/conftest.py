# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
conftest.py - Fixtures shared by the tests.
"""

import os
import urllib.error
import urllib.request
import warnings
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest


# --- Default files from get.uptimeherald.org ------------------------------------------
#
# A few tests read the default config files and the starter PostgreSQL compose
# file, which are published on get.uptimeherald.org rather than kept in this
# repository. Before the first test, any of them missing from the repository
# folder is downloaded from the folder for this version (VERSION in
# src/config.py). The project's own CI copies the files in first, so it
# downloads nothing. The downloaded files are ignored by git.

_DEFAULT_FILES = {  # path in the repository -> path under releases/<version>/
    "alerts.default.yaml": "config/alerts.default.yaml",
    "config.default.yaml": "config/config.default.yaml",
    "maintenance.default.yaml": "config/maintenance.default.yaml",
    "monitors.default.yaml": "config/monitors.default.yaml",
    "tags.default.yaml": "config/tags.default.yaml",
    "theme.default.yaml": "config/theme.default.yaml",
    "deploy/postgres/docker-compose.yaml": "compose/postgres/docker-compose.yaml",
}


@pytest.fixture(autouse=True)
def _fresh_config_cache():
    """load_config() reuses an unchanged config. Each test starts with none, so
    a result never carries over from another test."""
    from src import config

    config._CONFIG_CACHE.clear()
    config._THEME_MISSING_LOGGED.clear()
    yield
    config._CONFIG_CACHE.clear()
    config._THEME_MISSING_LOGGED.clear()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "raw_alerts: load alerts.yaml as written, with no secrets moved to "
        "credentials.ini",
    )


_CREDENTIAL_TESTED_MODULES = {"test_config", "test_config_hardening"}
_CREDENTIAL_METHODS = ["credentials.ini", "credentials.d"]


@pytest.fixture
def _credentials_method():
    """How the secrets of the push alerts reach the files in a configuration
    test. The tests in _CREDENTIAL_TESTED_MODULES run once with each method (see
    pytest_generate_tests), so both stay covered while credentials.ini is
    supported. Any other test is not parameterized and gets the first."""
    return _CREDENTIAL_METHODS[0]


def pytest_generate_tests(metafunc):
    if (
        metafunc.module.__name__.rsplit(".", 1)[-1] in _CREDENTIAL_TESTED_MODULES
        and "_credentials_method" in metafunc.fixturenames
        and not metafunc.definition.get_closest_marker("raw_alerts")
    ):
        metafunc.parametrize(
            "_credentials_method", _CREDENTIAL_METHODS, ids=["ini", "folder"]
        )


def _secrets_of(channel: dict, index: int):
    """Take the settings that carry a secret out of a push alert and return
    (label, values), or None when it has none or they cannot be written as text."""
    from src.config_keys import PUSH_SECRET_KEYS

    ctype = channel.get("type")
    keys = PUSH_SECRET_KEYS.get(ctype) if isinstance(ctype, str) else None
    if not keys or "credentials" in channel:
        return None
    found = {k: channel[k] for k in keys if k in channel}
    if not found or not all(
        isinstance(v, (str, int)) and not isinstance(v, bool) for v in found.values()
    ):
        return None  # a value that is not text is left in the alert for the test
    for k in found:
        del channel[k]
    label = f"alert{index}"
    channel["credentials"] = label
    return label, {k: str(v) for k, v in found.items()}


def _write_credential_folder(base, sections: dict) -> dict:
    """Write each section as base/credentials.d/<label>.ini and return the ones
    left over. A file holds one `setting = value` per line, so a section with a
    line break in a value can only be written to credentials.ini."""
    folder = base / "credentials.d"
    folder.mkdir(exist_ok=True)
    left = {}
    for label, values in sections.items():
        if any("\n" in v or "\r" in v for v in values.values()):
            left[label] = values
            continue
        (folder / f"{label}.ini").write_text(
            "".join(f"{k} = {v}\n" for k, v in values.items()), encoding="utf-8"
        )
    return left


def _move_alert_secrets_to_credentials(
    config_path, method: str = "credentials.ini"
) -> None:
    """Write the settings of each push alert that carry a token, a key, or a
    password into credentials.ini, or into one file each in credentials.d, and
    have the alert name them.

    Those settings are not accepted in alerts.yaml, so a test that loads an
    alerts.yaml with a token in it would be refused. This writes the files
    the way a person has to, and leaves the test free to say what it is
    about. A test of the refusal itself uses the `raw_alerts` marker.
    """
    import configparser

    import yaml

    base = Path(config_path).parent
    alerts_file = base / "alerts.yaml"
    if not alerts_file.exists():
        return
    try:
        data = yaml.safe_load(alerts_file.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        return
    alerts = data.get("alerts") if isinstance(data, dict) else None
    channels = alerts.get("push_alerts") if isinstance(alerts, dict) else None
    if not isinstance(channels, list):
        return
    moved = [
        _secrets_of(channel, i) for i, channel in enumerate(channels)
        if isinstance(channel, dict)
    ]
    sections = dict(m for m in moved if m)
    if not sections:
        return
    alerts_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    if method == "credentials.d":
        sections = _write_credential_folder(base, sections)
        if not sections:
            return
    credentials_file = base / "credentials.ini"
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment]
    if credentials_file.exists():
        parser.read_string(credentials_file.read_text(encoding="utf-8"))
    for label, values in sections.items():
        parser[label] = values
    with open(credentials_file, "w", encoding="utf-8") as f:
        parser.write(f)


@pytest.fixture(autouse=True)
def _alert_secrets_in_credentials_ini(request, monkeypatch, _credentials_method):
    """In the configuration tests, load_config() first moves the secrets of the
    push alerts into credentials.ini or credentials.d, whichever the test is
    running with (see _move_alert_secrets_to_credentials)."""
    module = request.module
    if module.__name__.rsplit(".", 1)[-1] not in _CREDENTIAL_TESTED_MODULES:
        yield
        return
    if request.node.get_closest_marker("raw_alerts"):
        yield
        return
    real = module.load_config

    def load_config(path="config.yaml"):
        _move_alert_secrets_to_credentials(path, _credentials_method)
        return real(path)

    monkeypatch.setattr(module, "load_config", load_config)
    yield


@pytest.fixture(scope="session", autouse=True)
def default_files():
    from src.config import VERSION

    root = Path(__file__).resolve().parent.parent
    for name, remote in _DEFAULT_FILES.items():
        target = root / name
        if target.exists():
            continue
        url = f"https://get.uptimeherald.org/releases/{VERSION}/{remote}"
        # The server turns away Python's default client name, so send our own.
        request = urllib.request.Request(  # noqa: S310
            url, headers={"User-Agent": "uptimeherald-tests"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:  # noqa: S310
                data = reply.read()
        except (urllib.error.URLError, TimeoutError) as error:
            warnings.warn(f"could not download {url}: {error}", stacklevel=1)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


# --- Browser-tier gating --------------------------------------------------------------
#
# Shared by test_dashboard_js.py and test_responsive.py.
#
# Pure stdlib on purpose: this must NOT import playwright. Both browser
# files document why (the sync Playwright API's greenlet bridge corrupts
# asyncio's event-loop state for every async test collected afterwards if
# it's touched outside pytest-playwright's own fixtures), and merely
# importing it here would pull that into every tier.


def chromium_search_roots() -> list[Path]:
    """Where Playwright may have installed its browsers.

    PLAYWRIGHT_BROWSERS_PATH is Playwright's documented override. Ignoring it
    would report "not installed" whenever browsers live anywhere but the
    default cache, and because a missing browser SKIPS rather than fails,
    that would produce a fully green run in which every browser test had
    quietly done nothing.
    Honour the override the same way Playwright itself does:
      - unset            -> the per-user default cache directory
      - "0"              -> installed next to the playwright package
      - any other value  -> that directory
    """
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env == "0":
        try:
            import playwright  # noqa: PLC0415 - optional, path lookup only
            return [Path(playwright.__file__).parent / "driver" / "package" / ".local-browsers"]
        except Exception:
            return []
    if env:
        return [Path(env)]
    return [Path.home() / ".cache" / "ms-playwright"]


def chromium_is_installed() -> bool:
    """True if a Chromium build is present on disk.

    Deliberately a disk check, never a real sync_playwright() launch at
    collection time -- see the module comment above for what that breaks.
    The executable's parent directory name varies by architecture
    (chrome-linux64 on x86_64, chrome-linux on ARM), so glob for the
    binary rather than hardcoding one platform's layout. headless_shell
    counts too: newer Playwright runs headless Chromium from it.
    """
    for root in chromium_search_roots():
        if not root.is_dir():
            continue
        if any(root.glob("chromium-*/chrome-*/chrome")):
            return True
        if any(root.glob("chromium_headless_shell-*/chrome-*/headless_shell")):
            return True
    return False


def browser_tier_skip_reason() -> str | None:
    """None if the browser tier should run, else the reason to skip.

    Set REQUIRE_BROWSER_TESTS=1 to turn a missing browser into a hard
    collection error instead of a skip. CI sets it, so the tier can never
    silently pass by testing nothing; a local run without Chromium still
    just skips.
    """
    if chromium_is_installed():
        return None
    searched = ", ".join(str(p) for p in chromium_search_roots())
    if os.environ.get("REQUIRE_BROWSER_TESTS") == "1":
        raise RuntimeError(
            f"REQUIRE_BROWSER_TESTS=1 but Playwright's Chromium was not "
            f"found (searched: {searched}). These tests would otherwise "
            f"skip green and report nothing. Run "
            f"`playwright install --with-deps chromium`, or unset "
            f"REQUIRE_BROWSER_TESTS to allow skipping."
        )
    return (
        f"Playwright's Chromium isn't installed (searched: {searched}) -- "
        f"run `playwright install chromium` to enable these tests. Set "
        f"REQUIRE_BROWSER_TESTS=1 to make this a failure instead of a skip."
    )


@pytest.fixture
def sample_config():
    """Return a minimal valid config dict for tests."""
    return {
        "global": {
            "check_interval_minutes": 1,
            "retention_days": 180,
            "alert_cooldown_minutes": 5,
        },
        "alerts": {
            "email": {"recipients": []},
            "push_alerts": [],
        },
        "monitors": [],
        "tags": [],
        "maintenance": [],
    }


# --- Dashboard database calls ---------------------------------------------------------

_uptime_pct_holder: dict = {"mock": None}


@contextmanager
def uptime_pct_mock(return_value=None):
    """The per-monitor uptime % the dashboard tests want from the database.

    Yields an AsyncMock that bulk_db_calls() consults for each monitor (it is
    called as mock(name, days, decimals)), so a test can set its
    return_value or assert how it was called.
    """
    mock = AsyncMock(return_value=return_value)
    previous = _uptime_pct_holder["mock"]
    _uptime_pct_holder["mock"] = mock
    try:
        yield mock
    finally:
        _uptime_pct_holder["mock"] = previous


@contextmanager
def bulk_db_calls(load_state, last_response, hourly_bars):
    """Make the dashboard's bulk database calls answer from per-monitor mocks.

    The monitor list asks the database for all its monitors at once
    (load_states, get_last_response_ms_many, get_hourly_bar_statuses,
    get_uptime_pct_many). Most dashboard tests only care what one monitor
    gets back, so they set up per-monitor mocks and this adapter routes the
    bulk calls through them: each takes the names it was given and asks the
    matching mock for each. The uptime one asks the mock of the enclosing
    uptime_pct_mock(), if a test opened one (None per monitor otherwise).
    """
    async def load_states(monitors):
        return {
            name: await load_state(name, monitor_type)
            for name, monitor_type in monitors
        }

    async def last_response_ms_many(names):
        return {name: await last_response(name) for name in names}

    async def hourly_bar_statuses(names, hours, now=None):
        return {
            name: [
                bar["status"]
                for bar in await hourly_bars(
                    name, hours=hours, display_tz=None, now=now
                )
            ]
            for name in names
        }

    async def uptime_pct_many(names, days, decimals=2):
        mock = _uptime_pct_holder["mock"]
        return {
            name: await mock(name, days, decimals) if mock else None
            for name in names
        }

    with patch("src.dashboard.db.load_states", load_states), \
         patch("src.dashboard.db.get_last_response_ms_many", last_response_ms_many), \
         patch("src.dashboard.db.get_hourly_bar_statuses", hourly_bar_statuses), \
         patch("src.dashboard.db.get_uptime_pct_many", uptime_pct_many):
        yield
