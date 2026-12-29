# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
warning_log.py - Keeps the warnings and errors that are active, for /api/warnings.

A warning is written to the container logs and nowhere else, and a person or an agent
without access to Docker cannot read the container logs. This handler keeps a copy of
each message in memory. A record can give its own `public` text to be listed, such as a
refused push alert does. Otherwise the message is kept as it would be written to the
logs except for the values that could be secret:

  * an exception's text is never kept, unless it is a ConfigError, whose text
    /api/info already shows;
  * a value marked with log_safety.hidden() is never kept;
  * a traceback is never kept.

The first two are replaced by SEE_LOGS, and a traceback is left out. The same message
logged again, such as a check that fails every minute, is one entry with a count. The
list holds at most LIMIT entries. When it is full, the entry that was logged least
recently is dropped.
It is cleared when the container restarts.

The container logs show only the root cause of a problem that would otherwise repeat
for every monitor. A database that can't be used, and a push alert or an email alert
that fails, is written once, and written again only if the cause changes. A line says
when the warning no longer applies, except for a failed system notice that is cleared
while the same alert is still failing. say() is the filter that does this.
The list above counts a message each time it is logged, except under the topics in
_LATEST_ONLY, such as a failed alert. Their count starts over when the next message
reads differently, such as one that names another monitor.

