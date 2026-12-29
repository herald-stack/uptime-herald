# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
db_mariadb.py - The MariaDB database backend.

One of two backend modules with an identical function surface --
db_postgres.py is the other. src/db.py picks between them at import
time based on DB_BACKEND and re-exports whichever one is selected, so
every other module in the app just does `from src import db` without
caring which database is actually in use. See src/db.py's docstring for
the dispatch mechanism.

Connection is configured via environment variables so the app works
with either a bundled compose container or an external database server.

Environment variables:
    DB_HOST     - database hostname (required)
    DB_PORT     - database port (required)
    DB_NAME     - database name (required)
    DB_USER     - database user (required)
    DB_PASSWORD - database password (required)
                  None of the five has a built-in fallback: a
                  missing one stops startup (see
                  state.db_connection_settings()).
    DB_POOL_MIN_SIZE - connections held open (default: 1)
    DB_POOL_MAX_SIZE - connection ceiling (default: 5). Raise it for
                  deployments with many monitors: db.transaction()
                  holds a connection for its whole duration, so this
                  is what bounds concurrent check writes.
"""

import json
import logging
import warnings
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import aiomysql
import pymysql

from src.config import configured_monitor_names
from src.state import (
    MonitorState,
    bar_status,
    counts_toward_stats,
    db_connection_settings,
    hour_floor,
    hour_window_start,
    period_window_start,
    hourly_bar_scaffold,
    is_state_change,
    pool_sizes,
)

logger = logging.getLogger(__name__)

# The single source of truth for "is this check healthy" at the SQL level.
# Reads the `checks.is_up` column directly rather than re-deriving health from
# the raw status code. Classification happens once, in Python, at insert time
# (src/main.py, using monitors/base.py's is_up()), where the monitor's
# per-monitor `expected_status` override is available. A fixed regex against
# the stored status code can't be made monitor-aware without either a live
# join back to config or duplicating is_up()'s logic in SQL per monitor.
# Storing the classified result avoids both, and makes a check's
# classification a frozen historical fact that doesn't change if the monitor's
# expected_status is edited later.
#
# is_up is NULL (not TRUE/FALSE) for maintenance/inactive log rows: they
# aren't a real check and are never counted as up or down. `is_up = TRUE` and
# `is_up = FALSE` exclude NULL via SQL's three-valued logic, so every query
# below gets that exclusion without its own status filter.
#
# SECURITY: every query below that f-string-interpolates one of these
# constants is safe *only* because they are, and stay, fixed literals with no
# path back to caller-supplied input (see ruff.toml's per-file-ignore for the
# S608 reasoning). If one of these names is ever built from a function
# argument, config value, or anything else outside this module, every one of
# those interpolation sites becomes a live SQL injection vector at once, and
# the S608 suppression in ruff.toml will hide it from the linter. Don't
# parameterize these.
_IS_UP_SQL = "is_up = TRUE"
_PREV_IS_UP_SQL = "prev_is_up = TRUE"
_IS_DOWN_SQL = "is_up = FALSE"

# Excludes in-flight retry-verification check rows (details.verifying=true)
# from stats -- EXCEPT the one that confirms the new state (details.passed=true,
# set only on the final retry of a sequence that didn't abort; see
# _build_verification_check_details in main.py). A plain "verifying" row is a
# real check but not yet a confirmed state change, and if the retry sequence
# turns out to be a false alarm it should never have counted toward downtime.
# The confirming row is the actual transition point and counts toward the
# state it verified, like an ordinary check.
#
# JSON_UNQUOTE(JSON_EXTRACT(...)), not JSON_VALUE(...): MariaDB's JSON_VALUE()
# renders a JSON boolean as '1'/'0', so a clause spelled with it could never
# match a `verifying: false` row. That would change the filter from "exclude
# in-flight retries" to "exclude anything mentioning verifying at all",
# dropping those rows from every stats query on MariaDB while Postgres'
# `details->>'verifying' = 'false'` twin keeps them.
_EXCLUDE_VERIFYING_SQL = (
    "(details IS NULL "
    "OR JSON_UNQUOTE(JSON_EXTRACT(details, '$.verifying')) IS NULL "
    "OR JSON_UNQUOTE(JSON_EXTRACT(details, '$.verifying')) = 'false' "
    "OR JSON_UNQUOTE(JSON_EXTRACT(details, '$.passed')) = 'true')"
)

# --- Config ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS monitors (
    name             VARCHAR(255) COLLATE utf8mb4_nopad_bin NOT NULL PRIMARY KEY,
    type             VARCHAR(50)  NOT NULL,
    status           VARCHAR(20)  NOT NULL DEFAULT 'unknown',
    last_check       DATETIME(3)  NULL,
    last_change      DATETIME(3)  NULL,
    first_check      DATETIME(3)  NULL,
    total_checks     INT          NOT NULL DEFAULT 0,
    total_up         INT          NOT NULL DEFAULT 0,
    total_down       INT          NOT NULL DEFAULT 0,
    uptime_pct       DECIMAL(5,2) NOT NULL DEFAULT 0.00,
    last_alert_sent  DATETIME(3)  NULL,
    state_changed    BOOLEAN      NOT NULL DEFAULT FALSE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS checks (
    id            BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    monitor_name  VARCHAR(255) COLLATE utf8mb4_nopad_bin NOT NULL,
    check_time    DATETIME(3)  NOT NULL,
    -- VARCHAR(20), not (10): the longest real value is the
    -- 'maintenance' log-row marker at 11 characters. At (10) every
    -- maintenance insert failed outright under strict mode (and
    -- truncated to 'maintenanc' without it, which then slipped past
    -- the `status != 'maintenance'` filters the stats queries rely on).
    status        VARCHAR(20)  NOT NULL,
    is_up         BOOLEAN      NULL,
    response_ms   FLOAT        NULL,
    error         TEXT         NULL,
    details       JSON         NULL,
    INDEX idx_monitor_time (monitor_name, check_time),
    CONSTRAINT fk_monitor
        FOREIGN KEY (monitor_name) REFERENCES monitors(name)
        ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- For "all checks, newest first" (the check log when view_all_checks is on).
-- Without it that is a sort of the whole table on every request.
CREATE INDEX IF NOT EXISTS idx_check_time ON checks (check_time);

-- The check at startup for rows that still need is_up looks for NULL values.
-- Maintenance and inactive log rows keep NULL on purpose, so without this index
-- that check reads the whole table on every start.
CREATE INDEX IF NOT EXISTS idx_check_is_up ON checks (is_up, status);

-- The checks that belong in the "state changes" check log (the default view),
-- recorded by insert_check() as each check arrives: the first check of a
-- monitor, one whose health differs from the previous check's, or one made
-- while a state change is being verified (state.is_state_change). Finding
-- them with a window function over every check on every request would not
-- be workable with a long history. Rows go when
-- their check is pruned or its monitor deleted (ON DELETE CASCADE).
CREATE TABLE IF NOT EXISTS check_changes (
    check_id      BIGINT       NOT NULL PRIMARY KEY,
    monitor_name  VARCHAR(255) COLLATE utf8mb4_nopad_bin NOT NULL,
    check_time    DATETIME(3)  NOT NULL,
    INDEX idx_changes_time (check_time),
    INDEX idx_changes_monitor_time (monitor_name, check_time),
    CONSTRAINT fk_changes_check
        FOREIGN KEY (check_id) REFERENCES checks(id)
        ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Which one-time system notices (e.g. database end-of-support reminders)
-- have already been sent, so a restart doesn't send them again.
CREATE TABLE IF NOT EXISTS system_notices (
    notice_key  VARCHAR(255) NOT NULL PRIMARY KEY,
    sent_at     DATETIME(3)  NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- One row per monitor per hour (UTC), kept up to date by insert_check().
-- The dashboard's uptime percentages, latency averages and hourly bars used
-- to be counted from the raw `checks` rows on every page load and every
-- auto-refresh, which stops being workable with a long history (millions of
-- rows per request). They read these pre-added-up rows instead.
--   up_count / down_count   every check with is_up TRUE / FALSE (the bars)
--   stat_total / stat_up /  the checks the statistics count: not maintenance
--   stat_down               or inactive log rows, and not unconfirmed
--                           retry-verification rows (state.counts_toward_stats)
--   resp_sum / resp_count   response time of the counted, up checks that have one
CREATE TABLE IF NOT EXISTS check_hourly (
    monitor_name  VARCHAR(255) COLLATE utf8mb4_nopad_bin NOT NULL,
    hour_start    DATETIME     NOT NULL,
    up_count      INT          NOT NULL DEFAULT 0,
    down_count    INT          NOT NULL DEFAULT 0,
    stat_total    INT          NOT NULL DEFAULT 0,
    stat_up       INT          NOT NULL DEFAULT 0,
    stat_down     INT          NOT NULL DEFAULT 0,
    resp_sum      DOUBLE       NOT NULL DEFAULT 0,
    resp_count    INT          NOT NULL DEFAULT 0,
    PRIMARY KEY (monitor_name, hour_start),
    INDEX idx_hourly_time (hour_start),
    CONSTRAINT fk_hourly_monitor
        FOREIGN KEY (monitor_name) REFERENCES monitors(name)
        ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- One row for each alert channel the app tried for a monitor: when, which kind of
-- alert (down, recovery, or reminder), the channel, and whether the service
-- accepted it. Accepted means the message left the app successfully, not that
-- anyone saw it. Rows go with their monitor (ON DELETE CASCADE) and with the
-- monitor's old checks (prune_old_checks).
CREATE TABLE IF NOT EXISTS alert_log (
    id            BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    sent_at       DATETIME(3)  NOT NULL,
    monitor_name  VARCHAR(255) COLLATE utf8mb4_nopad_bin NOT NULL,
    kind          VARCHAR(20)  NOT NULL,
    channel       VARCHAR(40)  NOT NULL,
    accepted      BOOLEAN      NOT NULL,
    INDEX idx_alert_time (sent_at),
    INDEX idx_alert_monitor_time (monitor_name, sent_at),
    CONSTRAINT fk_alert_monitor
        FOREIGN KEY (monitor_name) REFERENCES monitors(name)
        ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- The number of rows in checks, kept as one row so the list of all checks can
-- show its total without counting a table that can hold millions of rows
-- (InnoDB has no stored row count, so COUNT(*) reads the whole table).
-- insert_check() adds one, prune_old_checks() and delete_monitor() subtract
-- the rows they delete, in the same transaction as the change. Whatever
-- adds or deletes checks locks this row first (see _lock_check_total).
CREATE TABLE IF NOT EXISTS check_total (
    id     TINYINT NOT NULL PRIMARY KEY,
    total  BIGINT  NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


# --- Pool management ------------------------------------------------------------------

_pool: aiomysql.pool.Pool | None = None


# --------------------------------------------------------------------------------------
async def init_pool() -> None:
    """Create the connection pool. Call once at startup."""
    global _pool
    if _pool is not None:
        return
    db_host, db_port, db_name, db_user, db_password = (
        db_connection_settings()
    )
    min_size, max_size = pool_sizes()
    _pool = await aiomysql.create_pool(
        host=db_host,
        port=db_port,
        db=db_name,
        user=db_user,
        password=db_password,
        autocommit=True,
        minsize=min_size,
        maxsize=max_size,
        charset="utf8mb4",
    )
    logger.info(
        "DB pool created: %s@%s:%d/%s (pool %d-%d)",
        db_user, db_host, db_port, db_name, min_size, max_size,
    )


# --------------------------------------------------------------------------------------
async def close_pool() -> None:
    """Close the connection pool. Call on shutdown."""
    global _pool
    if _pool is not None:
        _pool.close()
        await _pool.wait_closed()
        _pool = None
        logger.info("DB pool closed")


# --------------------------------------------------------------------------------------
async def _migrate_status_column(cur) -> None:
    """Widen checks.status to VARCHAR(20), then repair truncated rows.

    'maintenance' is 11 characters, so a database created with VARCHAR(10)
    either fails to insert every maintenance log row (error 1406 under strict
    mode) or silently truncates it to 'maintenanc'.

    Guarded on the current length rather than run unconditionally, so a
    large checks table isn't handed an ALTER on every single startup.

    The truncation repair has to happen BEFORE init_schema()'s is_up
    backfill, not after: 'maintenanc' matches neither status name the
    backfill excludes, so the backfill would evaluate the up/2xx test on
    it, write is_up = FALSE, and count every past maintenance window as a
    confirmed outage. Since the backfill only touches `is_up IS NULL`,
    that is not repairable by re-running it afterwards.
    """
    await cur.execute(
        "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'checks' "
        "AND COLUMN_NAME = 'status'"
    )
    status_col = await cur.fetchone()
    if (
        status_col is not None
        and status_col[0] is not None
        and int(status_col[0]) < 20
    ):
        await cur.execute(
            "ALTER TABLE checks MODIFY COLUMN status VARCHAR(20) NOT NULL"
        )
        logger.info(
            "Widened checks.status to VARCHAR(20) so 'maintenance' "
            "log rows fit"
        )

    await cur.execute(
        "UPDATE checks SET status = 'maintenance' "
        "WHERE status = 'maintenanc' AND is_up IS NULL"
    )
    if cur.rowcount:
        logger.info(
            "Repaired %d maintenance log row(s) truncated by the old "
            "VARCHAR(10) status column",
            cur.rowcount,
        )


# A monitor's name is compared exactly, as on PostgreSQL. MariaDB's usual collations
# ignore capitals and accents, so "Cafe" and "Café" would be one monitor.
_NAME_COLLATION = "utf8mb4_nopad_bin"
_NAME_CHILDREN = ("checks", "check_changes", "check_hourly", "alert_log")
_NAME_FOREIGN_KEYS = (
    ("checks", "fk_monitor"),
    ("check_hourly", "fk_hourly_monitor"),
    ("alert_log", "fk_alert_monitor"),
)


# --------------------------------------------------------------------------------------
# The error numbers that mean no monitor's check can be saved.
_OUTAGE_ERRORS = {
    1040, 1203, 1226,  # too many connections, for the server or for the user
    1053, 1927, 2002, 2003, 2006, 2013, 4031,  # unreachable, or closed by the server
    1044, 1045, 1049,  # the login or the database is refused
    1021, 1114, 1290, 1836,  # the disk is full, or the server is read-only
}


def is_database_outage(error: BaseException) -> bool:
    """Whether an error means the database can't be reached or won't take changes, so
    that it affects every monitor."""
    if isinstance(error, pymysql.err.InterfaceError):
        return True
    return (
        isinstance(error, pymysql.err.OperationalError)
        and bool(error.args)
        and error.args[0] in _OUTAGE_ERRORS
    )


# --------------------------------------------------------------------------------------
async def _require_readable_names(cur) -> None:
    """Stop before anything is changed when there is history to keep and monitors.yaml
    can't say how the names are written now. Choosing wrong can't be undone."""
    await cur.execute("SELECT 1 FROM monitors LIMIT 1")
    if await cur.fetchone():
        raise RuntimeError(
            "monitors.yaml can't be used, and the Configuration error line above says "
            "why. It is needed once to change how monitor names are compared. Fix the "
            "file, and the container starts on its own. If you have no monitors, the "
            "file can hold just `monitors: []`."
        )


# --------------------------------------------------------------------------------------
async def _choose_spelling(
    cur, old: str, names: list[str], has_checks: bool
) -> tuple[str, str]:
    """The spelling that the `monitors` row called `old` is given, and the spelling
    its history is under, which differs when the capitals have just been changed.
    `names` are those in monitors.yaml that the row could be, in the order listed."""
    # One with no real check has no history to keep, wherever it is listed. It may
    # have just been added, or have only been inactive or under maintenance.
    if len(names) > 1 and has_checks:
        await cur.execute(
            "SELECT DISTINCT CAST(monitor_name AS BINARY) FROM checks "
            "WHERE monitor_name = %s "
            "AND status != 'maintenance' AND status != 'inactive'",
            (old,),
        )
        recorded = sorted(row[0].decode() for row in await cur.fetchall())
        for name in names:
            if name in recorded:
                return name, name
            # Capitals changed since its last check. Accents still tell them apart.
            for spelling in recorded:
                if spelling not in names and spelling.casefold() == name.casefold():
                    return name, spelling
    if names:
        return names[0], names[0]
    if not has_checks:
        return old, old
    # Not in monitors.yaml any more: the spelling of the newest check.
    await cur.execute(
        "SELECT monitor_name FROM checks WHERE monitor_name = %s "
        "ORDER BY check_time DESC LIMIT 1",
        (old,),
    )
    found = await cur.fetchone()
    newest = found[0] if found else old
    return newest, newest


# --------------------------------------------------------------------------------------
async def _unify_name_spellings(cur, tables: set[str], configured: list[str]) -> None:
    """Give each monitor's rows one spelling of its name.

    A monitor whose name's capitals or accents were changed kept its first spelling in
    `monitors`, while its newer rows have the new one. All of its rows are given the
    spelling that monitors.yaml has.

    Two monitors whose names this database could not tell apart, such as "Cafe" and
    "Café", shared one row in `monitors` and one history. Of the two, the one listed
    first in monitors.yaml that has checks keeps the history, and the other starts
    fresh.
    """
    children = [table for table in _NAME_CHILDREN if table in tables]
    await cur.execute("SELECT name FROM monitors")
    rows = [row[0] for row in await cur.fetchall()]
    # The names in monitors.yaml that each row is, as this database compares them,
    # in the order they are listed.
    listed: dict = {}
    for name in configured:
        await cur.execute("SELECT name FROM monitors WHERE name = %s", (name,))
        for (row,) in await cur.fetchall():
            listed.setdefault(row, []).append(name)
    for old in rows:
        names = listed.get(old, [])
        new, own = await _choose_spelling(cur, old, names, "checks" in children)
        if len(names) > 1 and "checks" in children:
            # The shared row may hold the other monitor's status.
            await cur.execute(
                "UPDATE monitors SET status = COALESCE((SELECT status FROM checks "
                "WHERE monitor_name = %s AND BINARY monitor_name = BINARY %s "
                "AND status != 'maintenance' AND status != 'inactive' "
                f"AND {_EXCLUDE_VERIFYING_SQL} "
                "ORDER BY check_time DESC LIMIT 1), 'unknown') WHERE name = %s "
                # Only while the checks still tell the two monitors apart.
                "AND EXISTS (SELECT 1 FROM checks WHERE monitor_name = %s "
                "AND BINARY monitor_name != BINARY %s)",
                (old, own, old, old, own),
            )
            # So may the times. The last change isn't recorded anywhere else.
            shared = (
                "AND EXISTS (SELECT 1 FROM checks WHERE monitor_name = %s "
                "AND BINARY monitor_name != BINARY %s)"
            )
            await cur.execute(
                "UPDATE monitors SET last_change = NULL "  # noqa: S608
                f"WHERE name = %s {shared}",
                (old, old, own),
            )
            # With no alert of its own in the log, the shared time is kept. It can
            # delay one repeat alert by the cooldown, where clearing it could send
            # one that isn't due.
            if "alert_log" in children:
                await cur.execute(
                    "UPDATE monitors SET last_alert_sent = COALESCE((SELECT "
                    "MAX(sent_at) FROM alert_log WHERE monitor_name = %s AND BINARY "
                    "monitor_name = BINARY %s), last_alert_sent) "  # noqa: S608
                    f"WHERE name = %s {shared}",
                    (old, own, old, old, own),
                )
        if new != old:
            await cur.execute(
                "UPDATE monitors SET name = %s WHERE name = %s", (new, old)
            )
        for table in children:
            await cur.execute(
                f"UPDATE {table} SET monitor_name = %s "  # noqa: S608
                "WHERE monitor_name = %s AND BINARY monitor_name != BINARY %s",
                (new, new, new),
            )


# --------------------------------------------------------------------------------------
async def _migrate_name_collation(cur) -> None:
    """Make the monitor name columns of an existing database compare exactly.

    Only the tables that exist are changed. An older database lacks some, and they are
    created afterwards. The foreign keys are dropped while the columns change, and
    added again. Every step can be run again, so a start that was interrupted part way
    finishes the next time.
    """
    await cur.execute(
        "SELECT TABLE_NAME, COLUMN_NAME, COLLATION_NAME "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND COLUMN_NAME IN ('name', 'monitor_name')"
    )
    wanted = {"monitors", *_NAME_CHILDREN}
    columns = [row for row in await cur.fetchall() if row[0] in wanted]
    collations = [collation for _, _, collation in columns]
    changing = [
        (table, column)
        for table, column, collation in columns
        if collation != _NAME_COLLATION
    ]
    tables = {row[0] for row in columns}
    if "monitors" not in tables:
        return  # a new database
    keys = [(table, key) for table, key in _NAME_FOREIGN_KEYS if table in tables]
    await cur.execute(
        "SELECT CONSTRAINT_NAME FROM information_schema.TABLE_CONSTRAINTS "
        "WHERE TABLE_SCHEMA = DATABASE() AND CONSTRAINT_TYPE = 'FOREIGN KEY'"
    )
    present = {row[0] for row in await cur.fetchall()}
    missing = [key for _, key in keys if key not in present]
    if not changing and not missing:
        return

    configured = configured_monitor_names()
    unchanged = not any(c == _NAME_COLLATION for c in collations)
    if configured is None and unchanged and "monitors" in tables:
        await _require_readable_names(cur)

    logger.info(
        "Changing how monitor names are compared. This can take a while with a long "
        "history."
    )
    for table, key in keys:
        if key in present:
            await cur.execute(f"ALTER TABLE {table} DROP FOREIGN KEY {key}")

    # The names are matched before any column changes, so they are compared the way
    # this database has compared them until now. Once a column has changed, this has
    # been done.
    if unchanged:
        # In one transaction, so a start that is interrupted leaves the names as they
        # were, and the next one chooses from the same rows.
        await cur.connection.begin()
        try:
            await _unify_name_spellings(cur, tables, configured or [])
        except BaseException:
            await cur.connection.rollback()
            raise
        await cur.connection.commit()

    for table, column in changing:
        await cur.execute(
            f"ALTER TABLE {table} MODIFY {column} VARCHAR(255) "
            f"CHARACTER SET utf8mb4 COLLATE {_NAME_COLLATION} NOT NULL"
        )
    for table, key in keys:
        await cur.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {key} FOREIGN KEY (monitor_name) "
            "REFERENCES monitors(name) ON DELETE CASCADE"
        )
    logger.info("Monitor names are now compared exactly")


# --------------------------------------------------------------------------------------
async def init_schema() -> None:
    """Create tables if they don't exist."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised -- call init_pool() first")
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            # Before the tables are created, because a table this database doesn't
            # have yet can only refer to a name column that already compares exactly.
            await _migrate_name_collation(cur)
            # CREATE ... IF NOT EXISTS on something that already exists is
            # answered with a harmless note, which the driver turns into a
            # Python warning on every start. Those warnings are ignored for
            # these statements only, on the client side, so it works the same
            # on every MariaDB version.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", aiomysql.Warning)
                for statement in SCHEMA_SQL.strip().split(";"):
                    stmt = statement.strip()
                    if stmt:
                        await cur.execute(stmt)
            # The counter is set from the table once, the first time the
            # table exists. A database with millions of checks takes a moment
            # here on that first start, and never again.
            await cur.execute("SELECT total FROM check_total WHERE id = 1")
            if await cur.fetchone() is None:
                await cur.execute(
                    "INSERT IGNORE INTO check_total (id, total) "
                    "SELECT 1, COUNT(*) FROM checks"
                )
            # Add state_changed column if missing (migration for existing DBs)
            try:
                await cur.execute(
                    "ALTER TABLE monitors ADD COLUMN state_changed "
                    "BOOLEAN NOT NULL DEFAULT FALSE"
                )
                logger.info("Added state_changed column to monitors table")
            except aiomysql.Error as e:
                # MariaDB error 1060 = "Duplicate column name" — the
                # expected case on every startup after the first, since this
                # migration always runs. Anything else (permissions, a
                # dropped connection, version incompatibility) should fail
                # loudly at startup rather than leave the app silently
                # missing a column that save_state()/load_state() assume
                # exists on every read and write.
                if e.args and e.args[0] == 1060:
                    pass
                else:
                    logger.critical(
                        "state_changed column migration failed with an "
                        "unexpected error — refusing to start with a "
                        "possibly-inconsistent schema: %s", e,
                    )
                    raise
            # Add is_up column if missing (migration for existing DBs) --
            # same duplicate-column-is-expected pattern as state_changed
            # above. New rows always get an explicit is_up from
            # insert_check() going forward; the backfill below only ever
            # has real work to do once, for check rows that predate this
            # column, and is safe to run on every startup after that since
            # it will simply match zero rows.
            try:
                await cur.execute(
                    "ALTER TABLE checks ADD COLUMN is_up BOOLEAN NULL"
                )
                logger.info("Added is_up column to checks table")
            except aiomysql.Error as e:
                if e.args and e.args[0] == 1060:
                    pass
                else:
                    logger.critical(
                        "is_up column migration failed with an unexpected "
                        "error — refusing to start with a possibly-"
                        "inconsistent schema: %s", e,
                    )
                    raise
            await _migrate_status_column(cur)
            await cur.execute(
                "UPDATE checks SET is_up = "
                "(status = 'up' OR status REGEXP '^2[0-9]{2}$') "
                "WHERE is_up IS NULL "
                "AND status != 'maintenance' AND status != 'inactive'"
            )
            if cur.rowcount:
                logger.info(
                    "Backfilled is_up for %d pre-existing check row(s)",
                    cur.rowcount,
                )
            await _backfill_check_hourly(cur)
            await _backfill_check_changes(cur)
    logger.info("DB schema verified")


