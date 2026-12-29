# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
api_docs.py - The text that describes the API in /openapi.json.

/openapi.json is generated from the route declarations in dashboard.py, so the
addresses, parameter names, types, and limits can't disagree with what the
code does. What the declarations can't say by themselves is written here: what
each parameter means, the real default, what comes back, and an example
answer. dashboard.py attaches these to each route, and tests/test_openapi.py
fails when an endpoint or a parameter has no description or an endpoint has no
example, so a new one can't be added without them.

The examples are for documentation only. Nothing validates an answer against
them.
"""

from typing import Any

# What FastAPI takes for a route's `responses`.
Responses = dict[int | str, dict[str, Any]]

# --- Parameters ----------------------------------------------------------------------

NAME = (
    "The name of the monitor, as it is written in monitors.yaml. A name with "
    "spaces or other special characters has to be URL encoded."
)
PAGE = (
    "The page of the list to return, from 1 to 1000000. The default is 1. A page "
    "after the last one gives a 404."
)
PER_PAGE = (
    "How many entries a page holds, from 1 to 1000. When it is left out, the "
    "checks_per_page setting in config.yaml is used, which is 30 unless it has "
    "been modified."
)
VIEW_ALL_CHECKS = (
    "false lists only the checks where a monitor's state changed and the checks "
    "that confirmed the change. true lists every check. When it is left out, the "
    "view_all_checks setting in config.yaml is used."
)
BARS = (
    "true includes the hourly bars of each monitor in bars and the labels of those "
    "hours in bar_labels. They are left out by default because they are the "
    "largest part of the response."
)
BARS_ONE = (
    "true includes the monitor's hourly bars in bars and the labels of those "
    "hours in bar_labels. They are left out by default."
)
HEALTH = "Only the monitors with this health."
TAG = "Only the monitors that have this tag. The name is not case sensitive."
TYPE = "Only the monitors of this type."
HOURS = "How many hours back to go, from 1 to 87600. The default is 168."

# --- Answers other than 200 ----------------------------------------------------------

CONFIG_ERROR: Responses = {
    503: {
        "description": (
            "The configuration files do not load. detail holds the error message."
        ),
    },
}
NOT_FOUND: Responses = {404: {"description": "No monitor has that name."}}
PAGE_NOT_FOUND: Responses = {
    404: {"description": "The page is after the last page."},
}
MONITOR_OR_PAGE_NOT_FOUND: Responses = {
    404: {
        "description": (
            "No monitor has that name, or the page is after the last page."
        ),
    },
}


def ok(description: str, example: object) -> Responses:
    """A 200 answer with an example, for a route's `responses`."""
    return {
        200: {
            "description": description,
            "content": {"application/json": {"example": example}},
        }
    }


# --- Examples ------------------------------------------------------------------------

MONITOR = {
    "name": "Website",
    "type": "http",
    "active": True,
    "in_maintenance": False,
    "maintenance_name": None,
    "status": "200",
    "expected_status": None,
    "health": "up",
    "state_changed": False,
    "uptime_pct": 99.95,
    "last_check": "2026-11-27 01:34:50 UTC",
    "response_ms": 10.7,
    "tags": ["web"],
}
_AGG_STATS = {
    "uptime_pct": {"24h": 99.9, "7d": 99.9, "30d": 99.9, "90d": 99.9},
    "avg_latency": {"24h": 12.3, "7d": 12.1, "30d": 11.8, "90d": 11.9},
    "monitors_up": 1,
    "monitors_down": 0,
    "monitors_inactive": 0,
    "monitors_maintenance": 0,
    "monitors_total": 1,
    "stats_period": 90,
    "stats_period_key": "90d",
}
_CHECK = {
    "time": "Nov 28, 2026, 7:51:54 PM",
    "status": "timeout",
    "is_up": False,
    "response_ms": 10012.4,
    "error": "Request timed out",
}
_ALERT = {
    "time": "Nov 27, 2026, 1:34:50 AM",
    "kind": "recovery",
    "channel": "discord",
    "accepted": True,
}


def _page(key: str, entry: dict) -> dict:
    return {key: [entry], "total": 365, "page": 2, "per_page": 10, "total_pages": 37}


STATUS = {"monitors": [MONITOR], "agg_stats": _AGG_STATS}
MONITORS = {
    "monitors": [{
        "name": "Website", "type": "http", "active": True,
        "target": "https://example.com", "check_interval_minutes": 5,
        "tags": ["web"],
    }]
}
MAINTENANCE = {
    "windows": [{
        "name": "Weekly Update", "start_day": "Sunday", "end_day": "Sunday",
        "start_time": "02:00", "end_time": "04:00", "monitors": ["Website"],
        "tags": ["web"], "resume": "verify", "active": False,
    }]
}
CHECKS = _page("checks", {"monitor": "Website", **_CHECK})
MONITOR_CHECKS = _page("checks", _CHECK)
RESPONSE_TIMES = {
    "data": [
        {"time": "2026-11-27T01:34:50.123000+00:00", "response_ms": 10.7},
        {"time": "2026-11-27T01:35:50.456000+00:00", "response_ms": 11.2},
    ]
}
ALERTS = _page("alerts", {"monitor": "Website", **_ALERT})
MONITOR_ALERTS = _page("alerts", _ALERT)
INFO = {
    "version": "1.0.4",
    "database": "mariadb",
    "database_version": "12.3.3-MariaDB-ubu2404",
    "config": {"ok": True, "error": None},
}
WARNINGS = {
    "since": "2026-12-21T03:00:00+00:00",
    "limit": 500,
    "warnings": [
        {
            "level": "WARNING",
            "message": (
                "Push alert 'Team Telegram' (telegram) was refused with status code "
                "401. The error message from the service is Unauthorized."
            ),
            "count": 3,
            "first": "2026-12-21T03:04:10+00:00",
            "last": "2026-12-21T03:14:10+00:00",
        }
    ],
}
HEALTH_OK = {"status": "ok"}
