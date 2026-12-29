# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_log_safety.py - scrub() replaces the secrets that were sent to a push alert
service, in what the service answered.
"""

import base64

import pytest

from src.log_safety import (
    HIDDEN_TEXT,
    mask_address,
    mask_url,
    mask_urls,
    scrub,
    scrubbed_email_error,
    scrubbed_error,
)

_URL = "https://discord.com/api/webhooks/123456789/token-abc-123"


def test_the_marker_is_hidden_in_brackets():
    assert HIDDEN_TEXT == "[hidden]"


def test_a_url_is_replaced_whole():
    assert scrub(f"bad request to {_URL}", {"url": _URL}) == "bad request to [hidden]"


def test_the_path_of_a_url_is_replaced():
    answer = "Cannot POST /api/webhooks/123456789/token-abc-123"
    assert scrub(answer, {"url": _URL}) == "Cannot POST [hidden]"


def test_a_part_of_the_path_is_replaced_on_its_own():
    assert scrub("unknown webhook token-abc-123", {"url": _URL}) == (
        "unknown webhook [hidden]"
    )


def test_a_query_value_is_replaced():
    channel = {"url": "https://ntfy.example.com/alerts?auth=s3cret"}
    assert "s3cret" not in scrub("denied s3cret", channel)


def test_each_setting_that_carries_a_secret_is_replaced():
    channel = {
        "bot_token": "123456:abc-DEF", "api_key": "k-12345", "username": "robert",
        "password": "hunter2-pass", "token": "my-ntfy-token",
    }
    answer = "123456:abc-DEF k-12345 robert hunter2-pass my-ntfy-token"
    assert scrub(answer, channel) == " ".join([HIDDEN_TEXT] * 5)


def test_a_value_that_was_percent_encoded_is_replaced():
    assert scrub("key=a%20b%2Fc", {"api_key": "a b/c"}) == "key=[hidden]"


def test_a_secret_in_a_built_url_is_replaced():
    url = "https://api.telegram.org/bot123456:abc-DEF/sendMessage"
    assert "123456:abc-DEF" not in scrub(f"not found: {url}", {}, url)


def test_text_without_a_secret_is_unchanged():
    assert scrub("Unauthorized", {"url": _URL}) == "Unauthorized"


def test_an_empty_setting_does_not_replace_anything():
    assert scrub("Unauthorized", {"username": "", "url": None}) == "Unauthorized"


def test_a_secret_that_a_service_escaped_as_json_is_replaced():
    channel = {"password": 'p"w\\é/x'}
    for escaped in ('p\\"w\\\\\\u00e9\\/x', 'p\\"w\\\\é\\/x', 'p\\"w\\\\é/x'):
        assert scrub(f'{{"error":"bad {escaped}"}}', channel) == (
            '{"error":"bad [hidden]"}'
        )


def test_a_short_part_of_a_url_is_not_replaced():
    assert scrub("Unauthorized to use v1 or a", {"url": "https://host/v1/a"}) == (
        "Unauthorized to use v1 or a"
    )


def test_a_replacement_is_not_searched_again():
    channel = {"password": "den", "token": "secret-token-123"}
    assert scrub("secret-token-123 den", channel) == "[hidden] [hidden]"


def test_scrub_hides_the_login_in_a_url():
    channel = {"url": "https://robot:p%40ssword@hooks.example.com/x"}
    shown = scrub("no such user robot, password p@ssword", channel)
    assert "robot" not in shown and "p@ssword" not in shown


def test_mask_url_hides_everything_after_the_question_mark():
    assert mask_url("https://a.test/p?token=abc&page=2") == (
        "https://a.test/p?[hidden]"
    )
    assert mask_url("https://a.test/p?abc123") == "https://a.test/p?[hidden]"
    assert mask_url("https://a.test/p#abc") == "https://a.test/p#[hidden]"
    assert mask_url("https://a.test/p") == "https://a.test/p"
    assert mask_url("https://u:p@a.test/x@y") == "https://[hidden]@a.test/x@y"
    for token in ("dG9rZW4=", "dG9rZW4==", "empty="):
        assert mask_url(f"https://a.test/p?{token}") == "https://a.test/p?[hidden]"
    assert mask_urls("failed for 'https://a.test/?k=v' today") == (
        "failed for 'https://a.test/?[hidden]' today"
    )


@pytest.mark.parametrize("text, expected", [
    ("https://h/x?token=ab'cd", "https://h/x?[hidden]"),
    ("url 'https://h/x?token=ab': no", "url 'https://h/x?[hidden]': no"),
])
def test_a_quote_inside_a_url_does_not_end_it(text, expected):
    assert mask_urls(text) == expected


@pytest.mark.parametrize("url, shown", [
    ("https://a.test", "https://a.test"),
    ("https://a.test/", "https://a.test/"),
    ("https://a.test:8443/check/abc123", "https://a.test:8443/[hidden]"),
    ("https://a.test/?k=v", "https://a.test/[hidden]"),
    ("https://a.test?k=v", "https://a.test/[hidden]"),
    ("https://u:p@a.test/x", "https://[hidden]@a.test/[hidden]"),
])
def test_mask_address_keeps_only_the_scheme_and_host(url, shown):
    assert mask_address(url) == shown


@pytest.mark.parametrize("channel", [
    {"url": "https://ntfy.test/t", "username": "robot", "password": "hunter22"},
    {"url": "https://robot:hunter22@ntfy.test/t"},
])
def test_a_login_repeated_as_a_basic_header_is_hidden(channel):
    header = "Basic " + base64.b64encode(b"robot:hunter22").decode()
    shown = scrub(f"Authorization: {header}", channel)
    assert shown == f"Authorization: Basic {HIDDEN_TEXT}"


@pytest.mark.parametrize("secret", ["SEC'RETabc", "ab\\SECRETcd"])
def test_a_secret_in_a_request_written_as_bytes_is_hidden(secret):
    channel = {"url": f"https://h.test/hook/{secret}"}
    text = f"illegal status line: {bytearray(f'POST /hook/{secret} HTTP/1.1', 'ascii')!r}"
    assert "SEC" not in scrub(text, channel)


def test_a_login_the_mail_server_repeats_is_hidden():
    cfg = {"smtp_user": "robot", "smtp_password": "hunter22"}
    sent = base64.b64encode(b"\0robot\0hunter22").decode()
    shown = scrubbed_email_error(RuntimeError(f"500 AUTH PLAIN {sent}"), cfg)
    assert shown == f"500 AUTH PLAIN {HIDDEN_TEXT}"
    error = RuntimeError("refused robot")
    assert scrubbed_email_error(error, cfg) is error


def test_an_error_with_no_text_is_logged_by_its_type():
    assert scrubbed_error(TimeoutError(), {}) == "TimeoutError"
    assert scrubbed_email_error(TimeoutError(), {}) == "TimeoutError"


def test_a_password_written_as_python_writes_it_is_hidden():
    password = 'pa\'ss"w\\x'
    error = RuntimeError((535, f"bad {password}"))
    cfg = {"smtp_user": "robot", "smtp_password": password}
    assert "ss" not in scrubbed_email_error(error, cfg).split("bad ")[1]