# --------------------------------------------------------------------------------------
async def _backfill_check_changes(cur) -> None:
    """Fill check_changes from the existing checks, once.

    Only runs when the table is empty and checks exist, i.e. on a database
    that predates it. Applies the window-function rule over the whole history
    in one pass; one statement per monitor would be about six times slower on
    a large history, because each monitor's rows are read through the
    monitor_name index one row at a time.
    """
    await cur.execute("SELECT EXISTS (SELECT 1 FROM check_changes)")
    if (await cur.fetchone())[0]:
        return
    await cur.execute("SELECT EXISTS (SELECT 1 FROM checks)")
    if not (await cur.fetchone())[0]:
        return
    logger.info(
        "Building the list of state-change checks (one time; this can take "
        "a while on a large history)"
    )
    await cur.execute(
        """
        INSERT INTO check_changes (check_id, monitor_name, check_time)
        SELECT id, monitor_name, check_time FROM (
            SELECT id, monitor_name, check_time, is_up, details,
                   LAG(status) OVER (
                       PARTITION BY monitor_name ORDER BY check_time
                   ) AS prev_status,
                   LAG(is_up) OVER (
                       PARTITION BY monitor_name ORDER BY check_time
                   ) AS prev_is_up
            FROM checks
        ) AS t
        WHERE prev_status IS NULL
            OR NOT (is_up <=> prev_is_up)
            OR JSON_EXTRACT(details, '$.verifying') = true
        """
    )
    logger.info("State-change list built: %d row(s)", cur.rowcount)