The list holds only what is still wrong. A message is logged with a topic, such as
extra={"topic": "cleanup"}, and its entry is removed by whoever knows that the problem
is over: when the same thing next succeeds, or when the configuration that caused it is
gone. Only the latest failure of each push alert and each email entry is kept, except
that a failed system notice is listed beside a failed alert. An entry with no topic is
about something that happened once, and is removed EXPIRES after it was last logged.
Everything that fails because of the database itself is kept as one entry. It is removed
once no new database error has arrived for a minute and, while there are monitors to
check, a check has been saved since the last one.
"""

import logging
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from src.log_safety import Hidden

# The container logs have the value that this stands in for.
SEE_LOGS = "[hidden, see the container logs]"
LIMIT = 500
MAX_MESSAGE_LENGTH = 1000
EXPIRES = timedelta(hours=24)
STARTED = datetime.now(timezone.utc)
# Topics that the container logs write once until they are resolved.
_SAID_ONCE = ("database", "push:", "email:")
_OUTAGE_LINE = (
    "The database can't be reached or won't accept changes, so checks can't be "
    "recorded: %s"
)
# The same as DATABASE_MESSAGE, for the logs themselves.
_DATABASE_SAID = (
    "The database can't be reached or won't accept changes, so checks can't be "
    "recorded."
)
# Topics that keep only their latest failure.
_LATEST_ONLY = ("push:", "email:", "dbsupport", "reload")
DATABASE_TOPIC = "database"
DATABASE_MESSAGE = (
    "The database can't be reached or won't accept changes, so checks can't be "
    "recorded. The container logs have the details."
)


def _show(value: object) -> object:
    """The value as /api/warnings may show it."""
    if isinstance(value, Hidden):
        return SEE_LOGS
    # A ConfigError says it is public, because /api/info already shows its text.
    if isinstance(value, BaseException) and not getattr(value, "is_public", False):
        return SEE_LOGS
    return value


def public_message(record: logging.LogRecord) -> str:
    """The message of a record with its hidden values replaced, or the text it gives
    to be shown in its place."""
    public = getattr(record, "public", None)
    if public:
        return str(public)[:MAX_MESSAGE_LENGTH]
    args = record.args
    try:
        if isinstance(args, dict):
            shown: object = {key: _show(value) for key, value in args.items()}
        elif isinstance(args, tuple):
            shown = tuple(_show(value) for value in args)
        else:
            shown = args
        text = str(record.msg) % shown if shown else str(record.msg)
    except (TypeError, ValueError, KeyError):
        # The message does not match its values. Show the fixed text only.
        text = str(record.msg)
    if len(text) > MAX_MESSAGE_LENGTH:
        text = text[: MAX_MESSAGE_LENGTH - 1] + "\u2026"
    return text


def _utc(moment: float) -> str:
    when = datetime.fromtimestamp(moment, timezone.utc)
    return when.replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------------------
def _cause(error: BaseException | None, with_text: bool) -> str:
    """What kind of error this is: its type and code, and those of what raised it.
    `with_text` adds what the error says, which for a database can differ each time."""
    kinds: list[str] = []
    while error is not None and len(kinds) < 5:
        first = error.args[0] if error.args else None
        code = getattr(error, "errno", None) or getattr(error, "sqlstate", None)
        if code is None and isinstance(first, int):
            code = first
        kinds.append(f"{type(error).__name__}:{code}" + (
            f":{error}" if with_text else ""
        ))
        error = error.__cause__ or error.__context__
    return ",".join(kinds)


# Ids, times, and counters, which a service can change in every answer. A number of
# three digits is kept, since a status or reply code has three.
_PASSING = re.compile(
    r"\d+\.\d+|(?!\d{3}(?![\w-]))(?<![\w-])[\w-]*\d[\w-]*"
)
# A delay a service asks for, which can have three digits like a status code.
_RETRY_DELAY = re.compile(r"(retry[ _]after\W*)\d+", re.IGNORECASE)


class WarningLog(logging.Handler):
    """A handler that keeps the latest warnings and errors written by src/."""

    def __init__(self, limit: int = LIMIT) -> None:
        super().__init__(level=logging.WARNING)
        self.limit = limit
        self._entries: dict[tuple[str, str, str | None, bool], dict] = {}
        self._lock = threading.Lock()
        self._seq = 0
        self._recovered: dict[str, int] = {}
        # What the container logs have said. The key is a topic with an outage cause,
        # or with "alert" or "notice". The value is the cause last
        # written for it, and the message.
        self._said: dict[tuple[str, str], tuple[str, str]] = {}
        # Set at startup to the database backend's is_database_outage().
        self.database_down: Callable[[BaseException], bool] = lambda _error: False

    def emit(self, record: logging.LogRecord) -> None:
        # Only Uptime Herald's own messages. Another library's can hold anything a
        # visitor sent, and a flood of them would push the real warnings out.
        if record.name != "src" and not record.name.startswith("src."):
            return
        # The cause of what this reports has an entry of its own.
        if getattr(record, "unlisted", False):
            return
        try:
            message = public_message(record)
        except Exception:
            return
        topic = getattr(record, "topic", None)
        level = record.levelname
        if self._from_database_outage(record):
            level, message, topic = "ERROR", DATABASE_MESSAGE, DATABASE_TOPIC
        when = _utc(record.created)
        with self._lock:
            # An expired entry must not be counted on to, or keep a place.
            self._drop_expired()
            # What the other alerts are told, when this is an alert that failed.
            tell = getattr(record, "tell", "")
            # A failed alert and a failed system notice can read the same, and are
            # still kept apart.
            key = (level, message, topic, bool(tell))
            if topic is not None and topic.startswith(_LATEST_ONLY):
                # A failed alert and a failed system notice are listed side by side,
                # since a later notice that gets through says nothing about the alert.
                self._remove(
                    lambda k, e: e["_topic"] == topic and k != key
                    and bool(e["_tell"]) == bool(tell)
                )
            entry = self._entries.pop(key, None)
            if entry is None:
                entry = {
                    "level": level,
                    "message": message,
                    "count": 0,
                    "first": when,
                }
            self._seq += 1
            entry["_seq"] = self._seq
            entry["_topic"] = topic
            entry["_tell"] = tell or entry.get("_tell", "")
            entry["_at"] = record.created
            entry["count"] += 1
            entry["last"] = when
            # Re-inserted last, so the oldest entry is always the first one.
            self._entries[key] = entry
            while len(self._entries) > self.limit:
                del self._entries[next(iter(self._entries))]

    def say(self, record: logging.LogRecord) -> bool:
        """Whether the container logs should write this record as it is."""
        if record.name != "src" and not record.name.startswith("src."):
            return True
        if record.levelno < logging.WARNING or getattr(record, "unlisted", False):
            return True
        outage = self._from_database_outage(record)
        topic = DATABASE_TOPIC if outage else getattr(record, "topic", None)
        if topic is None or not topic.startswith(_SAID_ONCE):
            return True
        args = record.args if isinstance(record.args, tuple) else ()
        errors = [value for value in args if isinstance(value, BaseException)]
        # The monitor's name differs every time, so it is not part of the cause.
        cause = " ".join(
            [_cause(error, not outage) for error in errors]
            + [str(value) for value in args if isinstance(value, int)]
        )
        # Each cause of a database outage is written once, since the monitors can
        # meet different ones in turn. An alert's is written when it changes.
        if not outage:
            cause = f"{record.msg} {cause} {getattr(record, 'answer', '')}"
            cause = _RETRY_DELAY.sub(r"\1#", _PASSING.sub("#", cause))
        # A topic can be written about in more than one way, such as a failed alert
        # and a failed system notice, and each is remembered.
        notice = getattr(record, "notice", False) or str(record.msg).startswith(
            "System notice failed"
        )
        kind = "notice" if notice else "alert"
        key = (topic, cause if outage else kind)
        with self._lock:
            if key in self._said and self._said[key][0] == cause:
                return False
            message = _DATABASE_SAID if outage else record.getMessage()
            self._said[key] = (cause, message)
        if not outage:
            return True
        # One line that names the cause, in place of one monitor's failure.
        logging.getLogger(__name__).error(
            _OUTAGE_LINE, errors[0] if errors else "", extra={"unlisted": True}
        )
        return False

    def _over(self, wanted: Callable[[str], bool]) -> None:
        """Say which warnings no longer apply, and write them again if they return."""
        with self._lock:
            keys = [key for key in self._said if wanted(key[0])]
            messages = [self._said.pop(key)[1] for key in keys]
        for message in dict.fromkeys(messages):
            logging.getLogger(__name__).info(
                "This warning no longer applies: %s", message
            )

    def _from_database_outage(self, record: logging.LogRecord) -> bool:
        """Whether an error among a record's values is from an unreachable database."""
        args = record.args
        values = args.values() if isinstance(args, dict) else args or ()
        return any(
            isinstance(value, BaseException) and self.database_down(value)
            for value in values
        )

    def _remove(self, wanted) -> None:
        """Remove the entries that `wanted` picks. The caller holds the lock."""
        for key in [k for k, e in self._entries.items() if wanted(k, e)]:
            del self._entries[key]

    def _drop_expired(self) -> None:
        """Remove the one-time entries that are too old. The caller holds the lock."""
        oldest = time.time() - EXPIRES.total_seconds()
        self._remove(lambda _k, e: e["_topic"] is None and e["_at"] < oldest)

    def entries(self) -> list[dict]:
        """The kept entries, the one logged most recently first."""
        with self._lock:
            self._drop_expired()
            # Messages about different things can read the same once a value is
            # hidden. They are listed once.
            listed: dict[tuple[str, str], dict] = {}
            for entry in reversed(self._entries.values()):
                shown = {k: v for k, v in entry.items() if not k.startswith("_")}
                same = listed.setdefault((shown["level"], shown["message"]), shown)
                if same is not shown:
                    same["count"] += shown["count"]
                    same["first"] = min(same["first"], shown["first"])
                    same["last"] = max(same["last"], shown["last"])
            return list(listed.values())

    def topics(self) -> set[str]:
        """The topics that have an entry."""
        with self._lock:
            return {e["_topic"] for e in self._entries.values() if e["_topic"]}

    def to_tell(self) -> dict[str, tuple[str, dict]]:
        """What the other alerts are told about each failing alert."""
        with self._lock:
            return {
                e["_topic"]: e["_tell"]
                for e in self._entries.values() if e["_tell"]
            }

    def recoveries(self, topic: str) -> int:
        """How many times what failed under this topic has succeeded since."""
        with self._lock:
            return self._recovered.get(topic, 0)

    def resolve(self, *topics: str) -> None:
        """Remove the entries of these topics, because what failed has succeeded."""
        with self._lock:
            for topic in topics:
                self._recovered[topic] = self._recovered.get(topic, 0) + 1
            self._remove(lambda _k, e: e["_topic"] in topics)
        self._over(lambda topic: topic in topics)

    def notice_sent(self, topic: str) -> None:
        """A system notice got through, which clears a failed notice. A failed alert
        stays until an alert gets through, as a service can accept one and not the
        other."""
        with self._lock:
            failed_alert = any(
                e["_topic"] == topic and e["_tell"] for e in self._entries.values()
            )
            if failed_alert:
                self._remove(lambda _k, e: e["_topic"] == topic and not e["_tell"])
        if failed_alert:
            # Forgotten without a line saying so, since a refused notice can read
            # the same as the alert that is still failing.
            with self._lock:
                self._said.pop((topic, "notice"), None)
        else:
            self.resolve(topic)

    def keep(self, prefix: str, current: set[str]) -> None:
        """Remove the entries of the topics that start with `prefix` and are not in
        `current`, because what they are about is gone."""
        with self._lock:
            self._remove(
                lambda _k, e: (e["_topic"] or "").startswith(prefix)
                and e["_topic"] not in current
            )
        self._over(lambda topic: topic.startswith(prefix) and topic not in current)

    def has(self, prefix: str) -> bool:
        """Whether an entry's topic starts with `prefix`."""
        with self._lock:
            return any(
                (e["_topic"] or "").startswith(prefix) for e in self._entries.values()
            )

    def mark(self) -> int:
        """A point to give drop_stale(), before doing something that may log."""
        with self._lock:
            return self._seq

    def drop_stale(self, topic: str, mark: int, *, prefix: bool = False) -> None:
        """Remove the entries of `topic` that were not logged again since `mark`. With
        `prefix`, of every topic that starts with it."""
        with self._lock:
            self._remove(
                lambda _k, e: e["_seq"] <= mark
                and (
                    e["_topic"] == topic
                    or (prefix and (e["_topic"] or "").startswith(topic))
                )
            )
            left = {e["_topic"] for e in self._entries.values()}
        self._over(
            lambda said: said not in left
            and (said == topic or (prefix and said.startswith(topic)))
        )

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._said.clear()
            self._recovered.clear()


recent = WarningLog()


def install() -> None:
    """Attach the handler to the root logger, once, and filter the console."""
    root = logging.getLogger()
    if recent not in root.handlers:
        root.addHandler(recent)
    for handler in root.handlers:
        # Exactly this class: the console handler, and not one that captures for tests.
        if type(handler) is logging.StreamHandler:
            handler.addFilter(recent.say)


def started() -> str:
    """When this list began, which is when the container started."""
    return _utc(STARTED.timestamp())
