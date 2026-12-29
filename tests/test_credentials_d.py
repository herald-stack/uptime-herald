# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_credentials_d.py - Credentials written as files in credentials.d.

A credential is a file named <label>.ini that holds setting = value lines. The file
name is the label, so two credentials cannot have the same label, and credentials.ini
still works beside the folder until it is removed.
"""

import json
import logging
import os

import pytest

from src import config as config_module
from src.config import ConfigError, Credentials, load_config

MONITOR = (
    'monitors:\n  - name: m1\n    type: http\n    url: "https://example.com/admin"\n'
    '    credentials: "wiki-login"\n'
)
NO_CREDENTIAL = 'monitors:\n  - name: m1\n    type: http\n    url: "https://x.com"\n'
LOGIN = "username = monitor\npassword = p@ss w0rd#1;x%y $z \"q\" =end\n"


@pytest.fixture(autouse=True)
def _warn_again():
    config_module._INI_DEPRECATION_WARNED = False
    config_module._UNUSED_CREDENTIAL_WARNED.clear()
    yield
    config_module._INI_DEPRECATION_WARNED = False


def _setup(tmp_path, files=None, ini=None, monitors=MONITOR):
    (tmp_path / "config.yaml").write_text("global:\n  stats_period_days: 90\n")
    (tmp_path / "monitors.yaml").write_text(monitors)
    if files is not None:
        folder = tmp_path / "credentials.d"
        folder.mkdir(exist_ok=True)
        for name, text in files.items():
            (folder / name).write_text(text)
    if ini is not None:
        (tmp_path / "credentials.ini").write_text(ini)
    return str(tmp_path / "config.yaml")


# --- Reading the folder ----------------------------------------------------------------


def test_a_file_is_a_credential_named_by_its_file_name(tmp_path):
    config = load_config(_setup(tmp_path, {"wiki-login.ini": LOGIN}))
    assert config["credentials"] == {
        "wiki-login": {"username": "monitor", "password": 'p@ss w0rd#1;x%y $z "q" =end'}
    }
    assert config["monitors"][0]["credentials"] == "wiki-login"


def test_a_label_is_not_case_sensitive(tmp_path):
    config = load_config(_setup(tmp_path, {"Wiki-Login.ini": LOGIN}))
    assert list(config["credentials"]) == ["wiki-login"]


def test_a_missing_folder_is_fine_when_nothing_needs_a_credential(tmp_path):
    monitors = 'monitors:\n  - name: m1\n    type: http\n    url: "https://x.com"\n'
    config = load_config(_setup(tmp_path, monitors=monitors))
    assert config["credentials"] == {}


def test_a_monitor_naming_a_label_that_has_no_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match=r"m1.*'wiki-login'.*credentials.d or"):
        load_config(_setup(tmp_path, {"other.ini": LOGIN}))


def test_an_empty_file_is_a_credential_with_no_settings(tmp_path):
    with pytest.raises(ConfigError, match=r"credentials.d/wiki-login.ini is missing"):
        load_config(_setup(tmp_path, {"wiki-login.ini": ""}))


def test_editor_leftovers_are_skipped(tmp_path):
    files = {
        "wiki-login.ini": LOGIN,
        ".wiki-login.ini.swp": "binary junk",
        "wiki-login.ini~": LOGIN,
    }
    config = load_config(_setup(tmp_path, files))
    assert list(config["credentials"]) == ["wiki-login"]


def test_a_symlink_to_a_file_is_read(tmp_path):
    """A secret that a tool such as Docker mounts as a file can be linked."""
    source = tmp_path / "secret-file"
    source.write_text(LOGIN)
    path = _setup(tmp_path, {})
    (tmp_path / "credentials.d" / "wiki-login.ini").symlink_to(source)
    assert load_config(path)["credentials"]["wiki-login"]["username"] == "monitor"


# --- What is refused -------------------------------------------------------------------


def test_a_file_not_named_label_ini_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match=r"credentials.d/wiki-login.txt is not named"):
        load_config(_setup(tmp_path, {"wiki-login.ini": LOGIN, "wiki-login.txt": ""}))


def test_a_folder_inside_credentials_d_is_an_error(tmp_path):
    path = _setup(tmp_path, {"wiki-login.ini": LOGIN})
    (tmp_path / "credentials.d" / "old").mkdir()
    with pytest.raises(ConfigError, match=r"credentials.d/old is not a file"):
        load_config(path)


def test_credentials_d_that_is_a_file_is_an_error(tmp_path):
    path = _setup(tmp_path)
    (tmp_path / "credentials.d").write_text("x")
    with pytest.raises(ConfigError, match=r"credentials.d must be a folder"):
        load_config(path)


def test_a_section_line_in_a_file_is_an_error_and_never_shows_the_value(tmp_path):
    text = "[wiki-login]\nusername = monitor\npassword = hunter2-secret\n"
    with pytest.raises(ConfigError, match=r"has a \[section\] line") as err:
        load_config(_setup(tmp_path, {"wiki-login.ini": text}))
    assert "hunter2-secret" not in str(err.value)


def test_a_line_that_is_not_a_setting_is_an_error_and_never_shows_the_line(tmp_path):
    text = "username = monitor\nhunter2-secret\n"
    with pytest.raises(ConfigError, match=r"wiki-login.ini is not valid near line 2") as err:
        load_config(_setup(tmp_path, {"wiki-login.ini": text}))
    assert "hunter2-secret" not in str(err.value)


def test_a_setting_written_twice_is_an_error(tmp_path):
    text = "username = a\nusername = b\npassword = c\n"
    with pytest.raises(ConfigError, match=r"wiki-login.ini sets 'username' twice"):
        load_config(_setup(tmp_path, {"wiki-login.ini": text}))


def test_a_file_that_is_not_utf8_is_an_error(tmp_path):
    path = _setup(tmp_path)
    (tmp_path / "credentials.d").mkdir()
    (tmp_path / "credentials.d" / "wiki-login.ini").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ConfigError, match=r"wiki-login.ini must be a UTF-8 text file"):
        load_config(path)


def test_two_files_with_the_same_label_in_different_case_are_an_error(tmp_path):
    files = {"Wiki-Login.ini": LOGIN, "wiki-login.ini": LOGIN}
    with pytest.raises(ConfigError, match=r"same label.*not case sensitive"):
        load_config(_setup(tmp_path, files))


def test_a_label_with_a_space_at_the_end_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match=r"starts or ends with a space"):
        load_config(_setup(tmp_path, {"wiki-login .ini": LOGIN}))


def test_an_error_in_a_file_names_the_file_where_a_monitor_uses_it(tmp_path):
    text = "username = monitor\npassword = p\nextra = x\n"
    with pytest.raises(ConfigError, match=r"credentials.d/wiki-login.ini is used by a monitor"):
        load_config(_setup(tmp_path, {"wiki-login.ini": text}))


# --- credentials.ini beside the folder -------------------------------------------------


def test_credentials_ini_still_loads_beside_the_folder(tmp_path):
    monitors = MONITOR + MONITOR.split("\n", 1)[1].replace("m1", "m2").replace(
        "wiki-login", "legacy"
    )
    path = _setup(
        tmp_path, {"wiki-login.ini": LOGIN}, "[legacy]\nusername = u\npassword = p\n",
        monitors,
    )
    config = load_config(path)
    assert sorted(config["credentials"]) == ["legacy", "wiki-login"]
    assert config["credentials"].where("legacy") == "credentials.ini [legacy]"
    assert config["credentials"].where("wiki-login") == "credentials.d/wiki-login.ini"


def test_a_label_in_both_places_is_an_error_naming_both(tmp_path):
    ini = "[wiki-login]\nusername = a\npassword = b\n"
    with pytest.raises(
        ConfigError, match=r"\[wiki-login\] is written in both credentials.ini and "
        r"credentials.d/wiki-login.ini"
    ):
        load_config(_setup(tmp_path, {"wiki-login.ini": LOGIN}, ini))


def test_a_credentials_ini_warns_once_that_it_is_deprecated(tmp_path, caplog):
    path = _setup(tmp_path, ini="[wiki-login]\nusername = a\npassword = b\n")
    with caplog.at_level(logging.WARNING, logger="src.config"):
        load_config(path)
        config_module._CONFIG_CACHE.clear()
        load_config(path)
    messages = [r.getMessage() for r in caplog.records if "deprecated" in r.getMessage()]
    assert messages == [
        "credentials.ini is deprecated and stops working in 1.2.0. Move each "
        "credential to its own file in credentials.d, named <label>.ini."
    ]


def test_the_folder_alone_does_not_warn(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="src.config"):
        load_config(_setup(tmp_path, {"wiki-login.ini": LOGIN}))
    assert "deprecated" not in caplog.text


def test_an_empty_credentials_ini_does_not_warn(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="src.config"):
        load_config(_setup(tmp_path, {"wiki-login.ini": LOGIN}, ini=""))
    assert "deprecated" not in caplog.text


# --- Changes are picked up -------------------------------------------------------------


def test_a_changed_added_or_removed_file_is_picked_up(tmp_path):
    path = _setup(tmp_path, {"wiki-login.ini": LOGIN})
    assert load_config(path)["credentials"]["wiki-login"]["username"] == "monitor"
    (tmp_path / "credentials.d" / "wiki-login.ini").write_text(
        "username = changed\npassword = p\n"
    )
    assert load_config(path)["credentials"]["wiki-login"]["username"] == "changed"
    (tmp_path / "credentials.d" / "wiki-login.ini").unlink()
    with pytest.raises(ConfigError, match="not a credential"):
        load_config(path)
    (tmp_path / "credentials.d" / "wiki-login.ini").write_text(LOGIN)
    assert "wiki-login" in load_config(path)["credentials"]


# --- Other things that use a credential ------------------------------------------------


def test_a_push_alert_takes_its_secret_from_a_file(tmp_path):
    path = _setup(
        tmp_path, {"discord-alerts.ini": "url = https://discord.com/api/webhooks/1/abc\n"},
        monitors=NO_CREDENTIAL,
    )
    (tmp_path / "alerts.yaml").write_text(
        "alerts:\n  push_alerts:\n    - name: Alert 1\n      type: discord\n"
        "      credentials: discord-alerts\n      monitors: all\n"
    )
    config = load_config(path)
    assert config["alerts"]["push_alerts"][0]["url"].endswith("/1/abc")


def test_the_email_login_comes_from_a_file(tmp_path):
    path = _setup(
        tmp_path, {"mail-login.ini": "username = u\npassword = p\n"},
        monitors=NO_CREDENTIAL,
    )
    (tmp_path / "alerts.yaml").write_text(
        "alerts:\n  email:\n    credentials: mail-login\n    recipients: []\n"
    )
    email = load_config(path)["alerts"]["email"]
    assert (email["smtp_user"], email["smtp_password"]) == ("u", "p")


def test_an_alert_that_keeps_its_secret_in_alerts_yaml_is_told_where_it_goes(tmp_path):
    path = _setup(tmp_path, monitors=NO_CREDENTIAL)
    (tmp_path / "alerts.yaml").write_text(
        "alerts:\n  push_alerts:\n    - name: Alert 1\n      type: discord\n      url: https://x.test/h\n"
    )
    with pytest.raises(ConfigError, match=r"belongs in credentials.d.*<label>.ini"):
        config_module.load_config(path)


def test_an_unused_file_is_a_warning_that_hides_its_label(tmp_path):
    from src import warning_log

    warning_log.install()
    warning_log.recent.clear()
    path = _setup(tmp_path, {"wiki-login.ini": LOGIN, "spare-one.ini": LOGIN})
    load_config(path)
    messages = [e["message"] for e in warning_log.recent.entries()]
    assert any(
        m.startswith(f"The credential '{warning_log.SEE_LOGS}' in credentials.d is not used")
        for m in messages
    )
    assert "spare" not in json.dumps(messages)
    warning_log.recent.clear()


def test_a_credentials_object_says_where_a_label_was_written():
    credentials = Credentials()
    credentials.add("A", {}, "credentials.d/A.ini", "credentials.d")
    assert credentials.where("a") == "credentials.d/A.ini"
    assert credentials.place("A") == "credentials.d"
    assert credentials.where("missing") == "credentials.ini [missing]"


# --- Limits and encodings --------------------------------------------------------------


def test_a_file_with_a_bom_loads_without_it_in_the_first_setting(tmp_path):
    path = _setup(tmp_path, {})
    (tmp_path / "credentials.d" / "wiki-login.ini").write_bytes(
        b"\xef\xbb\xbfusername = monitor\npassword = secret\n"
    )
    config = load_config(path)
    assert config["credentials"]["wiki-login"] == {
        "username": "monitor", "password": "secret",
    }


def test_credentials_ini_with_a_bom_loads(tmp_path):
    path = _setup(tmp_path, ini="")
    (tmp_path / "credentials.ini").write_bytes(
        b"\xef\xbb\xbf[wiki-login]\nusername = monitor\npassword = secret\n"
    )
    assert load_config(path)["credentials"]["wiki-login"]["username"] == "monitor"


def test_a_file_of_exactly_the_limit_loads_and_one_byte_more_does_not(tmp_path):
    limit = config_module.CREDENTIAL_MAX_BYTES
    path = _setup(tmp_path, {})
    target = tmp_path / "credentials.d" / "wiki-login.ini"
    head = "username = monitor\npassword = "
    target.write_text(head + "x" * (limit - len(head) - 1) + "\n")
    assert target.stat().st_size == limit
    assert load_config(path)["credentials"]["wiki-login"]["username"] == "monitor"

    target.write_text(head + "x" * (limit - len(head)) + "\n")
    assert target.stat().st_size == limit + 1
    with pytest.raises(ConfigError, match=r"credentials.d/wiki-login.ini is larger than 16 KB"):
        load_config(path)


def test_credentials_ini_over_the_limit_is_an_error(tmp_path):
    path = _setup(
        tmp_path,
        ini="[wiki-login]\nusername = a\npassword = " + "x" * 20000 + "\n",
    )
    with pytest.raises(ConfigError, match=r"credentials.ini is larger than 16 KB"):
        load_config(path)


def test_a_file_over_the_limit_is_refused_without_reading_all_of_it(
    tmp_path, monkeypatch,
):
    """A huge file is read only as far as the limit, so a mistake cannot stall the
    configuration."""
    import pathlib

    huge = tmp_path / "huge.ini"
    huge.write_bytes(b"x" * (config_module.CREDENTIAL_MAX_BYTES * 50))
    sizes = []
    real_open = pathlib.Path.open

    class Recording:
        def __init__(self, handle):
            self._handle = handle

        def read(self, size=-1):
            sizes.append(size)
            return self._handle.read(size)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()

    monkeypatch.setattr(
        pathlib.Path, "open",
        lambda self, *args, **kwargs: Recording(real_open(self, *args, **kwargs)),
    )

    with pytest.raises(ConfigError, match="larger than 16 KB"):
        config_module._read_credential_text(huge, "huge.ini")
    assert sizes == [config_module.CREDENTIAL_MAX_BYTES + 1]


def test_a_file_name_that_is_not_utf8_is_an_error_that_can_be_shown(tmp_path):
    path = _setup(tmp_path, {})
    bad = os.path.join(os.fsencode(str(tmp_path / "credentials.d")), b"\xff\xfe.ini")
    with open(bad, "wb") as handle:
        handle.write(LOGIN.encode())
    with pytest.raises(ConfigError, match="not valid UTF-8") as caught:
        load_config(path)
    # The message can be written out, which a name with stray bytes in it could not.
    str(caught.value).encode("utf-8")
    json.dumps({"error": str(caught.value)}, ensure_ascii=False).encode("utf-8")


def test_the_signature_does_not_open_a_named_pipe(tmp_path):
    import threading
    (tmp_path / "credentials.d").mkdir()
    os.mkfifo(tmp_path / "credentials.d" / "pipe.ini")
    result = []
    worker = threading.Thread(
        target=lambda: result.append(
            config_module._credentials_folder_signature(tmp_path)
        ),
        daemon=True,
    )
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "reading the signature waited on a named pipe"
    assert result == [(("pipe.ini", None),)]

    with pytest.raises(ConfigError, match="pipe.ini is not a file"):
        config_module._load_credentials_folder(tmp_path / "credentials.d")


def test_a_file_name_with_a_newline_is_shown_escaped_in_the_error(tmp_path):
    path = _setup(tmp_path, {})
    (tmp_path / "credentials.d" / "notes\nsecond line.txt").write_text("x\n")
    with pytest.raises(ConfigError, match="is not named <label>.ini") as caught:
        load_config(path)
    assert "\n" not in str(caught.value)
    assert "\\n" in str(caught.value)


@pytest.mark.parametrize("text", [
    "username = a\npassword = b\nc2VjcmV0dG9rZW4x==\n",
    "c2VjcmV0dG9rZW4x==\nc2VjcmV0dG9rZW4x==\n",
], ids=["one line", "twice"])
def test_a_secret_read_as_a_setting_name_is_not_shown(tmp_path, text):
    """A secret on a line of its own that has an = in it is read as a setting."""
    with pytest.raises(ConfigError) as err:
        load_config(_setup(tmp_path, {"wiki-login.ini": text}))
    assert "wiki-login.ini" in str(err.value)
    assert "c2vj" not in str(err.value).lower()


def test_a_misspelled_setting_is_named(tmp_path):
    text = "username = a\npasword = b\n"
    with pytest.raises(ConfigError, match=r"has the setting 'pasword'"):
        load_config(_setup(tmp_path, {"wiki-login.ini": text}))


@pytest.mark.skipif(os.getuid() == 0, reason="root can read every folder")
def test_a_folder_that_can_be_listed_but_not_entered_is_an_error(tmp_path):
    path = _setup(tmp_path, {"wiki-login.ini": "username = a\npassword = b\n"})
    folder = tmp_path / "credentials.d"
    folder.chmod(0o600)
    try:
        with pytest.raises(ConfigError, match=r"wiki-login.ini can't be read: Perm"):
            load_config(path)
    finally:
        folder.chmod(0o700)


# --- A url kept in a credential -------------------------------------------------------


def _secret_url_config(tmp_path, ini, extra=""):
    (tmp_path / "config.yaml").write_text("global:\n  check_interval_minutes: 1\n")
    (tmp_path / "monitors.yaml").write_text(
        'monitors:\n  - name: "m1"\n    type: http\n    credentials: "status"\n' + extra
    )
    (tmp_path / "credentials.d").mkdir(exist_ok=True)
    (tmp_path / "credentials.d" / "status.ini").write_text(ini)
    return str(tmp_path / "config.yaml")


def test_a_monitor_takes_its_url_from_its_credential(tmp_path):
    url = "https://status.example.test/check/x-token"
    config = load_config(_secret_url_config(tmp_path, f"url = {url}\n"))
    assert config["monitors"][0]["url"] == url
    assert config["secret_urls"] == {"m1"}


@pytest.mark.parametrize("ini, extra, error", [
    ("url = https://a.test/x-token\n", '    url: "https://a.test/"\n', "only one of"),
    ("url = a.test/x-token\n", "", "must start with"),
    ("url = https://u:x-token@a.test/\n", "", "their own username"),
    ("url = https://a.test/x-token#top\n", "", "fragment"),
    ("url = https://a.test/x-token\nusername = u\n", "", "missing password"),
])
def test_a_url_in_a_credential_is_checked(tmp_path, ini, extra, error):
    with pytest.raises(ConfigError, match=error) as raised:
        load_config(_secret_url_config(tmp_path, ini, extra))
    assert "x-token" not in str(raised.value)


def test_a_url_in_a_credential_over_plain_http_is_warned_about(tmp_path, caplog):
    path = _secret_url_config(tmp_path, "url = http://a.test/x-token\n")
    config = load_config(path)
    assert "config:plain:m1" in config["warning_topics"]
    said = [r.getMessage() for r in caplog.records if "plain http://" in r.getMessage()]
    assert len(said) == 1
    assert "x-token" not in caplog.text


def test_a_url_with_an_at_in_its_query_and_no_path_is_accepted(tmp_path):
    ini = "url = https://a.test?email=me@example.com\n"
    config = load_config(_secret_url_config(tmp_path, ini))
    assert config["secret_urls"] == {"m1"}


@pytest.mark.parametrize("ini, label, error", [
    ("ulr = https://a.test/x-token\n", "status", "setting 'ulr'"),
    ("url = https://a.test/x-token\n", "stauts", "not a credential"),
    ("url = https://a.test\\x-token\n", "status", "is not valid"),
])
def test_a_mistake_in_a_secret_url_credential_is_named(tmp_path, ini, label, error):
    path = _secret_url_config(tmp_path, ini)
    monitors = tmp_path / "monitors.yaml"
    monitors.write_text(monitors.read_text().replace('"status"', f'"{label}"'))
    with pytest.raises(ConfigError, match=error) as raised:
        load_config(path)
    assert "x-token" not in str(raised.value)