# --------------------------------------------------------------------------------------
async def _backfill_check_hourly(cur) -> None:
    """Fill check_hourly from the existing checks, once.

    Only runs when the summary table is empty and checks exist, i.e. on a
    database that predates it. The counts match the raw check rows.
    """
    await cur.execute("SELECT EXISTS (SELECT 1 FROM check_hourly)")
    if (await cur.fetchone())[0]:
        return
    await cur.execute("SELECT EXISTS (SELECT 1 FROM checks)")
    if not (await cur.fetchone())[0]:
        return
    logger.info(
        "Building the hourly summary of existing checks (one time; this can "
        "take a while on a large history)"
    )
    counted = (
        "status != 'maintenance' AND status != 'inactive' "
        f"AND {_EXCLUDE_VERIFYING_SQL}"
    )
    await cur.execute(
        f"""
        INSERT INTO check_hourly
            (monitor_name, hour_start, up_count, down_count, stat_total,
             stat_up, stat_down, resp_sum, resp_count)
        SELECT monitor_name,
               DATE_FORMAT(check_time, '%Y-%m-%d %H:00:00'),
               SUM(CASE WHEN {_IS_UP_SQL} THEN 1 ELSE 0 END),
               SUM(CASE WHEN {_IS_DOWN_SQL} THEN 1 ELSE 0 END),
               SUM(CASE WHEN {counted} THEN 1 ELSE 0 END),
               SUM(CASE WHEN {counted} AND {_IS_UP_SQL} THEN 1 ELSE 0 END),
               SUM(CASE WHEN {counted} AND {_IS_DOWN_SQL} THEN 1 ELSE 0 END),
               COALESCE(SUM(CASE WHEN {counted} AND {_IS_UP_SQL}
                                  AND response_ms IS NOT NULL
                            THEN response_ms END), 0),
               SUM(CASE WHEN {counted} AND {_IS_UP_SQL}
                         AND response_ms IS NOT NULL THEN 1 ELSE 0 END)
        FROM checks
        GROUP BY monitor_name, DATE_FORMAT(check_time, '%Y-%m-%d %H:00:00')
        """
    )
    logger.info("Hourly summary built: %d row(s)", cur.rowcount)


