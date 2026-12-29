# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_config_values_sweep.py - every setting in every configuration file,
given values nobody is expected to write.

Each setting is set to each extreme value (empty, huge, negative, fractional,
not-a-number, very long, control characters, non-ASCII digits, the wrong
type, markup, and so on) in a configuration that is otherwise valid. The
result must be one of two things: the configuration loads, or load_config
raises ConfigError, which names the setting and says what to fix. Any other
exception means a value got past the checks and broke something later, which
is a bug.

The names come from src/config_keys.py, so a setting that is added there is
swept without a change here. Add a new kind of file or a new nested level to
the contexts below.
"""

import pytest
import yaml

from src.config import ConfigError, load_config
from tests.conftest import _move_alert_secrets_to_credentials
from src.config_keys import (
    EMAIL_KEYS,
    GLOBAL_KEYS,
    MONITOR_COMMON_KEYS,
    MONITOR_TYPE_KEYS,
    PUSH_COMMON_KEYS,
    PUSH_TYPE_KEYS,
    RECIPIENT_KEYS,
    WINDOW_KEYS,
)

EXTREMES = [
    None, "", " ", "x" * 100_000, "\x00", "a\x00b", "a\nb", "\t", "\x1b[31m",
    "\U0001F600", "\udcff".encode("utf-8", "surrogatepass").decode("latin-1"),
    "../../etc/passwd", "<script>alert(1)</script>", "%s%n", "${HOME}", "$(id)",
    "true", "null", "~", "yes", "NaN", "1e309", "99999999999999999999", "٣",
    0, -1, 1, 1.5, 10**30, -(10**30), 2**63, -(2**63) - 1,
    float("inf"), float("-inf"), float("nan"),
    True, False, [], [None], ["a", "b"], ["x" * 5000], [[]], {}, {"a": 1},
    {"a": {"b": {"c": 1}}},
]

_HTTP = {"name": "M", "type": "http", "url": "http://example.com"}
_BASE_MONITOR = {
    "http": _HTTP,
    "ping": {"name": "M", "type": "ping", "host": "example.com"},
    "tcp": {"name": "M", "type": "tcp", "host": "example.com", "port": 80},
}
_BASE_EMAIL = {
    "from": "a@b.com", "smtp_host": "smtp.example.com", "smtp_port": 25,
    "recipients": [{"to": ["a@b.com"], "monitors": "all"}],
}
_BASE_PUSH = {
    "discord": {"name": "Alert 1", "type": "discord", "url": "https://discord.com/api/webhooks/1/a"},
    "slack": {"name": "Alert 2", "type": "slack", "url": "https://hooks.slack.com/services/a/b/c"},
    "generic": {"name": "Alert 3", "type": "generic", "url": "https://example.com/hook"},
    "telegram": {"name": "Alert 4", "type": "telegram", "bot_token": "1:a", "chat_id": "1"},
    "ntfy": {"name": "Alert 5", "type": "ntfy", "url": "https://ntfy.sh/t"},
    "callmebot": {
        "type": "callmebot", "channel": "whatsapp", "phone": "+15551234567",
        "api_key": "abc",
    },
}
_BASE_WINDOW = {
    "name": "W", "start_day": "Sunday", "start_time": "01:00",
    "end_day": "Sunday", "end_time": "02:00", "monitors": "all",
}


def _dump(data) -> str:
    """YAML for a value, including the ones yaml.dump needs help with."""
    return yaml.safe_dump(data, allow_unicode=False)


def _texts(files: dict) -> dict:
    """The files as the YAML text that gets written."""
    return {n: d if isinstance(d, str) else _dump(d) for n, d in files.items()}


def _try(tmp_path, files: dict) -> Exception | None:
    """Write the files (already as text), load them, and return an exception
    that is not a ConfigError (None when the load worked or raised a
    ConfigError)."""
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    _move_alert_secrets_to_credentials(tmp_path / "config.yaml")
    try:
        load_config(str(tmp_path / "config.yaml"))
    except ConfigError:
        return None
    except Exception as e:  # noqa: BLE001 - this is what the sweep looks for
        return e
    return None


def _files(global_=None, monitors=None, alerts=None, maintenance=None, tags=None):
    files = {
        "config.yaml": {"global": global_ or {}},
        "monitors.yaml": {"monitors": [_HTTP] if monitors is None else monitors},
    }
    if alerts is not None:
        files["alerts.yaml"] = {"alerts": alerts}
    if maintenance is not None:
        files["maintenance.yaml"] = {"maintenance": maintenance}
    if tags is not None:
        files["tags.yaml"] = {"tags": tags}
    return files


# The values YAML cannot write are not something a person could put in a file
# either. Only these errors skip a value, and every skip is counted.
_CANNOT_WRITE = (yaml.YAMLError, TypeError, ValueError, UnicodeError)


def _sweep(tmp_path, build, keys) -> list[str]:
    """Return the failures, plus a failure if too many values were skipped."""
    failures = []
    skipped = 0
    attempts = 0
    for key in keys:
        for value in EXTREMES:
            attempts += 1
            try:
                files = _texts(build(key, value))
            except _CANNOT_WRITE:
                skipped += 1
                continue
            error = _try(tmp_path, files)
            if error is not None:
                failures.append(f"{key}={str(value)[:40]!r}: {type(error).__name__}: {str(error)[:100]}")
    # A sweep that skips most of its values proves nothing.
    if skipped > attempts // 10:
        failures.append(f"{skipped} of {attempts} values were skipped as not writable")
    return failures


def test_global_settings(tmp_path):
    failures = _sweep(tmp_path, lambda k, v: _files(global_={k: v}), GLOBAL_KEYS)
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("kind", ["http", "ping", "tcp"])
def test_monitor_settings(tmp_path, kind):
    keys = tuple(MONITOR_COMMON_KEYS) + tuple(MONITOR_TYPE_KEYS[kind])
    failures = _sweep(
        tmp_path,
        lambda k, v: _files(monitors=[{**_BASE_MONITOR[kind], k: v}]),
        keys,
    )
    assert not failures, "\n".join(failures)


def test_email_settings(tmp_path):
    failures = _sweep(
        tmp_path,
        lambda k, v: _files(alerts={"email": {**_BASE_EMAIL, k: v}}),
        EMAIL_KEYS,
    )
    assert not failures, "\n".join(failures)


def test_email_recipient_settings(tmp_path):
    failures = _sweep(
        tmp_path,
        lambda k, v: _files(alerts={"email": {
            **_BASE_EMAIL, "recipients": [{"to": ["a@b.com"], "monitors": "all", k: v}],
        }}),
        RECIPIENT_KEYS,
    )
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("kind", sorted(_BASE_PUSH))
def test_push_alert_settings(tmp_path, kind):
    keys = tuple(PUSH_COMMON_KEYS) + tuple(PUSH_TYPE_KEYS.get(kind, ()))
    failures = _sweep(
        tmp_path,
        lambda k, v: _files(alerts={"push_alerts": [
            {"name": "Alert", "monitors": "all", **_BASE_PUSH[kind], k: v},
        ]}),
        keys,
    )
    assert not failures, "\n".join(failures)


def test_maintenance_window_settings(tmp_path):
    failures = _sweep(
        tmp_path,
        lambda k, v: _files(maintenance=[{**_BASE_WINDOW, k: v}]),
        WINDOW_KEYS,
    )
    assert not failures, "\n".join(failures)


def test_tags_file(tmp_path):
    failures = _sweep(
        tmp_path, lambda k, v: _files(tags=v), ("tags",),
    )
    assert not failures, "\n".join(failures)


def test_whole_files_with_the_wrong_shape(tmp_path):
    failures = []
    for name in ("config.yaml", "monitors.yaml", "alerts.yaml", "maintenance.yaml", "tags.yaml"):
        for text in ("", "[]", "null", "- a", "a: b", "{{{", "\x00", "a: [", "!!python/object:os.system x"):
            files = _files(alerts={}, maintenance=[], tags=[])
            files[name] = text
            error = _try(tmp_path, _texts(files))
            if error is not None:
                failures.append(f"{name} {text!r}: {type(error).__name__}: {str(error)[:100]}")
    assert not failures, "\n".join(failures)


# --- The sweep proves nothing if the starting configuration is itself refused --------

def _loads(tmp_path, files):
    for name, data in files.items():
        (tmp_path / name).write_text(data if isinstance(data, str) else _dump(data))
    _move_alert_secrets_to_credentials(tmp_path / "config.yaml")
    return load_config(str(tmp_path / "config.yaml"))


@pytest.mark.parametrize("kind", ["http", "ping", "tcp"])
def test_each_starting_monitor_is_valid(tmp_path, kind):
    _loads(tmp_path, _files(monitors=[_BASE_MONITOR[kind]]))


@pytest.mark.parametrize("kind", sorted(_BASE_PUSH))
def test_each_starting_push_alert_is_valid(tmp_path, kind):
    _loads(tmp_path, _files(alerts={"push_alerts": [{"name": "Alert", "monitors": "all", **_BASE_PUSH[kind]}]}))


def test_the_starting_email_and_window_are_valid(tmp_path):
    _loads(tmp_path, _files(alerts={"email": _BASE_EMAIL}))
    _loads(tmp_path, _files(maintenance=[_BASE_WINDOW]))
