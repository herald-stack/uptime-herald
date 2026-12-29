# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_warnings.py - /api/warnings shows the latest warnings and errors, and nothing
that could be secret.

The endpoint has no login, like the rest of the Status API. These tests cover what the
list keeps and drops, and that no secret reaches it from the places that write one.
"""

import ast
import json
import logging
import time
from pathlib import Path
from unittest.mock import patch

import aiomysql
import asyncpg
import httpx
import pymysql
import pytest
from fastapi.testclient import TestClient

from src import config as config_module
from src import alerts, db_mariadb, db_postgres, main, warning_log
from src.alerts import log_push_refused, send_push_alert
from src.config import ConfigError, load_config
from src.log_safety import hidden
from src.main import app
from tests.test_alerts import _SECRET_CHANNELS
from tests.test_config import _GOOD_CREDENTIAL, _credentials_config

client = TestClient(app)


@pytest.fixture(autouse=True)
def _empty_list():
    warning_log.recent.clear()
    yield
    warning_log.recent.clear()


@pytest.fixture
def unit():
    """A handler of its own, on a logger of its own, so a test can fill it freely."""
    handler = warning_log.WarningLog(limit=3)
    logger = logging.getLogger("src.unit_test")
    logger.addHandler(handler)
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    yield logger, handler
    logger.removeHandler(handler)


def _answer() -> dict:
    return client.get("/api/warnings").json()


# --- What the list keeps --------------------------------------------------------------


def test_it_keeps_warnings_and_errors_and_not_information(unit):
    logger, handler = unit
    logger.info("information")
    logger.warning("a warning")
    logger.error("an error")
    assert [(e["level"], e["message"]) for e in handler.entries()] == [
        ("ERROR", "an error"),
        ("WARNING", "a warning"),
    ]


def test_a_message_logged_again_is_one_entry_with_a_count(unit):
    logger, handler = unit
    for _ in range(3):
        logger.warning("Monitor '%s' is slow", "Website")
    (entry,) = handler.entries()
    assert entry["message"] == "Monitor 'Website' is slow"
    assert entry["count"] == 3
    assert entry["first"] <= entry["last"]


def test_the_entry_logged_most_recently_comes_first(unit):
    logger, handler = unit
    logger.warning("one")
    logger.warning("two")
    logger.warning("one")
    assert [e["message"] for e in handler.entries()] == ["one", "two"]


def test_a_full_list_drops_the_entry_logged_least_recently(unit):
    logger, handler = unit
    for name in ("a", "b", "c", "d"):
        logger.warning(name)
    assert [e["message"] for e in handler.entries()] == ["d", "c", "b"]
    logger.warning("b")
    logger.warning("e")
    assert [e["message"] for e in handler.entries()] == ["e", "b", "d"]


def test_the_limit_is_500():
    assert warning_log.LIMIT == 500
    assert warning_log.recent.limit == 500


def test_another_librarys_messages_are_not_kept():
    logging.getLogger("uvicorn.error").warning("from another library")
    logging.getLogger("httpx").warning("from another library")
    assert _answer()["warnings"] == []


def test_a_very_long_message_is_cut(unit):
    logger, handler = unit
    logger.warning("x" * (warning_log.MAX_MESSAGE_LENGTH + 1))
    (entry,) = handler.entries()
    assert len(entry["message"]) == warning_log.MAX_MESSAGE_LENGTH
    assert entry["message"].endswith("\u2026")


# --- What the list leaves out ---------------------------------------------------------


def test_a_hidden_value_is_not_kept_but_is_logged(unit, caplog):
    logger, handler = unit
    with caplog.at_level(logging.WARNING, logger="src.unit_test"):
        logger.warning("Refused %s: %s", 401, hidden("secret-body"))
    (entry,) = handler.entries()
    assert entry["message"] == "Refused 401: [hidden, see the container logs]"
    assert "secret-body" not in json.dumps(entry)


def test_an_exceptions_text_is_not_kept(unit):
    logger, handler = unit
    logger.error("Failed for '%s': %s", "Website", RuntimeError("host db.internal"))
    (entry,) = handler.entries()
    assert entry["message"] == "Failed for 'Website': [hidden, see the container logs]"


def test_a_configuration_errors_text_is_kept_because_api_info_shows_it(unit):
    logger, handler = unit
    logger.warning("Failed to reload: %s", ConfigError("alerts.yaml is wrong"))
    (entry,) = handler.entries()
    assert entry["message"] == "Failed to reload: alerts.yaml is wrong"


def test_a_traceback_is_not_kept(unit):
    logger, handler = unit
    try:
        raise RuntimeError("password=hunter2")
    except RuntimeError:
        logger.critical("The loop crashed", exc_info=True)
    (entry,) = handler.entries()
    assert entry["message"] == "The loop crashed"
    assert "hunter2" not in json.dumps(entry)
    assert set(entry) == {"level", "message", "count", "first", "last"}


def test_a_message_that_does_not_match_its_values_is_kept_as_its_fixed_text(unit):
    logger, handler = unit
    record = logging.LogRecord(
        "src.unit_test", logging.WARNING, __file__, 1,
        "Two values: %s %s", ("one",), None,
    )
    handler.handle(record)
    (entry,) = handler.entries()
    assert entry["message"] == "Two values: %s %s"


# --- The endpoint ---------------------------------------------------------------------


def test_the_endpoint_answers_with_the_list():
    logging.getLogger("src.dashboard").warning("seen through the API")
    data = _answer()
    assert set(data) == {"since", "limit", "warnings"}
    assert data["limit"] == 500
    assert data["warnings"][0]["message"] == "seen through the API"
    assert data["warnings"][0]["level"] == "WARNING"
    assert data["warnings"][0]["count"] == 1


def test_the_endpoint_answers_200_when_the_configuration_does_not_load():
    with patch("src.dashboard.load_config", side_effect=ConfigError("broken")):
        response = client.get("/api/warnings")
    assert response.status_code == 200


def test_the_list_is_empty_when_nothing_was_logged():
    assert _answer()["warnings"] == []


# --- No secret reaches the list -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_SECRET_CHANNELS))
async def test_no_push_alert_type_puts_a_secret_in_the_list(name):
    """Whether the channel accepts the message, refuses it with an answer that holds
    the secret, or cannot be reached."""
    channel, secrets = _SECRET_CHANNELS[name]
    real_client = httpx.AsyncClient
    echo = " ".join(secrets)

    def unreachable(request):
        raise httpx.ConnectError(f"refused {echo}", request=request)

    handlers = {
        "accepted": lambda request: httpx.Response(200, text="Message queued"),
        "refused": lambda request: httpx.Response(401, text=f"bad credentials {echo}"),
        "unreachable": unreachable,
    }
    for outcome, handler in handlers.items():
        transport = httpx.MockTransport(handler)

        def make_client(*args, transport=transport, **kwargs):
            return real_client(*args, transport=transport, **kwargs)

        warning_log.recent.clear()
        with patch("src.alerts.httpx.AsyncClient", make_client):
            await send_push_alert(
                channel=channel,
                monitor_name="test-monitor",
                status="down",
                error="Connection refused",
                response_ms=1500.0,
                config={"global": {"language": "en"}},
            )
        text = json.dumps(_answer())
        for secret in secrets:
            assert secret not in text, f"{secret} was listed ({outcome})"
        if outcome != "accepted":
            assert _answer()["warnings"], f"nothing was listed ({outcome})"
        if outcome == "refused":
            assert "status code 401" in text, "the refusal is listed"
            assert "bad credentials" not in text, "the service's answer is listed"


def test_an_unused_credentials_label_is_not_listed(tmp_path):
    ini = _GOOD_CREDENTIAL + "[spare-label]\nusername = spare-user\npassword = pw\n"
    path = _credentials_config(tmp_path, ini)
    config_module._UNUSED_CREDENTIAL_WARNED.clear()
    load_config(path)
    config_module._UNUSED_CREDENTIAL_WARNED.clear()
    (entry,) = [
        e for e in _answer()["warnings"] if "is not used by any monitor" in e["message"]
    ]
    assert entry["message"].startswith("The credential '[hidden, see the container logs]' in ")
    assert "spare" not in json.dumps(_answer())


def test_no_log_call_passes_an_answer_body_without_hiding_it():
    """A service's answer can hold anything, so a response's body is not passed to a
    log call as it is."""
    offenders = []
    for path in sorted(Path("src").glob("**/*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("warning", "error", "critical", "exception")
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logger"
            ):
                continue
            for arg in node.args:
                inner = arg.value if isinstance(arg, ast.Subscript) else arg
                if isinstance(inner, ast.Attribute) and inner.attr in (
                    "text",
                    "content",
                ):
                    offenders.append(f"{path}:{node.lineno}")
    assert not offenders, "do not log a response body as it is: " + ", ".join(offenders)


def _log_calls():
    """Every call of logger.warning, error, critical, or exception in src/, with its
    file and line."""
    for path in sorted(Path("src").glob("**/*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("warning", "error", "critical", "exception")
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logger"
            ):
                yield path, node


def test_the_scan_of_log_calls_finds_the_calls_it_checks():
    """If the scan found nothing, the guards below would pass without checking."""
    assert len(list(_log_calls())) > 40


def test_every_log_message_is_a_fixed_text_with_its_values_passed_separately():
    """/api/warnings can only leave a value out of a log message when the value is
    passed separately. A message built in advance, as an f-string, a
    format() call, a % operation, or a variable, puts its values inside the text,
    where nothing can hide them."""
    offenders = []
    for path, node in _log_calls():
        first = node.args[0] if node.args else None
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            offenders.append(f"{path}:{node.lineno} {ast.unparse(node)[:70]}")
    assert not offenders, (
        "pass the values as arguments, with hidden() on any that could be a secret: "
        + "; ".join(offenders)
    )


def test_the_guard_on_log_messages_catches_a_message_built_in_advance(tmp_path):
    """The check above must fail on each way of building a message in advance."""
    for line in (
        'logger.warning(f"sent {value}")',
        'logger.warning("sent {}".format(value))',
        'logger.warning("sent %s" % value)',
        "logger.warning(message)",
    ):
        call = ast.parse(line).body[0].value
        first = call.args[0]
        assert not (isinstance(first, ast.Constant) and isinstance(first.value, str))


# --- A push alert failure is one entry for each alert ----------------------------------


def _log_failure(logger, alert, status):
    logger.warning(
        "Push alert '%s' returned %s", alert, status, extra={"topic": "push:" + alert},
    )


def test_only_the_latest_failure_of_an_alert_is_kept(unit):
    logger, handler = unit
    _log_failure(logger, "Team Discord", 401)
    _log_failure(logger, "Team Discord", 404)
    (entry,) = handler.entries()
    assert entry["message"] == "Push alert 'Team Discord' returned 404"
    assert entry["count"] == 1


def test_the_same_failure_of_an_alert_is_counted(unit):
    logger, handler = unit
    _log_failure(logger, "Team Discord", 401)
    _log_failure(logger, "Team Discord", 401)
    (entry,) = handler.entries()
    assert entry["count"] == 2


def test_two_alerts_have_an_entry_each(unit):
    logger, handler = unit
    _log_failure(logger, "Team Discord", 401)
    _log_failure(logger, "Ops Slack", 401)
    assert len(handler.entries()) == 2


def test_a_send_that_succeeds_removes_the_failure_of_that_alert_only(unit):
    logger, handler = unit
    _log_failure(logger, "Team Discord", 401)
    _log_failure(logger, "Ops Slack", 401)
    handler.resolve("push:Team Discord")
    (entry,) = handler.entries()
    assert "Ops Slack" in entry["message"]


def test_an_alert_that_is_no_longer_configured_is_removed(unit):
    logger, handler = unit
    _log_failure(logger, "Team Discord", 401)
    _log_failure(logger, "Ops Slack", 401)
    logger.warning("No alert is involved")
    handler.keep("push:", {"push:Ops Slack"})
    messages = [e["message"] for e in handler.entries()]
    assert len(messages) == 2
    assert not any("Team Discord" in m for m in messages)


def test_the_endpoint_does_not_show_which_entries_belong_to_an_alert():
    logging.getLogger("src.alerts").warning(
        "Push alert '%s' returned %s", "Team Discord", 401, extra={"topic": "push:Team Discord"},
    )
    (entry,) = _answer()["warnings"]
    assert set(entry) == {"level", "message", "count", "first", "last"}


@pytest.mark.asyncio
async def test_a_refused_alert_names_itself_and_a_later_success_clears_it():
    channel = {
        "name": "Team Discord", "type": "discord",
        "url": "https://discord.com/api/webhooks/123456789/token-abc-123",
    }
    answers = iter([
        httpx.Response(
            401, text="Cannot POST /api/webhooks/123456789/token-abc-123: Unauthorized",
        ),
        httpx.Response(204),
    ])
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: next(answers))

    def make_client(*args, **kwargs):
        return real_client(*args, transport=transport, **kwargs)

    send = {
        "monitor_name": "m", "status": "down", "error": "x", "response_ms": 1.0,
        "config": {"global": {"language": "en"}},
    }
    with patch("src.alerts.httpx.AsyncClient", make_client):
        assert await send_push_alert(channel=channel, **send) is False
        (entry,) = _answer()["warnings"]
        assert entry["message"] == (
            "Push alert 'Team Discord' (discord) was refused with status code 401. "
            "The error message from the service is available in the Uptime Herald "
            "container logs."
        )
        assert "token-abc-123" not in json.dumps(_answer())
        assert await send_push_alert(channel=channel, **send) is True
    assert _answer()["warnings"] == []


@pytest.mark.asyncio
async def test_a_disabled_alert_is_removed_when_the_configuration_is_read_again():
    from src import main

    logging.getLogger("src.alerts").warning(
        "Push alert '%s' returned %s", "Team Discord", 401, extra={"topic": "push:Team Discord"},
    )
    logging.getLogger("src.alerts").warning(
        "Push alert '%s' returned %s", "Ops Slack", 401, extra={"topic": "push:Ops Slack"},
    )
    new_config = {"alerts": {"push_alerts": [
        {"name": "Team Discord", "enabled": False},
        {"name": "Ops Slack"},
    ]}}

    async def no_notice(*args):
        return None

    with patch("src.main.load_config", return_value=new_config), patch(
        "src.main._notice_config_reload", no_notice,
    ):
        await main._reload_config({})
    (entry,) = _answer()["warnings"]
    assert "Ops Slack" in entry["message"]


def _log(handler, message, topic=None, when=None):
    record = logging.LogRecord("src.x", logging.WARNING, "", 0, message, (), None)
    if topic is not None:
        record.topic = topic
    if when is not None:
        record.created = when
    handler.handle(record)


def _messages(handler):
    return [e["message"] for e in handler.entries()]


def test_an_entry_with_a_topic_stays_until_it_is_resolved():
    handler = warning_log.WarningLog()
    _log(handler, "cleanup failed", topic="cleanup", when=0)
    assert _messages(handler) == ["cleanup failed"]
    handler.resolve("cleanup")
    assert _messages(handler) == []


def test_an_entry_with_no_topic_is_removed_after_24_hours():
    handler = warning_log.WarningLog()
    _log(handler, "old", when=time.time() - 25 * 3600)
    _log(handler, "new")
    assert _messages(handler) == ["new"]


def test_keep_removes_the_topics_that_are_gone():
    handler = warning_log.WarningLog()
    _log(handler, "a", topic="task:a")
    _log(handler, "b", topic="task:b")
    _log(handler, "c", topic="notice")
    handler.keep("task:", {"task:b"})
    assert _messages(handler) == ["c", "b"]


def test_drop_stale_keeps_what_was_logged_again_and_matches_a_topic_exactly():
    handler = warning_log.WarningLog()
    _log(handler, "port 2", topic="check:tcp:h:2")
    _log(handler, "port 22", topic="check:tcp:h:22")
    mark = handler.mark()
    handler.drop_stale("check:tcp:h:2", mark)
    assert _messages(handler) == ["port 22"]
    mark = handler.mark()
    _log(handler, "port 22", topic="check:tcp:h:22")
    handler.drop_stale("check:tcp:h:22", mark)
    assert _messages(handler) == ["port 22"]


def test_a_configuration_warning_goes_when_the_configuration_no_longer_has_it():
    recent = warning_log.recent
    _log(recent, "reload failed", topic="reload")
    _log(recent, "unused", topic="config:unused:spare")
    _log(recent, "removed monitor", topic="task:gone")
    _log(recent, "bad window", topic="reread:maintenance")
    main._resolve_warnings({}, {"monitors": [], "alerts": {}})
    assert _messages(recent) == []


# --------------------------------------------------------------------------------------
async def _refused(connect) -> BaseException:
    try:
        await connect(host="127.0.0.1", port=1, user="u", password="p")
    except Exception as e:
        return e
    raise AssertionError("something is listening on port 1")


@pytest.mark.asyncio
async def test_each_database_recognizes_a_refused_connection():
    mariadb = await _refused(aiomysql.connect)
    postgres = await _refused(asyncpg.connect)
    assert db_mariadb.is_database_outage(mariadb)
    assert db_postgres.is_database_outage(postgres)


def test_a_refused_mail_server_is_not_a_database_outage():
    for backend in (db_mariadb, db_postgres):
        assert not backend.is_database_outage(ConnectionRefusedError())


def test_a_database_outage_is_one_entry():
    log = warning_log.WarningLog()
    log.database_down = lambda error: isinstance(error, KeyError)
    logger = logging.getLogger("src.outage_test")
    logger.addHandler(log)
    try:
        for name in ("A", "B", "C"):
            logger.error("Check failed for '%s': %s", name, KeyError("down"),
                         extra={"topic": f"task:{name}"})
        logger.error("Something else: %s", ValueError("x"))
        assert [e["count"] for e in log.entries()] == [1, 3]
        assert log.entries()[1]["message"] == warning_log.DATABASE_MESSAGE
        log.resolve(warning_log.DATABASE_TOPIC)
        assert len(log.entries()) == 1
    finally:
        logger.removeHandler(log)


@pytest.mark.asyncio
@pytest.mark.parametrize("answers, left", [(True, 0), (False, 1)])
async def test_the_database_entry_ends_once_the_database_answers(
    monkeypatch, answers, left
):
    async def names():
        if not answers:
            raise ConnectionRefusedError
        return []

    monkeypatch.setattr(main.db, "get_all_monitor_names", names)
    log = warning_log.recent
    log.clear()
    monkeypatch.setattr(log, "database_down", lambda error: True)
    logging.getLogger("src.main").error("Failed: %s", OSError())

    monkeypatch.setattr(main, "_database_seen", None)
    monkeypatch.setattr(main, "_DATABASE_QUIET_SECONDS", 0)
    await main._end_database_warning(checking=False)
    assert len(log.entries()) == 1  # not on the first look
    await main._end_database_warning(checking=False)

    assert len(log.entries()) == left
    log.clear()


def test_messages_that_read_the_same_are_listed_once():
    log = warning_log.WarningLog()
    logger = logging.getLogger("src.same_test")
    logger.addHandler(log)
    try:
        for label in ("a", "b"):
            logger.warning("A credential is not used: %s", "x",
                           extra={"topic": f"config:unused:{label}"})
        assert [e["count"] for e in log.entries()] == [2]
        log.resolve("config:unused:a")
        assert [e["count"] for e in log.entries()] == [1]
    finally:
        logger.removeHandler(log)


@pytest.mark.asyncio
async def test_the_database_entry_stays_while_errors_keep_coming(monkeypatch):
    async def names():
        return []

    monkeypatch.setattr(main.db, "get_all_monitor_names", names)
    monkeypatch.setattr(main, "_database_seen", None)
    monkeypatch.setattr(main, "_DATABASE_QUIET_SECONDS", 0)
    log = warning_log.recent
    log.clear()
    monkeypatch.setattr(log, "database_down", lambda error: True)
    for _ in range(3):
        logging.getLogger("src.main").error("Failed: %s", OSError())
        await main._end_database_warning(checking=False)

    assert len(log.entries()) == 1
    log.clear()


def test_an_alert_no_channel_accepted_is_logged_and_not_listed(caplog):
    log = warning_log.recent
    log.clear()
    with caplog.at_level("DEBUG"):
        alerts._report_delivery("Web", [False], False, recovered=False)
        alerts._report_delivery("Web", [False], False, recovered=True)

    assert log.entries() == []
    assert "will retry" in caplog.text and "not sent again" in caplog.text
    # Neither a warning nor listed: each channel's own warning says why.
    assert [r for r in caplog.records if r.levelname != "DEBUG"] == []


def _said(handler, logger):
    """The lines a console handler with the filter writes."""
    written = []

    class Console(logging.Handler):
        def emit(self, record):
            written.append(record.getMessage())

    console = Console()
    console.addFilter(handler.say)
    logger.addHandler(console)
    return written, console


def test_a_broken_push_alert_is_written_once_until_it_works(unit, caplog):
    logger, handler = unit
    written, console = _said(handler, logger)
    text = "Push alert '%s' (%s) could not be sent for '%s': %s"
    topic = {"topic": "push:team"}
    for monitor in ("One", "Two", "Three"):
        logger.error(text, "Team", "slack", monitor, OSError("down"), extra=topic)
    assert written == ["Push alert 'Team' (slack) could not be sent for 'One': down"]
    assert handler.entries()[0]["count"] == 1  # the list keeps only the latest
    # Another cause is another line.
    logger.error(text, "Team", "slack", "One", TimeoutError("slow"), extra=topic)
    assert len(written) == 2
    with caplog.at_level("INFO", logger="src.warning_log"):
        handler.resolve("push:team")
    assert caplog.text.count("This warning no longer applies: Push alert") == 1
    logger.error(text, "Team", "slack", "Two", OSError("down"), extra=topic)
    assert len(written) == 3
    logger.removeHandler(console)


def test_a_database_outage_is_written_once(unit, caplog):
    logger, handler = unit
    handler.database_down = lambda error: isinstance(error, ConnectionError)
    written, console = _said(handler, logger)
    with caplog.at_level("INFO", logger="src.warning_log"):
        for monitor in ("One", "Two", "Three"):
            logger.error(
                "Monitor check task failed for '%s': %s",
                monitor, ConnectionError("refused"),
            )
        handler.drop_stale(warning_log.DATABASE_TOPIC, handler.mark())
    assert written == []
    lines = [r.getMessage() for r in caplog.records if r.name == "src.warning_log"]
    assert len(lines) == 2
    assert lines[0].startswith("The database can't be reached") and "refused" in lines[0]
    assert lines[1].startswith("This warning no longer applies: The database")
    logger.removeHandler(console)


@pytest.mark.parametrize("code", [1045, 1049, 1290])
def test_a_refusing_mariadb_is_a_database_outage(code):
    assert db_mariadb.is_database_outage(pymysql.err.OperationalError(code, "x"))


@pytest.mark.parametrize("error", [
    asyncpg.exceptions.InvalidPasswordError,
    asyncpg.exceptions.InvalidCatalogNameError,
    asyncpg.exceptions.ReadOnlySQLTransactionError,
])
def test_a_refusing_postgresql_is_a_database_outage(error):
    assert db_postgres.is_database_outage(error("x"))


@pytest.mark.asyncio
async def test_the_database_entry_waits_for_a_check_to_be_saved(monkeypatch):
    async def names():
        return []

    monkeypatch.setattr(main.db, "get_all_monitor_names", names)
    monkeypatch.setattr(main, "_database_seen", None)
    monkeypatch.setattr(main, "_saved_mark", 0)
    monkeypatch.setattr(main, "_DATABASE_QUIET_SECONDS", 0)
    log = warning_log.recent
    log.clear()
    monkeypatch.setattr(log, "database_down", lambda error: True)
    logging.getLogger("src.main").error("Failed: %s", OSError())
    for _ in range(3):
        await main._end_database_warning(checking=True)
    assert len(log.entries()) == 1  # it answers, but nothing has been saved

    main._note_saved()
    await main._end_database_warning(checking=True)

    assert log.entries() == []


def test_an_earlier_cause_that_returns_is_written_again(unit):
    logger, handler = unit
    written, console = _said(handler, logger)
    text = "Push alert '%s' returned %s"
    topic = {"topic": "push:team"}
    for status in (500, 500, 401, 500):
        logger.error(text, "Team", status, extra=topic)
    assert [line[-3:] for line in written] == ["500", "401", "500"]
    logger.removeHandler(console)


def test_a_database_outage_with_a_new_cause_is_written_again(unit, caplog):
    logger, handler = unit
    handler.database_down = lambda error: isinstance(error, OSError)
    written, console = _said(handler, logger)
    with caplog.at_level("INFO", logger="src.warning_log"):
        for error in (OSError(111, "a"), OSError(28, "b"), OSError(111, "c")):
            logger.error("Task failed: %s", error)
    lines = [r for r in caplog.records if r.name == "src.warning_log"]
    assert len(lines) == 2
    logger.removeHandler(console)


def test_a_changed_answer_with_the_same_status_is_written_again(unit):
    logger, handler = unit
    written, console = _said(handler, logger)
    for answer in ("no_service", "no_service", "invalid_token"):
        logger.warning(
            "Push alert returned %s: %s", 404, answer,
            extra={"topic": "push:team", "answer": answer},
        )
    assert [line.split()[-1] for line in written] == ["no_service", "invalid_token"]
    logger.removeHandler(console)


@pytest.mark.parametrize("first, second, again", [
    ("retry_after 1.5 id d9443c01a7336", "retry_after 7.25 id a81bc2f90ee12", False),
    ("550 5.7.8 rejected", "535 5.7.8 rejected", True),
    ("invalid_token", "channel_not_found", True),
    ("Too Many Requests: retry after 312", "Too Many Requests: retry after 305", False),
    ('{"retry_after": 0.529}', '{"retry_after": 1.042}', False),
])
def test_an_answer_is_written_again_only_when_it_means_something_else(
    first, second, again
):
    log = warning_log.WarningLog()
    records = [
        logging.makeLogRecord({
            "name": "src.alerts", "levelno": logging.WARNING, "msg": "refused",
            "topic": "push:x", "answer": answer,
        })
        for answer in (first, second)
    ]
    assert [log.say(record) for record in records] == [True, again]


def test_a_failed_notice_stays_listed_when_an_alert_fails_after_it():
    warning_log.recent.clear()
    logger = logging.getLogger("src.alerts")
    logger.warning("notice refused", extra={"topic": "push:x"})
    logger.warning("alert refused", extra={"topic": "push:x", "tell": ("t", {})})
    assert {e["message"] for e in warning_log.recent.entries()} == {
        "notice refused", "alert refused",
    }


def test_a_long_answer_that_repeats_a_url_leaves_no_piece_of_it(caplog):
    url = "https://discord.test/api/webhooks/123456789012345678/" + "tOkEn" * 9
    channel = {"name": "Team", "type": "discord", "url": url}
    with caplog.at_level("WARNING", logger="src.alerts"):
        log_push_refused(channel, 400, f"{url} " * 100, url)
    shown = caplog.records[-1].args[-1]
    assert set(shown.split()) == {"[hidden]"}


def test_a_failed_notice_that_reads_like_the_alert_is_kept_apart(unit):
    logger, handler = unit
    text = "Push alert '%s' returned %s"
    topic = "push:team"
    logger.warning(text, "Team", 401, extra={"topic": topic, "tell": ("t", {})})
    logger.warning(text, "Team", 401, extra={"topic": topic})
    logger.warning(text, "Team", 500, extra={"topic": topic, "tell": ("t", {})})
    assert sorted(e["message"][-3:] for e in handler.entries()) == ["401", "500"]


def test_an_error_that_sends_the_request_back_does_not_log_the_url(caplog):
    channel = {"name": "Team", "type": "slack", "url": "https://s.test/SECRETtok"}
    with caplog.at_level("ERROR", logger="src.alerts"):
        alerts.log_push_failed(channel, "Shop", ValueError("POST /SECRETtok HTTP/1.1"))
    assert "SECRET" not in caplog.text and "[hidden]" in caplog.text


@pytest.mark.parametrize("written", [
    {"password": "SECRET"}, ["SECRET"], "https://x.test/SECRET",
])
def test_a_secret_written_as_credentials_is_not_repeated(tmp_path, written):
    monitors = json.dumps({"monitors": [{
        "name": "m", "type": "http", "url": "https://x.test", "credentials": written,
    }]})
    with pytest.raises(ConfigError) as raised:
        load_config(_credentials_config(tmp_path, _GOOD_CREDENTIAL, monitors))
    assert "SECRET" not in str(raised.value)