# --- State operations -----------------------------------------------------------------

# --------------------------------------------------------------------------------------
def _state_from_row(row) -> MonitorState:
    return MonitorState(
        name=row["name"],
        type=row["type"],
        status=row["status"],
        last_check=_dt_to_iso(row["last_check"]),
        last_change=_dt_to_iso(row["last_change"]),
        first_check=_dt_to_iso(row["first_check"]),
        total_checks=row["total_checks"],
        total_up=row["total_up"],
        total_down=row["total_down"],
        uptime_pct=float(row["uptime_pct"]),
        last_alert_sent=_dt_to_iso(row["last_alert_sent"]),
        state_changed=bool(row.get("state_changed", False)),
    )


# --------------------------------------------------------------------------------------
async def load_state(name: str, monitor_type: str) -> MonitorState:
    """Load a monitor's aggregate state, or return a fresh state if not found."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    async with _pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT * FROM monitors WHERE name = %s", (name,)
            )
            row = await cur.fetchone()
    if row is None:
        return MonitorState(name=name, type=monitor_type)
    return _state_from_row(row)


# --------------------------------------------------------------------------------------
async def load_states(monitors: list[tuple[str, str]]) -> dict[str, MonitorState]:
    """load_state() for many monitors at once: {name: state}, in one query.

    `monitors` is a list of (name, type); a monitor with no row yet gets a
    fresh state, same as load_state().
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    async with _pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT * FROM monitors")
            rows = {row["name"]: row for row in await cur.fetchall()}
    return {
        name: (
            _state_from_row(rows[name]) if name in rows
            else MonitorState(name=name, type=monitor_type)
        )
        for name, monitor_type in monitors
    }


# --------------------------------------------------------------------------------------
@asynccontextmanager
async def transaction():
    """Run several writes as one atomic unit.

    Yields a backend connection to pass as the `conn=` argument of the write
    functions below, so they all run on the same connection inside one
    transaction:

        async with db.transaction() as conn:
            await db.save_state(state, conn=conn)
            await db.insert_check(..., conn=conn)

    Commits when the block exits normally; rolls back and re-raises if
    anything inside it raises. Without this, save_state() and insert_check()
    would each acquire their own pooled connection and commit independently,
    so a failure on the second write would leave the first applied --
    permanently desynchronising monitors' lifetime counters from the checks
    table, with nothing in the app to reconcile them.

    The pool is created with autocommit=True, but an explicit begin() issues a
    real BEGIN that overrides it for the duration, and the connection is
    always committed or rolled back before it returns to the pool.

    `conn` is an opaque handle: this backend's own aiomysql connection
    (db_postgres.transaction() yields an asyncpg one). Callers only pass it
    straight back into these functions, so nothing outside the backend needs
    to know which it is.
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    async with _pool.acquire() as conn:
        await conn.begin()
        try:
            yield conn
        except BaseException:
            await conn.rollback()
            raise
        else:
            await conn.commit()


# --------------------------------------------------------------------------------------
@asynccontextmanager
async def _cursor(conn, cursor_class=None):
    """Yield a cursor on `conn` when given, else on a pooled connection.

    Lets every write function below take an optional `conn=` and join a
    caller's transaction without duplicating its SQL for the two cases.
    """
    args = (cursor_class,) if cursor_class is not None else ()
    if conn is not None:
        async with conn.cursor(*args) as cur:
            yield cur
        return
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    async with _pool.acquire() as own_conn:
        async with own_conn.cursor(*args) as cur:
            yield cur


# --------------------------------------------------------------------------------------
async def save_state(state: MonitorState, conn=None) -> None:
    """Upsert a monitor's aggregate state.

    Pass `conn` from db.transaction() to make this atomic with other
    writes; omit it and this commits on its own.
    """
    if _pool is None and conn is None:
        raise RuntimeError("DB pool not initialised")
    if state.total_checks > 0:
        state.uptime_pct = round(state.total_up / state.total_checks * 100, 2)
    async with _cursor(conn) as cur:
        await cur.execute(
            """
            INSERT INTO monitors
                (name, type, status, last_check, last_change,
                 first_check, total_checks, total_up, total_down,
                 uptime_pct, last_alert_sent, state_changed)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                type = VALUES(type),
                status = VALUES(status),
                last_check = VALUES(last_check),
                last_change = VALUES(last_change),
                first_check = VALUES(first_check),
                total_checks = VALUES(total_checks),
                total_up = VALUES(total_up),
                total_down = VALUES(total_down),
                uptime_pct = VALUES(uptime_pct),
                last_alert_sent = VALUES(last_alert_sent),
                state_changed = VALUES(state_changed)
            """,
            (
                state.name,
                state.type,
                state.status,
                _iso_to_dt(state.last_check),
                _iso_to_dt(state.last_change),
                _iso_to_dt(state.first_check),
                state.total_checks,
                state.total_up,
                state.total_down,
                state.uptime_pct,
                _iso_to_dt(state.last_alert_sent),
                state.state_changed,
            ),
        )


# --- Check operations -----------------------------------------------------------------

# --------------------------------------------------------------------------------------
async def insert_check(
    monitor_name: str,
    check_time: str,
    status: str,
    is_up: bool | None = None,
    response_ms: float | None = None,
    error: str | None = None,
    details: dict | None = None,
    conn=None,
) -> None:
    """Insert a single check record.

    is_up is the already-classified health of this check (from
    monitors.base.is_up(), which knows about the monitor's expected_status
    override if it has one) -- not re-derived from `status` here. Leave it
    None for maintenance/inactive log rows, which aren't a real check and
    have never counted as up or down.

    Pass `conn` from db.transaction() to make this atomic with the
    save_state() that accompanies it; omit it and this commits on its
    own.
    """
    if _pool is None and conn is None:
        raise RuntimeError("DB pool not initialised")
    if conn is None:
        # The counter is updated first, so on its own connection the insert
        # needs a transaction too, or a failed insert would leave the counter
        # one too high.
        async with transaction() as own:
            await insert_check(
                monitor_name, check_time, status, is_up, response_ms,
                error, details, conn=own,
            )
        return
    dt = _iso_to_dt(check_time)
    details_json = json.dumps(details) if details else None
    async with _cursor(conn) as cur:
        # First, before this transaction reads anything. Every check updates
        # this one row, and MariaDB 11.6 and newer refuse an update to a row
        # that another transaction changed after this one's first read
        # (error 1020). Updating first makes concurrent checks wait for the
        # row lock instead.
        await cur.execute("UPDATE check_total SET total = total + 1 WHERE id = 1")
        # The monitor's previous check, for the state-change log (below).
        await cur.execute(
            "SELECT is_up FROM checks WHERE monitor_name = %s "
            "ORDER BY check_time DESC LIMIT 1",
            (monitor_name,),
        )
        previous = await cur.fetchone()
        await cur.execute(
            """
            INSERT INTO checks
                (monitor_name, check_time, status, is_up, response_ms,
                 error, details)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (monitor_name, dt, status, is_up, response_ms, error, details_json),
        )
        check_id = cur.lastrowid
        if is_state_change(
            previous is not None,
            None if previous is None or previous[0] is None else bool(previous[0]),
            is_up, details,
        ):
            await cur.execute(
                "INSERT INTO check_changes (check_id, monitor_name, check_time) "
                "VALUES (%s, %s, %s)",
                (check_id, monitor_name, dt),
            )
        if dt is not None:
            await _add_to_check_hourly(
                cur, monitor_name, dt, status, is_up, response_ms, details
            )


# --------------------------------------------------------------------------------------
async def _add_to_check_hourly(
    cur, monitor_name, dt, status, is_up, response_ms, details
) -> None:
    """Add one check to its hour in check_hourly (see the table's comment)."""
    up = is_up is not None and bool(is_up)
    down = is_up is not None and not is_up
    counted = counts_toward_stats(status, details)
    counted_response = counted and up and response_ms is not None
    await cur.execute(
        """
        INSERT INTO check_hourly
            (monitor_name, hour_start, up_count, down_count, stat_total,
             stat_up, stat_down, resp_sum, resp_count)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            up_count = up_count + VALUES(up_count),
            down_count = down_count + VALUES(down_count),
            stat_total = stat_total + VALUES(stat_total),
            stat_up = stat_up + VALUES(stat_up),
            stat_down = stat_down + VALUES(stat_down),
            resp_sum = resp_sum + VALUES(resp_sum),
            resp_count = resp_count + VALUES(resp_count)
        """,
        (
            monitor_name, hour_floor(dt), int(up), int(down), int(counted),
            int(counted and up), int(counted and down),
            float(response_ms) if counted_response else 0.0,
            int(counted_response),
        ),
    )


# --------------------------------------------------------------------------------------
async def get_checks_paginated(
    monitor_name: str, page: int = 1, per_page: int = 25,
    state_changes_only: bool = False,
) -> dict:
    """Return a page of checks for a monitor, newest first.

    When state_changes_only=True, only returns checks where the
    monitor's health state (up/down) transitioned from the previous
    check, as recorded in check_changes when each check was inserted.
    Verification/retry checks are included.

    Returns:
        {"checks": [...], "total": int, "page": int,
         "per_page": int, "total_pages": int}
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    # Defense in depth against a negative OFFSET (also validated at the
    # FastAPI route level with Query(ge=1)) — a page <= 0 here would
    # otherwise produce a negative OFFSET, which the database rejects with a
    # syntax error instead of a clean empty result.
    page = max(1, page)
    offset = (page - 1) * per_page
    async with _pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            if state_changes_only:
                await cur.execute(
                    "SELECT COUNT(*) AS cnt FROM check_changes "
                    "WHERE monitor_name = %s",
                    (monitor_name,),
                )
                total = (await cur.fetchone())["cnt"]

                await cur.execute(
                    """
                    SELECT c.check_time, c.status, c.is_up, c.response_ms,
                           c.error, c.details
                    FROM check_changes s
                    JOIN checks c ON c.id = s.check_id
                    WHERE s.monitor_name = %s
                    ORDER BY s.check_time DESC
                    LIMIT %s OFFSET %s
                    """,
                    (monitor_name, per_page, offset),
                )
            else:
                await cur.execute(
                    "SELECT COUNT(*) AS cnt FROM checks "
                    "WHERE monitor_name = %s",
                    (monitor_name,),
                )
                total = (await cur.fetchone())["cnt"]

                await cur.execute(
                    """
                    SELECT check_time, status, is_up, response_ms, error, details
                    FROM checks
                    WHERE monitor_name = %s
                    ORDER BY check_time DESC
                    LIMIT %s OFFSET %s
                    """,
                    (monitor_name, per_page, offset),
                )
            rows = await cur.fetchall()

    checks = []
    for row in rows:
        entry = {
            "time": _dt_to_iso(row["check_time"]),
            "status": row["status"],
            # None for maintenance/inactive log rows (never up or down) -- the
            # frontend doesn't re-derive up/down from the raw status code (a
            # fixed "2xx = up" rule can't know about a monitor's expected_status
            # override), it uses this stored classification directly.
            # aiomysql returns BOOLEAN/TINYINT(1) columns as a raw Python
            # int (0/1), not bool -- coerce explicitly so this serializes
            # as JSON true/false/null, not 1/0/null (the frontend does a
            # strict `=== true` check, which int 1 would silently fail).
            "is_up": None if row["is_up"] is None else bool(row["is_up"]),
            # `is not None`, not a truthiness test: a check that never
            # completed (timeout, DNS failure) stores response_ms NULL, and
            # coercing that to 0.0 would show "0.0ms" in the check log for a
            # request that never returned, and a real measured 0.0 would look
            # the same. None is what the check-log JS renders as an em dash.
            "response_ms": (
                float(row["response_ms"])
                if row["response_ms"] is not None else None
            ),
        }
        if row["error"]:
            entry["error"] = row["error"]
        if row["details"]:
            entry["details"] = json.loads(row["details"])
        checks.append(entry)

    total_pages = max(1, (total + per_page - 1) // per_page)
    return {
        "checks": checks,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }




# --------------------------------------------------------------------------------------
async def get_all_checks_paginated(
    page: int = 1, per_page: int = 25,
    state_changes_only: bool = False,
) -> dict:
    """Return a page of checks across ALL monitors, newest first.

    When state_changes_only=True, only returns checks where the
    monitor's health state (up/down) transitioned from its previous
    check for that same monitor, as recorded in check_changes when each
    check was inserted. Verification/retry checks are included.

    Returns:
        {"checks": [...], "total": int, "page": int,
         "per_page": int, "total_pages": int}
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    page = max(1, page)  # see get_checks_paginated for why
    offset = (page - 1) * per_page
    async with _pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            if state_changes_only:
                await cur.execute("SELECT COUNT(*) AS cnt FROM check_changes")
                total = (await cur.fetchone())["cnt"]

                await cur.execute(
                    """
                    SELECT c.monitor_name, c.check_time, c.status, c.is_up,
                           c.response_ms, c.error, c.details
                    FROM check_changes s
                    JOIN checks c ON c.id = s.check_id
                    ORDER BY s.check_time DESC
                    LIMIT %s OFFSET %s
                    """,
                    (per_page, offset),
                )
            else:
                await cur.execute("SELECT total AS cnt FROM check_total WHERE id = 1")
                row = await cur.fetchone()
                if row is None:
                    await cur.execute("SELECT COUNT(*) AS cnt FROM checks")
                    row = await cur.fetchone()
                total = row["cnt"]

                await cur.execute(
                    """
                    SELECT monitor_name, check_time, status, is_up,
                           response_ms, error, details
                    FROM checks
                    ORDER BY check_time DESC
                    LIMIT %s OFFSET %s
                    """,
                    (per_page, offset),
                )
            rows = await cur.fetchall()

    checks = []
    for row in rows:
        entry = {
            "monitor": row["monitor_name"],
            "time": _dt_to_iso(row["check_time"]),
            "status": row["status"],
            # aiomysql returns BOOLEAN/TINYINT(1) columns as a raw Python
            # int (0/1), not bool -- coerce explicitly so this serializes
            # as JSON true/false/null, not 1/0/null (the frontend does a
            # strict `=== true` check, which int 1 would silently fail).
            "is_up": None if row["is_up"] is None else bool(row["is_up"]),
            # `is not None`, not a truthiness test: a NULL response_ms (a check
            # that never completed) must stay None, not become 0.0. See
            # get_checks_paginated.
            "response_ms": (
                float(row["response_ms"])
                if row["response_ms"] is not None else None
            ),
        }
        if row["error"]:
            entry["error"] = row["error"]
        if row["details"]:
            entry["details"] = json.loads(row["details"])
        checks.append(entry)

    total_pages = max(1, (total + per_page - 1) // per_page)
    return {
        "checks": checks,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }
# --------------------------------------------------------------------------------------
async def get_recent_checks(
    monitor_name: str, hours: int = 168
) -> list[dict]:
    """Return all checks within the last N hours for a monitor."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    async with _pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                """
                SELECT check_time, status, response_ms, error, details
                FROM checks
                WHERE monitor_name = %s AND check_time >= %s
                ORDER BY check_time ASC
                """,
                (monitor_name, cutoff),
            )
            rows = await cur.fetchall()

    checks = []
    for row in rows:
        entry = {
            "time": _dt_to_iso(row["check_time"]),
            "status": row["status"],
            # `is not None`, not a truthiness test: a NULL response_ms (a check
            # that never completed) must stay None, not become 0.0. See
            # get_checks_paginated.
            "response_ms": (
                float(row["response_ms"])
                if row["response_ms"] is not None else None
            ),
        }
        if row["error"]:
            entry["error"] = row["error"]
        if row["details"]:
            entry["details"] = json.loads(row["details"])
        checks.append(entry)
    return checks


# --------------------------------------------------------------------------------------
async def get_last_response_ms_many(
    monitor_names: list[str],
) -> dict[str, float | None]:
    """The response time of each monitor's most recent check, in one query."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT m.name,
                       (SELECT c.response_ms FROM checks c
                        WHERE c.monitor_name = m.name
                        ORDER BY c.check_time DESC LIMIT 1)
                FROM monitors m
                """
            )
            rows = {row[0]: row[1] for row in await cur.fetchall()}
    return {
        name: float(rows[name]) if rows.get(name) is not None else None
        for name in monitor_names
    }


# --------------------------------------------------------------------------------------
def _uptime_pct(total, up_count, decimals: int) -> float:
    # SUM() comes back as a Decimal (or None when there are no rows).
    total = int(total or 0)
    return round(int(up_count or 0) / total * 100, decimals) if total > 0 else 0.0


# --------------------------------------------------------------------------------------
async def get_uptime_pct_many(
    monitor_names: list[str], days: int, decimals: int = 2
) -> dict[str, float]:
    """Uptime % over the last N days for many monitors, in one query.

    Counted from the hourly summary, in whole hours: a window of N days
    starts at the top of the current hour, N days back, and runs to now (see
    state.period_window_start).
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    start = period_window_start(datetime.now(timezone.utc), days)
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT monitor_name, SUM(stat_total), SUM(stat_up)
                FROM check_hourly
                WHERE hour_start >= %s
                GROUP BY monitor_name
                """,
                (start,),
            )
            rows = {row[0]: (row[1], row[2]) for row in await cur.fetchall()}
    return {
        name: _uptime_pct(*rows.get(name, (0, 0)), decimals)
        for name in monitor_names
    }


# --------------------------------------------------------------------------------------
async def _subtract_from_check_total(cur, deleted: int) -> None:
    """Take the rows just deleted from checks off the counter (see check_total)."""
    await cur.execute(
        "UPDATE check_total SET total = GREATEST(total - %s, 0) WHERE id = 1",
        (deleted,),
    )


async def _lock_check_total(cur) -> None:
    """Take the lock on the counter that insert_check() takes before it adds a row.

    A DELETE on checks also locks the gap before the first row it removes, which is
    where the next check of another monitor goes. Taken in the other order, a check
    that holds the counter and waits for the gap, and a delete that holds the gap and
    waits for the counter, would be a deadlock, and MariaDB would fail one of them.
    """
    await cur.execute("SELECT total FROM check_total WHERE id = 1 FOR UPDATE")
    await cur.fetchone()


# The most checks deleted in one transaction. Every new check waits for the counter
# while one runs, so a long history is deleted in many short ones.
_DELETE_BATCH = 5000


# --------------------------------------------------------------------------------------
async def _delete_checks(monitor_name: str, before: datetime | None) -> None:
    """Delete a monitor's checks, all of them or the ones older than `before`, and
    take them off the counter in the same transaction."""
    sql = (
        "DELETE FROM checks WHERE monitor_name = %s AND check_time < %s "
        "ORDER BY check_time LIMIT %s"
    )
    params: tuple = (monitor_name, before, _DELETE_BATCH)
    if before is None:
        sql = "DELETE FROM checks WHERE monitor_name = %s ORDER BY check_time LIMIT %s"
        params = (monitor_name, _DELETE_BATCH)
    deleted = _DELETE_BATCH
    while deleted >= _DELETE_BATCH:
        async with transaction() as conn:
            async with conn.cursor() as cur:
                await _lock_check_total(cur)
                await cur.execute(sql, params)
                deleted = cur.rowcount
                if deleted:
                    await _subtract_from_check_total(cur, deleted)


# --------------------------------------------------------------------------------------
async def prune_old_checks(monitor_name: str, retention_days: int) -> None:
    """Delete checks older than retention_days for a monitor."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    await _delete_checks(monitor_name, cutoff)
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            # The hour the cutoff falls in stays: part of it is still in
            # `checks`, and the summary should keep the whole hour's counts.
            await cur.execute(
                "DELETE FROM check_hourly "
                "WHERE monitor_name = %s AND hour_start < %s",
                (monitor_name, hour_floor(cutoff)),
            )
            await cur.execute(
                "DELETE FROM alert_log WHERE monitor_name = %s AND sent_at < %s",
                (monitor_name, cutoff),
            )
    logger.debug(
        "Pruned checks older than %s for '%s'", cutoff, monitor_name
    )


# --------------------------------------------------------------------------------------
async def insert_alert_log(
    monitor_name: str, kind: str, results: list[tuple[str, bool]]
) -> None:
    """Record the channels tried for one alert: (channel, accepted) for each."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    now = datetime.now(timezone.utc)
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            for channel, accepted in results:
                await cur.execute(
                    "INSERT INTO alert_log "
                    "(sent_at, monitor_name, kind, channel, accepted) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (now, monitor_name, kind, channel, bool(accepted)),
                )


# --------------------------------------------------------------------------------------
async def get_alerts_paginated(
    page: int = 1, per_page: int = 25, monitor_name: str | None = None,
) -> dict:
    """Return a page of the alert log, newest first, for one monitor or all.

    Returns:
        {"alerts": [...], "total": int, "page": int,
         "per_page": int, "total_pages": int}
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    page = max(1, page)
    offset = (page - 1) * per_page
    where = "WHERE monitor_name = %s" if monitor_name is not None else ""
    args = (monitor_name,) if monitor_name is not None else ()
    async with _pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(f"SELECT COUNT(*) AS cnt FROM alert_log {where}", args)
            total = (await cur.fetchone())["cnt"]
            await cur.execute(
                "SELECT sent_at, monitor_name, kind, channel, accepted "
                f"FROM alert_log {where} "
                "ORDER BY sent_at DESC, id DESC LIMIT %s OFFSET %s",
                (*args, per_page, offset),
            )
            rows = await cur.fetchall()
    alerts = [
        {
            "time": _dt_to_iso(row["sent_at"]),
            "monitor": row["monitor_name"],
            "kind": row["kind"],
            "channel": row["channel"],
            "accepted": bool(row["accepted"]),
        }
        for row in rows
    ]
    return {
        "alerts": alerts,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": max(1, (total + per_page - 1) // per_page),
    }


# --------------------------------------------------------------------------------------
async def get_all_monitor_names() -> list[str]:
    """Return all monitor names that exist in the monitors table."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT name FROM monitors")
            rows = await cur.fetchall()
    return [row[0] for row in rows]


# --------------------------------------------------------------------------------------
async def delete_monitor(name: str) -> None:
    """Delete a monitor and everything recorded for it.

    Its checks are deleted first, because the server does not say how many rows ON
    DELETE CASCADE removed, and check_total needs the number. The cascade removes the
    rest: its hourly summary and its alert log.

    Nothing here reads without a lock. With innodb_snapshot_isolation, which MariaDB
    11.6 and newer turn on, a plain SELECT fixes what the transaction sees, and
    changing check_total afterward fails (error 1020) if any other monitor was
    checked in between.
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    await _delete_checks(name, None)
    async with transaction() as conn:
        async with conn.cursor() as cur:
            # The same order as a check that is being saved: the monitor, then the
            # counter. Holding the monitor keeps such a check from adding a row.
            await cur.execute(
                "SELECT name FROM monitors WHERE name = %s FOR UPDATE", (name,)
            )
            await cur.fetchone()
            await _lock_check_total(cur)
            await cur.execute("DELETE FROM checks WHERE monitor_name = %s", (name,))
            deleted = cur.rowcount
            await cur.execute("DELETE FROM monitors WHERE name = %s", (name,))
            if deleted:
                await _subtract_from_check_total(cur, deleted)
    logger.info(
        "Deleted monitor '%s' and associated checks (config removal cleanup)",
        name,
    )


# --------------------------------------------------------------------------------------
async def get_monitor_stats(
    monitor_name: str,
    days: int = 30,
    uptime_decimals: int = 2,
    latency_decimals: int = 1,
) -> dict:
    """Return windowed stats for a monitor over the last N days.

    Returns:
        {"uptime_pct": float, "total_checks": int, "total_up": int,
         "total_down": int, "total_timeout": int, "outages": int}
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    # Whole hours, like the other statistics (see get_uptime_pct_many).
    cutoff = period_window_start(datetime.now(timezone.utc), days)
    async with _pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                """
                SELECT
                    SUM(stat_total) AS total,
                    SUM(stat_up) AS up_count,
                    SUM(stat_down) AS down_count,
                    SUM(resp_sum) / NULLIF(SUM(resp_count), 0) AS avg_response
                FROM check_hourly
                WHERE monitor_name = %s AND hour_start >= %s
                """,
                (monitor_name, cutoff),
            )
            row = await cur.fetchone()

            # Deliberately its own query, not folded into the one above:
            # a timeout is just a raw event, not a claim about being
            # down, so unlike total/up_count/down_count it does NOT go
            # through _EXCLUDE_VERIFYING_SQL -- DOWN requires the retry
            # mechanism to confirm it first (avoiding false-positive
            # fatigue), a timeout doesn't need that same confirmation to
            # be worth counting. status='timeout' can never also be
            # 'maintenance'/'inactive', so those exclusions don't apply
            # here either.
            await cur.execute(
                """
                SELECT COUNT(*) AS timeout_count
                FROM checks
                WHERE monitor_name = %s AND check_time >= %s
                  AND status = 'timeout'
                """,
                (monitor_name, cutoff),
            )
            timeout_row = await cur.fetchone()

            await cur.execute(
                f"""
                SELECT COUNT(*) AS outages
                FROM (
                    SELECT is_up,
                           LAG(is_up) OVER (ORDER BY check_time) AS prev_is_up
                    FROM checks
                    WHERE monitor_name = %s AND check_time >= %s
                      AND status != 'maintenance' AND status != 'inactive'
                      AND {_EXCLUDE_VERIFYING_SQL}
                    ORDER BY check_time
                ) AS t
                WHERE {_IS_DOWN_SQL} AND {_PREV_IS_UP_SQL}
                """,
                (monitor_name, cutoff),
            )
            outage_row = await cur.fetchone()

    total = int(row["total"] or 0)
    up_count = int(row["up_count"] or 0)
    down_count = int(row["down_count"] or 0)
    timeout_count = timeout_row["timeout_count"] or 0
    outages = outage_row["outages"] or 0
    avg_response = (
        round(float(row["avg_response"]), latency_decimals)
        if row["avg_response"] is not None else None
    )
    uptime_pct = round(up_count / total * 100, uptime_decimals) if total > 0 else 0.0

    return {
        "uptime_pct": uptime_pct,
        "total_checks": total,
        "total_up": up_count,
        "total_down": down_count,
        "total_timeout": timeout_count,
        "outages": outages,
        "avg_response": avg_response,
    }


# --------------------------------------------------------------------------------------
async def get_aggregate_stats(
    monitor_names: list[str],
    periods: list[tuple[str, int]],
    uptime_decimals: int = 2,
    latency_decimals: int = 1,
) -> dict:
    """Return aggregate uptime % and avg latency across all given monitors
    for multiple time periods.

    Only includes monitors in the monitor_names list (active monitors).
    Inactive monitors should be excluded by the caller.

    Counted from the hourly summary in one pass over the longest period,
    in whole hours: a period of N days starts at the top of the current hour,
    N days back (see get_uptime_pct_many).

    Args:
        monitor_names: list of active monitor names
        periods: list of (key, days) tuples, e.g. [("24h", 1), ("7d", 7)]

    Returns:
        {
            "uptime_pct": {key: float, ...},
            "avg_latency": {key: float, ...},
        }
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")

    # Initialise results with zeros for all periods
    uptime_pct = {key: 0.0 for key, _ in periods}
    avg_latency = {key: 0.0 for key, _ in periods}

    if not monitor_names:
        return {"uptime_pct": uptime_pct, "avg_latency": avg_latency}

    now = datetime.now(timezone.utc)
    starts = [period_window_start(now, days) for _, days in periods]
    placeholders = ",".join(["%s"] * len(monitor_names))
    # One column group per period; the `hour_start >= %s` conditions pick the
    # hours that belong to each period out of the single scan.
    columns = ", ".join(
        "COALESCE(SUM(CASE WHEN hour_start >= %s THEN stat_total END), 0), "
        "COALESCE(SUM(CASE WHEN hour_start >= %s THEN stat_up END), 0), "
        "COALESCE(SUM(CASE WHEN hour_start >= %s THEN resp_sum END), 0), "
        "COALESCE(SUM(CASE WHEN hour_start >= %s THEN resp_count END), 0)"
        for _ in periods
    )
    params: list[object] = [value for start in starts for value in (start,) * 4]
    params.append(min(starts))
    params.extend(monitor_names)

    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {columns}
                FROM check_hourly
                WHERE hour_start >= %s AND monitor_name IN ({placeholders})
                """,
                params,
            )
            row = await cur.fetchone()

    for index, (key, _) in enumerate(periods):
        total, up_count, resp_sum, resp_count = row[index * 4:index * 4 + 4]
        uptime_pct[key] = _uptime_pct(total, up_count, uptime_decimals)
        avg_latency[key] = (
            round(float(resp_sum) / int(resp_count), latency_decimals)
            if int(resp_count) > 0 else 0.0
        )

    return {"uptime_pct": uptime_pct, "avg_latency": avg_latency}


# --------------------------------------------------------------------------------------
async def get_response_time_series(
    monitor_name: str, hours: int = 168
) -> list[dict]:
    """Return response time data points for the line graph.

    Returns:
        [{"time": iso_string, "response_ms": float}, ...]
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    async with _pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                f"""
                SELECT check_time, response_ms
                FROM checks
                WHERE monitor_name = %s AND check_time >= %s
                  AND {_IS_UP_SQL}
                  AND response_ms IS NOT NULL
                ORDER BY check_time ASC
                """,
                (monitor_name, cutoff),
            )
            rows = await cur.fetchall()
    return [
        {
            "time": _dt_to_iso(row["check_time"]),
            "response_ms": float(row["response_ms"]),
        }
        for row in rows
    ]


# --- Hourly bar aggregation (SQL-side) ------------------------------------------------

# --------------------------------------------------------------------------------------
async def get_hourly_bars(
    monitor_name: str,
    hours: int = 360,
    display_tz=None,
    now: datetime | None = None,
) -> list[dict]:
    """Bucket checks into hourly bars for the last N hours.

    Reads the hourly summary. Returns list of dicts, newest hour first:
        {"hour": "2026-06-18T14:00", "status": "up"|"down"|"mixed"|"nodata",
         "hour_display": ..., "hour_display_end": ...}

    Bucketing is always done in UTC. If display_tz is provided, hour
    labels are converted to that timezone. `now` lets a caller that builds
    bars for many monitors in one request use a single clock reading, so
    every monitor's bars line up with the same hour labels even when the
    request straddles the top of an hour.

    Unlike the stats functions (get_monitor_stats/get_aggregate_stats/
    get_uptime_pct_many), verifying checks are deliberately counted here:
    the bars show what is actually happening right now, including the
    current hour of a monitor that is mid-retry-sequence, which would
    otherwise consist entirely of excluded "verifying" rows and show as
    "nodata" (see up_count/down_count in the check_hourly comment).
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")

    now = now or datetime.now(timezone.utc)
    slot_zero = hour_floor(now)
    cutoff = hour_window_start(now, hours)

    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT hour_start, up_count, down_count FROM check_hourly
                WHERE monitor_name = %s AND hour_start >= %s
                """,
                (monitor_name, cutoff),
            )
            db_buckets = {
                row[0].strftime("%Y-%m-%d %H:00"): (row[1], row[2])
                for row in await cur.fetchall()
            }

    # Build full bucket list (including nodata hours). The labels come
        # from the shared, cached scaffold in state.py -- they're identical
        # for every monitor, so computing them per monitor would dominate the
        # cost of a dashboard render (see hourly_bar_scaffold()).
    result = []
    for slot in hourly_bar_scaffold(slot_zero, hours, display_tz):
        up_count, down_count = db_buckets.get(slot["bucket_key"], (0, 0))
        result.append({
            "hour": slot["hour"],
            "hour_display": slot["hour_display"],
            "hour_display_end": slot["hour_display_end"],
            "status": bar_status(up_count, down_count),
        })

    return result


# --------------------------------------------------------------------------------------
def _unpack_bar_statuses(packed: str | None, hours: int, width: int) -> list[str]:
    """Turn get_hourly_bar_statuses()'s packed string into hours bar
    statuses, newest first (hours with no entry are "nodata")."""
    statuses = ["nodata"] * hours
    text = packed or ""
    step = width + 2
    for start in range(0, len(text), step):
        chunk = text[start:start + step]
        statuses[int(chunk[:width])] = bar_status(int(chunk[-2]), int(chunk[-1]))
    return statuses


# --------------------------------------------------------------------------------------
async def get_hourly_bar_statuses(
    monitor_names: list[str],
    hours: int,
    now: datetime | None = None,
) -> dict[str, list[str]]:
    """The bar statuses of many monitors at once, newest hour first.

    Same statuses as get_hourly_bars(), for the monitor lists: no labels
    (they are the same for every monitor, see state.hourly_bar_scaffold) and
    one query for all the monitors instead of one each.
    """
    if _pool is None:
        raise RuntimeError("DB pool not initialised")

    now = now or datetime.now(timezone.utc)
    slot_zero = hour_floor(now)
    # The database packs each monitor's hours into one string (so the driver
    # parses one row per monitor, not one per monitor per hour, which would
    # dominate the time at 1000 monitors): per hour, its age in hours
    # (0 = the current hour) zero-padded to a fixed width, then a 1/0 flag
    # for "has up checks" and one for "has down checks".
    width = len(str(hours))
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT monitor_name,
                       GROUP_CONCAT(CONCAT(
                           LPAD(TIMESTAMPDIFF(HOUR, hour_start, %s), {width}, '0'),
                           IF(up_count > 0, '1', '0'),
                           IF(down_count > 0, '1', '0')
                       ) SEPARATOR '')
                FROM check_hourly
                WHERE hour_start >= %s AND hour_start <= %s
                GROUP BY monitor_name
                """,
                (slot_zero, hour_window_start(now, hours), slot_zero),
            )
            packed = {name: text for name, text in await cur.fetchall()}

    return {
        name: _unpack_bar_statuses(packed.get(name), hours, width)
        for name in monitor_names
    }


# --------------------------------------------------------------------------------------
async def get_server_version() -> str:
    """Return the database server's own version string (SELECT VERSION())."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT VERSION()")
            row = await cur.fetchone()
    return str(row[0])


# --------------------------------------------------------------------------------------
async def has_system_notice(key: str) -> bool:
    """Whether the system notice with this key has already been sent."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT 1 FROM system_notices WHERE notice_key = %s", (key,)
            )
            row = await cur.fetchone()
    return row is not None


# --------------------------------------------------------------------------------------
async def record_system_notice(key: str) -> None:
    """Remember that the system notice with this key has been sent."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    async with _pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT IGNORE INTO system_notices (notice_key, sent_at) "
                "VALUES (%s, UTC_TIMESTAMP(3))",
                (key,),
            )


# --- Helpers --------------------------------------------------------------------------

# --------------------------------------------------------------------------------------
def _dt_to_iso(dt) -> str | None:
    """Convert a datetime object to an ISO string, or None."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


# --------------------------------------------------------------------------------------
def _iso_to_dt(iso: str | None) -> datetime | None:
    """Convert an ISO string to a datetime object, or None."""
    if iso is None:
        return None
    try:
        return datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return None
